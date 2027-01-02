import ast
import codecs
import dataclasses
import hashlib
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch

import libcst as cst
import pytest

import mutmut
from mutmut.__main__ import CatchOutput
from mutmut.__main__ import _apply_config_change_invalidation
from mutmut.__main__ import _changed_dependency_files
from mutmut.__main__ import _changed_hashed_files
from mutmut.__main__ import _changed_test_files
from mutmut.__main__ import _cleanup_stale_stats
from mutmut.__main__ import _forget_tests_in_changed_files
from mutmut.__main__ import _invalidate_stale_dependency_edges
from mutmut.__main__ import _refresh_change_detection_baseline
from mutmut.__main__ import _refresh_test_file_baseline
from mutmut.__main__ import _register_mutant_result
from mutmut.__main__ import _report_watched_file_changes
from mutmut.__main__ import _reset_mutant_results
from mutmut.__main__ import _reset_results_for_function_changes
from mutmut.__main__ import _reset_results_for_test_changes
from mutmut.__main__ import compute_test_file_hashes
from mutmut.__main__ import compute_watched_file_hashes
from mutmut.__main__ import git_changed_non_py_files
from mutmut.__main__ import git_head
from mutmut.__main__ import git_tracked_non_py_files
from mutmut.__main__ import run_forced_fail_test
from mutmut.configuration import Config
from mutmut.configuration import ForkServerWarmup
from mutmut.configuration import ProcessIsolation
from mutmut.core import MutmutProgrammaticFailException
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.data import SourceSpan
from mutmut.mutation.diff_apply import apply_mutant
from mutmut.mutation.diff_apply import get_diff_for_mutant
from mutmut.mutation.file_mutation import compute_function_hashes
from mutmut.mutation.file_mutation import create_mutations
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.mutation.trampoline import get_mutant_under_test
from mutmut.mutation.trampoline_templates import CLASS_NAME_SEPARATOR
from mutmut.mutation.trampoline_templates import mangle_function_name
from mutmut.state import reset_state
from mutmut.state import state
from mutmut.stats import record_trampoline_hit
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import mangled_name_from_mutant_name
from mutmut.utils.format_utils import orig_function_and_class_names_from_key
from mutmut.workers.isolation import MutantResult


def mutants_for_source(
    source: str,
    covered_lines: set[int] | None = None,
    coverage_excluded_lines: set[int] | None = None,
) -> list[str]:
    module, mutated_nodes, _, _ = create_mutations("test.py", source, covered_lines, coverage_excluded_lines)
    mutants: list[str] = [module.deep_replace(m.original_node, m.mutated_node).code for m in mutated_nodes]  # type: ignore

    return mutants


def mutated_module(source: str) -> str:
    return mutate_file_contents("", source).code


@pytest.mark.parametrize(
    "original, expected",
    [
        (
            "foo(a, *args, **kwargs)",
            [
                "foo(*args, **kwargs)",
                "foo(None, *args, **kwargs)",
                "foo(a, **kwargs)",
                "foo(a, *args, )",
            ],
        ),
        # ('break', 'continue'),  # probably a bad idea. Can introduce infinite loops.
        ("break", "return"),
        ("continue", "break"),
        ("a.lower()", "a.upper()"),
        ("a.upper()", "a.lower()"),
        ("a.b.lower()", "a.b.upper()"),
        ("a.b.upper()", "a.b.lower()"),
        ('a.lstrip("!")', ['a.rstrip("!")', 'a.lstrip("XX!XX")', "a.lstrip(None)"]),
        ('a.rstrip("!")', ['a.lstrip("!")', 'a.rstrip("XX!XX")', "a.rstrip(None)"]),
        ('a.find("!")', ['a.rfind("!")', 'a.find("XX!XX")', "a.find(None)"]),
        ('a.rfind("!")', ['a.find("!")', 'a.rfind("XX!XX")', "a.rfind(None)"]),
        (
            'a.ljust(10, "+")',
            [
                'a.ljust("+")',
                'a.ljust(10, "XX+XX")',
                "a.ljust(10, )",
                "a.ljust(10, None)",
                'a.ljust(11, "+")',
                'a.ljust(None, "+")',
                'a.rjust(10, "+")',
            ],
        ),
        (
            'a.rjust(10, "+")',
            [
                'a.ljust(10, "+")',
                'a.rjust("+")',
                'a.rjust(10, "XX+XX")',
                "a.rjust(10, )",
                "a.rjust(10, None)",
                'a.rjust(11, "+")',
                'a.rjust(None, "+")',
            ],
        ),
        ('a.index("+")', ['a.rindex("+")', 'a.index("XX+XX")', "a.index(None)"]),
        ('a.rindex("+")', ['a.index("+")', 'a.rindex("XX+XX")', "a.rindex(None)"]),
        ("a.split()", []),
        ("a.rsplit()", []),
        ('a.split(" ")', ['a.split("XX XX")', "a.split(None)"]),
        ('a.rsplit(" ")', ['a.rsplit("XX XX")', "a.rsplit(None)"]),
        ('a.split(sep="")', ['a.split(sep="XXXX")', "a.split(sep=None)"]),
        ('a.rsplit(sep="")', ['a.rsplit(sep="XXXX")', "a.rsplit(sep=None)"]),
        (
            "a.split(maxsplit=-1)",
            ["a.rsplit(maxsplit=-1)", "a.split(maxsplit=+1)", "a.split(maxsplit=-2)", "a.split(maxsplit=None)"],
        ),
        (
            "a.rsplit(maxsplit=-1)",
            ["a.split(maxsplit=-1)", "a.rsplit(maxsplit=+1)", "a.rsplit(maxsplit=-2)", "a.rsplit(maxsplit=None)"],
        ),
        (
            'a.split(" ", maxsplit=-1)',
            [
                'a.split(" ", )',
                'a.split(" ", maxsplit=+1)',
                'a.split(" ", maxsplit=-2)',
                'a.split(" ", maxsplit=None)',
                'a.split("XX XX", maxsplit=-1)',
                "a.split(None, maxsplit=-1)",
                "a.split(maxsplit=-1)",
                'a.rsplit(" ", maxsplit=-1)',
            ],
        ),
        (
            'a.rsplit(" ", maxsplit=-1)',
            [
                'a.rsplit(" ", )',
                'a.rsplit(" ", maxsplit=+1)',
                'a.rsplit(" ", maxsplit=-2)',
                'a.rsplit(" ", maxsplit=None)',
                'a.rsplit("XX XX", maxsplit=-1)',
                "a.rsplit(None, maxsplit=-1)",
                "a.rsplit(maxsplit=-1)",
                'a.split(" ", maxsplit=-1)',
            ],
        ),
        ("a.split(maxsplit=1)", ["a.split(maxsplit=2)", "a.split(maxsplit=None)", "a.rsplit(maxsplit=1)"]),
        ("a.rsplit(maxsplit=1)", ["a.rsplit(maxsplit=2)", "a.rsplit(maxsplit=None)", "a.split(maxsplit=1)"]),
        (
            'a.split(" ", 1)',
            [
                'a.rsplit(" ", 1)',
                'a.split(" ", )',
                'a.split(" ", 2)',
                'a.split(" ", None)',
                'a.split("XX XX", 1)',
                "a.split(1)",
                "a.split(None, 1)",
            ],
        ),
        (
            'a.rsplit(" ", 1)',
            [
                'a.rsplit(" ", )',
                'a.rsplit(" ", 2)',
                'a.rsplit(" ", None)',
                'a.rsplit("XX XX", 1)',
                "a.rsplit(1)",
                "a.rsplit(None, 1)",
                'a.split(" ", 1)',
            ],
        ),
        (
            'a.split(" ", maxsplit=1)',
            [
                'a.rsplit(" ", maxsplit=1)',
                'a.split(" ", )',
                'a.split(" ", maxsplit=2)',
                'a.split(" ", maxsplit=None)',
                'a.split("XX XX", maxsplit=1)',
                "a.split(None, maxsplit=1)",
                "a.split(maxsplit=1)",
            ],
        ),
        (
            'a.rsplit(" ", maxsplit=1)',
            [
                'a.rsplit(" ", )',
                'a.rsplit(" ", maxsplit=2)',
                'a.rsplit(" ", maxsplit=None)',
                'a.rsplit("XX XX", maxsplit=1)',
                "a.rsplit(None, maxsplit=1)",
                "a.rsplit(maxsplit=1)",
                'a.split(" ", maxsplit=1)',
            ],
        ),
        ('a.removeprefix("+")', ['a.removesuffix("+")', 'a.removeprefix("XX+XX")', "a.removeprefix(None)"]),
        ('a.removesuffix("+")', ['a.removeprefix("+")', 'a.removesuffix("XX+XX")', "a.removesuffix(None)"]),
        ('a.partition("++")', ['a.rpartition("++")', 'a.partition("XX++XX")', "a.partition(None)"]),
        ('a.rpartition("++")', ['a.partition("++")', 'a.rpartition("XX++XX")', "a.rpartition(None)"]),
        ("a(b)", "a(None)"),
        ("dict(a=None)", ["dict(aXX=None)"]),
        ("dict(a=b)", ["dict(aXX=b)", "dict(a=None)"]),
        (
            "lambda **kwargs: Variable.integer(**setdefaults(kwargs, dict(show=False)))",
            [
                "lambda **kwargs: Variable.integer(**setdefaults(kwargs, dict(show=True)))",
                "lambda **kwargs: Variable.integer(**setdefaults(kwargs, dict(show=None)))",
                "lambda **kwargs: Variable.integer(**setdefaults(kwargs, dict(showXX=False)))",
                "lambda **kwargs: Variable.integer(**setdefaults(None, dict(show=False)))",
                "lambda **kwargs: Variable.integer(**setdefaults(kwargs, None))",
                "lambda **kwargs: Variable.integer(**setdefaults(kwargs, ))",
                "lambda **kwargs: Variable.integer(**setdefaults(dict(show=False)))",
                # TODO: this mutant would exist if we also mutate single-arg arglists (see implementation)
                # 'lambda **kwargs: Variable.integer()',
                "lambda **kwargs: None",
            ],
        ),
        ("x: list[A | None]", []),
        ("a: Optional[int] = None", 'a: Optional[int] = ""'),
        ("a: int = 1", ["a: int = 2", "a: int = None"]),
        ('a: str = "FoO"', ['a: str = "XXFoOXX"', 'a: str = "foo"', 'a: str = "FOO"', "a: str = None"]),
        (r'a: str = "Fo\t"', [r'a: str = "XXFo\tXX"', r'a: str = "FO\t"', r'a: str = "fo\t"', "a: str = None"]),
        (
            r'a: str = "Fo\N{ghost} \U11223344"',
            [
                r'a: str = "XXFo\N{ghost} \U11223344XX"',
                r'a: str = "FO\N{ghost} \U11223344"',
                r'a: str = "fo\N{ghost} \U11223344"',
                "a: str = None",
            ],
        ),
        # Escape sequences with hex digits should not produce equivalent case-flip mutants
        (r'"\u00a0"', [r'"XX\u00a0XX"']),
        (r'"\U0001f600"', [r'"XX\U0001f600XX"']),
        (r'"\x7f"', [r'"XX\x7fXX"']),
        (r'"\N{GREEK CAPITAL LETTER DELTA}"', [r'"XX\N{GREEK CAPITAL LETTER DELTA}XX"']),
        (r'"Hello\u00a0World"', [r'"XXHello\u00a0WorldXX"', r'"hello\u00a0world"', r'"HELLO\u00a0WORLD"']),
        # Raw strings: escapes are literal, so case changes are NOT equivalent
        (r'r"\u00a0"', [r'r"XX\u00a0XX"', r'r"\u00A0"']),
        ("lambda: 0", ["lambda: 1", "lambda: None"]),
        ("1 in (1, 2)", ["2 in (1, 2)", "1 not in (1, 2)", "1 in (2, 2)", "1 in (1, 3)"]),
        ("1+1", ["2+1", "1 - 1", "1+2"]),
        ("1", "2"),
        ("1-1", ["2-1", "1 + 1", "1-2"]),
        ("1*1", ["2*1", "1 / 1", "1*2"]),
        ("1/1", ["2/1", "1 * 1", "1/2"]),
        ("1//1", ["2//1", "1 / 1", "1//2"]),
        ("1%1", ["2%1", "1 / 1", "1%2"]),
        ("1<<1", ["2<<1", "1 >> 1", "1<<2"]),
        ("1>>1", ["2>>1", "1 << 1", "1>>2"]),
        ("a&b", ["a | b"]),
        ("a|b", ["a & b"]),
        ("a^b", ["a & b"]),
        ("a**b", ["a * b"]),
        ("~a", ["a"]),
        # ('1.0', '1.0000000000000002'),  # using numpy features
        ("1.0", "2.0"),
        ("0.1", "1.1"),
        ("1e-3", "1.001"),
        ("True", "False"),
        ("False", "True"),
        ('"FoO"', ['"XXFoOXX"', '"foo"', '"FOO"']),
        ("'FoO'", ["'XXFoOXX'", "'foo'", "'FOO'"]),
        ("u'FoO'", ["u'XXFoOXX'", "u'foo'", "u'FOO'"]),
        ("10", "11"),
        ("10.", "11.0"),
        ("0o10", "9"),
        ("0x10", "17"),
        ("0b10", "3"),
        ("1<2", ["2<2", "1 <= 2", "1<3"]),
        ("(1, 2)", ["(2, 2)", "(1, 3)"]),
        (
            "1 not in (1, 2)",
            ["2 not in (1, 2)", "1 in (1, 2)", "1 not in (2, 2)", "1 not in (1, 3)"],
        ),  # two spaces here because "not in" is two words
        ("foo is foo", "foo is not foo"),
        ("foo is not foo", "foo is foo"),
        ("a or b", "a and b"),
        ("a and b", "a or b"),
        ("not a", "a"),
        ("a < b", ["a <= b"]),
        ("a <= b", ["a < b"]),
        ("a > b", ["a >= b"]),
        ("a >= b", ["a > b"]),
        ("a == b", ["a != b"]),
        ("a != b", ["a == b"]),
        ("a = b", "a = None"),
        ("a = b = c = x", "a = b = c = None"),
        # subscript
        ("a[None]", []),
        ("a[b]", []),
        ("s[0]", ["s[1]"]),
        ("s[0] = a", ["s[1] = a", "s[0] = None"]),
        ("s[1:]", ["s[2:]"]),
        ("s[1:2]", ["s[2:2]", "s[1:3]"]),
        ("1j", "2j"),
        ("1.0j", "2j"),
        ("0o1", "2"),
        ("1.0e10", "20000000000.0"),
        # one is not a visible step for these, so adding it would make a mutant
        # identical to the original, which no test can kill (#238)
        ("1e16", "2e+16"),
        ("1.1e-16", "2.2e-16"),
        ("1e16j", "2e+16j"),
        # too large for a float, so they evaluate to inf, which has no literal form
        ("1e999", []),
        ("1e999j", []),
        ("a = 1e999", "a = None"),
        ("1.5e400 + 2", ["1.5e400 - 2", "1.5e400 + 3"]),
        ("a = {x for x in y}", "a = None"),
        ("x+=1", ["x = 1", "x -= 1", "x+=2"]),
        ("x-=1", ["x = 1", "x += 1", "x-=2"]),
        ("x*=1", ["x = 1", "x /= 1", "x*=2"]),
        ("x/=1", ["x = 1", "x *= 1", "x/=2"]),
        ("x//=1", ["x = 1", "x /= 1", "x//=2"]),
        ("x%=1", ["x = 1", "x /= 1", "x%=2"]),
        ("x<<=1", ["x = 1", "x >>= 1", "x<<=2"]),
        ("x>>=1", ["x = 1", "x <<= 1", "x>>=2"]),
        ("x&=1", ["x = 1", "x |= 1", "x&=2"]),
        ("x|=1", ["x = 1", "x &= 1", "x|=2"]),
        ("x^=1", ["x = 1", "x &= 1", "x^=2"]),
        ("x**=1", ["x = 1", "x *= 1", "x**=2"]),
        ("def foo(s: Int = 1): pass", "def foo(s: Int = 2): pass"),
        # mutating default args with function calls could cause Exceptions at import time
        ('def foo(a = A("abc")): pass', []),
        ("a = None", 'a = ""'),
        ("lambda **kwargs: None", "lambda **kwargs: 0"),
        ("lambda: None", "lambda: 0"),
        ("def foo(s: str): pass", []),
        ("def foo(a, *, b): pass", []),
        ("a(None)", []),
        ("'''foo'''", []),  # don't mutate things we assume to be docstrings
        ("r'''foo'''", []),  # don't mutate things we assume to be docstrings
        ('"""foo"""', []),  # don't mutate things we assume to be docstrings
        ("(x for x in [])", []),  # don't mutate 'in' in generators
        ("from foo import *", []),
        ("from .foo import *", []),
        ("import foo", []),
        ("import foo as bar", []),
        ("foo.bar", []),
        ("for x in y: pass", []),
        ("def foo(a, *args, **kwargs): pass", []),
        ("isinstance(a, b)", []),
        ("len(a)", []),
        ("deepcopy(obj)", ["copy(obj)", "deepcopy(None)"]),
    ],
)
def test_basic_mutations(original, expected):
    if isinstance(expected, str):
        expected = [expected]

    mutants = mutants_for_source(original)

    assert sorted(mutants) == sorted(expected)


