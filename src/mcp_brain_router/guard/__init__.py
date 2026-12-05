"""Job guard: a PATH-first `git` shim that blocks `git reset --hard` in router jobs.

`apply(env)` is called last by every provider env builder in backends.py. It sets
BRAIN_ROUTER_JOB=1 and puts the shim directory first on PATH. See git_shim.py for
what is and is not blocked.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Dict, Optional

JOB_ENV = "BRAIN_ROUTER_JOB"
_TEMPLATE = Path(__file__).with_name("git_shim.py")
_PLACEHOLDER = "@REAL_GIT@"
_FALLBACKS = ("/usr/bin/git", "/bin/git", "/usr/local/bin/git", "/opt/homebrew/bin/git")


def _state_dir() -> Path:
    env = os.getenv("BRAIN_ROUTER_STATE_DIR")  # same root as jobs.py
    return Path(env) if env else Path.home() / ".local" / "state" / "mcp-brain-router"


def find_real_git(exclude_dir: Optional[str] = None) -> Optional[str]:
    """Absolute path of the real git, skipping `exclude_dir` (the shim dir) on PATH."""
    path = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                           if p and not (exclude_dir and os.path.realpath(p) == os.path.realpath(exclude_dir)))
    found = shutil.which("git", path=path) if path else None
    for cand in ([found] if found else []) + list(_FALLBACKS):
        if cand and os.path.isabs(cand) and os.access(cand, os.X_OK):
            return os.path.realpath(cand)
    return None


def install_shim(directory: Path, real_git: str) -> Path:
    """Write `<directory>/git` (the shim with REAL_GIT baked in), executable, atomically."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = _TEMPLATE.read_text(encoding="utf-8").replace(
        f'REAL_GIT = "{_PLACEHOLDER}"', f"REAL_GIT = {real_git!r}", 1)
    target = directory / "git"
    if target.is_file() and target.read_text(encoding="utf-8") == body and os.access(target, os.X_OK):
        return target
    tmp = directory / f".git.{os.getpid()}.tmp"
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    return target


def guard_dir() -> Optional[str]:
    """Directory holding the installed shim, or None when git is not installed at all."""
    real = find_real_git()
    if real is None:
        return None
    for base in (_state_dir() / "guard-bin",
                 Path(tempfile.gettempdir()) / f"brain-router-guard-{os.getuid()}"):
        try:
            install_shim(base, real)
            return str(base)
        except OSError:
            continue
    raise OSError("brain-router git guard: cannot write the shim to any directory")


def apply(env: Dict[str, str]) -> Dict[str, str]:
    """Mark `env` as a router job env and put the git shim first on PATH (mutates, returns env)."""
    env[JOB_ENV] = "1"
    directory = guard_dir()
    if directory:
        rest = [p for p in env.get("PATH", "").split(os.pathsep) if p and p != directory]
        env["PATH"] = os.pathsep.join([directory, *rest])
    return env
