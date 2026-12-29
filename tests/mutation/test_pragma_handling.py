"""Tests for CST-based pragma comment parsing."""

import libcst as cst
import pytest
from libcst.metadata import MetadataWrapper

from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.mutation.pragma_handling import IgnoredCode
from mutmut.mutation.pragma_handling import PragmaParseError
from mutmut.mutation.pragma_handling import get_ignored_lines


def _parse_ignored_code(filename: str, source: str) -> IgnoredCode:
    module = cst.parse_module(source)
    wrapper = MetadataWrapper(module)
    return get_ignored_lines(filename, source, wrapper)


def _parse_ignored_code_with_exclusions(filename: str, source: str, excluded_lines: set[int]) -> IgnoredCode:
    module = cst.parse_module(source)
    wrapper = MetadataWrapper(module)
    return get_ignored_lines(filename, source, wrapper, excluded_lines)


class TestParsePragmaLines:
    """Tests for PragmaVisitor basic pragma detection."""

    def test_no_pragmas(self):
        source = """
def foo():
    return 1 + 1
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == set()

    def test_simple_no_mutate(self):
        source = """
def foo():
    return 1 + 1  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3}
        assert ignored_code.ignore_node_lines == set()

    def test_no_mutate_class(self):
        source = """
class Foo:  # pragma: no mutate block
    def method(self):
        return 1 + 1
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {2, 3, 4}

    def test_no_mutate_function(self):
        source = """
def foo():  # pragma: no mutate block
    return 1 + 1
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {2, 3}

    def test_mixed_pragmas(self):
        source = """
class Skipped:  # pragma: no mutate block
    def method(self):
        return 1 + 1

def skipped_func():  # pragma: no mutate block
    return 2 + 2

def mutated():
    return 3 + 3  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {10}
        assert ignored_code.ignore_node_lines == {2, 3, 4, 6, 7}

    def test_pragma_no_cover_with_no_mutate(self):
        source = """
def foo():
    return 1 + 1  # pragma: no cover, no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3}
        assert ignored_code.ignore_node_lines == set()

    def test_single_line_function_body(self):
        """body is a SimpleStatementSuite."""
        source = """
def foo(): pass  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {2}
        assert ignored_code.ignore_node_lines == set()

    def test_single_line_if_body(self):
        source = """
if True: pass  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {2}
        assert ignored_code.ignore_node_lines == set()

    def test_other_pragma_ignored(self):
        source = """
def foo():
    return 1 + 1  # pragma: no cover
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == set()


class TestMultiLineStatementPragma:
    """A pragma at the end of a line inside brackets suppresses that line."""

    def test_call_argument(self):
        source = """
def foo(a, b):
    return max(
        a + 1,  # pragma: no mutate
        b - 1,
    )
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}
        assert ignored_code.ignore_node_lines == set()

    def test_dict_entry(self):
        source = """
def foo(a):
    return {
        "x": a * 2,  # pragma: no mutate
        "y": a * 3,
    }
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}

    def test_parenthesized_condition(self):
        source = """
def foo(a, b):
    if (
        a > 1  # pragma: no mutate
        and b > 1
    ):
        return 1
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}

    def test_other_comment_inside_brackets_ignored(self):
        source = """
def foo(a, b):
    return max(
        a + 1,  # just a comment
        b - 1,
    )
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()

    def test_closing_line_of_statement(self):
        source = """
def foo(a, b):
    return max(
        a + 1,
        b * 2)  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 5}


class TestMatchCasePragma:
    """Tests for pragmas on `match` and `case` headers."""

    def test_no_mutate_on_case(self):
        source = """
def foo(tok):
    match tok:
        case 1:  # pragma: no mutate
            return 10
        case _:
            raise Exception("nope")
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}
        assert ignored_code.ignore_node_lines == set()

    def test_no_mutate_on_match(self):
        source = """
def foo(tok):
    match tok:  # pragma: no mutate
        case 1:
            return 10
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3}
        assert ignored_code.ignore_node_lines == set()

    def test_no_mutate_block_on_case(self):
        source = """
def foo(tok):
    match tok:
        case 1:  # pragma: no mutate block
            return 10
            return 11
        case _:
            raise Exception("nope")
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {4, 5, 6}

    def test_no_mutate_block_on_match(self):
        source = """
