from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
import os
from abc import ABC
from collections import defaultdict
from collections.abc import Iterable
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from mutmut.configuration import ForkServerWarmup
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.fork_stats import merge_fork_hits
from mutmut.reachability import credit_line_hits
from mutmut.reachability import discard_line_hits
from mutmut.reachability import forget_line_data_of_tests
from mutmut.reachability import merge_line_data
from mutmut.reachability import start_line_recorder
from mutmut.reachability import stop_line_recorder
from mutmut.state import state
from mutmut.stats import PYTEST_EXIT_INTERNAL_ERROR
from mutmut.stats import parse_line_ranges
from mutmut.stats import save_stats
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.format_utils import strip_prefix

if TYPE_CHECKING:
    import pytest
    from coverage import Coverage

    from mutmut.configuration import Config
    from mutmut.runners.import_failure import ImportFailureCollector


class CollectTestsFailedException(Exception):
    pass


class BadTestExecutionCommandsException(Exception):
    def __init__(self, pytest_args: list[str]) -> None:
        msg = f"Failed to run pytest with args: {pytest_args}. If your config sets debug=true, the original pytest error should be above."
        super().__init__(msg)


def unused(*_: object) -> None:
    pass


def _with_xdist_worker(pytest_args: list[str]) -> list[str]:
    """Load mutmut's pytest-xdist worker plugin along with run-specific pytest arguments."""
    return ["-p", "mutmut.runners.xdist_worker", *pytest_args] if pytest_args else []


class TestRunner(ABC):
    def run_stats(self, *, tests: Iterable[str]) -> int:
        raise NotImplementedError()

    def run_forced_fail(self) -> int:
        raise NotImplementedError()

    def prepare_main_test_run(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str | None, tests: Iterable[str]) -> int:
        raise NotImplementedError()

    def run_clean_tests(self, *, tests: Iterable[str]) -> int:
        """Run the tests against the unmutated code, which only gates the run."""
        return self.run_tests(mutant_name=None, tests=tests)

    def collect_main_test_coverage(self, cov: Coverage) -> int:
        raise NotImplementedError()

    def list_all_tests(self) -> ListAllTestsResult:
        raise NotImplementedError()

    def warm_up(self) -> None:
        """Pre-import expensive modules so forked children inherit them.

        Called by ForkServerRunner inside the fork server after the test runner is
        created. Importing pytest (and optionally running collection) here means
        the grandchildren fork with everything already in memory. The default is
        a no-op for runners that do not benefit from it.
        """
        return


def collected_test_names() -> set[str]:
    return set(state().duration_by_test.keys())


class ListAllTestsResult:
    def __init__(self, *, ids: set[str]) -> None:
        assert isinstance(ids, set)
        self.ids = ids

    def clear_out_obsolete_test_names(self) -> None:
        known = collected_test_names().union(*state().tests_by_mangled_function_name.values())
        obsolete = known - self.ids
        if not obsolete:
            return
        state().tests_by_mangled_function_name = defaultdict(
            set,
            **{k: test_names - obsolete for k, test_names in state().tests_by_mangled_function_name.items()},
        )
        for test_name in obsolete:
            state().duration_by_test.pop(test_name, None)
        forget_line_data_of_tests(obsolete)
        print(f"Removed {len(obsolete)} obsolete test names")
        save_stats()

    def new_tests(self) -> set[str]:
        return self.ids - collected_test_names()


def killers_dir() -> Path:
    """Where ``record_all_killers`` stores the tests that killed each mutant."""
    return get_mutants_dir() / "killers"


def killers_file(mutant_name: str) -> Path:
    return killers_dir() / f"{mutant_name}.txt"


def read_killers(mutant_name: str) -> list[str] | None:
    """Every test that killed the mutant, or None when it was not recorded."""
    try:
        text = killers_file(mutant_name).read_text(encoding="utf-8")
    except (OSError, ValueError):  # not recorded, a name too long for a file name, or not UTF-8
        return None
    return [line for line in text.splitlines() if line]


def describe_killers(mutant_name: str, first_failure: str | None, *, limit: int | None = None) -> str | None:
    """What ``show`` and ``browse`` say about the tests that killed a mutant, or None when nothing was recorded."""
    if killers := read_killers(mutant_name):
        if limit is not None and len(killers) > limit:
            killers = [*killers[:limit], f"and {len(killers) - limit} more"]
        return f"killed by: {', '.join(killers)}"
    if first_failure:
        # A test ID can hold line breaks and other characters that would garble the output.
        printable = "".join(char if char.isprintable() else repr(char)[1:-1] for char in first_failure)
        return f"first failing test: {printable}"
    return None


