"""``test_import_time_mutants`` tests the mutants of functions that run while the code is imported (#641)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import mutmut
import mutmut.__main__ as mutmut_main
from mutmut.__main__ import SourceFileMutationData
from mutmut.__main__ import _run
from mutmut.__main__ import status_by_exit_code
from mutmut.workers.isolation import SpawnRunner

SOURCE = Path("src/import_app/__init__.py")
TEST = Path("tests/test_import_app.py")


@pytest.fixture(params=["fork", "forkserver", "spawn"])
def project(request, tmp_path, monkeypatch):
    """``table`` only runs at import. ``scale`` does too, and a test calls it without checking the result."""
    if request.param != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    monkeypatch.chdir(tmp_path)
    SOURCE.parent.mkdir(parents=True)
    SOURCE.write_text(
        "def table():\n    return {'a': 1}\n\n\ndef scale(x):\n    return x * 3\n\n\n"
        "def double(x):\n    return x * 2\n\n\nTABLE = table()\nBIG = scale(5)\n"
    )
    TEST.parent.mkdir()
    TEST.write_text(
        "import import_app\n\n\ndef test_double():\n    assert import_app.double(0) == 0\n\n\n"
        "def test_scale():\n    import_app.scale(1)\n\n\n"
        "def test_values():\n    assert import_app.TABLE == {'a': 1}\n    assert import_app.BIG == 15\n"
    )
    yield request.param
    mutmut._reset_globals()


only_fork_or_spawn = pytest.mark.parametrize("project", ["spawn" if sys.platform == "win32" else "fork"], indirect=True)


def _run_mutmut(
    process_isolation: str, *, enabled: bool = True, mutant_names: tuple[str, ...] = (), config: str = ""
) -> None:
    Path("pyproject.toml").write_text(
        f'[tool.mutmut]\nprocess_isolation = "{process_isolation}"\n'
        f"test_import_time_mutants = {'true' if enabled else 'false'}\n{config}"
    )
    mutmut._reset_globals()
    # mutmut run starts as a new process, which has not imported the project yet
    for module in ("import_app", "test_import_app"):
        sys.modules.pop(module, None)
    _run(mutant_names, 2)


def _data() -> SourceFileMutationData:
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    return data


def _verdicts(function: str) -> set[str]:
    prefix = f"import_app.x_{function}__mutmut_"
    return {status_by_exit_code[code] for name, code in _data().exit_code_by_key.items() if name.startswith(prefix)}


def test_mutants_of_code_that_runs_at_import_are_tested(project):
    _run_mutmut(project)

    assert _verdicts("table") == {"killed"}
    assert _verdicts("scale") == {"killed"}
    assert _verdicts("double") == {"survived"}
    killers = {name: test for name, test in _data().first_failing_test_by_key.items() if ".x_table__" in name}
    assert set(killers.values()) == {f"{TEST.as_posix()}::test_values"}


@only_fork_or_spawn
def test_turning_it_on_tests_the_mutants_again_and_only_once(project, monkeypatch):
    runs = []
    original = mutmut_main._run_in_new_processes

    def run_in_new_processes(mutant_names, *args):
        runs.extend(mutant_names)
        return original(mutant_names, *args)

    monkeypatch.setattr(mutmut_main, "_run_in_new_processes", run_in_new_processes)
    _run_mutmut(project, enabled=False)
    assert _verdicts("table") == {"no tests"}
    if project == "fork":
        assert _verdicts("scale") == {"survived"}
    assert not runs

    _run_mutmut(project)
    assert _verdicts("table") == _verdicts("scale") == {"killed"}
    assert runs[0] == "no_mutant"
    assert len(runs) == len(set(runs)) > 1
    runs.clear()

    _run_mutmut(project)
    assert _verdicts("table") == _verdicts("scale") == {"killed"}
    assert not runs


@only_fork_or_spawn
def test_turning_it_off_forgets_its_results(project):
    _run_mutmut(project)
    assert _verdicts("table") == {"killed"}

    _run_mutmut(project, enabled=False)
    assert _verdicts("table") == {"no tests"}


@only_fork_or_spawn
def test_a_function_that_starts_and_stops_running_at_import_is_tested_again(project):
    at_import = SOURCE.read_text()
    not_at_import = at_import.replace("TABLE = table()", "TABLE = {'a': 1}")
    SOURCE.write_text(not_at_import)
    _run_mutmut(project)
    assert _verdicts("table") == {"no tests"}

    SOURCE.write_text(at_import)
    _run_mutmut(project)
    assert _verdicts("table") == {"killed"}

    SOURCE.write_text(not_at_import)
    _run_mutmut(project)
    assert _verdicts("table") == {"no tests"}


@only_fork_or_spawn
def test_a_changed_test_file_tests_the_mutants_again(project):
    strong = TEST.read_text()
    weak = strong.replace("    assert import_app.TABLE == {'a': 1}\n", "")
    TEST.write_text(weak)
    _run_mutmut(project)
    assert _verdicts("table") == {"survived"}

    TEST.write_text(strong)
    _run_mutmut(project)
    assert _verdicts("table") == {"killed"}

    TEST.write_text(weak)
    _run_mutmut(project)
    assert _verdicts("table") == {"survived"}


@only_fork_or_spawn
def test_a_project_whose_tested_code_only_runs_at_import(project):
    SOURCE.write_text("def table():\n    return {'a': 1}\n\n\nTABLE = table()\n")
    TEST.write_text("import import_app\n\n\ndef test_table():\n    assert import_app.TABLE == {'a': 1}\n")

    _run_mutmut(project)

    assert _verdicts("table") == {"killed"}


@only_fork_or_spawn
def test_a_named_mutant_is_tested_at_import(project):
    _run_mutmut(project, mutant_names=("import_app.x_table__mutmut_1",))

    results = {name: code for name, code in _data().exit_code_by_key.items() if code is not None}
    assert {name: status_by_exit_code[code] for name, code in results.items()} == {
        "import_app.x_table__mutmut_1": "killed"
    }


@only_fork_or_spawn
def test_a_suite_that_fails_in_a_new_process_ends_the_run(project, monkeypatch):
    """Every mutant would look killed."""
    monkeypatch.setenv("IMPORT_APP_ALLOWED", "1")
    original = SpawnRunner._start_worker

    def start_worker(self):
        monkeypatch.delenv("IMPORT_APP_ALLOWED", raising=False)
        return original(self)

    if project == "spawn":
        pytest.skip("All workers are new processes, so nothing differs")
    monkeypatch.setattr(SpawnRunner, "_start_worker", start_worker)
    TEST.write_text(
        TEST.read_text() + "\n\ndef test_env():\n    import os\n\n    assert 'IMPORT_APP_ALLOWED' in os.environ\n"
    )

    with pytest.raises(SystemExit):
        _run_mutmut(project)

    assert _verdicts("table") == _verdicts("double") == {"not checked"}


@only_fork_or_spawn
def test_an_interrupted_run_continues_later(project, monkeypatch):
    original = SpawnRunner.wait_for_result
    calls = 0

    def interrupted(self, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 2:  # the first one is the run without a mutant
            raise KeyboardInterrupt
        return original(self, timeout)

    if project == "spawn":
        pytest.skip("The other mutants use this runner too")
    with monkeypatch.context() as m:
        m.setattr(SpawnRunner, "wait_for_result", interrupted)
        m.setattr(SpawnRunner, "shutdown", lambda self: self._stop_idle_workers())
        _run_mutmut(project)
    assert "not checked" in _verdicts("table") | _verdicts("scale")

    _run_mutmut(project)
    assert _verdicts("table") == _verdicts("scale") == {"killed"}


@only_fork_or_spawn
def test_an_endless_loop_at_import_is_a_timeout(project):
    SOURCE.write_text(
        "def count(n):\n    while n > 0:\n        n -= 1\n    return n\n\n\nZERO = count(3)\n" + SOURCE.read_text()
    )

    _run_mutmut(project, config="timeout_multiplier = 3.0\n")

    assert "timeout" in _verdicts("count")
    assert _verdicts("count") <= {"timeout", "killed", "survived"}


@only_fork_or_spawn
def test_works_with_confirm_survivors(project):
    _run_mutmut(project, config="confirm_survivors = true\nrecord_all_killers = true\n")

    assert _verdicts("table") == _verdicts("scale") == {"killed"}
    assert _verdicts("double") == {"survived"}
    assert not (Path("mutants/killers") / "no_mutant.txt").exists()
    assert not [name for name in os.listdir("mutants") if name.startswith("import-time-")]
