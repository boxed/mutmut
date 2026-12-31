"""Tests for running only the tests that reach the line a mutant changes."""

from __future__ import annotations

import asyncio
import functools
import importlib.util
import linecache
import os
import sys
import textwrap
from collections.abc import Iterable
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

import pytest
from click.testing import CliRunner

import mutmut
from mutmut.__main__ import _run
from mutmut.__main__ import cli
from mutmut.models.results import StatsResult
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.data import SourceSpan
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.reachability import FunctionSource
from mutmut.reachability import drop_stale_line_data
from mutmut.reachability import forget_line_data_of_modules
from mutmut.reachability import forget_line_data_of_tests
from mutmut.reachability import get_def_line
from mutmut.reachability import get_function_sources
from mutmut.reachability import get_function_sources_of_file
from mutmut.reachability import get_reach_lines
from mutmut.reachability import get_tests_for_mutant
from mutmut.reachability import set_line_source_hashes
from mutmut.reachability import start_line_recorder
from mutmut.reachability import stop_line_recorder
from mutmut.state import reset_state
from mutmut.state import state
from mutmut.stats import format_line_ranges
from mutmut.stats import parse_line_ranges

requires_monitoring = pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring requires Python 3.12+")

SOURCE = textwrap.dedent(
    '''\
    def classify(value, default="none"):
        """Name the kind of value."""
        if value in (
            "a",
            "b",
        ):
            return "letter"
        if value:
            return "other"
        return default


    class Shape:
        @classmethod
        def create(cls, sides):
            # a comment
            def make():
                return cls()
            return [make() for _ in range(sides)]
    '''
)


@pytest.fixture(autouse=True)
def fresh_state() -> Iterator[None]:
    reset_state()
    yield
    stop_line_recorder()
    reset_state()


@pytest.fixture
def source_file(tmp_path: Path) -> Path:
    path = tmp_path / "pkg" / "mod.py"
    path.parent.mkdir()
    path.write_text(SOURCE)
    return path


def get_span(start_line: int, end_line: int) -> SourceSpan:
    return SourceSpan(start_line, 0, end_line, 1)


def import_module_from_file(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("lines", "text"),
    [
        pytest.param([], "", id="empty"),
        pytest.param([5], "5", id="single-line"),
        pytest.param([1, 2, 3, 7], "1-3,7", id="range-and-single-line"),
        pytest.param([0, 3, 4, 10, 11, 12], "0,3-4,10-12", id="line-zero-and-two-ranges"),
    ],
)
def test_line_ranges_round_trip(lines: list[int], text: str) -> None:
    """Line numbers are written as compact ranges and read back unchanged."""
    assert format_line_ranges(lines) == text
    assert parse_line_ranges(text) == set(lines)


def test_function_sources_index_functions_and_methods() -> None:
    """The index has the def line, the first body line and the statements of each function and method.

    For a decorated method that is the line of ``def``, not of its decorator.
    """
    function_sources = get_function_sources(SOURCE)

    assert function_sources.keys() == {"x_classify", "xǁShapeǁcreate"}
    classify = function_sources["x_classify"]
    assert (classify.def_line, classify.body_first_line) == (1, 2)
    assert (3, 7) in classify.statement_lines  # the first `if` with its body
    assert (7, 7) in classify.statement_lines  # the `return` nested in it
    create = function_sources["xǁShapeǁcreate"]
    assert (create.def_line, create.body_first_line) == (15, 17)


def test_function_source_hash_changes_with_a_comment() -> None:
    """Adding a comment to a function changes its source hash, but not that of other functions.

    A comment shifts the lines after it, so line data recorded before it no longer fits.
    """
    edited = SOURCE.replace('    """Name the kind of value."""\n', '    """Name the kind of value."""\n    # new\n')

    before = get_function_sources(SOURCE)
    after = get_function_sources(edited)

    assert before["x_classify"].source_hash != after["x_classify"].source_hash
    assert before["xǁShapeǁcreate"].source_hash == after["xǁShapeǁcreate"].source_hash


