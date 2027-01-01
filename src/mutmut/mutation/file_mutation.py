"""This module contains code for managing mutant creation for whole files."""

import ast
import hashlib
from collections import defaultdict
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from itertools import islice
from pathlib import Path
from typing import Union
from typing import cast

import libcst as cst
import libcst.matchers as m
from libcst.helpers import get_full_name_for_node
from libcst.metadata import MetadataWrapper
from libcst.metadata import PositionProvider

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.data import LineSpan
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.data import SourceSpan
from mutmut.mutation.mutators import OPERATORS_TYPE
from mutmut.mutation.mutators import code_removing_operators
from mutmut.mutation.mutators import mutation_operators
from mutmut.mutation.mutators import operator_keywords
from mutmut.mutation.mutators import operator_swap_op
from mutmut.mutation.pragma_handling import IgnoredCode
from mutmut.mutation.pragma_handling import get_ignored_lines
from mutmut.mutation.trampoline_templates import GENERATED_MARKER
from mutmut.mutation.trampoline_templates import build_mutants_dict_and_name
from mutmut.mutation.trampoline_templates import mangle_function_name
from mutmut.mutation.trampoline_templates import trampoline_imports
from mutmut.type_checking import TypeCheckingError
from mutmut.type_checking import run_type_checker
from mutmut.utils.file_utils import change_cwd
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import is_mutated_method_name

NEVER_MUTATE_FUNCTION_NAMES = {"__getattribute__", "__setattr__", "__new__"}
NEVER_MUTATE_ENUM_FUNCTION_NAMES = {"__init__", "_generate_next_value_"}
ENUM_BASE_NAMES = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"}
NEVER_MUTATE_FUNCTION_CALLS = {"len", "isinstance"}


def _hash_of_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return hashlib.sha256(ast.dump(node, annotate_fields=False).encode()).hexdigest()[:12]


def compute_function_hashes(
    source_code: str | bytes,
    accept: Callable[[str], bool] | None = None,
    *,
    first_lines: dict[int, str] | None = None,
) -> dict[str, str]:
    """class-qualified mangled key (x_foo / xǁClassǁmethod) -> 12-char sha256 of the func AST."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return {}
    hashes: dict[str, str] = {}

    def _visit(stmts: list[ast.stmt], class_name: str = "") -> None:
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = mangle_function_name(name=node.name, class_name=class_name or None)
                if accept is None or accept(key):
                    hashes[key] = _hash_of_function(node)
                    if first_lines is not None:
                        first = node.decorator_list[0] if node.decorator_list else node
                        first_lines[first.lineno] = key
            elif isinstance(node, ast.ClassDef):
                _visit(node.body, node.name if not class_name else f"{class_name}.{node.name}")

    _visit(tree.body)
    return hashes


def compute_mutant_hashes(mutated_module: ast.Module) -> dict[str, str]:
    """name of each generated function (x_foo__mutmut_1 / xǁClassǁmethod__mutmut_1) -> hash of its AST"""
    hashes: dict[str, str] = {}
    bodies = [mutated_module.body]
    while bodies:
        for node in bodies.pop():
            if isinstance(node, ast.ClassDef):
                bodies.append(node.body)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and is_mutated_method_name(node.name):
                # Functions with the same name also share the names of their mutants, and those are tested together.
                hashes[node.name] = hashes.get(node.name, "") + _hash_of_function(node)
    return hashes


def _compute_mutated_function_hashes(
    source_code: str, module: cst.Module, mutations: Sequence["Mutation"]
) -> dict[str, str]:
    key_by_node: dict[cst.FunctionDef, str] = {}

    def _index(body: Sequence[cst.CSTNode], class_name: str = "") -> None:
        for stmt in body:
            if isinstance(stmt, cst.FunctionDef):
                key_by_node[stmt] = mangle_function_name(name=stmt.name.value, class_name=class_name or None)
            elif isinstance(stmt, cst.ClassDef) and isinstance(stmt.body, cst.IndentedBlock):
                _index(stmt.body.body, stmt.name.value if not class_name else f"{class_name}.{stmt.name.value}")

    _index(module.body)
    mutated = {
        key_by_node[m.contained_by_top_level_function]
        for m in mutations
        if isinstance(m.contained_by_top_level_function, cst.FunctionDef)
        and m.contained_by_top_level_function in key_by_node
    }
    return compute_function_hashes(source_code, accept=lambda key: key in mutated)


@dataclass
class Mutation:
    original_node: cst.CSTNode
    mutated_node: cst.CSTNode
    contained_by_top_level_function: cst.FunctionDef | None
    #: The code this mutation changes
    source_span: SourceSpan | None = None
    #: The code this mutation removes, if it is made by one of the `code_removing_operators`
    removed_span: SourceSpan | None = None


@dataclass(frozen=True)
class MutatedFile:
    """The mutated version of a single source file."""

    code: str
    mutant_names: Sequence[str]
    #: Where each generated function (the mutants and the `__mutmut_orig` copy) ended up in `code`
    line_span_by_function_name: Mapping[str, LineSpan]
    #: Hash of each mutated function, used to detect which functions changed between runs
    hash_by_function_name: Mapping[str, str]
    #: The code in the source file that each mutant changes
    source_span_by_mutant_name: Mapping[str, SourceSpan] = field(default_factory=dict)
    #: The code that each mutant made by one of the `code_removing_operators` removes
    removed_span_by_mutant_name: Mapping[str, SourceSpan] = field(default_factory=dict)


def mutate_file_contents(
    filename: str,
    code: str,
    covered_lines: set[int] | None = None,
    coverage_excluded_lines: set[int] | None = None,
) -> MutatedFile:
    """Create mutations for `code` and merge them to a single mutated file with trampolines."""
    module, mutations, ignored_classes, ignored_functions = create_mutations(
        filename, code, covered_lines, coverage_excluded_lines
    )

    mutated_file = combine_mutations_to_source(module, mutations, ignored_classes, ignored_functions)

    return replace(mutated_file, hash_by_function_name=_compute_mutated_function_hashes(code, module, mutations))


def create_mutations(
    filename: str,
    code: str,
    covered_lines: set[int] | None = None,
    coverage_excluded_lines: set[int] | None = None,
) -> tuple[cst.Module, list[Mutation], set[str], set[str]]:
    """Parse the code and create mutations.

    :param filename: File path forwarded to :class:`PragmaVisitor` for error messages.
    :param code: Python source code to parse and mutate.
    :param covered_lines: If provided, only lines in this set are considered for mutation.
    :param coverage_excluded_lines: Lines coverage.py excludes from measurement. The
        statements starting on them are ignored, like a `# pragma: no mutate block`.
    :return: A tuple of (module, mutations, ignored_classes, ignored_functions)."""
    module = cst.parse_module(code)
    metadata_wrapper = MetadataWrapper(module)

    ignored_code = get_ignored_lines(filename, code, metadata_wrapper, coverage_excluded_lines)

    visitor = MutationVisitor(
        mutation_operators,
        ignored_code,
        covered_lines,
    )
    module = metadata_wrapper.visit(visitor)

    return module, visitor.mutations, visitor.ignored_classes, visitor.ignored_functions


class OuterFunctionProvider(cst.BatchableMetadataProvider[cst.CSTNode | None]):
    """Link all nodes to the top-level function or method that contains them.

    For instance given this module:

    ```
    def foo():
        def bar():
            x = 1
    ```

    Then `self.get_metadata(OuterFunctionProvider, <x>)` returns `<foo>`."""

    def __init__(self) -> None:
        super().__init__()

    def visit_Module(self, node: cst.Module) -> bool:
        for child in node.body:
            if isinstance(child, cst.FunctionDef):
                # mark all nodes inside the function to belong to this function
                child.visit(OuterFunctionVisitor(self, child))
            elif isinstance(child, cst.ClassDef) and isinstance(child.body, cst.IndentedBlock):
                self._visit_class(child)

        # no need to recurse, we already visited all function and class method children
        return False

    def _visit_class(self, node: cst.ClassDef) -> None:
        assert isinstance(node.body, cst.IndentedBlock)
        for method in node.body.body:
            if isinstance(method, cst.ClassDef) and isinstance(method.body, cst.IndentedBlock):
                # the methods of a nested class are top-level functions of their own
                self._visit_class(method)
            else:
                # mark all nodes inside the class method to belong to this method
                method.visit(OuterFunctionVisitor(self, method))


class OuterFunctionVisitor(cst.CSTVisitor):
    """Mark all nodes as children of `top_level_node`."""

    def __init__(self, provider: "OuterFunctionProvider", top_level_node: cst.CSTNode) -> None:
        self.provider = provider
        self.top_level_node = top_level_node
        super().__init__()

    def on_visit(self, node: cst.CSTNode) -> bool:
        self.provider.set_metadata(node, self.top_level_node)
        return True


class _MatchPatternUnaryCollector(cst.CSTVisitor):
    """Collect unary operations inside a match-case pattern.

    Flipping `-`/`+` there can produce invalid syntax (e.g. `case -2`
    becomes `case +2`), so those nodes are skipped by the mutators."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[cst.UnaryOperation] = []

    def on_visit(self, node: cst.CSTNode) -> bool:
        if isinstance(node, cst.UnaryOperation):
            self.nodes.append(node)
        return True


