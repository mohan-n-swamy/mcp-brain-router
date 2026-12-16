"""A provider CLI that is cut must take its whole process tree with it (bug seen 2026-12-16)."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from mcp_brain_router import procgroup

SRC = str(Path(procgroup.__file__).parents[1])


def _wrapper(tmp_path, ignore_term=False):
    """bash (the rig-status-wrap stand-in) that waits on a sleep grandchild."""
    pidfile = tmp_path / "grandchild.pid"
    trap = "trap '' TERM; " if ignore_term else ""
    inner = f"({trap}exec sleep 60) & echo $! > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; echo partial; wait"
    return ["bash", "-c", inner], pidfile


def _pid(pidfile):
    end = time.monotonic() + 5
    while not pidfile.exists():
        assert time.monotonic() < end, "wrapper never started"
        time.sleep(0.05)
    return int(pidfile.read_text())


def _assert_gone(pid, within=6.0):
    end = time.monotonic() + within
    while True:
        stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                              capture_output=True, text=True).stdout.strip()
        if not stat or stat.startswith("Z"):
            return
        if time.monotonic() > end:
            os.kill(pid, signal.SIGKILL)  # do not leak it from a red run
            pytest.fail(f"grandchild {pid} still alive")
        time.sleep(0.1)


@pytest.mark.parametrize("ignore_term", [False, True], ids=["plain", "ignores-sigterm"])
def test_timeout_kills_grandchild(tmp_path, ignore_term):
    argv, pidfile = _wrapper(tmp_path, ignore_term)
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as err:
        procgroup.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1)
    assert time.monotonic() - start < 1 + 6
    assert b"partial" in err.value.output  # same as subprocess.run on POSIX
    _assert_gone(_pid(pidfile))


@pytest.mark.parametrize("kwargs", [{"stdin": subprocess.DEVNULL}, {"input": "hé\n"}])
def test_fast_success_unchanged(tmp_path, kwargs):
    argv = ["bash", "-c", 'cat; echo "$X $PWD"; echo err >&2; exit 3']
    kw = dict(capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
              cwd=tmp_path, env={**os.environ, "X": "v"}, **kwargs)
    want, got = subprocess.run(argv, **kw), procgroup.run(argv, **kw)
    assert (got.args, got.returncode, got.stdout, got.stderr) == \
           (want.args, want.returncode, want.stdout, want.stderr)


@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_exception_in_caller_cleans_up(tmp_path, exc):
    argv, pidfile = _wrapper(tmp_path)

    def boom(*_a, **_k):
        _pid(pidfile)
        raise exc

    with patch.object(subprocess.Popen, "communicate", boom), pytest.raises(exc):
        procgroup.run(argv, stdout=subprocess.DEVNULL, timeout=30)
    _assert_gone(_pid(pidfile))


def test_never_signals_own_group():
    with patch("os.killpg") as killpg:
        assert not procgroup._signal_group(os.getpgrp(), signal.SIGKILL)
    killpg.assert_not_called()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_signal_to_caller_kills_provider_in_worker_thread(tmp_path, signum):
    argv, pidfile = _wrapper(tmp_path, ignore_term=True)
    code = f"""
import signal, sys, threading
sys.path.insert(0, {SRC!r})
from mcp_brain_router import procgroup
signal.signal(signal.SIGINT, signal.default_int_handler)
procgroup.install_signal_cleanup()
t = threading.Thread(target=procgroup.run, args=({argv!r},), kwargs=dict(capture_output=True, timeout=50))
t.start(); t.join()
"""
    caller = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        pid = _pid(pidfile)
        os.killpg(caller.pid, signum)  # how a `_run-job` or a terminal Ctrl-C reaches it
        _assert_gone(pid, within=8)
        caller.wait(timeout=8)
        if signum == signal.SIGTERM:
            assert caller.returncode == -signal.SIGTERM
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait()


def test_every_provider_call_site_uses_the_helper():
    root = Path(__file__).resolve().parents[1]
    backends = (root / "src/mcp_brain_router/backends.py").read_text()
    assert "subprocess.run(\n" not in backends and backends.count("= _run_provider(") == 5
    assert "_run_provider(\n            CODEX_EXEC_BASE" in (root / "src/mcp_brain_router/install.py").read_text()
    bench = (root / "bin/run-bench.py").read_text()
    assert 'run_provider(\n            ["claude", "-p"' in bench and "install_signal_cleanup()" in bench
    server = (root / "src/mcp_brain_router/server.py").read_text()
    assert "procgroup.install_signal_cleanup()" in server.split("\ndef main(", 1)[1]