def test_function_source_hash_changes_with_an_edit_after_a_form_feed() -> None:
    """A form feed line before a function does not shift the text its source hash covers.

    ``str.splitlines`` breaks lines at a form feed, Python's parser does not. Counting lines
    the first way would leave the last line of the function out of the hash, so an edit there
    would keep stale line data.
    """
    source = "\x0c\n" + SOURCE
    edited = source.replace("    return default\n", "    return value\n")

    before = get_function_sources(source)
    after = get_function_sources(edited)

    assert before["x_classify"].source_hash != after["x_classify"].source_hash


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        pytest.param(get_span(1, 1), None, id="default-argument-is-not-filtered"),
        pytest.param(get_span(5, 5), range(2, 5), id="constant-tuple-element-reaches-from-the-if"),
        pytest.param(get_span(8, 8), range(7, 8), id="if-condition-reaches-its-own-line"),
        pytest.param(get_span(9, 9), range(8, 9), id="statement-in-if-body-reaches-its-line"),
        pytest.param(get_span(10, 10), range(9, 10), id="last-return"),
    ],
)
def test_reach_lines_start_at_the_enclosing_statement(span: SourceSpan, expected: range | None) -> None:
    """A test reaches a mutant by running any line from the start of the statement around it to the end of the mutant.

    Python reports no line event for the later lines of a multi-line constant tuple, so the
    element on line 5 is reached by running line 3. Mutants in the signature are not filtered.
    """
    function_source = get_function_sources(SOURCE)["x_classify"]

    assert get_reach_lines(function_source, span) == expected


def set_line_data(source_file: Path, lines_by_test: dict[str, set[int]], tests: set[str] | None = None) -> None:
    function = "pkg.mod.x_classify"
    state().tests_by_mangled_function_name[function] = tests if tests is not None else set(lines_by_test)
    state().lines_by_function_and_test[function] = lines_by_test
    state().line_source_hash_by_function[function] = get_function_sources_of_file(source_file)["x_classify"].source_hash


def test_mutant_gets_only_the_tests_that_ran_its_line(source_file: Path) -> None:
    """A mutant only gets the tests that ran a line of the statement it changes."""
    set_line_data(source_file, {"test_letter": {2, 6}, "test_other": {2, 7, 8}, "test_empty": {2, 7, 9}})

    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_1", source_file, get_span(9, 9)) == {"test_other"}
    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_2", source_file, get_span(5, 5)) == {
        "test_letter",
        "test_other",
        "test_empty",
    }


def test_mutant_on_a_line_no_test_ran_gets_no_tests(source_file: Path) -> None:
    """A mutant on a line that no test ran gets no tests, although tests call its function."""
    set_line_data(source_file, {"test_letter": {2, 6}})

    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_1", source_file, get_span(10, 10)) == set()


def test_tests_without_line_data_are_kept(source_file: Path) -> None:
    """A test whose lines were not recorded, e.g. on an older Python, still runs for every mutant of the function."""
    set_line_data(source_file, {"test_letter": {2, 6}}, tests={"test_letter", "test_unrecorded"})

    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_1", source_file, get_span(10, 10)) == {"test_unrecorded"}


def test_edited_function_gets_all_its_tests(source_file: Path) -> None:
    """Line data recorded for an older version of a function is not used to filter its tests."""
    set_line_data(source_file, {"test_letter": {2, 6}, "test_other": {2, 7, 8}})
    source_file.write_text(SOURCE.replace("    return default", "    # new\n    return default"))

    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_1", source_file, get_span(8, 8)) == {
        "test_letter",
        "test_other",
    }


