"""This module contains the mutations for indidvidual nodes, e.g. replacing a != b with a == b."""

import cmath
import math
import re
import unicodedata
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Sequence
from typing import Any
from typing import cast

import libcst as cst
import libcst.matchers as m

OPERATORS_TYPE = Sequence[
    tuple[
        type,
        str,
        Callable[[Any], Iterable[cst.CSTNode]],
    ]
]

# Pattern matching either: (1) escape sequences with case-sensitive parts (preserved as group None),
# or (2) runs of non-backslash characters (captured as group 1 for case transformation).
# For non-raw strings, preserve \xHH, \uHHHH, \UHHHHHHHH, \N{NAME} to avoid equivalent mutants.
NON_ESCAPE_SEQUENCE = re.compile(
    r"\\x[0-9a-fA-F]{2}"  # \xHH
    r"|\\u[0-9a-fA-F]{4}"  # \uHHHH
    r"|\\U[0-9a-fA-F]{8}"  # \UHHHHHHHH
    r"|\\N\{[^}]+\}"  # \N{NAME}
    r"|(\\.)"  # other escapes like \\, \n, \t (group 1, but treat as escape)
    r"|((?<!\\)[^\\]+)"  # OR non-backslash run (group 2, to be transformed)
)


def _stepped(value: float) -> float:
    """Return a float one visible step away from `value`.

    Adding one to a float at or above 2**53, or to one far below 1, gives back
    the same number, so the mutant would be identical to the original and
    impossible to kill (#238). Outside the range where one is a visible step,
    double the value instead, the relative step mutmut 2.x used (#239).
    """
    if value == 0.0 or 1e-5 < abs(value) < 1e5:
        return value + 1
    return value * 2


def operator_number(node: cst.BaseNumber) -> Iterable[cst.BaseNumber]:
    # A float literal too large for a float, like 1e999 (a common way to spell
    # infinity), evaluates to inf. inf + 1 is still inf, which has no literal
    # form, so there is no number mutant to make.
    if isinstance(node, cst.Integer | cst.Float):
        value = node.evaluated_value
        value = value + 1 if isinstance(value, int) else _stepped(value)
        if isinstance(value, float) and math.isinf(value):
            return
        yield node.with_changes(value=repr(value))
    elif isinstance(node, cst.Imaginary):
        # The imaginary part is a float too, so it takes the same step.
        complex_value = complex(0, _stepped(node.evaluated_value.imag))
        if cmath.isinf(complex_value):
            return
        yield node.with_changes(value=repr(complex_value))
    else:
        print("Unexpected number type", node)


def _operator_string(node: cst.BaseString, mutate: Callable[[str, bool], str]) -> Iterable[cst.BaseString]:
    if isinstance(node, cst.SimpleString):
        value = node.value
        old_value = value
        prefix = value[: min([x for x in [value.find('"'), value.find("'")] if x != -1])]
        value = value[len(prefix) :]

        if value.startswith('"""') or value.startswith("'''"):
            # We assume here that triple-quoted stuff are docs or other things
            # that mutation is meaningless for
            return

        # For raw strings (r"..." or R"..."), escape sequences are literal, so case changes are NOT equivalent
        is_raw = "r" in prefix.lower()

        new_value = f"{prefix}{value[0]}{mutate(value[1:-1], is_raw)}{value[-1]}"
        if new_value != value and new_value != old_value:
            yield node.with_changes(value=new_value)


# Raw strings have no escape sequences, so every run of non-backslash characters can change case
RAW_STRING_NON_BACKSLASH = re.compile(r"((?<!\\)[^\\]+)")


def _change_case(value: str, is_raw: bool, change: Callable[[str], str]) -> str:
    if is_raw:
        return RAW_STRING_NON_BACKSLASH.sub(lambda match: change(match.group(1)), value)
    # Regular strings: preserve escape sequences with case-sensitive hex/names
    return NON_ESCAPE_SEQUENCE.sub(lambda match: change(match.group(2)) if match.group(2) else match.group(0), value)