def test_disable_specific_mutation_type(patch_config):
    patch_config("disable_mutation_types", ["string.lower"])

    assert sorted(mutants_for_source('"FoO"')) == ['"FOO"', '"XXFoOXX"']


def test_disable_mutation_type_group(patch_config):
    patch_config("disable_mutation_types", ["string"])

    assert mutants_for_source('"FoO"') == []
    assert mutants_for_source("value.lower()") == []


def test_disable_unrelated_mutation_type(patch_config):
    patch_config("disable_mutation_types", ["number"])

    assert sorted(mutants_for_source('"FoO"')) == ['"FOO"', '"XXFoOXX"', '"foo"']


def test_do_not_mutate_annotations():
    source = """
def foo() -> int:
    bar: Optional[int]
    return
    """.strip()

    mutants = mutants_for_source(source)
    for m in mutants:
        print(m)  # pragma: no cover

    assert not mutants


def test_do_not_mutate_specific_functions():
    source = """
class A:
    def __new__():
        return 1 + 2

    def __getattribute__():
        return 1 + 2

    def __setattr__():
        return 1 + 2
    """.strip()

    mutants = mutants_for_source(source)
    for m in mutants:
        print(m)  # pragma: no cover

    assert not mutants


def test_match_case():
    source = """
match x:
    case Point(x=1): return 1
    case _: return 2""".strip()

    mutants = mutants_for_source(source)

    expected = [
        """match x:\n    case Point(x=1): return 1""",
        """match x:\n    case _: return 2""",
        """match x:\n    case Point(x=2): return 1\n    case _: return 2""",
        """match x:\n    case Point(x=1): return 2\n    case _: return 2""",
        """match x:\n    case Point(x=1): return 1\n    case _: return 3""",
    ]

    assert sorted(mutants) == sorted(expected)


def test_mach_case_does_not_mutate_bitor():
    source = """
def concat():
    match x:
        case A() | B():
            pass
"""

    mutants = mutants_for_source(source)

    assert sorted(mutants) == []


@pytest.mark.parametrize("other_key", ["aXX", "ａXX"])
def test_dict_keyword_mutation_does_not_duplicate_a_keyword(other_key):
    source = f"def foo():\n    return dict(a=1, {other_key}=2)\n"
    mutants = mutants_for_source(source)

    for mutant in mutants:
        compile(mutant, "<mutant>", "exec")
    assert source.replace(f"{other_key}=2", f"{other_key}XX=2") in mutants


def test_match_case_does_not_flip_unary_sign():
    # Flipping `-` to `+` inside a match-case pattern produces `case +2`,
    # which is a syntax error (see #583).
    source = """
match x:
    case -2:
        y = 1
    case _:
        y = 2""".strip()

    mutants = mutants_for_source(source)

    assert not any("case +2" in mutant for mutant in mutants)
    # Every generated mutant must still be valid syntax.
    for mutant in mutants:
        compile(mutant, "<mutant>", "exec")
    # Other mutants (case drop, number bump, body changes) are unaffected.
    assert any("case -3" in mutant for mutant in mutants)


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("0: a, 1: b", ["0: a, 2: b"]),
        ("-1: a, -2: b", ["-1: a, -3: b"]),
        ("'id': a, 'ID': b", ["'XXidXX': a, 'ID': b", "'id': a, 'XXIDXX': b"]),
        ("True: a, False: b", []),
        ("0: a, 2: b", ["1: a, 2: b", "0: a, 3: b"]),
    ],
)
def test_match_case_does_not_duplicate_a_mapping_key(keys, expected):
    # `ast.parse` accepts these, only compiling the module finds the error.
    source = f"""
match x:
    case {{{keys}}}:
        pass""".strip()

    mutants = mutants_for_source(source)

    for mutant in mutants:
        compile(mutant, "<mutant>", "exec")
    assert mutants == [source.replace(keys, mutated_keys) for mutated_keys in expected]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            """
def foo():
    try:
        bar()
    except* ValueError as group:
        for error in group.exceptions:
            if error.args:
                break
            continue
""",
            marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="except* needs Python 3.11"),
            id="except*",
        ),
        pytest.param(
            """
def foo():
    class Bar:
        for x in range(3):
            if x:
                break
            continue
""",
            id="class body",
        ),
    ],
)
def test_break_does_not_become_return_where_return_is_a_syntax_error(source):
    # `ast.parse` accepts these, only compiling the module finds the error.
    mutated_code = mutated_module(source)

    compile(mutated_code, "<mutated>", "exec")
    assert "return" not in mutated_code
    # `continue` still becomes `break`
    assert mutated_code.count("continue") < mutated_code.count("break")


@pytest.mark.skipif(sys.version_info < (3, 11), reason="except* needs Python 3.11")
def test_break_becomes_return_in_a_function_inside_except_star():
    source = """
def foo():
    try:
        bar()
    except* ValueError:
        def baz():
            while True:
                break
"""

    mutated_code = mutated_module(source)

    compile(mutated_code, "<mutated>", "exec")
    assert "return" in mutated_code


def test_basic_class():
    source = """
class Foo:
    def member(self):
        return 1
    """.strip()

    mutated_code = mutated_module(source)

    expected = """
    def xǁFooǁmember__mutmut_orig(self):
        return 1
    def xǁFooǁmember__mutmut_1(self):
        return 2"""

    assert expected in mutated_code


def test_nested_class():
    source = """
class Foo:
    class Bar:
        def member(self):
            return 1
    """.strip()

    mutated_code = mutated_module(source)

    expected = """
        def xǁFooǁBarǁmember__mutmut_orig(self):
            return 1
        def xǁFooǁBarǁmember__mutmut_1(self):
            return 2"""

    assert expected in mutated_code
    assert "_mutmut_get_class_attribute(Foo.Bar, 'xǁFooǁBarǁmember__mutmut_1')" in mutated_code


def test_function_with_annotation():
    source = "def capitalize(s : str):\n    return s[0].title() + s[1:] if s else s\n".strip()

    mutated_code = mutated_module(source)
    print(mutated_code)

    expected_defs = [
        # The ternary's condition is mutated first; `operator_if_exp` yields
        # these two and shifts the arithmetic/index mutants down by two.
        "def x_capitalize__mutmut_1(s : str):\n    return s[0].title() + s[1:] if (s) and False else s",
        "def x_capitalize__mutmut_2(s : str):\n    return s[0].title() + s[1:] if (s) or True else s",
        "def x_capitalize__mutmut_3(s : str):\n    return s[0].title() - s[1:] if s else s",
        "def x_capitalize__mutmut_4(s : str):\n    return s[1].title() + s[1:] if s else s",
        "def x_capitalize__mutmut_5(s : str):\n    return s[0].title() + s[2:] if s else s",
    ]

    for expected in expected_defs:
        print(expected)
        assert expected in mutated_code


def test_pragma_no_mutate():
    source = """def foo():\n    return 1+1  # pragma: no mutate\n""".strip()
    mutants = mutants_for_source(source)
    assert not mutants


def test_pragma_no_mutate_and_no_cover():
    source = """def foo():\n    return 1+1  # pragma: no cover, no mutate\n""".strip()
    mutants = mutants_for_source(source)
    assert not mutants


def test_pragma_no_mutate_on_function_definition():
    source = """
def foo(): # pragma: no mutate
    return 1+1"""
    mutants = mutants_for_source(source)
    assert mutants


def test_pragma_no_mutate_block_class():
    """Test that pragma: no mutate block skips entire class from mutation."""
    source = """
class Foo:  # pragma: no mutate block
    def method(self):
        return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "xǁFooǁmethod__mutmut" not in mutated_code
    assert "def method(self):" in mutated_code
    assert "return 1 + 1" in mutated_code


def test_pragma_no_mutate_block_class_with_colon():
    """Test that pragma: no mutate: block also works (alternative syntax)."""
    source = """
class Bar:  # pragma: no mutate: block
    def method(self):
        return 2 + 2
""".strip()
    mutated_code = mutated_module(source)
    assert "xǁBarǁmethod__mutmut" not in mutated_code
    assert "def method(self):" in mutated_code


def test_pragma_no_mutate_block_does_not_affect_other_classes():
    """Test that pragma: no mutate block only affects the annotated class."""
    source = """
class Skipped:  # pragma: no mutate block
    def method(self):
        return 1

class Mutated:
    def method(self):
        return 1
""".strip()
    mutated_code = mutated_module(source)
    assert "xǁSkippedǁmethod__mutmut" not in mutated_code
    assert "xǁMutatedǁmethod__mutmut_orig" in mutated_code


def test_pragma_no_mutate_vs_no_mutate_block_class():
    """Test that regular pragma: no mutate does NOT skip entire class (only that line)."""
    source = """
class Foo:  # pragma: no mutate
    def method(self):
        return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "xǁFooǁmethod__mutmut" in mutated_code


def test_pragma_no_mutate_block_enum():
    """Test the enum use case - block pragma prevents trampoline attribute injection."""
    source = """
from enum import Enum

class Color(Enum):  # pragma: no mutate block
    RED = 1
    GREEN = 2

    def describe(self):
        return self.name.lower()
""".strip()
    mutated_code = mutated_module(source)
    assert "__mutmut_mutants" not in mutated_code
    assert "xǁColorǁdescribe__mutmut" not in mutated_code
    assert "class Color(Enum):" in mutated_code
    assert "RED = 1" in mutated_code


def test_pragma_no_mutate_block_function():
    """Test that pragma: no mutate block skips entire function from mutation."""
    source = """
def foo():  # pragma: no mutate block
    return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "x_foo__mutmut" not in mutated_code
    assert "__mutmut_mutants" not in mutated_code
    assert "def foo():" in mutated_code
    assert "return 1 + 1" in mutated_code


def test_pragma_no_mutate_block_function_with_colon():
    """Test that pragma: no mutate: block also works for functions."""
    source = """
def bar():  # pragma: no mutate: block
    return 2 + 2
""".strip()
    mutated_code = mutated_module(source)
    assert "x_bar__mutmut" not in mutated_code
    assert "def bar():" in mutated_code


def test_pragma_no_mutate_block_does_not_affect_other_functions():
    """Test that pragma: no mutate block only affects the annotated function."""
    source = """
def skipped():  # pragma: no mutate block
    return 1

def mutated():
    return 1
""".strip()
    mutated_code = mutated_module(source)
    assert "x_skipped__mutmut" not in mutated_code
    assert "x_mutated__mutmut_orig" in mutated_code


def test_pragma_no_mutate_vs_no_mutate_block_function():
    """Test that regular pragma: no mutate does NOT skip entire function."""
    source = """
def foo():  # pragma: no mutate
    return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "x_foo__mutmut" in mutated_code


def test_pragma_no_mutate_block_standalone_body_only():
    """Standalone block pragma inside a function body suppresses the body
    but leaves the def line (including default args) mutable."""
    source = """
def buzz(val=1):
    # pragma: no mutate block
    return val + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "x_buzz__mutmut_orig" in mutated_code
    assert "return val + 1" in mutated_code


def test_pragma_no_mutate_inside_multiline_call():
    """A pragma on one line of a multi-line call suppresses that line only;
    the other arguments are still mutated."""
    source = """
def foo(a, b):
    return max(
        a + 1,  # pragma: no mutate
        b - 1,
    )
""".strip()
    mutated_code = mutated_module(source)
    assert "a - 1" not in mutated_code
    assert "a + 2" not in mutated_code
    assert "b + 1" in mutated_code
    assert "b - 2" in mutated_code


def test_pragma_no_mutate_inside_multiline_dict():
    source = """
def foo(a):
    return {
        "x": a * 2,  # pragma: no mutate
        "y": a * 3,
    }
""".strip()
    mutated_code = mutated_module(source)
    assert "a / 2" not in mutated_code
    assert "a * 3,  # pragma" not in mutated_code
    assert "a / 3" in mutated_code


def test_pragma_no_mutate_on_closing_line_of_multiline_call():
    """A pragma after the closing bracket suppresses the last line of the call;
    the earlier arguments are still mutated."""
    source = """
def foo(a, b):
    return max(
        a + 1,
        b * 2)  # pragma: no mutate
""".strip()
    mutated_code = mutated_module(source)
    assert "b / 2" not in mutated_code
    assert "b * 3" not in mutated_code
    assert "a - 1" in mutated_code
    assert "a + 2" in mutated_code


def test_pragma_no_mutate_on_match_case_guard():
    """A pragma on a `case ... if guard:` line suppresses mutation of the
    guard expression, e.g. `n > 0` becoming `n >= 0`."""
    source = """
def classify(x):
    match x:
        case 1:
            return 10
        case n if n > 0:  # pragma: no mutate
            return 20
        case _:
            return 30
""".strip()
    mutated_code = mutated_module(source)
    assert "x_classify__mutmut_orig" in mutated_code
    assert "n >= 0" not in mutated_code
    assert "n > 1" not in mutated_code


def test_pragma_no_mutate_on_match_case_single_line():
    source = """
def classify(x):
    match x:
        case 1: return 10  # pragma: no mutate
        case _: return 30
""".strip()
    mutated_code = mutated_module(source)
    assert "x_classify__mutmut_orig" in mutated_code
    assert "return 11" not in mutated_code
    # the untouched case is still mutated
    assert "return 31" in mutated_code


def test_pragma_no_mutate_block_on_match_case():
    """A block pragma on a `case` header suppresses mutation of that case's
    whole body, leaving sibling cases mutable."""
    source = """
def classify(x):
    match x:
        case n if n > 0:  # pragma: no mutate block
            return n + 1
        case _:
            return 0
