#!/usr/bin/env python3
"""Brain Router policy shim: evaluates commands through `rig-policy`.

Standalone, stdlib-only. Installed by `guard/__init__.py` as PATH-first shims
for `GUARDED_COMMANDS` (`gh`, `gws`, `rclone`, `rm`, `curl`) with `REAL_BIN` and
`CMD_NAME` baked at install time, and imported by `guard/__init__.py` (and the
chained `git` shim) for Claude PreToolUse settings and `rig-policy` evaluation.

Behaviour:
  * `BRAIN_ROUTER_JOB` unset -> exec the real binary untouched (inert).
  * `rig-policy` absent (not on PATH or in `~/.local/bin`) -> allow and exec real binary.
  * `rig-policy check --tool-path router` exit 2 -> print reason to stderr, exit 2.
  * `rig-policy check --tool-path router` exit 0 -> allow and exec real binary.
  * exit 3, spawn error, or timeout -> follow `FAIL_CLOSED` (False in shadow mode).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from typing import Dict, List, Optional, Sequence

# Replaced by guard/__init__.py when installing a per-command shim.
REAL_BIN = "@REAL_BIN@"
CMD_NAME = "@CMD_NAME@"

# Shadow mode: fail open on missing/broken evaluator. Flipped in a follow-up PR.
FAIL_CLOSED = False

JOB_ENV = "BRAIN_ROUTER_JOB"
POLICY_CMD = "rig-policy"
TOOL_PATH = "router"
CHECK_TIMEOUT_SECONDS = 15
_FALLBACK_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin")


def find_rig_policy(exclude_dir: Optional[str] = None) -> Optional[str]:
    """Return the absolute path to `rig-policy` on PATH or in `~/.local/bin`, else None."""
    excl = os.path.realpath(exclude_dir) if exclude_dir else None
    seen = set()
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    home_bin = os.path.join(os.path.expanduser("~"), ".local", "bin")
    dirs.append(home_bin)
    for d in dirs:
        if d in seen:
            continue
        seen.add(d)
        try:
            if excl and os.path.realpath(d) == excl:
                continue
        except OSError:
            continue
        cand = os.path.join(d, POLICY_CMD)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return os.path.abspath(cand)
    return None


def find_real_bin(cmd_name: str, exclude_dir: Optional[str] = None) -> Optional[str]:
    """Return the absolute path to the real `cmd_name`, skipping `exclude_dir` and our shims."""
    me = os.path.realpath(__file__)
    excl = os.path.realpath(exclude_dir) if exclude_dir else None
    seen = set()
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    dirs.extend(_FALLBACK_DIRS)
    for d in dirs:
        if d in seen:
            continue
        seen.add(d)
        cand = os.path.join(d, cmd_name)
        if not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            continue
        try:
            real = os.path.realpath(cand)
        except OSError:
            continue
        if real == me:
            continue
        if excl and os.path.dirname(real) == excl:
            continue
        if _is_policy_shim(real):
            continue
        return real
    return None


def _is_policy_shim(path: str) -> bool:
    """True when `path` is an installed copy of this policy shim."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(800)
    except OSError:
        return False
    return "Brain Router policy shim" in head and "REAL_BIN" in head


def _clean_env() -> Dict[str, str]:
    env = {
        "HOME": os.environ.get("HOME") or os.path.expanduser("~"),
        "PATH": "/usr/bin:/bin",
    }
    rig_host = os.environ.get("RIG_HOST")
    if rig_host:
        env["RIG_HOST"] = rig_host
    return env


