"""
Fork isolation utilities and mutation-test runners.

The main process must not import pytest/test code directly, because test
conftest.py files may call gevent.monkey.patch_all() or import grpc, which
makes the process fork-unsafe.

The low-level ``run_in_fork*`` helpers run operations in forked children so the
parent stays clean. On top of them, ``MutantRunner`` abstracts the process
isolation strategy used to test each mutant. ``ForkRunner`` is the traditional
os.fork()-per-mutant approach; ``ForkServerRunner`` keeps the main process clean
by routing every fork through a dedicated server process, for fork-unsafe
libraries.
"""

from __future__ import annotations

import gc
import json
import logging
import os
import pickle
import select
import signal
import struct
import subprocess
import sys
import time
import traceback
import warnings
from abc import ABC
from abc import abstractmethod
from collections.abc import Callable
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from queue import Empty
from queue import Queue
from threading import Thread
from time import process_time
from typing import Any
from typing import NamedTuple
from typing import TypeVar
from typing import cast

import click

from mutmut.configuration import ProcessIsolation
from mutmut.configuration import config
from mutmut.models.results import StatsResult
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.reachability import merge_line_data
from mutmut.runners.harness import ListAllTestsResult
from mutmut.runners.harness import PytestRunner
from mutmut.runners.harness import TestRunner
from mutmut.state import state
from mutmut.stats import SUSPICIOUS_EXIT_CODE
from mutmut.utils.logging_utils import get_log_file_path
from mutmut.utils.logging_utils import get_logger
from mutmut.utils.logging_utils import setup_file_logging
from mutmut.workers.timeout import forget_timeout
from mutmut.workers.timeout import register_timeout

if sys.platform != "win32":
    import resource

T = TypeVar("T")

# Reported for a mutant whose worker was killed for running too long ("timeout").
_TIMEOUT_EXIT_CODE = 36
# Windows reports a crashed process as an NTSTATUS error code, all of which are at least this.
_FIRST_NTSTATUS_ERROR = 0xC0000000

# A mutant that a warm worker has not killed by then goes to a new process. That is about what
# starting the process takes, so a mutant that slow tests reach costs little more than without warm workers.
_SECONDS_IN_WARM_WORKER = 1.0

# How long a warm worker without work gets to finish pytest's session before it is killed.
_SECONDS_TO_END = 10.0


def _captured_output() -> str:
    """Return the text collected by the active CatchOutput redirect, if any."""
    strings = getattr(sys.stdout, "strings", None)
    if strings is None:
        strings = getattr(getattr(sys.stdout, "catcher", None), "strings", None)
    return "".join(strings) if strings else ""


def _with_child_traceback(message: str, data: dict[str, Any] | None) -> str:
    """Append the child's traceback to *message* when the child sent one"""
    child_traceback = (data or {}).get("traceback")
    if not child_traceback:
        return message
    return f"{message}\n\nTraceback from the child process:\n{child_traceback}"


def _lead_own_process_group(pid: int) -> None:
    """Make a forked mutant worker the leader of its own process group.

    Both sides of the fork call this (the child with pid 0), so the group exists
    before either relies on it. Processes the mutant's tests start join the group,
    which lets ``_end_process_group`` find them after the worker has exited.
    """
    try:
        os.setpgid(pid, 0)
    except OSError:
        pass  # The child has already exited.
    if pid == 0:
        # The new group is not the foreground group of the terminal, which stops such a process
        # when it changes the terminal settings (SIGTTOU) or reads from it (SIGTTIN). A stopped
        # worker never exits. Ignored, the settings change as before, and a read fails.
        for sig in (signal.SIGTTOU, signal.SIGTTIN):
            if signal.getsignal(sig) is signal.SIG_DFL:
                signal.signal(sig, signal.SIG_IGN)


def _drop_inherited_stop_handlers(*handlers: Any) -> None:
    """Let SIGTERM/SIGHUP end a forked child again if it inherited one of ``handlers``.

    Those handlers stop all of mutmut (or the whole fork server), not just the child.
    Signals someone chose to ignore, such as nohup's SIGHUP, stay ignored.
    """
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) in handlers:
            signal.signal(sig, signal.SIG_DFL)


def _end_process_group(pgid: int, sig: int = signal.SIGTERM) -> None:
    """Signal whatever is left of a mutant worker's process group.

    Workers end with ``os._exit()``, which skips atexit hooks, so process pools
    started by tests (joblib/loky, multiprocessing) are never shut down and would
    outlive every mutant. SIGTERM rather than SIGKILL lets their resource trackers
    clean up shared memory when the workers' pipes close.
    """
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # Nothing is left in the group.


def run_in_fork_with_result(
    fn: Callable[..., Any],
    *args: Any,
    capture_output: bool = False,
    **kwargs: Any,
) -> Any:
    """Fork a child to run a function, return its result via pipe.

    The parent process stays clean - child's imports don't affect parent.
    Uses os.pipe() for IPC - lower overhead than temp files.

    Args:
        fn: Function that returns a picklable result.
        *args, **kwargs: Arguments to pass to fn.

    Returns:
        The return value of fn(*args, **kwargs).

    Raises:
        ChildProcessError: If child exits with non-zero status.
        click.ClickException: If fn raises it. It is a message for the user, so it needs no traceback.
    """
    # Create pipe for result transfer
    read_fd, write_fd = os.pipe()

    pid = os.fork()
    if pid == 0:
        # Child: close read end, run function, write result
        os.close(read_fd)
        try:
            result = fn(*args, **kwargs)
            payload: dict[str, Any] = {"ok": True, "value": result}
            if capture_output:
                payload["output"] = _captured_output()
            with os.fdopen(write_fd, "wb") as f:
                pickle.dump(payload, f)
            os._exit(0)
        except Exception as e:
            try:
                with os.fdopen(write_fd, "wb") as f:
                    pickle.dump(
                        {
                            "ok": False,
                            "error": str(e),
                            "click_exception": e if isinstance(e, click.ClickException) else None,
                            "traceback": traceback.format_exc(),
                            "output": _captured_output(),
                        },
                        f,
                    )
            except Exception:
                pass
            os._exit(1)

    # Parent: close write end, read result BEFORE waiting for the child.
    # IMPORTANT: read before waitpid to avoid deadlock. If the pickled data
    # exceeds the pipe buffer (~64KB) the child blocks on write until the parent
    # reads; if the parent waits on the child first that is a deadlock.
    os.close(write_fd)

    with os.fdopen(read_fd, "rb") as f:
        try:
            data = pickle.load(f)
        except Exception:
            data = None

    _, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)

    if data and data.get("click_exception"):
        raise data["click_exception"]

    if exit_code != 0 or data is None:
        error_msg = f"Child exited with code {exit_code}"
        if data and not data.get("ok") and "error" in data:
            error_msg += f": {data['error']}"
        raise ChildProcessError(_with_child_traceback(error_msg, data))

    if not data.get("ok"):
        raise ChildProcessError(_with_child_traceback(f"Child failed: {data.get('error', 'unknown')}", data))

    if capture_output:
        return data["value"], data.get("output", "")
    return data["value"]


