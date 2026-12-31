"""Tests for the static HTML report written by `mutmut export-html`."""

import os
import re
from dataclasses import fields
from pathlib import Path

import pytest
from click.testing import CliRunner

from mutmut.__main__ import cli
from mutmut.mutation import diff_apply
from mutmut.mutation.data import LineSpan
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.diff_apply import get_diff_for_mutant
from mutmut.mutation.diff_apply import get_diffs_for_mutants
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.mutation.source_index import SourceIndex
from mutmut.mutation.source_index import SourceVersion
from mutmut.mutation.source_index import digest_of_source
from mutmut.mutation.source_index import stat_of_source
from mutmut.stats import Stat
from mutmut.ui.html_report import SUMMARY_COLUMNS
from mutmut.ui.html_report import index_link_for
from mutmut.ui.html_report import mutation_score
from mutmut.ui.html_report import page_path_for
from mutmut.ui.html_report import read_source_lines
from mutmut.ui.html_report import render_diff
from mutmut.ui.html_report import write_html_report
from mutmut.utils.format_utils import get_mutant_name

SOURCE = """\
def foo(a):
    x = bar(a + 1)
    return x - 1
"""

# what the six mutants of SOURCE change, see tests/mutation/test_shadowing.py:
# 1: `x = bar(a + 1)` -> `x = None` (removes `bar(a + 1)`), 2: `bar(a + 1)` -> `bar(None)` (removes `a + 1`),
# 3: `a + 1` -> `a - 1`, 4: `a + 1` -> `a + 2`, 5: `x - 1` -> `x + 1`, 6: `x - 1` -> `x - 2`
KILLED, SURVIVED, NO_TESTS, TIMEOUT, TYPE_CHECK = 1, 0, 33, 36, 37


def write_project(
    exit_codes: list[int | None], source: str | bytes = SOURCE, *, spans: bool = True, index: bool = True
) -> SourceFileMutationData:
    """Set up a project the way `mutmut run` leaves it, with the given results.

    :param spans: Record where in the source each mutant is, as mutmut 3.8 and later do.
    :param index: Write the line span index of the mutated file, as mutmut 3.9 and later do."""
    source_bytes = source if isinstance(source, bytes) else source.encode("utf-8")
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["test.py"]\n')
    Path("test.py").write_bytes(source_bytes)
    mutated_file = mutate_file_contents("test.py", read_source("test.py"))
    Path("mutants").mkdir(exist_ok=True)
    Path("mutants/test.py").write_text(mutated_file.code, encoding="utf-8")
    if index:
        MutantLineSpans(path="test.py", span_by_function_name=mutated_file.line_span_by_function_name).save()

    def key(name: str) -> str:
        return get_mutant_name(Path("test.py"), name)

    data = SourceFileMutationData(path="test.py")
    data.exit_code_by_key = dict(zip([key(n) for n in mutated_file.mutant_names], exit_codes, strict=True))
    if spans:
        data.source_span_by_key = {key(n): s for n, s in mutated_file.source_span_by_mutant_name.items()}
        data.removed_span_by_key = {key(n): s for n, s in mutated_file.removed_span_by_mutant_name.items()}
    data.save()
    # the source is older than the results, as it is right after `mutmut run`
    os.utime("test.py", (0, 0))
    return data


def read_source(path: str) -> str:
    raw = Path(path).read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def mutant(n: int) -> str:
    return f"test.x_foo__mutmut_{n}"


def listed_mutants(page: str) -> list[str]:
    return re.findall(r'<details id="([^"]+)">', page)


def mutants_on_line(page: str, line: int) -> list[str]:
    """The mutants listed under a source line, including ones nested in them."""
    match = re.search(
        rf'<div class="line[^"]*" id="L{line}">[^\n]*</div>\n<div class="mutants">(.*?)</div>\n(?:<div|</div>)',
        page,
        re.S,
    )
    return listed_mutants(match.group(1)) if match else []


def line_class(page: str, line: int) -> str:
    match = re.search(rf'<div class="([^"]*)" id="L{line}">', page)
    assert match
    return match.group(1)


