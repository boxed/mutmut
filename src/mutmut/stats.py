from __future__ import annotations

import inspect
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from json import JSONDecodeError
from pathlib import Path

from mutmut import fork_stats
from mutmut.configuration import InvalidMutantsDir
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.data import SourceFileMutationData
from mutmut.state import state
from mutmut.ui.terminal import print_status

PYTEST_EXIT_INTERNAL_ERROR = 3
SUSPICIOUS_EXIT_CODE = 35
# Set by mutmut itself for a mutant that only a run of the whole suite killed, which confirm_survivors
# and test_import_time_mutants do
KILLED_BY_WHOLE_SUITE_EXIT_CODE = 38

status_by_exit_code = defaultdict(
    lambda: "suspicious",
    {
        1: "killed",
        PYTEST_EXIT_INTERNAL_ERROR: "pytest error",
        0: "survived",
        5: "no tests",
        2: "check was interrupted by user",
        None: "not checked",
        33: "no tests",
        34: "skipped",
        SUSPICIOUS_EXIT_CODE: "suspicious",
        36: "timeout",
        37: "caught by type check",
        KILLED_BY_WHOLE_SUITE_EXIT_CODE: "killed",
        -24: "timeout",  # SIGXCPU
        24: "timeout",  # SIGXCPU
        152: "timeout",  # SIGXCPU
        255: "timeout",
        -11: "segfault",
        -9: "segfault",
    },
)

emoji_by_status = {
    "survived": "🙁",
    "no tests": "🫥",
    "timeout": "⏰",
    "suspicious": "🤔",
    "skipped": "🔇",
    "caught by type check": "🧙",
    "check was interrupted by user": "🛑",
    "not checked": "?",
    "killed": "🎉",
    "segfault": "💥",
    "pytest error": "🚨",
}

exit_code_to_emoji = {exit_code: emoji_by_status[status] for exit_code, status in status_by_exit_code.items()}

# `mutmut run --exit-code` exits with these OR-ed together, over the mutants of the run. 1, 2, 4 and 8 are the
# exit codes of mutmut 2.
run_exit_code_by_status = {
    "killed": 0,
    "caught by type check": 0,
    "skipped": 0,
    "survived": 2,
    "no tests": 2,
    "timeout": 4,
    "suspicious": 8,
    "segfault": 16,
    "pytest error": 32,
    # the run did not get a result for the mutant
    "not checked": 1,
    "check was interrupted by user": 1,
}


def run_exit_code(exit_codes: Iterable[int | None], *, interrupted: bool) -> int:
    """The exit code of ``mutmut run --exit-code`` for the results of the mutants in the run."""
    code = 1 if interrupted else 0
    for exit_code in exit_codes:
        code |= run_exit_code_by_status[status_by_exit_code[exit_code]]
    return code


@dataclass
class Stat:
    not_checked: int
    killed: int
    survived: int
    total: int
    no_tests: int
    skipped: int
    suspicious: int
    timeout: int
    check_was_interrupted_by_user: int
    segfault: int
    pytest_error: int
    caught_by_type_check: int


def collect_stat(m: SourceFileMutationData) -> Stat:
    r = {k.replace(" ", "_"): 0 for k in status_by_exit_code.values()}
    for k, v in m.exit_code_by_key.items():
        # noinspection PyTypeChecker
        r[status_by_exit_code[v].replace(" ", "_")] += 1
    return Stat(
        **r,
        total=sum(r.values()),
    )


def calculate_summary_stats(source_file_mutation_data_by_path: dict[str, SourceFileMutationData]) -> Stat:
    stats = [collect_stat(x) for x in source_file_mutation_data_by_path.values()]
    return Stat(
        not_checked=sum(x.not_checked for x in stats),
        killed=sum(x.killed for x in stats),
        survived=sum(x.survived for x in stats),
        total=sum(x.total for x in stats),
        no_tests=sum(x.no_tests for x in stats),
        skipped=sum(x.skipped for x in stats),
        suspicious=sum(x.suspicious for x in stats),
        timeout=sum(x.timeout for x in stats),
        check_was_interrupted_by_user=sum(x.check_was_interrupted_by_user for x in stats),
        segfault=sum(x.segfault for x in stats),
        pytest_error=sum(x.pytest_error for x in stats),
        caught_by_type_check=sum(x.caught_by_type_check for x in stats),
    )


def _format(s: Stat) -> str:
    line = f"{(s.total - s.not_checked)}/{s.total}  🎉 {s.killed} 🫥 {s.no_tests}  ⏰ {s.timeout}  🤔 {s.suspicious}  🙁 {s.survived}  🔇 {s.skipped}  🧙 {s.caught_by_type_check}"
    # rare, so only shown when there are any
    if s.segfault:
        line += f"  💥 {s.segfault}"
    if s.pytest_error:
        line += f"  🚨 {s.pytest_error}"
    return line


def print_stats(
    source_file_mutation_data_by_path: dict[str, SourceFileMutationData], force_output: bool = False
) -> None:
    print_status(
        lambda: _format(calculate_summary_stats(source_file_mutation_data_by_path)),
        force_output=force_output,
    )


