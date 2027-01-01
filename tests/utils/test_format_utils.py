import types

import pytest

import mutmut
from mutmut.mutation.diff_apply import get_diff_for_mutant
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.utils.format_utils import is_mutmut_generated_name
from mutmut.utils.format_utils import mangled_name_from_mutant_name
from mutmut.utils.format_utils import orig_function_and_class_names_from_key

SOURCE = '''
from dataclasses import dataclass


@dataclass
class DateRange:
    """A closed date interval."""

    start: int
    end: int

    def __post_init__(self):
        if self.end < self.start:
            raise ValueError("end before start")

    def length(self):
        """Number of days in the range."""
        return self.end - self.start + 1


def span(r):
    """Length of the range."""
    return r.end - r.start + 1
'''


def _load_mutated_module() -> types.ModuleType:
    module = types.ModuleType("demo")
    exec(compile(mutate_file_contents("demo.py", SOURCE).code, "demo.py", "exec"), module.__dict__)
    return module


def _public(namespace: dict[str, object]) -> set[str]:
    return {name for name in namespace if not name.startswith("_")}


def test_is_mutmut_generated_name_is_public_api():
    assert mutmut.is_mutmut_generated_name is is_mutmut_generated_name


def test_filters_every_generated_class_member():
    module = _load_mutated_module()

    public_members = _public(vars(module.DateRange))
    assert any(is_mutmut_generated_name(name) for name in public_members), "precondition: mutmut adds members"
    assert {name for name in public_members if not is_mutmut_generated_name(name)} == {"length"}


def test_filters_every_generated_module_attribute():
    module = _load_mutated_module()

    public_names = _public(vars(module))
    assert {name for name in public_names if not is_mutmut_generated_name(name)} == {
        "DateRange",
        "MutantDict",
        "dataclass",
        "span",
    }


@pytest.mark.parametrize(
    "name",
    [
        "length",
        "span",
        "x",
        "x_",
        "xǁ",
        "x_value",
        "mutants",
        "mutants_x",
        "mutants_count",
        "mutmut_orig",
        "__post_init__",
    ],
)
def test_does_not_match_user_names(name):
    assert not is_mutmut_generated_name(name)


@pytest.mark.parametrize(
    "mutant_name, function_key, function_name",
    [
        ("mylib.calc.x_add__mutmut_12", "mylib.calc.x_add", "add"),
        ("x_add__mutmut_orig", "x_add", "add"),
        # `x_` + `_mutmut_helper` has the marker that separates the function from the number of the mutant
        ("mylib.calc.x__mutmut_helper__mutmut_1", "mylib.calc.x__mutmut_helper", "_mutmut_helper"),
        ("x__mutmut_helper__mutmut_orig", "x__mutmut_helper", "_mutmut_helper"),
        ("mylib.calc.x_run__mutmut_check__mutmut_2", "mylib.calc.x_run__mutmut_check", "run__mutmut_check"),
        # the marker starts in the name of the function and ends in what mutmut appends
        ("mylib.calc.x__mutmut__mutmut_1", "mylib.calc.x__mutmut", "_mutmut"),
    ],
)
def test_function_of_a_mutant_is_cut_at_the_last_marker(mutant_name, function_key, function_name):
    assert mangled_name_from_mutant_name(mutant_name) == function_key
    assert orig_function_and_class_names_from_key(mutant_name) == (function_name, None)


def test_diff_of_mutant_in_function_whose_name_starts_with_mutmut():
    source = "def _mutmut_helper(a):\n    return a + 1\n"
    mutated_file = mutate_file_contents("calc.py", source)
    assert mutated_file.mutant_names == ["x__mutmut_helper__mutmut_1", "x__mutmut_helper__mutmut_2"]

    diff = get_diff_for_mutant("calc.x__mutmut_helper__mutmut_1", source=mutated_file.code, path="calc.py")

    assert "-    return a + 1" in diff
    assert "+    return a - 1" in diff