def index_row(index: str, label: str) -> dict[str, str]:
    """The cells of a row of the summary table, by column header."""
    headers = re.findall(r"<th>(.*?)</th>", index)
    row = re.search(rf"<tr><td>(?:<a [^>]*>)?{re.escape(label)}(?:</a>)?</td>(.*?)</tr>", index)
    assert row
    return dict(zip(headers[1:], re.findall(r"<td>(.*?)</td>", row.group(1)), strict=True))


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def read_page(output: Path) -> str:
    return (output / "test.py.html").read_text(encoding="utf-8")


def test_killed_mutants_are_hidden_unless_asked_for(project: Path):
    write_project([KILLED, KILLED, SURVIVED, KILLED, TYPE_CHECK, NO_TESTS])

    write_html_report(project / "html", show_killed=False)
    assert sorted(listed_mutants(read_page(project / "html"))) == [mutant(3), mutant(6)]

    write_html_report(project / "html", show_killed=True)
    assert sorted(listed_mutants(read_page(project / "html"))) == [mutant(n) for n in range(1, 7)]


def test_mutants_are_listed_under_the_line_they_change(project: Path):
    write_project([KILLED, KILLED, SURVIVED, KILLED, KILLED, NO_TESTS])

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert mutants_on_line(page, 1) == []
    assert mutants_on_line(page, 2) == [mutant(3)]
    assert mutants_on_line(page, 3) == [mutant(6)]


def test_a_line_is_marked_with_its_most_pressing_status(project: Path):
    write_project([KILLED, KILLED, TIMEOUT, SURVIVED, NO_TESTS, KILLED])

    write_html_report(project / "html", show_killed=True)
    page = read_page(project / "html")

    assert line_class(page, 1) == "line"
    assert line_class(page, 2) == "line status-survived"
    assert line_class(page, 3) == "line status-no-tests"
    # the survivor is listed first on its line
    assert mutants_on_line(page, 2)[:2] == [mutant(4), mutant(3)]


def test_shadowed_mutants_are_listed_inside_the_mutant_that_shadows_them(project: Path):
    # mutant 1 survives and removes the code of mutants 2, 3 and 4
    write_project([SURVIVED, SURVIVED, SURVIVED, SURVIVED, KILLED, KILLED])

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert mutants_on_line(page, 2) == [mutant(1), mutant(2), mutant(3), mutant(4)]
    assert re.search(rf'<details id="{mutant(1)}">.*holds 3 more mutants.*<details id="{mutant(2)}">', page, re.S)
    assert len(listed_mutants(page)) == len(set(listed_mutants(page))) == 4


def test_mutants_without_a_source_location_are_still_listed(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED], spans=False)

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert "Mutants without a source location" in page
    assert listed_mutants(page) == [mutant(1)]


def test_source_diffs_and_type_check_errors_are_escaped(project: Path):
    source = 'def foo(a):\n    return "<script>alert(1)</script>" + a\n'
    data = write_project([SURVIVED, TYPE_CHECK, KILLED], source)
    data.type_check_error_by_key = {mutant(2): "<b>not</b> a str"}
    data.save()

    write_html_report(project / "html", show_killed=True)
    page = read_page(project / "html")

    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    # the diff of the surviving mutant is in the page, escaped
    assert "+    return &quot;XX&lt;script&gt;alert(1)&lt;/script&gt;XX&quot; + a" in page
    assert "&lt;b&gt;not&lt;/b&gt; a str" in page


def test_lines_are_numbered_like_python_numbers_them(project: Path):
    # str.splitlines() would also break the line at the form feed and push foo down a line
    source = "s = 'a\x0cb'\n" + SOURCE
    write_project([KILLED, KILLED, SURVIVED, KILLED, KILLED, KILLED], source)

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert mutants_on_line(page, 3) == [mutant(3)]
    assert len(re.findall(r'<div class="line[^"]*" id="L\d+">', page)) == 4


