"""Entry point of a ``WarmSpawnRunner`` worker: collects the tests once, then tests mutants one after another.

It only ever says that a mutant is killed, and only when switching the mutant on and off decides
the outcome of one test. Any other mutant is tested in a new process by the runner.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from collections.abc import Generator
from contextvars import copy_context
from itertools import chain
from itertools import pairwise
from pathlib import Path
from threading import Thread
from typing import Any
from typing import TextIO

import pytest

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.trampoline import set_dependency_tracking_depth
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.runners.harness import PytestRunner
from mutmut.state import state
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.file_utils import setup_source_paths
from mutmut.utils.format_utils import mangled_name_from_mutant_name
from mutmut.workers.project_state import ProjectState

# Bound here, since tests patch time.sleep.
_sleep = time.sleep


def _monotonic(clock: Callable[[], float] = time.monotonic) -> float:
    """The real time: freezegun replaces only what modules hold directly."""
    return clock()


class _JobLoop:
    """Replaces pytest's test loop, like the plugin of a pytest-xdist worker does."""

    def __init__(self, mutants_dir: Path, jobs: TextIO, results: TextIO) -> None:
        self._mutants_dir = mutants_dir
        self._jobs = jobs
        self._results = results
        self._outcomes: list[tuple[str, str]] = []
        self._seconds_per_call = 0.0
        self._call_must_end_at: float | None = None
        # Before any conftest, since gevent's monkey.patch_all() would make it a greenlet that never yields.
        Thread(target=self._end_when_a_test_hangs, daemon=True).start()

    def _end_when_a_test_hangs(self) -> None:
        """The runner has a limit too, but that one has to leave time for slow fixtures."""
        while True:
            _sleep(0.2)
            must_end_at = self._call_must_end_at
            if must_end_at is not None and _monotonic() > must_end_at:
                os._exit(1)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_call(self) -> Generator[None, Any, None]:
        self._call_must_end_at = _monotonic() + self._seconds_per_call
        yield
        self._call_must_end_at = None

    def _send(self, **message: bool | str | None) -> None:
        self._results.write(json.dumps(message) + "\n")
        self._results.flush()

    def pytest_runtest_logreport(self, report: Any) -> None:
        self._outcomes.append((report.when, report.outcome))

    def _fails(self, item: Any, nextitem: Any) -> bool:
        """Whether the test fails before its teardown, which may only fail because later tests were left out."""
        self._outcomes = []
        item._report_sections.clear()  # pytest copies the output of every earlier run into each report.
        item.config.hook.pytest_runtest_protocol(item=item, nextitem=nextitem)
        return any(outcome == "failed" and when != "teardown" for when, outcome in self._outcomes)

    def _failing_item(self, items: list[Any], seconds: float) -> Any:
        """The first test that fails, or None if none does in that time."""
        give_up_at = _monotonic() + seconds
        try:
            for item, nextitem in pairwise(chain(items, [None])):
                if self._fails(item, nextitem):
                    return item
                if _monotonic() >= give_up_at:
                    break
            return None
        finally:
            # The fixtures kept for a next test may hold values that the mutant computed, or a
            # resource that the new process of this mutant needs.
            try:
                items[0].session._setupstate.teardown_exact(None)
            except (Exception, pytest.fail.Exception, pytest.skip.Exception):
                pass  # What the mutant broke in a fixture is for the new process to find.

    def _killing_test(self, mutant_name: str, items: list[Any], seconds: float, project: ProjectState) -> str | None:
        def failing_item(name: str, items: list[Any]) -> Any:
            # Restoring may call code of the project, such as __hash__, so without a mutant.
            set_mutant_under_test("")
            project.restore()
            set_mutant_under_test(name)
            return copy_context().run(self._failing_item, items, seconds)

        start = _monotonic()
        item = failing_item(mutant_name, items)
        if (
            item is not None
            # Slow fixtures, set up for each run, would make the rest slower than a new process.
            and _monotonic() - start < seconds
            # Else an earlier mutant left something behind, or the test cannot run twice.
            and failing_item("", [item]) is None
            and {outcome for _, outcome in self._outcomes} == {"passed"}
            and failing_item(mutant_name, [item]) is not None
        ):
            return str(item.nodeid)
        return None

    @staticmethod
    def _remove_temporary_files(config: Any) -> None:
        """pytest keeps those of tests that failed, which here are two runs per killed mutant."""
        directory = getattr(getattr(config, "_tmp_path_factory", None), "_basetemp", None)
        for path in directory.iterdir() if directory is not None and directory.is_dir() else ():
            shutil.rmtree(path, ignore_errors=True)

    @pytest.hookimpl(tryfirst=True)
    def pytest_cmdline_main(self, config: Any) -> None:
        if hasattr(config.option, "numprocesses"):  # Else pytest-xdist would run all tests in workers of its own.
            config.option.numprocesses = None
            config.option.dist = "no"
            config.option.tx = []

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session: Any) -> bool:
        session.config.option.maxfail = 0  # A failure, which is what we look for, must not end the session.
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        items = {item.nodeid: item for item in session.items}
        # A module may keep what such a function returned, e.g. as the expected value of a test. A new
        # process computes that with the mutant, so its verdict can differ.
        called_by_imports = set(state()._stats)
        set_mutant_under_test("")
        # pytest keeps the parameters and, since 8.2, the instance of the test class for the next run.
        kept_by_pytest: list[Any] = []
        for item in session.items:
            callspec = getattr(item, "callspec", None)
            kept_by_pytest += (callspec, getattr(callspec, "params", None), getattr(item, "instance", None))
        # With a level that an earlier test set, a mutant could fail in a log call that does nothing otherwise.
        manager = logging.root.manager
        loggers = [logging.root, *manager.loggerDict.values()]
        handlers = [handler for logger in loggers for handler in getattr(logger, "handlers", ())]
        project = ProjectState(
            self._mutants_dir, extra=[*kept_by_pytest, logging.root, manager, manager.loggerDict, *handlers]
        )
        self._send(ready=True)
        for line in self._jobs:
            job = json.loads(line)
            tests = [items.get(test) for test in job["tests"]]
            self._seconds_per_call = job["seconds_per_call"]
            killed_by = None
            if None not in tests and mangled_name_from_mutant_name(job["mutant_name"]) not in called_by_imports:
                killed_by = self._killing_test(job["mutant_name"], tests, job["seconds"], project)
            set_mutant_under_test("")
            self._remove_temporary_files(session.config)
            self._send(killed_by=killed_by)
            session.testsfailed = 0
            if reporter is not None and not config().debug:
                reporter.stats.clear()  # It keeps every report for the summary, which only debug mode shows.
            if session.shouldstop:
                break
        return True


def main() -> None:
    if not hasattr(pytest, "version_tuple"):
        raise SystemExit("spawn_mutants_per_worker needs pytest 7 or later")
    # The tests get the null device: their output must not mix with the results, nor may they read the jobs.
    jobs = os.fdopen(os.dup(0), encoding="utf-8")
    results = os.fdopen(os.dup(1), "w", encoding="utf-8")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    for fd in (1, 2):
        os.dup2(2 if config().debug else null, fd)

    setup_source_paths()
    # Record the functions that importing the project and its tests calls, at any depth.
    config().max_stack_depth = -1
    set_dependency_tracking_depth(-1)
    set_mutant_under_test("stats")
    pytest_args = ["-q", "-p", "no:randomly", "-p", "no:random-order"]
    pytest_args += config().pytest_add_cli_args_test_selection
    mutants_dir = get_mutants_dir().absolute()  # Here, since a conftest may change the working directory.
    with change_cwd(mutants_dir):
        PytestRunner().execute_pytest(pytest_args, plugins=[_JobLoop(mutants_dir, jobs, results)])


if __name__ == "__main__":
    main()
