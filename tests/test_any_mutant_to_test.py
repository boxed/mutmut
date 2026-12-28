"""Tests for deciding whether `mutmut run` will test any mutant, which gates the clean run and the forced fail test."""

from unittest.mock import Mock

import pytest

import mutmut.__main__
from mutmut.__main__ import _any_mutant_to_test


@pytest.mark.parametrize(
    ("result", "caught_by_type_checker", "tests", "expected"),
    [
        (None, False, {"tests/test_mod.py::test_f"}, True),
        (None, True, {"tests/test_mod.py::test_f"}, False),
        (None, False, set(), False),
        (1, False, {"tests/test_mod.py::test_f"}, False),
    ],
)
def test_follows_the_conditions_of_the_mutation_loop(monkeypatch, result, caught_by_type_checker, tests, expected):
    """A mutant is tested when it has no result, was not caught by the type checker and has tests."""
    tests_by_mutant = {"pkg.x_f__mutmut_1": tests}
    monkeypatch.setattr(mutmut.__main__, "get_tests_to_run_for_mutant", lambda _data, name: tests_by_mutant[name])
    caught = {"pkg.x_f__mutmut_1": Mock()} if caught_by_type_checker else {}
    # the mutants of a package's __init__.py are named without "__init__." in the stats and by the type checker
    mutants = [(Mock(), "pkg.__init__.x_f__mutmut_1", result)]

    assert _any_mutant_to_test(mutants, caught) is expected


def test_one_mutant_to_test_among_settled_ones_is_enough(monkeypatch):
    monkeypatch.setattr(
        mutmut.__main__, "get_tests_to_run_for_mutant", lambda _data, _name: {"tests/test_mod.py::test_f"}
    )
    mutants = [(Mock(), "pkg.x_f__mutmut_1", 0), (Mock(), "pkg.x_f__mutmut_2", None), (Mock(), "pkg.x_f__mutmut_3", 1)]

    assert _any_mutant_to_test(mutants, {}) is True
    assert _any_mutant_to_test([], {}) is False
