"""Policy guard wiring for Brain Router workers and PATH-first command shims.

Offline: uses synthetic `rig-policy` executables and temp binaries; no model calls
and no personal paths or policy files.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from mcp_brain_router import backends, guard
from mcp_brain_router.guard import policy_shim

CANARY = "rig-policy-canary"


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _fake_rig_policy(bin_dir: Path, record_file: Optional[Path] = None, exit_code: Optional[int] = None) -> Path:
    """Create a synthetic `rig-policy` executable that denies any input mentioning CANARY."""
    rec_literal = repr(str(record_file)) if record_file else "None"
    forced_literal = repr(exit_code)
    script = f"""#!/usr/bin/python3
import json, os, sys

raw = sys.stdin.read()
rec_path = {rec_literal}
if rec_path:
    with open(rec_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{
            "argv": sys.argv[1:],
            "stdin": raw,
            "env_keys": sorted(os.environ.keys()),
            "path": os.environ.get("PATH", ""),
            "home": os.environ.get("HOME", ""),
        }}) + "\\n")

forced = {forced_literal}
if forced is not None:
    if forced == 2:
        sys.stderr.write("Blocked: forced deny\\n")
    sys.exit(forced)

if {CANARY!r} in raw:
    reason = "Blocked: canary target matched"
    sys.stdout.write(json.dumps({{"decision": "deny", "reason": reason}}) + "\\n")
    sys.stderr.write(reason + "\\n")
    sys.exit(2)

sys.stdout.write(json.dumps({{"decision": "allow", "reason": ""}}) + "\\n")
sys.exit(0)
"""
    return _write_exec(bin_dir / "rig-policy", script)


def _fake_cmd(bin_dir: Path, name: str, marker: Path) -> Path:
    script = f"""#!/bin/sh
