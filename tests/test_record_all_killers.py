"""``record_all_killers`` runs every selected test against a mutant and records each that fails."""

from __future__ import annotations

from types import SimpleNamespace

import mutmut
from mutmut.__main__ import PytestRunner
from mutmut.runners.harness import read_killers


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
        (collector,) = kwargs["plugins"]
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
        assert read_killers("pkg.x_f__mutmut_1") == ["tests/test_a.py::test_one", "tests/test_b.py::test_three"]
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
        assert "plugins" not in calls[0][1]
        assert read_killers("pkg.x_f__mutmut_3") is None
    finally:
        mutmut._reset_globals()
