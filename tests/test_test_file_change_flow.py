"""collect_or_load_stats end to end: an edited test file between two runs (#635), and a
reporting command that loads the cache without generating mutants."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from mutmut.__main__ import collect_or_load_stats
from mutmut.__main__ import compute_test_file_hashes
from mutmut.configuration import reset_config
from mutmut.mutation.data import SourceFileMutationData
from mutmut.runners.harness import ListAllTestsResult
from mutmut.state import reset_state
from mutmut.state import state
from mutmut.stats import KILLED_BY_WHOLE_SUITE_EXIT_CODE
from mutmut.stats import load_stats
from mutmut.stats import save_stats
from mutmut.workers.isolation import MutantRunner

TEST_FOO = "tests/test_a.py::test_foo"
TEST_BAR = "tests/test_b.py::test_bar"
FOO = "mymod.x_foo"
BAR = "mymod.x_bar"
FUNCTION_HASHES = {FOO: "foo-hash", BAR: "bar-hash"}


@pytest.fixture(autouse=True)
def fresh_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project after a full run: both mutants killed, by tests in separate files."""
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    Path("src").mkdir()
    Path("src/mymod.py").write_text("def foo():\n    return 1\n\n\ndef bar():\n    return 2\n")
    Path("tests").mkdir()
    Path("tests/test_a.py").write_text("def test_foo(): pass\n")
    Path("tests/test_b.py").write_text("def test_bar(): pass\n")
    Path("mutants/src").mkdir(parents=True)

    state().current_function_hashes = dict(FUNCTION_HASHES)
    state().tests_by_mangled_function_name[FOO] = {TEST_FOO}
    state().tests_by_mangled_function_name[BAR] = {TEST_BAR}
    state().duration_by_test.update({TEST_FOO: 0.01, TEST_BAR: 0.01})
    state().test_file_hashes = compute_test_file_hashes([TEST_FOO, TEST_BAR])
    save_stats()

    data = SourceFileMutationData(path=Path("src/mymod.py"))
    data.exit_code_by_key = {f"{FOO}__mutmut_1": 1, f"{BAR}__mutmut_1": 1}
    data.save()


def _incremental_run() -> Mock:
    """Start a new run with unchanged source, the way `mutmut run` does after mutant generation."""
    reset_state()
    state().current_function_hashes = dict(FUNCTION_HASHES)
    runner = Mock(spec=MutantRunner)
    runner.list_all_tests.return_value = ListAllTestsResult(ids={TEST_FOO, TEST_BAR})

    def collect_stats(tests):
        for test in tests:
            state().duration_by_test[test] = 0.01
        if TEST_FOO in tests:
            state().tests_by_mangled_function_name[FOO].add(TEST_FOO)
        return 0

    runner.collect_stats.side_effect = collect_stats
    collect_or_load_stats(runner)
    return runner


def _reporting_run() -> Mock:
    """Load the cache the way `print-time-estimates` does: no mutant generation, so no hashes."""
    reset_state()
    runner = Mock(spec=MutantRunner)
    runner.list_all_tests.return_value = ListAllTestsResult(ids={TEST_FOO, TEST_BAR})
    collect_or_load_stats(runner)
    return runner


def _cached_result_of_bar(*, confirm_survivors: str, exit_code: int = 0) -> None:
    Path("pyproject.toml").write_text(
        f'[tool.mutmut]\nsource_paths = ["src"]\nconfirm_survivors = {confirm_survivors}\n'
    )
    reset_config()
    data = SourceFileMutationData(path=Path("src/mymod.py"))
    data.load()
    data.exit_code_by_key[f"{BAR}__mutmut_1"] = exit_code
    data.save()


def _results() -> dict[str, int | None]:
    data = SourceFileMutationData(path=Path("src/mymod.py"))
    data.load()
    return data.exit_code_by_key