def check_command(
    cmd_name: str,
    args: Sequence[str],
    *,
    rig_policy_bin: Optional[str] = None,
    cwd: Optional[str] = None,
) -> int:
    """Evaluate `[cmd_name, *args]` through `rig-policy check --tool-path router`.

    Returns 0 to allow, 2 to deny (with the denial message written to stderr).
    """
    policy_bin = rig_policy_bin
    if policy_bin is None:
        policy_bin = find_rig_policy(exclude_dir=os.path.dirname(os.path.realpath(__file__)))
    if not policy_bin:
        return 0

    payload = {
        "tool": "Bash",
        "input": {"command": shlex.join([cmd_name, *args])},
        "cwd": cwd if cwd is not None else os.getcwd(),
        "session": os.environ.get("RIG_SESSION_ID", ""),
    }
    try:
        result = subprocess.run(
            [policy_bin, "check", "--tool-path", TOOL_PATH],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=_clean_env(),
            timeout=CHECK_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if FAIL_CLOSED:
            sys.stderr.write(f"rig-policy shim: evaluator failed ({type(exc).__name__}); blocked\n")
            return 2
        sys.stderr.write(
            f"rig-policy shim: evaluator failed ({type(exc).__name__}); allowing (shadow)\n"
        )
        return 0

    if result.returncode == 2:
        msg = (result.stderr or "").strip()
        if not msg and result.stdout:
            try:
                msg = str(json.loads(result.stdout).get("reason") or "").strip()
            except (ValueError, AttributeError):
                msg = ""
        sys.stderr.write((msg or f"rig-policy denied {cmd_name}") + "\n")
        return 2
    if result.returncode == 0:
        return 0

    if FAIL_CLOSED:
        sys.stderr.write(f"rig-policy shim: rig-policy exited {result.returncode}; blocked\n")
        return 2
    sys.stderr.write(
        f"rig-policy shim: rig-policy exited {result.returncode}; allowing (shadow)\n"
    )
    return 0


def claude_hook_command(rig_policy_bin: str, *, fail_closed: Optional[bool] = None) -> str:
    """Shell command for Claude Code PreToolUse hooks invoking `rig-policy`."""
    closed = FAIL_CLOSED if fail_closed is None else fail_closed
    quoted = shlex.quote(rig_policy_bin)
    if closed:
        fallback = 'echo "rig-policy router hook exited $rc; blocked" >&2; exit 2'
    else:
        fallback = 'echo "rig-policy router hook exited $rc; allowing (shadow)" >&2; exit 0'
    return (
        'if [ -n "${RIG_HOST:-}" ]; then '
        'env -i HOME="${HOME:-}" PATH=/usr/bin:/bin RIG_HOST="$RIG_HOST" '
        f"{quoted} check --tool-path {TOOL_PATH} >/dev/null; "
        "else "
        'env -i HOME="${HOME:-}" PATH=/usr/bin:/bin '
        f"{quoted} check --tool-path {TOOL_PATH} >/dev/null; "
        "fi; "
        "rc=$?; "
        f'case "$rc" in 0|2) exit "$rc" ;; *) {fallback} ;; esac'
    )


def claude_settings(rig_policy_bin: str, *, fail_closed: Optional[bool] = None) -> Dict[str, object]:
    """Return a Claude Code `--settings` payload gating Bash, file edits, and MCP tools."""
    hook: List[Dict[str, object]] = [
        {
            "type": "command",
            "command": claude_hook_command(rig_policy_bin, fail_closed=fail_closed),
            "timeout": CHECK_TIMEOUT_SECONDS,
        }
    ]
    return {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": hook},
                {"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": hook},
                {"matcher": "mcp__.*", "hooks": hook},
            ]
        }
    }


def _resolve_baked_real(cmd_name: str) -> Optional[str]:
    if os.path.isabs(REAL_BIN) and os.access(REAL_BIN, os.X_OK) and os.path.isfile(REAL_BIN):
        return REAL_BIN
    return find_real_bin(cmd_name, exclude_dir=os.path.dirname(os.path.realpath(__file__)))


def main(argv: Sequence[str]) -> int:
    prog = os.path.basename(argv[0]) if argv else "policy_shim.py"
    if not CMD_NAME.startswith("@"):
        cmd_name = CMD_NAME
        cmd_args = list(argv[1:])
    elif prog in ("policy_shim.py", "policy_shim"):
        if len(argv) < 2:
            sys.stderr.write("usage: policy_shim.py <command> [args...]\n")
            return 2
        cmd_name = os.path.basename(argv[1])
        cmd_args = list(argv[2:])
    else:
        cmd_name = prog
        cmd_args = list(argv[1:])

    real_bin = _resolve_baked_real(cmd_name)
    if not real_bin:
        sys.stderr.write(f"rig-policy shim: real binary not found for {cmd_name}\n")
        return 127

    if os.environ.get(JOB_ENV) and check_command(cmd_name, cmd_args) == 2:
        return 2
    os.execv(real_bin, [real_bin, *cmd_args])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
