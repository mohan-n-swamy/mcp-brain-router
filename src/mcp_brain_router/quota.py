"""Quota-aware order for the normal role walk.

read() parses the status line's own cache files (~/.claude/state/.*-quota.cache):
plain file reads, no subprocess, no network, never raises. reorder() is pure.
The deck path has its own gate (deck.py) and does not use this module.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(os.environ.get("BRAIN_ROUTER_QUOTA_DIR") or Path.home() / ".claude" / "state")
# A reading older than this (file mtime) is treated as missing: a dead poller must not steer routing.
STALE_S = float(os.environ.get("BRAIN_ROUTER_QUOTA_STALE_S") or 30 * 60)
HOT_PCT = 90.0       # at or above this used %, a provider goes last
PACE_SLACK = 10.0    # points ahead of the week's elapsed share before a provider yields first place
WEEK_S = 604800
VOLUME_ROLES = {"coder", "processor", "explorer", "simple", "worker"}

# Pacing (quota.json, below): per provider lane, pct_left against the share of the period still ahead.
PACING_FILE = Path(os.environ.get("BRAIN_ROUTER_QUOTA_FILE") or Path.home() / ".config" / "brain-router" / "quota.json")
PACING_STALE_H = float(os.environ.get("BRAIN_ROUTER_QUOTA_STALE_H") or 24)  # an older entry is missing data (and the guard goes red)
FLOOR_PCT = float(os.environ.get("BRAIN_ROUTER_QUOTA_FLOOR_PCT") or 15)     # below this left, a lane is skipped
HEARTBEAT_DIR = Path(os.environ.get("BRAIN_ROUTER_HEARTBEAT_DIR") or Path.home() / ".local" / "state" / "ops-heartbeat")
log = logging.getLogger(__name__)


_BAD = object()


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _iso(v) -> float | None:
    if not isinstance(v, str):
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if math.isfinite(ts) else None


def _reset(raw, parse):
    if raw is None:
        return None
    val = parse(raw)
    return _BAD if val is None else val


def _anthropic(d):  # {"buckets": [{"key": "5h"|"wk", "pct": 84, "resets_at": epoch}]}
    return {b["key"]: (_num(b.get("pct")), _reset(b.get("resets_at"), _num)) for b in d["buckets"]}


def _antigravity(d):  # [{"w": "5h"|"wk", "used": 13, "reset": "2026-11-25T02:08:01Z"}]
    return {b["w"]: (_num(b.get("used")), _reset(b.get("reset"), _iso)) for b in d}


def _grok(d):  # {"weekly": {"config": {"creditUsagePercent": 58.0, "currentPeriod": {"end": iso}}}}
    c = d["weekly"]["config"]
    return {"wk": (_num(c.get("creditUsagePercent")), _reset(c["currentPeriod"].get("end"), _iso))}


_FILES = {"anthropic": (".anthropic-quota.cache", _anthropic),
          "antigravity": (".antigravity-quota.cache", _antigravity),
          "grok": (".grok-quota.cache", _grok)}


def _read_one(path: Path, parse, now: float, stale_s: float) -> dict | None:
    try:
        age = now - path.stat().st_mtime
        if age > stale_s:
            return None
        buckets = {k: v for k, v in parse(json.loads(path.read_text())).items()
                   if v[0] is not None and (v[1] is None or (v[1] is not _BAD and v[1] > now))}
    except Exception:  # noqa: BLE001 — a quota reading must never break a call
        return None
    wk, h5 = buckets.get("wk", (None, None)), buckets.get("5h", (None, None))
    if wk[0] is None and h5[0] is None:
        return None
    return {"five_hour": h5[0], "weekly": wk[0], "age_s": age,
            "weekly_reset_at": wk[1],
            "weekly_reset_s": None if wk[1] is None else wk[1] - now}


def _pool_rank(q: dict, now: float) -> tuple:
    # Prefer non-hot pool first, then lower pace band, then lower 5h/weekly used%.
    band = _pace_band(q, now)
    hot = 1 if _hot(q) else 0
    return (hot, 99 if band is None else band, q.get("five_hour") or 0.0, q.get("weekly") or 0.0)


def read(state_dir=None, now: float | None = None, stale_s: float | None = None) -> dict:
    """{provider: {five_hour, weekly, weekly_reset_s, weekly_reset_at, age_s}}; a provider whose
    file is missing, unreadable, malformed or stale has no entry. A bucket whose reset time has
    passed is dropped (its percent is from before the reset).
    For anthropic, considers both Personal (.anthropic-quota.cache) and Orange (.anthropic-quota.oh.cache)
    when fresh, returning the healthier pool so anthropic is only marked hot when BOTH pools are hot."""
    now = time.time() if now is None else now
    stale_s = STALE_S if stale_s is None else stale_s
    try:
        base = Path(state_dir or STATE_DIR)
    except Exception:
        return {}
    out = {}
    for provider, (name, parse) in _FILES.items():
        candidates = []
        primary = _read_one(base / name, parse, now, stale_s)
        if primary is not None:
            candidates.append(primary)
        if provider == "anthropic":
            oh = _read_one(base / ".anthropic-quota.oh.cache", parse, now, stale_s)
            if oh is not None:
                candidates.append(oh)
        if not candidates:
            continue
        out[provider] = min(candidates, key=lambda q: _pool_rank(q, now))
    return out


def _hot(q) -> str | None:
    if not isinstance(q, dict):
        return None
    for label, key in (("weekly", "weekly"), ("5h", "five_hour")):
        v = _num(q.get(key))
        if v is not None and v >= HOT_PCT:
            return f"{label} {v:.0f}% used"
    return None


def _elapsed(q, now) -> float | None:
    if not isinstance(q, dict):
        return None
    at, now_f = _num(q.get("weekly_reset_at")), _num(now)
    left = None if at is None or now_f is None else at - now_f
    return None if left is None or not 0 < left <= WEEK_S else 100 * (1 - left / WEEK_S)


def _ahead(q, now) -> bool:
    el = _elapsed(q, now)
    wk = _num(q.get("weekly")) if isinstance(q, dict) else None
    return el is not None and wk is not None and wk > el + PACE_SLACK


def _pace_band(q, now):
    """-1 under pace by more than PACE_SLACK (room to spend), 0 on pace, 1 ahead of pace,
    2 hot (>= HOT_PCT weekly or 5h). None when there is no usable reading."""
    if _hot(q):
        return 2
    el = _elapsed(q, now)
    wk = _num(q.get("weekly")) if isinstance(q, dict) else None
    if el is None or wk is None:
        return None
    room = el - wk
    return -1 if room > PACE_SLACK else 1 if room < -PACE_SLACK else 0


def order_families(slots, quota: dict, now: float, cost_rank: dict):
    """004: inside each run of routes of one model family, put the route with the most
    live headroom first; cost_rank (Antigravity, Grok, Claude) breaks ties. Slots never
    cross a family boundary, so the role's model order (its quality) is untouched."""
    out, notes, i = list(slots), [], 0
    key_of = lambda s: (getattr(s, "family", None), s.level)
    while i < len(out):
        fam = getattr(out[i], "family", None)
        j = i + 1
        while fam and j < len(out) and key_of(out[j]) == key_of(out[i]):
            j += 1
        run = out[i:j]
        bands = [_pace_band(quota.get(s.provider), now) for s in run]
        # A route with no usable reading never moves past one that has a reading:
        # the run reorders only when every route in it is measured.
        if len(run) > 1 and None not in bands:
            def _room(s):
                q = quota.get(s.provider)
                if _hot(q):
                    return float("-inf")
                el = _elapsed(q, now)
                wk = _num(q.get("weekly")) if isinstance(q, dict) else None
                return float("-inf") if el is None or wk is None else el - wk
            rooms = {s.id: _room(s) for s in run}
            finite = [r for r in rooms.values() if math.isfinite(r)]
            wide_gap = len(finite) > 1 and (max(finite) - min(finite)) >= PACE_SLACK
            band_of = dict(zip((s.id for s in run), bands))
            if wide_gap:
                best = sorted(run, key=lambda s: (1 if band_of[s.id] == 2 else 0, -rooms[s.id], cost_rank.get(s.provider, 99)))
            else:
                best = sorted(run, key=lambda s: (band_of[s.id], cost_rank.get(s.provider, 99)))
            if best != run:
                k = next(n for n, (a, b) in enumerate(zip(best, run)) if a != b)
                notes.append(f"{fam}: {best[k].provider} before {run[k].provider} (live headroom)")
                out[i:j] = best
        i = j
    return out, notes


