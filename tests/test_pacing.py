"""Quota pacing: pct_left against the share of the period still ahead, per provider lane.

Pure pace_order() on fixture entries, the loader, the guard (quota.check) and the wiring in
server._quota_ordered. Nothing here touches the live quota file, caches or heartbeat (conftest).
"""
from __future__ import annotations

# rigor: small
import json
import logging

from mcp_brain_router import quota, server
from mcp_brain_router.config import DEFAULT_ROLES, ROLES, Config

NOW = 1_800_000_000.0
DAY = 86400


def E(pct_left, left_days, period_days=7, age_h=1):
    """An entry as _entry() returns it: resets_at is left_days after NOW."""
    return {"pct_left": pct_left, "resets_at": NOW + left_days * DAY, "period_days": period_days,
            "updated_at": NOW - age_h * 3600}


def raw(pct_left, left_days, period_days=7, age_h=1):
    return {"pct_left": pct_left, "resets_at": quota._iso_at(NOW + left_days * DAY), "period_days": period_days,
            "updated_at": quota._iso_at(NOW - age_h * 3600)}


def order(role, entries, eligible=None):
    new, info = quota.pace_order(ROLES[role].slots, entries, NOW, eligible=eligible)
    return [s.model for s in new], info


def base(role):
    return [s.model for s in ROLES[role].slots]


# 1. ahead of pace: demoted to the end, never removed -----------------------------------------------

def test_ahead_of_pace_moves_the_lane_last():
    # grok: 22% left with 3.14 of 7 days left -> pace 44.9, ahead, but above the 15 floor
    entries = {"grok": E(22, 3.14)}
    new, info = order("explorer", entries)
    assert new == ["claude-haiku-5-5", "gemini-4-hydrogen", "grok-4.7"]
    assert info["lanes"]["grok"] == {"pct_left": 22, "pace": 44.9, "state": "ahead"}
    assert info["skipped"] == [] and "grok moved last" in info["notes"][0]
    # a lane that leads a role goes behind the others, in their original order
    new, _ = order("explorer", {"claude": E(22, 3.14)})
    assert new == ["grok-4.7", "gemini-4-hydrogen", "claude-haiku-5-5"]
    # exactly on pace is not ahead; one point under is
    assert order("explorer", {"grok": E(50, 3.5)})[1]["lanes"]["grok"]["state"] == "ok"
    assert order("explorer", {"grok": E(49.9, 3.5)})[1]["lanes"]["grok"]["state"] == "ahead"


def test_the_lane_furthest_over_pace_goes_last():
    # grok is 22 points over pace, gemini 7: both leave the front, grok ends last (the live case of 2026-12-08)
    new, _ = order("explorer", {"grok": E(22, 3.14), "gemini": E(62, 4.85)})
    assert new == ["claude-haiku-5-5", "gemini-4-hydrogen", "grok-4.7"]
    new, _ = order("explorer", {"grok": E(40, 3.14), "gemini": E(20, 4.85)})   # now gemini is further over
    assert new == ["claude-haiku-5-5", "grok-4.7", "gemini-4-hydrogen"]


def test_ahead_of_pace_works_on_a_monthly_period_too():
    # 19% left with 23 of 31 days left: pace 74
    _, info = order("explorer", {"claude": E(19.1, 23, period_days=31)})
    assert info["lanes"]["claude"]["pace"] == 74.2 and info["lanes"]["claude"]["state"] == "ahead"


def test_on_pace_changes_nothing():
    entries = {"grok": E(90, 3), "claude": E(90, 6), "agy": E(60, 3), "gemini": E(60, 3)}
    for role in ROLES:
        new, info = order(role, entries)
        assert new == base(role) and info["notes"] == []


# 2. below the floor: skipped ------------------------------------------------------------------------

def test_below_the_floor_is_skipped_entirely():
    new, info = order("processor", {"grok": E(14.9, 5), "claude": E(80, 3)})
    assert "grok-4.7" not in new and info["skipped"] == ["grok"] and info["only_lane"] == []
    assert new == [m for m in base("processor") if m != "grok-4.7"]
    # 15 exactly is not below the floor (demoted if ahead of pace, not skipped)
    new, info = order("processor", {"grok": E(15, 5)})
    assert "grok-4.7" in new and info["skipped"] == []
    # below the floor wins over ahead-of-pace: one verdict per lane
    assert order("explorer", {"claude": E(3, 1)})[1]["lanes"]["claude"]["state"] == "skip"