""".strip()
    mutated_code = mutated_module(source)
    assert "x_classify__mutmut_orig" in mutated_code
    assert "n >= 0" not in mutated_code
    assert "n + 2" not in mutated_code
    # the untouched case is still mutated
    assert "return 1" in mutated_code


def test_pragma_no_mutate_block_on_match_does_not_affect_other_functions():
    source = """
def skipped(x):
    match x:  # pragma: no mutate block
        case n if n > 0:
            return n + 1
        case _:
            return 0

def mutated(x):
    match x:
        case n if n > 0:
            return n + 1
        case _:
            return 0
""".strip()
    mutated_code = mutated_module(source)
    assert "x_skipped__mutmut" not in mutated_code
    assert "x_mutated__mutmut_orig" in mutated_code


def test_pragma_no_mutate_block_inline_if_allows_elif():
    """Inline block pragma on an if-statement suppresses only that branch;
    the elif/else branches remain mutable because they exit the if scope."""
    source = """
def top_level(a, b):
    if a > b:  # pragma: no mutate block
        return a
    elif b > a:
        return b
    return a + b
""".strip()
    mutated_code = mutated_module(source)
    assert "x_top_level__mutmut_orig" in mutated_code
    # elif condition IS mutated (b > a -> b >= a)
    assert "b >= a" in mutated_code
    # if condition is NOT mutated (suppressed by inline block pragma)
    assert "a >= b" not in mutated_code


def test_pragma_no_mutate_start_end_function():
    """Test that start/end markers suppress all mutations within a function."""
    source = """
# pragma: no mutate start
def foo():
    return 1 + 1
# pragma: no mutate end
""".strip()
    mutated_code = mutated_module(source)
    assert "x_foo__mutmut" not in mutated_code
    assert "__mutmut_mutants" not in mutated_code
    assert "def foo():" in mutated_code
    assert "return 1 + 1" in mutated_code


def test_pragma_no_mutate_start_end_does_not_affect_outside():
    """Test that code outside start/end markers is still mutated."""
    source = """
# pragma: no mutate start
def skipped():
    return 1 + 1
# pragma: no mutate end

def mutated():
    return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "x_skipped__mutmut" not in mutated_code
    assert "x_mutated__mutmut_orig" in mutated_code


def test_pragma_no_mutate_start_end_class_method():
    """Test that start/end inside a class suppresses only the wrapped method."""
    source = """
class Foo:
    # pragma: no mutate start
    def skipped(self):
        return 1 + 1
    # pragma: no mutate end

    def mutated(self):
        return 1 + 1
""".strip()
    mutated_code = mutated_module(source)
    assert "xǁFooǁskipped__mutmut" not in mutated_code
    assert "xǁFooǁmutated__mutmut_orig" in mutated_code


def test_pragma_no_mutate_start_end_partial_function():
    """Test that start/end around part of a function suppresses only those lines."""
    source = """
def foo():
    x = 1 + 1
    # pragma: no mutate start
    y = 2 + 2
    # pragma: no mutate end
    z = 3 + 3
""".strip()
    mutated_code = mutated_module(source)
    assert "x_foo__mutmut_orig" in mutated_code
    assert "1 + 1" not in mutated_code or "x_foo__mutmut" in mutated_code
    assert "3 + 3" not in mutated_code or "x_foo__mutmut" in mutated_code


def test_mutate_only_covered_lines_none():
    source = """def foo():\n    return 1+1\n""".strip()
    mutants = mutants_for_source(source, covered_lines=set())
    assert not mutants


def test_mutate_only_covered_lines_all():
    source = """def foo():\n    return 1+1\n""".strip()
    mutants_expected = mutants_for_source(source)
    mutants = mutants_for_source(source, covered_lines=set([1, 2]))
    assert mutants
    assert mutants == mutants_expected


def test_coverage_excluded_lines_are_not_mutated():
    source = """def foo():\n    return 1+1\n""".strip()
    assert mutants_for_source(source, coverage_excluded_lines=set([2])) == []


def test_coverage_excluded_lines_do_not_affect_other_lines():
    source = "def foo():\n    return 1 + 1\ndef bar():\n    return 2 + 2"

    module, mutations, _, ignored_functions = create_mutations("test.py", source, None, set([1, 2]))

    mutants = [module.deep_replace(m.original_node, m.mutated_node).code for m in mutations]  # type: ignore
    assert ignored_functions == {"foo"}
    assert all("2 + 2" not in mutant for mutant in mutants)
    assert all("1 + 1" in mutant for mutant in mutants)


def test_coverage_excluded_lines_cover_whole_multiline_statement():
    # coverage.py reports only the *first* line of an excluded statement, so line 2 alone
    # stands for the whole assignment and has to be expanded to reach the operands on the
    # continuation lines.
    source = "def foo(a, b):\n    result = (\n        a\n        + b\n    )\n    return result"

    assert any("a - b" in mutant for mutant in mutants_for_source(source))
    assert mutants_for_source(source, coverage_excluded_lines=set([2])) == []


def test_coverage_excluded_lines_do_not_swallow_the_following_statement():
    # The `if` body and the statement after it start on adjacent lines, and the enclosing
    # indented block starts on the same line as the `if`. Expanding the exclusion must
    # follow the excluded statement only, not its container.
    source = "def foo(flag):\n    if flag:\n        return 1 + 1\n    return 2 + 2"

    mutants = mutants_for_source(source, coverage_excluded_lines=set([2, 3]))

    assert mutants
    assert all("1 + 1" in mutant for mutant in mutants)
    assert any("2 - 2" in mutant for mutant in mutants)


def test_coverage_excluded_class_is_not_mutated():
    source = "class C:\n    def m(self):\n        return 1 + 1"

    _, mutations, ignored_classes, _ = create_mutations("test.py", source, None, set([1, 2, 3]))

    assert ignored_classes == {"C"}
    assert mutations == []


def test_coverage_excluded_case_is_not_dropped_from_match():
    # Dropping a case is a mutation of the enclosing `match`, so the excluded lines of
    # the case itself are never looked at unless the removal is checked separately.
    source = 'def foo(tok):\n    match tok:\n        case 1:\n            return 10\n        case _:\n            raise Exception("nope")'

    mutants = mutants_for_source(source, coverage_excluded_lines=set([5, 6]))

    match_drops = [mutant for mutant in mutants if "match tok:" in mutant]
    assert match_drops
    assert all("case _:" in mutant for mutant in match_drops)


def test_coverage_excluded_argument_is_not_removed_from_call():
    source = "def foo(a, b):\n    return g(\n        a,\n        b,\n    )"

    mutants = mutants_for_source(source, coverage_excluded_lines=set([3]))

    assert mutants
    assert all("a," in mutant for mutant in mutants)


def test_coverage_excluded_case_keeps_the_other_cases_droppable():
    source = 'def foo(tok):\n    match tok:\n        case 1:\n            return 10\n        case 2:\n            return 20\n        case _:\n            raise Exception("nope")'

    def match_drops(coverage_excluded_lines):
        _, mutations, _, _ = create_mutations("test.py", source, None, coverage_excluded_lines)
        return [m for m in mutations if isinstance(m.original_node, cst.Match)]

    # one drop per case, minus the excluded one: the match is still worth mutating
    assert len(match_drops(None)) == 3
    assert len(match_drops(set([7, 8]))) == 2


def test_coverage_excluded_first_line_does_not_skip_whole_module():
    # The module node starts on line 1 just like a statement excluded there does, and it
    # spans the whole file, so it must not be expanded along with the statement.
    source = "import os\ndef foo():\n    return 1 + 1"

    assert mutants_for_source(source, coverage_excluded_lines=set([1]))


def test_mutate_dict():
    source = "dict(a=b, c=d)"

    mutants = mutants_for_source(source)

    expected = [
        "dict(a=None, c=d)",
        "dict(aXX=b, c=d)",
        "dict(a=b, c=None)",
        "dict(a=b, cXX=d)",
        "dict(c=d)",
        "dict(a=b, )",
    ]

    assert sorted(mutants) == sorted(expected)


def test_syntax_error():
    with pytest.raises(cst.ParserSyntaxError):
        mutate_file_contents("some_file.py", ":!")


def test_bug_github_issue_18():
    source = """
@register.simple_tag(name='icon')
def icon(name):
    if name is None:
        return ''
    tpl = '<span class="glyphicon glyphicon-{}"></span>'
    return format_html(tpl, name)
    """.strip()
    mutants_for_source(source)


def test_bug_github_issue_19_argument_mutation_crash():
    source = """key = lambda a: "foo"
filters = dict((key(field), False) for field in fields)"""
    mutants_for_source(source)


def test_bug_github_issue_26():
    source = """
def wrapper():
    class ConfigurationOptions(Protocol):
        min_name_length: int
    """.strip()
    assert mutants_for_source(source) == []


def test_bug_github_issue_30():
    source = """
def wrapper():
    def from_checker(cls: Type['BaseVisitor'], checker) -> 'BaseVisitor':
        pass
    """.strip()
    assert mutants_for_source(source) == []


def test_bug_github_issue_77():
    # Don't crash on this
    assert mutants_for_source("") == []


def test_bug_github_issue_435():
    source = r"""
    def parse(self, text: str) -> tuple[Tree[Token], str]:
        text = re.sub(r'[\w\-]  [\w\-]', dashrepl, text)

        return self.parser.parse(text), text
    """.strip()

    mutants = mutants_for_source(source)

    expected = [
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = None\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(None, dashrepl, text)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'[\\w\\-]  [\\w\\-]', None, text)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'[\\w\\-]  [\\w\\-]', dashrepl, None)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(dashrepl, text)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'[\\w\\-]  [\\w\\-]', text)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'[\\w\\-]  [\\w\\-]', dashrepl, )\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'XX[\\w\\-]  [\\w\\-]XX', dashrepl, text)\n\n        return self.parser.parse(text), text",
        "def parse(self, text: str) -> tuple[Tree[Token], str]:\n        text = re.sub(r'[\\w\\-]  [\\w\\-]', dashrepl, text)\n\n        return self.parser.parse(None), text",
    ]
    assert sorted(mutants) == sorted(expected)


def test_multiline_dunder_whitelist():
    source = """
__all__ = [
    1,
    2,
    'foo',
    'bar',
]
    """.strip()
    mutated_code = mutated_module(source)
    assert source in mutated_code


def test_bad_mutation_str_type_definition():
    source = """
def foo():
    foo: 'SomeType'
""".strip()
    mutants = mutants_for_source(source)
    assert not mutants


def test_orig_function_name_from_key():
    assert orig_function_and_class_names_from_key(f"_{CLASS_NAME_SEPARATOR}Foo{CLASS_NAME_SEPARATOR}bar__mutmut_1") == (
        "bar",
        "Foo",
    )
    assert orig_function_and_class_names_from_key("x_bar__mutmut_1") == ("bar", None)


def test_mangle_function_name():
    assert mangle_function_name(name="bar", class_name=None) == "x_bar"
    assert mangle_function_name(name="bar", class_name="Foo") == f"x{CLASS_NAME_SEPARATOR}Foo{CLASS_NAME_SEPARATOR}bar"


def test_diff_ops():
    source = """
def foo():
    return 1


class Foo:
    def member(self):
        return 3

    """.strip()

    mutated_file = mutate_file_contents("filename", source)
    mutants_source, mutant_names = mutated_file.code, mutated_file.mutant_names
    assert len(mutant_names) == 2

    diff1 = get_diff_for_mutant(mutant_name=mutant_names[0], source=mutants_source, path="test.py").strip()
    diff2 = get_diff_for_mutant(mutant_name=mutant_names[1], source=mutants_source, path="test.py").strip()

    assert (
        diff1
        == """
--- test.py
+++ test.py
@@ -1,2 +1,2 @@
 def foo():
-    return 1
+    return 2
""".strip()
    )

    assert (
        diff2
        == """
--- test.py
+++ test.py
@@ -1,2 +1,2 @@
 def member(self):
-    return 3
+    return 4
""".strip()
    )


DIFF_SOURCE = '''\
import functools


# a comment above the function
async def foo(
    a=1,
):
    return a + 1


class Foo:
    """Docstring."""

    def member(self):
        return 3

    class Bar:
        def member(self):
            return 5

    def with_unindented_string(self):
        text = """
def member(
"""
        return text + str(4)
'''


