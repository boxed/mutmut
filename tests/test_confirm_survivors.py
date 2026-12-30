"""``confirm_survivors`` runs the whole test suite on a mutant that survived its selected tests (#535)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import mutmut
from mutmut.__main__ import CatchOutput
from mutmut.__main__ import SourceFileMutationData
from mutmut.__main__ import _run
from mutmut.__main__ import cli
from mutmut.__main__ import status_by_exit_code
from mutmut.runners.harness import first_failure_file

PROCESS_ISOLATIONS = ["fork", "forkserver", "spawn"]


@pytest.fixture(params=PROCESS_ISOLATIONS)
def project(request, tmp_path, monkeypatch):
    """The session fixture calls ``answer`` while the first test runs, so only that test is selected for it,
    although only the second one checks the value. No test can tell the mutants of ``double`` apart from
    the original."""
    if request.param != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    monkeypatch.chdir(tmp_path)
    Path("src/confirm_app").mkdir(parents=True)
    Path("src/confirm_app/__init__.py").write_text(
        "def answer():\n    return 6 * 7\n\n\ndef double(x):\n    return x * 2\n"
    )
    Path("tests").mkdir()
    Path("tests/conftest.py").write_text(
        "import pytest\n\nfrom confirm_app import answer\n\n\n"
        "@pytest.fixture(scope='session')\ndef the_answer():\n    return answer()\n"
    )
    Path("tests/test_confirm_first.py").write_text(
        "from confirm_app import double\n\n\ndef test_there_is_an_answer(the_answer):\n    assert the_answer\n\n\n"
        "def test_double():\n    assert double(0) == 0\n"
    )
    Path("tests/test_confirm_second.py").write_text("def test_the_answer(the_answer):\n    assert the_answer == 42\n")
    yield request.param
    mutmut._reset_globals()


def _run_mutmut(
    process_isolation: str, *, confirm_survivors: bool, mutant_names: tuple[str, ...] = (), config: str = ""
) -> None:
    Path("pyproject.toml").write_text(
        f'[tool.mutmut]\nprocess_isolation = "{process_isolation}"\n'
        f"confirm_survivors = {'true' if confirm_survivors else 'false'}\n{config}"
    )
    mutmut._reset_globals()
    _run(mutant_names, 2)


def _verdicts(function: str) -> set[str]:
    data = SourceFileMutationData(path=Path("src/confirm_app/__init__.py"))
    data.load()
    prefix = f"confirm_app.x_{function}__mutmut_"
    return {status_by_exit_code[code] for name, code in data.exit_code_by_key.items() if name.startswith(prefix)}


def test_a_survivor_is_run_against_the_whole_suite(project):
    _run_mutmut(project, confirm_survivors=True)

    assert _verdicts("answer") == {"killed"}
    assert _verdicts("double") == {"survived"}


@pytest.mark.parametrize(
    ("project", "mutants_per_worker"),
    [("fork", 1), ("forkserver", 1), ("spawn", 1), ("spawn", 2)],
    indirect=["project"],
)
def test_a_kill_by_the_whole_suite_records_its_failing_test(project, mutants_per_worker):
    _run_mutmut(project, confirm_survivors=True, config=f"spawn_mutants_per_worker = {mutants_per_worker}\n")

    data = SourceFileMutationData(path=Path("src/confirm_app/__init__.py"))
    data.load()
    answer_mutants = [name for name in data.exit_code_by_key if name.startswith("confirm_app.x_answer__mutmut_")]
    killer = "tests/test_confirm_second.py::test_the_answer"
    assert answer_mutants
    assert data.first_failing_test_by_key == dict.fromkeys(answer_mutants, killer)
    result = CliRunner().invoke(cli, ["show", answer_mutants[0]], catch_exceptions=False)
    assert f"# {answer_mutants[0]}: killed" in result.output
    assert f"# first failing test: {killer}" in result.output


def test_the_whole_suite_runs_in_its_own_order(project):
    # passes in file order only; "fastest first" would run test_read before test_fill
    Path("tests/test_confirm_order.py").write_text(
        "import time\n\nSEEN = []\n\n\ndef test_fill():\n    time.sleep(0.1)\n    SEEN.append(1)\n\n\n"
        "def test_read():\n    assert SEEN\n"
    )

    _run_mutmut(project, confirm_survivors=True)

    assert _verdicts("double") == {"survived"}


@pytest.mark.parametrize("project", ["fork"], indirect=True)
def test_a_survivor_that_had_every_test_is_not_run_again(project, monkeypatch, tmp_path):
    monkeypatch.setenv("CONFIRM_APP_LOG", str(tmp_path / "runs.txt"))
    Path("tests/test_confirm_first.py").unlink()
    Path("tests/test_confirm_second.py").unlink()
    Path("tests/test_confirm_every.py").write_text(
        "import os\n\nfrom confirm_app import double\n\n\ndef test_double():\n"
        "    with open(os.environ['CONFIRM_APP_LOG'], 'a') as log:\n"
        "        log.write(os.environ['MUTANT_UNDER_TEST'] + '\\n')\n"
        "    assert double(0) == 0\n"
    )

    _run_mutmut(project, confirm_survivors=True)

    assert _verdicts("double") == {"survived"}
    assert (tmp_path / "runs.txt").read_text().splitlines().count("confirm_app.x_double__mutmut_1") == 1


@pytest.mark.parametrize("project", ["fork"], indirect=True)
def test_setup_time_of_the_whole_suite_does_not_cause_a_timeout(project):
    # 1.5 s of fixture setup, which the durations of the tests leave out
    Path("tests/test_confirm_slow.py").write_text(
        "import time\n\nimport pytest\n\n\n@pytest.fixture\ndef slow():\n    time.sleep(0.3)\n\n\n"
        "@pytest.mark.parametrize('i', range(5))\ndef test_slow(slow, i):\n    pass\n"
    )

    _run_mutmut(project, confirm_survivors=True, config="timeout_multiplier = 2.0\ntimeout_constant = 0.5\n")

    assert _verdicts("double") == {"survived"}


@pytest.mark.parametrize("project", ["fork"], indirect=True)
def test_the_time_limit_of_the_second_run_comes_from_the_run_in_a_worker(project):
    # the worker needs longer than the clean run did, and the runs of the mutants of double longer still
    Path("tests/test_confirm_worker_time.py").write_text(
        "import os\nimport time\n\nimport pytest\n\n\n@pytest.fixture\ndef slow():\n"
        "    mutant = os.environ['MUTANT_UNDER_TEST']\n"
        "    time.sleep(1 if mutant == 'no_mutant' else 3.5 if 'x_double' in mutant else 0)\n\n\n"
        "def test_slow(slow):\n    pass\n"
    )

    _run_mutmut(project, confirm_survivors=True, config="timeout_multiplier = 5.0\ntimeout_constant = 0.5\n")

    assert _verdicts("double") == {"survived"}


def test_turning_it_on_runs_cached_survivors_again(project):
    _run_mutmut(project, confirm_survivors=False)
    assert _verdicts("answer") == {"survived"}

    _run_mutmut(project, confirm_survivors=True)
    assert _verdicts("answer") == {"killed"}


def test_a_named_mutant_still_needs_the_whole_suite_to_pass_unmutated(project, monkeypatch):
    Path("tests/test_confirm_file.py").write_text(
        "from pathlib import Path\n\n\ndef test_file():\n    assert Path('tests/expected.txt').read_text() == 'ok'\n"
    )
    Path("tests/expected.txt").write_text("ok")
    _run_mutmut(project, confirm_survivors=True)
    Path("tests/expected.txt").write_text("broken")

    # keep the output of the failing run out of this test run's output, and remember which step failed
    failed_steps: list[str] = []

    def dump_output(catcher: CatchOutput) -> None:
        catcher.stop()
        failed_steps.append(catcher.spinner_title)

    monkeypatch.setattr(CatchOutput, "dump_output", dump_output)

    # the failing test is not one of double's, but it would make every survivor look killed
    with pytest.raises(SystemExit):
        _run_mutmut(project, confirm_survivors=True, mutant_names=("confirm_app.x_double__mutmut_1",))

    assert failed_steps == ["Running clean tests"]
    assert _verdicts("double") == {"survived"}


@pytest.mark.parametrize("project", ["fork"], indirect=True)
@pytest.mark.parametrize(
    "new_content, still_on",
    [("def test_the_answer(the_answer):\n    pass\n", True), (None, True), (None, False)],
    ids=["weakened", "deleted", "deleted-and-setting-off"],
)
def test_a_kill_by_the_whole_suite_is_tested_again_when_the_killing_test_changes(
    project, monkeypatch, new_content, still_on
):
    _run_mutmut(project, confirm_survivors=True)
    assert _verdicts("answer") == {"killed"}

    if new_content is None:
        Path("tests/test_confirm_second.py").unlink()
    else:
        Path("tests/test_confirm_second.py").write_text(new_content)
        monkeypatch.delitem(sys.modules, "test_confirm_second")  # the workers are forked from this process
    _run_mutmut(project, confirm_survivors=still_on)

    assert _verdicts("answer") == {"survived"}


# forkserver runs the clean tests in a child process too, so it already stops there
@pytest.mark.parametrize("project", ["fork", "spawn"], indirect=True)
def test_a_suite_that_fails_in_a_worker_stops_the_run(project, monkeypatch, capfd):
    monkeypatch.setenv("CONFIRM_APP_MAIN_PID", str(os.getpid()))
    # no mutant has this test among its selected tests
    Path("tests/test_confirm_process.py").write_text(
        "import os\n\n\ndef test_runs_in_the_main_process():\n"
        "    assert os.getpid() == int(os.environ['CONFIRM_APP_MAIN_PID'])\n"
    )

    with pytest.raises(SystemExit):
        _run_mutmut(project, confirm_survivors=True)

    sys.__stdout__.flush()  # where mutmut writes to after its spinner
    output = capfd.readouterr().out
    assert "The whole test suite fails in a worker process" in output
    assert "debug = true" in output
    assert _verdicts("double") == {"not checked"}
    assert not first_failure_file("no_mutant").exists()


def test_a_named_mutant_runs_without_the_setting_although_another_test_fails(project):
    Path("tests/test_confirm_file.py").write_text(
        "from pathlib import Path\n\n\ndef test_file():\n    assert Path('tests/expected.txt').read_text() == 'ok'\n"
    )
    Path("tests/expected.txt").write_text("ok")
    _run_mutmut(project, confirm_survivors=False)
    Path("tests/expected.txt").write_text("broken")

    _run_mutmut(project, confirm_survivors=False, mutant_names=("confirm_app.x_double__mutmut_1",))

    assert _verdicts("double") == {"survived"}
