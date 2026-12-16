"""Run a provider CLI in its own process group, so a timeout kills the whole tree.

subprocess.run SIGKILLs only the direct child; that is a bash wrapper here, so the
real CLI outlived it (2026-12-16). A SIGKILL of the caller itself cannot be handled.
"""

import os
import signal
import subprocess
import threading
import time

GRACE_S = 5.0
_live: set = set()  # Popen objects; pid == process group id
_stopping = False
_installed = False


class ShuttingDown(Exception):
    """The caller got a signal: no provider is started, a killed one's result is no answer."""

    def __init__(self):
        super().__init__("provider call cancelled: the caller is shutting down")


def _signal_group(proc, sig: int) -> bool:
    """False only for our own group, or once the group is gone (ProcessLookupError)."""
    if proc.pid == os.getpgrp() or getattr(proc, "_group_gone", False):
        return False
    for _ in range(2):
        try:
            os.killpg(proc.pid, sig)
            break
        except ProcessLookupError:
            if proc.poll() is not None:  # reaped: the id can be reused, never signal it again
                proc._group_gone = True
            return False
        except PermissionError:  # macOS: EPERM while the leader is a zombie
            proc.poll()
    return True


def _kill_groups(procs) -> None:
    waiting = [p for p in procs if _signal_group(p, signal.SIGTERM)]
    try:
        deadline = time.monotonic() + GRACE_S
        while waiting and time.monotonic() < deadline:
            time.sleep(0.05)
            for p in waiting:
                p.poll()  # reap the leader, or its zombie keeps the group alive
            waiting = [p for p in waiting if _signal_group(p, 0)]
    finally:  # also when a second Ctrl-C cuts the wait short
        for p in waiting:
            _signal_group(p, signal.SIGKILL)


def _kill_all_now() -> None:
    """Signal-handler half: no grace, the sender may SIGKILL us 2 s from now."""
    global _stopping
    _stopping = True
    for p in list(_live):
        _signal_group(p, signal.SIGKILL)


def run(argv, *, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    """subprocess.run, except timeout or any exception kills the child's process group."""
    if _stopping:
        raise ShuttingDown()
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    # No `with`: Popen.__exit__ waits for the child without a limit.
    proc = subprocess.Popen(argv, start_new_session=True, **kwargs)
    _live.add(proc)
    try:
        if _stopping:  # the signal landed between Popen and add
            raise ShuttingDown()
        stdout, stderr = proc.communicate(input, timeout=timeout)
    except BaseException:
        try:
            _kill_groups([proc])
        finally:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (subprocess.TimeoutExpired, OSError):
                pass
            finally:
                for f in (proc.stdin, proc.stdout, proc.stderr):
                    if f:
                        try:
                            f.close()
                        except OSError:
                            pass
        raise
    finally:
        _live.discard(proc)
    if _stopping:
        raise ShuttingDown()
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, stdout, stderr)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def install_signal_cleanup(sigint: bool = True) -> None:
    """SIGKILL live provider groups, then let the signal do what it did before.

    Provider calls block in worker threads, which never see these signals, and a
    child in its own session no longer gets them from the terminal or a group kill.
    sigint=False for the stdio server: anyio handles SIGINT only if the handler is default.
    """
    global _installed
    if _installed or threading.current_thread() is not threading.main_thread():
        return
    _installed = True
    for signum in (signal.SIGTERM, signal.SIGHUP) + ((signal.SIGINT,) if sigint else ()):
        previous = signal.getsignal(signum)
        if previous == signal.SIG_IGN or previous is None:
            continue

        def handler(num, frame, previous=previous):
            _kill_all_now()
            if callable(previous):
                previous(num, frame)
            else:
                signal.signal(num, signal.SIG_DFL)
                os.kill(os.getpid(), num)

        signal.signal(signum, handler)
