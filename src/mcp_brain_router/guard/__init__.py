"""Job guard: PATH-first shims for `git reset --hard` and `rig-policy` in router jobs.

`apply(env)` is called last by every provider env builder in backends.py. It sets
BRAIN_ROUTER_JOB=1 and puts the shim directory first on PATH. The `git` shim keeps
its `reset --hard` refusal (exit 126) first and asks `rig-policy` second; the other
command shims (`gh`, `gws`, `rclone`, `rm`, `curl`) ask `rig-policy` via policy_shim.py.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Optional

from . import policy_shim

JOB_ENV = "BRAIN_ROUTER_JOB"
GUARDED_COMMANDS = ("gh", "gws", "rclone", "rm", "curl")
_TEMPLATE = Path(__file__).with_name("git_shim.py")
_POLICY_TEMPLATE = Path(__file__).with_name("policy_shim.py")
_POLICY_MOD_NAME = "_rig_policy_shim.py"
_POLICY_CHAIN_MARKER = "# @RIG_POLICY_CHAIN@"
_PLACEHOLDER = "@REAL_GIT@"
_REAL_BIN_PLACEHOLDER = "@REAL_BIN@"
_CMD_NAME_PLACEHOLDER = "@CMD_NAME@"
_FALLBACKS = ("/usr/bin/git", "/bin/git", "/usr/local/bin/git", "/opt/homebrew/bin/git")

find_rig_policy = policy_shim.find_rig_policy
find_real_bin = policy_shim.find_real_bin


def _state_dir() -> Path:
    env = os.getenv("BRAIN_ROUTER_STATE_DIR")  # same root as jobs.py
    return Path(env) if env else Path.home() / ".local" / "state" / "mcp-brain-router"


def _is_our_shim(path: str) -> bool:
    """True when `path` is this guard's script, so it can never be baked as REAL_GIT."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(800)
    except OSError:
        return False
    return "Brain Router jobs" in head and "REAL_GIT" in head


def _baked_real_git(target: Path) -> Optional[str]:
    """The absolute git path already baked into an installed shim, if any."""
    try:
        if not target.is_file():
            return None
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    if "@REAL_GIT@" in text:
        return None
    for line in text.splitlines():
        if line.startswith("REAL_GIT = "):
            raw = line.split("=", 1)[1].strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
                return raw[1:-1]
            return None
    return None


def _ensure_exec(target: Path) -> None:
    try:
        if not os.access(target, os.X_OK):
            os.chmod(target, 0o755)
    except OSError:
        pass


def find_real_git(exclude_dir: Optional[str] = None) -> Optional[str]:
    """Absolute path of the real git, skipping `exclude_dir` (the shim dir) on PATH."""
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                           if p and not (exclude_dir and os.path.realpath(p) == os.path.realpath(exclude_dir)))
    found = shutil.which("git", path=path) if path else None
    for cand in ([found] if found else []) + list(_FALLBACKS):
        if not cand or not os.path.isabs(cand) or not os.access(cand, os.X_OK):
            continue
        real = os.path.realpath(cand)
        if exclude_dir and os.path.dirname(real) == os.path.realpath(exclude_dir):
            continue
        if _is_our_shim(real):
            continue
        return real
    return None


def _write_atomic(target: Path, body: str, mode: int = 0o755) -> Path:
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == body:
            if mode & 0o111:
                _ensure_exec(target)
            return target
    except OSError:
        pass
    tmp = target.parent / f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, target)
    return target


def _baked_assignment(target: Path, name: str) -> Optional[str]:
    try:
        if not target.is_file():
            return None
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    prefix = f"{name} = "
    for line in text.splitlines():
        if line.startswith(prefix):
            raw = line.split("=", 1)[1].strip()
            try:
                val = ast.literal_eval(raw)
            except (ValueError, SyntaxError):
                return None
            return val if isinstance(val, str) and not val.startswith("@") else None
    return None


def _git_policy_chain_snippet() -> str:
    if policy_shim.FAIL_CLOSED:
        fallback = (
            'sys.stderr.write(f"git shim: policy check failed ({type(exc).__name__}); blocked\\n")\n'
            "        return 2\n"
        )
    else:
        fallback = (
            'sys.stderr.write(f"git shim: policy check failed ({type(exc).__name__}); '
            'allowing (shadow)\\n")\n'
            "        return 0\n"
        )
    return (
        f"\n{_POLICY_CHAIN_MARKER}\n"
        "def _check_policy(args):\n"
        "    import importlib.util\n"
        f"    mod_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), {_POLICY_MOD_NAME!r})\n"
        "    try:\n"
        '        spec = importlib.util.spec_from_file_location("_rig_policy_shim", mod_path)\n'
        "        if spec is None or spec.loader is None:\n"
        '            raise ImportError(f"cannot load {mod_path}")\n'
        "        mod = importlib.util.module_from_spec(spec)\n"
        "        spec.loader.exec_module(mod)\n"
        '        return mod.check_command("git", args)\n'
        "    except Exception as exc:\n"
        f"        {fallback}"
        "\n\n"
    )


