"""Pragma comment parsing for mutation control via LibCST."""

from __future__ import annotations

import io
import re
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass

import libcst as cst
from libcst.metadata import CodeRange
from libcst.metadata import PositionProvider
from libcst.metadata import WhitespaceInclusivePositionProvider

from mutmut.configuration import config
from mutmut.mutation.data import SourceSpan


@dataclass
class IgnoredCode:
    """1-indexed line numbers"""

    no_mutate_lines: set[int]
    ignore_node_lines: set[int]
    ignore_pattern_lines: set[int]
    #: The nodes selected by `do_not_mutate_node_patterns`
    ignore_pattern_nodes: set[cst.CSTNode]


def get_ignored_lines(
    filename: str,
    source: str,
    metadata_wrapper: cst.MetadataWrapper,
    coverage_excluded_lines: set[int] | None = None,
) -> IgnoredCode:
    pragma_visitor = PragmaVisitor(filename)
    metadata_wrapper.visit(pragma_visitor)

    lines_ignored_by_pattern = get_lines_ignored_by_pattern(source)

    # Code excluded from coverage measurement can never be killed by the tests, so it is
    # ignored exactly like a `# pragma: no mutate block` region.
    ignore_node_lines = pragma_visitor.ignore_node_lines
    if coverage_excluded_lines:
        ignore_node_lines = ignore_node_lines | expand_to_full_statements(metadata_wrapper, coverage_excluded_lines)

    return IgnoredCode(
        no_mutate_lines=pragma_visitor.no_mutate_lines,
        ignore_node_lines=ignore_node_lines,
        ignore_pattern_lines=lines_ignored_by_pattern,
        ignore_pattern_nodes=get_nodes_ignored_by_pattern(source, metadata_wrapper),
    )


def expand_to_full_statements(metadata_wrapper: cst.MetadataWrapper, lines: set[int]) -> set[int]:
    """Grow each line in *lines* to cover every line of the statement starting there.

    coverage.py reports only the line a statement starts on, but a mutation can be
    anchored on any line of a multi-line statement, so we need the whole span. The
    original lines are always kept: not every one of them starts a statement, for
    instance `case ...:`, `else:` and `except ...:` are clauses of one."""
    expander = StatementExpander(lines)
    metadata_wrapper.visit(expander)

    return lines | expander.expanded_lines