def _literal_value(node: cst.CSTNode) -> object:
    """The value of a literal, or `node` itself if it is something else (e.g. `Color.RED`)."""
    try:
        return ast.literal_eval(cst.Module([]).code_for_node(node))
    except (ValueError, SyntaxError):
        return node


class _NodeCollector(cst.CSTVisitor):
    """Collect a node and everything inside it."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[cst.CSTNode] = []

    def on_visit(self, node: cst.CSTNode) -> bool:
        self.nodes.append(node)
        return True


class _BreakCollector(cst.CSTVisitor):
    """Collect the `break` statements that cannot become a `return`.

    `return` is a syntax error inside an `except*` block and inside a class body, also in a
    loop there, where `break` is allowed. A function defined inside can return again."""

    def __init__(self) -> None:
        super().__init__()
        self.nodes: list[cst.Break] = []

    def on_visit(self, node: cst.CSTNode) -> bool:
        if isinstance(node, cst.Break):
            self.nodes.append(node)
        return not isinstance(node, cst.FunctionDef)


class MutationVisitor(cst.CSTVisitor):
    """Iterate through all nodes in the module and create mutations for them.

    Lines in *ignore_lines* are skipped outright.  Lines in *ignored_node_lines*
    cause the enclosing AST node (and its children) to be skipped, which is used
    for inline ``# pragma: no mutate block`` pragmas.  The nodes in *ignore_pattern_nodes*
    are skipped with their children, which is used for ``do_not_mutate_node_patterns``.
    Several other cases are also skipped (e.g. nodes within type annotations).

    The created mutations will be accessible at `self.mutations`."""

    METADATA_DEPENDENCIES = (PositionProvider, OuterFunctionProvider)

    def __init__(
        self,
        operators: OPERATORS_TYPE,
        ignored_code: IgnoredCode,
        covered_lines: set[int] | None = None,
    ):
        self.mutations: list[Mutation] = []
        self._operators = operators
        self._ignored_lines = ignored_code.no_mutate_lines
        self._covered_lines = covered_lines
        self._ignored_node_lines = ignored_code.ignore_node_lines
        self._ignored_pattern_lines = ignored_code.ignore_pattern_lines
        self._all_ignored_lines = (
            ignored_code.no_mutate_lines | ignored_code.ignore_node_lines | ignored_code.ignore_pattern_lines
        )
        self._ignored_pattern_nodes = ignored_code.ignore_pattern_nodes
        self.ignored_classes: set[str] = set()
        self.ignored_functions: set[str] = set()
        self._enum_creation_hooks: set[cst.FunctionDef] = set()
        self._match_pattern_unary_ops: set[int] = set()
        self._breaks_that_cannot_return: set[int] = set()
        # id of a node in the key of a mapping pattern -> that key, and the values of the other keys
        self._mapping_pattern_keys: dict[int, tuple[cst.CSTNode, list[object]]] = {}
        # names that `typing.Protocol` is imported as (`Protocol`, or an alias), and that its modules are imported as
        self._protocol_names: set[str] = set()
        self._protocol_module_names: set[str] = set()

    def on_visit(self, node: cst.CSTNode) -> bool:
        self._record_protocol_import(node)

        if self._skip_node_and_children(node):
            return False

        if isinstance(node, cst.MatchCase):
            collector = _MatchPatternUnaryCollector()
            node.pattern.visit(collector)
            self._match_pattern_unary_ops.update(map(id, collector.nodes))

        if isinstance(node, cst.MatchMapping):
            keys = [element.key for element in node.elements]
            values = [_literal_value(key) for key in keys]
            for i, key in enumerate(keys):
                key_collector = _NodeCollector()
                key.visit(key_collector)
                for key_node in key_collector.nodes:
                    self._mapping_pattern_keys[id(key_node)] = (key, values[:i] + values[i + 1 :])

        if isinstance(node, cst.ExceptStarHandler | cst.ClassDef):
            break_collector = _BreakCollector()
            node.body.visit(break_collector)
            self._breaks_that_cannot_return.update(map(id, break_collector.nodes))

        if self._should_mutate_node(node):
            self._create_mutations(node)

        # continue to mutate children
        return True

    def _create_mutations(self, node: cst.CSTNode) -> None:
        for t, mutation_type, operator in self._operators:
            if not config().should_mutate_type(mutation_type):
                continue
            if isinstance(node, t):
                if operator is operator_swap_op and id(node) in self._match_pattern_unary_ops:
                    # Swapping -/+ inside a match-case pattern can produce
                    # invalid syntax (e.g. `case -2` becomes `case +2`).
                    continue
                if operator is operator_keywords and id(node) in self._breaks_that_cannot_return:
                    continue
                for mutated_node in operator(node):
                    if self._duplicates_mapping_key(node, mutated_node):
                        continue
                    if self._removes_ignored_code(node, mutated_node):
                        continue
                    if self._changes_only_ignored_nodes(node, mutated_node):
                        continue
                    mutation = Mutation(
                        original_node=node,
                        mutated_node=mutated_node,
                        contained_by_top_level_function=self.get_metadata(OuterFunctionProvider, node, None),  # type: ignore
                        source_span=self._source_span(node),
                        removed_span=self._removed_span(node, mutated_node)
                        if operator in code_removing_operators
                        else None,
                    )
                    self.mutations.append(mutation)

    def _duplicates_mapping_key(self, node: cst.CSTNode, mutated_node: cst.CSTNode) -> bool:
        """Whether the mutation makes two keys of a mapping pattern equal, which is a syntax error
        (e.g. `case {0: a, 1: b}` becomes `case {1: a, 1: b}`)."""
        if id(node) not in self._mapping_pattern_keys:
            return False
        key, other_values = self._mapping_pattern_keys[id(node)]
        mutated_key = mutated_node if key is node else key.deep_replace(node, mutated_node)
        return _literal_value(mutated_key) in other_values

    def _source_span(self, node: cst.CSTNode) -> SourceSpan | None:
        position = self.get_metadata(PositionProvider, node, None)
        if position is None:
            return None
        return SourceSpan(position.start.line, position.start.column, position.end.line, position.end.column)

    def _removed_span(self, node: cst.CSTNode, mutated_node: cst.CSTNode) -> SourceSpan | None:
        """The span of the children of `node` that are not in `mutated_node` anymore.

        The operators build the mutated node with `node.with_changes(...)`, so the children
        that are kept are the very same objects.

        Replacing a plain name or literal, like `x = False` -> `x = None`, does not count as
        removing code. Such mutants often survive (None is falsy too), and would then hide
        the mutants worth looking at, like `x = False` -> `x = True`."""
        kept = {id(child) for child in mutated_node.children}
        removed = [child for child in node.children if id(child) not in kept]
        if all(_is_name_or_literal(child.value if isinstance(child, cst.Arg) else child) for child in removed):
            return None

        spans: list[SourceSpan] = []
        for child in removed:
            span = self._source_span(child)
            if span is None:
                return None
            spans.append(span)

        return SourceSpan(
            *min((span.start_line, span.start_column) for span in spans),
            *max((span.end_line, span.end_column) for span in spans),
        )

    def _removes_ignored_code(self, node: cst.CSTNode, mutated_node: cst.CSTNode) -> bool:
        """Does this mutation delete code that we were told not to mutate?

        Some operators mutate by removing a part of a node: a `case` of a `match`, an
        argument of a call. Such a mutation is anchored on the enclosing node, so the
        line checks in `_should_mutate_node` never get to see the removed lines."""
        if not self._all_ignored_lines or not self._spans_ignored_line(node):
            return False

        kept = {id(child) for child in _walk(mutated_node)}
        for child in _walk(node):
            if id(child) in kept:
                continue
            position = self.get_metadata(PositionProvider, child, None)
            if position and position.start.line in self._all_ignored_lines:
                return True

        return False

    def _changes_only_ignored_nodes(self, node: cst.CSTNode, mutated_node: cst.CSTNode) -> bool:
        """Is every child that this mutation changes ignored by a node pattern?

        Some operators mutate a child from its parent: a call removes an argument, or sets it
        to `None`. Such a mutation is anchored on the call, and `_skip_node_and_children` only
        stops what is anchored on the argument. An argument is ignored together with its value.

        A mutation that changes more is kept: with `style=` ignored, `x = f(style=a)` still
        gets `x = None`."""
        ignored = self._ignored_pattern_nodes
        if not ignored:
            return False

        kept = {id(child) for child in mutated_node.children}
        changed = [child for child in node.children if id(child) not in kept]

        # a node without children, like a name, changes as a whole
        return bool(changed) and all(
            child in ignored or (isinstance(child, cst.Arg) and child.value in ignored) for child in changed
        )

    def _spans_ignored_line(self, node: cst.CSTNode) -> bool:
        position = self.get_metadata(PositionProvider, node, None)
        if position is None:
            return True

        return any(line in self._all_ignored_lines for line in range(position.start.line, position.end.line + 1))

    def _should_mutate_node(self, node: cst.CSTNode) -> bool:
        # currently, the position metadata does not always exist
        # (see https://github.com/Instagram/LibCST/issues/1322)
        position = self.get_metadata(PositionProvider, node, None)
        if position:
            # do not mutate nodes with a pragma: no mutate comment
            if position.start.line in self._ignored_lines:
                return False

            if position.start.line in self._ignored_node_lines:
                return False

            # do not mutate nodes that are not covered
            if self._covered_lines is not None and position.start.line not in self._covered_lines:
                return False

        return True

    def _skip_node_and_children(self, node: cst.CSTNode) -> bool:
        if node in self._ignored_pattern_nodes:
            return True

        position = self.get_metadata(PositionProvider, node, None)
        if position and position.start.line in self._ignored_node_lines:
            if isinstance(node, cst.ClassDef):
                self.ignored_classes.add(node.name.value)
                return True
            elif isinstance(node, cst.FunctionDef):
                self.ignored_functions.add(node.name.value)
                return True
            # other types of nodes (if, elif, for, while, ...) get treated on a line-by-line basis

        if position and position.start.line in self._ignored_pattern_lines:
            if isinstance(node, cst.BaseExpression):
                return True

        if isinstance(node, cst.ClassDef) and _is_enum_class(node):
            self._enum_creation_hooks.update(
                child
                for child in node.body.body
                if isinstance(child, cst.FunctionDef) and child.name.value in NEVER_MUTATE_ENUM_FUNCTION_NAMES
            )
        if node in self._enum_creation_hooks:
            return True

        if (
            isinstance(node, cst.Call)
            and isinstance(node.func, cst.Name)
            and node.func.value in NEVER_MUTATE_FUNCTION_CALLS
        ) or (isinstance(node, cst.FunctionDef) and node.name.value in NEVER_MUTATE_FUNCTION_NAMES):
            return True

        # ignore everything inside of type annotations
        if isinstance(node, cst.Annotation):
            return True

        # default args are executed at definition time
        # We want to prevent e.g. def foo(x = abs(-1)) mutating to def foo(x = abs(None)),
        # which would raise an Exception as soon as the function is defined (can break the whole import)
        # Therefore we only allow simple default values, where mutations should not raise exceptions
        if (
            isinstance(node, cst.Param)
            and node.default
            and not isinstance(node.default, (cst.Name, cst.BaseNumber, cst.BaseString))
        ):
            return True

        # A decorated function is mutated: its decorators stay on the trampoline only, and the copies
        # (original and mutants) carry none but the binding ones (see `function_trampoline_arrangement`).
        # So a decorator runs once, as it would without mutmut (no second `@app.post("/foo")`), it never
        # wraps a copy (`@property` sees the trampoline, a plain function), and its arguments are not
        # mutated (decorator nodes are skipped below).
        # Still skipped: decorators that define SEVERAL functions under one name, whose copies would collide,
        # and caching decorators -- a cache on the trampoline answers every mutant from what the parent
        # process computed before forking, so the mutants would never run (false survivors), and
        # compiling decorators (numba, torch.jit), which would compile the trampoline.
        if isinstance(node, cst.FunctionDef) and any(
            _defines_a_namesake(d.decorator) or _decorator_name(d.decorator) in _SKIPPED_DECORATORS
            for d in node.decorators
        ):
            return True

        # ignore Protocol classes, because
        # 1) the trampoline setup adds the mutant methods (`xǁFooǁbar__mutmut_1`, ...) as members of the protocol,
        #    so classes that implement it structurally no longer conform and type checkers report errors at every
        #    place where they are used as the protocol, which either crashes the type check filter or gets
        #    attributed to unrelated mutants
        # 2) method stubs are never executed, so mutants of their default arguments cannot be killed
        # This also leaves method bodies of protocols unmutated, including default implementations
        # that explicit subclasses inherit, because mutating them changes the members in the same way.
        if isinstance(node, cst.ClassDef) and self._is_protocol_class(node):
            return True

        # decorators are executed at definition time, so mutating them can raise
        # exceptions on import. A decorated class is still recursed into, because
        # its decorator is kept on the original class and only its methods get
        # trampolines, so reasons 1) and 3) above do not apply to it.
        if isinstance(node, cst.Decorator):
            return True

        return False

    def _is_protocol_class(self, node: cst.ClassDef) -> bool:
        """Does this class list `typing.Protocol` (or `Protocol[T]`, or the `typing_extensions` one) among its bases?

        A class is only a protocol if it lists `Protocol` explicitly, so subclasses of a protocol
        that do not are regular classes and still get mutated. The base is resolved through the
        imports, so other classes named `Protocol` (`asyncio.Protocol`, ...) are not matched."""
        for base in node.bases:
            value = base.value
            if isinstance(value, cst.Subscript):
                value = value.value
            if isinstance(value, cst.Name) and value.value in self._protocol_names:
                return True
            if (
                isinstance(value, cst.Attribute)
                and value.attr.value == "Protocol"
                and isinstance(value.value, cst.Name)
                and value.value.value in self._protocol_module_names
            ):
                return True
        return False

    def _record_protocol_import(self, node: cst.CSTNode) -> None:
        """Record the names under which `typing.Protocol` and its modules are imported."""
        if isinstance(node, cst.Import):
            for alias in node.names:
                if alias.evaluated_name in PROTOCOL_MODULES:
                    self._protocol_module_names.add(alias.evaluated_alias or alias.evaluated_name)
        elif (
            isinstance(node, cst.ImportFrom)
            and not node.relative
            and node.module is not None
            and get_full_name_for_node(node.module) in PROTOCOL_MODULES
        ):
            if isinstance(node.names, cst.ImportStar):
                self._protocol_names.add("Protocol")
                return
            for alias in node.names:
                if alias.evaluated_name == "Protocol":
                    self._protocol_names.add(alias.evaluated_alias or "Protocol")


PROTOCOL_MODULES = {"typing", "typing_extensions"}


#: Decorators after which another function of the same name follows in the same scope.
_NAMESAKE_DECORATORS = frozenset({"overload"})
_NAMESAKE_ATTRIBUTES = frozenset({"setter", "getter", "deleter", "register"})

#: Decorators that memoise the decorated function's results.
_CACHING_DECORATORS = frozenset({"cache", "lru_cache", "cached_property"})

#: Decorators that compile the decorated function (numba, torch.jit), so they would compile the
#: trampoline: its dispatch through the mutant dict can't be compiled.
_COMPILING_DECORATORS = frozenset({"jit", "njit", "vectorize", "guvectorize", "cfunc", "stencil", "script"})

_SKIPPED_DECORATORS = _CACHING_DECORATORS | _COMPILING_DECORATORS

#: Decorators that decide how a function binds in its class; the copies need them to be called alike.
BINDING_DECORATORS = frozenset({"staticmethod", "classmethod"})


def _decorator_name(decorator: cst.BaseExpression) -> str | None:
    """The last name of `decorator`: `overload`, `typing.overload` and `overload()` all give `overload`."""
    if isinstance(decorator, cst.Call):
        decorator = decorator.func
    if isinstance(decorator, cst.Name):
        return decorator.value
    if isinstance(decorator, cst.Attribute):
        return decorator.attr.value
    return None


def _defines_a_namesake(decorator: cst.BaseExpression) -> bool:
    """`@overload`, `@x.setter` / `.getter` / `.deleter`, `@f.register`: a sibling shares the name."""
    target = decorator.func if isinstance(decorator, cst.Call) else decorator
    if isinstance(target, cst.Attribute) and target.attr.value in _NAMESAKE_ATTRIBUTES:
        return True
    return _decorator_name(decorator) in _NAMESAKE_DECORATORS


def _binding_decorators(function: cst.FunctionDef) -> list[cst.Decorator]:
    """The decorators a copy keeps: only those deciding how it binds (`staticmethod`, `classmethod`)."""
    return [
        d for d in function.decorators if isinstance(d.decorator, cst.Name) and d.decorator.value in BINDING_DECORATORS
    ]


def _is_enum_class(node: cst.ClassDef) -> bool:
    bases = (base.value.attr if isinstance(base.value, cst.Attribute) else base.value for base in node.bases)
    return any(isinstance(base, cst.Name) and base.value in ENUM_BASE_NAMES for base in bases)


def _is_name_or_literal(node: cst.CSTNode) -> bool:
    return isinstance(node, cst.Name | cst.BaseNumber | cst.SimpleString | cst.Ellipsis)


def _walk(node: cst.CSTNode) -> Iterator[cst.CSTNode]:
    """Yield `node` and every node below it."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


