"""A static HTML report of the results of the last `mutmut run`.

The report reads only what `mutmut run` stores in the mutants directory, and it never runs tests:
retesting is what `mutmut browse` is for.
"""

from __future__ import annotations

import html
import os
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import fields
from pathlib import Path
from urllib.parse import quote

from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.diff_apply import get_diffs_for_mutants
from mutmut.mutation.source_index import SourceIndex
from mutmut.stats import Stat
from mutmut.stats import collect_stat
from mutmut.stats import status_by_exit_code
from mutmut.utils.file_utils import walk_mutatable_files

#: Statuses that mean the tests (or the type checker) did their job, hidden unless asked for
KILLED_STATUSES = ("killed", "caught by type check")

#: The order statuses are listed in, most in need of attention first.
#: A line with several mutants is marked with the status that comes first here.
STATUS_ORDER = (
    "survived",
    "no tests",
    "timeout",
    "suspicious",
    "segfault",
    "pytest error",
    "not checked",
    "skipped",
    "caught by type check",
    "killed",
)

STATUS_DESCRIPTIONS = {
    "survived": "No test failed with this mutant.",
    "no tests": "No test executes this code.",
    "timeout": "The tests did not finish in time.",
    "suspicious": "The test run ended with an unexpected exit code.",
    "segfault": "The test run crashed.",
    "pytest error": "Pytest itself failed with an internal error.",
    "not checked": "Not checked in the last mutmut run.",
    "skipped": "Skipped.",
    "caught by type check": "The type checker rejected this mutant.",
    "killed": "A test failed with this mutant.",
}

#: Marks the pages this module writes, so that a new report only removes pages of an earlier one
GENERATOR = "mutmut export-html"

CSS = """
:root { color-scheme: light dark; --bg: #fff; --fg: #1f2328; --muted: #656d76; --border: #d0d7de;
  --survived: #ffd7d5; --no-tests: #fff1c2; --other: #e7e1f7; --killed: #dafbe1; --code-bg: #f6f8fa; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0d1117; --fg: #e6edf3; --muted: #8d96a0; --border: #30363d;
    --survived: #5c1f1d; --no-tests: #4b3b0b; --other: #352a55; --killed: #10391c; --code-bg: #161b22; }
}
body { background: var(--bg); color: var(--fg); font: 14px/1.5 system-ui, sans-serif; margin: 0 auto;
  max-width: 1100px; padding: 16px; }
a { color: inherit; }
.muted { color: var(--muted); }
.warning { background: var(--no-tests); border-radius: 6px; padding: 8px; }
.table-wrap { overflow-x: auto; }
table.summary { border-collapse: collapse; width: 100%; }
table.summary th, table.summary td { border-bottom: 1px solid var(--border); padding: 4px 8px; text-align: right; }
table.summary th:first-child, table.summary td:first-child { text-align: left; }
table.summary tfoot td { font-weight: 600; }
pre, code { font: 13px/1.45 ui-monospace, SFMono-Regular, Consolas, monospace; }
.source { border: 1px solid var(--border); border-radius: 6px; overflow-x: auto; background: var(--code-bg); }
.line { display: flex; white-space: pre; }
.lineno { color: var(--muted); min-width: 4em; padding-right: 1em; text-align: right; user-select: none; }
.status-survived { background: var(--survived); }
.status-no-tests { background: var(--no-tests); }
.status-timeout, .status-suspicious, .status-segfault, .status-pytest-error, .status-not-checked,
.status-skipped { background: var(--other); }
.status-killed, .status-caught-by-type-check { background: var(--killed); }
.mutants { margin: 0 0 4px 5em; white-space: normal; }
details { margin: 2px 0; }
summary { cursor: pointer; }
details pre { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; margin: 4px 0 8px;
  overflow-x: auto; padding: 8px; }
.del { color: #cf222e; } .add { color: #1a7f37; }
@media (prefers-color-scheme: dark) { .del { color: #ff7b72; } .add { color: #3fb950; } }
"""


@dataclass
class FileReport:
    path: Path
    data: SourceFileMutationData
    stat: Stat


def css_class(status: str) -> str:
    return "status-" + status.replace(" ", "-")


