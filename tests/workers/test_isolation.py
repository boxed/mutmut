"""Tests for fork isolation utilities."""

import gc
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest

from mutmut.__main__ import CatchOutput
from mutmut.configuration import ProcessIsolation
from mutmut.configuration import config
from mutmut.configuration import reset_config
from mutmut.runners.harness import ListAllTestsResult
from mutmut.state import reset_state
from mutmut.state import state
from mutmut.stats import status_by_exit_code
from mutmut.workers import isolation
from mutmut.workers.isolation import ForkRunner
from mutmut.workers.isolation import ForkServerCrashError
from mutmut.workers.isolation import ForkServerRunner
from mutmut.workers.isolation import RunningWorker
from mutmut.workers.isolation import SpawnRunner
from mutmut.workers.isolation import WarmSpawnRunner
from mutmut.workers.isolation import get_mutant_runner
from mutmut.workers.isolation import recv_message
from mutmut.workers.isolation import run_in_fork
from mutmut.workers.isolation import run_in_fork_with_result
from mutmut.workers.isolation import send_message


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestRunInForkWithResult:
    """Tests for run_in_fork_with_result."""

    def test_returns_simple_value(self):
        """Function return value is passed back to parent."""
        result = run_in_fork_with_result(lambda: 42)
        assert result == 42

    def test_returns_complex_value(self):
        """Complex picklable objects are returned correctly."""
        result = run_in_fork_with_result(lambda: {"a": [1, 2, 3], "b": "hello"})
        assert result == {"a": [1, 2, 3], "b": "hello"}

    def test_passes_args_and_kwargs(self):
        """Arguments are passed to the function."""

        def add(a, b, multiplier=1):
            return (a + b) * multiplier

        result = run_in_fork_with_result(add, 2, 3, multiplier=10)
        assert result == 50

    def test_child_import_does_not_affect_parent(self):
        """Imports in child don't pollute parent's namespace."""

        def import_and_use():
            import json

            return json.dumps({"test": True})

        result = run_in_fork_with_result(import_and_use)
        assert result == '{"test": true}'

    def test_child_crash_raises_error(self):
        """Child process crash raises ChildProcessError."""

        def crash():
            raise RuntimeError("boom")

        with pytest.raises(ChildProcessError):
            run_in_fork_with_result(crash)

    def test_child_crash_includes_error_message(self):
        """ChildProcessError includes the original exception message."""

        def crash():
            raise RuntimeError("specific error message")

        with pytest.raises(ChildProcessError) as exc_info:
            run_in_fork_with_result(crash)

        assert "specific error message" in str(exc_info.value)

    def test_child_crash_includes_child_traceback(self):
        """Without this the parent only reports where it forked, not what failed."""

        def crash():
            def inner_frame_with_a_distinctive_name():
                raise RuntimeError("boom")

            inner_frame_with_a_distinctive_name()

        with pytest.raises(ChildProcessError) as exc_info:
            run_in_fork_with_result(crash)

        message = str(exc_info.value)
        assert "Traceback from the child process:" in message
        assert "inner_frame_with_a_distinctive_name" in message

    def test_no_temp_files_created(self, tmp_path, monkeypatch):
        """Pipe-based transport doesn't create temp files."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "mutants").mkdir()

        run_in_fork_with_result(lambda: "test")

        # No pickle files should exist
        assert not list(tmp_path.glob("**/*.pickle"))

    def test_returns_captured_child_output(self):
        """The output written under CatchOutput is returned with the result."""

        def emit():
            print("from the child")
            return 42

        with CatchOutput():
            result = run_in_fork_with_result(emit, capture_output=True)

        assert result == (42, "from the child\n")


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestRunInFork:
    """Tests for run_in_fork (returns exit code)."""

    def test_returns_zero_on_success(self):
        """Returns 0 when function returns 0."""
        result = run_in_fork(lambda: 0)
        assert result == 0

    def test_returns_function_exit_code(self):
        """Returns the exit code from the function."""
        result = run_in_fork(lambda: 42)
        assert result == 42

    def test_returns_one_on_exception(self):
        """Returns 1 when function raises."""

        def crash():
            raise RuntimeError("boom")

        result = run_in_fork(crash)
        assert result == 1

    def test_side_effects_in_child(self, tmp_path):
        """Side effects happen in child (verifiable via file)."""
        marker = tmp_path / "marker.txt"

        def create_marker():
            marker.write_text("created")
            return 0

        run_in_fork(create_marker)

        assert marker.read_text() == "created"

    def test_returns_captured_child_output(self):
        """The output written under CatchOutput is returned with the exit code."""

        def emit():
            print("from the child")
            return 3

        with CatchOutput():
            result = run_in_fork(emit, capture_output=True)

        assert result == (3, "from the child\n")


class TestForkServerCrashError:
    """Tests for ForkServerCrashError exception."""

    def test_error_message_includes_exit_code(self):
        """Exit code is included in message."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=[])
        assert "exit code: 1" in str(err)

    def test_error_message_lists_lost_mutants(self):
        """Lost mutants are listed in message."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=["mutant_1", "mutant_2"])
        assert "mutant_1" in str(err)
        assert "mutant_2" in str(err)
        assert "2 in-flight mutant(s)" in str(err)

    def test_truncates_long_mutant_list(self):
        """Only first 10 mutants shown, rest summarized."""
        mutants = [f"mutant_{i}" for i in range(15)]
        err = ForkServerCrashError(exit_code=1, lost_mutants=mutants)

        assert "mutant_0" in str(err)
        assert "mutant_9" in str(err)
        assert "mutant_10" not in str(err)
        assert "5 more" in str(err)

    def test_includes_resume_instructions(self):
        """Message includes how to resume."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=[])
        assert "mutmut run" in str(err)

    def test_includes_crash_log_path(self):
        """Crash log path is shown if provided."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=[], crash_log="mutants/.forkserver-crash.log")
        assert ".forkserver-crash.log" in str(err)

    def test_attributes_accessible(self):
        """Exception attributes are accessible."""
        err = ForkServerCrashError(exit_code=42, lost_mutants=["a", "b"], crash_log="/path/to/log")
        assert err.exit_code == 42
        assert err.lost_mutants == ["a", "b"]
        assert err.crash_log == "/path/to/log"

    def test_empty_lost_mutants(self):
        """Works correctly with empty lost mutants list."""
        err = ForkServerCrashError(exit_code=0, lost_mutants=[])
        assert "0 in-flight mutant(s)" in str(err)

    def test_no_crash_log(self):
        """Works correctly without crash log."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=["m1"])
        # Should not raise and should not include "Crash log:"
        msg = str(err)
        assert "Crash log:" not in msg

    def test_is_exception(self):
        """ForkServerCrashError is an Exception subclass."""
        err = ForkServerCrashError(exit_code=1, lost_mutants=[])
        assert isinstance(err, Exception)

    def test_can_be_raised_and_caught(self):
        """Exception can be raised and caught properly."""
        with pytest.raises(ForkServerCrashError) as exc_info:
            raise ForkServerCrashError(exit_code=255, lost_mutants=["test_mutant"], crash_log="/tmp/crash.log")

        assert exc_info.value.exit_code == 255
        assert exc_info.value.lost_mutants == ["test_mutant"]
        assert exc_info.value.crash_log == "/tmp/crash.log"


