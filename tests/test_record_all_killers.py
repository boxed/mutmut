"""``record_all_killers`` runs every selected test against a mutant and records each that fails."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

import mutmut
from mutmut.__main__ import PytestRunner
from mutmut.__main__ import _run
from mutmut.runners.harness import BadTestExecutionCommandsException
from mutmut.runners.harness import read_killers
from mutmut.stats import SUSPICIOUS_EXIT_CODE


def _setup(tmp_path, monkeypatch, *, record_all_killers):
    (tmp_path / "src").mkdir()  # mutmut's config discovery needs a source dir to exist
    (tmp_path / "mutants").mkdir()
    if record_all_killers:
        (tmp_path / "setup.cfg").write_text("[mutmut]\nrecord_all_killers=true\n")
    monkeypatch.chdir(tmp_path)
    mutmut._reset_globals()


def _report(nodeid, failed):
    return SimpleNamespace(nodeid=nodeid, failed=failed)


def test_every_failing_test_is_recorded_and_x_is_dropped(tmp_path, monkeypatch):
    calls = []

    def fake_execute_pytest(self, params, **kwargs):
        calls.append(params)
        (collector,) = [p for p in kwargs["plugins"] if hasattr(p, "killers")]
        collector.pytest_runtest_logreport(_report("tests/test_a.py::test_one", failed=True))
        collector.pytest_runtest_logreport(_report("tests/test_a.py::test_two", failed=False))
        collector.pytest_runtest_logreport(_report("tests/test_b.py::test_three", failed=True))
        return 1

    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    _setup(tmp_path, monkeypatch, record_all_killers=True)
    try:
        exit_code = PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_1", tests=["tests/test_a.py"])

        assert exit_code == 1
        assert "-x" not in calls[0]
        assert "--maxfail=0" in calls[0]
        assert read_killers("pkg.x_f__mutmut_1") == ["tests/test_a.py::test_one", "tests/test_b.py::test_three"]
    finally:
        mutmut._reset_globals()


@pytest.mark.parametrize("record_all_killers", [False, True])
def test_pytest_internal_error_leaves_mutant_suspicious(tmp_path, monkeypatch, record_all_killers):
    monkeypatch.setattr(pytest, "main", lambda *args, **kwargs: pytest.ExitCode.INTERNAL_ERROR)
    _setup(tmp_path, monkeypatch, record_all_killers=record_all_killers)
    try:
        runner = PytestRunner()
        assert runner.run_tests(mutant_name="pkg.x_f__mutmut_1", tests=[]) == SUSPICIOUS_EXIT_CODE
        assert read_killers("pkg.x_f__mutmut_1") is None
        assert runner.run_forced_fail() == pytest.ExitCode.INTERNAL_ERROR
    finally:
        mutmut._reset_globals()


def test_a_surviving_mutant_records_an_empty_killer_list(tmp_path, monkeypatch):
    monkeypatch.setattr(PytestRunner, "execute_pytest", lambda self, params, **kwargs: 0)
    _setup(tmp_path, monkeypatch, record_all_killers=True)
    try:
        PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_2", tests=[])

        assert read_killers("pkg.x_f__mutmut_2") == []
    finally:
        mutmut._reset_globals()


def test_default_run_stops_at_first_failure_and_records_nothing(tmp_path, monkeypatch):
    calls = []

    def fake_execute_pytest(self, params, **kwargs):
        calls.append((params, kwargs))
        return 1

    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    _setup(tmp_path, monkeypatch, record_all_killers=False)
    try:
        PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_3", tests=[])

        assert "-x" in calls[0][0]
        assert not any(hasattr(p, "killers") for p in calls[0][1].get("plugins", []))
        assert read_killers("pkg.x_f__mutmut_3") is None
    finally:
        mutmut._reset_globals()


def test_real_pytest_records_parametrized_ids_and_setup_errors(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, record_all_killers=True)
    (tmp_path / "mutants" / "test_killers_real.py").write_text(
        "import pytest\n"
        "\n"
        "@pytest.fixture\n"
        "def broken():\n"
        "    raise RuntimeError\n"
        "\n"
        "@pytest.mark.parametrize('value', ['a b', 'x/y', 'ok'])\n"
        "def test_param(value):\n"
        "    assert value == 'ok'\n"
        "\n"
        "def test_setup_error(broken):\n"
        "    pass\n"
        "\n"
        "def test_passes():\n"
        "    pass\n"
    )
    try:
        exit_code = PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_4", tests=["test_killers_real.py"])

        assert exit_code == 1
        assert read_killers("pkg.x_f__mutmut_4") == [
            "test_killers_real.py::test_param[a b]",
            "test_killers_real.py::test_param[x/y]",
            "test_killers_real.py::test_setup_error",
        ]
    finally:
        mutmut._reset_globals()


@pytest.mark.parametrize("process_isolation", ["fork", "forkserver", "spawn"])
def test_run_records_killers_and_forgets_stale_ones(tmp_path, monkeypatch, process_isolation):
    if process_isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    (tmp_path / "src" / "calc").mkdir(parents=True)
    (tmp_path / "src" / "calc" / "__init__.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_one():\n    assert add(1, 2) == 3\n\ndef test_two():\n    assert add(2, 2) == 4\n"
    )

    def run(record_all_killers):
        (tmp_path / "pyproject.toml").write_text(
            f'[tool.mutmut]\nprocess_isolation = "{process_isolation}"\n'
            f"record_all_killers = {'true' if record_all_killers else 'false'}\n"
        )
        mutmut._reset_globals()
        _run(["calc.x_add__mutmut_1"], None)

    monkeypatch.chdir(tmp_path)
    try:
        run(record_all_killers=True)
        assert read_killers("calc.x_add__mutmut_1") == ["tests/test_calc.py::test_one", "tests/test_calc.py::test_two"]

        run(record_all_killers=False)
        assert read_killers("calc.x_add__mutmut_1") is None
    finally:
        mutmut._reset_globals()


def test_an_import_failure_is_still_a_kill_when_recording_killers(tmp_path, monkeypatch):
    """The import failure collector runs alongside the killer collector."""

    def fake_execute_pytest(self, params, **kwargs):
        (import_failure,) = [p for p in kwargs["plugins"] if hasattr(p, "import_failed")]
        import_failure.import_failed = True
        raise BadTestExecutionCommandsException(params)

    monkeypatch.setattr(PytestRunner, "execute_pytest", fake_execute_pytest)
    _setup(tmp_path, monkeypatch, record_all_killers=True)
    try:
        assert PytestRunner().run_tests(mutant_name="pkg.x_f__mutmut_3", tests=[]) == 1
        assert read_killers("pkg.x_f__mutmut_3") == []
    finally:
        mutmut._reset_globals()