def foo(tok):
    match tok:  # pragma: no mutate block
        case 1:
            return 10
        case _:
            raise Exception("nope")
    return -1
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {3, 4, 5, 6, 7}

    def test_single_line_case_body(self):
        """case body is a SimpleStatementSuite."""
        source = """
def foo(tok):
    match tok:
        case 1: return 10  # pragma: no mutate
        case _: raise Exception("nope")
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}
        assert ignored_code.ignore_node_lines == set()

    def test_only_matching_case_is_ignored(self):
        source = """
def foo(tok):
    match tok:
        case 1:  # pragma: no mutate
            return 10
        case 2:
            return 20
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4}
        assert ignored_code.ignore_node_lines == set()


class TestBlockPragma:
    """Tests for # pragma: no mutate block."""

    def test_own_line(self):
        source = """
if condition:
    # pragma: no mutate block
    x = 1
    y = 2
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5}

    def test_own_line_with_colon(self):
        source = """
if condition:
    # pragma: no mutate: block
    x = 1
    y = 2
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5}

    def test_inline(self):
        source = """
if condition:  # pragma: no mutate block
    x = 1
    y = 2
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {2, 3, 4}

    def test_does_not_affect_code_after_dedent(self):
        source = """
def foo():
    # pragma: no mutate block
    x = 1
    y = 2

def bar():
    z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5}

    def test_does_not_affect_code_before_comment(self):
        source = """
def foo():
    x = 1
    # pragma: no mutate block
    y = 2
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4, 5}

    def test_includes_nested_indentation(self):
        source = """
def foo():
    # pragma: no mutate block
    if True:
        x = 1
    y = 2
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5, 6}

    def test_inline_only_ignores_deeper(self):
        """Inline block pragma on an if-statement: the else branch at the same
        indentation is NOT ignored because it is not deeper."""
        source = """
if condition:  # pragma: no mutate block
    x = 1
    y = 2
else:
    z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {2, 3, 4}

    def test_with_other_pragmas(self):
        source = """
class Skipped:  # pragma: no mutate block
    pass

def foo():
    # pragma: no mutate block
    x = 1
    y = 2

def bar():
    z = 3  # pragma: no mutate
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {6, 7, 8, 11}
        assert ignored_code.ignore_node_lines == {2, 3}

    def test_block_with_triple_quoted_string(self):
        """Triple-quoted strings with zero-indentation content must not
        break the block tracker -- this was the motivating bug for the
        CST-based rewrite."""
        source = """
def foo():
    # pragma: no mutate block
    x = \"""
this line has zero indentation
""\"
    y = 2
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5, 6, 7}

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(
                """
if condition:
    x = 1
else:  # pragma: no mutate block
    y = 2
""",
                id="if-else",
            ),
            pytest.param(
                """
for item in items:
    x = 1
else:  # pragma: no mutate block
    y = 2
""",
                id="for-else",
            ),
            pytest.param(
                """
while condition:
    x = 1
else:  # pragma: no mutate block
    y = 2
""",
                id="while-else",
            ),
            pytest.param(
                """
try:
    x = 1
except ValueError:  # pragma: no mutate block
    y = 2
""",
                id="except",
            ),
            pytest.param(
                """
try:
    x = 1
except* ValueError:  # pragma: no mutate block
    y = 2
""",
                id="except-star",
            ),
            pytest.param(
                """
try:
    x = 1
finally:  # pragma: no mutate block
    y = 2
""",
                id="finally",
            ),
        ],
    )
    def test_inline_on_compound_arm(self, source):
        """``else``, ``except``, ``except*`` and ``finally`` own their own suite,
        so they need their own visitors."""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == set()
        assert ignored_code.ignore_node_lines == {4, 5}

    def test_inline_on_try_with_except_star(self):
        """``try``/``except*`` parses as ``TryStar``, not ``Try``."""
        source = """
try:  # pragma: no mutate block
    x = 1
except* ValueError:
    y = 2
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_node_lines == {2, 3}

    def test_inline_on_arm_does_not_ignore_siblings(self):
        source = """
if condition:
    x = 1
else:  # pragma: no mutate block
    y = 2
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_node_lines == {4, 5}

    def test_trailing_block_pragma_does_not_leak_to_next_function(self):
        source = """
def a():
    x = 1
    # pragma: no mutate block