class TestForkRunnerNoTestMutants:
    """A mutant with no tests is resolved without forking, but it is still a result
    the caller has to be able to collect. See the drain loop in MutantRunner's docstring."""

    @staticmethod
    def _runner(max_workers=4):
        # test_runner is never touched on the no-tests path.
        return ForkRunner(max_workers=max_workers, test_runner=object(), debug=False)

    @staticmethod
    def _submit_without_tests(runner, mutant_name="mod.x_foo__mutmut_1"):
        runner.submit(mutant_name, [], cpu_time_limit=1, estimated_time=0.0)

    def test_submitting_without_tests_does_not_fork(self, monkeypatch):
        """No tests means no work, so no child process should be spawned."""

        def explode():
            raise AssertionError("os.fork() must not be called for a mutant with no tests")

        monkeypatch.setattr(os, "fork", explode, raising=False)
        self._submit_without_tests(self._runner())

    def test_queued_result_counts_as_pending(self):
        """pending_count() drives the caller's drain loop, so it has to see queued results."""
        runner = self._runner()
        self._submit_without_tests(runner)
        assert runner.pending_count() == 1

    def test_queued_result_does_not_consume_a_worker_slot(self):
        """Nothing is running, so capacity is unaffected however many are queued."""
        runner = self._runner(max_workers=1)
        self._submit_without_tests(runner, "mod.x_foo__mutmut_1")
        self._submit_without_tests(runner, "mod.x_foo__mutmut_2")
        assert runner.has_capacity()

    def test_documented_drain_loop_collects_the_result(self):
        """The submit/pending_count/wait_for_result loop must not drop the mutant."""
        runner = self._runner()
        self._submit_without_tests(runner)

        runner.signal_work_complete()
        drained = []
        while runner.pending_count() > 0:
            drained.append(runner.wait_for_result())

        assert [(r.mutant_name, r.exit_code) for r in drained] == [("mod.x_foo__mutmut_1", 33)]

    def test_queued_results_are_drained_in_submission_order(self):
        """Results are reported against mutant names, so order must stay stable."""
        runner = self._runner()
        for i in (1, 2, 3):
            self._submit_without_tests(runner, f"mod.x_foo__mutmut_{i}")

        drained = [runner.wait_for_result().mutant_name for _ in range(runner.pending_count())]

        assert drained == ["mod.x_foo__mutmut_1", "mod.x_foo__mutmut_2", "mod.x_foo__mutmut_3"]
        assert runner.pending_count() == 0


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestReapedWorkerTimeouts:
    """Once a worker is reaped its pid can be reused by any process, so its wall timeout has to go."""

    PID = 1_000_001

    def test_fork_runner_forgets_the_reaped_pid(self, monkeypatch):
        runner = ForkRunner(max_workers=1, test_runner=object(), debug=False)
        runner._running[self.PID] = RunningWorker("mod.x_foo__mutmut_1", datetime.now(), 0.0)
        forgotten = []
        monkeypatch.setattr(isolation, "forget_timeout", forgotten.append)
        monkeypatch.setattr(os, "wait", lambda: (self.PID, 0), raising=False)

        result = runner.wait_for_result()

        assert result.mutant_name == "mod.x_foo__mutmut_1"
        assert forgotten == [self.PID]

    def test_fork_server_forgets_the_reaped_pid(self, monkeypatch):
        runner = ForkServerRunner(max_workers=1, test_runner_class=object, test_runner_args={})
        running = {self.PID: ForkServerRunner.RunningChild("mod.x_foo__mutmut_1", time.time(), 60.0)}
        forgotten = []
        monkeypatch.setattr(isolation, "forget_timeout", forgotten.append)
        reaped = iter([(self.PID, 0), (0, 0)])
        monkeypatch.setattr(os, "waitpid", lambda pid, options: next(reaped))
        r, w = os.pipe()
        try:
            runner._reap_children(running, w, logging.getLogger(__name__), sigchld_pipe_r=-1, block=False)
            assert recv_message(r)[0] == "mod.x_foo__mutmut_1"
        finally:
            os.close(r)
            os.close(w)

        assert forgotten == [self.PID]


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
def test_forkserver_runner_sends_fast_tests_first(monkeypatch):
    """The test run stops at the first failure, so a mutant is killed soonest if its fastest tests run first."""
    monkeypatch.setattr(state(), "duration_by_test", {"test_slow": 3.0, "test_fast": 0.1, "test_medium": 1.0})
    runner = ForkServerRunner(max_workers=1, test_runner_class=object, test_runner_args={})
    r, runner.work_pipe_write = os.pipe()
    try:
        runner.submit(
            "mod.x_foo__mutmut_1", ["test_slow", "test_fast", "test_medium"], cpu_time_limit=1, estimated_time=0.0
        )
        assert recv_message(r) == ("mod.x_foo__mutmut_1", ["test_fast", "test_medium", "test_slow"], 1)
    finally:
        os.close(r)
        os.close(runner.work_pipe_write)


class _SleepingTestRunner:
    """Stands in for the pytest runner in the fork server: every mutant's tests take the same time and fail."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str | None, tests: list[str]) -> int:
        time.sleep(self.seconds)
        return 1


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
def test_forkserver_runner_reports_how_long_each_mutant_ran(tmp_path, monkeypatch):
    """
    The fork server reports the wall time of each mutant's test run.

    mutmut stores it in durations_by_key of the .meta file, which mutmut browse shows.
    The fork server measured it but sent only the exit code, so every duration was 0.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_a": 0.1})
    runner = ForkServerRunner(max_workers=1, test_runner_class=_SleepingTestRunner, test_runner_args={"seconds": 0.5})
    runner.startup()
    try:
        runner.submit("mod.x_foo__mutmut_1", ["test_a"], cpu_time_limit=60, estimated_time=0.1)
        result = runner.wait_for_result(timeout=30)
    finally:
        runner.shutdown()
        gc.unfreeze()  # startup() freezes the garbage collector of the whole test process.

    assert (result.mutant_name, result.exit_code) == ("mod.x_foo__mutmut_1", 1)
    assert 0.5 <= result.duration < 30