def run_in_fork(
    fn: Callable[..., int],
    *args: Any,
    capture_output: bool = False,
    **kwargs: Any,
) -> Any:
    """Fork a child to run a function, return its exit code.

    Use for operations that only need pass/fail result (clean test, forced fail).
    Parent process stays clean - child's imports don't affect parent.

    Args:
        fn: Function that returns an exit code (0-255).
        *args, **kwargs: Arguments to pass to fn.

    Returns:
        Exit code from the child process.
    """
    output_read_fd: int | None = None
    output_write_fd: int | None = None
    if capture_output:
        output_read_fd, output_write_fd = os.pipe()

    pid = os.fork()
    if pid == 0:
        # Child: run function and exit with its return code
        if output_read_fd is not None:
            os.close(output_read_fd)
        try:
            exit_code = fn(*args, **kwargs)
        except Exception:
            exit_code = 1
        if output_write_fd is not None:
            try:
                os.write(output_write_fd, _captured_output().encode())
            finally:
                os.close(output_write_fd)
        os._exit(exit_code if isinstance(exit_code, int) else 0)

    # Parent reads the output before waiting, so a large output cannot deadlock
    # the child on the pipe buffer.
    if output_write_fd is not None:
        os.close(output_write_fd)
    output = ""
    if output_read_fd is not None:
        with os.fdopen(output_read_fd, "rb") as output_file:
            output = output_file.read().decode()
    _, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)
    if capture_output:
        return exit_code, output
    return exit_code


