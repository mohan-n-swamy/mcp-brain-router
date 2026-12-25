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


def install_shim(directory: Path, real_git: str) -> Path:
    """Write `<directory>/git` (the shim with REAL_GIT baked in), executable, atomically.

    A shim that already points at `real_git` is kept. Seatbelt denies `os.access`
    and denies creating a `.git.*` temp name, and either one used to fail the job
    even though the installed shim was already correct.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / "git"
    if _baked_real_git(target) == real_git:
        _ensure_exec(target)
        return target
    body = _TEMPLATE.read_text(encoding="utf-8").replace(
        f'REAL_GIT = "{_PLACEHOLDER}"', f"REAL_GIT = {real_git!r}", 1)
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == body:
            _ensure_exec(target)
            return target
    except OSError:
        pass
    tmp = directory / f"git.{os.getpid()}.tmp"
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o755)
    os.replace(tmp, target)
    return target


def _fallback_dirs() -> tuple[Path, ...]:
    return (
        _state_dir() / "guard-bin",
        Path(tempfile.gettempdir()) / f"brain-router-guard-{os.getuid()}",
        Path("/tmp") / f"brain-router-guard-{os.getuid()}",
        Path.home() / ".grok" / "brain-router-guard",
    )


def guard_dir() -> Optional[str]:
    """Directory holding the installed shim, or None when git is not installed at all."""
    real = find_real_git()
    if real is None:
        return None
    errors: list[str] = []
    for base in _fallback_dirs():
        try:
            install_shim(base, real)
            return str(base)
        except OSError as exc:
            errors.append(f"{base}: {exc.__class__.__name__}: {exc}")
            baked = _baked_real_git(base / "git")
            if baked and os.path.isabs(baked) and os.path.isfile(baked) and not _is_our_shim(baked):
                return str(base)
    detail = "; ".join(errors)[:220]
    raise OSError(f"brain-router git guard: cannot write the shim to any directory ({detail})")


def apply(env: Dict[str, str]) -> Dict[str, str]:
    """Mark `env` as a router job env and put the git shim first on PATH (mutates, returns env)."""
    env[JOB_ENV] = "1"
    directory = guard_dir()
    if directory:
        rest = [p for p in env.get("PATH", "").split(os.pathsep) if p and p != directory]
        env["PATH"] = os.pathsep.join([directory, *rest])
    return env