class _StartsHelperProcess:
    """Stands in for a test suite that starts a process pool and never shuts it down."""

    def __init__(self, pid_file: Path, alive_fd: int) -> None:
        self.pid_file = pid_file
        self.alive_fd = alive_fd

    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        helper = subprocess.Popen(["sleep", "60"], pass_fds=[self.alive_fd])
        self.pid_file.write_text(str(helper.pid))
        return 0


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_processes_started_by_a_mutant_end_with_it(isolation, tmp_path, monkeypatch):
    """Worker children exit with os._exit(), which skips the atexit hooks that shut pools
    down, so anything a mutant's tests start must be ended with the worker (#584)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_x": 0.0})
    pid_file = tmp_path / "helper.pid"
    # The helper holds the write end, so EOF on the read end means it has ended,
    # even if no init process reaps it (as in a container).
    alive_r, alive_w = os.pipe()
    if isolation == "fork":
        runner = ForkRunner(max_workers=1, test_runner=_StartsHelperProcess(pid_file, alive_w))
    else:
        runner = ForkServerRunner(
            max_workers=1,
            test_runner_class=_StartsHelperProcess,
            test_runner_args={"pid_file": pid_file, "alive_fd": alive_w},
        )
    runner.startup()
    try:
        runner.submit("mod.x_foo__mutmut_1", ["test_x"], cpu_time_limit=10, estimated_time=0.0)
        os.close(alive_w)
        runner.signal_work_complete()
        assert runner.wait_for_result().exit_code == 0
        runner.shutdown()

        readable, _, _ = select.select([alive_r], [], [], 5)
        assert readable and os.read(alive_r, 1) == b""
    finally:
        os.close(alive_r)
        try:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
        except (FileNotFoundError, ProcessLookupError):
            pass


class _Passes:
    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        return 0


class _NeverEnds:
    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        while True:
            pass


def _exit_code_under_a_hard_cpu_limit(isolation: str, test_runner_class: type, hard_limit: int) -> int:
    """The exit code of a worker whose own CPU limit is above `hard_limit`.

    A hard limit cannot be raised again, so a child of the test process takes it and reports through a pipe."""
    import resource

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        exit_code = 98
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (hard_limit, hard_limit))
            limited_process = os.getpid()
            if isolation == "fork":
                runner = ForkRunner(max_workers=1, test_runner=test_runner_class())
            else:
                runner = ForkServerRunner(max_workers=1, test_runner_class=test_runner_class, test_runner_args={})
            try:
                runner.startup()
                runner.submit("mod.x_foo__mutmut_1", ["test_x"], cpu_time_limit=hard_limit + 100, estimated_time=0.0)
            finally:
                if os.getpid() != limited_process:
                    os._exit(1)  # a worker that failed before its tests must not go on as this test
            runner.signal_work_complete()
            exit_code = runner.wait_for_result().exit_code
            runner.shutdown()
        finally:
            os.write(write_fd, str(exit_code).encode())
            os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    reported = os.read(read_fd, 100)
    os.close(read_fd)
    return int(reported)


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_worker_runs_the_tests_under_a_hard_cpu_limit_below_its_own(isolation, tmp_path, monkeypatch):
    """`ulimit -t` sets such a limit. The worker could not raise it and ended before its tests, as if killed."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_x": 0.0})

    assert _exit_code_under_a_hard_cpu_limit(isolation, _Passes, hard_limit=3600) == 0


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_worker_that_uses_up_a_hard_cpu_limit_below_its_own_times_out(isolation, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_x": 0.0})

    exit_code = _exit_code_under_a_hard_cpu_limit(isolation, _NeverEnds, hard_limit=2)

    assert status_by_exit_code[exit_code] == "timeout"


class _SlowTests:
    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        time.sleep(0.5)
        return 0


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
def test_fork_runner_ignores_children_that_are_not_workers(tmp_path, monkeypatch):
    """When mutmut is PID 1 in a container, processes a mutant's tests started are
    reparented to it, so os.wait() also returns pids that are not workers."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_x": 0.0})
    runner = ForkRunner(max_workers=1, test_runner=_SlowTests())
    runner.startup()
    runner.submit("mod.x_foo__mutmut_1", ["test_x"], cpu_time_limit=10, estimated_time=0.0)
    stray = subprocess.Popen(["true"])

    assert runner.wait_for_result().mutant_name == "mod.x_foo__mutmut_1"
    runner.shutdown()
    stray.wait()


class _ChangesTerminalSettings:
    """Stands in for a test that sets up the terminal, like one that starts a TUI or a prompt."""

    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        import termios

        termios.tcsetattr(0, termios.TCSANOW, termios.tcgetattr(0))
        return 0


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_worker_that_changes_terminal_settings_is_not_stopped(isolation, tmp_path, monkeypatch):
    """A worker leads its own process group, which is not the foreground group of the terminal.

    The terminal stops such a process with SIGTTOU when it changes the terminal settings. A
    stopped worker never exits, and the timeout signal stays pending, so mutmut would wait forever.
    """
    import pty

    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_x": 0.0})

    # the child gets a new terminal, with itself as the foreground process group
    pid, terminal_fd = pty.fork()
    if pid == 0:
        exit_code = 99
        try:
            if isolation == "fork":
                runner = ForkRunner(max_workers=1, test_runner=_ChangesTerminalSettings())
            else:
                runner = ForkServerRunner(
                    max_workers=1, test_runner_class=_ChangesTerminalSettings, test_runner_args={}
                )
            runner.startup()
            runner.submit("mod.x_foo__mutmut_1", ["test_x"], cpu_time_limit=10, estimated_time=0.0)
            runner.signal_work_complete()
            exit_code = runner.wait_for_result().exit_code
            runner.shutdown()
        finally:
            os._exit(exit_code)

    try:
        deadline = time.monotonic() + 10
        status = None
        while status is None and time.monotonic() < deadline:
            reaped, wait_status = os.waitpid(pid, os.WNOHANG)
            if reaped:
                status = os.waitstatus_to_exitcode(wait_status)
            else:
                time.sleep(0.05)
        if status is None:
            # the stopped worker is in its own process group
            subprocess.run(["pkill", "-KILL", "-s", str(pid)], check=False)
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        assert status == 0
    finally:
        os.close(terminal_fd)


class TestGetMutantRunner:
    """Tests for the get_mutant_runner factory."""

    @pytest.fixture
    def in_project_dir(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "src").mkdir()
        reset_config()
        return tmp_path

    @pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
    def test_selects_fork_by_default(self, in_project_dir):
        runner = get_mutant_runner(2)
        assert isinstance(runner, ForkRunner)
        assert runner.max_workers == 2

    def test_selects_forkserver(self, in_project_dir, monkeypatch):
        monkeypatch.setattr(config(), "process_isolation", ProcessIsolation.FORKSERVER)
        runner = get_mutant_runner(4)
        assert isinstance(runner, ForkServerRunner)
        assert runner.max_workers == 4
        assert runner.max_restarts == config().max_forkserver_restarts

    def test_selects_spawn(self, in_project_dir, monkeypatch):
        monkeypatch.setattr(config(), "process_isolation", ProcessIsolation.SPAWN)
        runner = get_mutant_runner(3)
        assert isinstance(runner, SpawnRunner)
        assert runner.max_workers == 3

    @pytest.mark.parametrize(
        ("mutants_per_worker", "record_all_killers", "expected"),
        [(1, False, SpawnRunner), (50, False, WarmSpawnRunner), (50, True, SpawnRunner)],
    )
    def test_uses_warm_workers_when_asked_and_possible(
        self, in_project_dir, monkeypatch, mutants_per_worker, record_all_killers, expected
    ):
        monkeypatch.setattr(config(), "process_isolation", ProcessIsolation.SPAWN)
        monkeypatch.setattr(config(), "spawn_mutants_per_worker", mutants_per_worker)
        monkeypatch.setattr(config(), "record_all_killers", record_all_killers)
        assert type(get_mutant_runner(3)) is expected

    def test_rejects_zero_workers(self, in_project_dir):
        with pytest.raises(ValueError, match="at least 1"):
            get_mutant_runner(0)


class TestSpawnRunner:
    """Runs real worker processes against a small project, as SpawnRunner has no other I/O to mock."""

    TESTS = """
import time

def test_passes():
    pass

def test_fails():
    assert False

def test_hangs():
    time.sleep(600)

def test_slow_passes():
    time.sleep(1.5)

def test_leaves_no_threads():
    import threading
    assert threading.enumerate() == [threading.main_thread()]

def test_crashes_the_interpreter():
    import os, signal, sys
    if sys.platform == "win32":
        os._exit(-1073741819)  # 0xC0000005, the exit code Windows reports after an access violation.
    os.kill(os.getpid(), signal.SIGSEGV)
"""

    @pytest.fixture
    def runner(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "src").mkdir()
        (tmp_path / "mutants" / "tests").mkdir(parents=True)
        (tmp_path / "mutants" / "tests" / "test_sample.py").write_text(self.TESTS)
        reset_config()
        reset_state()
        runner = SpawnRunner(max_workers=2, test_runner=object(), debug=False)
        yield runner
        runner.stop_all_workers()
        runner.shutdown()

    @staticmethod
    def _result_of(runner, test_name):
        runner.submit(
            "mod.x_foo__mutmut_1", [f"tests/test_sample.py::{test_name}"], cpu_time_limit=1, estimated_time=0.0
        )
        result = runner.wait_for_result()
        return result.mutant_name, result.exit_code

    def test_hanging_test_is_killed_and_reported_as_timeout(self, runner, monkeypatch):
        monkeypatch.setattr(config(), "timeout_multiplier", 1.0)
        monkeypatch.setattr(config(), "timeout_constant", 3.0)
        assert self._result_of(runner, "test_hangs") == ("mod.x_foo__mutmut_1", 36)

    def test_hanging_first_test_times_out_on_its_own_budget(self, runner, monkeypatch):
        """A mutant hanging in its first fast test must not hold a worker for the whole test list's budget."""
        monkeypatch.setattr(config(), "timeout_multiplier", 1.0)
        monkeypatch.setattr(config(), "timeout_constant", 1.5)
        state().duration_by_test["tests/test_sample.py::test_hangs"] = 0.01
        state().duration_by_test["tests/test_sample.py::test_passes"] = 10.0
        runner.submit(
            "mod.x_foo__mutmut_1",
            ["tests/test_sample.py::test_hangs", "tests/test_sample.py::test_passes"],
            cpu_time_limit=30,
            estimated_time=10.01,
        )
        result = runner.wait_for_result()
        assert (result.mutant_name, result.exit_code) == ("mod.x_foo__mutmut_1", 36)
        assert result.duration < 8.0

    def test_slow_test_within_its_own_budget_passes(self, runner, monkeypatch):
        """A legitimately slow test gets its own duration budget and is not killed early."""
        monkeypatch.setattr(config(), "timeout_multiplier", 1.0)
        monkeypatch.setattr(config(), "timeout_constant", 0.5)
        state().duration_by_test["tests/test_sample.py::test_passes"] = 0.01
        state().duration_by_test["tests/test_sample.py::test_slow_passes"] = 3.0
        runner.submit(
            "mod.x_foo__mutmut_1",
            ["tests/test_sample.py::test_passes", "tests/test_sample.py::test_slow_passes"],
            cpu_time_limit=30,
            estimated_time=3.01,
        )
        result = runner.wait_for_result()
        assert (result.mutant_name, result.exit_code) == ("mod.x_foo__mutmut_1", 0)

    def test_whole_suite_has_a_limit_per_test(self, runner, monkeypatch):
        """confirm_survivors names no tests, which must not leave them without a limit."""
        monkeypatch.setattr(config(), "timeout_multiplier", 1.0)
        monkeypatch.setattr(config(), "timeout_constant", 1.5)
        Path("mutants/tests/test_sample.py").write_text("import time\n\ndef test_hangs():\n    time.sleep(600)\n")
        state().duration_by_test["tests/test_sample.py::test_hangs"] = 0.01
        runner.submit("mod.x_foo__mutmut_1", None, cpu_time_limit=30, estimated_time=15.0)
        result = runner.wait_for_result()
        assert result.exit_code == 36
        assert result.duration < 10.0

    def test_timeout_watcher_is_not_visible_to_tests(self, runner):
        """A test that looks for leaked threads would fail for every mutant, and so count as a kill."""
        state().duration_by_test["tests/test_sample.py::test_leaves_no_threads"] = 0.01
        assert self._result_of(runner, "test_leaves_no_threads") == ("mod.x_foo__mutmut_1", 0)

    def test_worker_failing_outside_the_tests_is_not_reported_as_killed(self, runner):
        """pytest cannot find this test, which is a usage error and not a verdict on the mutant."""
        assert self._result_of(runner, "test_does_not_exist") == ("mod.x_foo__mutmut_1", 35)

    def test_crashed_worker_is_reported_as_segfault_on_every_platform(self, runner):
        assert self._result_of(runner, "test_crashes_the_interpreter") == ("mod.x_foo__mutmut_1", -11)

    @pytest.mark.parametrize(("test_name", "exit_code"), [("test_fails", 1), ("test_passes", 0)])
    def test_reports_the_exit_code_of_the_test_run(self, runner, test_name, exit_code):
        assert self._result_of(runner, test_name) == ("mod.x_foo__mutmut_1", exit_code)

    def test_no_test_mutant_reports_exit_code_33_without_a_worker(self, runner, monkeypatch):
        monkeypatch.setattr(runner, "_start_worker", None)
        runner.submit("mod.x_foo__mutmut_1", [], cpu_time_limit=1, estimated_time=0.0)
        assert runner.pending_count() == 1
        result = runner.wait_for_result()
        assert (result.mutant_name, result.exit_code) == ("mod.x_foo__mutmut_1", 33)

    def test_waiting_with_nothing_running_raises(self, runner):
        with pytest.raises(ChildProcessError):
            runner.wait_for_result()

    def test_submit_does_not_wait_for_the_worker_to_read_its_job(self, runner, monkeypatch):
        """A job larger than the pipe buffer must not block the coordinator until the worker reads it."""
        monkeypatch.setattr(
            runner,
            "_start_worker",
            lambda: subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.PIPE, encoding="utf-8"
            ),
        )
        tests = [f"tests/test_sample.py::test_{i}" for i in range(5000)]  # About 150 KB of JSON.
        start = time.monotonic()
        runner.submit("mod.x_foo__mutmut_1", tests, cpu_time_limit=1, estimated_time=0.0)
        assert time.monotonic() - start < 10

    def test_a_job_larger_than_the_pipe_buffer_reaches_the_worker(self, runner):
        runner.submit(
            "mod.x_foo__mutmut_1", ["tests/test_sample.py::test_passes"] * 5000, cpu_time_limit=1, estimated_time=0.0
        )
        assert runner.wait_for_result().exit_code == 0

    def test_runs_no_more_than_max_workers_at_once(self, runner):
        for i in (1, 2):
            runner.submit(
                f"mod.x_foo__mutmut_{i}", ["tests/test_sample.py::test_passes"], cpu_time_limit=1, estimated_time=0.0
            )
        assert not runner.has_capacity()
        names = {runner.wait_for_result().mutant_name for _ in range(2)}
        assert names == {"mod.x_foo__mutmut_1", "mod.x_foo__mutmut_2"}
        assert runner.has_capacity()