class StatementExpander(cst.CSTVisitor):
    """Collect the full line span of every statement that starts on one of `lines`.

    Only statements are expanded. A container such as the module or an indented block
    starts on the same line as its first child, so expanding those would swallow the
    code following the excluded part."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, lines: set[int]) -> None:
        self._lines = lines
        self.expanded_lines: set[int] = set()

    def on_visit(self, node: cst.CSTNode) -> bool:
        if isinstance(node, (cst.BaseStatement, cst.BaseSmallStatement)):
            position = self.get_metadata(PositionProvider, node, None)
            if position and position.start.line in self._lines:
                self.expanded_lines.update(range(position.start.line, position.end.line + 1))

        return True


def get_lines_ignored_by_pattern(source: str) -> set[int]:
    matching_lines = set()
    for pattern in config().do_not_mutate_patterns:
        compiled_pattern = re.compile(pattern)
        for i, line in enumerate(_source_lines(source)):
            if compiled_pattern.search(line):
                matching_lines.add(i + 1)

    return matching_lines


def get_nodes_ignored_by_pattern(source: str, metadata_wrapper: cst.MetadataWrapper) -> set[cst.CSTNode]:
    """Return the smallest node that contains each match of `do_not_mutate_node_patterns`.

    The matched code decides how much is ignored: `help=` selects one argument of a call,
    `logger.info(` the whole call, and `def main(` the whole function."""
    lines = _source_lines(source)
    matches: list[SourceSpan] = []
    for pattern in config().do_not_mutate_node_patterns:
        compiled_pattern = re.compile(pattern)
        for i, line in enumerate(lines):
            for match in compiled_pattern.finditer(line):
                # Whitespace belongs to a neighbour node, like the indentation of an argument to
                # the comma before it. With it, a match of `^\s*help=` would select the whole call.
                start = match.end() - len(match.group().lstrip())
                end = match.start() + len(match.group().rstrip())
                if start < end:
                    matches.append(SourceSpan(i + 1, start, i + 1, end))

    if not matches:
        return set()

    # With its whitespace and comments, a node contains all of its children.
    positions = metadata_wrapper.resolve(WhitespaceInclusivePositionProvider)

    return set(_smallest_nodes(metadata_wrapper.module, matches, positions))


def _smallest_nodes(
    node: cst.CSTNode, spans: Sequence[SourceSpan], positions: Mapping[cst.CSTNode, CodeRange]
) -> Iterator[cst.CSTNode]:
    """Yield the smallest node inside `node` that contains each of `spans`.

    For the spans that are in none of its children, this is `node` itself."""
    spans_outside_children = len(spans)
    for child in node.children:
        position = positions.get(child)
        if position is None:
            continue
        child_span = SourceSpan(position.start.line, position.start.column, position.end.line, position.end.column)
        spans_in_child = [span for span in spans if child_span.contains(span)]
        if spans_in_child:
            spans_outside_children -= len(spans_in_child)
            yield from _smallest_nodes(child, spans_in_child, positions)

    if spans_outside_children:
        yield node


def _source_lines(source: str) -> list[str]:
    """Split `source` into lines like Python and libcst, which `str.splitlines` does differently."""
    return io.StringIO(source, newline=None).read().split("\n")


class PragmaParseError(Exception):
    pass


def _parse_pragma_token(comment: cst.Comment | None) -> str | None:
    """Return 'block', 'start', 'end', 'bare', or None."""
    if comment is None:
        return None
    text = comment.value
    if "# pragma:" not in text or "no mutate" not in text:
        return None
    tail = text.partition("no mutate")[-1].strip()
    tokens = tail.lstrip(": ").split(",", 1)[0].split()
    tok = tokens[0] if tokens else None
    if tok in ("block", "start", "end"):
        return tok
    return "bare"


class PragmaVisitor(cst.CSTVisitor):
    """Walk a LibCST tree to collect pragma-suppressed line numbers.

    After visiting, ``no_mutate_lines`` contains lines where individual
    mutations should be suppressed, and ``ignore_node_lines`` contains
    lines where entire AST nodes (and their children) should be skipped."""

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, filename: str):
        self.filename = filename
        self.no_mutate_lines: set[int] = set()
        self.ignore_node_lines: set[int] = set()
        self._context_type: str | None = None
        self._context_start_line: int | None = None

    def _open_context(self, kind: str, line_num: int) -> None:
        if self._context_type is not None:
            raise PragmaParseError(
                f"Cannot open no mutate context at {self.filename}:{line_num}\n"
                f"\tPragma context already opened at {self.filename}:{self._context_start_line}"
            )
        self._context_type = kind
        self._context_start_line = line_num

    def _close_context(self) -> None:
        self._context_type = None
        self._context_start_line = None

    def _scan_empty_lines(self, lines: Sequence[cst.EmptyLine]) -> list[tuple[str, int]]:
        """Scan EmptyLine nodes for pragma comments.

        :param lines: The lines to scan for pragma comments.
        :return: (token, line_number) pairs so callers like ``_scan_body_stmts``
            can react to ``block`` tokens by marking sibling ranges."""
        results: list[tuple[str, int]] = []
        for line in lines:
            if line.comment is None:
                continue
            tok = _parse_pragma_token(line.comment)
            if tok is None:
                continue
            line_num = self.get_metadata(PositionProvider, line).start.line
            if tok == "block":
                self._open_context("block", line_num)
                self.no_mutate_lines.add(line_num)
            elif tok == "start":
                self._open_context("selection", line_num)
                self.no_mutate_lines.add(line_num)
            elif tok == "end":
                if self._context_type != "selection":
                    raise PragmaParseError(
                        f"# pragma: no mutate end at {self.filename}:{line_num} without a # pragma: no mutate start"
                        + (
                            f"\n\tCurrent no mutate context started at {self.filename}:{self._context_start_line}"
                            if self._context_type is not None
                            else ""
                        )
                    )
                if self._context_start_line is None:
                    raise ValueError("Context start line cannot be None")
                self.no_mutate_lines.update(range(self._context_start_line, line_num + 1))
                self._close_context()
            else:
                self.no_mutate_lines.add(line_num)
            results.append((tok, line_num))
        return results

    def _scan_body_stmts(
        self,
        body: Sequence[cst.BaseStatement | cst.BaseCompoundStatement | cst.SimpleStatementLine | cst.MatchCase],
    ) -> None:
        """Scan ``leading_lines`` of each statement for standalone pragmas.

        Shared by ``visit_Module`` (module-level body), ``visit_IndentedBlock``
        (block-level body) and ``visit_Match`` (the ``case`` clauses)."""
        block_from_idx: int | None = None
        for i, stmt in enumerate(body):
            found = self._scan_empty_lines(getattr(stmt, "leading_lines", []))
            for tok, _ in found:
                if tok == "block" and block_from_idx is None:
                    block_from_idx = i
        if block_from_idx is not None:
            for j in range(block_from_idx, len(body)):
                pos = self.get_metadata(PositionProvider, body[j])
                self.no_mutate_lines.update(range(pos.start.line, pos.end.line + 1))
            self._close_context()

    def visit_Module(self, node: cst.Module) -> bool | None:
        self._scan_empty_lines(node.header)
        if self._context_type == "block":
            # A block pragma above the first statement covers the whole file.
            if node.body:
                first, last = (self.get_metadata(PositionProvider, stmt) for stmt in (node.body[0], node.body[-1]))
                self.no_mutate_lines.update(range(first.start.line, last.end.line + 1))
            self._close_context()
        self._scan_body_stmts(node.body)
        return True

    def leave_Module(self, node: cst.Module) -> None:
        self._scan_empty_lines(node.footer)
        if self._context_type == "selection":
            raise PragmaParseError(
                f"Missing no mutate end for start block at {self.filename}:{self._context_start_line}"
            )
        if self._context_type == "block":
            self._close_context()

    def visit_SimpleStatementLine(self, node: cst.SimpleStatementLine) -> bool | None:
        comment = node.trailing_whitespace.comment
        if comment is not None and _parse_pragma_token(comment) is not None:
            # On a multi-line statement the trailing comment sits on the last line,
            # so mark the comment's own line as well as the line the statement starts on.
            self.no_mutate_lines.add(self.get_metadata(PositionProvider, node).start.line)
            self.no_mutate_lines.add(self.get_metadata(PositionProvider, comment).start.line)
        return True

    def visit_ParenthesizedWhitespace(self, node: cst.ParenthesizedWhitespace) -> bool | None:
        # A comment ending a line inside brackets (a call, a literal, a parenthesized
        # condition) belongs to this whitespace node, not to the statement's trailing
        # whitespace, so visit_SimpleStatementLine never sees it.
        if _parse_pragma_token(node.first_line.comment) == "bare":
            line = self.get_metadata(PositionProvider, node).start.line
            self.no_mutate_lines.add(line)
        return True

    def _visit_compound_header(self, node: cst.CSTNode) -> None:
        body = getattr(node, "body", None)
        if isinstance(body, cst.IndentedBlock):
            tok = _parse_pragma_token(body.header.comment)
            if tok is None:
                return
            node_line = self.get_metadata(PositionProvider, node).start.line
            if tok == "block":
                body_pos = self.get_metadata(PositionProvider, body)
                self.ignore_node_lines.add(node_line)
                self.ignore_node_lines.update(range(body_pos.start.line, body_pos.end.line + 1))
            else:
                self.no_mutate_lines.add(node_line)
        elif isinstance(body, cst.SimpleStatementSuite):
            tok = _parse_pragma_token(body.trailing_whitespace.comment)
            if tok is None:
                return
            node_line = self.get_metadata(PositionProvider, node).start.line
            self.no_mutate_lines.add(node_line)

    def visit_If(self, node: cst.If) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_For(self, node: cst.For) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_While(self, node: cst.While) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_With(self, node: cst.With) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_Try(self, node: cst.Try) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_TryStar(self, node: cst.TryStar) -> bool | None:
        self._visit_compound_header(node)
        return True

    # ``else``, ``except``, ``except*`` and ``finally`` are separate nodes owning
    # their own suite, so a pragma on their header line reaches none of the
    # visitors above.
    def visit_Else(self, node: cst.Else) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_ExceptHandler(self, node: cst.ExceptHandler) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_ExceptStarHandler(self, node: cst.ExceptStarHandler) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_Finally(self, node: cst.Finally) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_ClassDef(self, node: cst.ClassDef) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_Match(self, node: cst.Match) -> bool | None:
        # Unlike If/For/While/... a `Match` node has no `body` attribute: its
        # `cases` are a plain sequence of `MatchCase`, not an IndentedBlock, so
        # a trailing comment on the `match ...:` line lives directly on
        # `whitespace_after_colon` instead.
        tok = _parse_pragma_token(node.whitespace_after_colon.comment)
        if tok is not None:
            node_line = self.get_metadata(PositionProvider, node).start.line
            if tok == "block":
                node_pos = self.get_metadata(PositionProvider, node)
                self.ignore_node_lines.add(node_line)
                self.ignore_node_lines.update(range(node_pos.start.line, node_pos.end.line + 1))
            else:
                self.no_mutate_lines.add(node_line)

        self._scan_body_stmts(node.cases)
        self._scan_empty_lines(node.footer)
        # A block pragma in a footer has no statements after it in this body to close its context.
        if self._context_type == "block":
            self._close_context()
        return True

    def visit_MatchCase(self, node: cst.MatchCase) -> bool | None:
        self._visit_compound_header(node)
        return True

    def visit_IndentedBlock(self, node: cst.IndentedBlock) -> bool | None:
        self._scan_body_stmts(node.body)
        self._scan_empty_lines(node.footer)
        # A block pragma in a footer has no statements after it in this body to close its context.
        if self._context_type == "block":
            self._close_context()
        return True