MODULE_STATEMENT = Union[cst.SimpleStatementLine, cst.BaseCompoundStatement]

# convert str trampoline implementations to CST nodes with some whitespace
trampoline_impl_cst = list(cst.parse_module(trampoline_imports).body)
trampoline_impl_cst[-1] = trampoline_impl_cst[-1].with_changes(leading_lines=[cst.EmptyLine(), cst.EmptyLine()])


def combine_mutations_to_source(
    module: cst.Module,
    mutations: Sequence[Mutation],
    ignored_classes: set[str] | None = None,
    ignored_functions: set[str] | None = None,
) -> MutatedFile:
    """Create mutated functions and trampolines for all mutations and compile them to a single source code.

    The function hashes are left empty, as they are computed from the original source code.

    :param module: The original parsed module.
    :param mutations: Mutations that should be applied.
    :param ignored_classes: Class names to skip transformation for (e.g., enums with pragma: no mutate class).
    :param ignored_functions: Function names to skip transformation for (pragma: no mutate function)."""
    ignored_classes = ignored_classes or set()
    ignored_functions = ignored_functions or set()

    # copy start of the module (in particular __future__ imports)
    result: list[MODULE_STATEMENT] = get_statements_until_func_or_class(module.body)
    mutation_names: list[str] = []
    source_span_by_mutant_name: dict[str, SourceSpan] = {}
    removed_span_by_mutant_name: dict[str, SourceSpan] = {}

    def add_mutant_names(mutant_names: Sequence[str], mutants: Sequence[Mutation]) -> None:
        mutation_names.extend(mutant_names)
        for mutant_name, mutant in zip(mutant_names, mutants, strict=True):
            if mutant.source_span is not None:
                source_span_by_mutant_name[mutant_name] = mutant.source_span
            if mutant.removed_span is not None:
                removed_span_by_mutant_name[mutant_name] = mutant.removed_span

    # statements we still need to potentially mutate and add to the result
    remaining_statements = module.body[len(result) :]

    # trampoline functions
    result.extend(trampoline_impl_cst)

    mutations_within_function = group_by_top_level_node(mutations)

    def mutate_class(
        cls: cst.ClassDef, class_name: str
    ) -> tuple[list[MODULE_STATEMENT], cst.ClassDef, list[MODULE_STATEMENT]]:
        """Add trampolines to the methods of `cls` and of the classes nested in it.

        The mutant dicts are module globals, so the top-level class is preceded by their declarations
        and followed by their assignments, where `class_name` (dotted for a nested class) resolves.

        :return: A tuple of (mutant_dict_declaration_nodes, mutated class, mutant_dict_assignment_nodes)"""
        if not isinstance(cls.body, cst.IndentedBlock):
            # we don't mutate single-line classes, e.g. `class A: a = 1; b = 2`
            return [], cls, []

        pre_class_nodes: list[MODULE_STATEMENT] = []
        post_class_nodes: list[MODULE_STATEMENT] = []
        mutated_body: list[cst.BaseStatement] = []
        for method in cls.body.body:
            if isinstance(method, cst.ClassDef):
                nested_pre_class_nodes, nested_class, nested_post_class_nodes = mutate_class(
                    method, f"{class_name}.{method.name.value}"
                )
                pre_class_nodes.extend(nested_pre_class_nodes)
                mutated_body.append(nested_class)
                post_class_nodes.extend(nested_post_class_nodes)
                continue

            method_mutants = mutations_within_function.get(method)
            if not isinstance(method, cst.FunctionDef) or not method_mutants:
                mutated_body.append(method)
                continue

            empty_dict_nodes, nodes, mutant_dict_assignment_nodes, mutant_names = function_trampoline_arrangement(
                method, method_mutants, class_name=class_name
            )
            pre_class_nodes.extend(empty_dict_nodes)
            mutated_body.extend(nodes)
            post_class_nodes.extend(mutant_dict_assignment_nodes)
            add_mutant_names(mutant_names, method_mutants)

        return pre_class_nodes, cls.with_changes(body=cls.body.with_changes(body=mutated_body)), post_class_nodes

    # We now iterate through all top-level nodes.
    # If they are a function or class method, we mutate and add trampolines.
    # Else we keep the original node without modifications.
    for statement in remaining_statements:
        if isinstance(statement, cst.FunctionDef):
            func = statement
            func_mutants = mutations_within_function.get(func)
            if not func_mutants:
                result.append(func)
                continue
            empty_dict_nodes, nodes, mutant_dict_assignment_nodes, mutant_names = function_trampoline_arrangement(
                func, func_mutants, class_name=None
            )
            # Place the mutant dict before any contiguous @overload definitions (including
            # version-dependent if/try blocks) so type checkers still see them with the trampoline.
            overloads_start = len(result)
            while overloads_start > 0 and _is_overload_prefix(result[overloads_start - 1], func.name.value):
                overloads_start -= 1
            result[overloads_start:overloads_start] = empty_dict_nodes
            result.extend(nodes)
            result.extend(mutant_dict_assignment_nodes)
            add_mutant_names(mutant_names, func_mutants)
        elif isinstance(statement, cst.ClassDef):
            pre_class_nodes, mutated_class, post_class_nodes = mutate_class(statement, statement.name.value)
            result.extend(pre_class_nodes)
            result.append(mutated_class)
            result.extend(post_class_nodes)
        else:
            result.append(statement)

    mutated_module = module.with_changes(body=result)
    code, line_spans = render_and_collect_line_spans(mutated_module)
    return MutatedFile(
        code=code,
        mutant_names=mutation_names,
        line_span_by_function_name=line_spans,
        hash_by_function_name={},
        source_span_by_mutant_name=source_span_by_mutant_name,
        removed_span_by_mutant_name=removed_span_by_mutant_name,
    )