def reorder(slots, quota: dict, role: str, now: float):
    """Pure. slots: items with a .provider. Returns (new_slots, reason | None). Never removes a slot."""
    saved = []
    try:
        saved = list(slots)
        if not saved or not isinstance(quota, dict) or not quota:
            return saved, None
        from .config import COST_RANK
        base, fam_notes = order_families(saved, quota, now, COST_RANK)
        hot = {p: r for p, q in quota.items() if p in _FILES and (r := _hot(q))}
        pinned = {i: s for i, s in enumerate(base) if s.provider not in _FILES}
        remote = [s for s in base if s.provider in _FILES]
        out_remote = [s for s in remote if s.provider not in hot] + [s for s in remote if s.provider in hot]
        notes = []
        for p, why in hot.items():
            # moved only if some other non-local provider's slot sat after one of p's
            seen = False
            for s in remote:
                seen = seen or s.provider == p
                if seen and s.provider not in hot:
                    notes.append(f"{p} moved last: {why}")
                    break
        if role in VOLUME_ROLES and out_remote and out_remote[0].provider in quota and _ahead(quota[out_remote[0].provider], now):
            # shortcut: target needs a finite weekly reading and known elapsed week, not hot and not ahead.
            for i, s in enumerate(out_remote[1:], 1):
                q = quota.get(s.provider)
                wk = _num(q.get("weekly")) if isinstance(q, dict) else None
                el = _elapsed(q, now)
                if wk is not None and el is not None and s.provider not in hot and wk <= el + PACE_SLACK:
                    p0, q0 = out_remote[0].provider, quota[out_remote[0].provider]
                    notes.append(f"{p0} yields first place: weekly {_num(q0.get('weekly')):.0f}% used, "
                                 f"{_elapsed(q0, now):.0f}% of week gone")
                    out_remote.insert(0, out_remote.pop(i))
                    break
        it = iter(out_remote)
        out = [pinned[i] if i in pinned else next(it) for i in range(len(base))]
        if out == saved:
            return saved, None  # nothing moved: no note
        return out, "; ".join(fam_notes + notes) or None
    except Exception:  # noqa: BLE001 — reorder must never raise
        return saved, None