@pytest.mark.parametrize(
    "source, line_2",
    [
        # `mutmut run` reads sources as UTF-8 whatever the coding cookie says, and so does the report
        pytest.param(b"# -*- coding: latin-1 -*-\n# caf\xc3\xa9\n" + SOURCE.encode(), "# café", id="coding cookie"),
        # e.g. the file was edited after the run
        pytest.param(b"# not utf-8:\n# caf\xe9\n" + SOURCE.encode(), "# caf�", id="invalid utf-8"),
    ],
)
def test_sources_are_read_as_utf8(project: Path, source: bytes, line_2: str):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED], source)

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert f'id="L2"><span class="lineno">2</span><span>{line_2}</span>' in page
    assert mutants_on_line(page, 4) == [mutant(1)]


def test_a_source_file_changed_after_the_run_gets_a_warning(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED])

    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" not in read_page(project / "html")

    Path("test.py").write_text("import os\n" + SOURCE)
    meta_time = Path("mutants/test.py.meta").stat().st_mtime
    os.utime("test.py", (meta_time + 10, meta_time + 10))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" in read_page(project / "html")


def test_newer_source_matching_recorded_digest_gets_no_warning(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED])
    source = Path("test.py")
    index = SourceIndex.load()
    index.set(source, SourceVersion(digest_of_source(source.read_bytes()), stat_of_source(source)))
    index.save()
    index_bytes_before = index.path.read_bytes()
    meta_time = Path("mutants/test.py.meta").stat().st_mtime

    os.utime(source, (meta_time + 10, meta_time + 10))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" not in read_page(project / "html")
    assert index.path.read_bytes() == index_bytes_before

    source.write_text("import os\n" + SOURCE)
    os.utime(source, (meta_time + 20, meta_time + 20))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" in read_page(project / "html")
    assert index.path.read_bytes() == index_bytes_before


def test_modified_source_with_older_mtime_still_gets_warning_when_indexed(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED])
    source = Path("test.py")
    index = SourceIndex.load()
    index.set(source, SourceVersion(digest_of_source(source.read_bytes()), stat_of_source(source)))
    index.save()
    index_bytes_before = index.path.read_bytes()
    meta_time = Path("mutants/test.py.meta").stat().st_mtime

    source.write_text("import os\n" + SOURCE)
    os.utime(source, (meta_time - 10, meta_time - 10))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" in read_page(project / "html")
    assert index.path.read_bytes() == index_bytes_before


def test_without_source_index_warning_uses_mtime_and_does_not_write_index(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED])
    source = Path("test.py")
    index_path = Path("mutants/mutmut-sources.json")
    assert not index_path.exists()
    meta_time = Path("mutants/test.py.meta").stat().st_mtime

    os.utime(source, (meta_time - 10, meta_time - 10))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" not in read_page(project / "html")
    assert not index_path.exists()

    os.utime(source, (meta_time + 10, meta_time + 10))
    write_html_report(project / "html", show_killed=False)
    assert "changed after the last" in read_page(project / "html")
    assert not index_path.exists()


@pytest.mark.parametrize("index", [True, False], ids=["with index", "without index"])
def test_diffs_match_the_diff_of_each_mutant(project: Path, index: bool):
    write_project([SURVIVED] * 6, index=index)
    names = [mutant(n) for n in range(1, 7)]

    diffs = get_diffs_for_mutants(names, "test.py")

    assert diffs == {name: get_diff_for_mutant(name, path="test.py") for name in names}


def test_diffs_with_a_stale_or_incomplete_index(project: Path):
    write_project([SURVIVED] * 6)
    line_spans = MutantLineSpans.load("test.py")
    assert line_spans
    spans = dict(line_spans.span_by_function_name)
    first = next(iter(spans))
    # one function is missing from the index, and the others are three lines off
    shifted = {name: LineSpan(span.start + 3, span.end + 3) for name, span in spans.items() if name != first}
    MutantLineSpans(path="test.py", span_by_function_name=shifted).save()
    names = [mutant(n) for n in range(1, 7)]

    diffs = get_diffs_for_mutants(names, "test.py")

    assert diffs == {name: get_diff_for_mutant(name, path="test.py") for name in names}
    assert all(isinstance(diff, str) and diff for diff in diffs.values())


