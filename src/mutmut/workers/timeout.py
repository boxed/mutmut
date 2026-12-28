import heapq
import os
import signal
import time
from threading import Condition
from threading import Thread

_timeout_heap: list[tuple[float, int]] = []  # (timeout_timestamp, pid)
# pid -> the deadline that is still live for it. A heap entry that no longer
# matches (the pid was reaped, or registered again later) is skipped.
_live_deadlines: dict[int, float] = {}
_heap_lock = Condition()
_checker_started = False


def register_timeout(pid: int, timeout_s: float) -> None:
    """Register a timeout for a given PID.

    Starts the timeout checker thread if not already started.

    On timeout sends SIGXCPU to the process.

    Args:
        pid: The process ID to register the timeout for.
        timeout_s: The number of seconds until the timeout occurs.
    """
    global _checker_started
    if not _checker_started:
        _checker_started = True
        Thread(target=_timeout_checker_thread, name=f"{os.getpid()}-mutmut-timeout-checker", daemon=True).start()

    deadline = time.time() + timeout_s
    with _heap_lock:
        _live_deadlines[pid] = deadline
        heapq.heappush(_timeout_heap, (deadline, pid))
        _heap_lock.notify()


def forget_timeout(pid: int) -> None:
    """Drop the timeout of a process that has been reaped.

    Call this right after wait()/waitpid() returns pid: from then on the OS can
    give the pid to any other process, which must not get our SIGXCPU.

    Args:
        pid: The process ID that was reaped.
    """
    with _heap_lock:
        _live_deadlines.pop(pid, None)


def _timeout_checker_thread() -> None:
    """Thread function that checks for timeouts and terminates processes.

    Timeouts are cancelled lazily: forget_timeout() only drops the pid from
    _live_deadlines, and a heap entry that is no longer its pid's live deadline
    is skipped when it reaches the top. That keeps cancelling O(1) instead of
    an O(n) removal from the heap. Each stale tuple is ~72 bytes, so even
    10,000 of them waiting in the heap take less than 1MB.
    """
    with _heap_lock:
        while True:
            while not _timeout_heap:
                _heap_lock.wait()
            now = time.time()
            while _timeout_heap and _timeout_heap[0][0] <= now:
                deadline, pid = heapq.heappop(_timeout_heap)
                if _live_deadlines.get(pid) != deadline:
                    continue  # Reaped already, or the pid was registered again since
                del _live_deadlines[pid]
                try:
                    os.kill(pid, signal.SIGXCPU)
                except OSError:
                    # Already gone, or not ours to signal (PermissionError).
                    # Either way the thread must keep running for later timeouts.
                    pass
            if _timeout_heap:
                _heap_lock.wait(timeout=max(0, _timeout_heap[0][0] - now))
