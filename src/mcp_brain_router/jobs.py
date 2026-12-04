"""Persistent async job store for submit/status.

Job state lives in <state>/jobs/<job_id>.json (dir 0700, files 0600, atomic
temp+rename) so status survives MCP server restarts. The prompt is never stored,
only its length and a short hash. A job left 'running'/'queued' by a dead process
is reported as error with failure_kind 'orphaned'.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

PRUNE_AFTER_S = 7 * 24 * 3600
ACTIVE = ("queued", "running")


def state_dir() -> Path:
    env = os.getenv("BRAIN_ROUTER_STATE_DIR")
    return Path(env) if env else Path.home() / ".local" / "state" / "mcp-brain-router"


def jobs_dir() -> Path:
    d = state_dir() / "jobs"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def _valid_id(job_id: str) -> bool:
    return bool(job_id) and len(job_id) <= 64 and all(c in "0123456789abcdef-" for c in job_id)


def _path(job_id: str) -> Path:
    return jobs_dir() / f"{job_id}.json"


def _pid_start(pid: int) -> str | None:
    """Process start ticks from /proc (guards against pid reuse); None off Linux."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _alive(pid: int | None, start: str | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    cur = _pid_start(pid)
    return not (start and cur and cur != start)


def write(job: dict[str, Any]) -> None:
    d = jobs_dir()
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(job, fh, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, d / f"{job['job_id']}.json")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def create(prompt: str, meta: dict[str, Any], pid: int | None = None) -> dict[str, Any]:
    prune()
    pid = pid or os.getpid()
    job = {
        "job_id": uuid.uuid4().hex[:16],
        "status": "queued",
        "created_at": time.time(),
        "pid": pid,
        "pid_start": _pid_start(pid),
        "prompt_len": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8", "replace")).hexdigest()[:12],
        "meta": {k: v for k, v in meta.items() if v is not None},
    }
    write(job)
    return job


def update(job_id: str, **fields: Any) -> dict[str, Any] | None:
    job = _read(job_id)
    if job is None:
        return None
    job.update(fields)
    write(job)
    return job


def _read(job_id: str) -> dict[str, Any] | None:
    if not _valid_id(job_id):
        return None
    try:
        return json.loads(_path(job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def mark_running(job_id: str, pid: int | None = None) -> None:
    pid = pid or os.getpid()
    update(job_id, status="running", started_at=time.time(), pid=pid, pid_start=_pid_start(pid))


def finish(job_id: str, result: dict[str, Any] | None = None, error: str | None = None) -> None:
    """done when the delegate ran (even if it reports its own error dict); error if it raised."""
    fields: dict[str, Any] = {"finished_at": time.time()}
    if error is not None:
        fields.update(status="error", error=error, failure_kind="exception")
    else:
        fields.update(status="done", result=result)
    update(job_id, **fields)


def status(job_id: str) -> dict[str, Any]:
    job = _read(job_id)
    if job is None:
        return {"job_id": job_id, "status": "unknown", "elapsed_ms": 0}
    st = job.get("status", "unknown")
    now = time.time()
    if st in ACTIVE and not _alive(job.get("pid"), job.get("pid_start")):
        job = update(job_id, status="error", error="worker process died before finishing",
                     failure_kind="orphaned", finished_at=now) or job
        st = "error"
    end = job.get("finished_at") or now
    out: dict[str, Any] = {"job_id": job_id, "status": st,
                           "elapsed_ms": int((end - job.get("created_at", end)) * 1000)}
    if st == "done":
        out.update(job.get("result") or {})
        out["job_id"], out["status"] = job_id, "done"
    elif st == "error":
        out["error"] = job.get("error", "unknown error")
        out["failure_kind"] = job.get("failure_kind", "exception")
    return out


def prune(max_age_s: float = PRUNE_AFTER_S) -> int:
    cutoff, n = time.time() - max_age_s, 0
    for p in jobs_dir().glob("*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n