def test_diffs_read_the_mutated_file_once(project: Path, monkeypatch: pytest.MonkeyPatch):
    write_project([SURVIVED] * 6, index=False)
    calls = []
    read_mutants_module = diff_apply.read_mutants_module
    monkeypatch.setattr(diff_apply, "read_mutants_module", lambda path: calls.append(path) or read_mutants_module(path))

    get_diffs_for_mutants([mutant(n) for n in range(1, 7)], "test.py")

    assert calls == ["test.py"]


def test_a_missing_mutated_file_does_not_stop_the_report(project: Path):
    write_project([SURVIVED, KILLED, KILLED, KILLED, KILLED, KILLED], index=False)
    Path("mutants/test.py").unlink()

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert listed_mutants(page) == [mutant(1)]
    assert "Could not read this mutant: FileNotFoundError" in page


def test_index_counts_each_status_and_links_to_the_file(project: Path):
    write_project([KILLED, KILLED, SURVIVED, TIMEOUT, NO_TESTS, NO_TESTS])

    write_html_report(project / "html", show_killed=False)
    index = (project / "html" / "index.html").read_text(encoding="utf-8")

    assert '<a href="test.py.html">test.py</a>' in index
    assert index_row(index, "test.py") == {
        "Survived": "1",
        "No tests": "2",
        "Timeout": "1",
        "Suspicious": "0",
        "Segfault": "0",
        "Pytest error": "0",
        "Skipped": "0",
        "Not checked": "0",
        "Type check": "0",
        "Killed": "2",
        "Total": "6",
        "Score": "50.0%",
    }


def test_the_summary_table_has_a_column_for_every_status():
    assert sorted(name for name, _ in SUMMARY_COLUMNS) == sorted(f.name for f in fields(Stat))


def test_not_checked_mutants_have_no_exit_code(project: Path):
    write_project([None, KILLED, KILLED, KILLED, KILLED, KILLED])

    write_html_report(project / "html", show_killed=False)
    page = read_page(project / "html")

    assert "<p>Not checked in the last mutmut run.</p>" in page
    assert "exit code None" not in page


@pytest.mark.parametrize(
    "path, page_path, back_link",
    [
        pytest.param(Path("a.py"), "a.py.html", "index.html", id="top level"),
        pytest.param(Path("src/pkg/a b#c.py"), "src/pkg/a b#c.py.html", "../../index.html", id="nested"),
        pytest.param(Path("../shared/a.py"), "__/shared/a.py.html", "../../index.html", id="outside"),
        pytest.param(Path("/abs/a.py"), "abs/a.py.html", "../index.html", id="absolute"),
    ],
)
def test_pages_stay_inside_the_report_directory(path: Path, page_path: str, back_link: str):
    assert page_path_for(path) == page_path
    assert index_link_for(path) == back_link


HEADER = "--- a.py\n+++ a.py\n@@ -1 +1 @@\n"


@pytest.mark.parametrize(
    "changes, expected",
    [
        pytest.param(
            "-x = 1\n+x = 2",
            '<span class="del">-x = 1</span>\n<span class="add">+x = 2</span>',
            id="plain",
        ),
        pytest.param(
            "--- b\n+++ b",
            '<span class="del">--- b</span>\n<span class="add">+++ b</span>',
            id="changed lines that look like headers",
        ),
        pytest.param(
            "-s = 'a\x0cb'\n+s = 'Xa\x0cbX'",
            '<span class="del">-s = &#x27;a\x0cb&#x27;</span>\n<span class="add">+s = &#x27;Xa\x0cbX&#x27;</span>',
            id="form feed in a changed line",
        ),
    ],
)
def test_render_diff(changes: str, expected: str):
    assert render_diff(HEADER + changes) == f"<pre>{HEADER}{expected}</pre>"