# Pipe messaging. Length-prefixed frames read with raw os.read() rather than a
# buffered reader: the receivers select() on the raw fd, and a buffered reader
# can pull several frames into userspace at once, after which select() reports
# "not readable" and the already-received frames are never processed.
def _write_all(fd: int, data: bytes) -> None:
    """Write every byte, looping over short writes."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _read_exactly(fd: int, size: int) -> bytes:
    """Read exactly ``size`` bytes. Raises EOFError if the pipe closes first."""
    chunks = bytearray()
    while len(chunks) < size:
        chunk = os.read(fd, size - len(chunks))
        if not chunk:
            raise EOFError("pipe closed mid-message" if chunks else "pipe closed")
        chunks += chunk
    return bytes(chunks)


def send_message(fd: int, payload: Any) -> None:
    """Send one length-prefixed pickled message."""
    body = pickle.dumps(payload)
    _write_all(fd, struct.pack("!I", len(body)) + body)


def recv_message(fd: int) -> Any:
    """Receive one length-prefixed pickled message. Raises EOFError at EOF."""
    (size,) = struct.unpack("!I", _read_exactly(fd, 4))
    return pickle.loads(_read_exactly(fd, size))


class ForkServerCrashError(Exception):
    """Raised when the fork server crashes unexpectedly.

    The fork server manages all mutant test runs. If it crashes, any
    in-flight mutants are lost. The user can resume by running
    `mutmut run` again - completed results are preserved.
    """

    def __init__(self, exit_code: int, lost_mutants: list[str], crash_log: str | None = None) -> None:
        self.exit_code = exit_code
        self.lost_mutants = lost_mutants
        self.crash_log = crash_log

        # Build detailed message
        details = [
            f"Fork server crashed unexpectedly (exit code: {exit_code})",
            f"Lost {len(lost_mutants)} in-flight mutant(s):",
        ]
        for m in lost_mutants[:10]:
            details.append(f"  - {m}")
        if len(lost_mutants) > 10:
            details.append(f"  ... and {len(lost_mutants) - 10} more")

        details.append("")
        details.append("This usually indicates a bug in pytest or conftest.py.")
        if crash_log:
            details.append(f"Crash log: {crash_log}")
        details.append("")
        details.append("To resume: mutmut run")
        details.append("(Completed mutants are saved; lost ones will be re-run)")

        super().__init__("\n".join(details))


@dataclass
class MutantResult:
    """Result of testing a single mutant."""

    mutant_name: str
    exit_code: int
    duration: float
    first_failing_test: str | None = None  # Warm workers can send the test with the verdict.


class RunningWorker(NamedTuple):
    """Tracks an in-flight mutation-test worker for ForkRunner."""

    mutant_name: str
    start_time: datetime
    estimated_time: float


def _limit_cpu_time(cpu_time_limit: int) -> None:
    """Signal SIGXCPU to this process after the CPU limit, and SIGKILL one second later if it is still running.

    A hard limit that is already set, such as that of ``ulimit -t``, cannot be raised, so both stay within it.
    Also lower soft ``RLIMIT_CORE`` to 1 (when the hard limit allows it) so timed-out mutants do not dump core
    under a piped ``core_pattern`` such as ``systemd-coredump``, which ignores 0 per ``core(5)``. Keeping
    ``SIGXCPU`` on ``SIG_DFL`` still terminates workers blocked in C code and lets subprocesses inherit it."""
    soft = cpu_time_limit + int(process_time())
    hard = soft + 1
    inherited_hard = resource.getrlimit(resource.RLIMIT_CPU)[1]
    if inherited_hard != resource.RLIM_INFINITY and inherited_hard < hard:
        hard = inherited_hard
        soft = min(soft, max(hard - 1, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
    if hasattr(resource, "RLIMIT_CORE"):
        _, core_hard = resource.getrlimit(resource.RLIMIT_CORE)
        if core_hard == resource.RLIM_INFINITY or core_hard >= 1:
            resource.setrlimit(resource.RLIMIT_CORE, (1, core_hard))


def _fastest_first(tests: list[str] | None) -> list[str]:
    """The test ids in the order a worker runs them.

    None means the whole suite, which gives no ids: pytest then runs its own test selection in its own order.
    Naming every test instead would set up module fixtures again each time the order switches files.
    """
    return sorted(tests or [], key=lambda test_name: state().duration_by_test[test_name])


class MutantRunner(ABC):
    """Abstract base class for mutation-test runners.

    A runner owns the process-isolation strategy for testing mutants and also
    exposes the surrounding test operations (stats collection, clean tests,
    forced-fail, test listing) so the caller never has to touch a raw test
    runner directly.

    Usage::

        runner = get_mutant_runner(max_children)
        runner.startup()
        for mutant in mutants:
            while not runner.has_capacity():
                register_result(runner.wait_for_result())
            runner.submit(mutant_name, tests, cpu_time_limit, estimated_time)
        runner.signal_work_complete()
        while runner.pending_count() > 0:
            register_result(runner.wait_for_result())
        runner.shutdown()
    """

    @abstractmethod
    def startup(self) -> None:
        """Called once before mutation testing begins."""

    @abstractmethod
    def submit(self, mutant_name: str, tests: list[str] | None, cpu_time_limit: int, estimated_time: float) -> None:
        """Submit a mutant for testing.

        Does not wait for the result, but may block while handing the work off
        if the runner's intake is full.

        Args:
            mutant_name: The mutant identifier (e.g. 'module.func__mutmut_1').
            tests: Test node ids to run, or None for the whole test suite. An empty list is "no tests".
            cpu_time_limit: CPU-time limit in seconds for the test run.
            estimated_time: Estimated test duration, used for timeout tracking.
        """

    @abstractmethod
    def has_capacity(self) -> bool:
        """True if we can submit more work without exceeding max workers."""

    @abstractmethod
    def wait_for_result(self, timeout: float | None = None) -> MutantResult:
        """Block until one result is available and return it."""

    @abstractmethod
    def pending_count(self) -> int:
        """Number of in-flight mutants awaiting results."""

    @abstractmethod
    def signal_work_complete(self) -> None:
        """Signal that no more work will be submitted.

        Called after all mutants have been submitted but before waiting for the
        final results. Runners with a coordinator process use this to close the
        work pipe; others treat it as a no-op. ``confirm_survivors`` submits
        while results come in, so it leaves this to ``shutdown()``.
        """

    def stop_all_workers(self) -> None:
        """Terminate all in-flight workers (best effort). Default is a no-op."""

    @abstractmethod
    def shutdown(self) -> None:
        """Called after all mutants are tested. Clean up resources."""

    @abstractmethod
    def collect_stats(self, tests: Iterable[str] | None) -> int:
        """Run stats collection. Returns an exit code."""

    @abstractmethod
    def run_clean_tests(self, tests: Iterable[str]) -> int:
        """Run the clean (unmutated) tests. Returns an exit code."""

    @abstractmethod
    def run_forced_fail(self) -> int:
        """Run the forced-fail test. Returns an exit code."""

    @abstractmethod
    def list_all_tests(self) -> ListAllTestsResult:
        """List all tests in the test suite."""


class ForkServerRunner(MutantRunner):
    """Fork-safe mutation runner using a single fork server.

    Architecture::

        Parent (clean) -> Fork server (imports pytest) -> N concurrent children

    The parent never imports pytest/conftest, so it stays fork-safe. The
    fork server imports pytest exactly once, then forks a grandchild per
    mutant; each grandchild runs one mutant's tests and exits. This is both
    faster than forking a fresh pytest per mutant (one import instead of N) and
    compatible with fork-unsafe libraries like gevent, grpc, and torch.

    If the fork server crashes, in-flight mutants are re-submitted to a fresh
    fork server up to ``max_restarts`` times before a ForkServerCrashError
    is raised.
    """

    class RunningChild(NamedTuple):
        """Info about a grandchild currently running a mutant's tests."""

        mutant_name: str
        start_time: float
        wall_timeout: float

    # Default maximum number of fork server restarts before giving up.
    DEFAULT_MAX_RESTARTS = 3

    def __init__(
        self,
        max_workers: int,
        test_runner_class: type[TestRunner],
        test_runner_args: dict[str, Any],
        debug: bool = False,
        max_restarts: int | None = None,
    ) -> None:
        self._logger = get_logger(__name__)
        self.max_workers = max_workers
        self.test_runner_class = test_runner_class
        self.test_runner_args = test_runner_args
        self.debug = debug
        self.max_restarts = max_restarts if max_restarts is not None else self.DEFAULT_MAX_RESTARTS

        self.work_pipe_read: int | None = None
        self.work_pipe_write: int | None = None
        self.result_pipe_read: int | None = None
        self.result_pipe_write: int | None = None

        self.forkserver_pid: int | None = None
        self._pending: set[str] = set()  # mutant_names in flight
        # mutant_name -> (tests, cpu_time_limit, estimated_time, start_time)
        self._pending_work: dict[str, tuple[list[str], int, float, datetime]] = {}
        self._shutting_down = False
        self._restart_count = 0
        self._crash_exit_codes: list[int] = []
        self._no_tests_results: list[MutantResult] = []

    def startup(self) -> None:
        gc.freeze()
        self._start_forkserver()

    def _start_forkserver(self) -> None:
        """Start a fresh fork server process with new pipes.

        Can be called more than once for crash recovery; each call creates fresh
        pipes and a new fork server.
        """
        self.work_pipe_read, self.work_pipe_write = os.pipe()
        self.result_pipe_read, self.result_pipe_write = os.pipe()

        pid = os.fork()
        if pid == 0:
            # Child: become the fork server.
            _drop_inherited_stop_handlers(signal.default_int_handler)
            os.close(self.work_pipe_write)
            os.close(self.result_pipe_read)
            try:
                self._forkserver_main(self.work_pipe_read, self.result_pipe_write)
            except Exception as e:
                self._write_crash_log(e)
                os._exit(1)
            os._exit(0)

        # Parent: close the child's ends.
        os.close(self.work_pipe_read)
        os.close(self.result_pipe_write)
        self.forkserver_pid = pid
        self._logger.info(f"Started fork server (pid={pid})")

    def _restart_forkserver_with_pending_work(self, exit_code: int = -1) -> None:
        """Restart the fork server and re-submit all pending work.

        Raises ForkServerCrashError once ``max_restarts`` is exceeded.
        """
        self._restart_count += 1
        self._crash_exit_codes.append(exit_code)

        crash_log_path = get_log_file_path().parent / ".forkserver-crash.log"
        pending_mutants = list(self._pending)
        self._logger.error(
            f"Fork server crashed with exit code {exit_code}. "
            f"Check {crash_log_path} and {get_log_file_path()} for details."
        )
        self._logger.error(f"Pending mutants at time of crash ({len(pending_mutants)}): {pending_mutants}")

        if self._restart_count > self.max_restarts:
            raise ForkServerCrashError(
                exit_code=-1,
                lost_mutants=list(self._pending),
                crash_log=str(crash_log_path) if crash_log_path.exists() else None,
            )

        lost_count = len(self._pending)
        self._logger.warning(
            f"Fork server crashed, restarting (attempt {self._restart_count}/{self.max_restarts}), "
            f"re-submitting {lost_count} pending mutant(s)"
        )

        pending_work_copy = dict(self._pending_work)

        self._start_forkserver()

        if self.work_pipe_write is None:
            raise RuntimeError("Failed to restart fork server - work pipe not created")
        for mutant_name, (tests, cpu_time_limit, estimated_time, _) in pending_work_copy.items():
            send_message(self.work_pipe_write, (mutant_name, list(tests), cpu_time_limit))
            self._pending_work[mutant_name] = (tests, cpu_time_limit, estimated_time, datetime.now())
            self._logger.debug(f"Re-submitted {mutant_name} to new fork server")

        self._logger.info(f"Fork server restarted, {lost_count} mutant(s) re-submitted")

    def _write_crash_log(self, exception: Exception) -> None:
        """Best-effort dump of fork server crash info for debugging."""
        crash_file = get_log_file_path().parent / ".forkserver-crash.log"
        try:
            crash_file.parent.mkdir(parents=True, exist_ok=True)
            with open(crash_file, "w") as f:
                f.write(f"Fork server crash at {datetime.now()}\n")
                f.write(f"Exception: {exception}\n")
                f.write(traceback.format_exc())
        except Exception:
            pass

    def _setup_sigchld_pipe(self) -> tuple[int, int]:
        """Set up a self-pipe so SIGCHLD wakes the fork server's select()."""
        sigchld_pipe_r, sigchld_pipe_w = os.pipe()
        os.set_blocking(sigchld_pipe_r, False)
        os.set_blocking(sigchld_pipe_w, False)

        def sigchld_handler(signum: int, frame: Any) -> None:
            # Write a byte to wake up select(); ignore a full pipe.
            try:
                os.write(sigchld_pipe_w, b"c")
            except (BlockingIOError, OSError):
                pass

        signal.signal(signal.SIGCHLD, sigchld_handler)
        return sigchld_pipe_r, sigchld_pipe_w

    def _wait_for_child_event(self, sigchld_pipe_r: int, timeout: float | None) -> bool:
        """Block until a child exits (SIGCHLD) or the timeout elapses.

        Returns True if a child may be ready to reap, False on timeout.
        """
        try:
            readable, _, _ = select.select([sigchld_pipe_r], [], [], timeout)
            if readable:
                try:
                    while os.read(sigchld_pipe_r, 1024):
                        pass
                except BlockingIOError:
                    pass  # Expected once the pipe is drained.
                return True
            return False
        except InterruptedError:
            return True  # Interrupted by a signal; check anyway.

    def _forkserver_main(self, work_fd: int, result_fd: int) -> None:
        """Fork server: import pytest once, then fork a grandchild per mutant."""
        # The parent owns shutdown, so ignore SIGINT here.
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        if config().log_to_file or config().debug:
            setup_file_logging()
        forkserver_logger = get_logger("mutmut.forkserver")
        forkserver_logger.info(f"Fork server starting (pid={os.getpid()})")

        test_runner: TestRunner = self.test_runner_class(**self.test_runner_args)

        # Warm up with stdout/stderr suppressed so collection output does not
        # corrupt the interactive terminal.
        old_stdout, old_stderr = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = open(os.devnull, "w")
        try:
            test_runner.warm_up()
        finally:
            sys.stdout, sys.stderr = old_stdout, old_stderr
        forkserver_logger.info("Test runner initialized, ready for work")

        # Set up the SIGCHLD pipe AFTER warm_up: libraries like gevent may
        # monkey-patch signals during import/collection.
        sigchld_pipe_r, sigchld_pipe_w = self._setup_sigchld_pipe()
        forkserver_logger.debug("SIGCHLD notification pipe set up")

        running: dict[int, ForkServerRunner.RunningChild] = {}

        def terminate(signum: int, frame: Any) -> None:
            # The parent SIGTERMs us on Ctrl-C, and a hangup reaches us directly.
            # Take the grandchildren down too, otherwise they are reparented to
            # init and keep burning CPU until their RLIMIT_CPU fires.
            for child_pid in list(running):
                _end_process_group(child_pid, signal.SIGKILL)
            os._exit(0)

        signal.signal(signal.SIGTERM, terminate)
        if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:  # Keep running under nohup.
            signal.signal(signal.SIGHUP, terminate)

        while True:
            self._reap_children(running, result_fd, forkserver_logger, sigchld_pipe_r, block=False)

            while len(running) >= self.max_workers:
                self._reap_children(running, result_fd, forkserver_logger, sigchld_pipe_r, block=True, timeout=1.0)

            readable, _, _ = select.select([work_fd, sigchld_pipe_r], [], [], 1.0)

            if sigchld_pipe_r in readable:
                self._reap_children(running, result_fd, forkserver_logger, sigchld_pipe_r, block=False)

            if work_fd not in readable:
                continue

            try:
                msg = recv_message(work_fd)
            except EOFError:
                break

            if msg is None:
                break

            mutant_name, tests, cpu_time_limit = msg

            # Wall-clock timeout is shorter than the CPU limit: multi-threaded
            # code can burn N*wall CPU seconds across N cores, so half the CPU
            # limit is a reasonable wall bound.
            wall_timeout = cpu_time_limit / 2
            forkserver_logger.debug(
                f"Received mutant: {mutant_name} ({len(tests)} tests, "
                f"cpu_limit={cpu_time_limit}s, wall_timeout={wall_timeout}s)"
            )

            child_pid = os.fork()
            if child_pid == 0:
                # Grandchild: run this mutant's tests under a CPU limit.
                _lead_own_process_group(0)
                _drop_inherited_stop_handlers(terminate)
                worker_logger = get_logger(f"mutmut.forkserver.worker.{os.getpid()}")
                worker_logger.debug(f"Starting {mutant_name} ({len(tests)} tests)")

                sys.stdout = sys.stderr = open(os.devnull, "w")

                _limit_cpu_time(cpu_time_limit)

                set_mutant_under_test(mutant_name)
                try:
                    exit_code = test_runner.run_tests(mutant_name=mutant_name, tests=tests)
                except Exception:
                    exit_code = SUSPICIOUS_EXIT_CODE

                worker_logger.debug(f"Finished {mutant_name}: exit={exit_code}")
                os._exit(exit_code)

            _lead_own_process_group(child_pid)
            running[child_pid] = self.RunningChild(mutant_name, time.time(), wall_timeout)
            # A background thread sends SIGXCPU when the wall timeout expires.
            register_timeout(child_pid, wall_timeout)

        forkserver_logger.info("Work queue exhausted, waiting for remaining children")
        while running:
            self._reap_children(running, result_fd, forkserver_logger, sigchld_pipe_r, block=True, timeout=1.0)

        try:
            os.close(sigchld_pipe_r)
            os.close(sigchld_pipe_w)
        except OSError:
            pass
        forkserver_logger.info("Fork server shutting down cleanly")

    def _reap_children(
        self,
        running: dict[int, RunningChild],
        result_fd: int,
        forkserver_logger: logging.Logger,
        sigchld_pipe_r: int,
        block: bool,
        timeout: float | None = None,
    ) -> None:
        """Reap completed grandchildren and stream their results to the parent."""
        if block:
            if not self._wait_for_child_event(sigchld_pipe_r, timeout):
                return  # Timeout reached, no child ready.

        # Reap ALL ready children in a loop: the kernel coalesces SIGCHLD, so a
        # single signal can cover several exits. Reaping only one per signal
        # would leave children unreaped and could hang select() forever.
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return  # No children.
            if pid == 0:
                return  # No more children ready.
            # The pid is free for reuse now, so its wall timeout must not fire.
            forget_timeout(pid)

            # Unknown pids (coverage helpers, pytest plugins, ...) are ignored.
            if pid not in running:
                continue

            child = running.pop(pid)
            _end_process_group(pid)
            exit_code = os.waitstatus_to_exitcode(status)
            duration = time.time() - child.start_time
            forkserver_logger.debug(f"Completed {child.mutant_name}: exit={exit_code} ({duration:.3f}s)")
            send_message(result_fd, (child.mutant_name, exit_code, duration))

    def submit(self, mutant_name: str, tests: list[str] | None, cpu_time_limit: int, estimated_time: float) -> None:
        if tests is not None and not tests:
            # Matches ForkRunner: nothing to run, so resolve it here as "no tests"
            # rather than paying for a round trip through the fork server.
            self._no_tests_results.append(MutantResult(mutant_name=mutant_name, exit_code=33, duration=0.0))
            return

        if self.work_pipe_write is None:
            raise RuntimeError("ForkServerRunner not started - call startup() first")
        # Run fast tests first.
        tests_sorted = _fastest_first(tests)
        send_message(self.work_pipe_write, (mutant_name, tests_sorted, cpu_time_limit))
        self._pending.add(mutant_name)
        self._pending_work[mutant_name] = (tests_sorted, cpu_time_limit, estimated_time, datetime.now())

    def has_capacity(self) -> bool:
        return len(self._pending) < self.max_workers

    def signal_work_complete(self) -> None:
        """Close the work pipe so the fork server sees EOF and drains workers."""
        if self.work_pipe_write is None:
            return
        try:
            os.close(self.work_pipe_write)
        except OSError:
            pass
        finally:
            self.work_pipe_write = None
        self._logger.debug("Work pipe closed, fork server will drain remaining workers")

    def _check_forkserver_alive(self) -> None:
        """Detect a fork server crash and restart it, re-submitting pending work.

        A clean exit (code 0) is left alone. Raises ForkServerCrashError once
        the restart budget is exhausted.
        """
        if self.forkserver_pid is None:
            return
        try:
            pid, status = os.waitpid(self.forkserver_pid, os.WNOHANG)
            if pid == self.forkserver_pid:
                exit_code = os.waitstatus_to_exitcode(status)
                self.forkserver_pid = None

                if exit_code == 0:
                    self._logger.debug(f"Fork server (pid={pid}) exited cleanly")
                    return

                self._logger.warning(f"Fork server (pid={pid}) crashed with exit code {exit_code}")
                self._restart_forkserver_with_pending_work(exit_code=exit_code)
        except ChildProcessError:
            self._logger.warning("Fork server process not found")
            self.forkserver_pid = None
            self._restart_forkserver_with_pending_work(exit_code=-1)

    def wait_for_result(self, timeout: float | None = None) -> MutantResult:
        if self._no_tests_results:
            return self._no_tests_results.pop(0)
        if self.result_pipe_read is None:
            raise RuntimeError("ForkServerRunner not started - call startup() first")
        while True:
            self._check_forkserver_alive()

            r, _, _ = select.select([self.result_pipe_read], [], [], timeout or 1.0)
            if not r:
                if timeout is not None:
                    raise Empty()
                continue

            try:
                mutant_name, exit_code, duration = recv_message(self.result_pipe_read)
            except EOFError as err:
                self._check_forkserver_alive()
                raise ForkServerCrashError(exit_code=-1, lost_mutants=list(self._pending), crash_log=None) from err

            self._pending.discard(mutant_name)
            self._pending_work.pop(mutant_name, None)

            return MutantResult(mutant_name=mutant_name, exit_code=exit_code, duration=duration)

    def pending_count(self) -> int:
        # Queued no-test results are submitted work nobody has collected yet.
        return len(self._pending) + len(self._no_tests_results)

    def stop_all_workers(self) -> None:
        if self.forkserver_pid:
            try:
                os.kill(self.forkserver_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def shutdown(self) -> None:
        """Close the work pipe, drain remaining results, and reap the fork server."""
        if self._shutting_down:
            return
        self._shutting_down = True

        self._logger.info("ForkServerRunner shutting down")

        self.signal_work_complete()

        # Drain any results still in flight so completed work is captured.
        while self._pending:
            try:
                result = self.wait_for_result(timeout=1.0)
                self._pending.discard(result.mutant_name)
                self._pending_work.pop(result.mutant_name, None)
            except (Empty, ForkServerCrashError):
                break

        if self.forkserver_pid:
            try:
                os.waitpid(self.forkserver_pid, 0)
            except ChildProcessError:
                pass

        if self.result_pipe_read is not None:
            try:
                os.close(self.result_pipe_read)
            except OSError:
                pass

        gc.unfreeze()
        self._logger.info("ForkServerRunner shutdown complete")

    # All test-running operations go through these two, so the parent only ever holds
    # test_runner_class and never imports pytest or a conftest itself.
    def _run_in_child(self, operation: Callable[[TestRunner], T]) -> T:
        """Run `operation` against a fresh TestRunner in a child, return its result."""

        def in_child() -> T:
            return operation(self.test_runner_class(**self.test_runner_args))

        result: T
        result, output = run_in_fork_with_result(in_child, capture_output=True)
        if output:
            sys.stdout.write(output)
        return result

    def _exit_code_from_child(self, operation: Callable[[TestRunner], int]) -> int:
        """Run `operation` against a fresh TestRunner in a child, return its code."""

        def in_child() -> int:
            return operation(self.test_runner_class(**self.test_runner_args))

        exit_code, output = cast(tuple[int, str], run_in_fork(in_child, capture_output=True))
        if output:
            sys.stdout.write(output)
        return exit_code

    def collect_stats(self, tests: Iterable[str] | None) -> int:
        """Collect stats in a child, then merge what it measured back into state()."""
        tests_list = list(tests) if tests is not None else None

        def run_stats(child_runner: TestRunner) -> dict[str, Any]:
            exit_code = child_runner.run_stats(tests=tests_list or [])
            return StatsResult(
                exit_code=exit_code,
                tests_by_mangled_function_name=dict(state().tests_by_mangled_function_name),
                duration_by_test=dict(state().duration_by_test),
                stats_time=state().stats_time or 0.0,
                function_dependencies=dict(state().function_dependencies),
                lines_by_function_and_test=state().lines_by_function_and_test,
            ).to_dict()

        result = StatsResult.from_dict(self._run_in_child(run_stats))

        for k, v in result.tests_by_mangled_function_name.items():
            state().tests_by_mangled_function_name[k] |= v
        state().duration_by_test.update(result.duration_by_test)
        state().stats_time = result.stats_time
        for k, v in result.function_dependencies.items():
            state().function_dependencies[k] = v
        merge_line_data(state().lines_by_function_and_test, result.lines_by_function_and_test)

        return result.exit_code

    def run_clean_tests(self, tests: Iterable[str]) -> int:
        tests_list = list(tests)
        return self._exit_code_from_child(lambda child_runner: child_runner.run_clean_tests(tests=tests_list))

    def run_forced_fail(self) -> int:
        return self._exit_code_from_child(lambda child_runner: child_runner.run_forced_fail())

    def list_all_tests(self) -> ListAllTestsResult:
        data = self._run_in_child(lambda child_runner: {"ids": list(child_runner.list_all_tests().ids)})
        return ListAllTestsResult(ids=set(data["ids"]))


class ForkRunner(MutantRunner):
    """Runner that uses os.fork() for process isolation.

    This is the traditional mutmut approach - fast, but it can misbehave with
    libraries like gevent, grpc, and torch when forking from a parent process
    that has already imported test code. For those, use ForkServerRunner instead.
    """

    def __init__(self, max_workers: int, test_runner: TestRunner, debug: bool = False) -> None:
        self.max_workers = max_workers
        self.test_runner = test_runner
        self.debug = debug
        self._running: dict[int, RunningWorker] = {}  # pid -> RunningWorker
        self._no_tests_results: list[MutantResult] = []

    def startup(self) -> None:
        # Freeze the GC so the forked children inherit a stable heap and do not
        # thrash collecting objects the parent already owns.
        gc.freeze()

    def submit(self, mutant_name: str, tests: list[str] | None, cpu_time_limit: int, estimated_time: float) -> None:
        if tests is not None and not tests:
            self._no_tests_results.append(MutantResult(mutant_name=mutant_name, exit_code=33, duration=0.0))
            return

        pid = os.fork()
        if pid == 0:
            # In the child.
            _lead_own_process_group(0)
            _drop_inherited_stop_handlers(signal.default_int_handler)
            set_mutant_under_test(mutant_name)

            # Run fast tests first.
            tests_sorted = _fastest_first(tests)

            _limit_cpu_time(cpu_time_limit)

            if not self.debug:
                sys.stdout = sys.stderr = open(os.devnull, "w")

            try:
                result = self.test_runner.run_tests(mutant_name=mutant_name, tests=tests_sorted)
            except Exception:
                result = SUSPICIOUS_EXIT_CODE
            os._exit(result)
        else:
            # In the parent.
            _lead_own_process_group(pid)
            cfg = config()
            wall_time_limit_s = (estimated_time + cfg.timeout_constant) * cfg.timeout_multiplier
            register_timeout(pid=pid, timeout_s=wall_time_limit_s)
            self._running[pid] = RunningWorker(mutant_name, datetime.now(), estimated_time)

    def has_capacity(self) -> bool:
        return len(self._running) < self.max_workers

    def wait_for_result(self, timeout: float | None = None) -> MutantResult:
        if self._no_tests_results:
            return self._no_tests_results.pop(0)

        pid, wait_status = os.wait()
        # Unknown pids are ignored, as in the fork server: processes started by the
        # stats run in this process, or reparented to us when mutmut is PID 1.
        while pid not in self._running:
            pid, wait_status = os.wait()
        exit_code = os.waitstatus_to_exitcode(wait_status)
        # The pid is free for reuse now, so its wall timeout must not fire.
        forget_timeout(pid)

        worker = self._running.pop(pid)
        _end_process_group(pid)
        duration = (datetime.now() - worker.start_time).total_seconds()
        return MutantResult(mutant_name=worker.mutant_name, exit_code=exit_code, duration=duration)

    def pending_count(self) -> int:
        # Queued no-test results count as pending: they are submitted work that
        # nobody has collected yet, even though they never occupied a worker slot.
        return len(self._running) + len(self._no_tests_results)

    def signal_work_complete(self) -> None:
        """No-op for ForkRunner (there is no fork server to signal)."""

    def stop_all_workers(self) -> None:
        for pid in list(self._running):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def shutdown(self) -> None:
        while self._running:
            try:
                self.wait_for_result()
            except ChildProcessError:
                break
        gc.unfreeze()

    def collect_stats(self, tests: Iterable[str] | None) -> int:
        # Already in a clean process, so run stats directly without forking.
        return self.test_runner.run_stats(tests=tests or [])

    def run_clean_tests(self, tests: Iterable[str]) -> int:
        return self.test_runner.run_clean_tests(tests=tests)

    def run_forced_fail(self) -> int:
        return self.test_runner.run_forced_fail()

    def list_all_tests(self) -> ListAllTestsResult:
        return self.test_runner.list_all_tests()


@dataclass
class _SpawnedJob:
    """A mutant being tested by a SpawnRunner worker process."""

    process: subprocess.Popen[str]
    mutant_name: str
    start_time: datetime
    deadline: float
    timed_out: bool = False


class SpawnRunner(MutantRunner):
    """Runner that tests each mutant in a freshly started Python process.

    Needs no os.fork(), so it is the one that works on Windows. A new process inherits
    nothing, so each worker pays for the interpreter start, the pytest import and the
    test collection itself. To hide part of that, a replacement worker is started as
    soon as a result is collected, and imports pytest while it waits for its mutant.

    There is no CPU-time limit here, only the wall-clock one.
    """

    def __init__(self, *, max_workers: int, test_runner: TestRunner, debug: bool = False) -> None:
        self.max_workers = max_workers
        self.test_runner = test_runner
        self.debug = debug
        self._accepting_work = True
        self._idle: list[subprocess.Popen[str]] = []
        self._running: dict[int, _SpawnedJob] = {}  # pid -> job
        self._exited_pids: Queue[int] = Queue()
        self._no_tests_results: list[MutantResult] = []

    def startup(self) -> None:
        """No-op: workers are started when there is work for them."""

    def _start_worker(self) -> subprocess.Popen[str]:
        output = None if self.debug else subprocess.DEVNULL
        return subprocess.Popen(
            [sys.executable, "-m", "mutmut.workers.spawn_worker"],
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=output,
            encoding="utf-8",
        )

    @staticmethod
    def _send_job(process: subprocess.Popen[str], job: str) -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(job)
            process.stdin.close()
        except OSError:
            pass  # The worker died while idle, or was killed. Its exit code is reported like any other result.

    def _report_exit(self, process: subprocess.Popen[str]) -> None:
        process.wait()
        self._exited_pids.put(process.pid)

    def submit(self, mutant_name: str, tests: list[str] | None, cpu_time_limit: int, estimated_time: float) -> None:
        if tests is not None and not tests:
            self._no_tests_results.append(MutantResult(mutant_name=mutant_name, exit_code=33, duration=0.0))
            return

        process = self._idle.pop() if self._idle else self._start_worker()
        # Run fast tests first.
        tests_sorted = _fastest_first(tests)
        cfg = config()
        durations = state().duration_by_test
        # None is the whole suite, whose tests need their limits too.
        test_durations = dict(durations) if tests is None else {t: durations[t] for t in tests_sorted if t in durations}
        # json.dumps escapes non-ASCII, so the encoding of the worker's stdin does not matter.
        job = (
            json.dumps(
                {
                    "mutant_name": mutant_name,
                    "tests": tests_sorted,
                    "test_durations": test_durations,
                    "timeout_constant": cfg.timeout_constant,
                    "timeout_multiplier": cfg.timeout_multiplier,
                }
            )
            + "\n"
        )
        # A worker reads its job only once it has imported pytest. A job larger than the pipe
        # buffer (4 KiB on Windows) would block this thread until then, and no other worker
        # would get a job meanwhile.
        Thread(target=self._send_job, args=(process, job), daemon=True).start()

        wall_time_limit_s = (estimated_time + cfg.timeout_constant) * cfg.timeout_multiplier
        self._running[process.pid] = _SpawnedJob(
            process=process,
            mutant_name=mutant_name,
            start_time=datetime.now(),
            deadline=time.monotonic() + wall_time_limit_s,
        )
        Thread(target=self._report_exit, args=(process,), daemon=True).start()

    def has_capacity(self) -> bool:
        return len(self._running) < self.max_workers

    def _kill_timed_out_workers(self) -> None:
        now = time.monotonic()
        for job in self._running.values():
            if not job.timed_out and job.deadline <= now:
                job.timed_out = True
                job.process.kill()

    def wait_for_result(self, timeout: float | None = None) -> MutantResult:
        if self._no_tests_results:
            return self._no_tests_results.pop(0)
        if not self._running:
            raise ChildProcessError("No mutant is being tested")

        while True:
            self._kill_timed_out_workers()
            try:
                # A blocked Queue.get() cannot be interrupted by Ctrl-C on Windows, so wake up regularly.
                pid = self._exited_pids.get(timeout=1.0)
            except Empty:
                continue
            return self._result_of_exited(pid)

    def _result_of_exited(self, pid: int) -> MutantResult:
        job = self._running.pop(pid)
        if self._accepting_work:
            self._idle.append(self._start_worker())

        exit_code = job.process.returncode
        if job.timed_out:
            exit_code = _TIMEOUT_EXIT_CODE
        elif exit_code >= _FIRST_NTSTATUS_ERROR:
            exit_code = -11  # Reported as "segfault", like a SIGSEGV death on POSIX.
        duration = (datetime.now() - job.start_time).total_seconds()
        return MutantResult(mutant_name=job.mutant_name, exit_code=exit_code, duration=duration)

    def pending_count(self) -> int:
        return len(self._running) + len(self._no_tests_results)

    def signal_work_complete(self) -> None:
        self._accepting_work = False

    def _stop_idle_workers(self) -> None:
        for process in self._idle:
            process.kill()
            process.wait()
            assert process.stdin is not None
            process.stdin.close()
        self._idle.clear()

    def stop_all_workers(self) -> None:
        self._accepting_work = False
        for job in self._running.values():
            job.process.kill()
        self._stop_idle_workers()

    def shutdown(self) -> None:
        self._accepting_work = False
        while self._running:
            self.wait_for_result()
        self._stop_idle_workers()

    def collect_stats(self, tests: Iterable[str] | None) -> int:
        return self.test_runner.run_stats(tests=tests or [])

    def run_clean_tests(self, tests: Iterable[str]) -> int:
        return self.test_runner.run_clean_tests(tests=tests)

    def run_forced_fail(self) -> int:
        return self.test_runner.run_forced_fail()

    def list_all_tests(self) -> ListAllTestsResult:
        return self.test_runner.list_all_tests()


@dataclass
class _WarmJob:
    mutant_name: str
    tests: list[str]
    cpu_time_limit: int
    estimated_time: float
    start_time: datetime


@dataclass
class _WarmWorker:
    process: subprocess.Popen[str]
    job: _WarmJob | None = None
    job_seconds: float = 0.0
    deadline: float = 0.0
    is_ready: bool = False
    mutants_tested: int = 0


class WarmSpawnRunner(SpawnRunner):
    """SpawnRunner that first shows each mutant to a warm worker, which tests many mutants.

    A warm worker (``warm_worker``) has pytest imported and the tests collected. Its mutants
    share a process, so it is only believed when it proves a kill. SpawnRunner tests every
    other mutant in a new process.
    """

    def __init__(
        self, *, max_workers: int, test_runner: TestRunner, mutants_per_worker: int, debug: bool = False
    ) -> None:
        super().__init__(max_workers=max_workers, test_runner=test_runner, debug=debug)
        self.mutants_per_worker = mutants_per_worker
        self._warm: dict[int, _WarmWorker] = {}
        self._ending: list[subprocess.Popen[str]] = []
        # A process with a message of that warm worker, or with None when it has ended. Not its
        # pid, which the OS may have given to a new worker by the time the event is handled.
        self._events: Queue[tuple[subprocess.Popen[str], dict[str, bool | str | None] | None]] = Queue()
        self._kills = 0
        self._lost_workers = 0
        self._refused: set[str] = set()
        self._missed_kills = 0

    def _warm_workers_pay_off(self) -> bool:
        """False once too many died or hung, or hardly any mutant that is killed is killed by them."""
        # A new one has to collect all tests again. A missed kill only costs the time of a few tests.
        too_many_lost = self._lost_workers > self._kills // 10 + self.max_workers
        too_many_missed = self._missed_kills > 10 * (self._kills + self.max_workers)
        return not (too_many_lost or too_many_missed)

    def _warn_if_they_do_not(self) -> None:
        if not self._warm_workers_pay_off():
            warnings.warn(
                "spawn_mutants_per_worker does not work for these tests (debug = true shows their output)."
                " Using a new process per mutant."
            )

    def _start_warm_worker(self) -> _WarmWorker:
        process = subprocess.Popen(
            [sys.executable, "-m", "mutmut.workers.warm_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None if self.debug else subprocess.DEVNULL,
            encoding="utf-8",
        )
        Thread(target=self._read_messages, args=(process,), daemon=True).start()
        worker = self._warm[process.pid] = _WarmWorker(process)
        return worker

    def _read_messages(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        with process.stdout:
            try:
                for line in process.stdout:
                    self._events.put((process, json.loads(line)))
            except ValueError:  # Something else wrote there, such as a sitecustomize module.
                process.kill()
        self._report_exit(process)

    def _report_exit(self, process: subprocess.Popen[str]) -> None:
        process.wait()
        self._events.put((process, None))

    @staticmethod
    def _send_warm_job(process: subprocess.Popen[str], line: str) -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(line)
            process.stdin.flush()
        except (OSError, ValueError):
            pass  # The worker died or was killed, which _read_messages reports.

    def submit(self, mutant_name: str, tests: list[str] | None, cpu_time_limit: int, estimated_time: float) -> None:
        if tests is None:
            super().submit(mutant_name, tests, cpu_time_limit, estimated_time)
            return
        quick_tests, seconds = self._quick_tests(tests)
        if not quick_tests or not self._warm_workers_pay_off():
            super().submit(mutant_name, tests, cpu_time_limit, estimated_time)
            return
        worker = next((w for w in self._warm.values() if w.job is None), None) or self._start_warm_worker()
        worker.job = _WarmJob(mutant_name, tests, cpu_time_limit, estimated_time, start_time=datetime.now())
        worker.job_seconds = seconds
        self._set_deadline(worker)
        job = {
            "mutant_name": mutant_name,
            "tests": quick_tests,
            "seconds": _SECONDS_IN_WARM_WORKER,
            # Tight, since a mutant that hangs is tested again with the real time limit.
            "seconds_per_call": 2 + 5 * seconds,
        }
        line = json.dumps(job) + "\n"
        # In a thread for the same reason as in SpawnRunner.submit().
        Thread(target=self._send_warm_job, args=(worker.process, line), daemon=True).start()

    @staticmethod
    def _quick_tests(tests: list[str]) -> tuple[list[str], float]:
        """The fastest tests, as many as a warm worker has time for, and how long they take."""
        quick_tests: list[str] = []
        seconds = 0.0
        for test in sorted(tests, key=lambda test_name: state().duration_by_test[test_name]):
            if seconds + state().duration_by_test[test] > _SECONDS_IN_WARM_WORKER:
                break
            seconds += state().duration_by_test[test]
            quick_tests.append(test)
        return quick_tests, seconds

    def _set_deadline(self, worker: _WarmWorker) -> None:
        cfg = config()
        # A ready worker runs the tests up to three times. Before that it collects all tests, which may take long.
        seconds = 3 * worker.job_seconds if worker.is_ready else sum(state().duration_by_test.values())
        worker.deadline = time.monotonic() + (seconds + cfg.timeout_constant) * cfg.timeout_multiplier

    def _busy(self) -> int:
        return len(self._running) + sum(worker.job is not None for worker in self._warm.values())

    def has_capacity(self) -> bool:
        return self._busy() < self.max_workers

    def pending_count(self) -> int:
        return self._busy() + len(self._no_tests_results)

    def _test_in_new_process(self, job: _WarmJob) -> None:
        super().submit(job.mutant_name, job.tests, job.cpu_time_limit, job.estimated_time)
        # The time in the warm worker counts too.
        next(reversed(self._running.values())).start_time = job.start_time

    def _lose(self, worker: _WarmWorker) -> None:
        """Go on without a warm worker that died or hangs."""
        del self._warm[worker.process.pid]
        worker.process.kill()
        self._close_stdin(worker.process)
        if worker.job is None:
            return
        self._lost_workers += 1
        self._test_in_new_process(worker.job)
        self._warn_if_they_do_not()

    def _dismiss(self, worker: _WarmWorker) -> None:
        """Let an idle warm worker end by itself, so that it removes its temporary files."""
        del self._warm[worker.process.pid]
        self._close_stdin(worker.process)
        self._ending = [process for process in self._ending if process.poll() is None]
        if len(self._ending) >= self.max_workers:
            self._ending.pop(0).kill()  # It hangs.
        self._ending.append(worker.process)

    @staticmethod
    def _close_stdin(process: subprocess.Popen[str]) -> None:
        def close() -> None:
            assert process.stdin is not None
            try:
                process.stdin.close()
            except OSError:
                pass  # The process has died, with a job that it did not read.

        # Closing waits for a write that is still blocked, as long as a process the tests started holds the pipe.
        Thread(target=close, daemon=True).start()

    def wait_for_result(self, timeout: float | None = None) -> MutantResult:
        if self._no_tests_results:
            return self._no_tests_results.pop(0)
        if not self._busy():
            raise ChildProcessError("No mutant is being tested")

        while True:
            self._kill_timed_out_workers()
            for worker in list(self._warm.values()):
                if worker.job is not None and worker.deadline <= time.monotonic():
                    self._lose(worker)
            try:
                process, message = self._events.get(timeout=1.0)
            except Empty:
                continue
            job = self._running.get(process.pid)
            if job is not None and job.process is process:
                result = self._result_of_exited(process.pid)
                if result.mutant_name in self._refused:
                    self._refused.remove(result.mutant_name)
                    self._missed_kills += result.exit_code == 1
                    self._warn_if_they_do_not()
                return result
            worker_or_none = self._warm.get(process.pid)
            if worker_or_none is not None and worker_or_none.process is process:
                killed = self._handle_message(worker_or_none, message)
                if killed is not None:
                    return killed

    def _handle_message(self, worker: _WarmWorker, message: dict[str, bool | str | None] | None) -> MutantResult | None:
        if message is None:
            self._lose(worker)
            return None
        if "ready" in message:
            worker.is_ready = True
            self._set_deadline(worker)
            return None
        job, worker.job = worker.job, None
        assert job is not None
        worker.mutants_tested += 1
        if worker.mutants_tested >= self.mutants_per_worker:
            self._dismiss(worker)
        killed_by = message["killed_by"]
        if not isinstance(killed_by, str):
            self._refused.add(job.mutant_name)
            self._test_in_new_process(job)
            return None
        self._kills += 1
        duration = (datetime.now() - job.start_time).total_seconds()
        return MutantResult(mutant_name=job.mutant_name, exit_code=1, duration=duration, first_failing_test=killed_by)

    def stop_all_workers(self) -> None:
        super().stop_all_workers()
        for process in self._ending:
            process.kill()
        for worker in self._warm.values():
            worker.process.kill()
            self._close_stdin(worker.process)
        self._warm.clear()

    def shutdown(self) -> None:
        self._accepting_work = False
        while self._busy():
            self.wait_for_result()
        self._stop_idle_workers()
        for worker in list(self._warm.values()):
            self._dismiss(worker)
        deadline = time.monotonic() + _SECONDS_TO_END
        for process in self._ending:
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def get_mutant_runner(max_workers: int = 1) -> MutantRunner:
    """Create a MutantRunner based on the configured ``process_isolation``.

    Args:
        max_workers: Maximum number of concurrent workers.

    Returns:
        A MutantRunner instance.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")

    if config().process_isolation == ProcessIsolation.FORKSERVER:
        return ForkServerRunner(
            max_workers=max_workers,
            test_runner_class=PytestRunner,
            test_runner_args={},
            debug=config().debug,
            max_restarts=config().max_forkserver_restarts,
        )

    if config().process_isolation == ProcessIsolation.SPAWN:
        # A warm worker stops at the first test that fails, so it cannot record all killers.
        if config().spawn_mutants_per_worker > 1 and not config().record_all_killers:
            return WarmSpawnRunner(
                max_workers=max_workers,
                test_runner=PytestRunner(),
                mutants_per_worker=config().spawn_mutants_per_worker,
                debug=config().debug,
            )
        return SpawnRunner(max_workers=max_workers, test_runner=PytestRunner(), debug=config().debug)

    pytest_runner = PytestRunner()
    pytest_runner.prepare_main_test_run()
    return ForkRunner(max_workers=max_workers, test_runner=pytest_runner, debug=config().debug)