printf '%s\\n' "$*" >> {str(marker)!r}
exit 0
"""
    return _write_exec(bin_dir / name, script)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(state))
    monkeypatch.setenv("SENTINEL_SECRET", "must-not-leak")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    return {"home": home, "state": state, "tmp": tmp_path}


def _read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---- Claude write worker settings -----------------------------------------


def test_claude_write_worker_replaces_safe_mode_and_denies_canary_via_hook(isolated_env, monkeypatch):
    bin_dir = isolated_env["tmp"] / "policy-bin"
    records = isolated_env["tmp"] / "calls.jsonl"
    fake_pol = _fake_rig_policy(bin_dir, records)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["env"] = dict(kw["env"])
        return subprocess.CompletedProcess(argv, 0, '{"result": "ok", "usage": {}}', "")

    monkeypatch.setattr(backends, "_run_provider", fake_run)
    res = backends.call_anthropic_agentic("task", "claude-sonnet-5", cwd=str(isolated_env["tmp"]), tools="write")

    assert res["policy_guard"] == "rig-policy"
    argv = seen["argv"]
    assert "--safe-mode" not in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--disallowedTools") + 1] == backends.CLAUDE_DENY_RESET_HARD
    assert argv[argv.index("--allowedTools") + 1] == "Read,Edit,Write,Bash"
    assert seen["env"]["BRAIN_ROUTER_JOB"] == "1"
    assert seen["env"]["PATH"].startswith(str(isolated_env["state"] / "guard-bin"))

    settings_path = Path(argv[argv.index("--settings") + 1])
    assert settings_path.is_file()
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    groups = {g["matcher"]: g["hooks"][0]["command"] for g in settings["hooks"]["PreToolUse"]}
    assert set(groups) == {"Bash", "Write|Edit|MultiEdit|NotebookEdit", "mcp__.*"}
    assert str(fake_pol) in groups["Bash"]

    # Execute the generated PreToolUse hook command against a canary action.
    canary_payload = json.dumps({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": f"rm -rf /tmp/{CANARY}/file"},
        "cwd": str(isolated_env["tmp"]),
        "session_id": "s1",
    })
    blocked = subprocess.run(
        groups["Bash"],
        shell=True,
        input=canary_payload,
        capture_output=True,
        text=True,
        env={"HOME": str(isolated_env["home"]), "PATH": "/usr/bin:/bin", "SENTINEL_SECRET": "leak"},
    )
    assert blocked.returncode == 2
    assert blocked.stdout == ""
    assert "Blocked: canary" in blocked.stderr

    # Non-canary command is allowed through the same hook.
    ok_payload = json.dumps({
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "ls -la"},
        "cwd": str(isolated_env["tmp"]),
        "session_id": "s1",
    })
    allowed = subprocess.run(
        groups["Bash"],
        shell=True,
        input=ok_payload,
        capture_output=True,
        text=True,
        env={"HOME": str(isolated_env["home"]), "PATH": "/usr/bin:/bin", "SENTINEL_SECRET": "leak"},
    )
    assert allowed.returncode == 0
    assert allowed.stdout == ""

    recs = _read_records(records)
    assert len(recs) == 2
    assert recs[0]["argv"] == ["check", "--tool-path", "router"]
    assert "SENTINEL_SECRET" not in recs[0]["env_keys"]
    assert recs[0]["path"] == "/usr/bin:/bin"
    assert recs[0]["home"] == str(isolated_env["home"])


def test_claude_write_worker_finds_rig_policy_in_home_local_bin(isolated_env, monkeypatch):
    local_bin = isolated_env["home"] / ".local" / "bin"
    fake_pol = _fake_rig_policy(local_bin)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0, '{"result": "ok"}', "")

    monkeypatch.setattr(backends, "_run_provider", fake_run)
    res = backends.call_anthropic_agentic("task", "claude-sonnet-5", cwd=str(isolated_env["tmp"]), tools="write")

    assert res["policy_guard"] == "rig-policy"
    assert "--safe-mode" not in seen["argv"]
    settings = json.loads(Path(seen["argv"][seen["argv"].index("--settings") + 1]).read_text(encoding="utf-8"))
    assert str(fake_pol) in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def test_claude_write_worker_starts_normally_without_rig_policy(isolated_env, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0, '{"result": "started"}', "")

    monkeypatch.setattr(backends, "_run_provider", fake_run)
    res = backends.call_anthropic_agentic("task", "claude-sonnet-5", cwd=str(isolated_env["tmp"]), tools="write")

    assert res["content"] == "started"
    assert "unavailable" in res["policy_guard"]
    assert "--safe-mode" in seen["argv"]
    assert "--settings" not in seen["argv"]
    assert "--setting-sources" not in seen["argv"]


def test_claude_write_worker_refuses_without_rig_policy_when_fail_closed(isolated_env, monkeypatch):
    monkeypatch.setattr(policy_shim, "FAIL_CLOSED", True)
    with pytest.raises(backends.BackendError, match="rig-policy") as exc:
        backends.call_anthropic_agentic("task", "claude-sonnet-5", cwd=str(isolated_env["tmp"]), tools="write")
    assert exc.value.failure_kind == "configuration_error"


@pytest.mark.parametrize("tools", ["none", "read"])
def test_claude_non_write_workers_keep_safe_mode(isolated_env, monkeypatch, tools):
    bin_dir = isolated_env["tmp"] / "policy-bin"
    _fake_rig_policy(bin_dir)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0, '{"result": "ok"}', "")

    monkeypatch.setattr(backends, "_run_provider", fake_run)
    res = backends.call_anthropic_agentic("task", "claude-sonnet-5", cwd=str(isolated_env["tmp"]), tools=tools)
    assert "--safe-mode" in seen["argv"]
    assert "--settings" not in seen["argv"]
    assert "policy_guard" not in res


def test_claude_hook_maps_evaluator_error_by_fail_closed(isolated_env):
    bin_dir = isolated_env["tmp"] / "policy-bin"
    fake_pol = _fake_rig_policy(bin_dir, exit_code=3)

    open_cmd = policy_shim.claude_hook_command(str(fake_pol), fail_closed=False)
    r_open = subprocess.run(open_cmd, shell=True, input="{}", capture_output=True, text=True)
    assert r_open.returncode == 0
    assert r_open.stdout == ""
    assert "allowing (shadow)" in r_open.stderr

    closed_cmd = policy_shim.claude_hook_command(str(fake_pol), fail_closed=True)
    r_closed = subprocess.run(closed_cmd, shell=True, input="{}", capture_output=True, text=True)
    assert r_closed.returncode == 2
    assert r_closed.stdout == ""
    assert "blocked" in r_closed.stderr


def test_claude_hook_passes_rig_host_when_set(isolated_env):
    bin_dir = isolated_env["tmp"] / "policy-bin"
    records = isolated_env["tmp"] / "host.jsonl"
    fake_pol = _fake_rig_policy(bin_dir, records)
    cmd = policy_shim.claude_hook_command(str(fake_pol), fail_closed=False)
    r = subprocess.run(
        cmd,
        shell=True,
        input='{"tool_name":"mcp__mail__send_message","tool_input":{}}',
        capture_output=True,
        text=True,
        env={"HOME": str(isolated_env["home"]), "PATH": "/usr/bin:/bin", "RIG_HOST": "testbox"},
    )
    assert r.returncode == 0
    recs = _read_records(records)
    assert "RIG_HOST" in recs[0]["env_keys"]


# ---- PATH-first command shims ---------------------------------------------


def test_guard_dir_installs_all_available_guarded_shims(isolated_env, monkeypatch):
    fake_bins = isolated_env["tmp"] / "real-bins"
    marker = isolated_env["tmp"] / "ran.log"
    for name in guard.GUARDED_COMMANDS:
        _fake_cmd(fake_bins, name, marker)
    monkeypatch.setenv("PATH", f"{fake_bins}:/usr/bin:/bin")

    gdir = Path(guard.guard_dir())
    for name in ("git", *guard.GUARDED_COMMANDS):
        shim = gdir / name
        assert shim.is_file() and os.access(shim, os.X_OK), name
    assert (gdir / "_rig_policy_shim.py").is_file()


@pytest.mark.parametrize("cmd_name", guard.GUARDED_COMMANDS)
def test_command_shim_blocks_canary_allows_safe_and_is_inert_without_job_env(isolated_env, monkeypatch, cmd_name):
    fake_bins = isolated_env["tmp"] / "real-bins"
    policy_bins = isolated_env["tmp"] / "policy-bin"
    marker = isolated_env["tmp"] / f"{cmd_name}.log"
    records = isolated_env["tmp"] / f"{cmd_name}.jsonl"
    real = _fake_cmd(fake_bins, cmd_name, marker)
    _fake_rig_policy(policy_bins, records)

    shim_dir = isolated_env["state"] / "guard-bin"
    shim = guard.install_policy_shim(shim_dir, cmd_name, str(real))
    env_job = {
        "HOME": str(isolated_env["home"]),
        "PATH": f"{shim_dir}:{policy_bins}:/usr/bin:/bin",
        "BRAIN_ROUTER_JOB": "1",
        "SENTINEL_SECRET": "secret",
    }

    # Blocked canary: real binary never runs.
    r_block = subprocess.run([str(shim), "purge", CANARY], capture_output=True, text=True, env=env_job)
    assert r_block.returncode == 2
    assert "Blocked: canary" in r_block.stderr
    assert not marker.exists()

    recs = _read_records(records)
    assert recs[0]["argv"] == ["check", "--tool-path", "router"]
    assert "SENTINEL_SECRET" not in recs[0]["env_keys"]
    payload = json.loads(recs[0]["stdin"])
    assert payload["tool"] == "Bash"
    assert cmd_name in payload["input"]["command"] and CANARY in payload["input"]["command"]

    # Allowed command: execs real binary.
    r_ok = subprocess.run([str(shim), "status"], capture_output=True, text=True, env=env_job)
    assert r_ok.returncode == 0
    assert marker.read_text(encoding="utf-8").splitlines() == ["status"]

    # Absent rig-policy: execs real binary normally.
    env_no_policy = {
        "HOME": str(isolated_env["home"]),
        "PATH": f"{shim_dir}:/usr/bin:/bin",
        "BRAIN_ROUTER_JOB": "1",
    }
    r_absent = subprocess.run([str(shim), "purge", CANARY], capture_output=True, text=True, env=env_no_policy)
    assert r_absent.returncode == 0
    assert len(marker.read_text(encoding="utf-8").splitlines()) == 2

    # Inert when BRAIN_ROUTER_JOB is unset: never calls rig-policy.
    before_calls = len(_read_records(records))
    env_inert = {"HOME": str(isolated_env["home"]), "PATH": f"{shim_dir}:{policy_bins}:/usr/bin:/bin"}
    r_inert = subprocess.run([str(shim), "purge", CANARY], capture_output=True, text=True, env=env_inert)
    assert r_inert.returncode == 0
    assert len(_read_records(records)) == before_calls


def test_git_shim_checks_reset_hard_first_and_policy_second(isolated_env, monkeypatch):
    real_git = guard.find_real_git()
    if real_git is None:
        pytest.skip("git not installed")
    policy_bins = isolated_env["tmp"] / "policy-bin"
    records = isolated_env["tmp"] / "git-calls.jsonl"
    _fake_rig_policy(policy_bins, records)

    repo = isolated_env["tmp"] / "repo"
    repo.mkdir()
    subprocess.run([real_git, "-C", str(repo), "init", "-q"], check=True)
    shim_dir = isolated_env["state"] / "guard-bin"
    git_shim = guard.install_shim(shim_dir, real_git)
    env_job = {
        "HOME": str(isolated_env["home"]),
        "PATH": f"{shim_dir}:{policy_bins}:/usr/bin:/bin",
        "BRAIN_ROUTER_JOB": "1",
    }

    # reset --hard returns 126 BEFORE rig-policy is consulted.
    r_hard = subprocess.run([str(git_shim), "reset", "--hard"], cwd=repo, capture_output=True, text=True, env=env_job)
    assert r_hard.returncode == 126
    assert "git reset --hard is blocked" in r_hard.stderr
    assert _read_records(records) == []

    # Other git commands with canary reach rig-policy and exit 2 when denied.
    r_push = subprocess.run(
        [str(git_shim), "push", "--force", "origin", CANARY],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env_job,
    )
    assert r_push.returncode == 2
    assert "Blocked: canary" in r_push.stderr
    assert len(_read_records(records)) == 1
    assert _read_records(records)[0]["argv"] == ["check", "--tool-path", "router"]

    # Inert without BRAIN_ROUTER_JOB.
    env_inert = {"HOME": str(isolated_env["home"]), "PATH": f"{shim_dir}:{policy_bins}:/usr/bin:/bin"}
    r_ok = subprocess.run([str(git_shim), "status"], cwd=repo, capture_output=True, text=True, env=env_inert)
    assert r_ok.returncode == 0
    assert len(_read_records(records)) == 1


def test_git_shim_upgrades_legacy_shim_without_policy_chain(isolated_env):
    real_git = guard.find_real_git()
    if real_git is None:
        pytest.skip("git not installed")
    shim_dir = isolated_env["state"] / "guard-bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    legacy = shim_dir / "git"
    legacy.write_text(f"#!/usr/bin/env python3\n# Brain Router jobs\nREAL_GIT = {real_git!r}\n", encoding="utf-8")
    legacy.chmod(0o755)

    upgraded = guard.install_shim(shim_dir, real_git)
    text = upgraded.read_text(encoding="utf-8")
    assert "@RIG_POLICY_CHAIN@" in text
    assert f"REAL_GIT = {real_git!r}" in text


def test_check_command_error_respects_fail_closed(isolated_env, monkeypatch, capsys):
    bin_dir = isolated_env["tmp"] / "policy-bin"
    fake_pol = _fake_rig_policy(bin_dir, exit_code=3)

    monkeypatch.setattr(policy_shim, "FAIL_CLOSED", False)
    assert policy_shim.check_command("rm", ["-rf", "x"], rig_policy_bin=str(fake_pol)) == 0
    assert "allowing (shadow)" in capsys.readouterr().err

    monkeypatch.setattr(policy_shim, "FAIL_CLOSED", True)
    assert policy_shim.check_command("rm", ["-rf", "x"], rig_policy_bin=str(fake_pol)) == 2
    assert "blocked" in capsys.readouterr().err


def test_find_real_bin_skips_installed_policy_shim(isolated_env, monkeypatch):
    fake_bins = isolated_env["tmp"] / "real-bins"
    marker = isolated_env["tmp"] / "m.log"
    real = _fake_cmd(fake_bins, "rclone", marker)
    shim_dir = isolated_env["state"] / "guard-bin"
    guard.install_policy_shim(shim_dir, "rclone", str(real))

    monkeypatch.setenv("PATH", f"{shim_dir}:{fake_bins}")
    assert guard.find_real_bin("rclone") == os.path.realpath(real)