def write_mutants_dir(
    directory: Path, source: str, *, write_line_spans: bool, write_source_spans: bool = True
) -> Sequence[str]:
    """Set up a project with a mutants directory the way `mutmut run` does, in the current directory.

    :param write_source_spans: Whether to record where each mutant is in the source file. Meta
        files written by mutmut before 3.9.0 don't have them.
    :return: The names of the mutants that were generated."""
    (directory / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["test.py"]\n')
    (directory / "test.py").write_text(source, encoding="utf-8")

    mutated_file = mutate_file_contents("test.py", source)
    (directory / "mutants").mkdir()
    (directory / "mutants" / "test.py").write_text(mutated_file.code, encoding="utf-8")
    if write_line_spans:
        MutantLineSpans(path="test.py", span_by_function_name=mutated_file.line_span_by_function_name).save()

    # `apply_mutant` and `show` look mutants up in the meta file
    source_file_mutation_data = SourceFileMutationData(path="test.py")
    mutant_names = [get_mutant_name(Path("test.py"), name) for name in mutated_file.mutant_names]
    source_file_mutation_data.exit_code_by_key = dict.fromkeys(mutant_names)
    if write_source_spans:
        source_file_mutation_data.source_span_by_key = {
            get_mutant_name(Path("test.py"), name): span
            for name, span in mutated_file.source_span_by_mutant_name.items()
        }
    source_file_mutation_data.save()

    return mutant_names


def test_diff_from_line_span_index_matches_diff_from_parsing_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The line span index is a shortcut, so it has to produce exactly the same diff."""
    with_index = tmp_path / "with_index"
    without_index = tmp_path / "without_index"
    with_index.mkdir()
    without_index.mkdir()

    monkeypatch.chdir(with_index)
    mutant_names = write_mutants_dir(with_index, DIFF_SOURCE, write_line_spans=True)
    assert MutantLineSpans.load("test.py") is not None
    fast_diffs = [get_diff_for_mutant(name, path="test.py") for name in mutant_names]

    # without the index, mutmut falls back to parsing the whole mutated file
    monkeypatch.chdir(without_index)
    assert write_mutants_dir(without_index, DIFF_SOURCE, write_line_spans=False) == mutant_names
    assert MutantLineSpans.load("test.py") is None
    slow_diffs = [get_diff_for_mutant(name, path="test.py") for name in mutant_names]

    # mutants of a top level function, of a method, of a method of a nested class,
    # and of a method containing an unindented string
    assert len(fast_diffs) == 9
    assert fast_diffs == slow_diffs
    for diff in fast_diffs:
        assert diff.strip(), "expected every mutant to differ from the original"


@pytest.mark.parametrize("mutant_index", [0, -1], ids=["top level function", "method"])
def test_apply_mutant_from_line_span_index(mutant_index: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Applying a mutant must not depend on whether the line span index is there."""
    applied = {}
    for write_line_spans in (True, False):
        directory = tmp_path / f"line_spans_{write_line_spans}"
        directory.mkdir()
        monkeypatch.chdir(directory)
        mutant_names = write_mutants_dir(directory, DIFF_SOURCE, write_line_spans=write_line_spans)

        apply_mutant(mutant_names[mutant_index])
        applied[write_line_spans] = (directory / "test.py").read_text(encoding="utf-8")

    assert applied[True] == applied[False]
    assert applied[True] != DIFF_SOURCE
    # the mutated function keeps its name, and the comment above it is left alone
    assert "# a comment above the function\nasync def foo(\n" in applied[True]


SAME_NAME_SOURCE = """\
class Box:
    @property
    def size(self):
        return self.n + 1


class Crate:
    def size(self, n):
        return n - 1

    class Lid:
        def size(self, n):
            return n % 2


def size(n):
    return n * 2
"""


@pytest.mark.parametrize("write_source_spans", [True, False], ids=["with source spans", "without source spans"])
@pytest.mark.parametrize("write_line_spans", [True, False], ids=["with index", "without index"])
@pytest.mark.parametrize(
    ("mutant_name", "original_line", "mutated_line"),
    [
        ("test.x_size__mutmut_1", "return n * 2", "return n / 2"),
        ("test.xǁBoxǁsize__mutmut_1", "return self.n + 1", "return self.n - 1"),
        ("test.xǁCrateǁsize__mutmut_1", "return n - 1", "return n + 1"),
        ("test.xǁCrateǁLidǁsize__mutmut_1", "return n % 2", "return n / 2"),
    ],
    ids=["top level function", "method of first class", "method of second class", "method of nested class"],
)
def test_apply_mutant_only_changes_the_function_it_belongs_to(
    mutant_name: str,
    original_line: str,
    mutated_line: str,
    write_line_spans: bool,
    write_source_spans: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A method and a function, or the methods of two classes, can share a name without being mixed up."""
    monkeypatch.chdir(tmp_path)
    mutant_names = write_mutants_dir(
        tmp_path, SAME_NAME_SOURCE, write_line_spans=write_line_spans, write_source_spans=write_source_spans
    )
    assert mutant_name in mutant_names

    apply_mutant(mutant_name)

    assert (tmp_path / "test.py").read_text() == SAME_NAME_SOURCE.replace(original_line, mutated_line)


OVERLOAD_SOURCE = """\
from typing import overload


@overload
def twice(value: int) -> int: ...
@overload
def twice(value: str) -> str: ...
def twice(value: int | str) -> int | str:
    return value * 2


class Doubler:
    @overload
    def twice(self, value: int) -> int: ...
    @overload
    def twice(self, value: str) -> str: ...
    def twice(self, value: int | str) -> int | str:
        return value * 3


class Outer:
    class Inner:
        @overload
        def twice(self, value: int) -> int: ...
        @overload
        def twice(self, value: str) -> str: ...
        def twice(self, value: int | str) -> int | str:
            return value * 4
"""


@pytest.mark.parametrize("write_line_spans", [True, False], ids=["with index", "without index"])
@pytest.mark.parametrize(
    ("mutant_name", "original_line", "mutated_line"),
    [
        ("test.x_twice__mutmut_1", "return value * 2", "return value / 2"),
        ("test.xǁDoublerǁtwice__mutmut_1", "return value * 3", "return value / 3"),
        ("test.xǁOuterǁInnerǁtwice__mutmut_1", "return value * 4", "return value / 4"),
    ],
    ids=["top level function", "method", "method of a nested class"],
)
def test_apply_mutant_to_overloaded_function(
    mutant_name: str,
    original_line: str,
    mutated_line: str,
    write_line_spans: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The mutant replaces the implementation, not the first `@overload` stub with the same name."""
    monkeypatch.chdir(tmp_path)
    mutant_names = write_mutants_dir(tmp_path, OVERLOAD_SOURCE, write_line_spans=write_line_spans)
    assert mutant_name in mutant_names

    apply_mutant(mutant_name)

    assert (tmp_path / "test.py").read_text() == OVERLOAD_SOURCE.replace(original_line, mutated_line)


@pytest.mark.parametrize("bom", [b"", codecs.BOM_UTF8], ids=["no bom", "bom"])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_apply_mutant_keeps_line_endings_and_bom(
    newline: bytes, bom: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Only the mutated function changes, not the line endings or the byte order mark of the file."""
    monkeypatch.chdir(tmp_path)
    source = 'def foo(a):\n    """Multi\n    line"""\n    return a + 1\n\n\ndef bar():\n    pass\n'
    mutant_names = write_mutants_dir(tmp_path, source, write_line_spans=True)
    path = tmp_path / "test.py"
    original = bom + source.encode().replace(b"\n", newline)
    path.write_bytes(original)

    apply_mutant(mutant_names[0])

    assert path.read_bytes() == original.replace(b"a + 1", b"a - 1")


def test_from_future_still_first():
    source = """
from __future__ import annotations
from collections.abc import Iterable

def foo():
    return 1
""".strip()
    mutated_source = mutated_module(source)
    assert mutated_source.split("\n")[0] == "from __future__ import annotations"
    assert mutated_source.count("from __future__") == 1


def test_from_future_with_docstring_still_first():
    source = """
'''This documents the module'''
from __future__ import annotations
from collections.abc import Iterable

def foo():
    return 1
""".strip()
    mutated_source = mutated_module(source)
    assert mutated_source.split("\n")[0] == "'''This documents the module'''"
    assert mutated_source.split("\n")[1] == "from __future__ import annotations"
    assert mutated_source.count("from __future__") == 1


def test_overload_keeps_definitions_contiguous():
    source = """
from typing import overload


@overload
def twice(value: int) -> int: ...
@overload
def twice(value: str) -> str: ...
def twice(value: int | str) -> int | str:
    return value * 2
""".strip()
    mutated_source = mutated_module(source)

    expected_adjacent = (
        "@overload\n"
        "def twice(value: int) -> int: ...\n"
        "@overload\n"
        "def twice(value: str) -> str: ...\n"
        "@_mutmut_mutated(mutants_x_twice__mutmut)\n"
        "def twice(value: int | str) -> int | str:"
    )
    assert expected_adjacent in mutated_source
    assert mutated_source.index("mutants_x_twice__mutmut: MutantDict = MutantDict()") < mutated_source.index(
        expected_adjacent
    )


def test_multiple_overloaded_functions():
    source = """
from typing import overload


@overload
def foo(value: int) -> int: ...
@overload
def foo(value: str) -> str: ...
def foo(value: int | str) -> int | str:
    return value * 2


@overload
def bar(value: int) -> int: ...
@overload
def bar(value: str) -> str: ...
def bar(value: int | str) -> int | str:
    return value + value
""".strip()
    mutated_source = mutated_module(source)

    foo_adjacent = (
        "@overload\n"
        "def foo(value: int) -> int: ...\n"
        "@overload\n"
        "def foo(value: str) -> str: ...\n"
        "@_mutmut_mutated(mutants_x_foo__mutmut)\n"
        "def foo(value: int | str) -> int | str:"
    )
    bar_adjacent = (
        "@overload\n"
        "def bar(value: int) -> int: ...\n"
        "@overload\n"
        "def bar(value: str) -> str: ...\n"
        "@_mutmut_mutated(mutants_x_bar__mutmut)\n"
        "def bar(value: int | str) -> int | str:"
    )
    assert foo_adjacent in mutated_source
    assert bar_adjacent in mutated_source
    assert mutated_source.index("mutants_x_foo__mutmut: MutantDict = MutantDict()") < mutated_source.index(foo_adjacent)
    assert mutated_source.index("mutants_x_bar__mutmut: MutantDict = MutantDict()") < mutated_source.index(bar_adjacent)


def test_version_dependent_overloads_stay_contiguous():
    source = """
import sys
from typing import overload

if sys.version_info >= (3, 11):
    @overload
    def twice(value: int) -> int: ...
else:
    @overload
    def twice(value: bytes) -> bytes: ...

@overload
def twice(value: str) -> str: ...
def twice(value: int | bytes | str) -> int | bytes | str:
    return value * 2
""".strip()
    mutated_source = mutated_module(source)

    dict_idx = mutated_source.index("mutants_x_twice__mutmut: MutantDict = MutantDict()")
    if_idx = mutated_source.index("if sys.version_info >= (3, 11):")
    trampoline_import_idx = mutated_source.index("from mutmut.mutation.trampoline import wrap_in_trampoline")
    trampoline_idx = mutated_source.index("@_mutmut_mutated(mutants_x_twice__mutmut)\ndef twice")
    assert trampoline_import_idx < dict_idx < if_idx < trampoline_idx


def test_overload_trailing_if_block_stays_contiguous():
    source = """
import sys
from typing import overload


@overload
def twice(value: str) -> str: ...

if sys.version_info >= (3, 9):
    @overload
    def twice(value: int) -> int: ...
else:
    @overload
    def twice(value: bytes) -> bytes: ...

def twice(value: int | bytes | str) -> int | bytes | str:
    return value * 2
""".strip()
    mutated_source = mutated_module(source)

    dict_idx = mutated_source.index("mutants_x_twice__mutmut: MutantDict = MutantDict()")
    first_overload_idx = mutated_source.index("@overload\ndef twice(value: str)")
    if_idx = mutated_source.index("if sys.version_info >= (3, 9):")
    trampoline_idx = mutated_source.index("@_mutmut_mutated(mutants_x_twice__mutmut)\ndef twice")
    assert dict_idx < first_overload_idx < if_idx < trampoline_idx


# Negate the effects of CatchOutput because it does not play nicely with capfd in GitHub Actions
@patch.object(CatchOutput, "dump_output")
@patch.object(CatchOutput, "stop")
@patch.object(CatchOutput, "start")
def test_run_forced_fail_test_with_failing_test(_start, _stop, _dump_output, capfd):
    runner = _mocked_runner_run_forced_failed(return_value=1)

    run_forced_fail_test(runner)

    out, err = capfd.readouterr()

    print()
    print(f"out: {out}")
    print(f"err: {err}")
    assert "done" in out
    assert get_mutant_under_test() == ""


# Negate the effects of CatchOutput because it does not play nicely with capfd in GitHub Actions
@patch.object(CatchOutput, "dump_output")
@patch.object(CatchOutput, "stop")
@patch.object(CatchOutput, "start")
def test_run_forced_fail_test_with_mutmut_programmatic_fail_exception(_start, _stop, _dump_output, capfd):
    runner = _mocked_runner_run_forced_failed(side_effect=MutmutProgrammaticFailException())

    run_forced_fail_test(runner)

    out, _ = capfd.readouterr()
    assert "done" in out
    assert get_mutant_under_test() == ""


# Negate the effects of CatchOutput because it does not play nicely with capfd in GitHub Actions
@patch.object(CatchOutput, "dump_output")
@patch.object(CatchOutput, "stop")
@patch.object(CatchOutput, "start")
def test_run_forced_fail_test_with_all_tests_passing(_start, _stop, _dump_output, capfd):
    runner = _mocked_runner_run_forced_failed(return_value=0)

    with pytest.raises(SystemExit) as error:
        run_forced_fail_test(runner)

    assert error.value.code == 1
    out, _ = capfd.readouterr()
    assert "FAILED: Unable to force test failures" in out


# Negate the effects of CatchOutput because it does not play nicely with capfd in GitHub Actions
@pytest.mark.parametrize("exit_code", [3, 5])
@patch.object(CatchOutput, "dump_output")
@patch.object(CatchOutput, "stop")
@patch.object(CatchOutput, "start")
def test_run_forced_fail_test_aborts_when_no_tests_could_run(_start, _stop, _dump_output, exit_code, capfd):
    # pytest exit codes 3 (internal error) and 5 (no tests collected) mean that no test ran,
    # so the forced fail test must not be accepted.
    runner = _mocked_runner_run_forced_failed(return_value=exit_code)

    with pytest.raises(SystemExit) as error:
        run_forced_fail_test(runner)

    assert error.value.code == 1
    out, _ = capfd.readouterr()
    assert f"FAILED: Forced fail test could not run the tests (exit code {exit_code})" in out


# Negate the effects of CatchOutput because it does not play nicely with capfd in GitHub Actions
@patch.object(CatchOutput, "dump_output")
@patch.object(CatchOutput, "stop")
@patch.object(CatchOutput, "start")
def test_run_forced_fail_test_accepts_interrupted_collection(_start, _stop, _dump_output, capfd):
    # With the forced fail enabled, a test module that calls mutated code at import time
    # (e.g. in `parametrize`) fails collection, which pytest reports as exit code 2.
    runner = _mocked_runner_run_forced_failed(return_value=2)

    run_forced_fail_test(runner)

    out, _ = capfd.readouterr()
    assert "done" in out
    assert not os.environ["MUTANT_UNDER_TEST"]


def _mocked_runner_run_forced_failed(return_value=None, side_effect=None):
    runner = Mock()
    runner.run_forced_fail = Mock(return_value=return_value, side_effect=side_effect)
    return runner


def test_decorated_bodies_are_mutated_but_never_their_decorators():
    # Decorators run at import time, so mutating their arguments could break every mutant;
    # the bodies they decorate are mutated like any other
    source = """
@some_decorator(a = 2)
def foo():
    x = 1 + 2
    return x

@unique
class A(Enum):
    @property
    def x(self):
        return 1 + 2
""".strip()

    mutants = mutants_for_source(source)

    assert len(mutants) == 7
    assert all("@some_decorator(a = 2)" in m and "@unique" in m and "@property" in m for m in mutants)


@pytest.mark.parametrize(
    "decorator",
    [
        "@overload",
        "@typing.overload",
        "@x.setter",
        "@x.getter",
        "@x.deleter",
        "@process.register",
        "@process.register(int)",
    ],
)
def test_a_decorator_that_defines_a_namesake_is_not_mutated(decorator):
    # Another function of the same name follows in the same scope: their copies would collide
    source = f"""
class A:
    {decorator}
    def x(self, value):
        return value + 1
""".strip()

    assert mutants_for_source(source) == []


@pytest.mark.parametrize(
    "decorator", ["@njit", "@numba.jit(nopython=True)", "@vectorize(['float64(float64)'])", "@torch.jit.script"]
)
def test_a_compiling_decorator_is_not_mutated(decorator):
    # It would compile the trampoline, whose dispatch through the mutant dict can't be compiled
    source = f"""
{decorator}
def x(value):
    return value + 1
""".strip()

    assert mutants_for_source(source) == []


@pytest.mark.parametrize("decorator", ["@cache", "@functools.cache", "@lru_cache(maxsize=2)", "@cached_property"])
def test_a_caching_decorator_is_not_mutated(decorator):
    # A cache on the trampoline answers every mutant from what the parent process computed
    source = f"""
class A:
    {decorator}
    def x(self):
        return 1 + 2
""".strip()

    assert mutants_for_source(source) == []


def test_the_copies_keep_only_the_binding_decorators():
    source = """
class A:
    @register
    @classmethod
    def make(cls):
        return 1 + 2
""".strip()

    code = mutated_module(source)

    assert "@register\n    @classmethod\n    @_mutmut_mutated(" in code
    assert "@classmethod\n    def xǁAǁmake__mutmut_orig(cls)" in code
    assert "@register\n    @classmethod\n    def xǁAǁmake__mutmut_" not in code


@pytest.mark.parametrize("decorator", ["@dataclass", "@dataclass(frozen=True)"])
def test_mutate_methods_of_decorated_classes(decorator):
    # The decorator of a class is not copied into the trampoline, so
    # decorating a class must not stop its methods from being mutated
    source = f"""
{decorator}
class Foo:
    x: int
    y: int

    def sum(self):
        return self.x + self.y
""".strip()

    mutants = mutants_for_source(source)
    assert mutants == [source.replace("self.x + self.y", "self.x - self.y")]


@pytest.mark.parametrize(
    "imports, bases",
    [
        ("from typing import Protocol", "Protocol"),
        ("import typing", "typing.Protocol"),
        ("import typing as t", "t.Protocol"),
        ("from typing import Protocol as P", "P"),
        ("import typing_extensions", "typing_extensions.Protocol"),
        ("from typing_extensions import Protocol", "Protocol"),
        ("from typing import *", "Protocol"),
        ("from typing import Protocol", "Protocol[T]"),
        ("import typing", "Generic[T], typing.Protocol[T]"),
        ("from typing import Protocol", "Protocol, metaclass=Meta"),
    ],
)
def test_do_not_mutate_protocol_classes(imports, bases):
    # Mutating a method of a Protocol adds the generated mutant methods as members
    # of the protocol, so implementations of it no longer conform (#590)
    source = f"""
{imports}

class Source({bases}):
    def read(self, size: int = 10) -> str: ...

    def read_twice(self) -> str:
        return self.read() + self.read()
""".strip()

    assert mutants_for_source(source) == []
    assert "xǁSourceǁ" not in mutated_module(source)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            """
from typing import Protocol, runtime_checkable

@runtime_checkable
class Source(Protocol):
    def read(self, size: int = 10) -> str: ...
""",
            id="runtime_checkable",
        ),
        pytest.param(
            """
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Protocol
else:
    Protocol = object

class Source(Protocol):
    def read(self, size: int = 10) -> str: ...
""",
            id="type_checking_import",
        ),
        pytest.param(
            """
from typing import Protocol

class Source[T](Protocol):
    def read(self, size: int = 10) -> T: ...
""",
            id="pep695_type_parameters",
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 syntax needs Python 3.12"),
        ),
    ],
)
def test_do_not_mutate_protocol_class_forms(source):
    assert "xǁSourceǁ" not in mutated_module(source.strip())


@pytest.mark.parametrize(
    "imports, bases",
    [
        # a subclass of a protocol that does not list Protocol itself is a regular class
        ("from typing import Protocol\nclass Source(Protocol): ...", "Source"),
        # other classes named Protocol are regular base classes
        ("import asyncio", "asyncio.Protocol"),
        ("from twisted.internet.protocol import Protocol", "Protocol"),
        ("from .typing import Protocol", "Protocol"),
    ],
)
def test_mutate_classes_that_are_not_protocols(imports, bases):
    source = f"""
{imports}

class File({bases}):
    def read(self, size: int = 10) -> str:
        return "x" * size
""".strip()

    assert mutants_for_source(source)
    assert "xǁFileǁread__mutmut_orig" in mutated_module(source)


def test_do_not_mutate_pattern_single_line(patch_config):
    source = 'logger.info("hello")'
    patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])

    mutants = mutants_for_source(source)
    assert not mutants


def test_do_not_mutate_pattern_multiline(patch_config):
    source = """
logger.info(
    "hello"
)
"""
    patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])

    mutants = mutants_for_source(source)
    assert not mutants


def test_do_not_mutate_pattern_mutates_other_code(patch_config):
    # ignoring the logging statement should not prevent mutatoin of code around the logging statement
    source = """
def foo():
    a = 1
    logger.info(
        "hello"
    )
    b = 1
"""
    patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])

    mutants = set(mutants_for_source(source))
    a_mutants = {m for m in mutants if "a = 1" not in m}
    b_mutants = {m for m in mutants if "b = 1" not in m}
    remaining_mutants = mutants - a_mutants - b_mutants
    # we mutated a = 1 and b = 1
    assert a_mutants
    assert b_mutants
    # we did not do any other mutation (logger.info should not be mutated)
    assert not remaining_mutants


def test_do_not_mutate_pattern_only_skips_if_condition(patch_config):
    # we should not skip the if body, only the line of the condition
    source = """
def foo():
    if some_comparison(1, 2, 3, 4):
        return 1
"""
    patch_config("do_not_mutate_patterns", [r"some_comparison"])

    mutants = set(mutants_for_source(source))
    return_mutants = {m for m in mutants if "return 1" not in m}
    # we should only mutate the if body (not the comparison)
    assert return_mutants
    assert return_mutants == mutants


def test_do_not_mutate_node_pattern_skips_one_argument(patch_config):
    source = 'parser.add_argument("x", choices=C, help="h")'
    patch_config("do_not_mutate_node_patterns", [r"\bhelp="])

    assert sorted(mutants_for_source(source)) == sorted(
        [
            'parser.add_argument(None, choices=C, help="h")',
            'parser.add_argument("x", choices=None, help="h")',
            'parser.add_argument(choices=C, help="h")',
            'parser.add_argument("x", help="h")',
            'parser.add_argument("XXxXX", choices=C, help="h")',
            'parser.add_argument("X", choices=C, help="h")',
        ]
    )


def test_do_not_mutate_node_pattern_skips_call_on_several_lines(patch_config):
    source = """
def foo(a):
    logger.info(
        "got %s",
        a + 1,
    )
    return a + 1
"""
    patch_config("do_not_mutate_node_patterns", [r"logger\.\w+\("])

    assert sorted(mutants_for_source(source)) == sorted(
        [
            source.replace("return a + 1", "return a - 1"),
            source.replace("return a + 1", "return a + 2"),
        ]
    )


def test_do_not_mutate_node_pattern_skips_string_in_any_position(patch_config):
    source = """
def foo(a):
    style = "bold"
    return (a + 1, "bold")
"""
    patch_config("do_not_mutate_node_patterns", ['"bold"'])

    assert sorted(mutants_for_source(source)) == sorted(
        [
            source.replace("a + 1", "a - 1"),
            source.replace("a + 1", "a + 2"),
        ]
    )


def test_do_not_mutate_node_pattern_skips_argument_with_its_value(patch_config):
    source = 'Text(a, "bold")'
    patch_config("do_not_mutate_node_patterns", ['"bold"'])

    assert sorted(mutants_for_source(source)) == ['Text("bold")', 'Text(None, "bold")']


def test_do_not_mutate_node_pattern_skips_statement(patch_config):
    # the `if` on the same line is still mutated
    source = 'if a > 1: raise ValueError("too big: %d" % a)'
    patch_config("do_not_mutate_node_patterns", [r"raise \w+"])

    assert sorted(mutants_for_source(source)) == sorted(
        [
            'if a >= 1: raise ValueError("too big: %d" % a)',
            'if a > 2: raise ValueError("too big: %d" % a)',
        ]
    )


def test_do_not_mutate_node_pattern_skips_function(patch_config):
    source = """
def build_parser():
    return make(1)

def foo():
    return 1
"""
    patch_config("do_not_mutate_node_patterns", [r"def build_parser\("])

    assert mutants_for_source(source) == [source.replace("return 1", "return 2")]
    assert "x_build_parser__mutmut" not in mutated_module(source)


def test_do_not_mutate_node_pattern_keeps_mutants_of_outer_code(patch_config):
    # `x = None` changes more than the argument
    source = 'x = Text("a", style="bold")'
    patch_config("do_not_mutate_node_patterns", [r"\bstyle="])

    assert sorted(mutants_for_source(source)) == sorted(
        [
            "x = None",
            'x = Text(None, style="bold")',
            'x = Text(style="bold")',
            'x = Text("XXaXX", style="bold")',
            'x = Text("A", style="bold")',
        ]
    )


def test_do_not_mutate_node_pattern_ignores_whitespace_around_match(patch_config):
    # the indentation belongs to the comma before the argument, and both are in the call
    source = """
parser.add_argument(
    "x",
    help="h",
)
"""
    patch_config("do_not_mutate_node_patterns", [r"^\s*help=\s*"])

    mutants = mutants_for_source(source)
    assert mutants
    assert all('help="h"' in mutant for mutant in mutants)


def test_do_not_mutate_node_pattern_in_comment_skips_only_the_comment(patch_config):
    source = """# help= above the module
def foo(a):
    # help= above a statement
    b = a + 1
    return b  # help= after a statement
# help= below the module"""
    mutants = mutants_for_source(source)
    patch_config("do_not_mutate_node_patterns", [r"help="])

    assert mutants_for_source(source) == mutants


@pytest.mark.parametrize(
    "source",
    [
        'Text("→ é 日本", style="bold", width=1)',
        'a = 1\r\nText("b", style="bold", width=1)\r\n',
        # `str.splitlines` breaks a line at a form feed, Python continues it
        'a = 1\x0c\nText("b", style="bold", width=1)',
        'if a:\n\tText("b",\n\t\tstyle="bold",\n\t\twidth=1)',
    ],
)
def test_do_not_mutate_node_pattern_counts_lines_and_columns_like_libcst(patch_config, source):
    patch_config("do_not_mutate_node_patterns", [r"\bstyle="])

    mutants = mutants_for_source(source)
    assert all('style="bold"' in mutant for mutant in mutants)
    assert any("width=2" in mutant for mutant in mutants)


@pytest.mark.skip(reason="Feature not yet implemented")
def test_decorated_inner_functions_mutation():
    source = """
def foo():
    @decorator
    def inner():
        pass""".strip()

    expected = """
def x_foo__mutmut_1():

    def inner():
        pass""".strip()

    mutants = mutants_for_source(source)
    assert mutants == [expected]


# --- function hashing tests ---


def test_compute_function_hashes_module_level():
    source = """
def foo():
    return 1

def bar():
    return 2
""".strip()
    hashes = compute_function_hashes(source)
    assert "x_foo" in hashes
    assert "x_bar" in hashes
    assert len(hashes["x_foo"]) == 12
    assert hashes["x_foo"] != hashes["x_bar"]


def test_compute_function_hashes_stable():
    source = "def foo():\n    return 1\n"
    assert compute_function_hashes(source) == compute_function_hashes(source)


def test_compute_function_hashes_changes_on_body_change():
    source1 = "def foo():\n    return 1\n"
    source2 = "def foo():\n    return 2\n"
    assert compute_function_hashes(source1)["x_foo"] != compute_function_hashes(source2)["x_foo"]


PROPERTY_WITH_SETTER = """
class Account:
    @property
    def balance(self):
        return self._balance + 1

    @balance.setter
    def balance(self, value):
        self._balance = value
""".strip()


@pytest.mark.parametrize("old, new", [("self._balance + 1", "self._balance + 2"), ("= value", "= -value")])
def test_compute_function_hashes_changes_when_the_getter_or_the_setter_of_a_property_changes(old, new):
    changed = PROPERTY_WITH_SETTER.replace(old, new)

    assert compute_function_hashes(PROPERTY_WITH_SETTER) != compute_function_hashes(changed)


def test_hash_of_a_mutated_property_with_a_setter_changes_with_its_getter():
    changed = PROPERTY_WITH_SETTER.replace("self._balance + 1", "self._balance + 2")

    hashes = mutate_file_contents("test.py", PROPERTY_WITH_SETTER).hash_by_function_name
    changed_hashes = mutate_file_contents("test.py", changed).hash_by_function_name

    assert set(hashes) == set(changed_hashes) == {"xǁAccountǁbalance"}
    assert hashes != changed_hashes


def test_compute_function_hashes_of_a_function_with_one_definition_is_the_hash_of_its_ast():
    source = "def foo():\n    return 1\n"
    dump = ast.dump(ast.parse(source).body[0], annotate_fields=False)

    assert compute_function_hashes(source) == {"x_foo": hashlib.sha256(dump.encode()).hexdigest()[:12]}


def test_compute_function_hashes_insensitive_to_comments():
    source1 = "def foo():\n    return 1\n"
    source2 = "def foo():\n    # a comment\n    return 1\n"
    # ast.dump ignores comments, so hashes must be equal
    assert compute_function_hashes(source1)["x_foo"] == compute_function_hashes(source2)["x_foo"]


def test_compute_function_hashes_includes_methods():
    source = """
class Foo:
    def bar(self):
        return 1
""".strip()
    hashes = compute_function_hashes(source)
    from mutmut.mutation.trampoline_templates import CLASS_NAME_SEPARATOR

    method_key = f"x{CLASS_NAME_SEPARATOR}Foo{CLASS_NAME_SEPARATOR}bar"
    assert method_key in hashes


def test_mutate_file_contents_returns_hashes_for_mutated_functions():
    source = """
def foo():
    return 1

def bar():
    return 2
""".strip()
    mutated_file = mutate_file_contents("test.py", source)
    mutant_names, hashes = mutated_file.mutant_names, mutated_file.hash_by_function_name
    assert mutant_names
    # every mutated function appears in the hashes

    for name in mutant_names:
        func = mangled_name_from_mutant_name(name).rpartition(".")[2]
        assert func in hashes, f"{func!r} not in hashes {set(hashes)}"


def test_hashing_preserves_unchanged_function_results():
    """Unchanged function's mutants keep prior results; changed function's reset."""
    source_v1 = """
def foo():
    return 1

def bar():
    return 2
""".strip()
    source_v2 = """
def foo():
    return 99

def bar():
    return 2
""".strip()

    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "mutants"), exist_ok=True)

        src_path = pathlib.Path(tmp) / "mymod.py"
        src_path.write_text(source_v1)

        mutated_v1 = mutate_file_contents("mymod.py", source_v1)
        mutant_names_v1, hashes_v1 = mutated_v1.mutant_names, mutated_v1.hash_by_function_name

        data = SourceFileMutationData(path=src_path)
        data.exit_code_by_key = {}
        for name in mutant_names_v1:
            key = get_mutant_name(src_path, name)
            data.exit_code_by_key[key] = 1  # fake "killed"
        data.hash_by_function_name = dict(hashes_v1)
        data.meta_path = pathlib.Path(tmp) / "mutants" / (str(src_path) + ".meta")
        data.meta_path.parent.mkdir(parents=True, exist_ok=True)
        data.save()

        # simulate second run with foo changed
        mutated_v2 = mutate_file_contents("mymod.py", source_v2)
        mutant_names_v2, hashes_v2 = mutated_v2.mutant_names, mutated_v2.hash_by_function_name

        prior = SourceFileMutationData(path=src_path)
        prior.meta_path = data.meta_path
        prior.load()
        old_hashes = prior.hash_by_function_name
        changed = {f for f, h in hashes_v2.items() if old_hashes.get(f) != h}

        merged: dict = {}
        for name in mutant_names_v2:
            key = get_mutant_name(src_path, name)
            func = mangled_name_from_mutant_name(key).rpartition(".")[2]
            if func not in hashes_v2 or func in changed:
                merged[key] = None
            else:
                merged[key] = prior.exit_code_by_key.get(key)

        foo_keys = [k for k in merged if "x_foo" in mangled_name_from_mutant_name(k)]
        bar_keys = [k for k in merged if "x_bar" in mangled_name_from_mutant_name(k)]

        assert foo_keys, "expected foo mutants"
        assert bar_keys, "expected bar mutants"
        assert all(merged[k] is None for k in foo_keys), "foo changed — should reset"
        assert all(merged[k] == 1 for k in bar_keys), "bar unchanged — should preserve"


def test_hashing_resets_changed_method(monkeypatch):
    """A changed class method's mutants must be reset, not silently preserved."""
    source_v1 = """
class Foo:
    def method(self):
        return 1
""".strip()
    source_v2 = """
class Foo:
    def method(self):
        return 99
""".strip()

    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "mutants"), exist_ok=True)

        src_path = pathlib.Path(tmp) / "mymod.py"

        mutated_v1 = mutate_file_contents("mymod.py", source_v1)
        mutant_names_v1, hashes_v1 = mutated_v1.mutant_names, mutated_v1.hash_by_function_name
        assert mutant_names_v1, "expected at least one method mutant"

        data = SourceFileMutationData(path=src_path)
        data.exit_code_by_key = {}
        for name in mutant_names_v1:
            key = get_mutant_name(src_path, name)
            data.exit_code_by_key[key] = 1
        data.hash_by_function_name = dict(hashes_v1)
        data.meta_path = pathlib.Path(tmp) / "mutants" / (str(src_path) + ".meta")
        data.meta_path.parent.mkdir(parents=True, exist_ok=True)
        data.save()

        mutated_v2 = mutate_file_contents("mymod.py", source_v2)
        mutant_names_v2, hashes_v2 = mutated_v2.mutant_names, mutated_v2.hash_by_function_name

        prior = SourceFileMutationData(path=src_path)
        prior.meta_path = data.meta_path
        prior.load()
        old_hashes = prior.hash_by_function_name
        changed = {f for f, h in hashes_v2.items() if old_hashes.get(f) != h}

        merged: dict = {}
        for name in mutant_names_v2:
            key = get_mutant_name(src_path, name)
            func = mangled_name_from_mutant_name(key).rpartition(".")[2]
            if func not in hashes_v2 or func in changed:
                merged[key] = None
            else:
                merged[key] = prior.exit_code_by_key.get(key)

        assert merged, "expected merged mutants"
        assert all(v is None for v in merged.values()), (
            "method changed — all mutants should be reset, but some were preserved: "
            + str({k: v for k, v in merged.items() if v is not None})
        )


