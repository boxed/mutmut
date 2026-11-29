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
``workeroutput``, which the controller merges in ``pytest_testnodedown``.
"""

import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from mutmut import configuration
from mutmut.state import state
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.file_utils import mutated_source_paths
from mutmut.utils.format_utils import strip_prefix

PROJECT_ROOT = "mutmut_project_root"
PREFIX = "mutmut_prefix"
TESTS_BY_FUNCTION = "mutmut_tests_by_mangled_function_name"
FUNCTION_DEPENDENCIES = "mutmut_function_dependencies"


class WorkerStatsCollector:
    def __init__(self, workerinput: dict[str, Any], workeroutput: dict[str, Any]) -> None:
        self._prefix: str = workerinput[PREFIX]
        self._workeroutput = workeroutput
        self._tests_by_function: defaultdict[str, set[str]] = defaultdict(set)

    def pytest_collection_finish(self, session: Any) -> None:
        # Importing test and source modules calls trampolined functions, which is no evidence a test calls them.
        del session
        state()._stats.clear()

    def pytest_runtest_teardown(self, item: Any, nextitem: Any) -> None:
        del nextitem
        for function in state()._stats:
            self._tests_by_function[function].add(strip_prefix(item.nodeid, prefix=self._prefix))
        state()._stats.clear()

    def pytest_sessionfinish(self, session: Any) -> None:
        del session
        self._workeroutput[TESTS_BY_FUNCTION] = {
            function: sorted(tests) for function, tests in self._tests_by_function.items()
        }
        self._workeroutput[FUNCTION_DEPENDENCIES] = {
            function: sorted(callers) for function, callers in state().function_dependencies.items()
        }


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
