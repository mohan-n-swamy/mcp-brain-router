"""A provider CLI that is cut must take its whole process tree with it (bug seen 2026-12-16)."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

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
        assert not procgroup._signal_group(Mock(pid=os.getpgrp(), spec=["pid", "poll"]), signal.SIGKILL)
    killpg.assert_not_called()


def test_only_process_lookup_error_means_gone():
    proc = Mock(pid=os.getpgrp() + 1, spec=["pid", "poll"])
    proc.poll.return_value = 0
    with patch("os.killpg", side_effect=PermissionError) as killpg:
        assert procgroup._signal_group(proc, signal.SIGKILL)  # still to be SIGKILLed
    assert killpg.call_count == 2 and proc.poll.called
    with patch("os.killpg", side_effect=ProcessLookupError):
        assert not procgroup._signal_group(proc, 0)
    with patch("os.killpg") as killpg:  # reaped and gone: the id may belong to someone else now
        assert not procgroup._signal_group(proc, signal.SIGKILL)
    killpg.assert_not_called()


def test_unreapable_leader_still_raises_the_timeout(monkeypatch):
    procs, real_wait = [], subprocess.Popen.wait

    def stuck_wait(self, timeout=None):
        procs.append(self)
        assert timeout is not None, "unbounded wait"
        time.sleep(timeout)
        raise subprocess.TimeoutExpired(self.args, timeout)

    argv = ["sleep", "60"]
    monkeypatch.setattr(subprocess.Popen, "wait", stuck_wait)
    monkeypatch.setattr(subprocess.Popen, "poll", lambda self: None)
    start = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as err:
            procgroup.run(argv, timeout=1)
        assert err.value.cmd == argv and err.value.timeout == pytest.approx(1, abs=0.05)
        assert time.monotonic() - start < 8
    finally:
        for p in set(procs):
            real_wait(p, timeout=5)


def test_exit_0_after_our_kill_is_not_an_answer(monkeypatch):
    from mcp_brain_router import backends, server

    monkeypatch.setattr(procgroup, "_stopping", False)
    seen = []

    def call():
        try:
            seen.append(backends._run_provider(["bash", "-c", "sleep 1"], capture_output=True, timeout=10))
        except BaseException as exc:
            seen.append(exc)

    t = threading.Thread(target=call)
    t.start()
    end = time.monotonic() + 5
    while not procgroup._live:
        assert time.monotonic() < end
        time.sleep(0.01)
    with patch("os.killpg"):  # the provider survives the kill and exits 0 by itself
        procgroup._kill_all_now()
    t.join(10)
    with pytest.raises(backends.BackendError) as later:  # nor is another one started
        backends._run_provider(["true"])
    for exc in (seen[0], later.value):
        assert isinstance(exc, backends.BackendError), exc
        assert exc.failure_kind == "cancelled"
    assert "cancelled" not in server.RETRYABLE_KINDS


def test_server_mode_leaves_sigint_alone():
    code = f"""
import signal, sys
sys.path.insert(0, {SRC!r})
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
from mcp_brain_router import server
class Fake:
    def run(self, transport):
        print(signal.getsignal(signal.SIGINT) is signal.default_int_handler,
              *[callable(signal.getsignal(s)) for s in (signal.SIGTERM, signal.SIGHUP)])
server.create_server = Fake
sys.argv = ["mcp-brain-router"]
server.main()
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert out.stdout.split() == ["True", "True", "True"], out.stderr[-500:]


def test_sigterm_then_sigkill_2s_later_leaves_no_grandchild(tmp_path):
    """What an MCP client does on close: the handler has to be done well inside 2 s."""
    argv, pidfile = _wrapper(tmp_path, ignore_term=True)
    code = f"""
import sys, threading
sys.path.insert(0, {SRC!r})
from mcp_brain_router import procgroup
procgroup.install_signal_cleanup(sigint=False)
t = threading.Thread(target=procgroup.run, args=({argv!r},), kwargs=dict(capture_output=True, timeout=50))
t.start(); t.join()
"""
    caller = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        pid = _pid(pidfile)
        time.sleep(0.3)
        caller.send_signal(signal.SIGTERM)
        time.sleep(2)
        code_at_2s = caller.poll()
        caller.kill()
        caller.wait(timeout=5)
        _assert_gone(pid, within=2)
        assert code_at_2s == -signal.SIGTERM
    finally:
        if caller.poll() is None:
            caller.kill()
            caller.wait()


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
    assert "procgroup.install_signal_cleanup(sigint=args.cmd is not None)" in server.split("\ndef main(", 1)[1]