# --- dependency tracking tests ---


def test_record_trampoline_hit_records_caller(monkeypatch):
    """record_trampoline_hit(name, caller=...) stores the edge in function_dependencies."""

    reset_state()
    state()._stats.clear()

    cfg = Mock(spec=Config)
    cfg.max_stack_depth = -1
    cfg.source_paths = []
    cfg.resolved_mutated_source_paths = []
    cfg.track_dependencies = True
    monkeypatch.setattr(mutmut.stats, "config", lambda: cfg)

    record_trampoline_hit("my_module.x_foo", caller="my_module.x_bar")

    assert "my_module.x_bar" in state().function_dependencies["my_module.x_foo"]
    reset_state()


def test_record_trampoline_hit_skips_caller_when_disabled(monkeypatch):
    """record_trampoline_hit does not record dependencies when track_dependencies=False."""

    reset_state()
    state()._stats.clear()

    cfg = Mock(spec=Config)
    cfg.max_stack_depth = -1
    cfg.source_paths = []
    cfg.resolved_mutated_source_paths = []
    cfg.track_dependencies = False
    monkeypatch.setattr(mutmut.stats, "config", lambda: cfg)

    record_trampoline_hit("my_module.x_foo", caller="my_module.x_bar")

    assert "my_module.x_foo" not in state().function_dependencies
    reset_state()