def test_nested_files_link_to_their_page_and_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    Path("src/my pkg").mkdir(parents=True)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    path = Path("src/my pkg/a.py")
    path.write_text(SOURCE)
    mutated_file = mutate_file_contents(str(path), SOURCE)
    Path("mutants/src/my pkg").mkdir(parents=True)
    Path("mutants", path).write_text(mutated_file.code)
    data = SourceFileMutationData(path=path)
    data.exit_code_by_key = {get_mutant_name(path, name): SURVIVED for name in mutated_file.mutant_names}
    data.save()

    write_html_report(tmp_path / "html", show_killed=False)

    index = (tmp_path / "html" / "index.html").read_text(encoding="utf-8")
    assert '<a href="src/my%20pkg/a.py.html">src/my pkg/a.py</a>' in index
    page = (tmp_path / "html" / "src" / "my pkg" / "a.py.html").read_text(encoding="utf-8")
    assert '<a href="../../index.html">' in page


def test_mutation_score_matches_the_badge():
    stat = Stat(
        not_checked=0,
        killed=6,
        survived=2,
        total=12,
        no_tests=1,
        skipped=2,
        suspicious=0,
        timeout=1,
        segfault=0,
        pytest_error=0,
        caught_by_type_check=0,
    )
    # (killed + timeout) / (total - skipped), as in `mutmut badge`
    assert mutation_score(stat) == pytest.approx(70.0)
    assert mutation_score(Stat(**{**stat.__dict__, "total": 2, "skipped": 2})) is None


@pytest.mark.parametrize(
    "content, lines",
    [
        pytest.param(b"", [], id="empty"),
        pytest.param(b"a\n\nb\n", ["a", "", "b"], id="empty line"),
        pytest.param(b"a\r\nb\rc", ["a", "b", "c"], id="other newlines, no newline at the end"),
        pytest.param(b"a\x0cb\x85c\n", ["a\x0cb\x85c"], id="form feed and NEL are not newlines"),
    ],
)
def test_read_source_lines(tmp_path: Path, content: bytes, lines: list[str]):
    path = tmp_path / "a.py"
    path.write_bytes(content.replace(b"\x85", "\x85".encode()))
    assert read_source_lines(path) == lines


def write_package(exit_code: int = SURVIVED) -> list[Path]:
    """Set up results for three source files in two directories, all with the same exit code."""
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    paths = [Path("src/pkg/a.py"), Path("src/pkg/b.py"), Path("src/other/c.py")]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SOURCE)
        mutated_file = mutate_file_contents(str(path), SOURCE)
        (Path("mutants") / path.parent).mkdir(parents=True, exist_ok=True)
        (Path("mutants") / path).write_text(mutated_file.code)
        data = SourceFileMutationData(path=path)
        data.exit_code_by_key = {get_mutant_name(path, name): exit_code for name in mutated_file.mutant_names}
        data.save()
    return paths


def reported_files(output: Path) -> list[str]:
    index = (output / "index.html").read_text(encoding="utf-8")
    return re.findall(r'<tr><td><a href="[^"]*">([^<]*)</a></td>', index)


@pytest.mark.parametrize(
    "args, expected",
    [
        pytest.param([], ["src/other/c.py", "src/pkg/a.py", "src/pkg/b.py"], id="everything"),
        pytest.param(["."], ["src/other/c.py", "src/pkg/a.py", "src/pkg/b.py"], id="current directory"),
        pytest.param(["src/pkg"], ["src/pkg/a.py", "src/pkg/b.py"], id="directory"),
        pytest.param(["src/pkg/"], ["src/pkg/a.py", "src/pkg/b.py"], id="directory with slash"),
        pytest.param(["src/pkg/b.py"], ["src/pkg/b.py"], id="file"),
        pytest.param(["src/pkg/a.py", "src/other"], ["src/other/c.py", "src/pkg/a.py"], id="file and directory"),
    ],
)
def test_export_html_reports_on_the_given_files_and_directories(project: Path, args: list[str], expected: list[str]):
    write_package()

    result = CliRunner().invoke(cli, ["export-html", *args])

    assert result.exit_code == 0, result.output
    assert reported_files(project / "html") == expected
    files = "file" if len(expected) == 1 else "files"
    assert f"Saved HTML report for {len(expected)} {files} to" in result.output
    # only the pages of the reported files are written
    assert sorted(p.relative_to(project / "html").as_posix() for p in (project / "html").rglob("*.py.html")) == [
        f"{name}.html" for name in expected
    ]