def test_mutant_without_span_gets_all_tests(source_file: Path) -> None:
    """A mutant whose position is unknown, e.g. generated by an older mutmut, gets every test of its function."""
    set_line_data(source_file, {"test_letter": {2, 6}, "test_other": {2, 7, 8}})

    assert get_tests_for_mutant("pkg.mod.x_classify__mutmut_1", source_file, None) == {"test_letter", "test_other"}


def test_stale_line_data_is_dropped_and_new_data_gets_a_hash() -> None:
    """Line data of functions that changed or are gone is dropped, and new line data is marked with its source hash."""
    current = FunctionSource(def_line=1, body_first_line=2, source_hash="new", statement_lines=())
    state().lines_by_function_and_test = {
        "pkg.mod.x_changed": {"test_a": {1}},
        "pkg.mod.x_kept": {"test_a": {1}},
        "pkg.mod.x_gone": {"test_a": {1}},
        "pkg.mod.x_recorded_now": {"test_a": {1}},
    }
    state().line_source_hash_by_function = {
        "pkg.mod.x_changed": "old",
        "pkg.mod.x_kept": "new",
        "pkg.mod.x_gone": "new",
    }
    function_sources = {"pkg.mod.x_changed": current, "pkg.mod.x_kept": current, "pkg.mod.x_recorded_now": current}

    drop_stale_line_data(function_sources)
    state().lines_by_function_and_test["pkg.mod.x_recorded_now"] = {"test_a": {1}}
    set_line_source_hashes(function_sources)

    assert state().lines_by_function_and_test.keys() == {"pkg.mod.x_kept", "pkg.mod.x_recorded_now"}
    assert state().line_source_hash_by_function == {"pkg.mod.x_kept": "new", "pkg.mod.x_recorded_now": "new"}


def test_line_data_of_removed_tests_and_modules_is_forgotten() -> None:
    """Line data of tests that are gone and of modules that are no longer mutated is forgotten."""
    state().lines_by_function_and_test = {
        "pkg.mod.x_foo": {"test_a": {1}, "test_b": {2}},
        "pkg.gone.x_bar": {"test_a": {1}},
    }
    state().line_source_hash_by_function = {"pkg.mod.x_foo": "h", "pkg.gone.x_bar": "h"}

    forget_line_data_of_tests({"test_b"})
    forget_line_data_of_modules({"pkg.mod"})

    assert state().lines_by_function_and_test == {"pkg.mod.x_foo": {"test_a": {1}}}
    assert state().line_source_hash_by_function == {"pkg.mod.x_foo": "h"}


def test_stats_result_carries_line_data() -> None:
    """The stats a forked child collects keep their line data on the way back to mutmut."""
    result = StatsResult(
        exit_code=0,
        tests_by_mangled_function_name={"pkg.mod.x_foo": {"test_a"}},
        duration_by_test={"test_a": 0.1},
        stats_time=1.0,
        function_dependencies={},
        lines_by_function_and_test={"pkg.mod.x_foo": {"test_a": {1, 2, 5}}},
    )

    assert StatsResult.from_dict(result.to_dict()) == result


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="sys.monitoring exists from Python 3.12 on")
def test_no_line_recorder_without_monitoring() -> None:
    """Without sys.monitoring no lines are recorded, and mutants get every test of their function."""
    assert start_line_recorder() is None