def test_record_trampoline_hit_with_max_stack_depth_from_dataclass_init(monkeypatch):
    """
    A trampoline hit from a dataclass's generated __init__ is recorded when max_stack_depth is set.

    The generated __init__ has no source file (its co_filename is "<string>"),
    so the stack walk must skip that frame instead of failing to resolve it.
    """

    reset_state()
    state()._stats.clear()

    cfg = Mock(spec=Config)
    cfg.max_stack_depth = 5
    cfg.source_paths = []
    cfg.resolved_mutated_source_paths = []
    cfg.track_dependencies = False
    monkeypatch.setattr(mutmut.stats, "config", lambda: cfg)

    @dataclasses.dataclass
    class Point:
        x: int

        def __post_init__(self):
            record_trampoline_hit("my_module.xǁPointǁ__post_init__")

    Point(1)

    assert "my_module.xǁPointǁ__post_init__" in state()._stats
    reset_state()


def test_record_trampoline_hit_without_resolvable_config(monkeypatch, tmp_path):
    """
    A trampoline hit in a process without a resolvable mutmut config is skipped instead of crashing.

    Tests can run mutated code in a subprocess with another working directory, where no
    config can be loaded. Hits from such a process never reach mutmut's stats anyway.
    The failed load is remembered, so later hits do not try to load the config again.
    """

    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.stats, "_config_unavailable", False)
    load_config = Mock(wraps=mutmut.configuration._load_config)
    monkeypatch.setattr(mutmut.configuration, "_load_config", load_config)

    record_trampoline_hit("my_module.x_foo")
    record_trampoline_hit("my_module.x_foo")

    assert "my_module.x_foo" not in state()._stats
    assert load_config.call_count == 1
    reset_state()


def test_record_trampoline_hit_in_mirror_with_copied_config(monkeypatch, tmp_path):
    """
    A trampoline hit in a fresh process started in the mutants dir is skipped instead of crashing (#698).

    mutmut copies the project's config into the mutants dir. When ``mutants_dir`` is absolute, or
    relative to the project, the copied value names the mutants dir itself as seen from there,
    and validating it fails. A test can still start a fresh process there, which reads that config
    on its first hit. Its hits never reach mutmut's stats, so it skips them, as without a config.
    """

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    (mirror / "pyproject.toml").write_text(
        f'[tool.mutmut]\nsource_paths = ["src"]\nmutants_dir = "{mirror.as_posix()}"\n'
    )

    reset_state()
    monkeypatch.chdir(mirror)
    monkeypatch.setattr(mutmut.stats, "_config_unavailable", False)
    load_config = Mock(wraps=mutmut.configuration._load_config)
    monkeypatch.setattr(mutmut.configuration, "_load_config", load_config)

    record_trampoline_hit("my_module.x_foo")
    record_trampoline_hit("my_module.x_foo")

    assert "my_module.x_foo" not in state()._stats
    assert load_config.call_count == 1
    reset_state()


def test_cleanup_stale_stats_removes_unknown_modules(monkeypatch):
    """_cleanup_stale_stats removes test associations for modules not in current_function_hashes."""

    reset_state()
    old_stats = state().tests_by_mangled_function_name
    state().tests_by_mangled_function_name = defaultdict(set)

    state().current_function_hashes["live_mod.x_foo"] = "aabbcc"
    state().tests_by_mangled_function_name["live_mod.x_foo__mutmut_orig"] = {"test_alive"}
    state().tests_by_mangled_function_name["dead_mod.x_bar__mutmut_orig"] = {"test_dead"}
    state().function_dependencies["live_mod.x_baz"] = {"dead_mod.x_bar"}

    _cleanup_stale_stats()

    assert "live_mod.x_foo__mutmut_orig" in state().tests_by_mangled_function_name
    assert "dead_mod.x_bar__mutmut_orig" not in state().tests_by_mangled_function_name
    assert "dead_mod.x_bar" not in state().function_dependencies["live_mod.x_baz"]

    state().tests_by_mangled_function_name = old_stats
    reset_state()


def test_invalidate_stale_dependency_edges_clears_changed_callers():
    """When B's hash changes, B is removed from all caller sets in function_dependencies."""

    reset_state()

    state().function_dependencies["mod.x_c"] = {"mod.x_b", "mod.x_a"}
    state().old_function_hashes["mod.x_b"] = "old"
    state().current_function_hashes["mod.x_b"] = "new"
    state().old_function_hashes["mod.x_a"] = "same"
    state().current_function_hashes["mod.x_a"] = "same"

    changed = _invalidate_stale_dependency_edges()

    assert "mod.x_b" in changed
    assert "mod.x_b" not in state().function_dependencies["mod.x_c"]
    assert "mod.x_a" in state().function_dependencies["mod.x_c"]
    reset_state()


def test_invalidate_stale_dependency_edges_no_old_hashes_returns_empty():
    """With no prior hashes (first run), nothing is invalidated."""

    reset_state()
    state().current_function_hashes["mod.x_foo"] = "abc"

    changed = _invalidate_stale_dependency_edges()

    assert changed == set()
    reset_state()


# --- config / dependency change invalidation tests (Tier 1 & 2) ---


def _config_for_invalidation(**overrides):
    base = dict(
        also_copy=[],
        only_mutate=[],
        do_not_mutate=[],
        do_not_mutate_patterns=[],
        max_stack_depth=-1,
        debug=False,
        source_paths=[pathlib.Path("src")],
        resolved_mutated_source_paths=[(pathlib.Path("mutants") / "src").absolute()],
        pytest_add_cli_args=[],
        pytest_add_cli_args_test_selection=[],
        mutate_only_covered_lines=False,
        timeout_multiplier=15.0,
        timeout_constant=1.0,
        type_check_command=[],
        track_dependencies=True,
        dependency_tracking_depth=-1,
        cache_invalidation_files=[],
        cache_invalidation_exclude=[],
        on_dependency_change="warn",
        use_git_change_detection=True,
        process_isolation=ProcessIsolation.FORK,
        forkserver_warmup=ForkServerWarmup.COLLECT,
        max_forkserver_restarts=3,
        preload_modules_file=None,
        log_to_file=False,
        log_file_path="mutants/mutmut-debug.log",
    )
    base.update(overrides)
    return Config(**base)


def _write_meta(exit_code_by_key, src_rel="src/mymod.py"):
    """Create a source file under a mutatable source dir plus its .meta, return the path."""
    src = pathlib.Path(src_rel)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("def foo():\n    return 1\n")
    m = SourceFileMutationData(path=src)
    m.exit_code_by_key = dict(exit_code_by_key)
    m.meta_path.parent.mkdir(parents=True, exist_ok=True)
    m.save()
    return src


def _load_results(src_rel="src/mymod.py"):
    m = SourceFileMutationData(path=pathlib.Path(src_rel))
    m.load()
    return m.exit_code_by_key


def test_reset_mutant_results_resets_only_matching(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    _write_meta({"a": 36, "b": 0, "c": None})  # timeout, survived, uncached

    reset = _reset_mutant_results(lambda key, exit_code: exit_code == 36)

    assert reset == 1
    results = _load_results()
    assert results == {"a": None, "b": 0, "c": None}


def test_timeout_config_change_resets_only_timeouts(tmp_path, monkeypatch):
    """Changing timeout config invalidates timeout verdicts but keeps killed/survived."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    old_cfg = _config_for_invalidation()
    state().old_config_fingerprint = old_cfg.config_fingerprint()

    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(timeout_multiplier=30.0))
    _write_meta({"timed_out": 36, "killed": 1, "survived": 0})

    force_full = _apply_config_change_invalidation({})

    assert force_full is False
    assert _load_results() == {"timed_out": None, "killed": 1, "survived": 0}
    reset_state()


@pytest.mark.parametrize(
    "overrides",
    [
        {"disable_mutation_types": ["string.lower"]},
        {"do_not_mutate_patterns": [r"\bhelp="]},
        {"do_not_mutate_node_patterns": [r"\bhelp="]},
        {"mutate_only_covered_lines": True},
    ],
)
def test_mutant_generation_config_change_resets_all_results(tmp_path, monkeypatch, capsys, overrides):
    reset_state()
    monkeypatch.chdir(tmp_path)
    old_cfg = _config_for_invalidation()
    state().old_config_fingerprint = old_cfg.config_fingerprint()

    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(**overrides))
    _write_meta({"first": 1, "second": 0, "uncached": None})

    force_full = _apply_config_change_invalidation({})

    assert force_full is False
    assert _load_results() == {"first": None, "second": None, "uncached": None}
    assert "Re-testing 2 mutant(s) because the mutmut config changed" in capsys.readouterr().out
    reset_state()


def test_type_check_config_change_resets_symmetric_difference(tmp_path, monkeypatch):
    """A type-check command change re-tests verdicts whose type-check status flips."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    old_cfg = _config_for_invalidation(type_check_command=["old"])
    state().old_config_fingerprint = old_cfg.config_fingerprint()

    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(type_check_command=["new"]))
    # was_caught: cached 37 but no longer caught -> reset; now_caught: survived but newly caught -> reset;
    # still_caught: 37 and still caught -> keep; untouched: survived and not caught -> keep
    _write_meta({"was_caught": 37, "now_caught": 0, "still_caught": 37, "untouched": 0})

    force_full = _apply_config_change_invalidation({"now_caught": object(), "still_caught": object()})

    assert force_full is False
    assert _load_results() == {
        "was_caught": None,
        "now_caught": None,
        "still_caught": 37,
        "untouched": 0,
    }
    reset_state()


def test_global_pytest_change_forces_full_rerun(tmp_path, monkeypatch, capsys):
    """A pytest-arg change resets all results and requests full stats recollection."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    state().old_config_fingerprint = _config_for_invalidation().config_fingerprint()
    state().duration_by_test["test_x"] = 1.0
    state().tests_by_mangled_function_name["mod.x_foo"] = {"test_x"}

    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(pytest_add_cli_args=["-x"]))
    _write_meta({"a": 1, "b": 0, "c": 36})

    force_full = _apply_config_change_invalidation({})

    assert force_full is True
    assert all(v is None for v in _load_results().values())
    assert not state().duration_by_test
    assert not state().tests_by_mangled_function_name
    assert "Re-testing all mutants because the mutmut config changed" in capsys.readouterr().out
    reset_state()


def test_no_config_change_keeps_all_results(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    cfg = _config_for_invalidation()
    state().old_config_fingerprint = cfg.config_fingerprint()
    monkeypatch.setattr(mutmut.__main__, "config", lambda: cfg)
    _write_meta({"a": 1, "b": 0, "c": 36})

    force_full = _apply_config_change_invalidation({})

    assert force_full is False
    assert _load_results() == {"a": 1, "b": 0, "c": 36}
    reset_state()


def test_absent_fingerprint_is_silent(tmp_path, monkeypatch):
    """A pre-upgrade cache (no stored fingerprint) triggers no invalidation."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    # old_config_fingerprint left empty
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(pytest_add_cli_args=["-x"]))
    _write_meta({"a": 1, "b": 0})

    force_full = _apply_config_change_invalidation({})

    assert force_full is False
    assert _load_results() == {"a": 1, "b": 0}
    reset_state()


def test_watched_file_change_warn_keeps_cache(tmp_path, monkeypatch, capsys):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    pathlib.Path("pyproject.toml").write_text("[project]\nname='x'\n")
    state().old_watched_file_hashes = {"pyproject.toml": "deadbeef0000"}

    rerun = _report_watched_file_changes()

    assert rerun is False
    assert "pyproject.toml" in capsys.readouterr().out
    reset_state()