def render_and_collect_line_spans(module: cst.Module) -> tuple[str, dict[str, LineSpan]]:
    """Render `module` and record which lines each generated function ended up on.

    Rendering statement by statement produces exactly the same code as `module.code` for the
    same cost, and it tells us how many lines each statement takes up, which is what we need
    for the line span index. Doing it this way means `mutmut show`/`browse`/`apply` can pick a
    single function out of a mutated file without parsing it."""
    parts = [module.code_for_node(empty_line) for empty_line in module.header]
    line_spans: dict[str, LineSpan] = {}
    line = 1 + sum(part.count("\n") for part in parts)

    for statement in module.body:
        part = module.code_for_node(statement)
        collect_line_spans(module, statement, part, start_line=line, line_spans=line_spans)
        parts.append(part)
        line += part.count("\n")

    parts.extend(module.code_for_node(empty_line) for empty_line in module.footer)

    code = "".join(parts)
    if not module.has_trailing_newline:
        # `Module._codegen_impl` drops the last newline in this case
        code = code.removesuffix(module.default_newline)

    return code, line_spans


def collect_line_spans(
    module: cst.Module,
    statement: cst.BaseStatement,
    part: str,
    *,
    start_line: int,
    line_spans: dict[str, LineSpan],
) -> None:
    """Record the line spans of the generated functions in `statement`, which begins on `start_line`.

    :param part: The rendered code of `statement`, as produced by `module.code_for_node`."""
    if isinstance(statement, cst.FunctionDef):
        if is_mutated_method_name(statement.name.value):
            line_spans[statement.name.value] = LineSpan(start_line, start_line + part.count("\n") - 1)
        return

    if not isinstance(statement, cst.ClassDef) or not isinstance(statement.body, cst.IndentedBlock):
        return

    body = statement.body
    if not has_mutated_method(statement):
        # nothing was mutated in this class, so there is no need to render its methods
        return

    child_parts = [module.code_for_node(child) for child in body.body]
    # everything in the class that comes before the body: leading lines, decorators and the `class` statement
    header_line_count = part.count("\n") - sum(child_part.count("\n") for child_part in child_parts) - len(body.footer)

    line = start_line + header_line_count
    for child, child_part in zip(body.body, child_parts, strict=True):
        # a method, or a nested class with methods of its own
        collect_line_spans(module, child, child_part, start_line=line, line_spans=line_spans)
        line += child_part.count("\n")


