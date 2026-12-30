"""Find the tests that reach the line a mutant changes.

The stats run maps each mutated function to the tests that call it. A test that calls the
function but never runs the line a mutant changes cannot notice the mutant, so running it
for that mutant is wasted time. On Python 3.12 and later the stats run also records, with
``sys.monitoring``, which lines of each mutated function every test runs. A mutant then only
gets the tests that ran its line.

Lines are recorded relative to the function's ``def`` line. The ``__mutmut_orig`` copy in the
mutated file is the original function with another name and only the decorators that decide
how it binds (``staticmethod``, ``classmethod``), so it can have fewer decorator lines than in
the source file, but from ``def`` on its lines are the same. So a line relative to ``def``
means the same in the mutated file and in the source file, where one relative to the first
decorator, ``co_firstlineno`` of the function's code, would not.

Line data is only used while the function's source text is the one it was recorded for. If
the function changed, its mutants get every test that calls it, as without line data.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import io
import linecache
import re
import sys
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import CodeType
from typing import Any

from mutmut.mutation.data import SourceSpan
from mutmut.mutation.trampoline_templates import mangle_function_name
from mutmut.state import state
from mutmut.utils.format_utils import get_module_from_key
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import mangled_name_from_mutant_name

# The sys.monitoring tool ids mutmut may claim. 0 to 2 are for debuggers, coverage and profilers, and
# Hypothesis always uses 3. 5 is meant for optimizers, but one of our recorders needs it next to 4.
_TOOL_IDS = (4, 5)
_TOOL_NAME = "mutmut-line-reach"


def get_monitoring() -> Any:
    """Return ``sys.monitoring``, which only exists from Python 3.12 on."""
    return getattr(sys, "monitoring", None)


def find_free_tool_id(monitoring: Any) -> int | None:
    """Return a ``sys.monitoring`` tool id that mutmut may claim, or None if they are all in use."""
    return next((i for i in _TOOL_IDS if monitoring.get_tool(i) is None), None)


class LineRecorder:
    """Record which lines of the mutated functions run, with ``sys.monitoring`` LINE events.

    Events are only switched on for the code of the ``__mutmut_orig`` copies (and the code
    nested in them, such as lambdas and inner functions), so other code runs at full speed.
    Each line is reported once and then disabled until ``take_hits`` restarts the events for
    the next test.
    """

    def __init__(self, tool_id: int) -> None:
        self._tool_id = tool_id
        self._owner_by_code_id: dict[int, tuple[CodeType, str, int]] = {}
        self._orig_by_function: dict[str, Callable[..., Any]] = {}
        self._hits: set[tuple[str, int]] = set()
        monitoring = get_monitoring()
        disable = monitoring.DISABLE
        owner_by_code_id = self._owner_by_code_id
        hits = self._hits

        def record_line(code: CodeType, line_number: int) -> Any:
            owner = owner_by_code_id.get(id(code))
            if owner is not None:
                _, function, def_line = owner
                hits.add((function, line_number - def_line))
            return disable

        monitoring.register_callback(tool_id, monitoring.events.LINE, record_line)

    def track_function(self, function_key: str, orig_function: Callable[..., Any]) -> None:
        """Start recording the lines that ``orig_function``, the original of ``function_key``, runs.

        A decorator, e.g. a class decorator that wraps every method, may have replaced the
        original with a wrapper: the function it wraps is followed through ``__wrapped__``. If
        that chain loops, or the code found is still not the function the callable is named
        after, nothing is recorded, so its mutants get every test that calls it. The same goes
        if the ``def`` line of the code is not found.
        """
        if self._orig_by_function.get(function_key) is orig_function:
            return
        self._orig_by_function[function_key] = orig_function
        try:
            function = inspect.unwrap(getattr(orig_function, "__func__", orig_function))
        except ValueError:
            return
        code = getattr(function, "__code__", None)
        if code is None or code.co_name != function.__name__ or id(code) in self._owner_by_code_id:
            return
        def_line = get_def_line(code)
        if def_line is None:
            return
        monitoring = get_monitoring()
        for nested_code in iterate_code_objects(code):
            self._owner_by_code_id[id(nested_code)] = (nested_code, function_key, def_line)
            monitoring.set_local_events(self._tool_id, nested_code, monitoring.events.LINE)

    def take_hits(self) -> set[tuple[str, int]]:
        """Return the (function, relative line) pairs run since the last call, and report every line again from now on."""
        hits = set(self._hits)
        self._hits.clear()
        get_monitoring().restart_events()
        return hits

    def stop(self) -> None:
        """Switch off every event this recorder switched on and give its tool id back."""
        monitoring = get_monitoring()
        for code, _, _ in self._owner_by_code_id.values():
            monitoring.set_local_events(self._tool_id, code, monitoring.events.NO_EVENTS)
        monitoring.register_callback(self._tool_id, monitoring.events.LINE, None)
        monitoring.free_tool_id(self._tool_id)
        self._owner_by_code_id.clear()
        self._orig_by_function.clear()
        self._hits.clear()


# The recorder of the stats run in this process, None while no stats run records lines.
# The trampoline reads it on every call in the stats run.
_line_recorder: LineRecorder | None = None


_DEF = re.compile(r"\s*(async\s+)?def\s")


def get_def_line(code: CodeType) -> int | None:
    """The ``def`` line of the function whose code is ``code``, or None if it is not found.

    ``co_firstlineno`` is the line of the first decorator, if there is one. In the mutated file,
    the decorators of a ``__mutmut_orig`` copy are bare names (``staticmethod``,
    ``classmethod``), one per line, perhaps with comments and blank lines around them, so the
    ``def`` is the first line from there on that starts with it.
    """
    # the file may have been read before in this process, e.g. for a traceback, and changed since
    linecache.checkcache(code.co_filename)
    lines = linecache.getlines(code.co_filename)
    for line_number, line in enumerate(lines[code.co_firstlineno - 1 :], start=code.co_firstlineno):
        if _DEF.match(line):
            return line_number
    return None


def iterate_code_objects(code: CodeType) -> Iterator[CodeType]:
    """Yield ``code`` and the code objects nested in it, such as lambdas and inner functions."""
    yield code
    for const in code.co_consts:
        if isinstance(const, CodeType):
            yield from iterate_code_objects(const)


def start_line_recorder() -> LineRecorder | None:
    """Start recording lines for the stats run, or return None where that is not possible.

    Recording needs ``sys.monitoring`` (Python 3.12+) and a free tool id. Without them the
    mutants get every test that calls their function, as before line recording existed.
    """
    global _line_recorder
    # a recorder left over from an earlier stats run would hold on to its tool id
    stop_line_recorder()
    monitoring = get_monitoring()
    if monitoring is None:
        return None
    tool_id = find_free_tool_id(monitoring)
    if tool_id is None:
        return None
    monitoring.use_tool_id(tool_id, _TOOL_NAME)
    _line_recorder = LineRecorder(tool_id)
    return _line_recorder


def stop_line_recorder() -> None:
    """Stop the recorder of this process, if one runs.

    The fork runner collects stats in mutmut's own process and forks the mutant workers from
    it, so a recorder left running would slow down every mutant run.
    """
    global _line_recorder
    if _line_recorder is not None:
        _line_recorder.stop()
        _line_recorder = None


def track_function_lines(function_key: str, orig_function: Callable[..., Any]) -> None:
    """Record the lines of ``orig_function`` from now on, if a stats run records lines."""
    if _line_recorder is not None:
        _line_recorder.track_function(function_key, orig_function)


def credit_line_hits(test_name: str, lines_by_function_and_test: dict[str, dict[str, set[int]]]) -> None:
    """Credit the lines run since the last call to ``test_name``."""
    if _line_recorder is None:
        return
    for function, line in _line_recorder.take_hits():
        if line < 0:
            # cannot happen for code nested in the function, but would not fit format_line_ranges()
            continue
        lines_by_function_and_test.setdefault(function, {}).setdefault(test_name, set()).add(line)


def merge_line_data(
    lines_by_function_and_test: dict[str, dict[str, set[int]]], other: dict[str, dict[str, set[int]]]
) -> None:
    """Add the lines in ``other``, e.g. recorded in another process, to ``lines_by_function_and_test``."""
    for function, lines_by_test in other.items():
        target = lines_by_function_and_test.setdefault(function, {})
        for test, lines in lines_by_test.items():
            target.setdefault(test, set()).update(lines)


def discard_line_hits() -> None:
    """Forget the lines run since the last call, e.g. while pytest collects the tests."""
    if _line_recorder is not None:
        _line_recorder.take_hits()


@dataclass(frozen=True)
class FunctionSource:
    """Where a function is in its source file, as far as line filtering needs to know."""

    #: The line of ``def``, which recorded lines are relative to
    def_line: int
    #: The first line of the body. Mutants before it, e.g. in default arguments, are not filtered.
    body_first_line: int
    #: Hash of the function's source text, comments and blank lines included
    source_hash: str
    #: (first line, last line) of every statement in the body, nested ones included
    statement_lines: tuple[tuple[int, int], ...]


def get_function_sources(source: str) -> dict[str, FunctionSource]:
    """Index the top-level functions and the methods of top-level classes in ``source``.

    The keys are mangled names, like ``x_foo`` or ``xǁClassǁmethod``, the same functions that
    mutmut mutates."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    lines = io.StringIO(source, newline=None).readlines()
    function_sources: dict[str, FunctionSource] = {}

    def add_function(node: ast.FunctionDef | ast.AsyncFunctionDef, class_name: str | None) -> None:
        first_line = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
        end_line = node.end_lineno or node.lineno
        text = "".join(lines[first_line - 1 : end_line])
        statement_lines = tuple(
            (statement.lineno, statement.end_lineno or statement.lineno)
            for body_statement in node.body
            for statement in ast.walk(body_statement)
            if isinstance(statement, ast.stmt)
        )
        key = mangle_function_name(name=node.name, class_name=class_name)
        function_sources[key] = FunctionSource(
            def_line=node.lineno,
            body_first_line=node.body[0].lineno,
            source_hash=hashlib.sha256(text.encode()).hexdigest()[:12],
            statement_lines=statement_lines,
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add_function(node, None)
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add_function(child, node.name)
    return function_sources


_function_sources_by_file: dict[tuple[Path, int, int], dict[str, FunctionSource]] = {}


def get_function_sources_of_file(path: Path) -> dict[str, FunctionSource]:
    """Like ``get_function_sources``, for a source file. Each version of a file is only parsed once."""
    try:
        resolved = path.resolve()
        file_stat = resolved.stat()
    except OSError:
        return {}
    cache_key = (resolved, file_stat.st_mtime_ns, file_stat.st_size)
    if cache_key not in _function_sources_by_file:
        _function_sources_by_file[cache_key] = get_function_sources(resolved.read_text(encoding="utf-8"))
    return _function_sources_by_file[cache_key]


def get_function_sources_by_key(paths: Iterable[Path]) -> dict[str, FunctionSource]:
    """Index the functions of the source files ``paths`` by their key in the stats, like ``pkg.mod.x_foo``."""
    function_sources: dict[str, FunctionSource] = {}
    for path in paths:
        for name, function_source in get_function_sources_of_file(path).items():
            function_sources[get_mutant_name(path, name)] = function_source
    return function_sources


def drop_stale_line_data(function_sources: dict[str, FunctionSource]) -> None:
    """Forget the lines recorded for functions whose source text changed since, or that are gone."""
    lines_by_function = state().lines_by_function_and_test
    hashes = state().line_source_hash_by_function
    for function in list(lines_by_function.keys() | hashes.keys()):
        function_source = function_sources.get(function)
        if function_source is None or hashes.get(function) != function_source.source_hash:
            lines_by_function.pop(function, None)
            hashes.pop(function, None)


def set_line_source_hashes(function_sources: dict[str, FunctionSource]) -> None:
    """Mark the lines recorded for functions without a source hash as recorded for their current source.

    The lines recorded for such functions that are not in ``function_sources`` are forgotten."""
    lines_by_function = state().lines_by_function_and_test
    hashes = state().line_source_hash_by_function
    for function in list(lines_by_function):
        if function in hashes:
            continue
        function_source = function_sources.get(function)
        if function_source is None:
            del lines_by_function[function]
        else:
            hashes[function] = function_source.source_hash


def forget_line_data_of_tests(tests: set[str]) -> None:
    """Forget the lines recorded for ``tests``."""
    for lines_by_test in state().lines_by_function_and_test.values():
        for test in tests & lines_by_test.keys():
            del lines_by_test[test]


def forget_line_data_of_modules(valid_modules: set[str]) -> None:
    """Forget the lines recorded for functions outside ``valid_modules``."""
    for function in list(state().lines_by_function_and_test):
        if get_module_from_key(function) not in valid_modules:
            del state().lines_by_function_and_test[function]
            state().line_source_hash_by_function.pop(function, None)


def get_reach_lines(function_source: FunctionSource, span: SourceSpan) -> range | None:
    """The relative lines of which a test has to run one to reach the code in ``span``.

    That is the lines from the start of the innermost statement around ``span`` to the end of ``span``.
    Python reports no line event for some lines, such as the later lines of a multi-line
    constant tuple, so the line of the mutated code alone could look unreached by every test.
    A compound statement contains its body, so for a mutant in, say, an ``if`` condition the
    ``if`` itself is the innermost statement, and the range stops at the end of the mutant.

    Returns None if the mutant is not to be filtered: in the signature, where default values
    are used by every call, or outside every statement of the body.
    """
    if span.start_line < function_source.body_first_line:
        return None
    enclosing = [
        (first, last)
        for first, last in function_source.statement_lines
        if first <= span.start_line and span.end_line <= last
    ]
    if not enclosing:
        return None
    statement_first_line = max(first for first, _ in enclosing)
    return range(statement_first_line - function_source.def_line, span.end_line - function_source.def_line + 1)


def get_tests_for_mutant(mutant_name: str, path: Path | str | None, span: SourceSpan | None) -> set[str]:
    """The tests to run for a mutant: those that call its function and, where lines were recorded, run its line.

    A test whose lines were not recorded for the function, e.g. one collected on an older
    Python, is kept. If no test is left, no test reaches the mutant.

    :param path: the source file of the mutant
    :param span: the code the mutant changes, see ``SourceFileMutationData.source_span_by_key``
    """
    function = mangled_name_from_mutant_name(mutant_name)
    tests = state().tests_by_mangled_function_name.get(function, set())
    lines_by_test = state().lines_by_function_and_test.get(function)
    if not tests or not lines_by_test or path is None or span is None:
        return set(tests)

    function_source = get_function_sources_of_file(Path(path)).get(function.rpartition(".")[2])
    if function_source is None or state().line_source_hash_by_function.get(function) != function_source.source_hash:
        return set(tests)

    reach_lines = get_reach_lines(function_source, span)
    if reach_lines is None:
        return set(tests)

    reach_line_set = set(reach_lines)
    return {test for test in tests if test not in lines_by_test or not reach_line_set.isdisjoint(lines_by_test[test])}