def operator_string_wrap(node: cst.BaseString) -> Iterable[cst.BaseString]:
    yield from _operator_string(node, lambda value, is_raw: "XX" + value + "XX")


def operator_string_lower(node: cst.BaseString) -> Iterable[cst.BaseString]:
    yield from _operator_string(node, lambda value, is_raw: _change_case(value, is_raw, str.lower))


def operator_string_upper(node: cst.BaseString) -> Iterable[cst.BaseString]:
    yield from _operator_string(node, lambda value, is_raw: _change_case(value, is_raw, str.upper))


def operator_lambda(node: cst.Lambda) -> Iterable[cst.Lambda]:
    if m.matches(node, m.Lambda(body=m.Name("None"))):
        yield node.with_changes(body=cst.Integer("0"))
    else:
        yield node.with_changes(body=cst.Name("None"))


def operator_dict_arguments(node: cst.Call) -> Iterable[cst.Call]:
    """mutate dict(a=b, c=d) to dict(aXX=b, c=d) and dict(a=b, cXX=d)"""
    if not m.matches(node.func, m.Name(value="dict")):
        return

    # Python normalizes keyword identifiers before checking for duplicates.
    keywords = {unicodedata.normalize("NFKC", arg.keyword.value) for arg in node.args if arg.keyword}
    for i, arg in enumerate(node.args):
        if not arg.keyword:
            return
        keyword = arg.keyword
        mutated_name = keyword.value + "XX"
        if unicodedata.normalize("NFKC", mutated_name) in keywords:
            continue
        mutated_keyword = keyword.with_changes(value=mutated_name)
        mutated_args = [
            *node.args[:i],
            node.args[i].with_changes(keyword=mutated_keyword),
            *node.args[i + 1 :],
        ]
        yield node.with_changes(args=mutated_args)


def operator_arg_removal(node: cst.Call) -> Iterable[cst.Call]:
    """try to drop each arg in a function call, e.g. foo(a, b) -> foo(b), foo(a)"""
    for i, arg in enumerate(node.args):
        # replace with None
        if arg.star == "" and not m.matches(arg.value, m.Name("None")):
            mutated_arg = arg.with_changes(value=cst.Name("None"))
            yield node.with_changes(args=[*node.args[:i], mutated_arg, *node.args[i + 1 :]])

    if len(node.args) > 1:
        for i in range(len(node.args)):
            arg = node.args[i]
            yield node.with_changes(args=[*node.args[:i], *node.args[i + 1 :]])


supported_symmetric_str_methods_swap = [
    ("lower", "upper"),
    ("upper", "lower"),
    ("lstrip", "rstrip"),
    ("rstrip", "lstrip"),
    ("find", "rfind"),
    ("rfind", "find"),
    ("ljust", "rjust"),
    ("rjust", "ljust"),
    ("index", "rindex"),
    ("rindex", "index"),
    ("removeprefix", "removesuffix"),
    ("removesuffix", "removeprefix"),
    ("partition", "rpartition"),
    ("rpartition", "partition"),
]

supported_unsymmetrical_str_methods_swap = [("split", "rsplit"), ("rsplit", "split")]


def operator_symmetric_string_methods_swap(node: cst.Call) -> Iterable[cst.Call]:
    """try to swap string method to opposite e.g. a.lower() -> a.upper()"""

    for old_call, new_call in supported_symmetric_str_methods_swap:
        if m.matches(node.func, m.Attribute(value=m.DoNotCare(), attr=m.Name(value=old_call))):
            func_name = cst.ensure_type(node.func, cst.Attribute).attr
            yield node.with_deep_changes(func_name, value=new_call)


def operator_unsymmetrical_string_methods_swap(node: cst.Call) -> Iterable[cst.Call]:
    """Try to handle specific mutations of string, which useful only in specific args combination."""
    for old_call, new_call in supported_unsymmetrical_str_methods_swap:
        if m.matches(node.func, m.Attribute(attr=m.Name(value=old_call))):
            if old_call in {"split", "rsplit"}:
                # The logic of this "if" operator described here:
                # https://github.com/boxed/mutmut/pull/394#issuecomment-2977890188
                key_args: set[str] = {a.keyword.value for a in node.args if a.keyword}  # sep or maxsplit or nothing
                if len(node.args) == 2 or "maxsplit" in key_args:
                    func_name = cst.ensure_type(node.func, cst.Attribute).attr
                    yield node.with_deep_changes(func_name, value=new_call)