def install_shim(directory: Path, real_git: str) -> Path:
    """Write `<directory>/git` (reset --hard guard + rig-policy chain) and helper atomically.

    A shim that already matches the current template and `real_git` is kept without
    rewriting (seatbelt denies temp writes in read-only dirs).
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    mod_body = _POLICY_TEMPLATE.read_text(encoding="utf-8")
    _write_atomic(directory / _POLICY_MOD_NAME, mod_body, mode=0o644)

    target = directory / "git"
    raw = _TEMPLATE.read_text(encoding="utf-8")
    body = raw.replace(f'REAL_GIT = "{_PLACEHOLDER}"', f"REAL_GIT = {real_git!r}", 1)
    marker_target = "\n\ndef main(argv):"
    exec_target = "    os.execv(git, [git, *args])"
    if marker_target not in body or exec_target not in body:
        raise ValueError("git_shim.py layout changed; cannot chain policy shim")
    body = body.replace(marker_target, _git_policy_chain_snippet() + "def main(argv):", 1)
    body = body.replace(
        exec_target,
        '    if os.environ.get("BRAIN_ROUTER_JOB") and _check_policy(args) == 2:\n'
        "        return 2\n"
        "    os.execv(git, [git, *args])",
        1,
    )
    return _write_atomic(target, body, mode=0o755)


def install_policy_shim(directory: Path, cmd_name: str, real_bin: str) -> Path:
    """Write `<directory>/<cmd_name>` wrapping `real_bin` through `rig-policy`."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = (
        _POLICY_TEMPLATE.read_text(encoding="utf-8")
        .replace(f'REAL_BIN = "{_REAL_BIN_PLACEHOLDER}"', f"REAL_BIN = {real_bin!r}", 1)
        .replace(f'CMD_NAME = "{_CMD_NAME_PLACEHOLDER}"', f"CMD_NAME = {cmd_name!r}", 1)
    )
    return _write_atomic(directory / cmd_name, body, mode=0o755)


def install_policy_shims(directory: Path) -> List[str]:
    """Install policy shims for every command in `GUARDED_COMMANDS` present on this host."""
    installed: List[str] = []
    excl = str(directory)
    for cmd_name in GUARDED_COMMANDS:
        real_bin = find_real_bin(cmd_name, exclude_dir=excl)
        if not real_bin:
            continue
        install_policy_shim(directory, cmd_name, real_bin)
        installed.append(cmd_name)
    return installed


def _fallback_dirs() -> tuple[Path, ...]:
    return (
        _state_dir() / "guard-bin",
        Path(tempfile.gettempdir()) / f"brain-router-guard-{os.getuid()}",
        Path("/tmp") / f"brain-router-guard-{os.getuid()}",
        Path.home() / ".grok" / "brain-router-guard",
    )


def _settings_fallback_dirs() -> tuple[Path, ...]:
    return (
        _state_dir() / "guard-settings",
        Path(tempfile.gettempdir()) / f"brain-router-guard-settings-{os.getuid()}",
        Path("/tmp") / f"brain-router-guard-settings-{os.getuid()}",
    )


def claude_settings_file(rig_policy_bin: str) -> str:
    """Write Claude PreToolUse settings JSON for `rig_policy_bin` and return its path."""
    payload = policy_shim.claude_settings(rig_policy_bin)
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    errors: list[str] = []
    for base in _settings_fallback_dirs():
        target = base / f"policy-{digest}.json"
        try:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            return str(_write_atomic(target, body, mode=0o600))
        except OSError as exc:
            errors.append(f"{base}: {exc.__class__.__name__}: {exc}")
            if target.is_file():
                return str(target)
    detail = "; ".join(errors)[:220]
    raise OSError(f"brain-router policy guard: cannot write Claude settings ({detail})")


def _has_valid_existing_shim(base: Path) -> bool:
    baked = _baked_real_git(base / "git")
    if baked and os.path.isabs(baked) and os.path.isfile(baked) and not _is_our_shim(baked):
        return True
    for cmd_name in GUARDED_COMMANDS:
        rb = _baked_assignment(base / cmd_name, "REAL_BIN")
        if rb and os.path.isabs(rb) and os.path.isfile(rb) and not policy_shim._is_policy_shim(rb):
            return True
    return False


def guard_dir() -> Optional[str]:
    """Directory holding installed shims, or None when neither git nor guarded binaries exist."""
    real_git = find_real_git()
    errors: list[str] = []
    for base in _fallback_dirs():
        try:
            if real_git is not None:
                install_shim(base, real_git)
            installed_extra = install_policy_shims(base)
            if real_git is not None or installed_extra:
                return str(base)
            return None
        except OSError as exc:
            errors.append(f"{base}: {exc.__class__.__name__}: {exc}")
            if _has_valid_existing_shim(base):
                return str(base)
    detail = "; ".join(errors)[:220]
    raise OSError(f"brain-router guard: cannot write shims to any directory ({detail})")


def apply(env: Dict[str, str]) -> Dict[str, str]:
    """Mark `env` as a router job env and put the shim directory first on PATH (mutates, returns env)."""
    env[JOB_ENV] = "1"
    directory = guard_dir()
    if directory:
        rest = [p for p in env.get("PATH", "").split(os.pathsep) if p and p != directory]
        env["PATH"] = os.pathsep.join([directory, *rest])
    return env