def test_every_role_loses_a_skipped_lane_and_nothing_else():
    for role in ROLES:
        new, _ = order(role, {"grok": E(5, 5)})
        assert new == [m for m in base(role) if not m.startswith("grok")]


# 3. only lane: kept, flagged ------------------------------------------------------------------------

def test_only_lane_left_is_used_and_flagged():
    solo = [s for s in ROLES["explorer"].slots if s.model == "grok-4.7"]
    new, info = quota.pace_order(solo, {"grok": E(5, 5)}, NOW)
    assert [s.model for s in new] == ["grok-4.7"] and info["only_lane"] == ["grok"] and info["skipped"] == []
    assert "only lane left" in info["notes"][0]
    # two lanes, both under the floor, nothing else: both stay
    new, info = order("explorer", {"grok": E(5, 5), "claude": E(2, 5), "gemini": E(1, 5)})
    assert new == base("explorer") and info["only_lane"] == ["claude", "gemini", "grok"]


def test_only_lane_is_judged_on_eligible_slots():
    # the adversary never answers on its own provider: for a Claude caller, with gemini and grok
    # under the floor, the lanes left over are claude's, which are not eligible, so the others stay
    not_claude = lambda s: not s.model.startswith(("claude", "agy-claude"))  # noqa: E731
    new, info = order("adversary", {"gemini": E(5, 5), "grok": E(5, 5)}, eligible=not_claude)
    assert info["only_lane"] == ["gemini", "grok"] and new == base("adversary")
    # with an eligible lane still healthy, the skipped ones go
    new, info = order("adversary", {"gemini": E(5, 5), "grok": E(5, 5), "claude": E(90, 5)}, eligible=lambda s: True)
    assert new == ["claude-fable-5-2", "claude-opus-5-5"] and info["skipped"] == ["gemini", "grok"]


# 4. missing data: fail open, and log it -------------------------------------------------------------

def test_missing_data_keeps_the_order_and_reports_it():
    new, info = order("thinker", {})
    assert new == base("thinker") and info["missing"] == ["claude", "gemini", "grok"] and info["lanes"] == {}
    # one lane known, the rest missing: only the known lane moves
    new, info = order("thinker", {"grok": E(22, 3.14)})
    assert new == base("thinker") and "claude" in info["missing"]


def test_unusable_entries_count_as_missing(tmp_path):
    f = tmp_path / "q.json"
    f.write_text(json.dumps({
        "grok": raw(22, 3.14),                                        # fine
        "claude": {**raw(50, 3), "updated_at": quota._iso_at(NOW - 72 * 3600)},   # 3 days old: still routes until the reset
        "gemini": raw(50, -1),                                         # resets_at has passed
        "agy": {**raw(50, 3), "resets_at": "2026-12-11T10:58:00"},     # no offset
        "local": {**raw(50, 3), "pct_left": 140},                      # out of range
        "claude-api": raw(19.1, 23, 31),                               # a lane no model uses
    }))
    entries, why = quota.load_pacing(NOW, path=f, state_dir=tmp_path / "none")
    assert sorted(entries) == ["claude", "claude-api", "grok"]
    assert "claude" not in why and "has passed" in why["gemini"]
    assert "offset" in why["agy"] and "0 to 100" in why["local"]
    assert quota.load_pacing(NOW, path=tmp_path / "absent.json", state_dir=tmp_path / "none") == ({}, {})
    f.write_text("not json")
    assert quota.load_pacing(NOW, path=f, state_dir=tmp_path / "none") == ({}, {})


def test_an_old_entry_keeps_demoting_until_its_reset():
    # grok's poller stopped on 7 Dec: the 25 h old reading (22% left, 3.1 days to go) still demotes it
    old = E(22, 3.14, age_h=25)
    new, info = order("explorer", {"grok": old})
    assert new == ["claude-haiku-5-5", "gemini-4-hydrogen", "grok-4.7"] and info["lanes"]["grok"]["state"] == "ahead"
    # ...and the guard, not the router, turns red on its age
    assert _check_age(old)


def _check_age(entry):
    import tempfile, pathlib
    d = pathlib.Path(tempfile.mkdtemp())
    f = d / "q.json"
    f.write_text(json.dumps({"grok": {**raw(22, 3.14), "updated_at": quota._iso_at(entry["updated_at"])}}))
    return quota.check(NOW, path=f, state_dir=d / "none", log_path=d / "none", heartbeat_dir=d / "hb")