def test_warning_after_a_config_change_does_not_say_that_results_were_kept(tmp_path, monkeypatch, capsys):
    """The mutmut config is in pyproject.toml, which mutmut also watches as a dependency file."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    state().old_config_fingerprint = _config_for_invalidation().config_fingerprint()
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(disable_mutation_types=["string"]))
    pathlib.Path("pyproject.toml").write_text('[tool.mutmut]\ndisable_mutation_types = ["string"]\n')
    state().old_watched_file_hashes = {"pyproject.toml": "deadbeef0000"}
    _write_meta({"first": 1, "second": 0, "uncached": None})

    assert _apply_config_change_invalidation({}) is False

    out = capsys.readouterr().out
    assert "1 dependency file(s) changed since the last full run: pyproject.toml" in out
    assert "cached results were kept" not in out
    assert "Re-testing 2 mutant(s) because the mutmut config changed" in out
    reset_state()


def test_watched_file_change_rerun_policy(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(on_dependency_change="rerun"))
    pathlib.Path("uv.lock").write_text("changed")
    state().old_watched_file_hashes = {"uv.lock": "deadbeef0000"}

    assert _report_watched_file_changes() is True
    reset_state()


def test_watched_file_absent_old_hashes_is_silent(tmp_path, monkeypatch, capsys):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    pathlib.Path("pyproject.toml").write_text("[project]\nname='x'\n")
    # old_watched_file_hashes left empty

    assert _report_watched_file_changes() is False
    assert capsys.readouterr().out == ""
    reset_state()


def test_compute_watched_file_hashes_includes_user_globs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(cache_invalidation_files=["*.sql"]))
    pathlib.Path("pyproject.toml").write_text("x")
    pathlib.Path("query.sql").write_text("select 1")

    hashes = compute_watched_file_hashes()

    assert "pyproject.toml" in hashes
    assert "query.sql" in hashes


# --- test file change detection ---


def _write_tests(files):
    for rel, content in files.items():
        path = pathlib.Path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def test_compute_test_file_hashes_includes_conftests_above_test_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_tests(
        {
            "conftest.py": "",
            "tests/conftest.py": "",
            "tests/unit/test_a.py": "def test_a(): pass",
            "other/conftest.py": "",  # not above any test, so not tracked
        }
    )

    hashes = compute_test_file_hashes(["tests/unit/test_a.py::test_a", "tests/unit/test_a.py::TestX::test_b[1]"])

    assert set(hashes) == {"conftest.py", "tests/conftest.py", "tests/unit/test_a.py"}


def test_compute_test_file_hashes_skips_ids_without_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert compute_test_file_hashes(["tests.test_a.test_a"]) == {}


def test_edited_test_file_forgets_its_tests_and_returns_covered_functions(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/test_a.py": "v1", "tests/test_b.py": "v1"})
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t", "tests/test_b.py::t"])
    state().duration_by_test.update({"tests/test_a.py::t": 1.0, "tests/test_b.py::t": 1.0})
    state().tests_by_mangled_function_name["mymod.x_foo"] = {"tests/test_a.py::t"}
    state().tests_by_mangled_function_name["mymod.x_bar"] = {"tests/test_a.py::t", "tests/test_b.py::t"}
    state().tests_by_mangled_function_name["mymod.x_baz"] = {"tests/test_b.py::t"}

    pathlib.Path("tests/test_a.py").write_text("v2")

    assert _forget_tests_in_changed_files() == {"mymod.x_foo", "mymod.x_bar"}
    # the edited test is forgotten, so the incremental stats collection treats it as new
    assert set(state().duration_by_test) == {"tests/test_b.py::t"}
    assert state().tests_by_mangled_function_name["mymod.x_foo"] == set()
    assert state().tests_by_mangled_function_name["mymod.x_bar"] == {"tests/test_b.py::t"}
    assert state().tests_by_mangled_function_name["mymod.x_baz"] == {"tests/test_b.py::t"}
    reset_state()


def test_deleted_test_file_counts_as_changed(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/test_a.py": "v1"})
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t"])
    state().duration_by_test["tests/test_a.py::t"] = 1.0
    state().tests_by_mangled_function_name["mymod.x_foo"] = {"tests/test_a.py::t"}

    pathlib.Path("tests/test_a.py").unlink()

    assert _forget_tests_in_changed_files() == {"mymod.x_foo"}
    reset_state()


def test_unchanged_test_files_keep_their_stats(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/test_a.py": "v1"})
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t"])
    state().duration_by_test["tests/test_a.py::t"] = 1.0
    state().tests_by_mangled_function_name["mymod.x_foo"] = {"tests/test_a.py::t"}

    assert _forget_tests_in_changed_files() == set()
    assert set(state().duration_by_test) == {"tests/test_a.py::t"}
    reset_state()


def test_absent_test_file_baseline_is_silent(tmp_path, monkeypatch):
    # cache written by an older mutmut, without test file hashes
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/test_a.py": "v1"})
    state().duration_by_test["tests/test_a.py::t"] = 1.0

    assert _changed_test_files() == set()
    assert _forget_tests_in_changed_files() == set()
    reset_state()


def test_conftest_changes_are_left_to_the_dependency_policy(tmp_path, monkeypatch, capsys):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    _write_tests({"tests/conftest.py": "v1", "tests/test_a.py": "v1"})
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t"])
    state().duration_by_test["tests/test_a.py::t"] = 1.0

    pathlib.Path("tests/conftest.py").write_text("v2")

    assert _forget_tests_in_changed_files() == set()
    assert _report_watched_file_changes() is False  # default policy: warn
    assert "tests/conftest.py" in capsys.readouterr().out

    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(on_dependency_change="rerun"))
    assert _report_watched_file_changes() is True
    reset_state()


def test_new_conftest_next_to_known_tests_is_detected(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/test_a.py": "v1"})
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t"])
    state().duration_by_test["tests/test_a.py::t"] = 1.0

    _write_tests({"tests/conftest.py": "import pytest"})

    assert _changed_test_files() == {"tests/conftest.py"}
    reset_state()


def test_test_changes_reset_only_affected_verdicts(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    state().tests_by_mangled_function_name["mymod.x_newly_covered"] = {"tests/test_new.py::t"}
    state().tests_by_mangled_function_name["mymod.x_unrelated"] = {"tests/test_other.py::t"}
    _write_meta(
        {
            "mymod.x_edited__mutmut_1": 1,  # killed by a test that was edited -> may now survive
            "mymod.x_edited__mutmut_2": 0,
            "mymod.x_newly_covered__mutmut_1": 0,  # survived -> new test may kill it
            "mymod.x_newly_covered__mutmut_2": 33,  # no tests -> new test may kill it
            "mymod.x_newly_covered__mutmut_3": 1,  # killed by another test -> stays killed
            "mymod.x_unrelated__mutmut_1": 0,
        }
    )

    _reset_results_for_test_changes({"mymod.x_edited"}, {"tests/test_new.py::t"})

    assert _load_results() == {
        "mymod.x_edited__mutmut_1": None,
        "mymod.x_edited__mutmut_2": None,
        "mymod.x_newly_covered__mutmut_1": None,
        "mymod.x_newly_covered__mutmut_2": None,
        "mymod.x_newly_covered__mutmut_3": 1,
        "mymod.x_unrelated__mutmut_1": 0,
    }
    reset_state()


def test_function_changes_reset_mutants_sharing_a_test(tmp_path, monkeypatch):
    """A test like ``y = g(x); assert f(y) == ...`` kills g's mutants through f, which g never calls."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    state().tests_by_mangled_function_name["mymod.x_f"] = {"tests/test_a.py::t"}
    state().tests_by_mangled_function_name["mymod.x_g"] = {"tests/test_a.py::t"}
    state().tests_by_mangled_function_name["mymod.x_h"] = {"tests/test_b.py::t"}
    state().old_function_hashes.update({"mymod.x_f": "old", "mymod.x_g": "same", "mymod.x_h": "same"})
    state().current_function_hashes.update({"mymod.x_f": "new", "mymod.x_g": "same", "mymod.x_h": "same"})
    _write_meta({"mymod.x_g__mutmut_1": 1, "mymod.x_g__mutmut_2": 0, "mymod.x_h__mutmut_1": 1})

    _reset_results_for_function_changes()

    assert _load_results() == {"mymod.x_g__mutmut_1": None, "mymod.x_g__mutmut_2": None, "mymod.x_h__mutmut_1": 1}
    reset_state()


def test_function_changes_forget_the_stats_of_the_tests_that_reach_them(tmp_path, monkeypatch):
    """A changed function may call functions it did not call before, so its tests are collected again."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    state().tests_by_mangled_function_name["mymod.x_f"] = {"tests/test_a.py::t", "tests/test_b.py::t"}
    state().tests_by_mangled_function_name["mymod.x_g"] = {"tests/test_a.py::t", "tests/test_c.py::t"}
    state().tests_by_mangled_function_name["mymod.x_h"] = {"tests/test_c.py::t"}
    state().duration_by_test = {"tests/test_a.py::t": 0.1, "tests/test_b.py::t": 0.2, "tests/test_c.py::t": 0.3}
    state().lines_by_function_and_test = {"mymod.x_g": {"tests/test_a.py::t": {1}, "tests/test_c.py::t": {2}}}
    state().old_function_hashes.update({"mymod.x_f": "old", "mymod.x_g": "same", "mymod.x_h": "same"})
    state().current_function_hashes.update({"mymod.x_f": "new", "mymod.x_g": "same", "mymod.x_h": "same"})
    _write_meta({"mymod.x_g__mutmut_1": 1})

    _reset_results_for_function_changes()

    assert state().tests_by_mangled_function_name == {
        "mymod.x_f": set(),
        "mymod.x_g": {"tests/test_c.py::t"},
        "mymod.x_h": {"tests/test_c.py::t"},
    }
    # a test without a duration is a new test to the next step, which collects its stats
    assert state().duration_by_test == {"tests/test_c.py::t": 0.3}
    assert state().lines_by_function_and_test == {"mymod.x_g": {"tests/test_c.py::t": {2}}}
    reset_state()


def test_function_changes_count_deleted_functions(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    state().tests_by_mangled_function_name["mymod.x_gone"] = {"tests/test_a.py::t"}
    state().tests_by_mangled_function_name["mymod.x_g"] = {"tests/test_a.py::t"}
    state().old_function_hashes.update({"mymod.x_gone": "old", "mymod.x_g": "same"})
    state().current_function_hashes.update({"mymod.x_g": "same"})
    _write_meta({"mymod.x_g__mutmut_1": 1})

    _reset_results_for_function_changes()

    assert _load_results() == {"mymod.x_g__mutmut_1": None}
    reset_state()


def test_function_changes_reset_nothing_on_first_run(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())
    state().tests_by_mangled_function_name["mymod.x_g"] = {"tests/test_a.py::t"}
    state().current_function_hashes.update({"mymod.x_g": "new"})
    _write_meta({"mymod.x_g__mutmut_1": 1})

    _reset_results_for_function_changes()

    assert _load_results() == {"mymod.x_g__mutmut_1": 1}
    reset_state()


def test_test_file_baseline_keeps_changed_conftest_until_full_run(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _write_tests({"tests/conftest.py": "v1", "tests/test_a.py": "v1"})
    state().duration_by_test["tests/test_a.py::t"] = 1.0
    state().old_test_file_hashes = compute_test_file_hashes(["tests/test_a.py::t"])
    old = dict(state().old_test_file_hashes)

    _write_tests({"tests/conftest.py": "v2", "tests/test_a.py": "v2"})

    _refresh_test_file_baseline(full_run=False)
    assert state().test_file_hashes["tests/conftest.py"] == old["tests/conftest.py"]  # warn keeps firing
    assert state().test_file_hashes["tests/test_a.py"] != old["tests/test_a.py"]  # edit already handled

    _refresh_test_file_baseline(full_run=True)
    assert state().test_file_hashes == compute_test_file_hashes(["tests/test_a.py::t"])
    reset_state()


def test_cache_invalidation_glob_matches_top_level_file(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mutmut.__main__,
        "config",
        lambda: _config_for_invalidation(cache_invalidation_files=["tests/**/*.py"]),
    )
    pathlib.Path("tests/sub").mkdir(parents=True)
    pathlib.Path("tests/test_ops.py").write_text("x = 1")
    pathlib.Path("tests/sub/test_deep.py").write_text("x = 1")
    state().old_watched_file_hashes = {
        "tests/test_ops.py": "deadbeef0000",
        "tests/sub/test_deep.py": "deadbeef0000",
    }

    changed = _changed_hashed_files(restrict_to=["tests/**/*.py"])

    assert changed == {"tests/test_ops.py", "tests/sub/test_deep.py"}
    reset_state()


# --- git-based change detection (soft dependency) ---

_GIT = shutil.which("git")
requires_git = pytest.mark.skipif(_GIT is None, reason="git not installed")


def _git(args, cwd):
    subprocess.run([_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_repo(path):
    _git(["init"], path)
    _git(["config", "user.email", "t@example.com"], path)
    _git(["config", "user.name", "Test"], path)
    _git(["config", "commit.gpgsign", "false"], path)


def _commit_all(path, message="commit"):
    _git(["add", "-A"], path)
    _git(["commit", "-m", message], path)


@requires_git
def test_git_head_returns_commit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("1")
    _commit_all(tmp_path)

    head = git_head()

    assert head and len(head) == 40


def test_git_head_none_outside_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert git_head() is None


@requires_git
def test_git_changed_non_py_files_detects_and_excludes_python(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "conf.yml").write_text("a: 1")
    (tmp_path / "mod.py").write_text("x = 1")
    _commit_all(tmp_path)
    base = git_head()

    (tmp_path / "conf.yml").write_text("a: 2")  # tracked non-.py modified
    (tmp_path / "mod.py").write_text("x = 2")  # tracked .py modified (excluded)
    (tmp_path / "data.sql").write_text("select 1")  # new untracked non-.py

    assert git_changed_non_py_files(base) == {"conf.yml", "data.sql"}


@requires_git
def test_git_changed_non_py_files_in_subdirectory_of_repo(tmp_path, monkeypatch):
    project = tmp_path / "pkg"
    (project / "data").mkdir(parents=True)
    _init_repo(tmp_path)
    (project / "data" / "x.json").write_text("1")
    (tmp_path / "other.json").write_text("1")
    _commit_all(tmp_path)
    monkeypatch.chdir(project)
    base = git_head()

    (project / "data" / "x.json").write_text("2")
    (project / "new.sql").write_text("select 1")
    (tmp_path / "other.json").write_text("2")  # outside of the project

    # relative to the project, like the patterns in cache_invalidation_exclude
    assert git_changed_non_py_files(base) == {"data/x.json", "new.sql", "../other.json"}


@requires_git
def test_git_changed_non_py_files_bad_ref_returns_none(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "a.txt").write_text("1")
    _commit_all(tmp_path)

    assert git_changed_non_py_files("deadbeef" * 5) is None


@requires_git
def test_changed_dependency_files_prefers_git_over_curated_list(tmp_path, monkeypatch):
    """Git catches a non-.py file that is not in the curated watched list."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "config.yaml").write_text("a: 1")
    _commit_all(tmp_path)
    state().old_git_commit = git_head()
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())

    (tmp_path / "config.yaml").write_text("a: 2")

    assert "config.yaml" in _changed_dependency_files()
    reset_state()


@requires_git
def test_use_git_change_detection_false_falls_back_to_curated(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "config.yaml").write_text("a: 1")
    _commit_all(tmp_path)
    state().old_git_commit = git_head()
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(use_git_change_detection=False))

    (tmp_path / "config.yaml").write_text("a: 2")

    # config.yaml is not in the curated list and git is disabled -> not reported
    assert "config.yaml" not in _changed_dependency_files()
    reset_state()


@requires_git
def test_default_exclude_drops_noisy_files(tmp_path, monkeypatch):
    """Docs / markdown changes are dropped by the default exclude list."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "README.md").write_text("hi")
    (tmp_path / "config.yaml").write_text("a: 1")
    _commit_all(tmp_path)
    state().old_git_commit = git_head()
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())

    (tmp_path / "README.md").write_text("changed")
    (tmp_path / "config.yaml").write_text("a: 2")

    changed = _changed_dependency_files()
    assert "config.yaml" in changed
    assert "README.md" not in changed
    reset_state()


@requires_git
def test_user_exclude_pattern_drops_file(tmp_path, monkeypatch):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "noisy.json").write_text("1")
    _commit_all(tmp_path)
    state().old_git_commit = git_head()
    monkeypatch.setattr(
        mutmut.__main__, "config", lambda: _config_for_invalidation(cache_invalidation_exclude=["*.json"])
    )

    (tmp_path / "noisy.json").write_text("2")

    assert "noisy.json" not in _changed_dependency_files()
    reset_state()


@requires_git
def test_registered_file_is_immune_to_exclusion(tmp_path, monkeypatch):
    """A file explicitly registered in cache_invalidation_files is never excluded."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "notes.md").write_text("a")  # *.md is excluded by default
    _commit_all(tmp_path)
    state().old_git_commit = git_head()
    monkeypatch.setattr(
        mutmut.__main__, "config", lambda: _config_for_invalidation(cache_invalidation_files=["notes.md"])
    )

    (tmp_path / "notes.md").write_text("b")

    assert "notes.md" in _changed_dependency_files()
    reset_state()


