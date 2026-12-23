import importlib
import multiprocessing
import os
import signal
import sys
from pathlib import Path

import coverage
import pytest

from mutmut.code_coverage import CoverageInfo
from mutmut.code_coverage import _excluded_lines
from mutmut.code_coverage import _gather_coverage_in_this_process
from mutmut.code_coverage import gather_coverage
from mutmut.code_coverage import get_excluded_lines_for_file


def test_get_excluded_lines_for_file_without_data():
    assert get_excluded_lines_for_file("foo.py", None) == set()


def test_get_excluded_lines_for_file_unknown_file():
    assert get_excluded_lines_for_file("foo.py", {}) == set()


def test_excluded_lines_of_unreadable_file(tmp_path):
    assert _excluded_lines(coverage.Coverage(data_file=None), str(tmp_path / "does_not_exist.py")) == set()


def test_excluded_lines_reports_only_the_first_line_of_each_statement(tmp_path):
    # coverage.py only reports the line a statement *starts* on, which is why the
    # excluded lines have to be expanded to full statements before they are of any use.
    # If that ever changes, the expansion is doing unnecessary work.
    source_file = tmp_path / "excluded.py"
    source_file.write_text(
        "def keep(a, b):\n"
        "    return (\n"
        "        a\n"
        "        + b\n"
        "    )\n"
        "\n"
        "def drop(a, b):  # pragma: no cover\n"
        "    return (\n"
        "        a\n"
        "        + b\n"
        "    )\n"
    )

    excluded = _excluded_lines(coverage.Coverage(data_file=None), str(source_file))

    assert excluded == {7, 8}


def test_excluded_lines_honours_the_projects_coverage_config(tmp_path, monkeypatch):
    (tmp_path / ".coveragerc").write_text("[report]\nexclude_also =\n    if not_tested:\n")
    source_file = tmp_path / "configured.py"
    source_file.write_text("def foo(not_tested):\n    if not_tested:\n        return 1 + 1\n    return 2 + 2\n")

    monkeypatch.chdir(tmp_path)
    excluded = _excluded_lines(coverage.Coverage(data_file=None), str(source_file))

    assert excluded == {2, 3}


class _RunnerThatImports:
    """Stands in for a TestRunner whose test run imports a dependency.

    The measurement only ever calls ``collect_main_test_coverage``, so this is
    enough to observe what the run leaves behind in ``sys.modules``.
    """

    def __init__(self, module_name: str) -> None:
        self.module_name = module_name

    def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
        importlib.import_module(self.module_name)
        return 0


def _minimal_project(tmp_path, monkeypatch) -> None:
    """chdir somewhere config() can load; importing isolation reads it at import time."""
    (tmp_path / "src").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)