def b():
    # pragma: no mutate block
    y = 2
    return y
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4, 7, 8, 9}
        assert ignored_code.ignore_node_lines == set()

    def test_trailing_block_pragma_does_not_leak_into_selection(self):
        source = """
def a():
    x = 1
    # pragma: no mutate block

def b():
    # pragma: no mutate start
    y = 2
    # pragma: no mutate end
    return y
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {4, 7, 8, 9}

    def test_trailing_block_pragma_in_match_case_does_not_leak_to_next_case(self):
        source = """
match value:
    case 1:
        x = 1
        # pragma: no mutate block
    case _:
        # pragma: no mutate block
        y = 2
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {5, 7, 8}

    @pytest.mark.parametrize("separator", ["", "\n"], ids=["no blank line", "blank line"])
    @pytest.mark.parametrize("above", ["", "#!/usr/bin/env python\n# License\n"], ids=["first line", "below comments"])
    def test_block_pragma_at_the_top_covers_the_whole_file(self, above, separator):
        source = f"""{above}# pragma: no mutate block
{separator}import os

def foo(a=1):
    return a + 1

x = 1 + 1
"""
        mutated_file = mutate_file_contents("test.py", source)
        assert mutated_file.mutant_names == []

    @pytest.mark.parametrize(
        "later",
        [
            "# pragma: no mutate block\ndef foo():\n    return 1\n",
            "# pragma: no mutate start\nx = 1\n# pragma: no mutate end\ny = 2\n",
            "def foo():\n    # pragma: no mutate block\n    return 1\n",
        ],
        ids=["block", "start and end", "block in a function"],
    )
    def test_block_pragma_at_the_top_allows_later_pragmas(self, later):
        source = f"# pragma: no mutate block\n\nimport os\n\n{later}"
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines >= set(range(3, len(source.splitlines()) + 1)) - {4}

    def test_block_pragma_in_a_file_without_code(self):
        assert _parse_ignored_code("test.py", "# pragma: no mutate block\n").no_mutate_lines == {1}


class TestSelectionPragma:
    """Tests for # pragma: no mutate start / end pairs."""

    def test_start_end_ignores_enclosed_lines(self):
        source = """
x = 1
# pragma: no mutate start
y = 2
z = 3
# pragma: no mutate end
w = 4
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5, 6}

    def test_start_end_includes_blank_lines(self):
        source = """
# pragma: no mutate start
x = 1

y = 2
# pragma: no mutate end
z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {2, 3, 4, 5, 6}

    def test_start_end_ignores_indentation(self):
        """Selection mode ignores all lines regardless of indent level."""
        source = """
def foo():
    # pragma: no mutate start
    x = 1
    if True:
        y = 2
    # pragma: no mutate end
    z = 3
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {3, 4, 5, 6, 7}

    def test_end_without_start_raises(self):
        source = """
x = 1
# pragma: no mutate end
"""
        with pytest.raises(PragmaParseError, match="without a # pragma: no mutate start"):
            _parse_ignored_code("test.py", source)

    def test_end_without_start_includes_filename(self):
        source = """
x = 1
# pragma: no mutate end
"""
        with pytest.raises(PragmaParseError, match="my_module.py:3"):
            _parse_ignored_code("my_module.py", source)

    def test_start_end_with_other_pragmas(self):
        source = """
a = 1  # pragma: no mutate
# pragma: no mutate start
b = 2
c = 3
# pragma: no mutate end
d = 4
"""
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.no_mutate_lines == {2, 3, 4, 5, 6}


class TestNestedContextErrors:
    """Opening a new no-mutate context inside an existing one raises PragmaParseError."""

    def test_block_inside_block_raises(self):
        source = """
def foo():
    # pragma: no mutate block
    # pragma: no mutate block
    x = 1
"""
        with pytest.raises(PragmaParseError, match="test.py:3"):
            _parse_ignored_code("test.py", source)

    def test_start_inside_block_raises(self):
        source = """
def foo():
    # pragma: no mutate block
    # pragma: no mutate start
    x = 1
    # pragma: no mutate end
"""
        with pytest.raises(PragmaParseError, match="test.py:3"):
            _parse_ignored_code("test.py", source)

    def test_block_inside_selection_raises(self):
        source = """
# pragma: no mutate start
# pragma: no mutate block
x = 1
# pragma: no mutate end
"""
        with pytest.raises(PragmaParseError, match="test.py:2"):
            _parse_ignored_code("test.py", source)

    def test_start_inside_selection_raises(self):
        source = """
# pragma: no mutate start
# pragma: no mutate start
x = 1
# pragma: no mutate end
"""
        with pytest.raises(PragmaParseError, match="test.py:2"):
            _parse_ignored_code("test.py", source)

    def test_error_includes_filename_and_original_context(self):
        source = """