@requires_monitoring
def test_recorder_records_lines_relative_to_the_def_line(source_file: Path) -> None:
    """The recorder records the lines a function runs, nested code included, relative to its ``def`` line.

    For the classmethod that is the line after its decorator, like in the source index, and
    the function defined in it is nested code.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_recorder")
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_classify", module.classify)
    recorder.track_function("pkg.mod.xǁShapeǁcreate", module.Shape.create)
    module.classify("b")
    first_hits = recorder.take_hits()
    module.classify("z")
    module.Shape.create(2)
    second_hits = recorder.take_hits()

    assert first_hits == {("pkg.mod.x_classify", 2), ("pkg.mod.x_classify", 6)}
    assert second_hits == {
        ("pkg.mod.x_classify", 2),
        ("pkg.mod.x_classify", 7),
        ("pkg.mod.x_classify", 8),
        ("pkg.mod.xǁShapeǁcreate", 2),
        ("pkg.mod.xǁShapeǁcreate", 3),
        ("pkg.mod.xǁShapeǁcreate", 4),
    }


@requires_monitoring
def test_recorder_records_lines_of_a_reloaded_function(source_file: Path) -> None:
    """A function loaded again, e.g. by importlib.reload, has new code under the same key; its lines are recorded too.

    A test that runs the function before and after the reload would otherwise be credited only
    with the lines it ran before, and be dropped for a mutant it reaches after.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_reload")
    reloaded = import_module_from_file(source_file, "pkg_mod_for_reload")
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_classify", module.classify)
    recorder.track_function("pkg.mod.x_classify", reloaded.classify)
    reloaded.classify("b")
    hits = recorder.take_hits()
    tool_id = recorder._tool_id
    stop_line_recorder()

    assert hits == {("pkg.mod.x_classify", 2), ("pkg.mod.x_classify", 6)}
    assert sys.monitoring.get_local_events(tool_id, reloaded.classify.__code__) == 0


@requires_monitoring
def test_recorder_records_the_lines_of_a_function_a_decorator_wrapped(source_file: Path) -> None:
    """A wrapper made with functools.wraps, e.g. by a class decorator, has the lines of the function it wraps recorded.

    A class decorator that wraps every method also wraps the ``__mutmut_orig`` copy, so the
    recorder is handed the wrapper. Its own lines, relative to the wrapper's first line, would
    be credited to the function, and a test would be dropped for a mutant on a line it ran.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_wraps")

    @functools.wraps(module.classify)
    def wrapper(*args: object) -> object:
        return module.classify(*args)

    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_classify", wrapper)
    wrapper("b")

    assert recorder.take_hits() == {("pkg.mod.x_classify", 2), ("pkg.mod.x_classify", 6)}


@requires_monitoring
def test_recorder_records_nothing_for_a_wrapper_that_hides_its_function(source_file: Path) -> None:
    """A callable whose code is not the function it is named after has no lines recorded, so its mutants get every test.

    A wrapper that copies the name but not ``__wrapped__`` gives no way back to the function.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_hidden_wrapper")

    def wrapper(*args: object) -> object:
        return module.classify(*args)

    wrapper.__name__ = module.classify.__name__
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_classify", wrapper)
    wrapper("b")

    assert recorder.take_hits() == set()


@requires_monitoring
def test_recorder_records_nothing_for_a_wrapper_whose_wrapped_chain_loops(source_file: Path) -> None:
    """A callable whose ``__wrapped__`` chain loops has no lines recorded, so its mutants get every test.

    ``inspect.unwrap`` raises on the loop; the error must not escape into the test the stats run is running.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_looped_wrapper")

    @functools.wraps(module.classify)
    def wrapper(*args: object) -> object:
        return module.classify(*args)

    wrapper.__wrapped__ = wrapper
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_classify", wrapper)
    wrapper("b")

    assert recorder.take_hits() == set()


@requires_monitoring
def test_recorded_lines_reach_a_mutant_in_a_constant_tuple(source_file: Path) -> None:
    """A test that runs a multi-line constant tuple reaches a mutant on its last element.

    Python reports no line event for that element's line, which is why reaching starts at the
    statement around the mutant.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_constant_tuple")
    recorder = start_line_recorder()
    assert recorder is not None
    recorder.track_function("pkg.mod.x_classify", module.classify)
    module.classify("b")
    lines = {line for _, line in recorder.take_hits()}
    function_source = get_function_sources(SOURCE)["x_classify"]

    reach_lines = get_reach_lines(function_source, get_span(5, 5))

    assert 5 - function_source.def_line not in lines
    assert reach_lines is not None and not set(reach_lines).isdisjoint(lines)