class TestWarmSpawnRunner:
    """Runs real worker processes, whose tests look up which mutant is active instead of calling mutated code."""

    TESTS = """
import contextvars
import os
import sys
import time

import pytest

level = contextvars.ContextVar("level", default=1)

def is_active(number):
    return os.environ["MUTANT_UNDER_TEST"] == f"mod.x_foo__mutmut_{number}"

def test_passes():
    pass

def test_kills_1():
    assert not is_active(1)

def test_kills_2():
    assert not is_active(2)

def test_fails_with_and_without_a_mutant():
    assert False

def test_passes_once_per_process():
    # Stands for state outside the project, which a warm worker cannot put back.
    sys.runs = getattr(sys, "runs", 0) + 1
    assert sys.runs == 1

def test_hangs():
    if is_active(1):
        time.sleep(600)

def test_exits():
    if is_active(1):
        os._exit(3)

def test_is_slow():
    time.sleep(1.1)

def test_leaves_a_context_variable_behind():
    if is_active(1):
        level.set(2)

def test_kills_2_if_the_context_variable_was_left_behind():
    assert not (is_active(2) and level.get() == 2)

@pytest.fixture(scope="module")
def raises_at_the_end():
    yield
    assert not is_active(1)

def test_with_a_fixture_that_raises_at_the_end(raises_at_the_end):
    pass

def test_is_skipped_without_a_mutant():
    if not os.environ["MUTANT_UNDER_TEST"]:
        pytest.skip()
    assert is_active(2)

@pytest.fixture
def slow_fixture():
    time.sleep(2.5)

def test_kills_1_after_a_slow_fixture(slow_fixture):
    assert not is_active(1)

def test_kills_1_after_a_moment():
    time.sleep(0.5)
    assert not is_active(1)
"""

    @pytest.fixture
    def make_runner(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "src").mkdir()
        (tmp_path / "mutants" / "tests").mkdir(parents=True)
        (tmp_path / "mutants" / "tests" / "test_sample.py").write_text(self.TESTS)
        reset_config()
        reset_state()
        runners = []

        def make(max_workers=1, mutants_per_worker=100):
            runner = WarmSpawnRunner(
                max_workers=max_workers, test_runner=object(), mutants_per_worker=mutants_per_worker
            )
            runner.started = {}
            for kind, name in (("warm", "_start_warm_worker"), ("new", "_start_worker")):
                runner.started[kind] = Mock(wraps=getattr(runner, name))
                monkeypatch.setattr(runner, name, runner.started[kind])
            runners.append(runner)
            return runner

        yield make
        for runner in runners:
            runner.stop_all_workers()
            runner.shutdown()

    @staticmethod
    def _submit(runner, number, *test_names):
        for i, test_name in enumerate(test_names):
            state().duration_by_test[f"tests/test_sample.py::{test_name}"] = i / 1000  # They run in this order.
        runner.submit(
            f"mod.x_foo__mutmut_{number}",
            [f"tests/test_sample.py::{test_name}" for test_name in test_names],
            cpu_time_limit=1,
            estimated_time=0.0,
        )

    def _exit_code(self, runner, number, *test_names):
        self._submit(runner, number, *test_names)
        result = runner.wait_for_result()
        assert result.mutant_name == f"mod.x_foo__mutmut_{number}"
        return result.exit_code

    def test_one_worker_kills_many_mutants(self, make_runner):
        runner = make_runner()
        for number in (1, 2):
            self._submit(runner, number, "test_passes", f"test_kills_{number}")
            result = runner.wait_for_result()
            assert result.mutant_name == f"mod.x_foo__mutmut_{number}"
            assert result.exit_code == 1
            assert result.first_failing_test == f"tests/test_sample.py::test_kills_{number}"
        assert (runner.started["warm"].call_count, runner.started["new"].call_count) == (1, 0)

    def test_a_mutant_that_survives_is_tested_again_in_a_new_process(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_passes", "test_kills_2") == 0
        assert runner.started["warm"].call_count == 1
        assert runner.started["new"].call_count >= 1

    def test_a_failure_that_the_mutant_does_not_decide_is_not_believed(self, make_runner):
        """The first mutant uses up the one time that the test passes in a process."""
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_passes_once_per_process") == 0
        assert self._exit_code(runner, 2, "test_passes_once_per_process") == 0
        assert runner.started["warm"].call_count == 1

    @pytest.mark.parametrize(
        ("test_name", "exit_code"),
        [
            ("test_fails_with_and_without_a_mutant", 1),
            ("test_does_not_exist", 35),
            ("test_exits", 3),
            ("test_with_a_fixture_that_raises_at_the_end", 1),
        ],
    )
    def test_gives_the_exit_code_of_a_new_process(self, make_runner, test_name, exit_code):
        assert self._exit_code(make_runner(), 1, test_name) == exit_code

    def test_a_hanging_mutant_is_a_timeout_and_the_next_one_gets_another_worker(self, make_runner, monkeypatch):
        monkeypatch.setattr(config(), "timeout_multiplier", 1.0)
        monkeypatch.setattr(config(), "timeout_constant", 5.0)
        # Without any durations the limit of a starting worker would be these 5 s too.
        state().duration_by_test["tests/test_sample.py::test_of_another_mutant"] = 60.0
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_hangs") == 36
        assert self._exit_code(runner, 2, "test_kills_2") == 1
        assert runner.started["warm"].call_count == 2

    def test_a_mutant_leaves_no_context_variable_behind(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_leaves_a_context_variable_behind") == 0
        assert self._exit_code(runner, 2, "test_kills_2_if_the_context_variable_was_left_behind") == 0
        assert runner.started["warm"].call_count == 1

    def test_a_kill_needs_a_test_that_passes_without_the_mutant(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_is_skipped_without_a_mutant") == 1
        assert runner.started["new"].call_count >= 1

    def test_a_slow_fixture_is_not_taken_for_a_test_that_hangs(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_kills_1_after_a_slow_fixture") == 1
        assert self._exit_code(runner, 2, "test_kills_2") == 1
        assert runner.started["warm"].call_count == 1

    def test_a_fixture_that_raises_at_the_end_does_not_end_the_worker(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_with_a_fixture_that_raises_at_the_end", "test_kills_1") == 1
        assert self._exit_code(runner, 2, "test_kills_2") == 1
        assert runner.started["warm"].call_count == 1

    def test_a_mutant_that_slow_tests_reach_is_left_to_a_new_process(self, make_runner):
        """The warm worker has no verdict after a second, so it does not get to the test that kills."""
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_is_slow", "test_kills_1") == 1
        assert runner.started["new"].call_count >= 1

    def test_works_with_the_pytest_xdist_options_of_the_project(self, make_runner, tmp_path):
        (tmp_path / "mutants" / "pytest.ini").write_text("[pytest]\naddopts = -n 2\n")
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert (runner.started["warm"].call_count, runner.started["new"].call_count) == (1, 0)

    def test_a_worker_tests_no_more_mutants_than_configured(self, make_runner):
        runner = make_runner(mutants_per_worker=2)
        for _ in range(3):
            assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert runner.started["warm"].call_count == 2

    def test_uses_new_processes_only_when_warm_workers_do_not_work(self, make_runner, tmp_path, capfd):
        """A warm worker collects every test, which this project does not allow."""
        (tmp_path / "mutants" / "conftest.py").write_text(
            "import pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
            "    if len(items) > 1:\n        pytest.exit('Too many tests')\n"
        )
        (tmp_path / "pyproject.toml").write_text("[tool.mutmut]\ndebug = true\n")
        runner = make_runner()
        runner.debug = True
        assert self._exit_code(runner, 1, "test_kills_1") == 1
        with pytest.warns(UserWarning, match="spawn_mutants_per_worker does not work"):
            assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert self._exit_code(runner, 2, "test_kills_1") == 0
        assert runner.started["warm"].call_count == 2
        assert "Too many tests" in capfd.readouterr().err

    def test_works_when_a_conftest_replaces_threads(self, make_runner, tmp_path):
        """As gevent's monkey.patch_all() does: a thread that waits then blocks the whole process."""
        (tmp_path / "mutants" / "conftest.py").write_text(
            "import threading\nimport time\n\nthreading.Thread.start = lambda self: time.sleep(600)\n"
        )
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert (runner.started["warm"].call_count, runner.started["new"].call_count) == (1, 0)

    def test_uses_new_processes_only_when_warm_workers_miss_the_kills(self, make_runner):
        runner = make_runner()
        runner._missed_kills = 10
        with pytest.warns(UserWarning, match="spawn_mutants_per_worker does not work"):
            assert self._exit_code(runner, 1, "test_is_skipped_without_a_mutant") == 1
        assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert runner.started["new"].call_count >= 2

    def test_works_when_a_conftest_freezes_the_time(self, make_runner, tmp_path):
        """As freezegun does: it replaces time.monotonic in each module, but not for other threads."""
        (tmp_path / "mutants" / "conftest.py").write_text(
            "import sys\nimport threading\nimport time\n\nreal = time.monotonic\n\n\n"
            "def frozen():\n    return 0.0 if threading.current_thread() is threading.main_thread() else real()\n\n\n"
            "for name, value in list(vars(sys.modules['__main__']).items()):\n"
            "    if value is real:\n        setattr(sys.modules['__main__'], name, frozen)\n"
        )
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_kills_1_after_a_moment") == 1
        assert (runner.started["warm"].call_count, runner.started["new"].call_count) == (1, 0)

    def test_debug_shows_why_tests_fail(self, make_runner, tmp_path, capfd):
        (tmp_path / "pyproject.toml").write_text("[tool.mutmut]\ndebug = true\n")
        runner = make_runner()
        runner.debug = True
        assert self._exit_code(runner, 1, "test_kills_1") == 1
        assert runner.started["new"].call_count == 0
        runner.shutdown()
        assert "AssertionError" in capfd.readouterr().err

    def test_stops_workers_that_are_ending(self, make_runner):
        runner = make_runner()
        hanging = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        runner._ending.append(hanging)
        runner.stop_all_workers()
        assert hanging.wait(timeout=5) != 0

    def test_lets_its_workers_end_and_remove_their_temporary_files(self, make_runner, tmp_path, monkeypatch):
        monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path))
        (tmp_path / "mutants" / "tests" / "test_sample.py").write_text(
            "import os\n\n\ndef test_writes(tmp_path):\n    (tmp_path / 'file').write_text('x')\n"
            "    assert not os.environ['MUTANT_UNDER_TEST']\n"
        )
        runner = make_runner()
        assert self._exit_code(runner, 1, "test_writes") == 1
        (worker,) = runner._warm.values()

        runner.shutdown()

        assert worker.process.returncode == 0
        assert not list(tmp_path.glob("pytest-of-*/pytest-0/test_writes*"))

    def test_runs_no_more_than_max_workers_at_once(self, make_runner):
        runner = make_runner(max_workers=2)
        self._submit(runner, 1, "test_kills_1")
        assert runner.has_capacity()
        self._submit(runner, 2, "test_passes")
        assert not runner.has_capacity()
        assert runner.pending_count() == 2
        results = {(result := runner.wait_for_result()).mutant_name: result.exit_code for _ in range(2)}
        assert results == {"mod.x_foo__mutmut_1": 1, "mod.x_foo__mutmut_2": 0}
        assert runner.pending_count() == 0

    def test_a_mutant_without_tests_needs_no_worker(self, make_runner):
        runner = make_runner()
        assert self._exit_code(runner, 1) == 33
        assert (runner.started["warm"].call_count, runner.started["new"].call_count) == (0, 0)
        with pytest.raises(ChildProcessError):
            runner.wait_for_result()


@pytest.mark.skipif(os.name == "nt", reason="POSIX pipes required")
class TestPipeMessaging:
    """Framed pipe messages must stay in step with select() on the raw fd.

    A buffered reader can pull several frames into userspace at once, after which
    select() reports "not readable" and the already-received frames are never
    processed - the receiver loops forever waiting for results it already has."""

    def test_roundtrips_a_message(self):
        r, w = os.pipe()
        try:
            send_message(w, ("mod.x_foo__mutmut_1", 0))
            assert recv_message(r) == ("mod.x_foo__mutmut_1", 0)
        finally:
            os.close(r)
            os.close(w)

    def test_reading_one_message_leaves_the_rest_selectable(self):
        import select

        r, w = os.pipe()
        try:
            for i in range(5):
                send_message(w, (f"mod.x_foo__mutmut_{i}", 0))

            assert recv_message(r) == ("mod.x_foo__mutmut_0", 0)
            # The remaining four must still be visible to select(), or the
            # receive loop would block on them forever.
            assert select.select([r], [], [], 0)[0], "remaining messages are not selectable"
            assert [recv_message(r)[0] for _ in range(4)] == [f"mod.x_foo__mutmut_{i}" for i in range(1, 5)]
        finally:
            os.close(r)
            os.close(w)

    def test_survives_a_payload_larger_than_the_pipe_buffer(self):
        # 128k of test ids exceeds both PIPE_BUF and the 64k pipe capacity, so
        # the write must be looped and the read must reassemble it.
        payload = ("mod.x_foo__mutmut_1", [f"tests/test_{i}.py::test_case" for i in range(5000)], 10)
        r, w = os.pipe()
        reader = threading.Thread(target=lambda: received.append(recv_message(r)))
        received: list = []
        try:
            reader.start()
            send_message(w, payload)
            reader.join(timeout=10)
            assert not reader.is_alive(), "receiver blocked on a large message"
            assert received == [payload]
        finally:
            os.close(r)
            os.close(w)

    def test_reports_eof_when_the_writer_closes(self):
        r, w = os.pipe()
        os.close(w)
        try:
            with pytest.raises(EOFError):
                recv_message(r)
        finally:
            os.close(r)


class TestForkServerRunnerNoTestMutants:
    """ForkServerRunner resolves a mutant with no tests the same way ForkRunner does."""

    @staticmethod
    def _runner():
        return ForkServerRunner(max_workers=4, test_runner_class=object, test_runner_args={})

    def test_no_test_mutant_is_resolved_without_a_forkserver(self):
        runner = self._runner()  # never started, so there is no work pipe
        runner.submit("mod.x_foo__mutmut_1", [], cpu_time_limit=1, estimated_time=0.0)
        assert runner.pending_count() == 1

    def test_no_test_mutant_reports_exit_code_33(self):
        runner = self._runner()
        runner.submit("mod.x_foo__mutmut_1", [], cpu_time_limit=1, estimated_time=0.0)
        result = runner.wait_for_result()
        assert (result.mutant_name, result.exit_code) == ("mod.x_foo__mutmut_1", 33)
        assert runner.pending_count() == 0


class _RaisingTestRunner:
    """A TestRunner whose session raises, like a pytest session failing its cleanup at session finish."""

    def warm_up(self):
        pass

    def run_tests(self, *, mutant_name, tests):
        raise RuntimeError("cleanup failed")


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestAnExceptionFromTheTestRun:
    """The tests did not finish, so the mutant was neither killed nor timed out."""

    @pytest.fixture(autouse=True)
    def in_project_dir(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "src").mkdir()
        reset_config()
        reset_state()

    @pytest.mark.parametrize(
        "make_runner",
        [
            lambda: ForkRunner(max_workers=1, test_runner=_RaisingTestRunner(), debug=False),
            lambda: ForkServerRunner(max_workers=1, test_runner_class=_RaisingTestRunner, test_runner_args={}),
        ],
        ids=["fork", "forkserver"],
    )
    def test_reports_the_mutant_as_suspicious(self, make_runner):
        runner = make_runner()
        runner.startup()
        runner.submit("mod.x_foo__mutmut_1", ["test_a"], cpu_time_limit=10, estimated_time=0.0)
        result = runner.wait_for_result()
        runner.shutdown()
        assert status_by_exit_code[result.exit_code] == "suspicious"


class _PrintingTestRunner:
    """A TestRunner that prints while running in its child."""

    def run_stats(self, tests):
        print("stats output from the child")
        return 0

    def run_clean_tests(self, *, tests):
        print("clean output from the child")
        return 1


class _RecordingTestRunner:
    """A TestRunner that records its pid to disk and dirties its own sys.modules.

    The pid file is visible to the parent either way; the marker module only if the
    operation ran in the parent.
    """

    MARKER_MODULE = "imported_by_the_test_runner"
    pid_file = ""  # Set by the test before the operation runs; inherited by the fork.

    def _record(self) -> None:
        sys.modules[self.MARKER_MODULE] = ModuleType(self.MARKER_MODULE)
        Path(self.pid_file).write_text(str(os.getpid()))

    def run_stats(self, tests):
        self._record()
        state().duration_by_test["test_from_the_child"] = 1.5
        state().tests_by_mangled_function_name["mod.x_foo"].add("test_from_the_child")
        return 0

    def run_tests(self, *, mutant_name, tests):
        self._record()
        return 0

    def run_clean_tests(self, *, tests):
        self._record()
        return 0

    def run_forced_fail(self):
        self._record()
        return 1

    def list_all_tests(self):
        self._record()
        return ListAllTestsResult(ids={"test_from_the_child"})


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestForkServerRunnerNeverRunsTestsInTheMainProcess:
    """Under forkserver, no test execution may happen in the main process.

    A conftest that calls gevent.monkey.patch_all() must not run where we fork from.
    """

    @pytest.fixture(autouse=True)
    def runner(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_RecordingTestRunner, "pid_file", str(tmp_path / "ran_in_pid"))
        self.pid_file = tmp_path / "ran_in_pid"
        reset_state()
        yield
        sys.modules.pop(_RecordingTestRunner.MARKER_MODULE, None)

    def _runner(self):
        return ForkServerRunner(max_workers=1, test_runner_class=_RecordingTestRunner, test_runner_args={})

    def _assert_ran_in_a_child(self):
        assert self.pid_file.exists(), "the operation never ran"
        assert self.pid_file.read_text() != str(os.getpid()), "the operation ran in the main process"
        assert _RecordingTestRunner.MARKER_MODULE not in sys.modules, (
            "the test runner's imports leaked into the main process"
        )

    def test_collect_stats_runs_in_a_child(self):
        assert self._runner().collect_stats(tests=None) == 0
        self._assert_ran_in_a_child()

    def test_collect_stats_still_merges_what_the_child_measured(self):
        self._runner().collect_stats(tests=None)
        # The child cannot touch the parent's state(), so these came back over the pipe.
        assert state().duration_by_test["test_from_the_child"] == 1.5
        assert state().tests_by_mangled_function_name["mod.x_foo"] == {"test_from_the_child"}

    def test_run_clean_tests_runs_in_a_child(self):
        assert self._runner().run_clean_tests(tests=["test_a"]) == 0
        self._assert_ran_in_a_child()

    def test_run_forced_fail_runs_in_a_child(self):
        assert self._runner().run_forced_fail() == 1
        self._assert_ran_in_a_child()

    def test_list_all_tests_runs_in_a_child(self):
        assert self._runner().list_all_tests().ids == {"test_from_the_child"}
        self._assert_ran_in_a_child()

    def test_collect_stats_forwards_child_output(self) -> None:
        runner = ForkServerRunner(max_workers=1, test_runner_class=_PrintingTestRunner, test_runner_args={})
        with CatchOutput() as catcher:
            assert runner.collect_stats(tests=None) == 0
        assert "stats output from the child" in "".join(catcher.strings)

    def test_clean_tests_forwards_child_output(self) -> None:
        runner = ForkServerRunner(max_workers=1, test_runner_class=_PrintingTestRunner, test_runner_args={})
        with CatchOutput() as catcher:
            assert runner.run_clean_tests(tests=["test_a"]) == 1
        assert "clean output from the child" in "".join(catcher.strings)

    def test_the_parent_never_holds_a_test_runner_instance(self):
        """The parent keeps the class, so it cannot run tests even by mistake."""
        runner = self._runner()
        assert runner.test_runner_class is _RecordingTestRunner
        assert not any(isinstance(value, _RecordingTestRunner) for value in vars(runner).values())


class _CheckingCoreLimitTestRunner:
    def warm_up(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str, tests: list[str]) -> int:
        import resource
        import subprocess

        assert signal.getsignal(signal.SIGXCPU) is signal.SIG_DFL
        core_soft, core_hard = resource.getrlimit(resource.RLIMIT_CORE)
        assert core_soft == 1
        assert core_hard == resource.RLIM_INFINITY or core_hard >= 1

        inherited_soft = int(
            subprocess.check_output(
                [sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_CORE)[0])"],
                text=True,
            ).strip()
        )
        assert inherited_soft == 1
        return 0


def _run_worker_in_fork(isolation: str, test_runner_class: type) -> int:
    if isolation == "fork":
        runner = ForkRunner(max_workers=1, test_runner=test_runner_class())
    else:
        runner = ForkServerRunner(max_workers=1, test_runner_class=test_runner_class, test_runner_args={})
    runner.startup()
    try:
        runner.submit("mod.x_foo__mutmut_1", ["test_a"], cpu_time_limit=10, estimated_time=0.0)
        return runner.wait_for_result(timeout=5.0).exit_code
    finally:
        runner.shutdown()


@pytest.mark.skipif(os.name == "nt", reason="Forking and RLIMIT_CORE are not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_worker_sets_soft_core_limit_to_one_and_keeps_default_sigxcpu(isolation, tmp_path, monkeypatch):
    import resource

    if not hasattr(resource, "RLIMIT_CORE"):
        pytest.skip("RLIMIT_CORE is not available")
    _, core_hard = resource.getrlimit(resource.RLIMIT_CORE)
    if core_hard != resource.RLIM_INFINITY and core_hard < 1:
        pytest.skip("RLIMIT_CORE hard limit is below 1")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_a": 0.0})
    monkeypatch.setattr("mutmut.workers.isolation.set_mutant_under_test", lambda _name: None)

    assert _run_worker_in_fork(isolation, _CheckingCoreLimitTestRunner) == 0


@pytest.mark.skipif(os.name == "nt", reason="Forking and RLIMIT_CORE are not supported on Windows")
@pytest.mark.parametrize("isolation", ["fork", "forkserver"])
def test_worker_handles_zero_hard_core_limit(isolation, tmp_path, monkeypatch):
    import resource

    if not hasattr(resource, "RLIMIT_CORE"):
        pytest.skip("RLIMIT_CORE is not available")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    reset_config()
    monkeypatch.setattr(state(), "duration_by_test", {"test_a": 0.0})
    monkeypatch.setattr("mutmut.workers.isolation.set_mutant_under_test", lambda _name: None)

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        exit_code = 98
        try:
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            limited_process = os.getpid()
            if isolation == "fork":
                runner = ForkRunner(max_workers=1, test_runner=_Passes())
            else:
                runner = ForkServerRunner(max_workers=1, test_runner_class=_Passes, test_runner_args={})
            try:
                runner.startup()
                runner.submit("mod.x_foo__mutmut_1", ["test_a"], cpu_time_limit=10, estimated_time=0.0)
            finally:
                if os.getpid() != limited_process:
                    os._exit(1)
            runner.signal_work_complete()
            exit_code = runner.wait_for_result(timeout=5.0).exit_code
            runner.shutdown()
        finally:
            os.write(write_fd, str(exit_code).encode())
            os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    reported = os.read(read_fd, 100)
    os.close(read_fd)
    assert int(reported) == 0