def mutation_score(stat: Stat) -> float | None:
    """The share of mutants the tests caught, as a percentage, or None if no mutant was tested.

    Uses the formula of `mutmut badge`: killed and timed out mutants out of all that were not
    skipped. Mutants caught by the type checker count as not caught, as they do there."""
    tested = stat.total - stat.skipped
    if tested <= 0:
        return None
    return (stat.killed + stat.timeout) / tested * 100


def format_score(score: float | None) -> str:
    return "–" if score is None else f"{score:.1f}%"


def page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f'<meta name="generator" content="{GENERATOR}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n<style>{CSS}</style>\n</head>\n"
        f"<body>\n{body}\n</body>\n</html>\n"
    )


def page_path_for(path: Path) -> str:
    """The path of a source file's page, relative to the report directory.

    Source files outside the current directory still get a page inside the report directory."""
    parts = [part if part != ".." else "__" for part in path.parts[1 if path.anchor else 0 :]]
    return "/".join(parts) + ".html"


def index_link_for(path: Path) -> str:
    """The link from the page of a source file back to the index."""
    return "../" * page_path_for(path).count("/") + "index.html"


def read_source_lines(path: Path) -> list[str]:
    """Read the lines of a source file, the way `mutmut run` reads it and libcst numbers them."""
    # `mutmut run` reads sources as UTF-8 whatever their coding cookie says. A source that is not
    # valid UTF-8 any more (it changed since the run) is shown with replacement characters.
    text = path.read_text(encoding="utf-8", errors="replace")
    # unlike str.splitlines(), this does not break lines on form feeds and other separators
    lines = text.split("\n")
    return lines[:-1] if lines[-1] == "" else lines


class Selection:
    """The source files and directories given on the command line.

    Paths are compared as files on disk, so a source file reached through a symlink or junction in
    a selected directory is in the selection, and so is a path that differs only in case on a
    file system that ignores case."""

    def __init__(self, paths: Sequence[Path]) -> None:
        self.everything = not paths
        # the directories of the source files are the same for many files, so stat each once
        self.file_id_cache: dict[Path, tuple[int, int] | None] = {}
        self.names = {self.name(p) for p in paths}
        self.ids = {file_id for p in paths if (file_id := self.file_id(p.absolute())) is not None}

    @staticmethod
    def name(path: Path) -> str:
        return os.path.normcase(os.path.abspath(path))

    def file_id(self, path: Path) -> tuple[int, int] | None:
        if path not in self.file_id_cache:
            try:
                stat = os.stat(path)
            except OSError:
                self.file_id_cache[path] = None
            else:
                # some file systems have no inode numbers, and then every file has 0
                self.file_id_cache[path] = (stat.st_dev, stat.st_ino) if stat.st_ino else None
        return self.file_id_cache[path]

    def __contains__(self, path: Path) -> bool:
        if self.everything:
            return True
        absolute = path.absolute()
        return any(self.name(p) in self.names or self.file_id(p) in self.ids for p in [absolute, *absolute.parents])


def collect_file_reports(selected: Sequence[Path] = ()) -> list[FileReport]:
    selection = Selection(selected)
    reports = []
    for path in walk_mutatable_files():
        if path not in selection:
            continue
        data = SourceFileMutationData(path=path)
        data.load()
        if not data.exit_code_by_key:
            continue
        reports.append(FileReport(path=path, data=data, stat=collect_stat(data)))
    return sorted(reports, key=lambda r: r.path.as_posix())


#: The columns of the summary table, as (Stat field, header). Every field but `total` is a status.
SUMMARY_COLUMNS = [
    ("survived", "Survived"),
    ("no_tests", "No tests"),
    ("timeout", "Timeout"),
    ("suspicious", "Suspicious"),
    ("segfault", "Segfault"),
    ("pytest_error", "Pytest error"),
    ("skipped", "Skipped"),
    ("not_checked", "Not checked"),
    ("caught_by_type_check", "Type check"),
    ("killed", "Killed"),
    ("total", "Total"),
]


