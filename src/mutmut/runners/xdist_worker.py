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

import os
import sys
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mutmut import configuration
from mutmut.fork_stats import collect_fork_hits
from mutmut.fork_stats import merge_fork_hits
from mutmut.reachability import credit_line_hits
from mutmut.reachability import discard_line_hits
from mutmut.reachability import start_line_recorder
from mutmut.reachability import stop_line_recorder
from mutmut.state import state
from mutmut.stats import format_line_ranges
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.file_utils import mutated_source_paths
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


class WorkerStatsCollector(ForkStatsCollector):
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