DECORATED_SOURCE = textwrap.dedent(
    """\
    def deco(f):
        return f


    def deco_with(*args):
        return deco


    class Point:
        @deco
        @classmethod
        def above(cls, value):
            if value:
                return value + 1
            return 0

        @classmethod
        # a comment
        @deco
        def below(cls, value):
            if value:
                return value + 1
            return 0

        @staticmethod
        @deco_with(
            1,
        )
        # a comment above def

        def between(value):
            if value:
                return value + 1
            return 0


    @deco
    def plain(value):
        if value:
            return value + 1
        return 0


    @deco_with()
    async def later(value):
        if value:
            return value + 1
        return 0
    """
)


@requires_monitoring
@pytest.mark.parametrize(
    "function",
    [
        pytest.param("xǁPointǁabove", id="decorator-above-classmethod"),
        pytest.param("xǁPointǁbelow", id="decorator-and-comment-below-classmethod"),
        pytest.param("xǁPointǁbetween", id="staticmethod-multi-line-decorator-and-comment-above-def"),
        pytest.param("x_plain", id="decorated-function"),
        pytest.param("x_later", id="decorated-async-function"),
    ],
)
def test_lines_recorded_in_the_copy_of_a_decorated_function_reach_its_mutants(tmp_path: Path, function: str) -> None:
    """The ``__mutmut_orig`` copy keeps only staticmethod and classmethod, so it has fewer lines above ``def``.

    Lines recorded in the copy must still reach the mutants on the lines of the source it ran,
    and only those, wherever the other decorators and comments were.
    """
    mutated_file = tmp_path / "mod.py"
    mutated_file.write_text(mutate_file_contents("mod.py", DECORATED_SOURCE).code, encoding="utf-8")
    module = import_module_from_file(mutated_file, f"mutated_mod_{function}")
    class_name = function.partition("ǁ")[2].partition("ǁ")[0]
    owner = getattr(module, class_name) if class_name else module
    orig = getattr(owner, f"{function}__mutmut_orig")
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function(f"mod.{function}", orig)
    result = orig(1)
    if asyncio.iscoroutine(result):
        asyncio.run(result)
    lines = {line for _, line in recorder.take_hits()}
    function_source = get_function_sources(DECORATED_SOURCE)[function]

    def reached(line: int) -> bool:
        reach_lines = get_reach_lines(function_source, get_span(line, line))
        assert reach_lines is not None
        return not lines.isdisjoint(reach_lines)

    if_line = function_source.body_first_line
    assert reached(if_line)  # if value:
    assert reached(if_line + 1)  # return value + 1
    assert not reached(if_line + 2)  # return 0


@requires_monitoring
def test_recorder_records_nothing_for_a_function_without_source() -> None:
    """Without its source the ``def`` line of a function is unknown, so nothing is recorded and its mutants get every test.

    ``co_firstlineno`` is no substitute: it is the line of the first decorator.
    """
    namespace: dict[str, object] = {}
    exec(compile("def deco(f):\n    return f\n\n@deco\ndef f():\n    return 1\n", "<no file>", "exec"), namespace)
    function = namespace["f"]
    assert callable(function)
    recorder = start_line_recorder()
    assert recorder is not None

    recorder.track_function("pkg.mod.x_f", function)
    function()

    assert recorder.take_hits() == set()


def test_def_line_is_found_in_a_file_that_changed_since_it_was_read(tmp_path: Path) -> None:
    """The ``def`` line is looked up in the file as it is now, not as an earlier read of it cached it."""
    path = tmp_path / "mod.py"
    path.write_text("def deco(f):\n    return f\n")
    linecache.getlines(str(path))  # e.g. for a traceback
    path.write_text("def deco(f):\n    return f\n\n\n@deco\n# a comment\ndef f():\n    return 1\n")
    module = import_module_from_file(path, "mod_changed_since_read")

    assert get_def_line(module.f.__code__) == 7


