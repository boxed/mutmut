"""collect_or_load_stats when results are there and the stats of the run that made them are not."""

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
from mutmut.stats import save_stats
from mutmut.workers.isolation import MutantRunner

TEST_FOO = "tests/test_a.py::test_foo"
TEST_BAR = "tests/test_b.py::test_bar"
FOO = "mymod.x_foo"
BAR = "mymod.x_bar"
FUNCTION_HASHES = {FOO: "foo-hash", BAR: "bar-hash"}
STATS = Path("mutants/mutmut-stats.json")


@pytest.fixture(autouse=True)
def fresh_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project after a full run: one mutant killed and one survived, with tests in separate files."""
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\nuse_git_change_detection = false\n')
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
    data.exit_code_by_key = {f"{FOO}__mutmut_1": 1, f"{BAR}__mutmut_1": 0}
    data.save()


def _next_run(**arguments) -> Mock:
    """What `mutmut run` does after it has generated the mutants, in a new process."""
    reset_state()
    reset_config()
    state().current_function_hashes = dict(FUNCTION_HASHES)
    runner = Mock(spec=MutantRunner)
    runner.list_all_tests.return_value = ListAllTestsResult(ids={TEST_FOO, TEST_BAR})

    def collect_stats(tests):
        state().tests_by_mangled_function_name[FOO].add(TEST_FOO)
        state().tests_by_mangled_function_name[BAR].add(TEST_BAR)
        state().duration_by_test.update({TEST_FOO: 0.01, TEST_BAR: 0.01})
        return 0

    runner.collect_stats.side_effect = collect_stats
    collect_or_load_stats(runner, **arguments)
    return runner


def _exit_codes() -> dict:
    data = SourceFileMutationData(path=Path("src/mymod.py"))
    data.load()
    return data.exit_code_by_key


def test_deleted_stats_file_and_an_edited_test(project, capsys):
    STATS.unlink()
    Path("tests/test_a.py").write_text("def test_foo(): assert True\n")

    _next_run(apply_config_invalidation=True)

    assert _exit_codes() == {f"{FOO}__mutmut_1": None, f"{BAR}__mutmut_1": None}
    assert "Re-testing 2 mutant(s) because the stats of the run that tested them are missing" in capsys.readouterr().out


def test_stats_file_cut_off_while_it_was_written_and_a_changed_config(project):
    STATS.write_text(STATS.read_text()[:40])
    with open("pyproject.toml", "a") as f:
        f.write('pytest_add_cli_args = ["-k", "not test_foo"]\n')

    _next_run(apply_config_invalidation=True)

    assert _exit_codes() == {f"{FOO}__mutmut_1": None, f"{BAR}__mutmut_1": None}


def test_deleted_stats_file_and_print_time_estimates_before_the_run(project):
    """print-time-estimates collects the stats too, so the run after it can no longer see the edited test."""
    STATS.unlink()
    Path("tests/test_a.py").write_text("def test_foo(): assert True\n")

    _next_run()
    _next_run(apply_config_invalidation=True)

    assert _exit_codes() == {f"{FOO}__mutmut_1": None, f"{BAR}__mutmut_1": None}


def test_first_run_has_nothing_to_test_again(project, capsys):
    STATS.unlink()
    data = SourceFileMutationData(path=Path("src/mymod.py"))
    data.exit_code_by_key = {f"{FOO}__mutmut_1": None, f"{BAR}__mutmut_1": None}
    data.save()

    runner = _next_run(apply_config_invalidation=True)

    runner.collect_stats.assert_called_once_with([])
    assert "Re-testing" not in capsys.readouterr().out
    assert STATS.exists()


def test_run_with_its_stats_file_keeps_the_results(project):
    _next_run(apply_config_invalidation=True)

    assert _exit_codes() == {f"{FOO}__mutmut_1": 1, f"{BAR}__mutmut_1": 0}
