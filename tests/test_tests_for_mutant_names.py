"""Tests for resolving tests from mutant name patterns (#592)."""

from collections.abc import Iterator

import pytest

from mutmut.__main__ import tests_for_mutant_names as resolve_tests
from mutmut.state import reset_state
from mutmut.state import state


@pytest.fixture(autouse=True)
def populated_stats() -> Iterator[None]:
    reset_state()
    state().tests_by_mangled_function_name["pkg.mod.x_foo"] = {"tests/test_mod.py::test_foo"}
    state().tests_by_mangled_function_name["pkg.mod.x_foobar"] = {"tests/test_mod.py::test_foobar"}
    state().tests_by_mangled_function_name["pkg.mod.x_bar"] = {"tests/test_mod.py::test_bar"}
    yield
    reset_state()


@pytest.mark.parametrize(
    ("patterns", "expected"),
    [
        (["pkg.mod.x_foo__mutmut_1"], {"tests/test_mod.py::test_foo"}),
        (["pkg.mod.x_foo__mutmut_*"], {"tests/test_mod.py::test_foo"}),
        (["pkg.mod.x_foo__mutmut_2*"], {"tests/test_mod.py::test_foo"}),
        (["pkg.mod.x_foo__mutmut_?"], {"tests/test_mod.py::test_foo"}),
        (["pkg.mod.x_foo__mutmut_[12]"], {"tests/test_mod.py::test_foo"}),
        (["pkg.mod.x_foo*"], {"tests/test_mod.py::test_foo", "tests/test_mod.py::test_foobar"}),
        (["pkg.mod.x_fo?"], {"tests/test_mod.py::test_foo"}),
        (
            ["pkg.mod.*__mutmut_*"],
            {"tests/test_mod.py::test_foo", "tests/test_mod.py::test_foobar", "tests/test_mod.py::test_bar"},
        ),
        (["pkg.mod.x_missing__mutmut_*"], set()),
    ],
)
def test_tests_for_mutant_names(patterns: list[str], expected: set[str]) -> None:
    assert resolve_tests(patterns) == expected


def test_tests_for_mutants_of_function_whose_name_contains_the_marker() -> None:
    state().tests_by_mangled_function_name["pkg.mod.x__mutmut_helper"] = {"tests/test_mod.py::test_helper"}

    assert resolve_tests(["pkg.mod.x__mutmut_helper__mutmut_1"]) == {"tests/test_mod.py::test_helper"}
    assert resolve_tests(["pkg.mod.x__mutmut_helper__mutmut_*"]) == {"tests/test_mod.py::test_helper"}