# --- pacing: quota.json, one entry per lane ----------------------------------------------------
# {"grok": {"pct_left": 22, "resets_at": "<ISO with offset>", "period_days": 7, "updated_at": "<ISO with offset>"}}
# Lanes are the keys an outside writer (the EA) updates: claude, gemini, agy, grok, local. Extra keys
# (claude-api: the org's API spend, no router model) are kept and never routed. Fail open: a lane with no
# usable entry keeps the order it had, and says so in the log. An entry older than 24 h still routes until
# its resets_at passes (the guard goes red instead); one that has passed or is malformed is missing data.
LANES = ("claude", "gemini", "agy", "grok", "local")
LANE_OF_STATUS_CACHE = {"anthropic": ("claude",), "antigravity": ("agy", "gemini"), "grok": ("grok",)}
_LANE_PREFIX = (("agy-claude-", "agy"), ("gemini", "gemini"), ("claude", "claude"), ("grok", "grok"),
                ("apple", "local"), ("gpt-oss", "local"))
_warned: set = set()


def lane_of(model: str) -> str | None:
    m = model.lower()
    return next((lane for prefix, lane in _LANE_PREFIX if m.startswith(prefix)), None)


def _stamp(v) -> float | None:
    """ISO string with an explicit offset -> epoch; anything else (no offset, junk) is None."""
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return None if dt.tzinfo is None else dt.timestamp()


