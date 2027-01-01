"""Run mutmut's clean and stats runs in pytest-xdist workers.

The clean run and the stats run load this module with ``-p`` when they get pytest-xdist
arguments, so it is also loaded in each worker.

A local worker starts with the ``sys.path`` that pytest-xdist froze when its plugin was
imported, which can predate the mutated source paths mutmut adds. The worker starts in the
mutants directory, so this module puts the same paths first before any conftest or test
module is imported.

A trampoline records its hit in the process that runs the test, so in the stats run the
hits land in the workers, where the controller's stats collector never sees them. This
module credits them to each test as that collector would, and returns them in
``workeroutput``, which the controller merges in ``pytest_testnodedown``. The same goes
for the lines of the mutated functions that each test runs (see ``mutmut.reachability``).
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from types import CodeType
from types import FrameType
from typing import Any

import pytest

from mutmut import configuration
from mutmut import fork_stats
from mutmut.fork_stats import collect_fork_hits
from mutmut.fork_stats import merge_fork_hits
from mutmut.mutation.file_mutation import compute_function_hashes
from mutmut.reachability import credit_line_hits
from mutmut.reachability import discard_line_hits
from mutmut.reachability import find_free_tool_id
from mutmut.reachability import get_monitoring
from mutmut.reachability import start_line_recorder
from mutmut.reachability import stop_line_recorder
from mutmut.runners.hypothesis_check import HypothesisCheck
from mutmut.state import state
from mutmut.stats import format_line_ranges
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.file_utils import mutated_source_paths
from mutmut.utils.file_utils import walk_source_files
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import strip_prefix

PROJECT_ROOT = "mutmut_project_root"
PREFIX = "mutmut_prefix"
TESTS_BY_FUNCTION = "mutmut_tests_by_mangled_function_name"
FUNCTION_DEPENDENCIES = "mutmut_function_dependencies"
LINES_BY_FUNCTION = "mutmut_lines_by_function_and_test"


class ForkStatsCollector:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self) -> Iterator[None]:
        with collect_fork_hits():
            yield


class CopiedFunctionStats:
    """Credit calls in unmodified copies to the same test as trampoline hits."""

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtestloop(self) -> Iterator[None]:
        # Both the serial stats runner and xdist workers run inside the mutants directory.
        cfg = configuration.config()
        owners: dict[str, dict[int, str]] = {}
        if cfg.only_mutate:
            for path in walk_source_files():
                if not cfg._should_include_for_mutation(path):
                    lines: dict[int, str] = {}
                    compute_function_hashes(path.read_bytes(), first_lines=lines)
                    owners[str(path.resolve())] = {line: get_mutant_name(path, key) for line, key in lines.items()}
        if not owners:
            yield
            return

        def record(code: CodeType, offset: int) -> Any:
            lines = owners.get(code.co_filename)
            if lines and (key := lines.get(code.co_firstlineno)):
                state()._stats.add(key)
                if fork_stats.child is not None:
                    fork_stats.child.record(key, None)
                return None
            return monitoring.DISABLE if monitoring else None

        monitoring = get_monitoring()
        tool = find_free_tool_id(monitoring) if monitoring is not None else None
        if monitoring is not None and tool is not None:
            monitoring.use_tool_id(tool, "mutmut-copied-functions")
            try:
                monitoring.register_callback(tool, monitoring.events.PY_START, record)
                monitoring.set_events(tool, monitoring.events.PY_START)
                yield
            finally:
                monitoring.set_events(tool, 0)
                monitoring.register_callback(tool, monitoring.events.PY_START, None)
                monitoring.free_tool_id(tool)
        else:
            # Python 3.10 and 3.11 have no sys.monitoring.
            def profile(frame: FrameType, event: str, arg: object) -> None:
                if event == "call":
                    record(frame.f_code, 0)

            if sys.getprofile() is not None:
                # Replacing it would break the profiler. The stats of the mutated functions don't need ours.
                state().copied_functions_not_tracked = True
                yield
                return
            sys.setprofile(profile)
            try:
                yield
            finally:
                sys.setprofile(None)


class WorkerStatsCollector(CopiedFunctionStats, ForkStatsCollector):
    def __init__(self, workerinput: dict[str, Any], workeroutput: dict[str, Any]) -> None:
        self._prefix: str = workerinput[PREFIX]
        self._workeroutput = workeroutput
        self._tests_by_function: defaultdict[str, set[str]] = defaultdict(set)
        self._lines_by_function_and_test: dict[str, dict[str, set[int]]] = {}

    def pytest_sessionstart(self, session: Any) -> None:
        del session
        start_line_recorder()

    def pytest_collection_finish(self, session: Any) -> None:
        # Importing test and source modules calls trampolined functions, which is no evidence a test calls them.
        del session
        state()._stats.clear()
        discard_line_hits()

    # trylast: credit what fixture teardowns run to this test, not to the next one
    @pytest.hookimpl(trylast=True)
    def pytest_runtest_teardown(self, item: Any, nextitem: Any) -> None:
        del nextitem
        test_name = strip_prefix(item.nodeid, prefix=self._prefix)
        credit_line_hits(test_name, self._lines_by_function_and_test)
        merge_fork_hits(test_name, self._lines_by_function_and_test)
        for function in state()._stats:
            self._tests_by_function[function].add(test_name)
        state()._stats.clear()

    def pytest_sessionfinish(self, session: Any) -> None:
        del session
        self._workeroutput[TESTS_BY_FUNCTION] = {
            function: sorted(tests) for function, tests in self._tests_by_function.items()
        }
        self._workeroutput[FUNCTION_DEPENDENCIES] = {
            function: sorted(callers) for function, callers in state().function_dependencies.items()
        }
        self._workeroutput[LINES_BY_FUNCTION] = {
            function: {test: format_line_ranges(lines) for test, lines in lines_by_test.items()}
            for function, lines_by_test in self._lines_by_function_and_test.items()
        }
        stop_line_recorder()


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, parser: pytest.Parser, args: list[str]) -> None:
    del early_config, parser, args
    if "PYTEST_XDIST_WORKER" not in os.environ:
        return
    for path in mutated_source_paths(Path(".")):
        sys.path.insert(0, str(path))


def pytest_configure(config: pytest.Config) -> None:
    workerinput = getattr(config, "workerinput", None)
    if workerinput is None or PROJECT_ROOT not in workerinput:
        return
    # The worker starts in the mutants directory, while mutmut loads its config from the project root.
    with change_cwd(workerinput[PROJECT_ROOT]):
        configuration.config()
    config.pluginmanager.register(
        WorkerStatsCollector(workerinput, config.workeroutput),  # type: ignore[attr-defined]
        "mutmut_worker_stats",
    )
    config.pluginmanager.register(HypothesisCheck(), "mutmut_hypothesis_check")
