from __future__ import annotations

import importlib
import os
from abc import ABC
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

from mutmut.configuration import ForkServerWarmup
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.state import state
from mutmut.stats import save_stats
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.format_utils import strip_prefix

if TYPE_CHECKING:
    from coverage import Coverage

    from mutmut.configuration import Config


class CollectTestsFailedException(Exception):
    pass


class BadTestExecutionCommandsException(Exception):
    def __init__(self, pytest_args: list[str]) -> None:
        msg = f"Failed to run pytest with args: {pytest_args}. If your config sets debug=true, the original pytest error should be above."
        super().__init__(msg)


def unused(*_: object) -> None:
    pass


class TestRunner(ABC):
    def run_stats(self, *, tests: Iterable[str]) -> int:
        raise NotImplementedError()

    def run_forced_fail(self) -> int:
        raise NotImplementedError()

    def prepare_main_test_run(self) -> None:
        pass

    def run_tests(self, *, mutant_name: str | None, tests: Iterable[str]) -> int:
        raise NotImplementedError()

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
    path = killers_file(mutant_name)
    if not path.exists():
        return None
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


class PytestRunner(TestRunner):
    def __init__(self) -> None:
        self._pytest_add_cli_args: list[str] = config().pytest_add_cli_args
        self._pytest_add_cli_args_test_selection: list[str] = config().pytest_add_cli_args_test_selection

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

        params = ["--rootdir=.", "--tb=native"] + params + self._pytest_add_cli_args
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
        mutants_dir = get_mutants_dir()
        prefix = f"{mutants_dir.as_posix().rstrip('/')}/"

        class StatsCollector:
            # noinspection PyMethodMayBeStatic
            def pytest_collection_finish(self, session: Any) -> None:
                # Importing test and source modules during collection calls
                # trampolined functions, but that is not evidence a test calls
                # them. Drop those hits instead of crediting the first test.
                unused(session)
                state()._stats.clear()

            # noinspection PyMethodMayBeStatic
            def pytest_runtest_logstart(self, nodeid: str, location: Any) -> None:
                state().duration_by_test[nodeid] = 0

            # noinspection PyMethodMayBeStatic
            def pytest_runtest_teardown(self, item: Any, nextitem: Any) -> None:
                unused(nextitem)
                for function in state()._stats:
                    state().tests_by_mangled_function_name[function].add(strip_prefix(item.nodeid, prefix=prefix))
                state()._stats.clear()

            # noinspection PyMethodMayBeStatic
            def pytest_runtest_makereport(self, item: Any, call: Any) -> None:
                if call.when != "call":
                    return
                state().duration_by_test[item.nodeid] += call.duration

        stats_collector = StatsCollector()

        with change_cwd(mutants_dir):
            return int(self.execute_pytest(self._pytest_args_regular_run(tests), plugins=[stats_collector]))

    def run_tests(self, *, mutant_name: str | None, tests: Iterable[str]) -> int:
        if mutant_name is not None and config().record_all_killers:
            return self._run_tests_recording_killers(mutant_name, tests)
        with change_cwd(get_mutants_dir()):
            return int(self.execute_pytest(self._pytest_args_regular_run(tests)))

    def _run_tests_recording_killers(self, mutant_name: str, tests: Iterable[str]) -> int:
        """Run every selected test against the mutant (no ``-x``) and record each one that fails."""
        killers_path = killers_file(mutant_name)
        prefix = f"{get_mutants_dir().as_posix().rstrip('/')}/"

        class KillerCollector:
            def __init__(self) -> None:
                self.killers: set[str] = set()

            def pytest_runtest_logreport(self, report: Any) -> None:
                # Failing in setup or teardown kills the mutant too, as it does without this option.
                if report.failed:
                    self.killers.add(strip_prefix(report.nodeid, prefix=prefix))

        collector = KillerCollector()
        # --maxfail=0 (no limit) replaces -x, and also overrides an -x in the project's addopts.
        pytest_args = ["--maxfail=0" if arg == "-x" else arg for arg in self._pytest_args_regular_run(tests)]
        with change_cwd(get_mutants_dir()):
            exit_code = int(self.execute_pytest(pytest_args, plugins=[collector]))
        # Write to a temporary file and rename it, so a reader never sees a partial list.
        killers_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = killers_path.with_name(f"{killers_path.name}.tmp")
        temporary_path.write_text("".join(f"{nodeid}\n" for nodeid in sorted(collector.killers)), encoding="utf-8")
        os.replace(temporary_path, killers_path)
        return exit_code

    def collect_main_test_coverage(self, cov: Coverage) -> int:
        with change_cwd(get_mutants_dir()), cov.collect():
            self.prepare_main_test_run()
            return int(self.execute_pytest(self._pytest_args_regular_run([])))

    def run_forced_fail(self) -> int:
        return self.run_tests(mutant_name=None, tests=[])

    def list_all_tests(self) -> ListAllTestsResult:
        class TestsCollector:
            def __init__(self) -> None:
                self.collected_nodeids: set[str] = set()
                self.deselected_nodeids: set[str] = set()

            def pytest_collection_modifyitems(self, items: Any) -> None:
                self.collected_nodeids |= {item.nodeid for item in items}

            def pytest_deselected(self, items: Any) -> None:
                self.deselected_nodeids |= {item.nodeid for item in items}

        collector = TestsCollector()

        pytest_args = ["-x", "-q", "--collect-only"] + self._pytest_add_cli_args_test_selection

        with change_cwd(get_mutants_dir()):
            exit_code = int(self.execute_pytest(pytest_args, plugins=[collector]))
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