@requires_git
def test_git_tracked_non_py_files_lists_tracked_and_excludes_python(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "config.yaml").write_text("a: 1")
    (tmp_path / "mod.py").write_text("x = 1")
    _commit_all(tmp_path)
    (tmp_path / "data.sql").write_text("select 1")  # untracked but not ignored

    tracked = git_tracked_non_py_files()

    assert "config.yaml" in tracked
    assert "data.sql" in tracked
    assert "mod.py" not in tracked


@requires_git
def test_baseline_records_git_files_for_gitless_fallback(tmp_path, monkeypatch):
    """A full run with git records all tracked non-.py files, so a later run without
    git can still detect changes to them by re-hashing."""
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "config.yaml").write_text("a: 1")
    (tmp_path / "README.md").write_text("hi")  # excluded by default
    _commit_all(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation())

    _refresh_change_detection_baseline()
    baseline = state().watched_file_hashes
    assert "config.yaml" in baseline  # recorded for the gitless fallback
    assert "README.md" not in baseline  # noise stays out of the baseline

    # simulate a later run in an environment without git
    state().old_watched_file_hashes = baseline
    state().old_git_commit = None
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(use_git_change_detection=False))
    (tmp_path / "config.yaml").write_text("a: 2")

    assert "config.yaml" in _changed_dependency_files()
    reset_state()


def _repo_with_committed_file(tmp_path, monkeypatch, **config_overrides):
    reset_state()
    monkeypatch.chdir(tmp_path)
    _init_repo(tmp_path)
    (tmp_path / "config.yaml").write_text("committed")
    _commit_all(tmp_path)
    monkeypatch.setattr(mutmut.__main__, "config", lambda: _config_for_invalidation(**config_overrides))


def _record_full_run():
    """The baseline that a full run saves, as the next run loads it."""
    _refresh_change_detection_baseline()
    state().old_git_commit = state().git_commit
    state().old_watched_file_hashes = dict(state().watched_file_hashes)


@requires_git
def test_file_edited_at_the_full_run_and_restored_later_is_reported(tmp_path, monkeypatch):
    """The results were made with the edited file, and git compares with the commit, which the file equals again."""
    _repo_with_committed_file(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text("edited, not committed")
    _record_full_run()

    (tmp_path / "config.yaml").write_text("committed")

    assert _changed_dependency_files() == {"config.yaml"}
    reset_state()


@requires_git
def test_file_restored_after_the_full_run_resets_the_results_with_rerun(tmp_path, monkeypatch):
    _repo_with_committed_file(tmp_path, monkeypatch, on_dependency_change="rerun")
    _write_meta({"mymod.x_foo__mutmut_1": 1})
    (tmp_path / "config.yaml").write_text("edited, not committed")
    _record_full_run()
    state().old_config_fingerprint = _config_for_invalidation().config_fingerprint()

    (tmp_path / "config.yaml").write_text("committed")

    assert _apply_config_change_invalidation({}) is True
    assert _load_results() == {"mymod.x_foo__mutmut_1": None}
    reset_state()


@requires_git
def test_file_edited_at_the_full_run_is_not_reported_while_it_stays_as_it_was(tmp_path, monkeypatch):
    _repo_with_committed_file(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text("edited, not committed")
    _record_full_run()

    assert _changed_dependency_files() == set()
    reset_state()


@requires_git
def test_untracked_file_is_reported_only_when_it_changes(tmp_path, monkeypatch):
    _repo_with_committed_file(tmp_path, monkeypatch)
    (tmp_path / "data.sql").write_text("select 1")
    _record_full_run()

    assert _changed_dependency_files() == set()

    (tmp_path / "data.sql").write_text("select 2")

    assert _changed_dependency_files() == {"data.sql"}
    reset_state()


@requires_git
def test_setup_py_is_watched_with_git_as_without(tmp_path, monkeypatch):
    """`setup.py` is a watched file, and git detection leaves out every `.py` file."""
    _repo_with_committed_file(tmp_path, monkeypatch)
    (tmp_path / "setup.py").write_text("from setuptools import setup\n\nsetup(name='a')\n")
    _commit_all(tmp_path)
    _record_full_run()

    (tmp_path / "setup.py").write_text("from setuptools import setup\n\nsetup(name='b')\n")

    assert _changed_dependency_files() == {"setup.py"}
    reset_state()


@requires_git
@pytest.mark.parametrize("commit", [False, True])
def test_edited_deleted_and_new_files_are_reported_committed_or_not(tmp_path, monkeypatch, commit):
    _repo_with_committed_file(tmp_path, monkeypatch)
    (tmp_path / "gone.yaml").write_text("a file that is deleted")
    _commit_all(tmp_path)
    _record_full_run()

    (tmp_path / "config.yaml").write_text("edited")
    (tmp_path / "gone.yaml").unlink()
    (tmp_path / "new.sql").write_text("a new file with another content, so that git does not see a rename")
    if commit:
        _commit_all(tmp_path)

    assert _changed_dependency_files() == {"config.yaml", "gone.yaml", "new.sql"}
    reset_state()


class TestRegisterMutantResult:
    """_register_mutant_result writes a finished worker's verdict onto its meta file."""

    @staticmethod
    def _mutation_data(tmp_path, mutant_name):
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = tmp_path / "mymod.py.meta"
        data.exit_code_by_key = {mutant_name: None}
        return data

    def test_records_exit_code_and_duration(self, tmp_path):
        mutant_name = "mymod.x_foo__mutmut_1"
        data = self._mutation_data(tmp_path, mutant_name)

        _register_mutant_result(
            MutantResult(mutant_name=mutant_name, exit_code=1, duration=1.5),
            {mutant_name: data},
        )

        assert data.exit_code_by_key[mutant_name] == 1
        assert data.durations_by_key[mutant_name] == 1.5

    def test_persists_the_result(self, tmp_path):
        mutant_name = "mymod.x_foo__mutmut_1"
        data = self._mutation_data(tmp_path, mutant_name)

        _register_mutant_result(
            MutantResult(mutant_name=mutant_name, exit_code=33, duration=0.0),
            {mutant_name: data},
        )

        reloaded = SourceFileMutationData(path="mymod.py")
        reloaded.meta_path = data.meta_path
        reloaded.load()
        assert reloaded.exit_code_by_key[mutant_name] == 33

    def test_rejects_a_mutant_the_meta_file_does_not_know(self, tmp_path):
        """A name mismatch must fail loudly instead of inventing a phantom mutant."""
        data = self._mutation_data(tmp_path, "mymod.x_foo__mutmut_1")
        unknown = "mymod.x_foo__mutmut_99"

        with pytest.raises(AssertionError, match=unknown):
            _register_mutant_result(
                MutantResult(mutant_name=unknown, exit_code=1, duration=0.1),
                {unknown: data},
            )

        assert unknown not in data.exit_code_by_key


class TestSourceFileMutationDataLoad:
    """load() must treat an unusable cache file like a missing one."""

    @staticmethod
    def _meta_path(tmp_path):
        meta_path = tmp_path / "mutants" / "mymod.py.meta"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        return meta_path

    def test_round_trip(self, tmp_path):
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = self._meta_path(tmp_path)
        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 1}
        data.durations_by_key = {"mymod.x_foo__mutmut_1": 0.5}
        data.source_span_by_key = {"mymod.x_foo__mutmut_1": SourceSpan(2, 4, 2, 9)}
        data.removed_span_by_key = {"mymod.x_foo__mutmut_1": SourceSpan(2, 0, 3, 0)}
        data.save()

        reloaded = SourceFileMutationData(path="mymod.py")
        reloaded.meta_path = data.meta_path
        reloaded.load()
        assert reloaded.exit_code_by_key == {"mymod.x_foo__mutmut_1": 1}
        assert reloaded.durations_by_key == {"mymod.x_foo__mutmut_1": 0.5}
        assert reloaded.source_span_by_key == data.source_span_by_key
        assert reloaded.removed_span_by_key == data.removed_span_by_key
        assert reloaded.source_span_by_key["mymod.x_foo__mutmut_1"].start_line == 2

    def test_a_save_that_is_interrupted_keeps_the_earlier_results(self, tmp_path, monkeypatch):
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = self._meta_path(tmp_path)
        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 1}
        data.save()

        def interrupted_write(path, *args, **kwargs):
            path.write_bytes(b"")  # opening a file to write to it empties it
            raise KeyboardInterrupt

        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 0}
        with monkeypatch.context() as m:
            m.setattr(Path, "write_text", interrupted_write)
            with pytest.raises(KeyboardInterrupt):
                data.save()

        assert data.load() is True
        assert data.exit_code_by_key == {"mymod.x_foo__mutmut_1": 1}

        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 0}
        data.save()
        assert [path.name for path in data.meta_path.parent.iterdir()] == ["mymod.py.meta"]

    def test_save_while_another_program_reads_the_file_on_windows(self, tmp_path, monkeypatch):
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = self._meta_path(tmp_path)

        def replace(source, destination):
            raise PermissionError(5, "Access is denied", str(source))

        monkeypatch.setattr(os, "replace", replace)
        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 1}
        data.save()

        assert data.load() is True
        assert data.exit_code_by_key == {"mymod.x_foo__mutmut_1": 1}
        assert [path.name for path in data.meta_path.parent.iterdir()] == ["mymod.py.meta"]

    def test_missing_meta_file_is_fine(self, tmp_path):
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = self._meta_path(tmp_path)
        data.exit_code_by_key = {"stale": 1}
        data.first_failing_test_by_key = {"stale": "tests/test_a.py::test_one"}
        assert data.load() is False
        assert data.exit_code_by_key == {}
        assert data.first_failing_test_by_key == {}

    @pytest.mark.parametrize(
        "contents",
        [
            "",
            '{"exit_code_by_key": {"mymod.x_foo__mutmut_1": 1,',
            "this is not json",
            "{}",
            "[]",
            '{"exit_code_by_key": [], "durations_by_key": {}, "estimated_durations_by_key": {}}',
            '{"exit_code_by_key": {"x": []}, "durations_by_key": {}, "estimated_durations_by_key": {}}',
            '{"exit_code_by_key": {"x": true}, "durations_by_key": {}, "estimated_durations_by_key": {}}',
            '{"exit_code_by_key": {}, "durations_by_key": {"x": []}, "estimated_durations_by_key": {}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {"x": {}}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "hash_by_function_name": {"x": 42}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "first_failing_test_by_key": []}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "first_failing_test_by_key": {"x": 42}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "first_failing_test_by_key": {"x": null}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "first_failing_test_by_key": {"x": true}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "first_failing_test_by_key": {"x": []}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "source_span_by_key": {"x": "abcd"}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "removed_span_by_key": {"x": [1, 2, 3, "4"]}}',
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "removed_span_by_key": {"x": [1, 2, 3, true]}}',
        ],
    )
    def test_torn_meta_file_is_treated_like_a_missing_one(self, tmp_path, contents):
        """A run killed mid-write can leave an empty or truncated .meta behind;
        load() must not crash with JSONDecodeError but reset to empty state and return False."""
        meta_path = self._meta_path(tmp_path)
        meta_path.write_text(contents)

        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        data.exit_code_by_key = {"stale": 1}
        data.hash_by_function_name = {"stale": "hash"}
        data.type_check_error_by_key = {"stale": "err"}
        data.first_failing_test_by_key = {"stale": "tests/test_a.py::test_one"}
        data.durations_by_key = {"stale": 1.0}
        data.estimated_time_of_tests_by_mutant = {"stale": 2.0}
        data.source_span_by_key = {"stale": SourceSpan(1, 0, 1, 1)}
        data.removed_span_by_key = {"stale": SourceSpan(1, 0, 1, 1)}
        assert data.load() is False
        assert data.exit_code_by_key == {}
        assert data.hash_by_function_name == {}
        assert data.type_check_error_by_key == {}
        assert data.first_failing_test_by_key == {}
        assert data.durations_by_key == {}
        assert data.estimated_time_of_tests_by_mutant == {}
        assert data.source_span_by_key == {}
        assert data.removed_span_by_key == {}

    def test_first_failing_test_round_trip(self, tmp_path):
        meta_path = self._meta_path(tmp_path)
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        data.exit_code_by_key = {"mymod.x_foo__mutmut_1": 1}
        data.first_failing_test_by_key = {"mymod.x_foo__mutmut_1": "tests/test_a.py::test_one"}
        data.save()

        reloaded = SourceFileMutationData(path="mymod.py")
        reloaded.meta_path = meta_path
        assert reloaded.load() is True
        assert reloaded.first_failing_test_by_key == {"mymod.x_foo__mutmut_1": "tests/test_a.py::test_one"}

    def test_legacy_meta_without_first_failing_test_defaults_to_empty(self, tmp_path):
        meta_path = self._meta_path(tmp_path)
        meta_path.write_text(
            '{"exit_code_by_key": {"mymod.x_foo__mutmut_1": 1}, "durations_by_key": {}, "estimated_durations_by_key": {}}'
        )
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        data.first_failing_test_by_key = {"stale": "tests/test_a.py::test_one"}
        assert data.load() is True
        assert data.first_failing_test_by_key == {}

    def test_valid_zero_mutant_meta_file_returns_true(self, tmp_path):
        meta_path = self._meta_path(tmp_path)
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        data.save()

        reloaded = SourceFileMutationData(path="mymod.py")
        reloaded.meta_path = meta_path
        assert reloaded.load() is True
        assert reloaded.exit_code_by_key == {}
        assert reloaded.hash_by_function_name == {}

    def test_unexpected_meta_keys_still_raise(self, tmp_path):
        meta_path = self._meta_path(tmp_path)
        meta_path.write_text(
            '{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}, "extra": 1}'
        )
        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        with pytest.raises(AssertionError, match="unexpected keys"):
            data.load()

    def test_os_error_propagation_controlled_by_ignore_os_errors(self, tmp_path, monkeypatch):
        meta_path = self._meta_path(tmp_path)
        meta_path.write_text('{"exit_code_by_key": {}, "durations_by_key": {}, "estimated_durations_by_key": {}}')
        real_open = open
        meta_resolved = meta_path.resolve()

        def deny_meta_open(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)) and Path(file).resolve() == meta_resolved:
                raise PermissionError("temporary meta access denied")
            return real_open(file, *args, **kwargs)

        data = SourceFileMutationData(path="mymod.py")
        data.meta_path = meta_path
        data.exit_code_by_key = {"stale": 1}

        monkeypatch.setattr("builtins.open", deny_meta_open)
        with pytest.raises(PermissionError, match="temporary meta access denied"):
            data.load(ignore_os_errors=False)
        assert data.exit_code_by_key == {"stale": 1}

        assert data.load() is False
        assert data.exit_code_by_key == {}

        monkeypatch.setattr("builtins.open", real_open)
        meta_path.write_text("{")
        data.exit_code_by_key = {"stale": 1}
        assert data.load(ignore_os_errors=False) is False
        assert data.exit_code_by_key == {}

        meta_path.unlink()
        data.exit_code_by_key = {"stale": 1}
        assert data.load(ignore_os_errors=False) is False
        assert data.exit_code_by_key == {}