def render_index(reports: list[FileReport], *, only_survivors: bool = False) -> str:
    total = Stat(**{f.name: sum(getattr(r.stat, f.name) for r in reports) for f in fields(Stat)})

    def cells(stat: Stat) -> str:
        counts = "".join(f"<td>{getattr(stat, name)}</td>" for name, _ in SUMMARY_COLUMNS)
        return counts + f"<td>{format_score(mutation_score(stat))}</td>"

    rows = "\n".join(
        f'<tr><td><a href="{html.escape(quote(page_path_for(r.path)))}">{html.escape(r.path.as_posix())}</a></td>'
        f"{cells(r.stat)}</tr>"
        for r in reports
    )
    headers = "".join(f"<th>{header}</th>" for _, header in SUMMARY_COLUMNS)
    scope = ""
    if only_survivors:
        scope = "<p>Only files with surviving mutants are included.</p>" if reports else "<p>No surviving mutants.</p>"
    body = (
        f"<h1>Mutation testing report</h1>\n{scope}"
        f'<p class="muted">Mutation score: {format_score(mutation_score(total))}. '
        "This is the share of mutants that were killed or timed out, out of all that were not skipped, "
        "as in <code>mutmut badge</code>.</p>\n"
        '<div class="table-wrap"><table class="summary">\n'
        f"<thead><tr><th>File</th>{headers}<th>Score</th></tr></thead>\n"
        f"<tbody>\n{rows}\n</tbody>\n"
        f"<tfoot><tr><td>Total</td>{cells(total)}</tr></tfoot>\n"
        "</table></div>\n"
    )
    return page("Mutation testing report", body)


def render_diff(diff: str | Exception) -> str:
    if isinstance(diff, Exception):
        return f"<pre>{html.escape(f'Could not read this mutant: {type(diff).__name__}: {diff}')}</pre>"
    lines = []
    in_header = True  # the `---` and `+++` lines before the first hunk
    # split on newlines only, as the diff was joined: a changed line can hold a form feed
    for line in diff.split("\n"):
        escaped = html.escape(line)
        in_header = in_header and not line.startswith("@@")
        if not in_header and line.startswith("-"):
            lines.append(f'<span class="del">{escaped}</span>')
        elif not in_header and line.startswith("+"):
            lines.append(f'<span class="add">{escaped}</span>')
        else:
            lines.append(escaped)
    return "<pre>" + "\n".join(lines) + "</pre>"