def has_mutated_method(cls: cst.ClassDef) -> bool:
    """Does `cls`, or a class nested in it, have a method generated for a mutant?"""
    return isinstance(cls.body, cst.IndentedBlock) and any(
        (isinstance(child, cst.FunctionDef) and is_mutated_method_name(child.name.value))
        or (isinstance(child, cst.ClassDef) and has_mutated_method(child))
        for child in cls.body.body
    )


def function_trampoline_arrangement(
    function: cst.FunctionDef, mutants: Iterable[Mutation], class_name: str | None
) -> tuple[Sequence[MODULE_STATEMENT], Sequence[MODULE_STATEMENT], Sequence[MODULE_STATEMENT], Sequence[str]]:
    """Create mutated functions and a trampoline that switches between original and mutated versions.

    :return: A tuple of (mutant_dict_declaration_nodes, method_nodes, mutant_dict_assignment_nodes, mutant names)"""
    method_nodes: list[MODULE_STATEMENT] = []
    mutant_names: list[str] = []

    name = function.name.value
    mangled_name = mangle_function_name(name=name, class_name=class_name) + "__mutmut"
    mutants_dict_name = f"mutants_{mangled_name}"

    mutants_dict_empty_code = f"{mutants_dict_name}: MutantDict = MutantDict()  {GENERATED_MARKER}"
    mutant_dict_declaration_nodes = list(cst.parse_module(mutants_dict_empty_code).body)

    # trampoline with same signature, that forwards the calls to the activated mutant/original method
    # (put first, s.t. it stays next to @overload definitions of this function. mypy needs this)
    decorator_args = [cst.Arg(cst.Name(mutants_dict_name))]
    if any(m.matches(d.decorator, m.Name("classmethod")) for d in function.decorators):
        decorator_args.append(cst.Arg(cst.Name("True"), keyword=cst.Name("is_classmethod")))
    trampoline = function.with_changes(
        decorators=[
            *function.decorators,
            cst.Decorator(cst.Call(func=cst.Name("_mutmut_mutated"), args=decorator_args)),
        ]
    )
    method_nodes.append(trampoline)

    # the copies carry only the decorators that decide how they bind; the others act on the trampoline alone
    copy = function.with_changes(decorators=_binding_decorators(function))

    # copy of original function
    method_nodes.append(copy.with_changes(name=cst.Name(mangled_name + "_orig")))

    # mutated versions of the function
    for i, mutant in enumerate(mutants):
        mutant_name = f"{mangled_name}_{i + 1}"
        mutant_names.append(mutant_name)
        mutated_method = copy.with_changes(name=cst.Name(mutant_name))
        mutated_method = cast(cst.FunctionDef, deep_replace(mutated_method, mutant.original_node, mutant.mutated_node))
        method_nodes.append(mutated_method)

    # mapping of mutant to the mutated method
    mutants_dict_code = build_mutants_dict_and_name(
        mangled_name=mangled_name, mutants=mutant_names, mutants_dict_name=mutants_dict_name, class_name=class_name
    )
    mutant_dict_assignment_nodes = list(cst.parse_module(mutants_dict_code).body)
    mutant_dict_assignment_nodes[0] = mutant_dict_assignment_nodes[0].with_changes(leading_lines=[cst.EmptyLine()])

    return mutant_dict_declaration_nodes, method_nodes, mutant_dict_assignment_nodes, mutant_names