def operator_remove_unary_ops(node: cst.UnaryOperation) -> Iterable[cst.BaseExpression]:
    if isinstance(node.operator, cst.Not | cst.BitInvert):
        yield node.expression.with_changes(
            lpar=[*node.lpar, *node.expression.lpar],
            rpar=[*node.expression.rpar, *node.rpar],
        )


_keyword_mapping: dict[type[cst.CSTNode], type[cst.CSTNode]] = {
    cst.Is: cst.IsNot,
    cst.IsNot: cst.Is,
    cst.In: cst.NotIn,
    cst.NotIn: cst.In,
    cst.Break: cst.Return,
    cst.Continue: cst.Break,
}


def operator_keywords(node: cst.CSTNode) -> Iterable[cst.CSTNode]:
    yield from _simple_mutation_mapping(node, _keyword_mapping)


def operator_name(node: cst.Name) -> Iterable[cst.CSTNode]:
    name_mappings = {
        "True": "False",
        "False": "True",
        "deepcopy": "copy",
        # TODO: probably need to add a lot of things here... some builtins maybe, what more?
    }
    if node.value in name_mappings:
        yield node.with_changes(value=name_mappings[node.value])


_operator_mapping: dict[type[cst.CSTNode], type[cst.CSTNode]] = {
    cst.Plus: cst.Minus,
    cst.Add: cst.Subtract,
    cst.Minus: cst.Plus,
    cst.Subtract: cst.Add,
    cst.Multiply: cst.Divide,
    cst.Divide: cst.Multiply,
    cst.FloorDivide: cst.Divide,
    cst.Modulo: cst.Divide,
    cst.LeftShift: cst.RightShift,
    cst.RightShift: cst.LeftShift,
    cst.BitAnd: cst.BitOr,
    cst.BitOr: cst.BitAnd,
    cst.BitXor: cst.BitAnd,
    cst.Power: cst.Multiply,
    cst.AddAssign: cst.SubtractAssign,
    cst.SubtractAssign: cst.AddAssign,
    cst.MultiplyAssign: cst.DivideAssign,
    cst.DivideAssign: cst.MultiplyAssign,
    cst.FloorDivideAssign: cst.DivideAssign,
    cst.ModuloAssign: cst.DivideAssign,
    cst.LeftShiftAssign: cst.RightShiftAssign,
    cst.RightShiftAssign: cst.LeftShiftAssign,
    cst.BitAndAssign: cst.BitOrAssign,
    cst.BitOrAssign: cst.BitAndAssign,
    cst.BitXorAssign: cst.BitAndAssign,
    cst.PowerAssign: cst.MultiplyAssign,
    cst.LessThan: cst.LessThanEqual,
    cst.LessThanEqual: cst.LessThan,
    cst.GreaterThan: cst.GreaterThanEqual,
    cst.GreaterThanEqual: cst.GreaterThan,
    cst.Equal: cst.NotEqual,
    cst.NotEqual: cst.Equal,
    cst.And: cst.Or,
    cst.Or: cst.And,
}


def operator_swap_op(node: cst.CSTNode) -> Iterable[cst.CSTNode]:
    if m.matches(
        node,
        m.BinaryOperation() | m.UnaryOperation() | m.BooleanOperation() | m.ComparisonTarget() | m.AugAssign(),
    ):
        typed_node = cast(
            cst.BinaryOperation | cst.UnaryOperation | cst.BooleanOperation | cst.ComparisonTarget | cst.AugAssign,
            node,
        )
        operator = typed_node.operator
        for new_operator in _simple_mutation_mapping(operator, _operator_mapping):
            yield node.with_changes(operator=new_operator)