def test_status_line_reading_replaces_only_an_older_entry(tmp_path):
    f = tmp_path / "q.json"
    (tmp_path / ".grok-quota.cache").write_text(json.dumps({"weekly": {"config": {
        "creditUsagePercent": 67.0, "currentPeriod": {"end": quota._iso_at(NOW + 3 * DAY)}}}}))
    import os
    os.utime(tmp_path / ".grok-quota.cache", (NOW - 600, NOW - 600))   # read 10 minutes ago
    f.write_text(json.dumps({"grok": raw(22, 3, age_h=0.01)}))          # an outside writer, 36 s ago: newer
    entries, _ = quota.load_pacing(NOW, path=f, state_dir=tmp_path)
    assert entries["grok"]["pct_left"] == 22
    f.write_text(json.dumps({"grok": raw(22, 3, age_h=2)}))             # the cache is newer now
    entries, _ = quota.load_pacing(NOW, path=f, state_dir=tmp_path)
    assert entries["grok"]["pct_left"] == 33


# 5. the wiring ---------------------------------------------------------------------------------------

def _cfg():
    return Config(roles={r: list(o) for r, o in DEFAULT_ROLES.items()})


def test_walk_order_follows_the_quota_file(tmp_path, monkeypatch, caplog):
    f = tmp_path / "q.json"
    f.write_text(json.dumps({"grok": raw(22, 3.14)}))
    monkeypatch.setattr(quota, "PACING_FILE", f)
    monkeypatch.setattr(server.time, "time", lambda: NOW)
    out: dict = {}
    note, cfg = server._quota_ordered(_cfg(), "explorer", "apple", out)
    assert cfg.roles["explorer"] == ["claude-haiku-5-5", "gemini-4-hydrogen-high", "grok-4.7"] and "grok moved last" in note
    f.write_text(json.dumps({"grok": raw(5, 3.14)}))
    note, cfg = server._quota_ordered(_cfg(), "explorer", "apple", out)
    assert "grok-4.7" not in cfg.roles["explorer"] and out["skipped"] == ["grok"]
    # missing lanes are logged, once
    caplog.set_level(logging.WARNING)
    server._quota_ordered(_cfg(), "thinker", "apple", {})
    server._quota_ordered(_cfg(), "thinker", "apple", {})
    assert len([r for r in caplog.records if "no usable claude entry" in r.message]) == 1


def test_adversary_for_a_claude_caller_keeps_a_lane_it_may_use(tmp_path, monkeypatch):
    f = tmp_path / "q.json"
    f.write_text(json.dumps({"claude": raw(90, 5), "gemini": raw(5, 5), "grok": raw(5, 5)}))
    monkeypatch.setattr(quota, "PACING_FILE", f)
    monkeypatch.setattr(server.time, "time", lambda: NOW)
    out: dict = {}
    _, cfg = server._quota_ordered(_cfg(), "adversary", "claude", out)
    # claude is healthy but cannot review claude; gemini and grok are the only eligible lanes left
    assert out["only_lane"] == ["gemini", "grok"] and "grok-4.7" in cfg.roles["adversary"]
    _, cfg = server._quota_ordered(_cfg(), "adversary", "apple", out)
    assert out["skipped"] == ["gemini", "grok"] and cfg.roles["adversary"] == ["claude-fable-5-2", "claude-opus-5-5"]


# 6. the guard ----------------------------------------------------------------------------------------

def _check(tmp_path, entries, log_lines=()):
    f, log, hb = tmp_path / "q.json", tmp_path / "log.jsonl", tmp_path / "hb"
    f.write_text(json.dumps(entries))
    log.write_text("".join(json.dumps(r) + "\n" for r in log_lines))
    problems = quota.check(NOW, path=f, state_dir=tmp_path / "none", log_path=log, heartbeat_dir=hb)
    return problems, json.loads((hb / "brain-router-quota.json").read_text())


def test_guard_is_green_when_fresh_and_nothing_skipped_is_used(tmp_path):
    problems, hb = _check(tmp_path, {"grok": raw(22, 3.14), "claude": raw(80, 5)})
    assert problems == [] and hb["status"] == "ok" and hb["job"] == "brain-router-quota"