@requires_monitoring
def test_stopped_recorder_frees_its_tool_and_records_nothing(source_file: Path) -> None:
    """After the stats run, no line events reach mutmut and its sys.monitoring tool id is free again.

    The fork runner forks every mutant's worker from the process that collected stats.
    """
    module = import_module_from_file(source_file, "pkg_mod_for_stop")
    recorder = start_line_recorder()
    assert recorder is not None
    recorder.track_function("pkg.mod.x_classify", module.classify)
    tool_id = recorder._tool_id

    stop_line_recorder()
    module.classify("b")

    assert sys.monitoring.get_tool(tool_id) is None
    assert sys.monitoring.get_local_events(tool_id, module.classify.__code__) == 0
    assert recorder._hits == set()


@requires_monitoring
@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("extra_config", ["", 'only_mutate = ["src/two_branch_pkg/__init__.py"]\n'])
def test_stats_run_leaves_the_tool_id_of_hypothesis_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_config: str
) -> None:
    """Hypothesis always claims tool id 3, and warns in a failing property when it is taken (#754)."""
    with create_two_branch_project(monkeypatch, tmp_path / "project", extra_config) as pkg_name:
        Path("src", pkg_name, "helper.py").write_text("def unmutated() -> None:\n    pass\n")
        Path("tests", "test_tool_id.py").write_text(
            "import sys\n\n\ndef test_tool_id() -> None:\n    assert sys.monitoring.get_tool(3) is None\n"
        )

        _run([], max_children=2)


# The ways a stats run can collect stats: in mutmut's process, in the fork server, in xdist workers.
STATS_RUN_CONFIGS = [
    pytest.param("", id="fork-runner"),
    pytest.param('process_isolation = "forkserver"\n', id="forkserver-runner"),
    pytest.param('pytest_add_cli_args_stats_run = ["-n", "2"]\n', id="stats-in-xdist-workers"),
]

TWO_BRANCH_TESTS = {
    "test_positive": 'def test_positive() -> None:\n    assert sign(1) == "positive"\n',
    "test_negative": 'def test_negative() -> None:\n    assert sign(-1) == "not positive"\n',
}


def write_two_branch_tests(project_dir: Path, pkg_name: str, test_names: Iterable[str]) -> None:
    """Write a test module with the named tests of ``TWO_BRANCH_TESTS``."""
    (project_dir / "tests" / f"test_{pkg_name}.py").write_text(
        f"from {pkg_name} import sign\n\n" + "\n".join(TWO_BRANCH_TESTS[name] for name in test_names)
    )


@contextmanager
def create_two_branch_project(
    monkeypatch: pytest.MonkeyPatch,
    project_dir: Path,
    extra_config: str,
    test_names: Iterable[str] = ("test_positive", "test_negative"),
) -> Iterator[str]:
    """Create a project whose two branches are each run by a different test, and enter it."""
    pkg_name = "two_branch_pkg"
    (project_dir / "src" / pkg_name).mkdir(parents=True)
    (project_dir / "tests").mkdir()
    (project_dir / "src" / pkg_name / "__init__.py").write_text(
        'def sign(x: int) -> str:\n    if x > 0:\n        return "positive"\n    return "not positive"\n'
    )
    write_two_branch_tests(project_dir, pkg_name, test_names)
    (project_dir / "pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{extra_config}')
    saved_sys_path = list(sys.path)
    monkeypatch.chdir(project_dir)
    mutmut._reset_globals()
    try:
        yield pkg_name
    finally:
        sys.path[:] = saved_sys_path
        sys.modules.pop(pkg_name, None)
        sys.modules.pop(f"test_{pkg_name}", None)
        mutmut._reset_globals()


@requires_monitoring
@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("extra_config", STATS_RUN_CONFIGS)
def test_each_branch_is_tested_only_by_the_test_that_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_config: str
) -> None:
    """Mutants in a branch get only the tests that run that branch, however the stats are collected."""
    with create_two_branch_project(monkeypatch, tmp_path / "project", extra_config) as pkg_name:
        _run([], max_children=2)

        mutation_data = SourceFileMutationData(path=Path("src") / pkg_name / "__init__.py")
        mutation_data.load()
        runner = CliRunner()
        tests_by_line: dict[int, set[str]] = {}
        for mutant_name, span in mutation_data.source_span_by_key.items():
            output = runner.invoke(cli, ["tests-for-mutant", mutant_name]).output
            tests = {line.rpartition("::")[2] for line in output.splitlines() if "::" in line}
            assert tests_by_line.setdefault(span.start_line, tests) == tests, mutant_name

        assert tests_by_line == {
            2: {"test_positive", "test_negative"},
            3: {"test_positive"},
            4: {"test_negative"},
        }
        assert 33 not in mutation_data.exit_code_by_key.values()  # every mutant is reached by a test