def _iter_block_statements(node: cst.CSTNode) -> Iterator[cst.CSTNode]:
    """Yield nodes at module/control-flow level without descending into functions or classes."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if not isinstance(current, cst.FunctionDef | cst.ClassDef):
            stack.extend(current.children)


def _defines_function_or_class(statement: MODULE_STATEMENT) -> bool:
    if isinstance(statement, cst.FunctionDef | cst.ClassDef):
        return True
    if isinstance(statement, cst.BaseCompoundStatement):
        return any(isinstance(node, cst.FunctionDef | cst.ClassDef) for node in _iter_block_statements(statement))
    return False


def _is_overload_prefix(statement: MODULE_STATEMENT, func_name: str) -> bool:
    if isinstance(statement, cst.FunctionDef):
        return statement.name.value == func_name
    if isinstance(statement, cst.BaseCompoundStatement) and not isinstance(statement, cst.ClassDef):
        return any(
            isinstance(node, cst.FunctionDef) and node.name.value == func_name
            for node in _iter_block_statements(statement)
        )
    return False


def get_statements_until_func_or_class(statements: Sequence[MODULE_STATEMENT]) -> list[MODULE_STATEMENT]:
    """Get all statements until we encounter the first function or class definition"""
    result: list[MODULE_STATEMENT] = []

    for stmt in statements:
        if _defines_function_or_class(stmt):
            return result
        result.append(stmt)

    return result


def group_by_top_level_node(mutations: Sequence[Mutation]) -> Mapping[cst.CSTNode, Sequence[Mutation]]:
    grouped: dict[cst.CSTNode, list[Mutation]] = defaultdict(list)
    for m in mutations:
        if m.contained_by_top_level_function:
            grouped[m.contained_by_top_level_function].append(m)

    return grouped


def deep_replace(
    tree: cst.CSTNode, old_node: cst.CSTNode, new_node: cst.CSTNode
) -> cst.CSTNode | cst.RemovalSentinel | cst.FlattenSentinel[cst.CSTNode]:
    """Like the CSTNode.deep_replace method, except that we only replace up to one occurrence of old_node."""
    return tree.visit(ChildReplacementTransformer(old_node, new_node))


class ChildReplacementTransformer(cst.CSTTransformer):
    def __init__(self, old_node: cst.CSTNode, new_node: cst.CSTNode):
        self.old_node = old_node
        self.new_node = new_node
        self.replaced_node = False

    def on_visit(self, node: cst.CSTNode) -> bool:
        # If the node is one we are about to replace, we shouldn't
        # recurse down it, that would be a waste of time.
        # Also, we stop recursion when we already replaced the node.
        return not (self.replaced_node or node is self.old_node)

    def on_leave(self, original_node: cst.CSTNode, updated_node: cst.CSTNode) -> cst.CSTNode:  # type: ignore[override]
        if original_node is self.old_node:
            self.replaced_node = True
            return self.new_node
        return updated_node


@dataclass
class MutatedMethodLocation:
    file: Path
    function_name: str
    line_number_start: int
    line_number_end: int


@dataclass
class FailedTypeCheckMutant:
    method_location: MutatedMethodLocation
    name: str
    error: TypeCheckingError


def group_by_path(errors: list[TypeCheckingError]) -> dict[Path, list[TypeCheckingError]]:
    grouped: dict[Path, list[TypeCheckingError]] = defaultdict(list)

    for error in errors:
        grouped[error.file_path].append(error)

    return grouped


def mutated_method_locations(path: Path, relative_path: Path) -> list[MutatedMethodLocation]:
    """Return the line range of every mutated method in the mutated file at `path`.

    The ranges come from the line span index written when the mutants were generated, so the
    (often huge) mutated file is not parsed. Files that were only copied to the mutants directory
    have no index, and no mutated methods.

    :param relative_path: `path` relative to the mutants directory."""
    line_spans = MutantLineSpans.load(relative_path)
    if line_spans is None:
        return []

    return [
        MutatedMethodLocation(
            file=path,
            function_name=name,
            line_number_start=span.start,
            line_number_end=span.end,
        )
        for name, span in line_spans.span_by_function_name.items()
    ]


#: End of the name of the copy of a function that has no mutation
ORIGINAL_COPY_SUFFIX = "__mutmut_orig"


def read_line(path: Path, line_number: int) -> str:
    with open(path, encoding="utf-8") as file:
        return next(islice(file, line_number - 1, None), "")


def _places_in_function(error: TypeCheckingError, location: MutatedMethodLocation) -> set[tuple[str, int, str]]:
    """Where a type error is in a generated function, in a form that is the same for all copies of that function.

    A mutant has the lines of the unmutated copy, except that a mutation can add or remove
    lines. The lines above it are then the same counted from the start, and those below it
    counted from the end.
    """
    return {
        ("from start", error.line_number - location.line_number_start, error.error_description),
        ("from end", location.line_number_end - error.line_number, error.error_description),
    }


def filter_mutants_with_type_checker() -> dict[str, FailedTypeCheckMutant]:
    """Runs the type checker on the mutated code, and returns the mutants it rejects.

    A type error is the fault of a mutant when it is in the code of that mutant and the
    unmutated copy of the function (``..._orig``) does not have it in the same place. An
    error that the unmutated copy has too was there before the mutation, or comes from a
    mutant somewhere else: mypy takes the type of ``self.x`` from the first assignment in the
    class, so a mutant that turns ``self.x += 1`` into ``self.x = 1`` changes how every method
    before it is checked. Neither that error nor one outside the generated functions tells
    us which mutant to reject, so no mutant is rejected for them, and they are tested.
    """
    with change_cwd(get_mutants_dir()):
        errors = run_type_checker(config().type_check_command)
        mutants_dir = Path(".").absolute()

    mutants_to_skip: dict[str, FailedTypeCheckMutant] = {}
    not_from_a_mutant: list[TypeCheckingError] = []

    for path, errors_of_file in group_by_path(errors).items():
        relative_path = path.relative_to(mutants_dir)
        mutated_methods = mutated_method_locations(path, relative_path)

        if not mutated_methods:
            continue

        location_by_name = {m.function_name: m for m in mutated_methods}
        errors_by_function_name: dict[str, list[TypeCheckingError]] = defaultdict(list)
        for error in errors_of_file:
            assert error.file_path == path
            location = next(
                (m for m in mutated_methods if m.line_number_start <= error.line_number <= m.line_number_end), None
            )
            if location is None:
                if GENERATED_MARKER not in read_line(path, error.line_number):
                    not_from_a_mutant.append(error)
                continue
            errors_by_function_name[location.function_name].append(error)

        for function_name, errors_of_function in errors_by_function_name.items():
            if function_name.endswith(ORIGINAL_COPY_SUFFIX):
                not_from_a_mutant.extend(errors_of_function)
                continue

            location = location_by_name[function_name]
            places_in_original: set[tuple[str, int, str]] = set()
            original = location_by_name.get(function_name.rpartition("__mutmut_")[0] + ORIGINAL_COPY_SUFFIX)
            if original is not None:
                for error in errors_by_function_name.get(original.function_name, []):
                    places_in_original |= _places_in_function(error, original)

            mutant_name = get_mutant_name(relative_path, function_name)
            for error in errors_of_function:
                if _places_in_function(error, location) & places_in_original:
                    not_from_a_mutant.append(error)
                    continue
                mutants_to_skip[mutant_name] = FailedTypeCheckMutant(
                    method_location=location,
                    name=mutant_name,
                    error=error,
                )

    if not_from_a_mutant:
        # only seen with debug = true: the output of this step is caught
        first = min(not_from_a_mutant, key=lambda e: (e.file_path, e.line_number))
        print(
            f"Ignored {len(not_from_a_mutant)} type error(s) that the code without a mutant also has, or that are "
            f"outside the mutated code. The first: {first.file_path}:{first.line_number} ({first.error_description})"
        )

    return mutants_to_skip
