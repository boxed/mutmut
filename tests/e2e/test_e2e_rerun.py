import shutil
from unittest.mock import Mock

import pytest

import mutmut
import mutmut.__main__
from mutmut.__main__ import _run
from tests.e2e.e2e_utils import E2E_PROJECTS
from tests.e2e.e2e_utils import change_cwd
from tests.e2e.e2e_utils import read_all_stats_for_project


@pytest.fixture(scope="module")
def my_lib_run_once(tmp_path_factory):
    project_path = tmp_path_factory.mktemp("run_once") / "my_lib"
    shutil.copytree(E2E_PROJECTS / "my_lib", project_path, ignore=shutil.ignore_patterns("mutants"))
    with change_cwd(project_path):
        mutmut._reset_globals()
        _run([], None)
    return project_path


@pytest.fixture
def my_lib_after_a_run(my_lib_run_once, tmp_path):
    """A copy of the project after one run. copytree keeps the file times, which tell mutmut what changed."""
    project_path = tmp_path / "my_lib"
    shutil.copytree(my_lib_run_once, project_path)
    return project_path


def _rerun_with_gate_spies(project_path, monkeypatch, clean_exit_codes=(0,)) -> tuple[Mock, Mock]:
    """Run mutmut again, recording the clean run and the forced fail test instead of running them."""
    run_clean_tests = Mock(side_effect=clean_exit_codes)
    run_forced_fail = Mock(return_value=1)
    get_mutant_runner = mutmut.__main__.get_mutant_runner

    def runner_with_spies(*args, **kwargs):
        runner = get_mutant_runner(*args, **kwargs)
        monkeypatch.setattr(runner, "run_clean_tests", run_clean_tests)
        monkeypatch.setattr(runner, "run_forced_fail", run_forced_fail)
        return runner

    monkeypatch.setattr(mutmut.__main__, "get_mutant_runner", runner_with_spies)
    with change_cwd(project_path):
        mutmut._reset_globals()
        _run([], None)
    return run_clean_tests, run_forced_fail


def test_rerun_with_nothing_changed_skips_the_clean_run_and_the_forced_fail_test(my_lib_after_a_run, monkeypatch):
    results = read_all_stats_for_project(my_lib_after_a_run)

    run_clean_tests, run_forced_fail = _rerun_with_gate_spies(my_lib_after_a_run, monkeypatch)

    run_clean_tests.assert_not_called()
    run_forced_fail.assert_not_called()
    assert read_all_stats_for_project(my_lib_after_a_run) == results


def _change_fibonacci(project_path) -> None:
    source = project_path / "src" / "my_lib" / "__init__.py"
    code = source.read_text()
    fibonacci = "def fibonacci(n: int) -> int:\n    if n <= 1:"
    assert code.count(fibonacci) == 1
    # The same for ints, but the function changed, so its mutants are tested again.
    source.write_text(code.replace(fibonacci, "def fibonacci(n: int) -> int:\n    if n < 2:"))


def test_rerun_after_a_change_runs_the_clean_run_and_the_forced_fail_test(my_lib_after_a_run, monkeypatch):
    _change_fibonacci(my_lib_after_a_run)

    run_clean_tests, run_forced_fail = _rerun_with_gate_spies(my_lib_after_a_run, monkeypatch)

    run_clean_tests.assert_called_once()
    run_forced_fail.assert_called_once()
    # The clean run leaves out the tests that no mutant needs.
    left_out = {test.partition("::")[2] for test in run_clean_tests.call_args.kwargs["tests_left_out"]}
    assert "test_hello" in left_out
    assert "test_fibonacci" not in left_out


def test_rerun_asks_the_whole_suite_when_the_clean_run_fails_without_the_tests_left_out(
    my_lib_after_a_run, monkeypatch
):
    _change_fibonacci(my_lib_after_a_run)

    run_clean_tests, run_forced_fail = _rerun_with_gate_spies(my_lib_after_a_run, monkeypatch, clean_exit_codes=(1, 0))

    assert [bool(call.kwargs.get("tests_left_out")) for call in run_clean_tests.call_args_list] == [True, False]
    run_forced_fail.assert_called_once()


@pytest.mark.parametrize(
    "clean_exit_codes", [(1, 1), (2,)], ids=["the whole suite fails too", "the clean run is interrupted"]
)
def test_rerun_stops_when(my_lib_after_a_run, monkeypatch, clean_exit_codes):
    _change_fibonacci(my_lib_after_a_run)

    with pytest.raises(SystemExit):
        _rerun_with_gate_spies(my_lib_after_a_run, monkeypatch, clean_exit_codes)