@requires_monitoring
@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
def test_unreached_mutant_is_tested_once_a_new_test_reaches_its_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mutant on a line no test runs gets "no tests", and a test added later that runs the line kills it."""
    project_dir = tmp_path / "project"
    with create_two_branch_project(monkeypatch, project_dir, "", test_names=["test_positive"]) as pkg_name:
        mutation_data = SourceFileMutationData(path=Path("src") / pkg_name / "__init__.py")
        _run([], max_children=2)
        mutation_data.load()
        line_4_mutants = {k for k, span in mutation_data.source_span_by_key.items() if span.start_line == 4}
        assert line_4_mutants
        assert {mutation_data.exit_code_by_key[k] for k in line_4_mutants} == {33}

        write_two_branch_tests(project_dir, pkg_name, ["test_positive", "test_negative"])
        sys.modules.pop(f"test_{pkg_name}", None)
        mutmut._reset_globals()
        _run([], max_children=2)

        mutation_data.load()
        assert {mutation_data.exit_code_by_key[k] for k in line_4_mutants} == {1}


@pytest.mark.skipif(os.name == "nt", reason="Forking not supported on Windows")
@pytest.mark.parametrize("extra_config", STATS_RUN_CONFIGS)
def test_fixture_teardown_is_credited_to_the_test_that_uses_the_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_config: str
) -> None:
    """Code that a fixture runs after its yield counts as run by the test that uses the fixture.

    pytest runs fixture teardowns in its own pytest_runtest_teardown hook. Hits recorded after
    the stats collector's teardown hook went to the next test, so the mutants on the line only
    the teardown runs got the wrong test and survived.
    """
    project_dir = tmp_path / "project"
    with create_two_branch_project(monkeypatch, project_dir, extra_config) as pkg_name:
        (project_dir / "tests" / f"test_{pkg_name}.py").write_text(
            "import pytest\n"
            f"from {pkg_name} import sign\n\n"
            "@pytest.fixture\n"
            "def negative_checked_on_teardown():\n"
            "    yield\n"
            '    assert sign(-1) == "not positive"\n\n'
            "def test_positive(negative_checked_on_teardown) -> None:\n"
            '    assert sign(1) == "positive"\n\n'
            "def test_unrelated() -> None:\n"
            "    pass\n"
        )
        _run([], max_children=2)

        mutation_data = SourceFileMutationData(path=Path("src") / pkg_name / "__init__.py")
        mutation_data.load()
        line_4_mutants = {k for k, span in mutation_data.source_span_by_key.items() if span.start_line == 4}
        assert line_4_mutants
        assert state().tests_by_mangled_function_name[f"{pkg_name}.x_sign"] == {
            f"tests/test_{pkg_name}.py::test_positive"
        }
        assert {mutation_data.exit_code_by_key[k] for k in line_4_mutants} == {1}