def _iso_at(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _entry(raw, now: float, stale_h: float | None = None):
    """(entry | None, why-not). entry = pct_left, resets_at (epoch), period_days, updated_at (epoch), skip_since.
    stale_h=None: age is not judged (routing keeps an old reading until the period resets, since pct_left only
    falls inside a period, so it can under-demote but never wrongly demote; the guard judges age)."""
    if not isinstance(raw, dict):
        return None, "not an object"
    pct, period = _num(raw.get("pct_left")), _num(raw.get("period_days"))
    reset, upd = _stamp(raw.get("resets_at")), _stamp(raw.get("updated_at"))
    if pct is None or not 0 <= pct <= 100:
        return None, "pct_left is not a number from 0 to 100"
    if period is None or period <= 0:
        return None, "period_days is not a positive number"
    if reset is None:
        return None, "resets_at is not an ISO time with an offset"
    if reset <= now:
        return None, "resets_at has passed (the reading is from before the reset)"
    if upd is None:
        return None, "updated_at is not an ISO time with an offset"
    if stale_h is not None and now - upd > stale_h * 3600:
        return None, f"older than {stale_h:g} h"
    since = _stamp(raw.get("skip_since"))
    return {"pct_left": pct, "resets_at": reset, "period_days": period, "updated_at": upd,
            "skip_since": min(upd, since) if since is not None else upd}, None


def _carry_skip(old, new: dict) -> None:
    """skip_since = when a lane first read under the floor; kept while it stays there, so a status-line
    reading that moves updated_at forward does not shrink the window the guard looks back over."""
    under = lambda e: isinstance(e, dict) and _num(e.get("pct_left")) is not None and e["pct_left"] < FLOOR_PCT  # noqa: E731
    if not under(new):
        new.pop("skip_since", None)
    else:
        since = _stamp(old.get("skip_since")) or _stamp(old.get("updated_at")) if under(old) else None
        new["skip_since"] = _iso_at(min(since, _stamp(new.get("updated_at")) or since)) if since else new.get("updated_at")


def _merged(now: float, path=None, state_dir=None) -> dict:
    """The file's entries (kept as written), a lane replaced by a status-line reading when that is newer."""
    raw: dict = {}
    try:
        data = json.loads(Path(path or PACING_FILE).read_text())
        raw = data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — a missing or corrupt file is "no data", never an error
        pass
    for provider, q in (read(state_dir, now) if state_dir is not None else read()).items():
        wk, at = _num(q.get("weekly")), _num(q.get("weekly_reset_at"))
        if wk is None or at is None:
            continue
        seen = now - q["age_s"]
        for lane in LANE_OF_STATUS_CACHE.get(provider, ()):
            prev = raw.get(lane)
            old = _stamp(prev.get("updated_at")) if isinstance(prev, dict) else None
            if old is None or seen > old:
                raw[lane] = {"pct_left": round(100 - wk, 1), "resets_at": _iso_at(at), "period_days": 7,
                             "updated_at": _iso_at(seen), "source": "statusline-cache"}
                _carry_skip(prev, raw[lane])
    for lane, e in raw.items():
        if isinstance(e, dict):
            _carry_skip(e, e)  # a file entry under the floor gets its skip_since persisted by the next check()
    return raw


def load_pacing(now: float | None = None, path=None, state_dir=None) -> tuple[dict, dict]:
    """(entries, why_missing) by lane, never raises. The file is the base; a status-line cache
    (read() above) replaces a lane's entry when its reading is newer, so Claude, Antigravity and
    Grok fill themselves wherever a poller runs and an outside writer covers the rest."""
    now = time.time() if now is None else now
    entries, why = {}, {}
    for lane, r in _merged(now, path, state_dir).items():
        e, bad = _entry(r, now)
        if e:
            entries[lane] = e
        else:
            why[lane] = bad
    return entries, why


def pace_of(e: dict, now: float) -> float:
    """Share of the period still ahead, 0-100: days_left / period_days * 100."""
    return max(0.0, min(100.0, (e["resets_at"] - now) / 86400 / e["period_days"] * 100))


def state_of(e: dict, now: float, floor: float | None = None) -> str:
    """skip (below the floor) | ahead (burning faster than the days left allow) | ok."""
    floor = FLOOR_PCT if floor is None else floor
    return "skip" if e["pct_left"] < floor else "ahead" if e["pct_left"] < pace_of(e, now) else "ok"


def pace_order(slots, entries: dict, now: float, floor: float | None = None, eligible=None):
    """Pure. Returns (new_slots, info). A lane ahead of pace goes to the end of the order (the furthest over pace last); a lane below
    the floor is dropped, unless nothing eligible would be left (then it stays and info['only_lane'] names it).
    Lanes with no entry keep their place (info['missing']). info['lanes'] has pct_left, pace and state per lane."""
    saved = list(slots)
    info = {"lanes": {}, "missing": [], "skipped": [], "only_lane": [], "notes": []}
    try:
        for lane in sorted({lane_of(s.model) for s in saved} - {None}):
            e = entries.get(lane)
            if e is None:
                info["missing"].append(lane)
                continue
            info["lanes"][lane] = {"pct_left": e["pct_left"], "pace": round(pace_of(e, now), 1), "state": state_of(e, now, floor)}
        skip = {lane for lane, v in info["lanes"].items() if v["state"] == "skip"}
        left = [s for s in saved if lane_of(s.model) not in skip]
        if skip and not any(eligible is None or eligible(s) for s in left):
            info["only_lane"], left, skip = sorted(skip), saved, set()
        info["skipped"] = sorted(skip)
        ahead = {lane for lane, v in info["lanes"].items() if v["state"] == "ahead"}
        # Demoted lanes go last, the one furthest over pace at the very end.
        first = {lane: next(i for i, s in enumerate(left) if lane_of(s.model) == lane) for lane in ahead}
        by_overshoot = sorted(ahead, key=lambda lane: (info["lanes"][lane]["pace"] - info["lanes"][lane]["pct_left"], first[lane]))
        out = [s for s in left if lane_of(s.model) not in ahead] + [s for lane in by_overshoot for s in left if lane_of(s.model) == lane]
        for lane, v in info["lanes"].items():
            if lane in skip:
                info["notes"].append(f"{lane} skipped: {v['pct_left']:g}% left is under the {FLOOR_PCT if floor is None else floor:g}% floor")
            elif lane in info["only_lane"]:
                info["notes"].append(f"{lane} only lane left, used anyway: {v['pct_left']:g}% left")
            elif lane in ahead:
                info["notes"].append(f"{lane} moved last: {v['pct_left']:g}% left, pace {v['pace']:g}%")
        return out, info
    except Exception:  # noqa: BLE001 — pacing must never raise
        log.exception("pacing failed; order unchanged")
        return saved, {"lanes": {}, "missing": [], "skipped": [], "only_lane": [], "notes": []}


def warn_once(key: str, msg: str) -> None:
    """One warning per process per key: the MCP server is long-lived, a warning per call would flood the log."""
    if key not in _warned:
        _warned.add(key)
        log.warning(msg)


def check(now: float | None = None, path=None, state_dir=None, log_path=None, heartbeat_dir=None, write=True) -> list:
    """The guard. Writes the merged entries back to the quota file (so a status-line reading refreshes
    its lane), then returns the problems: an entry older than PACING_STALE_H, or a lane under the floor
    that a delegation since the reading still used without being its only lane. Also writes the
    ops-heartbeat file (status ok | fail) that feed-sla judges. Never raises."""
    now = time.time() if now is None else now
    path = Path(path or PACING_FILE)
    problems: list = []
    try:
        raw = _merged(now, path, state_dir)
        if write and raw:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(raw, indent=2) + "\n")
            os.replace(tmp, path)
        if not raw:
            problems.append(f"no quota entries (file {path} missing or empty)")
        for lane, r in raw.items():
            upd = _stamp(r.get("updated_at")) if isinstance(r, dict) else None
            if upd is None or now - upd > PACING_STALE_H * 3600:
                problems.append(f"{lane}: entry older than {PACING_STALE_H:g} h or has no updated_at")
        skipped = {}
        for lane, r in raw.items():
            e, _ = _entry(r, now)
            if e and state_of(e, now) == "skip":
                skipped[lane] = e["skip_since"]
        if skipped:
            for line in Path(log_path or _default_log()).read_text().splitlines()[-5000:]:
                try:
                    rec = json.loads(line)
                    lane, ts = lane_of(rec.get("model") or ""), _stamp(rec.get("ts"))
                except Exception:  # noqa: BLE001 — one bad line must not hide the rest
                    continue
                only = ((rec.get("pacing") or {}).get("only_lane") or []) if isinstance(rec, dict) else []
                if lane in skipped and ts and ts > skipped[lane] and lane not in only:
                    problems.append(f"{lane}: skipped (under {FLOOR_PCT:g}% left) but still used at {rec['ts']} by {rec.get('role')}")
                    break
    except FileNotFoundError:
        pass  # no delegation log yet: nothing was used
    except Exception as e:  # noqa: BLE001
        problems.append(f"check failed: {type(e).__name__}")
    try:
        hb = Path(heartbeat_dir or HEARTBEAT_DIR)
        hb.mkdir(parents=True, exist_ok=True)
        (hb / "brain-router-quota.json").write_text(json.dumps({
            "job": "brain-router-quota", "status": "fail" if problems else "ok",
            "note": "; ".join(problems) or "every quota entry is fresh; no skipped provider in use",
            "ts": datetime.fromtimestamp(now, timezone.utc).isoformat()}))
    except OSError:
        problems.append("heartbeat not written")
    return problems


def _default_log() -> Path:
    return Path.home() / ".local" / "state" / "brain-router-delegations.jsonl"