def test_guard_goes_red_on_an_entry_older_than_a_day(tmp_path):
    problems, hb = _check(tmp_path, {"grok": raw(22, 3.14), "claude": raw(80, 5, age_h=25)})
    assert problems == ["claude: entry older than 24 h or has no updated_at"] and hb["status"] == "fail"
    assert _check(tmp_path, {"grok": raw(22, 3.14, age_h=23.9)})[0] == []
    assert _check(tmp_path, {})[0][0].startswith("no quota entries")
    assert _check(tmp_path, {"grok": {**raw(22, 3), "updated_at": "yesterday"}})[0]   # unreadable stamp is red too


def test_guard_goes_red_when_a_skipped_lane_is_still_used(tmp_path):
    grok = raw(5, 3)   # under the floor, read an hour before NOW
    used = {"ts": quota._iso_at(NOW - 600), "role": "explorer", "model": "grok-4.7"}
    problems, hb = _check(tmp_path, {"grok": grok}, [used])
    assert len(problems) == 1 and "grok: skipped" in problems[0] and hb["status"] == "fail"
    # used before the reading, or by another lane, or as the only lane: not a breach
    assert _check(tmp_path, {"grok": grok}, [{**used, "ts": quota._iso_at(NOW - 7200)}])[0] == []
    assert _check(tmp_path, {"grok": grok}, [{**used, "model": "claude-haiku-5-5"}])[0] == []
    assert _check(tmp_path, {"grok": grok}, [{**used, "pacing": {"only_lane": ["grok"]}}])[0] == []
    # a skipped lane nobody used, and a lane that is only ahead of pace, are fine
    assert _check(tmp_path, {"grok": grok}, [])[0] == []
    assert _check(tmp_path, {"grok": raw(22, 3.14)}, [used])[0] == []


def test_guard_writes_status_line_readings_back_to_the_file(tmp_path):
    import os
    (tmp_path / ".anthropic-quota.cache").write_text(json.dumps(
        {"buckets": [{"key": "wk", "pct": 11, "resets_at": NOW + 5 * DAY}]}))
    os.utime(tmp_path / ".anthropic-quota.cache", (NOW - 60, NOW - 60))
    f = tmp_path / "q.json"
    f.write_text(json.dumps({"claude-api": raw(19.1, 23, 31)}))
    quota.check(NOW, path=f, state_dir=tmp_path, log_path=tmp_path / "none", heartbeat_dir=tmp_path / "hb")
    saved = json.loads(f.read_text())
    assert saved["claude"]["pct_left"] == 89 and saved["claude"]["source"] == "statusline-cache"
    assert saved["claude-api"]["pct_left"] == 19.1   # an outside writer's entry is kept as written


def test_guard_looks_back_to_when_the_lane_first_went_under_the_floor(tmp_path):
    import os
    # the status-line reading is 1 minute old and under the floor; the file knew grok was under it 2 h ago
    (tmp_path / ".grok-quota.cache").write_text(json.dumps({"weekly": {"config": {
        "creditUsagePercent": 95.0, "currentPeriod": {"end": quota._iso_at(NOW + 3 * DAY)}}}}))
    os.utime(tmp_path / ".grok-quota.cache", (NOW - 60, NOW - 60))
    f, log = tmp_path / "q.json", tmp_path / "log.jsonl"
    f.write_text(json.dumps({"grok": raw(4, 3, age_h=2)}))
    used = {"ts": quota._iso_at(NOW - 1800), "role": "explorer", "model": "grok-4.7"}   # 30 min ago, before the reading
    log.write_text(json.dumps(used) + "\n")
    problems = quota.check(NOW, path=f, state_dir=tmp_path, log_path=log, heartbeat_dir=tmp_path / "hb")
    assert len(problems) == 1 and "grok: skipped" in problems[0]
    saved = json.loads(f.read_text())["grok"]
    assert saved["pct_left"] == 5 and saved["skip_since"] == quota._iso_at(NOW - 2 * 3600)
    # a lane that climbed back over the floor forgets it
    f.write_text(json.dumps({"grok": {**raw(60, 3), "skip_since": quota._iso_at(NOW - 7200)}}))
    assert quota.check(NOW, path=f, state_dir=tmp_path / "none", log_path=log, heartbeat_dir=tmp_path / "hb") == []
    assert "skip_since" not in json.loads(f.read_text())["grok"]
