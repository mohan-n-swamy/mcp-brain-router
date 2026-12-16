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


def _signal_group(pgid: int, sig: int) -> bool:
    if pgid == os.getpgrp():
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):  # macOS: EPERM on a zombie-only group
        return False


def _kill_groups(procs) -> None:
    waiting = [p for p in procs if _signal_group(p.pid, signal.SIGTERM)]
    try:
        deadline = time.monotonic() + GRACE_S
        while waiting and time.monotonic() < deadline:
            time.sleep(0.05)
            for p in waiting:
                p.poll()  # reap the leader, or its zombie keeps the group alive
            waiting = [p for p in waiting if _signal_group(p.pid, 0)]
    finally:  # also when a second Ctrl-C cuts the wait short
        for p in waiting:
            _signal_group(p.pid, signal.SIGKILL)


def run(argv, *, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    """subprocess.run, except timeout or any exception kills the child's process group."""
    if _stopping:
        raise KeyboardInterrupt("caller is shutting down")
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as proc:
        _live.add(proc)
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except BaseException:
            try:
                _kill_groups([proc])
            finally:
                proc.kill()
                try:  # bounded: a descendant that left the group may hold the pipe
                    proc.communicate(timeout=1)
                except (subprocess.TimeoutExpired, ValueError, OSError):
                    pass
                for f in (proc.stdin, proc.stdout, proc.stderr):
                    if f:
                        try:
                            f.close()
                        except OSError:
                            pass
                proc.wait()
            raise
        finally:
            _live.discard(proc)
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, argv, stdout, stderr)
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


def install_signal_cleanup() -> None:
    """Kill live provider groups before SIGTERM/SIGINT/SIGHUP does what it did before.

    Provider calls block in worker threads, which never see these signals, and a
    child in its own session no longer gets them from the terminal or a group kill.
    """
    global _installed
    if _installed or threading.current_thread() is not threading.main_thread():
        return
    _installed = True
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous = signal.getsignal(signum)
        if previous == signal.SIG_IGN or previous is None:
            continue

        def handler(num, frame, previous=previous):
            global _stopping
            _stopping = True
            _kill_groups(list(_live))
            if callable(previous):
                # Ctrl-C keeps _stopping set, so a worker thread cannot start the next provider.
                _stopping = previous is signal.default_int_handler
                previous(num, frame)
            else:
                signal.signal(num, signal.SIG_DFL)
                os.kill(os.getpid(), num)

        signal.signal(signum, handler)