class FileRenderer:
    """Renders the page of one source file."""

    def __init__(self, report: FileReport, *, show_killed: bool, source_index: SourceIndex | None = None) -> None:
        self.report = report
        self.show_killed = show_killed
        self.source_index = source_index if source_index is not None else SourceIndex.load()
        data = report.data
        self.is_listed = {
            key: show_killed or status_by_exit_code[exit_code] not in KILLED_STATUSES
            for key, exit_code in data.exit_code_by_key.items()
        }
        self.shadowed_by_key = data.shadowed_by_key()
        self.shadowed_by_shadowing_key: dict[str, list[str]] = {}
        for key, shadowing_key in self.shadowed_by_key.items():
            self.shadowed_by_shadowing_key.setdefault(shadowing_key, []).append(key)
        listed_keys = [key for key, listed in self.is_listed.items() if listed]
        self.diff_by_key = get_diffs_for_mutants(listed_keys, report.path) if listed_keys else {}

    def status(self, key: str) -> str:
        return status_by_exit_code[self.report.data.exit_code_by_key[key]]

    def rank(self, key: str) -> int:
        return STATUS_ORDER.index(self.status(key))

    def mutant(self, key: str) -> str:
        data = self.report.data
        exit_code = data.exit_code_by_key[key]
        status = self.status(key)
        description = STATUS_DESCRIPTIONS.get(status, "Unknown status.")
        if exit_code is not None:
            description += f" (exit code {exit_code})"
        if status == "caught by type check" and data.type_check_error_by_key.get(key):
            description += f": {data.type_check_error_by_key[key]}"

        shadowed = [k for k in self.shadowed_by_shadowing_key.get(key, []) if self.is_listed[k]]
        shadowed_html = ""
        if shadowed:
            mutants = "mutant" if len(shadowed) == 1 else "mutants"
            shadowed_html = (
                f"<p>It removes code that holds {len(shadowed)} more {mutants}, "
                f"which are listed here instead of on their own lines:</p>\n{self.mutants(shadowed)}"
            )

        return (
            f'<details id="{html.escape(key)}"><summary><code>{html.escape(key)}</code> '
            f'<span class="{css_class(status)}">{html.escape(status)}</span></summary>\n'
            f"<p>{html.escape(description)}</p>\n"
            f"{render_diff(self.diff_by_key[key])}\n{shadowed_html}</details>"
        )

    def mutants(self, keys: list[str]) -> str:
        return "\n".join(self.mutant(k) for k in sorted(keys, key=self.rank))

    def render(self) -> str:
        report, data = self.report, self.report.data

        # each listed mutant goes on the first line it changes, unless a shadowing mutant lists it
        keys_by_line: dict[int, list[str]] = {}
        unplaced = []
        for key in data.exit_code_by_key:
            if not self.is_listed[key] or key in self.shadowed_by_key:
                continue
            span = data.source_span_by_key.get(key)
            if span is None:
                unplaced.append(key)
            else:
                keys_by_line.setdefault(span.start_line, []).append(key)

        path = Path(report.path)
        try:
            source_lines = read_source_lines(path)
            if str(path) in self.source_index.version_by_source:
                changed_since_run = not self.source_index.is_unchanged(path)
            else:
                changed_since_run = path.stat().st_mtime > data.meta_path.stat().st_mtime
        except OSError:
            source_lines = []
            changed_since_run = False

        lines = []
        for number, text in enumerate(source_lines, start=1):
            keys = keys_by_line.pop(number, [])
            status_class = f" {css_class(self.status(min(keys, key=self.rank)))}" if keys else ""
            lines.append(
                f'<div class="line{status_class}" id="L{number}"><span class="lineno">{number}</span>'
                f"<span>{html.escape(text)}</span></div>"
            )
            if keys:
                lines.append(f'<div class="mutants">{self.mutants(keys)}</div>')

        # mutants whose line is not in the file any more, e.g. it changed since the run
        for keys in keys_by_line.values():
            unplaced.extend(keys)

        title = report.path.as_posix()
        shown = "all mutants" if self.show_killed else "mutants that were not killed"
        body = (
            f'<p><a href="{html.escape(index_link_for(report.path))}">&larr; All files</a></p>\n'
            f"<h1><code>{html.escape(title)}</code></h1>\n"
            f'<p class="muted">Mutation score: {format_score(mutation_score(report.stat))}. Showing {shown}.</p>\n'
        )
        if changed_since_run:
            body += (
                '<p class="warning">This file changed after the last <code>mutmut run</code>, '
                "so some mutants may be shown on the wrong lines.</p>\n"
            )
        if unplaced:
            body += f"<h2>Mutants without a source location</h2>\n{self.mutants(unplaced)}\n"
        body += '<div class="source">\n' + "\n".join(lines) + "\n</div>\n"
        return page(title, body)


def render_file(report: FileReport, *, show_killed: bool, source_index: SourceIndex | None = None) -> str:
    return FileRenderer(report, show_killed=show_killed, source_index=source_index).render()


def write_html_report(
    output_dir: Path, *, show_killed: bool, selected: Sequence[Path] = (), only_survivors: bool = False
) -> list[FileReport] | None:
    """Write `index.html` and one page per source file to `output_dir`.

    :param selected: Only report on these source files, and the source files in these directories.
        Nothing selected means every source file with results.
    :param only_survivors: Keep files with surviving mutants, including all their results in the totals.
    :return: The files in the report, or None if there was no mutation data to report."""
    reports = collect_file_reports(selected)
    if not reports:
        return None
    if only_survivors:
        reports = [report for report in reports if report.stat.survived]

    source_index = SourceIndex.load()
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.html").write_text(render_index(reports, only_survivors=only_survivors), encoding="utf-8")
    written = set()
    for report in reports:
        target = output_dir / page_path_for(report.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_file(report, show_killed=show_killed, source_index=source_index), encoding="utf-8")
        written.add(target)

    remove_old_pages(output_dir, keep=written)
    return reports


def remove_old_pages(output_dir: Path, *, keep: set[Path]) -> None:
    """Remove the pages an earlier report wrote for source files that are not in this one.

    They would not be linked from the index any more, and they would be out of date. Only files
    with the marker this module writes are removed, so other files in `output_dir` are safe."""
    marker = f'<meta name="generator" content="{GENERATOR}">'
    for path in output_dir.rglob("*.py.html"):
        if path in keep or not path.is_file():
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(1000)
        if marker in head:
            path.unlink()