def test_export_html_with_a_path_that_has_no_results(project: Path):
    write_package()
    Path("docs").mkdir()

    result = CliRunner().invoke(cli, ["export-html", "docs"])

    assert result.exit_code == 1
    assert "No mutation results for docs" in result.output
    assert not (project / "html").exists()


def test_export_html_follows_links_inside_a_selected_directory(project: Path):
    write_package()
    Path("shared").mkdir()
    Path("src/pkg/b.py").rename("shared/b.py")
    try:
        Path("src/pkg/b.py").symlink_to(project / "shared" / "b.py")
    except OSError:
        pytest.skip("creating symlinks is not allowed here")

    result = CliRunner().invoke(cli, ["export-html", "src/pkg"])

    assert result.exit_code == 0, result.output
    assert reported_files(project / "html") == ["src/pkg/a.py", "src/pkg/b.py"]


def test_export_html_removes_pages_of_files_no_longer_in_the_report(project: Path):
    write_package()
    (project / "html").mkdir()
    (project / "html" / "notes.py.html").write_text("my own notes")

    CliRunner().invoke(cli, ["export-html"])
    result = CliRunner().invoke(cli, ["export-html", "src/pkg/a.py"])

    assert result.exit_code == 0, result.output
    assert sorted(p.relative_to(project / "html").as_posix() for p in (project / "html").rglob("*.html")) == [
        "index.html",
        "notes.py.html",
        "src/pkg/a.py.html",
    ]


def test_export_html_with_a_path_that_does_not_exist(project: Path):
    write_package()

    result = CliRunner().invoke(cli, ["export-html", "no/such/dir"])

    assert result.exit_code == 2
    assert "does not exist" in result.output


def test_export_html_output_option(project: Path):
    write_project([KILLED, KILLED, SURVIVED, KILLED, KILLED, KILLED])

    result = CliRunner().invoke(cli, ["export-html", "--output", "report"])

    assert result.exit_code == 0, result.output
    assert "Saved HTML report for 1 file to" in result.output
    assert listed_mutants(read_page(project / "report")) == [mutant(3)]


def test_export_html_without_results(project: Path):
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["test.py"]\n')
    Path("test.py").write_text(SOURCE)

    result = CliRunner().invoke(cli, ["export-html"])

    assert result.exit_code == 0, result.output
    assert 'No previous mutation data found. Run "mutmut run" first.' in result.output
    assert not (project / "html").exists()


def test_export_html_only_survivors_filters_files_within_selected_paths(project: Path):
    a, b, _ = write_package()
    data = SourceFileMutationData(path=b)
    data.load()
    data.exit_code_by_key = dict(
        zip(data.exit_code_by_key, [KILLED, TIMEOUT, TYPE_CHECK, NO_TESTS, None, KILLED], strict=True)
    )
    data.save()
    runner = CliRunner()
    assert runner.invoke(cli, ["export-html"]).exit_code == 0

    result = runner.invoke(cli, ["export-html", "src/pkg", "--only-survivors"])

    assert result.exit_code == 0, result.output
    assert reported_files(project / "html") == [a.as_posix()]
    assert "Saved HTML report for 1 file" in result.output
    assert not (project / "html" / page_path_for(b)).exists()


def test_export_html_no_survivors_replaces_previous_report(project: Path):
    write_package(KILLED)
    runner = CliRunner()
    assert runner.invoke(cli, ["export-html"]).exit_code == 0

    result = runner.invoke(cli, ["export-html", "--only-survivors"])

    assert result.exit_code == 0, result.output
    assert "No surviving mutants" in result.output
    assert reported_files(project / "html") == []
    assert not list((project / "html").rglob("*.py.html"))