def format_line_ranges(lines: Iterable[int]) -> str:
    """Write line numbers compactly, like ``"1-3,7"`` for 1, 2, 3 and 7."""
    ranges: list[str] = []
    sorted_lines = sorted(set(lines))
    start = 0
    for i in range(1, len(sorted_lines) + 1):
        if i == len(sorted_lines) or sorted_lines[i] != sorted_lines[i - 1] + 1:
            first, last = sorted_lines[start], sorted_lines[i - 1]
            ranges.append(str(first) if first == last else f"{first}-{last}")
            start = i
    return ",".join(ranges)


def parse_line_ranges(text: str) -> set[int]:
    """Read line numbers written by ``format_line_ranges``."""
    lines: set[int] = set()
    for part in filter(None, text.split(",")):
        first, _, last = part.partition("-")
        lines.update(range(int(first), int(last or first) + 1))
    return lines


def load_stats() -> bool:
    did_load = False
    try:
        with open(get_mutants_dir() / "mutmut-stats.json", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in data.pop("tests_by_mangled_function_name").items():
                state().tests_by_mangled_function_name[k] |= set(v)
            state().duration_by_test = data.pop("duration_by_test")
            state().stats_time = data.pop("stats_time")
            state().old_function_hashes = data.pop("function_hashes", {})
            for k, v in data.pop("function_dependencies", {}).items():
                state().function_dependencies[k] = set(v)
            state().old_config_fingerprint = data.pop("config_fingerprint", {})
            state().old_watched_file_hashes = data.pop("watched_file_hashes", {})
            state().old_git_commit = data.pop("git_commit", None)
            state().old_test_file_hashes = data.pop("test_file_hashes", {})
            state().lines_by_function_and_test = {
                function: {test: parse_line_ranges(lines) for test, lines in lines_by_test.items()}
                for function, lines_by_test in data.pop("lines_by_function_and_test", {}).items()
            }
            state().line_source_hash_by_function = data.pop("line_source_hash_by_function", {})
            state().import_time_functions = set(data.pop("import_time_functions", []))
            state().test_file_hashes = state().old_test_file_hashes
            # Preserve the loaded baseline; only a full run refreshes it.
            state().watched_file_hashes = state().old_watched_file_hashes
            state().git_commit = state().old_git_commit
            assert not data, data
            did_load = True
    except (FileNotFoundError, JSONDecodeError):
        pass
    return did_load


def load_config_fingerprint() -> dict[str, str]:
    """Read the config fingerprint that the last run saved, empty if there is none.

    `load_stats` reads it too, but mutmut generates the mutants before it loads the stats."""
    try:
        with open(get_mutants_dir() / "mutmut-stats.json", encoding="utf-8") as f:
            fingerprint: dict[str, str] = json.load(f).get("config_fingerprint", {})
            return fingerprint
    except (FileNotFoundError, JSONDecodeError):
        return {}


def save_stats() -> None:
    with open(get_mutants_dir() / "mutmut-stats.json", "w", encoding="utf-8") as f:
        json.dump(
            dict(
                tests_by_mangled_function_name={k: list(v) for k, v in state().tests_by_mangled_function_name.items()},
                duration_by_test=state().duration_by_test,
                stats_time=state().stats_time,
                function_hashes={
                    function: function_hash
                    for function, function_hash in state().current_function_hashes.items()
                    if function not in state().functions_without_stats
                },
                function_dependencies={k: list(v) for k, v in state().function_dependencies.items()},
                config_fingerprint=config().config_fingerprint(),
                watched_file_hashes=state().watched_file_hashes,
                git_commit=state().git_commit,
                test_file_hashes=state().test_file_hashes,
                lines_by_function_and_test={
                    function: {test: format_line_ranges(lines) for test, lines in lines_by_test.items()}
                    for function, lines_by_test in state().lines_by_function_and_test.items()
                },
                line_source_hash_by_function=state().line_source_hash_by_function,
                import_time_functions=sorted(state().import_time_functions),
            ),
            f,
            indent=4,
        )


# Set once loading the config failed in this process, so later hits skip the reload.
_config_unavailable = False


def record_trampoline_hit(name: str, caller: str | None = None) -> None:
    global _config_unavailable
    assert not name.startswith("src."), "Failed trampoline hit. Module name starts with `src.`, which is invalid"

    if _config_unavailable:
        return
    try:
        cfg = config()
    except (FileNotFoundError, InvalidMutantsDir):
        # Mutated code can run in a process that mutmut did not start, e.g. a subprocess that a test
        # spawns in another working directory. Its hits never reach mutmut's stats, so skip them.
        # Started in the mutants dir, it reads the config mutmut copied there, whose mutants_dir
        # names that directory itself and so fails validation (#698).
        _config_unavailable = True
        return

    mutated_source_paths = cfg.resolved_mutated_source_paths

    if cfg.max_stack_depth != -1:
        f = inspect.currentframe()
        c = cfg.max_stack_depth
        while c and f:
            filename = f.f_code.co_filename
            f = f.f_back
            if "pytest" in filename or "hammett" in filename or "unittest" in filename:
                break
            try:
                file_path = Path(filename).resolve(strict=True)
            except OSError:
                # frames without a source file, e.g. "<string>" for the __init__ that @dataclass generates
                continue
            if any(path in file_path.parents for path in mutated_source_paths):
                # only include stack frames of user-code; exclude mutmut and 3rd library stack frames
                c -= 1

        if not c:
            return

    state()._stats.add(name)
    if fork_stats.child is not None:
        fork_stats.child.record(name, caller if cfg.track_dependencies else None)
    if caller is not None and cfg.track_dependencies:
        state().function_dependencies[name].add(caller)
