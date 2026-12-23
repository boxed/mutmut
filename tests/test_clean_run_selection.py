"""Tests for picking the tests of the clean run, and whether `mutmut run` needs one and the forced fail test."""

from unittest.mock import Mock

import pytest

import mutmut.__main__
from mutmut.__main__ import _tests_for_pending_mutants


@pytest.mark.parametrize(
    ("result", "caught_by_type_checker", "tests", "expected"),
    [
        (None, False, {"tests/test_mod.py::test_f"}, {"tests/test_mod.py::test_f"}),
        (None, True, {"tests/test_mod.py::test_f"}, set()),
        (None, False, set(), set()),
        (1, False, {"tests/test_mod.py::test_f"}, set()),
    ],
)
def test_follows_the_conditions_of_the_mutation_loop(monkeypatch, result, caught_by_type_checker, tests, expected):
    """A mutant is tested when it has no result, was not caught by the type checker and has tests."""
    tests_by_mutant = {"pkg.x_f__mutmut_1": tests}
    monkeypatch.setattr(mutmut.__main__, "get_tests_to_run_for_mutant", lambda _data, name: tests_by_mutant[name])
    caught = {"pkg.x_f__mutmut_1": Mock()} if caught_by_type_checker else {}
    # the mutants of a package's __init__.py are named without "__init__." in the stats and by the type checker
    mutants = [(Mock(), "pkg.__init__.x_f__mutmut_1", result)]

    assert _tests_for_pending_mutants(mutants, caught) == expected


def test_collects_the_tests_of_every_mutant_to_test_and_of_no_settled_one(monkeypatch):
    monkeypatch.setattr(mutmut.__main__, "get_tests_to_run_for_mutant", lambda _data, name: {f"test_{name[-1]}", "t"})
    mutants = [(Mock(), f"pkg.x_f__mutmut_{i}", result) for i, result in enumerate([0, None, 1, None])]

    assert _tests_for_pending_mutants(mutants, {}) == {"test_1", "test_3", "t"}
    assert _tests_for_pending_mutants([], {}) == set()