def _importable_module(tmp_path, monkeypatch, name: str) -> str:
    (tmp_path / f"{name}.py").write_text("value = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    _minimal_project(tmp_path, monkeypatch)
    return name


def test_the_measurement_leaves_the_modules_it_imported_loaded(tmp_path, monkeypatch):
    """Regression test for #528: the eviction that broke numpy and friends is gone."""
    name = _importable_module(tmp_path, monkeypatch, "imported_by_the_coverage_run")
    try:
        _gather_coverage_in_this_process(_RunnerThatImports(name), [])
        assert name in sys.modules
    finally:
        sys.modules.pop(name, None)


def _run_with_imported_fork(child):
    from os import _exit
    from os import fork

    pid = fork()
    if pid == 0:
        _exit(child(1))
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 2


def _run_in_pool(child):
    # Closed and joined, the workers end by themselves. Leaving the block alone would terminate them.
    with multiprocessing.get_context("fork").Pool(1) as pool:
        assert pool.map(child, [1, 2]) == [2, 3]
        pool.close()
        pool.join()


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
class TestGatherCoverageIsolatesTheCaller:
    """The other half of #528: dropping the eviction is only safe if the imports never land here."""

    def test_results_come_back_but_imports_do_not(self, tmp_path, monkeypatch):
        name = _importable_module(tmp_path, monkeypatch, "imported_by_the_test_run")

        info = gather_coverage(_RunnerThatImports(name), [])

        assert isinstance(info, CoverageInfo)
        # The import the run did never reached this process.
        assert name not in sys.modules

    def test_measurements_cross_the_fork_boundary(self, tmp_path, monkeypatch):
        """A real file's covered and excluded lines survive the round trip."""
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "measured.py").write_text(
            "def covered():\n    return 1\n\ndef never_called():  # pragma: no cover\n    return 2\n"
        )
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatRunsTheCode:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    import measured

                    measured.covered()
                return 0

        info = gather_coverage(_RunnerThatRunsTheCode(), [Path("measured.py")])

        key = str((tmp_path / "mutants" / "measured.py").absolute())
        # Both `def` lines run at import; only never_called's body (5) does not.
        assert info.covered_lines[key] == {1, 2, 4}
        # Not an exact match: which lines of an excluded statement get reported is a
        # coverage.py version detail. All this test needs is that they came back.
        assert 4 in info.excluded_lines[key]

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    def test_coverage_from_forked_children_is_merged(self, tmp_path, monkeypatch):
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "forked.py").write_text("def parent():\n    return 1\n\ndef child():\n    return 2\n")
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatForks:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    import forked

                    assert forked.parent() == 1
                    pid = os.fork()
                    if pid == 0:
                        os._exit(0 if forked.child() == 2 else 1)
                    assert os.waitpid(pid, 0)[1] == 0
                return 0

        info = gather_coverage(_RunnerThatForks(), [Path("forked.py")])

        key = str((tmp_path / "mutants" / "forked.py").absolute())
        assert info.covered_lines[key] == {1, 2, 4, 5}

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    def test_coverage_paths_config_does_not_rename_the_measured_files(self, tmp_path, monkeypatch):
        """[paths] maps the files of other machines to local ones. Ours must keep the path we look them up by."""
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / ".coveragerc").write_text("[paths]\nsource =\n    src\n    */mutants\n")
        for directory in ("src", "mutants"):  # coverage.py only renames to a file that exists
            (tmp_path / directory).mkdir(exist_ok=True)
            (tmp_path / directory / "forked_paths.py").write_text(
                "def parent():\n    return 1\n\ndef child():\n    return 2\n"
            )
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatForks:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    import forked_paths

                    assert forked_paths.parent() == 1
                    pid = os.fork()
                    if pid == 0:
                        os._exit(0 if forked_paths.child() == 2 else 1)
                    assert os.waitpid(pid, 0)[1] == 0
                return 0

        info = gather_coverage(_RunnerThatForks(), [Path("forked_paths.py")])

        key = str((tmp_path / "mutants" / "forked_paths.py").absolute())
        assert info.covered_lines[key] == {1, 2, 4, 5}

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    def test_forked_child_exits_with_its_own_status_when_saving_coverage_fails(self, tmp_path, monkeypatch):
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "forked_unsaved.py").write_text("def parent():\n    return 1\n")
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatForks:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                def fail_to_save() -> None:
                    raise OSError("disk full")

                with cov.collect():
                    import forked_unsaved

                    assert forked_unsaved.parent() == 1
                    pid = os.fork()
                    if pid == 0:
                        cov.save = fail_to_save  # type: ignore[method-assign]
                        try:
                            os._exit(7)
                        except OSError:
                            os.kill(os.getpid(), signal.SIGKILL)  # The child must not get here.
                    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 7
                return 0

        info = gather_coverage(_RunnerThatForks(), [Path("forked_unsaved.py")])

        key = str((tmp_path / "mutants" / "forked_unsaved.py").absolute())
        assert info.covered_lines[key] == {1, 2}

    def test_relative_files_config_does_not_lose_the_measured_lines(self, tmp_path, monkeypatch):
        """With relative_files, coverage.py stores paths that are not the ones we look files up by."""
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / ".coveragerc").write_text("[run]\nrelative_files = true\n")
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "relative.py").write_text(
            "def used():\n    return 1\n\ndef unused():  # pragma: no cover\n    return 2\n"
        )
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatRunsTheCode:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    import relative

                    assert relative.used() == 1
                return 0

        info = gather_coverage(_RunnerThatRunsTheCode(), [Path("relative.py")])

        key = str((tmp_path / "mutants" / "relative.py").absolute())
        assert info.covered_lines[key] == {1, 2, 4}
        assert 4 in info.excluded_lines[key]

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    @pytest.mark.parametrize("run_in_child", [_run_with_imported_fork, _run_in_pool])
    def test_coverage_of_forked_children_that_exit_is_merged(self, tmp_path, monkeypatch, run_in_child):
        _minimal_project(tmp_path, monkeypatch)
        name = f"child{run_in_child.__name__}"
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / f"{name}.py").write_text("def child(x):\n    return x + 1\n")
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatForks:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    run_in_child(importlib.import_module(name).child)
                return 0

        info = gather_coverage(_RunnerThatForks(), [Path(f"{name}.py")])

        assert info.covered_lines[str((tmp_path / "mutants" / f"{name}.py").absolute())] == {1, 2}

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    def test_forked_child_has_no_sigterm_handler(self, tmp_path, monkeypatch):
        """With a handler in Python, a child that is terminated just before it blocks would hang."""
        _minimal_project(tmp_path, monkeypatch)

        class _RunnerThatForks:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    pid = os.fork()
                    if pid == 0:
                        os._exit(0 if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL else 1)
                    assert os.waitpid(pid, 0)[1] == 0
                return 0

        gather_coverage(_RunnerThatForks(), [])

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
    def test_unreadable_data_file_of_a_child_is_skipped(self, tmp_path, monkeypatch):
        """A child that is killed while it saves can leave a file that is not a complete database."""
        _minimal_project(tmp_path, monkeypatch)
        (tmp_path / "mutants").mkdir()
        (tmp_path / "mutants" / "broken_child.py").write_text("def parent():\n    return 1\n")
        monkeypatch.syspath_prepend(str(tmp_path / "mutants"))

        class _RunnerThatLeavesAFile:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                with cov.collect():
                    import broken_child

                    assert broken_child.parent() == 1
                Path(cov.config.data_file + ".broken").write_text("not a database")
                return 0

        info = gather_coverage(_RunnerThatLeavesAFile(), [Path("broken_child.py")])

        assert info.covered_lines[str((tmp_path / "mutants" / "broken_child.py").absolute())] == {1, 2}

    def test_child_failure_is_reported_to_the_caller(self, tmp_path, monkeypatch):
        """A measurement that blows up must not look like empty coverage."""
        _minimal_project(tmp_path, monkeypatch)

        class _RunnerThatFails:
            def collect_main_test_coverage(self, cov: coverage.Coverage) -> int:
                raise RuntimeError("conftest exploded")

        with pytest.raises(ChildProcessError, match="conftest exploded"):
            gather_coverage(_RunnerThatFails(), [])