def first_failure_file(mutant_name: str) -> Path:
    """Where the process that tests a mutant leaves the first failing test, for the main process to take.

    Named by a hash, as a mutant's name can be too long for a file name or differ from another only in case.
    """
    return get_mutants_dir() / ".first-failures" / hashlib.sha256(mutant_name.encode()).hexdigest()


def take_first_failure(mutant_name: str) -> str | None:
    """Read and delete what ``first_failure_file`` holds, or None when there is nothing to read."""
    path = first_failure_file(mutant_name)
    try:
        test: str = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
    except (OSError, ValueError):  # no test failed, or the process died while writing
        return None
    return test


class _FirstFailureRecorder:
    """Notes the first test that fails against a mutant, which with ``-x`` is the one the run stops at."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.test: str | None = None

    def pytest_runtest_logreport(self, report: Any) -> None:
        if report.failed and self.test is None:
            self.test = strip_prefix(report.nodeid, prefix=self.prefix)

    def save(self, path: Path) -> None:
        if self.test is None:
            return
        # Best effort: an exception here would replace the mutant's verdict with "suspicious".
        with contextlib.suppress(Exception):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.test), encoding="utf-8")


class _KillerCollector:
    """Records every test that fails against a mutant, for ``record_all_killers``."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.killers: set[str] = set()

    def pytest_runtest_logreport(self, report: Any) -> None:
        # Failing in setup or teardown kills the mutant too, as it does without this option.
        if report.failed:
            self.killers.add(strip_prefix(report.nodeid, prefix=self.prefix))

    def save(self, path: Path) -> None:
        # Write to a temporary file and rename it, so a reader never sees a partial list.
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = path.with_name(f"{path.name}.tmp")
        temporary_path.write_text("".join(f"{nodeid}\n" for nodeid in sorted(self.killers)), encoding="utf-8")
        os.replace(temporary_path, path)