def operator_augmented_assignment(node: cst.AugAssign) -> Iterable[cst.Assign]:
    """mutate all augmented assignments (+=, *=, |=, etc.) to normal = assignments"""
    yield cst.Assign([cst.AssignTarget(node.target)], node.value, node.semicolon)


def operator_assignment(
    node: cst.Assign | cst.AnnAssign,
) -> Iterable[cst.CSTNode]:
    """mutate `a = b` to `a = None` and `a = None` to `a = ""`"""
    if not node.value:
        # do not mutate `a: sometype` to an assignment `a: sometype = ""`
        return
    if m.matches(node.value, m.Name("None")):
        mutated_value = cst.SimpleString('""')
    else:
        mutated_value = cst.Name("None")  # type: ignore[assignment]

    yield node.with_changes(value=mutated_value)


def operator_match(node: cst.Match) -> Iterable[cst.CSTNode]:
    """Drop the case statements in a match."""
    if len(node.cases) > 1:
        for i in range(len(node.cases)):
            yield node.with_changes(cases=[*node.cases[:i], *node.cases[i + 1 :]])


def operator_if_exp(node: cst.IfExp) -> Iterable[cst.IfExp]:
    """Force a ternary down each branch by neutralising its condition.

    A ternary's two arms are a branch that nothing else here mutates, and
    branch coverage does not see an uncovered arm either, so an untested arm
    reads as a pass twice over.

    The condition is parenthesised before `and False` / `or True` is appended.
    Without the parentheses `and` binds tighter than a top-level `or`, so
    `b or c` would become `b or (c and False)` -- which still takes the true
    branch whenever `b` is truthy, i.e. an almost-always-surviving mutant that
    tests cannot kill. `or True` happens not to need them, but wrapping both
    keeps one rule instead of two.
    """
    parenthesised = node.test.with_changes(lpar=[cst.LeftParen()], rpar=[cst.RightParen()])
    for operator, literal in ((cst.And(), "False"), (cst.Or(), "True")):
        yield node.with_changes(
            test=cst.BooleanOperation(left=parenthesised, operator=operator, right=cst.Name(literal))
        )


# Operators that should be called on specific node types
mutation_operators: OPERATORS_TYPE = [
    (cst.BaseNumber, "number", operator_number),
    (cst.BaseString, "string.wrap", operator_string_wrap),
    (cst.BaseString, "string.lower", operator_string_lower),
    (cst.BaseString, "string.upper", operator_string_upper),
    (cst.Name, "name", operator_name),
    (cst.Assign, "assignment", operator_assignment),
    (cst.AnnAssign, "assignment", operator_assignment),
    (cst.AugAssign, "assignment.augmented", operator_augmented_assignment),
    (cst.UnaryOperation, "operator.unary", operator_remove_unary_ops),
    (cst.Call, "argument.keyword", operator_dict_arguments),
    (cst.Call, "argument.removal", operator_arg_removal),
    (cst.Call, "string.method.swap", operator_symmetric_string_methods_swap),
    (cst.Call, "string.method.swap", operator_unsymmetrical_string_methods_swap),
    (cst.Lambda, "lambda", operator_lambda),
    (cst.CSTNode, "keyword", operator_keywords),
    (cst.CSTNode, "operator", operator_swap_op),
    (cst.Match, "match", operator_match),
    (cst.IfExp, "if_expression", operator_if_exp),
]

# Operators that remove code, like `a = b` -> `a = None`. If such a mutant survives, it shadows
# the other mutants inside the code it removes.
code_removing_operators = {operator_assignment, operator_arg_removal, operator_lambda, operator_match}

mutation_type_names = frozenset(mutation_type for _, mutation_type, _ in mutation_operators)


def _simple_mutation_mapping(
    node: cst.CSTNode, mapping: dict[type[cst.CSTNode], type[cst.CSTNode]]
) -> Iterable[cst.CSTNode]:
    """Yield mutations from the node class mapping"""
    mutated_node_type = mapping.get(type(node))
    if mutated_node_type:
        yield mutated_node_type()


# TODO: detect regexes and mutate them in nasty ways? Maybe mutate all strings as if they are regexes

# TODO: implement removal of inner decorators
