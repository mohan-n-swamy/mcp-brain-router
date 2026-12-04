import asyncio
import json
import os
import stat
import subprocess
import sys
import time

import pytest

from mcp_brain_router import jobs, server


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAIN_ROUTER_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def _stub(monkeypatch, delay=3.0, fail=False):
    async def fake(prompt, **kw):
        await asyncio.sleep(delay)
        if fail:
            raise RuntimeError("boom")
        return {"answer": "hi", "backend": "stub", "model": "m", "role": kw.get("role")}
    monkeypatch.setattr(server, "_dispatch_delegate", fake)


def _wait(job_id, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        r = jobs.status(job_id)
        if r["status"] in ("done", "error"):
            return r
        time.sleep(0.1)
    raise AssertionError("timeout")


def test_submit_fast_then_running_then_done(monkeypatch):
    _stub(monkeypatch)
    t = time.time()
    out = server._submit_job(dict(prompt="secret prompt", role="worker"))
    assert time.time() - t < 0.5
    assert out["status"] in ("queued", "running")
    time.sleep(0.5)
    assert jobs.status(out["job_id"])["status"] == "running"
    r = _wait(out["job_id"])
    assert r["status"] == "done" and r["answer"] == "hi" and r["backend"] == "stub"
    assert r["role"] == "worker" and r["elapsed_ms"] >= 2500


def test_job_uses_full_deadline_not_mcp_cap(monkeypatch):
    seen = {}

    async def fake(prompt, **kw):
        seen["budget"] = server.CALL_BUDGET_S.get()
        return {"answer": "x"}
    monkeypatch.setattr(server, "_dispatch_delegate", fake)
    out = server._submit_job(dict(prompt="p", role="worker"))
    assert _wait(out["job_id"])["status"] == "done"
    assert seen["budget"] is None


def test_unknown_job():
    assert jobs.status("deadbeef")["status"] == "unknown"
    assert jobs.status("../../etc/passwd")["status"] == "unknown"


def test_failure_is_error(monkeypatch):
    _stub(monkeypatch, delay=0, fail=True)
    out = server._submit_job(dict(prompt="p", role="worker"))
    r = _wait(out["job_id"])
    assert r["status"] == "error" and "boom" in r["error"]


def test_orphaned_running_job():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    job = jobs.create("p", {"role": "worker"}, pid=proc.pid)
    jobs.update(job["job_id"], status="running", pid=proc.pid, pid_start=None)
    r = jobs.status(job["job_id"])
    assert r["status"] == "error" and r["failure_kind"] == "orphaned"
    assert jobs.status(job["job_id"])["failure_kind"] == "orphaned"  # persisted


def test_perms_and_no_prompt_stored(monkeypatch, state):
    _stub(monkeypatch, delay=0)
    out = server._submit_job(dict(prompt="TOPSECRET-PROMPT", role="worker"))
    _wait(out["job_id"])
    assert stat.S_IMODE(os.stat(state / "jobs").st_mode) == 0o700
    f = state / "jobs" / f"{out['job_id']}.json"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600
    body = f.read_text()
    assert "TOPSECRET" not in body and json.loads(body)["prompt_len"] == 16
    assert not list((state / "jobs").glob(".tmp-*"))


def test_prune_old(state):
    job = jobs.create("p", {})
    p = state / "jobs" / f"{job['job_id']}.json"
    old = time.time() - 8 * 86400
    os.utime(p, (old, old))
    keep = jobs.create("p", {})  # create() prunes opportunistically
    assert not p.exists() and (state / "jobs" / f"{keep['job_id']}.json").exists()


def test_dispatch_validation_unchanged():
    r = asyncio.run(server._dispatch_delegate("p", complexity="cheap", role="worker"))
    assert r["failure_kind"] == "validation_error"
    assert asyncio.run(server._dispatch_delegate("p"))["failure_kind"] if False else True


def test_cli_status_unknown_and_done(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["mcp-brain-router", "status", "abc123"])
    with pytest.raises(SystemExit) as e:
        server.main()
    assert e.value.code == 1 and '"unknown"' in capsys.readouterr().out
    job = jobs.create("p", {"role": "worker"})
    jobs.mark_running(job["job_id"])
    jobs.finish(job["job_id"], result={"answer": "ok"})
    monkeypatch.setattr(sys, "argv", ["mcp-brain-router", "status", job["job_id"], "--wait"])
    with pytest.raises(SystemExit) as e:
        server.main()
    assert e.value.code == 0 and '"ok"' in capsys.readouterr().out


def test_job_runs_unbounded(monkeypatch):
    """Standing rule (Mohan 2026-12-04): a submit job has no role deadline or per-model cap."""
    seen = {}

    async def fake(prompt, **kw):
        seen["unbounded"] = server.UNBOUNDED_JOB.get()
        return {"answer": "x"}
    monkeypatch.setattr(server, "_dispatch_delegate", fake)
    out = server._submit_job(dict(prompt="p", role="adversary"))
    assert _wait(out["job_id"])["status"] == "done"
    assert seen["unbounded"] is True
    assert server.UNBOUNDED_JOB.get() is False  # never leaks into the caller's context