class PytestRunner(TestRunner):
    def __init__(self) -> None:
        self._pytest_add_cli_args: list[str] = config().pytest_add_cli_args
        self._pytest_add_cli_args_test_selection: list[str] = config().pytest_add_cli_args_test_selection
        self._pytest_add_cli_args_clean_run: list[str] = config().pytest_add_cli_args_clean_run
        self._pytest_add_cli_args_stats_run: list[str] = config().pytest_add_cli_args_stats_run

    def warm_up(self) -> None:
        """Pre-load test infrastructure per the ``forkserver_warmup`` config.

        - COLLECT (default): run ``pytest --collect-only`` to import conftest,
          plugins, and test modules (biggest speedup for most projects).
        - IMPORT: import the modules listed in ``preload_modules``, then those
          in ``preload_modules_file``.
        - NONE: import nothing beyond what running a test already needs.
        """
        warmup = config().forkserver_warmup

        if warmup == ForkServerWarmup.COLLECT:
            with change_cwd(get_mutants_dir()):
                self.execute_pytest(["--collect-only", "-qqq"] + self._pytest_add_cli_args_test_selection)
        elif warmup == ForkServerWarmup.IMPORT:
            for module_name in _preload_module_names(config()):
                try:
                    importlib.import_module(module_name)
                except ImportError:
                    pass  # Best effort.
        # ForkServerWarmup.NONE -> no-op.

    # noinspection PyMethodMayBeStatic
    def execute_pytest(self, params: list[str], **kwargs: Any) -> int:
        import pytest

        params = [
            "-p",
            "mutmut.runners.parametrize_ids",
            "--rootdir=.",
            "--tb=native",
            *params,
            *self._pytest_add_cli_args,
        ]
        if config().debug:
            params = ["-vv"] + params
            print("python -m pytest ", " ".join([f'"{param}"' for param in params]))
        exit_code = int(pytest.main(params, **kwargs))
        if config().debug:
            print("    exit code", exit_code)
        if exit_code == 4:
            raise BadTestExecutionCommandsException(params)
        return exit_code

    def _pytest_args_regular_run(self, tests: Iterable[str]) -> list[str]:
        pytest_args = ["-x", "-q", "-p", "no:randomly", "-p", "no:random-order"]
        if tests:
            pytest_args += list(tests)
        else:
            pytest_args += self._pytest_add_cli_args_test_selection
        return pytest_args

    def run_stats(self, *, tests: Iterable[str]) -> int:
        import pytest

        from mutmut.runners import xdist_worker
        from mutmut.runners.hypothesis_check import HypothesisCheck

        mutants_dir = get_mutants_dir()
        prefix = f"{mutants_dir.as_posix().rstrip('/')}/"

        class StatsCollector(xdist_worker.CopiedFunctionStats, xdist_worker.ForkStatsCollector):
            # noinspection PyMethodMayBeStatic
            def pytest_collection_finish(self, session: Any) -> None:
                # Importing test and source modules during collection calls
                # trampolined functions, but that is not evidence a test calls
                # them. Drop those hits instead of crediting the first test.
                unused(session)
                state()._stats.clear()
                discard_line_hits()

            # noinspection PyMethodMayBeStatic
            def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
                unused(location)
                state().duration_by_test[nodeid] = 0

            # noinspection PyMethodMayBeStatic
            # trylast: credit what fixture teardowns run to this test, not to the next one
            @pytest.hookimpl(trylast=True)
            def pytest_runtest_teardown(self, item: pytest.Item, nextitem: pytest.Item | None) -> None:
                unused(nextitem)
                test_name = strip_prefix(item.nodeid, prefix=prefix)
                credit_line_hits(test_name, state().lines_by_function_and_test)
                merge_fork_hits(test_name, state().lines_by_function_and_test)
                for function in state()._stats:
                    state().tests_by_mangled_function_name[function].add(test_name)
                state()._stats.clear()

            # noinspection PyMethodMayBeStatic
            def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[None]) -> None:
                if call.when != "call":
                    return
                state().duration_by_test[item.nodeid] += call.duration

            # Under pytest-xdist the tests run in workers: the controller sees each report,
            # which xdist gives a ``node``, and the workers return the hits (xdist_worker).
            # noinspection PyMethodMayBeStatic
            def pytest_runtest_logreport(self, report: Any) -> None:
                if getattr(report, "node", None) is not None and report.when == "call":
                    state().duration_by_test[report.nodeid] += report.duration

            # noinspection PyMethodMayBeStatic
            @pytest.hookimpl(optionalhook=True)
            def pytest_configure_node(self, node: Any) -> None:
                node.workerinput[xdist_worker.PROJECT_ROOT] = str(project_root)
                node.workerinput[xdist_worker.PREFIX] = prefix

            # noinspection PyMethodMayBeStatic
            @pytest.hookimpl(optionalhook=True)
            def pytest_testnodedown(self, node: Any, error: Any) -> None:
                unused(error)
                output = getattr(node, "workeroutput", {})
                for function, tests_of_function in output.get(xdist_worker.TESTS_BY_FUNCTION, {}).items():
                    state().tests_by_mangled_function_name[function].update(tests_of_function)
                for function, callers in output.get(xdist_worker.FUNCTION_DEPENDENCIES, {}).items():
                    state().function_dependencies[function].update(callers)
                merge_line_data(
                    state().lines_by_function_and_test,
                    {
                        function: {test: parse_line_ranges(lines) for test, lines in lines_by_test.items()}
                        for function, lines_by_test in output.get(xdist_worker.LINES_BY_FUNCTION, {}).items()
                    },
                )

        stats_collector = StatsCollector()
        hypothesis_check = HypothesisCheck()
        project_root = Path.cwd()
        pytest_args = self._pytest_args_regular_run(tests) + _with_xdist_worker(self._pytest_add_cli_args_stats_run)

        start_line_recorder()
        try:
            with change_cwd(mutants_dir):
                exit_code = int(self.execute_pytest(pytest_args, plugins=[stats_collector, hypothesis_check]))
        finally:
            stop_line_recorder()
        hypothesis_check.stop_if_found()
        return exit_code

    def run_tests(self, *, mutant_name: str | None, tests: Iterable[str]) -> int:
        import_failure: ImportFailureCollector | None = None
        killer_collector: _KillerCollector | None = None
        first_failure: _FirstFailureRecorder | None = None
        per_test_timeout: Any = None
        plugins: list[object] = []
        pytest_args = self._pytest_args_regular_run(tests)
        if mutant_name is not None:
            from mutmut.runners.import_failure import ImportFailureCollector

            prefix = f"{get_mutants_dir().as_posix().rstrip('/')}/"
            import_failure = ImportFailureCollector()
            plugins.append(import_failure)
            if state().duration_by_test:
                from mutmut.runners.per_test_timeout import PerTestTimeout

                per_test_timeout = PerTestTimeout(prefix=prefix, durations=state().duration_by_test)
                plugins.append(per_test_timeout)
            if config().record_all_killers:
                killer_collector = _KillerCollector(prefix=prefix)
                plugins.append(killer_collector)
                # --maxfail=0 (no limit) replaces -x, and also overrides an -x in the project's addopts.
                pytest_args = ["--maxfail=0" if arg == "-x" else arg for arg in pytest_args]
            else:
                first_failure = _FirstFailureRecorder(prefix=prefix)
                plugins.append(first_failure)

        with change_cwd(get_mutants_dir()):
            try:
                exit_code = int(self.execute_pytest(pytest_args, plugins=plugins))
            except BadTestExecutionCommandsException:
                if import_failure is not None and import_failure.import_failed:
                    exit_code = 1
                else:
                    raise
            finally:
                if per_test_timeout is not None:
                    per_test_timeout.stop()
        # after an internal error of pytest the list would be incomplete
        if killer_collector is not None and exit_code != PYTEST_EXIT_INTERNAL_ERROR:
            assert mutant_name is not None
            killer_collector.save(killers_file(mutant_name))
        if first_failure is not None:
            assert mutant_name is not None
            first_failure.save(first_failure_file(mutant_name))
        if import_failure is not None and import_failure.import_failed:
            return 1
        return exit_code

    def run_clean_tests(self, *, tests: Iterable[str]) -> int:
        with change_cwd(get_mutants_dir()):
            return int(
                self.execute_pytest(
                    self._pytest_args_regular_run(tests) + _with_xdist_worker(self._pytest_add_cli_args_clean_run)
                )
            )

    def collect_main_test_coverage(self, cov: Coverage) -> int:
        from mutmut.runners.hypothesis_check import HypothesisCheck

        hypothesis_check = HypothesisCheck()
        with change_cwd(get_mutants_dir()), cov.collect():
            self.prepare_main_test_run()
            exit_code = int(self.execute_pytest(self._pytest_args_regular_run([]), plugins=[hypothesis_check]))
        hypothesis_check.stop_if_found()
        return exit_code

    def run_forced_fail(self) -> int:
        return self.run_tests(mutant_name=None, tests=[])

    def list_all_tests(self) -> ListAllTestsResult:
        from mutmut.runners.hypothesis_check import HypothesisCheck

        class TestsCollector:
            def __init__(self) -> None:
                self.collected_nodeids: set[str] = set()
                self.deselected_nodeids: set[str] = set()

            def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
                self.collected_nodeids |= {item.nodeid for item in items}

            def pytest_deselected(self, items: Sequence[pytest.Item]) -> None:
                self.deselected_nodeids |= {item.nodeid for item in items}

        collector = TestsCollector()
        hypothesis_check = HypothesisCheck()

        pytest_args = ["-x", "-q", "--collect-only"] + self._pytest_add_cli_args_test_selection

        with change_cwd(get_mutants_dir()):
            exit_code = int(self.execute_pytest(pytest_args, plugins=[collector, hypothesis_check]))
            hypothesis_check.stop_if_found()
            if exit_code != 0:
                raise CollectTestsFailedException()

        selected_nodeids = collector.collected_nodeids - collector.deselected_nodeids
        return ListAllTestsResult(ids=selected_nodeids)