def foo():
    # pragma: no mutate block
    # pragma: no mutate block
    pass
"""
        with pytest.raises(PragmaParseError) as exc_info:
            _parse_ignored_code("my_module.py", source)
        assert "my_module.py:3" in str(exc_info.value)
        assert "my_module.py:4" in str(exc_info.value)

    def test_unclosed_selection_raises(self):
        source = """
x = 1
# pragma: no mutate start
y = 2
"""
        with pytest.raises(PragmaParseError, match="Missing no mutate end"):
            _parse_ignored_code("test.py", source)


class TestDoNotMutatePattern:
    def test_do_not_mutate_pattern_empty(self, patch_config):
        source = """
logger.info("Hello world")
"""
        patch_config("do_not_mutate_patterns", [])
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_pattern_lines == set()

    def test_do_not_mutate_pattern_single_line(self, patch_config):
        source = """
logger.info("Hello world")
"""
        patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_pattern_lines == {2}

    def test_do_not_mutate_pattern_multiline_node(self, patch_config):
        source = """
def foo():
    logger.info(
        "Hello world"
    )
"""
        patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_pattern_lines == {3}

    def test_do_not_mutate_pattern_after_a_form_feed(self, patch_config):
        """A form feed line does not shift the line a pattern matches; libcst does not count it as a break."""
        source = "\x0c\nlogger.info('Hello world')\n"
        patch_config("do_not_mutate_patterns", [r"logger\.\w+\("])
        ignored_code = _parse_ignored_code("test.py", source)
        assert ignored_code.ignore_pattern_lines == {2}


class TestCoverageExcludedLines:
    """Tests for folding coverage.py's excluded lines into the ignored ones."""

    def test_multiline_statement_is_expanded(self):
        source = """
def foo(a, b):
    result = (
        a
        + b
    )
"""
        ignored_code = _parse_ignored_code_with_exclusions("test.py", source, {3})
        assert ignored_code.ignore_node_lines == {3, 4, 5, 6}

    def test_line_that_does_not_start_a_statement_is_kept(self):
        # `case ...:` is a clause of the match statement, not a statement of its own, so
        # there is nothing to expand and the line has to survive on its own.
        source = """
def foo(tok):
    match tok:
        case 1:
            return 10
        case _:
            raise Exception("nope")
"""
        ignored_code = _parse_ignored_code_with_exclusions("test.py", source, {6, 7})
        assert ignored_code.ignore_node_lines == {6, 7}

    def test_module_is_not_expanded(self):
        source = "import os\ndef foo():\n    return 1 + 1"

        ignored_code = _parse_ignored_code_with_exclusions("test.py", source, {1})

        assert ignored_code.ignore_node_lines == {1}


class TestNodePatterns:
    """Tests for the nodes that `do_not_mutate_node_patterns` selects."""

    SOURCE = """
def main(parser):
    # the texts are not tested
    parser.add_argument("x", choices=C, help="h")
    if not parser: raise ValueError("no parser")
"""

    @pytest.mark.parametrize(
        "pattern, node_type, code",
        [
            (r"\bhelp=", cst.Arg, 'help="h"'),
            (r'"h"', cst.SimpleString, '"h"'),
            (r"\.add_argument\(", cst.Call, 'parser.add_argument("x", choices=C, help="h")'),
            (r"raise \w+", cst.Raise, 'raise ValueError("no parser")'),
            (r"def main\(", cst.FunctionDef, SOURCE.lstrip()),
            (r"# the texts", cst.Comment, "# the texts are not tested"),
        ],
    )
    def test_selects_smallest_node_that_contains_the_match(self, patch_config, pattern, node_type, code):
        patch_config("do_not_mutate_node_patterns", [pattern])

        (node,) = _parse_ignored_code("test.py", self.SOURCE).ignore_pattern_nodes

        assert isinstance(node, node_type)
        assert cst.Module([]).code_for_node(node) == code

    def test_selects_one_node_per_match(self, patch_config):
        patch_config("do_not_mutate_node_patterns", [r"\b(choices|help)=", r'"\w+"'])

        nodes = _parse_ignored_code("test.py", self.SOURCE).ignore_pattern_nodes

        assert sorted(cst.Module([]).code_for_node(node) for node in nodes) == ['"h"', '"x"', "choices=C, ", 'help="h"']