@pytest.mark.usefixtures("project")
def test_unchanged_test_files_keep_stats_and_results():
    runner = _incremental_run()

    runner.collect_stats.assert_not_called()
    assert _results() == {f"{FOO}__mutmut_1": 1, f"{BAR}__mutmut_1": 1}


@pytest.mark.usefixtures("project")
def test_edited_test_file_is_recollected_and_its_verdicts_reset():
    Path("tests/test_a.py").write_text("def test_foo(): assert False\n")

    runner = _incremental_run()

    runner.collect_stats.assert_called_once_with({TEST_FOO})
    assert _results() == {f"{FOO}__mutmut_1": None, f"{BAR}__mutmut_1": 1}
    assert state().tests_by_mangled_function_name[FOO] == {TEST_FOO}

    # the new baseline is saved, so the next run sees nothing changed
    runner = _incremental_run()

    runner.collect_stats.assert_not_called()


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("confirm_survivors, verdict", [("false", 0), ("true", None)])
def test_confirmed_survivors_are_tested_again_after_any_test_change(confirm_survivors, verdict):
    _cached_result_of_bar(confirm_survivors=confirm_survivors)
    # this file's test never calls bar
    Path("tests/test_a.py").write_text("def test_foo(): assert False\n")

    _incremental_run()

    assert _results()[f"{BAR}__mutmut_1"] == verdict


@pytest.mark.usefixtures("project")
def test_a_source_change_alone_keeps_other_confirmed_survivors(monkeypatch):
    _cached_result_of_bar(confirm_survivors="true")
    # foo's test is collected again, although no test changed
    monkeypatch.setitem(FUNCTION_HASHES, FOO, "new-foo-hash")

    runner = _incremental_run()

    runner.collect_stats.assert_called_once_with({TEST_FOO})
    assert _results()[f"{BAR}__mutmut_1"] == 0


# A second run can also end in a timeout or a crash, and any test may be behind that. A kill by the selected tests
# (1) and "no tests" (33) are not from a second run.
@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("exit_code, verdict", [(-24, None), (36, None), (-11, None), (-6, None), (1, 1), (33, 33)])
def test_confirmed_timeouts_and_crashes_are_tested_again_after_any_test_change(exit_code, verdict):
    _cached_result_of_bar(confirm_survivors="true", exit_code=exit_code)
    Path("tests/test_a.py").write_text("def test_foo(): assert False\n")

    _incremental_run()

    assert _results()[f"{BAR}__mutmut_1"] == verdict


# a kill that no selected test made: also reset when the setting has been turned off since
@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("confirm_survivors", ["false", "true"])
def test_a_kill_by_the_whole_suite_is_tested_again_after_any_test_change(confirm_survivors):
    _cached_result_of_bar(confirm_survivors=confirm_survivors, exit_code=KILLED_BY_WHOLE_SUITE_EXIT_CODE)
    Path("tests/test_a.py").write_text("def test_foo(): assert False\n")

    _incremental_run()

    assert _results()[f"{BAR}__mutmut_1"] is None


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("exit_code", [0, KILLED_BY_WHOLE_SUITE_EXIT_CODE])
def test_a_conftest_change_alone_keeps_the_results_of_the_whole_suite(exit_code):
    _cached_result_of_bar(confirm_survivors="true", exit_code=exit_code)
    Path("tests/conftest.py").write_text("# changed\n")

    _incremental_run()

    assert _results()[f"{BAR}__mutmut_1"] == exit_code


@pytest.mark.usefixtures("project")
def test_reporting_command_keeps_the_cache_it_reads():
    runner = _reporting_run()

    runner.collect_stats.assert_not_called()
    assert state().tests_by_mangled_function_name[FOO] == {TEST_FOO}
    assert state().tests_by_mangled_function_name[BAR] == {TEST_BAR}

    # and the file it wrote still has them, so the next `mutmut run` sees the mapping
    reset_state()
    assert load_stats()
    assert state().tests_by_mangled_function_name[FOO] == {TEST_FOO}
    assert state().old_function_hashes == FUNCTION_HASHES