class HammettRunner(TestRunner):
    def __init__(self) -> None:
        self.hammett_kwargs: Any = None

    def run_stats(self, *, tests: Iterable[str]) -> int:
        import hammett

        print("Running hammett stats...")

        def post_test_callback(_name: str, **_: Any) -> None:
            for function in state()._stats:
                state().tests_by_mangled_function_name[function].add(_name)
            state()._stats.clear()

        return int(
            hammett.main(
                quiet=True,
                fail_fast=True,
                disable_assert_analyze=True,
                post_test_callback=post_test_callback,
                use_cache=False,
                insert_cwd=False,
            )
        )

    def run_forced_fail(self) -> int:
        import hammett

        return int(
            hammett.main(quiet=True, fail_fast=True, disable_assert_analyze=True, use_cache=False, insert_cwd=False)
        )

    def prepare_main_test_run(self) -> None:
        import hammett

        self.hammett_kwargs = hammett.main_setup(
            quiet=True,
            fail_fast=True,
            disable_assert_analyze=True,
            use_cache=False,
            insert_cwd=False,
        )

    def run_tests(self, *, mutant_name: str | None, tests: Iterable[str]) -> int:
        import hammett

        hammett.Config.workerinput = dict(workerinput=f"_{mutant_name}")
        return int(hammett.main_run_tests(**self.hammett_kwargs, tests=tests))


def _preload_module_names(cfg: Config) -> list[str]:
    """Module names to import before forking: ``preload_modules``, then the file's."""
    names = list(cfg.preload_modules)
    if cfg.preload_modules_file:
        with open(cfg.preload_modules_file) as f:
            names += [stripped for line in f if (stripped := line.strip()) and not stripped.startswith("#")]
    return names
