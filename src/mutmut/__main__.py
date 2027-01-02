from __future__ import annotations

import ast
import ctypes
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import warnings
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from colorsys import hls_to_rgb
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from io import BytesIO
from io import TextIOBase
from io import TextIOWrapper
from json import JSONDecodeError
from math import ceil
from multiprocessing import get_start_method
from multiprocessing import set_start_method
from multiprocessing.sharedctypes import RawArray
from os import makedirs
from pathlib import Path
from time import process_time
from types import TracebackType
from typing import Any

import click
import libcst as cst

from mutmut.code_coverage import gather_coverage
from mutmut.code_coverage import get_covered_lines_for_file
from mutmut.code_coverage import get_excluded_lines_for_file
from mutmut.configuration import Config
from mutmut.configuration import ProcessIsolation
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.core import MutmutProgrammaticFailException
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.diff_apply import apply_mutant
from mutmut.mutation.diff_apply import find_mutant
from mutmut.mutation.diff_apply import get_diff_for_mutant
from mutmut.mutation.diff_apply import get_diffs_for_mutants
from mutmut.mutation.file_mutation import FailedTypeCheckMutant
from mutmut.mutation.file_mutation import MutatedFile
from mutmut.mutation.file_mutation import compute_function_hashes
from mutmut.mutation.file_mutation import filter_mutants_with_type_checker
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.mutation.source_index import SourceIndex
from mutmut.mutation.source_index import SourceVersion
from mutmut.mutation.source_index import digest_of_source
from mutmut.mutation.source_index import stat_of_source
from mutmut.mutation.source_index import target_path_identity
from mutmut.mutation.trampoline import set_dependency_tracking_depth
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.reachability import drop_stale_line_data
from mutmut.reachability import forget_line_data_of_modules
from mutmut.reachability import forget_line_data_of_tests
from mutmut.reachability import get_function_sources_by_key
from mutmut.reachability import get_tests_for_mutant
from mutmut.reachability import set_line_source_hashes
from mutmut.runners.harness import CollectTestsFailedException
from mutmut.runners.harness import PytestRunner
from mutmut.runners.harness import collected_test_names
from mutmut.runners.harness import describe_killers
from mutmut.runners.harness import killers_dir
from mutmut.runners.harness import killers_file
from mutmut.runners.harness import take_first_failure
from mutmut.runners.import_time import find_import_time_functions
from mutmut.state import state
from mutmut.stats import KILLED_BY_WHOLE_SUITE_EXIT_CODE
from mutmut.stats import PYTEST_EXIT_INTERNAL_ERROR
from mutmut.stats import calculate_summary_stats
from mutmut.stats import emoji_by_status
from mutmut.stats import load_config_fingerprint
from mutmut.stats import load_stats
from mutmut.stats import print_stats
from mutmut.stats import run_exit_code
from mutmut.stats import save_stats
from mutmut.stats import status_by_exit_code
from mutmut.ui.browse import run_result_browser
from mutmut.ui.html_report import write_html_report
from mutmut.ui.terminal import print_status
from mutmut.utils.file_utils import copy_also_copy_files
from mutmut.utils.file_utils import copy_src_dir
from mutmut.utils.file_utils import incomplete_packages_message
from mutmut.utils.file_utils import partition_source_files
from mutmut.utils.file_utils import reset_stale_meta_verdicts
from mutmut.utils.file_utils import setup_source_paths
from mutmut.utils.file_utils import walk_mutatable_files
from mutmut.utils.file_utils import walk_source_files
from mutmut.utils.format_utils import get_module_from_key
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import mangled_name_from_mutant_name
from mutmut.workers.isolation import MutantResult
from mutmut.workers.isolation import MutantRunner
from mutmut.workers.isolation import SpawnRunner
from mutmut.workers.isolation import get_mutant_runner

if sys.platform == "win32":
    # A redirected stdout uses the ANSI code page on Windows, which cannot encode the spinner or the emoji.
    for _stream in (sys.__stdout__, sys.__stderr__):
        if isinstance(_stream, TextIOWrapper):
            _stream.reconfigure(encoding="utf-8")

# Document: surviving mutants are retested when you ask mutmut to retest them, interactively in the UI or via command line

# TODO: pragma no mutate should end up in `skipped` category


class InvalidGeneratedSyntaxException(Exception):
    def __init__(self, file: Path | str) -> None:
        super().__init__(
            f"Mutmut generated invalid python syntax for {file}. "
            "If the original file has valid python syntax, please file an issue "
            "with a minimal reproducible example file."
        )


class MutantGenerationWorkerDiedException(Exception):
    def __init__(self, files: list[Path]) -> None:
        if len(files) == 1:
            working_on = f" while generating mutants for {files[0]}"
        elif files:
            working_on = f" while generating mutants for one of {', '.join(str(f) for f in files)}"
        else:
            working_on = ""
        super().__init__(
            f"A worker process died unexpectedly{working_on}. "
            "This usually means it was killed by the operating system for using too much memory. "
            "Try running with fewer worker processes, e.g. `mutmut run --max-children 1` "
            "(the default is the number of CPUs), or give mutmut more memory."
        )


@dataclass
class FileMutationResult:
    """Dataclass to transfer warnings and errors from child processes to the parent"""

    warnings: list[Warning] = field(default_factory=list)
    error: Exception | None = None
    unmodified: bool = False
    ignored: bool = False
    changed_functions: set[str] | None = None
    current_hashes: dict[str, str] | None = None
    #: What the mutants were generated from
    source_version: SourceVersion | None = None


@dataclass
class MutantGenerationStats:
    mutated: int = 0
    unmodified: int = 0
    ignored: int = 0


def create_mutants(max_children: int, *, reusable: set[Path] | None = None) -> MutantGenerationStats:
    stats = MutantGenerationStats()

    def count(result: FileMutationResult) -> None:
        for warning in result.warnings:
            warnings.warn(warning)
        if result.error:
            raise result.error
        if result.unmodified:
            stats.unmodified += 1
        elif result.ignored:
            stats.ignored += 1
        else:
            stats.mutated += 1
        if result.current_hashes:
            state().current_function_hashes.update(result.current_hashes)

    mutatable_paths, ignored_paths = partition_source_files(walk_source_files())
    mutants_dir = get_mutants_dir()

    # A file that is not mutated, or whose mutants are up to date, is settled here: a worker would
    # cost a new interpreter that imports mutmut under the spawn start method, the only one on Windows.
    paths: list[Path] = []
    for path in mutatable_paths:
        if reusable is not None:
            if path in reusable and (
                result := _result_if_mutants_are_up_to_date(path, mutants_dir / path, verified=True)
            ):
                count(result)
            else:
                paths.append(path)
        elif result := _result_if_mutants_are_up_to_date(path, mutants_dir / path):
            count(result)
        else:
            paths.append(path)

    if not paths and not ignored_paths:
        return stats

    source_index = SourceIndex.load()
    targets_to_forget = {target_path_identity(mutants_dir / path) for path in (*ignored_paths, *paths)}
    reset_stale_meta_verdicts(source_index, targets_to_forget)
    # Forget ignored files before overwriting them so toggling mutatable -> ignored -> mutatable
    # cannot reuse an unmutated copy even if the run is interrupted mid-copy.
    source_index.forget(ignored_paths)
    source_index.forget(paths)
    source_index.save()

    for path in ignored_paths:
        count(create_file_mutants(path))

    if not paths:
        return stats

    generation_fingerprint = config().config_fingerprint()["mutant_generation"]
    # A flag per file, set while a worker processes that file. It is in shared memory, so it
    # is still readable after a worker is killed, to report what that worker was working on.
    files_in_progress = RawArray(ctypes.c_bool, len(paths))
    # Not multiprocessing.Pool: when one of its workers dies, the task it was running is
    # lost and we would wait for its result forever. The executor raises BrokenProcessPool.
    executor = ProcessPoolExecutor(
        max_workers=max_children,
        initializer=_init_mutant_generation_worker,
        # Under the spawn start method the workers do not inherit state(), so hand them what they read from it.
        initargs=(files_in_progress, state()._covered_lines, state()._excluded_lines),
    )
    try:
        futures = {executor.submit(_create_file_mutants_in_worker, i, path): path for i, path in enumerate(paths)}
        for future in as_completed(futures):
            try:
                result = future.result()
            except BrokenProcessPool as e:
                in_progress = [path for path, flag in zip(paths, files_in_progress, strict=True) if flag]
                raise MutantGenerationWorkerDiedException(in_progress) from e
            count(result)
            if result.source_version:
                source_index.set(
                    futures[future],
                    result.source_version,
                    generation_fingerprint=generation_fingerprint,
                )
    finally:
        # if we stop early, skip the files not yet handed to a worker
        executor.shutdown(cancel_futures=True)
        source_index.save()
    return stats


_files_in_progress: ctypes.Array[ctypes.c_bool] | None = None


def _init_mutant_generation_worker(
    files_in_progress: ctypes.Array[ctypes.c_bool],
    covered_lines: dict[str, set[int]] | None,
    excluded_lines: dict[str, set[int]] | None,
) -> None:
    global _files_in_progress
    _files_in_progress = files_in_progress
    _set_lines_covered_by_tests(covered_lines, excluded_lines)
    # Die on Ctrl-C, like the workers of multiprocessing.Pool did. Otherwise a worker
    # reports the KeyboardInterrupt and goes on with the next file, and we wait for it.
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _create_file_mutants_in_worker(index: int, path: Path) -> FileMutationResult:
    assert _files_in_progress is not None
    _files_in_progress[index] = True
    try:
        return create_file_mutants(path, check_up_to_date=False)
    finally:
        _files_in_progress[index] = False


def create_file_mutants(path: Path, *, check_up_to_date: bool = True) -> FileMutationResult:
    try:
        print(path)
        output_path = get_mutants_dir() / path
        makedirs(output_path.parent, exist_ok=True)

        if config().should_mutate(path):
            return create_mutants_for_file(path, output_path, check_up_to_date=check_up_to_date)
        else:
            shutil.copy(path, output_path)
            if not config()._should_include_for_mutation(path):
                hashes = compute_function_hashes(output_path.read_bytes())
                return FileMutationResult(
                    ignored=True, current_hashes={get_mutant_name(path, key): h for key, h in hashes.items()}
                )
            return FileMutationResult(ignored=True)
    except Exception as e:
        return FileMutationResult(error=e)


def _set_lines_covered_by_tests(
    covered_lines: dict[str, set[int]] | None, excluded_lines: dict[str, set[int]] | None
) -> None:
    state()._covered_lines = covered_lines
    state()._excluded_lines = excluded_lines


def store_lines_covered_by_tests() -> None:
    if config().mutate_only_covered_lines:
        coverage_info = gather_coverage(PytestRunner(), list(walk_source_files()))
        state()._covered_lines = coverage_info.covered_lines
        state()._excluded_lines = coverage_info.excluded_lines


def _result_if_mutants_are_up_to_date(
    filename: Path, output_path: Path, *, verified: bool = False
) -> FileMutationResult | None:
    if verified:
        if not output_path.exists():
            return None
    else:
        try:
            source_mtime = os.path.getmtime(filename)
            mutant_mtime = os.path.getmtime(output_path)
        except OSError:
            return None
        # Without digest verification from copy_src_dir(), fall back to mtime:
        # source_mtime > mutant_mtime: the source file was modified after the mutant has been created
        # source_mtime == mutant_mtime: only copied, otherwise the mutant file is untouched
        # source_mtime < mutant_mtime: the mutations have been saved after copying; source file untouched
        if source_mtime >= mutant_mtime:
            return None
    data = SourceFileMutationData(path=filename)
    if not data.load():
        return None
    return FileMutationResult(
        unmodified=True,
        current_hashes={get_mutant_name(filename, func): h for func, h in data.hash_by_function_name.items()},
    )


def create_mutants_for_file(filename: Path, output_path: Path, *, check_up_to_date: bool = True) -> FileMutationResult:
    warnings: list[Warning] = []

    if check_up_to_date:
        up_to_date = _result_if_mutants_are_up_to_date(filename, output_path)
        if up_to_date is not None:
            return up_to_date

    # Before reading, so that an edit in between makes the file look changed in the next run.
    source_stat = stat_of_source(filename)
    content = filename.read_bytes()
    # Decode like open() does, with universal newlines.
    source = TextIOWrapper(BytesIO(content), encoding="utf-8").read()

    with open(output_path, "w", encoding="utf-8") as out:
        try:
            mutated_file = write_all_mutants_to_file(out=out, source=source, filename=filename)
        except cst.ParserSyntaxError as e:
            # if libcst cannot parse it, then copy the source without any mutations
            warnings.append(SyntaxWarning(f"Unsupported syntax in {filename} ({str(e)}), skipping"))
            out.write(source)
            mutated_file = MutatedFile(
                code=source, mutant_names=[], line_span_by_function_name={}, hash_by_function_name={}
            )

    # validate no syntax errors of mutants
    with open(output_path, encoding="utf-8") as f:
        try:
            ast.parse(f.read())
        except (IndentationError, SyntaxError) as e:
            invalid_syntax_error = InvalidGeneratedSyntaxException(output_path)
            invalid_syntax_error.__cause__ = e
            return FileMutationResult(warnings=warnings, error=invalid_syntax_error)

    hash_by_function_name = mutated_file.hash_by_function_name

    data = SourceFileMutationData(path=filename)
    data.load()
    old_hashes = data.hash_by_function_name
    changed = {f for f, h in hash_by_function_name.items() if old_hashes.get(f) != h}

    merged: dict[str, int | None] = {}
    for name in mutated_file.mutant_names:
        key = get_mutant_name(filename, name)
        func = mangled_name_from_mutant_name(key).rpartition(".")[2]
        if func not in hash_by_function_name or func in changed:
            merged[key] = None
        else:
            merged[key] = data.exit_code_by_key.get(key)
    data.exit_code_by_key = merged
    data.hash_by_function_name = dict(hash_by_function_name)
    data.source_span_by_key = {
        get_mutant_name(filename, name): span for name, span in mutated_file.source_span_by_mutant_name.items()
    }
    data.removed_span_by_key = {
        get_mutant_name(filename, name): span for name, span in mutated_file.removed_span_by_mutant_name.items()
    }
    data.save()

    MutantLineSpans(path=filename, span_by_function_name=mutated_file.line_span_by_function_name).save()

    current_hashes_qualified = {get_mutant_name(filename, func): h for func, h in hash_by_function_name.items()}
    changed_functions_qualified = {get_mutant_name(filename, func) for func in changed}

    return FileMutationResult(
        warnings=warnings,
        changed_functions=changed_functions_qualified,
        current_hashes=current_hashes_qualified,
        source_version=SourceVersion(digest_of_source(content), source_stat),
    )


def write_all_mutants_to_file(*, out: TextIOBase, source: str, filename: Path) -> MutatedFile:
    mutated_file = mutate_file_contents(
        str(filename),
        source,
        get_covered_lines_for_file(str(filename), state()._covered_lines),
        get_excluded_lines_for_file(str(filename), state()._excluded_lines),
    )
    out.write(mutated_file.code)

    return mutated_file


PYTEST_EXIT_NO_TESTS_COLLECTED = 5


def run_forced_fail_test(runner: MutantRunner) -> None:
    set_mutant_under_test("fail")
    with CatchOutput(spinner_title="Running forced fail test") as catcher:
        try:
            exit_code = runner.run_forced_fail()
            if exit_code == 0:
                catcher.dump_output()
                print("FAILED: Unable to force test failures")
                raise SystemExit(1)
            if exit_code in (PYTEST_EXIT_INTERNAL_ERROR, PYTEST_EXIT_NO_TESTS_COLLECTED):
                # No test could run, so the control proves nothing. Exit codes 1 (tests failed) and
                # 2 (interrupted) are accepted: with the forced fail enabled, a test module that calls
                # mutated code while it is imported fails collection, which pytest reports as code 2.
                catcher.dump_output()
                print(f"FAILED: Forced fail test could not run the tests (exit code {exit_code})")
                raise SystemExit(1)
        except MutmutProgrammaticFailException:
            pass
    set_mutant_under_test("")
    print("    done")


class CatchOutput:
    def __init__(
        self,
        callback: Callable[[str], None] = lambda s: None,
        spinner_title: str | None = None,
    ) -> None:
        self.strings: list[str] = []
        self.spinner_title = spinner_title or ""
        if config().debug:
            self.spinner_title += "\n"

        class StdOutRedirect(TextIOBase):
            def __init__(self, catcher: CatchOutput) -> None:
                self.catcher = catcher

            def write(self, s: str) -> int:
                callback(s)
                if spinner_title:
                    print_status(spinner_title)
                self.catcher.strings.append(s)
                return len(s)

        self.redirect = StdOutRedirect(self)

    # noinspection PyMethodMayBeStatic
    def stop(self) -> None:
        sys.stdout = sys.__stdout__
        sys.stderr = sys.__stderr__

    def start(self) -> None:
        if self.spinner_title:
            print_status(self.spinner_title)
        sys.stdout = self.redirect
        sys.stderr = self.redirect
        if config().debug:
            self.stop()

    def dump_output(self) -> None:
        self.stop()
        print()
        for line in self.strings:
            print(line, end="")

    def __enter__(self) -> CatchOutput:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.stop()
        if self.spinner_title:
            print()


@click.group()
@click.version_option()
def cli() -> None:
    pass


def _print_incomplete_packages_message() -> None:
    message = incomplete_packages_message()
    if message:
        print()
        print(message)


def run_stats_collection(runner: MutantRunner, tests: Iterable[str] | None = None) -> None:
    if tests is None:
        tests = []  # Meaning all...

    set_mutant_under_test("stats")
    os.environ["PY_IGNORE_IMPORTMISMATCH"] = "1"
    set_dependency_tracking_depth(config().dependency_tracking_depth)
    start_cpu_time = process_time()

    with CatchOutput(spinner_title="Running stats") as output_catcher:
        collect_stats_exit_code = runner.collect_stats(tests)
        if collect_stats_exit_code != 0:
            output_catcher.dump_output()
            print(f"failed to collect stats. runner returned {collect_stats_exit_code}")
            _print_incomplete_packages_message()
            exit(1)
        copied_function_keys = _copied_function_keys()
        num_associated_tests = sum(
            len(tests)
            for function, tests in state().tests_by_mangled_function_name.items()
            if function not in copied_function_keys
        )
        if num_associated_tests == 0 and not (config().test_import_time_mutants and find_import_time_functions()):
            output_catcher.dump_output()
            print(
                "Stopping early, because we could not find any test case for any mutant. It seems that the selected tests do not cover any code that we mutated."
            )
            if not config().debug:
                print("You can set debug=true to see the executed test names in the output above.")
            else:
                print("In the last pytest run above, you can see which tests we executed.")
            print("You can use mutmut browse to check which parts of the source code we mutated.")
            print(
                "If some of the mutated code should be covered by the executed tests, consider opening an issue (with a MRE if possible)."
            )
            _print_incomplete_packages_message()
            exit(1)

    print("    done")
    if state().copied_functions_not_tracked:
        print("    Warning: a profiler was active during the stats run, so mutmut could not record which tests call")
        print("    functions outside only_mutate. Mutants are not tested again when such a function changes.")
    if not tests:  # again, meaning all
        state().stats_time = process_time() - start_cpu_time

    if not collected_test_names():
        print("failed to collect stats, no active tests found")
        exit(1)

    set_line_source_hashes(get_function_sources_by_key(walk_mutatable_files()))
    save_stats()


def _copied_function_keys() -> set[str]:
    """The stats keys for source files copied because ``only_mutate`` excludes them."""
    copied_modules = _copied_modules()
    return {key for key in state().tests_by_mangled_function_name if get_module_from_key(key) in copied_modules}


def _copied_modules() -> set[str]:
    cfg = config()
    if not cfg.only_mutate:
        return set()
    return {
        get_mutant_name(path, "").removesuffix(".")
        for path in walk_source_files()
        if not cfg._should_include_for_mutation(path)
    }


def _new_functions_without_tests() -> set[str]:
    """Functions that are mutated for the first time and that no test is known to call.

    The stats only have the tests of functions that were mutated when the stats were collected. A
    function can be mutated later without being new, e.g. after a change of ``do_not_mutate`` or
    ``source_paths``, without its pragma, or with an edit that gives it its first mutant. Tests that
    did not change can call it, and only a stats run of all tests finds them.
    """
    old_hashes = state().old_function_hashes
    if not old_hashes:
        return set()
    tests_by_function = state().tests_by_mangled_function_name
    new = {f for f in state().current_function_hashes if f not in old_hashes and not tests_by_function.get(f)}
    if not new:
        return set()
    copied_modules = _copied_modules()
    return {f for f in new if get_module_from_key(f) not in copied_modules}


def _cleanup_stale_stats() -> None:
    valid_modules = {get_module_from_key(key) for key in state().current_function_hashes}

    def _is_valid_key(key: str) -> bool:
        return get_module_from_key(key) in valid_modules

    stale_keys = [k for k in state().tests_by_mangled_function_name if not _is_valid_key(k)]
    for k in stale_keys:
        del state().tests_by_mangled_function_name[k]
    forget_line_data_of_modules(valid_modules)

    stale_dep_keys = [k for k in state().function_dependencies if not _is_valid_key(k)]
    for k in stale_dep_keys:
        del state().function_dependencies[k]

    for _, callers in state().function_dependencies.items():
        callers -= {c for c in callers if not _is_valid_key(c)}


def _invalidate_stale_dependency_edges() -> set[str]:
    old_hashes = state().old_function_hashes
    new_hashes = state().current_function_hashes

    if not old_hashes:
        return set()

    all_functions = old_hashes.keys() | new_hashes.keys()
    changed_functions = {f for f in all_functions if old_hashes.get(f) != new_hashes.get(f)}

    if not changed_functions:
        return set()

    for callers in state().function_dependencies.values():
        callers -= changed_functions

    deleted_functions = old_hashes.keys() - new_hashes.keys()
    for f in deleted_functions:
        state().function_dependencies.pop(f, None)

    return changed_functions


# Dependency / build files whose changes the per-function source hashes cannot see.
# Globs are resolved against the project root; missing files are skipped. Users can
# extend this via the ``cache_invalidation_files`` config.
_DEFAULT_WATCHED_FILES = (
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "requirements*.txt",
    "poetry.lock",
    "uv.lock",
    "Pipfile",
    "Pipfile.lock",
)

# Files that practically never affect test behavior. Git change detection otherwise
# surfaces every non-.py file in the repo, so these are dropped to cut the noise.
# Users extend this via the ``cache_invalidation_exclude`` config; anything they
# explicitly register in ``cache_invalidation_files`` is never excluded. Patterns are
# matched with fnmatch (``*`` spans path separators).
_DEFAULT_INVALIDATION_EXCLUDE = (
    "*.md",
    "*.rst",
    "LICENSE*",
    "COPYING*",
    "NOTICE*",
    "AUTHORS*",
    "CHANGELOG*",
    "CHANGES*",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    ".pre-commit-config.yaml",
    "docs/*",
    "doc/*",
)


def _matches_glob(path: str, pattern: str) -> bool:
    """Match ``path`` against ``pattern``; ``**/`` may match zero directories."""
    if fnmatch.fnmatch(path, pattern):
        return True
    if "**/" not in pattern:
        return False
    variants = {pattern}
    while True:
        expanded = {variant.replace("**/", "", 1) for variant in variants if "**/" in variant}
        if not expanded or expanded <= variants:
            break
        variants |= expanded
    return any(fnmatch.fnmatch(path, variant) for variant in variants)


def _hash_files(paths: Iterable[str]) -> dict[str, str]:
    """Content hash each existing path; missing files are simply omitted."""
    hashes: dict[str, str] = {}
    for p in paths:
        path = Path(p)
        if path.is_file():
            hashes[p] = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return hashes


def compute_watched_file_hashes() -> dict[str, str]:
    """Map watched-file path -> content hash for the default set plus user globs."""
    patterns = list(_DEFAULT_WATCHED_FILES) + list(config().cache_invalidation_files)
    paths = [path.as_posix() for pattern in patterns for path in sorted(Path(".").glob(pattern))]
    return _hash_files(paths)


def _test_file_of(test_name: str) -> str:
    # "tests/test_x.py::TestA::test_b[1]" -> "tests/test_x.py"
    return test_name.split("::", 1)[0]


def _is_conftest(path: str) -> bool:
    return Path(path).name == "conftest.py"


def compute_test_file_hashes(test_names: Iterable[str]) -> dict[str, str]:
    """Hash the files these tests live in, plus any conftest.py above them."""
    files = {_test_file_of(name) for name in test_names}
    conftests = {
        (parent / "conftest.py").as_posix()
        for f in files
        for parent in Path(f).parents
        if (parent / "conftest.py").is_file()
    }
    return _hash_files(sorted(files | conftests))


def _changed_test_files() -> set[str]:
    """Test files (and conftest.py files) that were changed, added or deleted since the last run."""
    old = state().old_test_file_hashes
    if not old:
        return set()
    new = _hash_files(old.keys())
    new.update(compute_test_file_hashes(collected_test_names()))
    return {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}


def _forget_tests_in_changed_files() -> set[str]:
    """Forget the stats of tests in changed files so they get collected again as new tests.

    Returns the functions those tests used to cover. conftest.py changes are left to
    on_dependency_change since they can affect any test.
    """
    changed_files = {p for p in _changed_test_files() if not _is_conftest(p)}
    if not changed_files:
        return set()

    tests_by_function = state().tests_by_mangled_function_name
    known_tests = collected_test_names().union(*tests_by_function.values())
    stale_tests = {t for t in known_tests if _test_file_of(t) in changed_files}
    covered = {f for f, tests in tests_by_function.items() if tests & stale_tests}
    for f in covered:
        tests_by_function[f] -= stale_tests
    for t in stale_tests:
        state().duration_by_test.pop(t, None)
    forget_line_data_of_tests(stale_tests)

    print(f"    {len(changed_files)} test file(s) changed since the last run: {', '.join(sorted(changed_files))}")
    return covered


def _reset_results_for_test_changes(edited_functions: set[str], recollected_tests: set[str]) -> None:
    """Reset verdicts that new or edited tests may have changed.

    Functions an edited test used to cover get all their verdicts reset (a weaker test
    can turn a kill into a survivor). Functions that new/edited tests now cover only get
    survived and "no tests" reset, since extra coverage can't un-kill a mutant.
    """
    newly_covered = {
        f for f, tests in state().tests_by_mangled_function_name.items() if tests & recollected_tests
    } - edited_functions
    # The run of the whole suite is not tied to the tests that cover a function, so for its results any test
    # file counts. Not asked of recollected_tests, which also holds tests that are collected again only because
    # a function changed.
    test_files_changed = any(not _is_conftest(p) for p in _changed_test_files())
    recheck = config().confirm_survivors and test_files_changed
    recheck_functions = (
        state().import_time_functions if config().test_import_time_mutants and test_files_changed else set()
    )
    if not edited_functions and not newly_covered and not test_files_changed:
        return

    def should_reset(key: str, exit_code: int) -> bool:
        function = mangled_name_from_mutant_name(key)
        if function in edited_functions:
            return True
        if test_files_changed and exit_code == KILLED_BY_WHOLE_SUITE_EXIT_CODE:
            return True
        status = status_by_exit_code[exit_code]
        # The run of the whole suite can also end in a timeout or a crash, which any test may be behind
        if recheck and status not in ("killed", "no tests", "caught by type check"):
            return True
        if function in recheck_functions and status not in ("killed", "caught by type check"):
            return True
        return function in newly_covered and status in ("survived", "no tests")

    count = _reset_mutant_results(should_reset)
    if count:
        print(f"    Re-testing {count} mutant(s) affected by the test changes")


def _update_import_time_functions() -> float:
    """Find the functions that run at import, and reset the results of those that did not in the last run, or no longer do.

    With ``test_import_time_mutants`` off there are none. So turning it on or off resets the results that it changes.

    Returns how many seconds a new process needs to collect the tests.
    """
    old = state().import_time_functions
    new: set[str] = set()
    collection_seconds = 0.0
    if config().test_import_time_mutants:
        start = datetime.now()
        with CatchOutput(spinner_title="Finding functions that run at import") as output_catcher:
            try:
                new = find_import_time_functions()
            except CollectTestsFailedException:
                output_catcher.dump_output()
                print("Failed to collect the tests in a new process, which test_import_time_mutants needs")
                exit(1)
        collection_seconds = (datetime.now() - start).total_seconds()

    if new == old:
        return collection_seconds

    def should_reset(key: str, exit_code: int) -> bool:
        function = mangled_name_from_mutant_name(key)
        status = status_by_exit_code[exit_code]
        if function in new - old:
            return status in ("survived", "no tests")
        if function in old - new:
            return exit_code == KILLED_BY_WHOLE_SUITE_EXIT_CODE or status not in ("killed", "caught by type check")
        return False

    count = _reset_mutant_results(should_reset)
    if count:
        print(f"    Re-testing {count} mutant(s) of functions that started or stopped being tested at import")
    state().import_time_functions = new
    save_stats()
    return collection_seconds


def _reset_results_for_function_changes() -> None:
    """Reset verdicts that changed functions may have changed through the tests they share.

    A mutant's verdict is decided by the tests that cover its function. A test that also
    reaches a changed or deleted function can now behave differently, whether that
    function is a callee of the mutated one or only feeds the test's assertion, so every
    mutant covered by such a test is re-tested. The changed functions' own mutants are
    already reset when their file is mutated again.

    Such a test can also reach other functions than before: a changed function may now call
    one it did not call, perhaps one that is new and has no tests on record at all. So the
    stats of these tests are forgotten, and they are collected again as new tests.
    """
    old_hashes = state().old_function_hashes
    if not old_hashes:
        return
    new_hashes = state().current_function_hashes
    changed = {f for f in old_hashes.keys() | new_hashes.keys() if old_hashes.get(f) != new_hashes.get(f)}
    tests_by_function = state().tests_by_mangled_function_name
    affected_tests = set().union(*(tests_by_function.get(f, set()) for f in changed))
    if not affected_tests:
        return
    affected_functions = {f for f, tests in tests_by_function.items() if tests & affected_tests}

    count = _reset_mutant_results(lambda key, exit_code: mangled_name_from_mutant_name(key) in affected_functions)
    if count:
        print(f"    Re-testing {count} mutant(s) whose tests reach changed functions")

    for function in affected_functions:
        tests_by_function[function] -= affected_tests
    for test in affected_tests:
        state().duration_by_test.pop(test, None)
    forget_line_data_of_tests(affected_tests)


def _refresh_test_file_baseline(*, full_run: bool) -> None:
    """Save test file hashes for the next run.

    conftest.py hashes are only updated on a full run, same as the watched files, so the
    warning keeps showing until the cache is rebuilt.
    """
    new = compute_test_file_hashes(collected_test_names())
    old = state().old_test_file_hashes
    if not full_run and old:
        new = {p: h for p, h in new.items() if not _is_conftest(p)}
        new.update({p: h for p, h in old.items() if _is_conftest(p)})
    state().test_file_hashes = new


def _run_git(args: list[str]) -> str | None:
    """Run a git command at the project root. Returns stdout, or None on any failure
    (git not installed, not a repo, unknown ref, ...). Git is a soft dependency: this
    never raises so callers can silently fall back to content hashing.
    """
    try:
        result = subprocess.run(["git", *args], capture_output=True, check=False, encoding="utf-8")
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def git_head() -> str | None:
    """The current HEAD commit, or None when git / a repo / a commit is unavailable."""
    out = _run_git(["rev-parse", "HEAD"])
    return out.strip() if out else None


def git_changed_non_py_files(since_ref: str) -> set[str] | None:
    """Non-.py files changed since ``since_ref`` (tracked diffs against the working tree,
    including uncommitted edits, plus new untracked files). ``.py`` files are excluded
    because the per-function hashes already track them. Returns None if git cannot answer.
    """
    diff = _run_git(["diff", "--name-only", since_ref, "--"])
    if diff is None:
        return None
    # Unlike ls-files, git diff prints paths relative to the root of the repository. Make them
    # relative to the project as well, so that the patterns in the config match them.
    project = (_run_git(["rev-parse", "--show-prefix"]) or "").rstrip("\n")
    changed = {posixpath.relpath(line, project) for line in diff.splitlines() if line}
    untracked = _run_git(["ls-files", "--others", "--exclude-standard"]) or ""
    files = changed | {line for line in untracked.splitlines() if line}
    return {f for f in files if not f.endswith(".py")}


def git_tracked_non_py_files() -> set[str] | None:
    """Every non-.py file git knows about (tracked + untracked-not-ignored), or None if
    git cannot answer. Recorded on a full run so a later git-less run can still detect
    changes to these files by re-hashing them.
    """
    out = _run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    if out is None:
        return None
    return {line for line in out.splitlines() if line and not line.endswith(".py")}


def _changed_hashed_files(restrict_to: list[str] | None = None) -> set[str]:
    """Baseline files whose content changed, by re-hashing them now.

    Re-hashes every path in the stored baseline (which, after a full run with git, is
    the comprehensive set of non-.py files) plus any newly-appearing curated/user-glob
    files. This is how a git-less run still detects changes to files git discovered.
    ``restrict_to`` limits the result to paths matching those glob patterns.
    """
    old = state().old_watched_file_hashes
    if not old:
        return set()
    new = _hash_files(old.keys())
    new.update(compute_watched_file_hashes())  # pick up newly-added curated/user files
    changed = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    if restrict_to is not None:
        changed = {p for p in changed if any(_matches_glob(p, pat) for pat in restrict_to)}
    return changed


def _is_in_mutants_dir(path: str, mutants_dir: Path) -> bool:
    cwd = Path.cwd().resolve()
    resolved_mutants = (cwd / mutants_dir).resolve()
    if not resolved_mutants.is_relative_to(cwd):
        return False
    rel_mutants = resolved_mutants.relative_to(cwd).as_posix()
    rel_path = Path(path).as_posix()
    return rel_path == rel_mutants or rel_path.startswith(f"{rel_mutants}/")


def _is_excluded(path: str, config: Config) -> bool:
    """Whether ``path`` should be dropped from change reporting as noise.

    Generated files under ``mutants_dir`` are always excluded. Files explicitly
    registered in ``cache_invalidation_files`` are otherwise never excluded.
    """
    if _is_in_mutants_dir(path, config.mutants_dir):
        return True
    if any(_matches_glob(path, pat) for pat in config.cache_invalidation_files):
        return False
    patterns = list(_DEFAULT_INVALIDATION_EXCLUDE) + list(config.cache_invalidation_exclude)
    return any(_matches_glob(path, pat) for pat in patterns)


def _changed_dependency_files() -> set[str]:
    """Files changed since the last full run that the per-function hashes cannot track.

    Prefers git (catches every non-.py file in the repo and respects .gitignore) and
    falls back to hashing a curated set of build/dependency files when git is
    unavailable. Silent on the first run (no baseline to compare against). Noisy files
    (see ``_DEFAULT_INVALIDATION_EXCLUDE`` and ``cache_invalidation_exclude``) are dropped.
    """
    cfg = config()
    old_commit = state().old_git_commit
    if cfg.use_git_change_detection and old_commit is not None:
        git_changed = git_changed_non_py_files(old_commit)
        if git_changed is not None:
            # also catch explicitly-registered files that git ignores
            changed = git_changed | _changed_hashed_files(restrict_to=cfg.cache_invalidation_files)
        else:
            changed = _changed_hashed_files()
    else:
        changed = _changed_hashed_files()
    # conftest.py can affect every test, so treat it like a dependency file
    changed |= {p for p in _changed_test_files() if _is_conftest(p)}
    return {p for p in changed if not _is_excluded(p, cfg)}


def _compute_baseline_file_hashes() -> dict[str, str]:
    """The set of non-.py files to track, hashed. Always includes the curated/user-glob
    files; when git is available it also records every tracked non-.py file (minus noise)
    so a later git-less run can still detect changes to them.
    """
    cfg = config()
    hashes = compute_watched_file_hashes()
    if cfg.use_git_change_detection:
        tracked = git_tracked_non_py_files()
        if tracked is not None:
            hashes.update(_hash_files(sorted(p for p in tracked if not _is_excluded(p, cfg))))
    return hashes


def _refresh_change_detection_baseline() -> None:
    """Snapshot the current git commit and tracked-file hashes as the new baseline.

    Only called on a full run; cached runs keep the previous baseline so a ``warn``
    keeps firing until the cache is actually rebuilt.
    """
    state().git_commit = git_head()
    state().watched_file_hashes = _compute_baseline_file_hashes()


def _reset_mutant_results(should_reset: Callable[[str, int], bool]) -> int:
    """Reset cached verdicts to ``None`` (forcing a re-test) where ``should_reset`` holds.

    ``should_reset`` only sees already-decided mutants (``exit_code`` is not ``None``).
    """
    count = 0
    for path in walk_mutatable_files():
        meta_path = get_mutants_dir() / (str(path) + ".meta")
        if not meta_path.exists():
            continue
        m = SourceFileMutationData(path=path)
        m.load()
        dirty = False
        for key, exit_code in list(m.exit_code_by_key.items()):
            if exit_code is not None and should_reset(key, exit_code):
                m.exit_code_by_key[key] = None
                dirty = True
                count += 1
        if dirty:
            m.save()
    return count


def _report_watched_file_changes() -> bool:
    """Surface non-Python files (and conftest.py) that changed since the last full run.

    Returns True only when the configured policy is ``rerun`` and something changed,
    asking the caller to reset all results. Silent when there is no baseline yet.
    """
    changed = _changed_dependency_files()
    if not changed:
        return False

    policy = config().on_dependency_change
    if policy == "ignore":
        return False
    listed = sorted(changed)
    if policy == "rerun":
        print(f"    {len(listed)} dependency file(s) changed; rerunning all mutants: {', '.join(listed)}")
        return True
    if policy == "confirm":
        # Reset the results as ``rerun`` does, but keep the stats. A kill on those
        # stats is real; a mutant that is not killed is tested again after the
        # stats are collected again. See #755.
        print(f"    {len(listed)} dependency file(s) changed; testing on the kept stats: {', '.join(listed)}")
        return True
    # default: warn but keep the cache
    print(f"    Warning: {len(listed)} dependency file(s) changed since the last full run: {', '.join(listed)}")
    print("    These cannot be tracked for behavioral changes.")
    print(
        f'    If the changes affect your tests, delete the {get_mutants_dir()}/ directory or set on_dependency_change = "rerun".'
    )
    return False


def _changed_config_groups(old_fingerprint: dict[str, str]) -> set[str]:
    """The groups of the config fingerprint that changed since `old_fingerprint` was saved.

    Empty without `old_fingerprint`: the first run and a cache from before the fingerprint have nothing to compare."""
    if not old_fingerprint:
        return set()
    new_fingerprint = config().config_fingerprint()
    return {group for group in new_fingerprint if old_fingerprint.get(group) != new_fingerprint[group]}


def _mutant_filters_changed() -> bool:
    """Whether the config that filters mutants changed since the last run, so the same source gives other mutants."""
    return "mutant_generation" in _changed_config_groups(load_config_fingerprint())


def _apply_config_change_invalidation(mutants_caught_by_type_checker: dict[str, object]) -> bool:
    """Reset only the cached verdicts a config / dependency change could have invalidated.

    Returns True if a full stats recollection is required (a global pytest config change
    or an opt-in dependency rerun), in which case all results have already been reset.
    """
    changed_groups = _changed_config_groups(state().old_config_fingerprint)

    dependency_rerun = _report_watched_file_changes()

    # ``confirm`` resets the results too, then tests on the kept stats. The stats
    # are collected again only if a mutant of this run is not killed.
    if dependency_rerun and config().on_dependency_change == "confirm":
        _reset_mutant_results(lambda key, exit_code: True)
        return False

    # Global groups change how *every* test runs / which tests map to a function, so no
    # subset of results is safe to keep -> full reset and full stats recollection.
    if changed_groups & {"test_execution", "test_selection"} or dependency_rerun:
        _reset_mutant_results(lambda key, exit_code: True)
        # With on_dependency_change = "rerun", mutmut has already said that it re-tests all mutants.
        if not dependency_rerun:
            print("    Re-testing all mutants because the mutmut config changed")
        state().duration_by_test.clear()
        state().tests_by_mangled_function_name.clear()
        state().function_dependencies.clear()
        state().lines_by_function_and_test.clear()
        state().line_source_hash_by_function.clear()
        return True

    reset = 0

    # A cached survivor ran only the tests selected for it.
    if "confirm_survivors" in changed_groups and config().confirm_survivors:
        reset += _reset_mutant_results(lambda key, exit_code: status_by_exit_code[exit_code] == "survived")

    # Filtering can shift the numeric IDs of every later mutant in a function.
    if "mutant_generation" in changed_groups:
        reset += _reset_mutant_results(lambda key, exit_code: True)

    # Timeout config only reclassifies timeouts; keep every other verdict.
    if "timeout" in changed_groups:
        reset += _reset_mutant_results(lambda key, exit_code: status_by_exit_code[exit_code] == "timeout")

    # The type-check pre-filter runs fresh every run; only verdicts whose type-check
    # status flips are stale -> reset the symmetric difference of old (==37) and new.
    if "type_check" in changed_groups:
        caught = set(mutants_caught_by_type_checker)
        reset += _reset_mutant_results(lambda key, exit_code: (exit_code == 37) != (key in caught))

    if reset:
        print(f"    Re-testing {reset} mutant(s) because the mutmut config changed")

    return False


def collect_or_load_stats(
    runner: MutantRunner,
    *,
    mutants_caught_by_type_checker: dict[str, Any] | None = None,
    apply_config_invalidation: bool = False,
    invalidate_stale_callers: bool = True,
) -> None:
    did_load = load_stats()

    # Only `run` generates mutants, so only `run` knows the hashes of the functions on
    # disk. For a command that just reads the cache the stored hashes are still the truth:
    # without this, every function looks like it belongs to a module that no longer exists
    # and `_cleanup_stale_stats` deletes the whole test-to-function map, which `save_stats`
    # below then persists.
    if not state().current_function_hashes:
        state().current_function_hashes = dict(state().old_function_hashes)

    force_full = False
    if did_load and apply_config_invalidation:
        force_full = _apply_config_change_invalidation(mutants_caught_by_type_checker or {})

    full_run = not did_load or force_full
    if full_run:
        # A full run rebuilds the cache, so reset the change-detection baseline to "now".
        _refresh_change_detection_baseline()
        # Run full stats
        run_stats_collection(runner)
    else:
        # before the cleanup, which forgets the tests of deleted modules' functions
        _reset_results_for_function_changes()
        _cleanup_stale_stats()
        if state().lines_by_function_and_test:
            drop_stale_line_data(get_function_sources_by_key(walk_mutatable_files()))
        if config().track_dependencies and invalidate_stale_callers:
            _invalidate_stale_dependency_edges()
        # until their tests are found, so that the next run looks again if this one is stopped
        state().functions_without_stats = _new_functions_without_tests()
        save_stats()

        # tests in edited files are forgotten here so they get picked up as new tests below
        edited_functions = _forget_tests_in_changed_files()

        # Run incremental stats
        with CatchOutput(spinner_title="Listing all tests") as output_catcher:
            set_mutant_under_test("list_all_tests")
            try:
                all_tests_result = runner.list_all_tests()
            except CollectTestsFailedException:
                output_catcher.dump_output()
                print("Failed to collect list of tests")
                exit(1)

        all_tests_result.clear_out_obsolete_test_names()

        new_tests = all_tests_result.new_tests()

        if new_tests:
            print(f"Found {len(new_tests)} new or changed tests, rerunning stats collection")
            run_stats_collection(runner, tests=new_tests)

        _reset_results_for_test_changes(edited_functions, new_tests)

        if new_functions := _new_functions_without_tests():
            print(
                f"Found {len(new_functions)} newly mutated function(s) without known tests, rerunning stats collection"
            )
            run_stats_collection(runner)
        state().functions_without_stats = set()

    _refresh_test_file_baseline(full_run=full_run)
    save_stats()


def save_cicd_stats(source_file_mutation_data_by_path: dict[str, SourceFileMutationData]) -> None:
    s = calculate_summary_stats(source_file_mutation_data_by_path)
    with open(get_mutants_dir() / "mutmut-cicd-stats.json", "w", encoding="utf-8") as f:
        json.dump(
            dict(
                killed=s.killed,
                survived=s.survived,
                total=s.total,
                no_tests=s.no_tests,
                skipped=s.skipped,
                suspicious=s.suspicious,
                timeout=s.timeout,
                check_was_interrupted_by_user=0,  # no longer a status, kept for programs that read this file
                segfault=s.segfault,
                pytest_error=s.pytest_error,
            ),
            f,
            indent=4,
        )


def mutation_score_to_hex_color(score: float) -> str:
    clamped_score = max(0.0, min(100.0, score))
    hue = (clamped_score / 100.0) * (120.0 / 360.0)
    red, green, blue = hls_to_rgb(hue, 0.5, 1.0)
    return f"#{round(red * 255):02x}{round(green * 255):02x}{round(blue * 255):02x}"


# exports CI/CD stats to block pull requests from merging if mutation score is too low, or used in other ways in CI/CD pipelines
@cli.command()
def export_cicd_stats() -> None:

    source_file_mutation_data_by_path: dict[str, SourceFileMutationData] = {}

    for path in walk_mutatable_files():
        meta_path = get_mutants_dir() / (str(path) + ".meta")
        if not meta_path.exists():
            continue

        m = SourceFileMutationData(path=path)
        m.load()
        if not m.exit_code_by_key:
            continue

        source_file_mutation_data_by_path[str(path)] = m

    if not source_file_mutation_data_by_path:
        print('No previous mutation data found. Run "mutmut run" first.')
        return

    save_cicd_stats(source_file_mutation_data_by_path)
    print(f"Saved CI/CD stats to {get_mutants_dir() / 'mutmut-cicd-stats.json'}")


# Characters that XML 1.0 does not allow, which source code in a diff can hold, e.g. a form feed.
_ILLEGAL_XML_CHARACTERS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def create_junitxml_report(*, suspicious_policy: str, untested_policy: str) -> str:
    """The results of the last run as JUnit XML, with one test case per mutant.

    A survived mutant is a failure, and a timeout, a segfault or a pytest error is an
    error; both carry the diff of the mutant. The policies say what a suspicious mutant and a
    mutant without a result are: "ignore" (a passed test case), "skipped", "error" or "failure".
    """
    from xml.etree import ElementTree

    def clean(text: str) -> str:
        return _ILLEGAL_XML_CHARACTERS.sub("", text)

    suite = ElementTree.Element("testsuite", name="mutmut")
    counts = {"failure": 0, "error": 0, "skipped": 0}
    test_count = 0
    total_time = 0.0
    for path in walk_mutatable_files():
        mutation_data = SourceFileMutationData(path=path)
        mutation_data.load()

        outcome_by_mutant: dict[str, tuple[str, str]] = {}
        for mutant_name, exit_code in mutation_data.exit_code_by_key.items():
            status = status_by_exit_code[exit_code]
            if status == "survived":
                outcome = "failure"
            elif status in ("timeout", "segfault", "pytest error"):
                outcome = "error"
            elif status == "suspicious":
                outcome = suspicious_policy
            elif status in ("no tests", "not checked"):
                outcome = untested_policy
            elif status == "skipped":
                outcome = "skipped"
            else:
                outcome = "ignore"
            outcome_by_mutant[mutant_name] = (status, outcome)

        with_diff = [name for name, (_, outcome) in outcome_by_mutant.items() if outcome in ("failure", "error")]
        diff_by_mutant = get_diffs_for_mutants(with_diff, path) if with_diff else {}

        for mutant_name, (status, outcome) in outcome_by_mutant.items():
            test_case = ElementTree.SubElement(suite, "testcase", name=f"Mutant {mutant_name}", file=str(path))
            test_count += 1
            duration = mutation_data.durations_by_key.get(mutant_name)
            if duration is not None:
                test_case.set("time", f"{duration:.3f}")
                total_time += duration
            if outcome == "ignore":
                continue
            counts[outcome] += 1
            # the type of a failure or a skip says nothing more than its tag; an error has several causes
            result = ElementTree.SubElement(
                test_case, outcome, type=status if outcome == "error" else outcome, message=status
            )
            if mutant_name in diff_by_mutant:
                result.text = clean(str(diff_by_mutant[mutant_name]))

    totals = {
        "tests": str(test_count),
        "failures": str(counts["failure"]),
        "errors": str(counts["error"]),
        "disabled": "0",
        "time": f"{total_time:.3f}",
    }
    for name, value in totals.items():
        suite.set(name, value)
    suite.set("skipped", str(counts["skipped"]))
    root = ElementTree.Element("testsuites", totals)
    root.append(suite)
    ElementTree.indent(root)
    return '<?xml version="1.0"?>\n' + ElementTree.tostring(root, encoding="unicode")


@cli.command()
@click.option(
    "--suspicious-policy",
    type=click.Choice(["ignore", "skipped", "error", "failure"]),
    default="ignore",
    show_default=True,
)
@click.option(
    "--untested-policy",
    type=click.Choice(["ignore", "skipped", "error", "failure"]),
    default="ignore",
    show_default=True,
)
def junitxml(suspicious_policy: str, untested_policy: str) -> None:
    """Show the mutation results as a JUnit XML report."""
    print(
        create_junitxml_report(
            suspicious_policy=suspicious_policy,
            untested_policy=untested_policy,
        )
    )


@cli.command()
@click.option(
    "--input",
    "input_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to mutmut-cicd-stats.json (defaults to <mutants_dir>/mutmut-cicd-stats.json).",
)
@click.option("--output", required=True, type=click.Path(dir_okay=False, path_type=Path))
@click.option("--label", default="mutation", show_default=True)
def badge(input_path: Path | None, output: Path, label: str) -> None:
    if input_path is None:
        input_path = get_mutants_dir() / "mutmut-cicd-stats.json"
        if not input_path.is_file():
            raise click.ClickException(f"{input_path} does not exist")
    try:
        with input_path.open(encoding="utf-8") as f:
            stats = json.load(f)
    except JSONDecodeError as e:
        raise click.ClickException(f"{input_path} does not contain valid JSON") from e

    tested = int(stats.get("total", 0)) - int(stats.get("skipped", 0))
    score = 0.0 if tested <= 0 else ((int(stats.get("killed", 0)) + int(stats.get("timeout", 0))) / tested) * 100
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "schemaVersion": 1,
                "label": label,
                "message": f"{score:.1f}%",
                "color": mutation_score_to_hex_color(score),
            },
            f,
            indent=4,
        )
        f.write("\n")
    print(f"Saved mutation badge to {output}")


def collect_source_file_mutation_data(
    *, mutant_names: tuple[str, ...] | list[str]
) -> tuple[
    list[tuple[SourceFileMutationData, str, int | None]],
    dict[str, SourceFileMutationData],
]:
    source_file_mutation_data_by_path: dict[str, SourceFileMutationData] = {}

    for path in walk_mutatable_files():
        assert str(path) not in source_file_mutation_data_by_path
        m = SourceFileMutationData(path=path)
        m.load()
        source_file_mutation_data_by_path[str(path)] = m

    mutants = [
        (m, mutant_name, result)
        for path, m in source_file_mutation_data_by_path.items()
        for mutant_name, result in m.exit_code_by_key.items()
    ]

    if mutant_names:
        filtered_mutants = [
            (m, key, result)
            for m, key, result in mutants
            if key in mutant_names or any(fnmatch.fnmatch(key, mutant_name) for mutant_name in mutant_names)
        ]
        assert filtered_mutants, f"Filtered for specific mutants, but nothing matches\n\nFilter: {mutant_names}"
        mutants = filtered_mutants
    return mutants, source_file_mutation_data_by_path


def _check_test_to_mutant_associations(
    source_file_mutation_data_by_path: dict[str, SourceFileMutationData],
) -> None:
    """Detect when stats recorded trampoline hits but no recorded key matches any mutant key.

    The trampoline records ``orig.__module__ + '.' + orig.__name__`` while the
    per-mutant lookup uses the path-derived dotted name from ``get_mutant_name``.
    In a healthy project these are equal because the test suite imports the
    source via fully-qualified package paths and the source dir matches one of
    the conventions handled by ``setup_source_paths``. When they diverge (e.g.
    ``[tool.pytest.ini_options] pythonpath = ["pkg"]`` makes tests do
    ``import foo`` instead of ``from pkg.foo import ...``) every mutant is
    silently marked "No Tests" and the run reports 0.00 mutations/second.

    This check exits with an actionable message instead of producing the silent
    all-No-Tests outcome.
    """
    recorded = set(state().tests_by_mangled_function_name) - _copied_function_keys()
    if not recorded:
        # No hits at all - the existing zero-check in run_stats_collection
        # already covers this path; nothing to add here.
        return

    expected = {
        mangled_name_from_mutant_name(mutant_name)
        for m in source_file_mutation_data_by_path.values()
        for mutant_name in m.exit_code_by_key
    }
    if not expected or recorded & expected:
        return

    print(
        "Stopping early, because tests recorded trampoline hits but none match any mutant key. "
        "It looks like tests import the source under a different module path than mutmut sees from the file path."
    )
    print(f"Recorded keys (e.g.): {sorted(recorded)[:3]}")
    print(f"Expected keys (e.g.): {sorted(expected)[:3]}")
    print(
        "Common causes: a pythonpath setting in pytest config, conftest sys.path injection, "
        "or a source dir other than ./, src/, or source/."
    )
    print(
        "Fix: use fully-qualified package imports (e.g. from pkg.foo import ...) "
        "and rely on mutmut's default sys.path setup."
    )
    exit(1)


def get_tests_to_run_for_mutant(mutation_data: SourceFileMutationData, mutant_name: str) -> set[str]:
    """The tests that reach the mutant: those that call its function and, where lines were recorded, run its line."""
    return get_tests_for_mutant(mutant_name, mutation_data.path, mutation_data.source_span_by_key.get(mutant_name))


def estimated_worst_case_time(mutation_data: SourceFileMutationData, mutant_name: str) -> float:
    tests = get_tests_to_run_for_mutant(mutation_data, mutant_name)
    return sum(state().duration_by_test[t] for t in tests)


@cli.command()
@click.argument("mutant_names", required=False, nargs=-1)
def print_time_estimates(mutant_names: tuple[str, ...]) -> None:
    assert isinstance(mutant_names, (tuple, list)), mutant_names

    runner = get_mutant_runner()

    collect_or_load_stats(runner)

    mutants, source_file_mutation_data_by_path = collect_source_file_mutation_data(mutant_names=mutant_names)

    _check_test_to_mutant_associations(source_file_mutation_data_by_path)

    times_and_keys = [(estimated_worst_case_time(m, mutant_name), mutant_name) for m, mutant_name, result in mutants]

    for time, key in sorted(times_and_keys):
        if not time:
            print("<no tests>", key)
        else:
            print(f"{int(time * 1000)}ms", key)


@cli.command()
@click.argument("mutant_name", required=True, nargs=1)
def tests_for_mutant(mutant_name: str) -> None:
    if not load_stats():
        print("Failed to load stats. Please run mutmut first to collect stats.")
        exit(1)

    tests = tests_for_mutant_names([mutant_name])
    if not any(ch in mutant_name for ch in "*?["):
        # a single mutant gets only the tests that reach its line, as in `mutmut run`
        mutation_data = next(
            (m for path in walk_mutatable_files() if mutant_name in (m := _load_mutation_data(path)).exit_code_by_key),
            None,
        )
        if mutation_data is not None:
            tests = get_tests_to_run_for_mutant(mutation_data, mutant_name)
    for test in sorted(tests):
        print(test)


def _load_mutation_data(path: Path) -> SourceFileMutationData:
    mutation_data = SourceFileMutationData(path=path)
    mutation_data.load()
    return mutation_data


def _register_mutant_result(
    result: MutantResult,
    mutation_data_by_mutant_name: dict[str, SourceFileMutationData],
) -> None:
    """Record a completed mutant's exit code and duration onto its mutation data."""
    mutation_data = mutation_data_by_mutant_name[result.mutant_name]
    # Writing a key the meta file does not already know about would silently create a
    # phantom mutant instead of recording a verdict, so fail loudly on a name mismatch.
    assert result.mutant_name in mutation_data.exit_code_by_key, (
        f"{result.mutant_name} is not a known mutant of {mutation_data.path}"
    )
    mutation_data.exit_code_by_key[result.mutant_name] = result.exit_code
    mutation_data.durations_by_key[result.mutant_name] = result.duration
    first_failure = result.first_failing_test or take_first_failure(result.mutant_name)
    if first_failure and status_by_exit_code[result.exit_code] == "killed":
        mutation_data.first_failing_test_by_key[result.mutant_name] = first_failure
    else:
        mutation_data.first_failing_test_by_key.pop(result.mutant_name, None)
    mutation_data.save()


# Guard against "context has already been set" when mutmut.__main__ is
# re-executed (see GH-466).
if sys.platform == "win32":
    pass  # Windows only has the spawn start method, and spawned children import this module again.
elif get_start_method(allow_none=True) is None:
    set_start_method("fork")
elif "mutmut.__main__" not in sys.modules:
    warnings.warn(
        "mutmut.__main__ was re-executed because it was not cached in "
        "sys.modules. Use `mutmut run` instead of `python -m mutmut run` "
        "to avoid this.",
        stacklevel=1,
    )


@cli.command()
@click.option("--max-children", type=int)
@click.option(
    "--exit-code",
    is_flag=True,
    default=False,
    help="Make the exit code say what the run found: 2 if a mutant survived or has no tests, 4 if one timed out, "
    "8 if one is suspicious, 16 if one segfaulted, 32 if one made pytest itself fail, OR-ed together. "
    "1 means mutmut failed or was stopped.",
)
@click.argument("mutant_names", required=False, nargs=-1)
def run(mutant_names: tuple[str, ...] | list[str], *, max_children: int | None, exit_code: bool) -> None:
    assert isinstance(mutant_names, (tuple, list)), mutant_names
    code = _run(mutant_names, max_children)
    if exit_code:
        sys.exit(code)


@cli.command()
@click.option("--max-children", type=int)
@click.option(
    "--no-stats",
    is_flag=True,
    default=False,
    help="Only generate the mutants, without finding out which tests reach them.",
)
def prepare(*, max_children: int | None, no_stats: bool) -> None:
    """Do what `mutmut run` does before it tests the mutants, and stop there.

    That is generating the mutants and running the tests once without a mutant, to collect which tests reach which
    function. The next `mutmut run` uses both. `mutmut results --all true` lists the mutants."""
    if max_children is None:
        max_children = os.cpu_count() or 4
    _generate_mutants(max_children)
    if not no_stats:
        _type_check_and_collect_stats(max_children)
    mutants, source_file_mutation_data_by_path = collect_source_file_mutation_data(mutant_names=[])
    if not no_stats:
        _check_test_to_mutant_associations(source_file_mutation_data_by_path)
    not_checked = sum(result is None for _, _, result in mutants)
    print(f"{len(mutants)} mutants, {not_checked} of them not checked")


def _disable_macos_logging_in_forkserver_mode() -> None:
    """Keep native code in forked children, such as ``import pyarrow``, from crashing in the logging of macOS.

    ``_pin_macos_proxy_settings`` queries SystemConfiguration before mutmut forks. If a native library queries it
    again in a forked child, the child can segfault in ``_os_log_preferences_refresh``: the answers cached for urllib
    do not help there. Without logging it does not get that far. See #757.

    The variable has to stay set, as each forked child reads it again. That also turns off the macOS logging of
    programs that the tests start, so it is only set for ``forkserver``. With ``fork``, the tests have already run
    in this process before the first fork, and no crashes are known.
    """
    if sys.platform == "darwin" and config().process_isolation == ProcessIsolation.FORKSERVER:
        os.environ.setdefault("OS_ACTIVITY_MODE", "disable")


def _pin_macos_proxy_settings() -> None:
    """Query macOS system proxy settings once, before forking, and reuse the answers.

    On macOS, ``urllib.request.getproxies()`` and ``proxy_bypass()`` (used by requests,
    httpx, aiohttp, ...) query the SystemConfiguration framework through ``_scproxy``
    when no ``*_proxy`` environment variable is set. That framework is not fork-safe:
    calling it in a forked child aborts or segfaults the child, so every mutant reports
    as a segfault. Querying it here, in the unforked parent, and replacing urllib's
    lookups with the cached answers keeps children off that code path. Forked children
    inherit the patched module, and proxy and bypass results stay exactly the same.
    """
    if sys.platform != "darwin":
        return
    import urllib.request

    try:
        proxies = urllib.request._get_proxies()
        settings = urllib.request._get_proxy_settings()
    except Exception:
        return
    urllib.request._get_proxies = lambda: dict(proxies)
    urllib.request._get_proxy_settings = lambda: dict(settings)


def _stop_on_termination_signals() -> dict[int, Any]:
    """Make SIGTERM and SIGHUP stop the workers the way Ctrl-C does, returning the previous handlers.

    Workers lead their own process groups, so a signal sent to mutmut's group (by
    ``timeout``, a cancelled CI job or a closed terminal) no longer reaches them.
    Handlers someone already chose, such as nohup's SIG_IGN, are left alone.
    """
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)  # Windows has no SIGHUP.
        if sig is not None and signal.getsignal(sig) is signal.SIG_DFL:
            previous[sig] = signal.signal(sig, signal.default_int_handler)
    return previous


def _seconds_of_suite_in_new_process(estimated_seconds: float) -> float:
    """Run the whole suite in a new process without a mutant, and end mutmut if it fails: every mutant would look killed."""
    with CatchOutput(spinner_title="Running clean tests in a new process"):
        [check] = _run_in_new_processes(["no_mutant"], 1, estimated_seconds)
    killers_file(check.mutant_name).unlink(missing_ok=True)  # written with record_all_killers
    take_first_failure(check.mutant_name)
    if status_by_exit_code[check.exit_code] == "timeout":
        print("The whole test suite ran out of time in a new process without a mutant.")
        print("Raise timeout_multiplier or timeout_constant.")
        raise SystemExit(1)
    if check.exit_code != 0:
        print(f"The whole test suite fails in a new process without a mutant (exit code {check.exit_code}),")
        print("so test_import_time_mutants would count every mutant as killed.")
        print("Set debug = true to see which test failed.")
        raise SystemExit(1)
    print("    done")
    return max(estimated_seconds, check.duration)


def _run_in_new_processes(
    mutant_names: list[str], max_children: int, estimated_seconds: float
) -> Iterator[MutantResult]:
    """Run the whole suite on each mutant in a process that imports the project with the mutant active."""
    if not mutant_names:
        return
    # Whatever process_isolation is: a forked worker inherits modules that are already imported.
    runner = SpawnRunner(
        max_workers=min(max_children, len(mutant_names)), test_runner=PytestRunner(), debug=config().debug
    )
    runner.startup()
    try:
        for mutant_name in mutant_names:
            while not runner.has_capacity():
                yield runner.wait_for_result()
            take_first_failure(mutant_name)  # an interrupted run can leave one, which is not about this run
            runner.submit(mutant_name, None, 0, estimated_seconds)  # it has no CPU time limit
        runner.signal_work_complete()
        while runner.pending_count() > 0:
            yield runner.wait_for_result()
    except BaseException:
        runner.stop_all_workers()
        raise
    finally:
        runner.shutdown()


def _generate_mutants(max_children: int) -> None:
    """The first step of ``mutmut run`` and ``mutmut prepare``."""
    _disable_macos_logging_in_forkserver_mode()  # before the first use of the logging, in the next line
    _pin_macos_proxy_settings()
    set_mutant_under_test("mutant_generation")

    start = datetime.now()
    # Validate full config before creating the output directory.
    config()
    makedirs(get_mutants_dir(), exist_ok=True)
    with CatchOutput(spinner_title="Generating mutants"):
        reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
        copy_also_copy_files(reusable=reusable)
        setup_source_paths()
        store_lines_covered_by_tests()
        stats = create_mutants(max_children, reusable=reusable)

    time = datetime.now() - start
    print(
        f"    done in {round(time.total_seconds() * 1000)}ms ({stats.mutated} files mutated, {stats.ignored} ignored, {stats.unmodified} unmodified)",
    )


def _type_check_and_collect_stats(max_children: int) -> tuple[MutantRunner, dict[str, FailedTypeCheckMutant], float]:
    """The second step of ``mutmut run`` and ``mutmut prepare``, up to where the first test runs against a mutant.

    Returns the runner, the mutants that the type checker rejects, and the seconds that collecting the tests in a new
    process took, which only ``test_import_time_mutants`` does."""
    mutants_caught_by_type_checker: dict[str, FailedTypeCheckMutant] = {}
    if config().type_check_command:
        with CatchOutput(spinner_title="Filtering mutations with type checker"):
            mutants_caught_by_type_checker = filter_mutants_with_type_checker()

    # TODO: config/option for the test runner (e.g. HammettRunner)
    runner: MutantRunner = get_mutant_runner(max_children)

    # TODO: run these steps only if we have mutants to test

    collect_or_load_stats(
        runner,
        mutants_caught_by_type_checker=mutants_caught_by_type_checker,
        apply_config_invalidation=True,
    )

    return runner, mutants_caught_by_type_checker, _update_import_time_functions()


# separate function, so we can call it directly from the tests
def _run(mutant_names: tuple[str, ...] | list[str], max_children: int | None) -> int:
    """Run mutation testing, and return the exit code of ``mutmut run --exit-code``."""
    # TODO: run no-ops once in a while to detect if we get false negatives
    # TODO: we should be able to get information on which tests killed mutants, which means we can get a list of tests and how many mutants each test kills. Those that kill zero mutants are redundant!
    if max_children is None:
        max_children = os.cpu_count() or 4

    _generate_mutants(max_children)
    runner, mutants_caught_by_type_checker, collection_seconds = _type_check_and_collect_stats(max_children)

    mutants, source_file_mutation_data_by_path = collect_source_file_mutation_data(mutant_names=mutant_names)

    _check_test_to_mutant_associations(source_file_mutation_data_by_path)

    set_mutant_under_test("")
    clean_run_seconds = 0.0
    # The clean run and the forced fail test only gate the mutants tested below. When no
    # mutant will run a test, there is nothing to gate: a re-run with nothing changed skips both.
    runs_tests = bool(mutant_names) or _any_mutant_to_test(mutants, mutants_caught_by_type_checker)
    if runs_tests:
        with CatchOutput(spinner_title="Running clean tests") as output_catcher:
            # With confirm_survivors a survivor runs the whole suite, so the whole suite has to pass without a mutant
            tests = set() if config().confirm_survivors else tests_for_mutant_names(mutant_names)

            clean_run_start = datetime.now()
            clean_test_exit_code = runner.run_clean_tests(tests=tests)
            clean_run_seconds = (datetime.now() - clean_run_start).total_seconds()
            if clean_test_exit_code != 0:
                output_catcher.dump_output()
                print("Failed to run clean test")
                exit(1)
        print("    done")

        # this can't be the first thing, because it can fail deep inside pytest/django setup and then everything is destroyed
        run_forced_fail_test(runner)

    # Maps each submitted mutant to its mutation data, for result registration.
    mutation_data_by_mutant_name: dict[str, SourceFileMutationData] = {}
    count_tried = 0
    # With confirm_survivors, the mutants that did not get every test: surviving does not settle them yet
    unconfirmed: set[str] = set()
    # The mutants of those that are now running the whole suite
    confirming: set[str] = set()
    all_tests = collected_test_names()
    # The durations of the tests leave out setup and collection, which the clean run includes
    whole_suite_seconds = max(sum(state().duration_by_test.values()), clean_run_seconds)

    import_time_functions = state().import_time_functions if config().test_import_time_mutants else set()
    # The mutants that still need the whole suite in a new process, which imports the project with the mutant active
    import_time_mutants: list[str] = []

    def runs_at_import(mutant_name: str) -> bool:
        return (
            mangled_name_from_mutant_name(mutant_name) in import_time_functions
            and mutant_name not in mutants_caught_by_type_checker
        )

    def submit(mutant_name: str, tests: list[str] | None, estimated_time_of_tests: float) -> None:
        cfg = config()
        # signal SIGXCPU after this many CPU seconds; the runner adds one more before SIGKILL.
        cpu_time_limit_s = ceil((estimated_time_of_tests + cfg.timeout_constant) * cfg.timeout_multiplier * 2)
        runner.submit(mutant_name, tests, cpu_time_limit_s, estimated_time_of_tests)

    def drain_one_result() -> None:
        nonlocal count_tried
        result = runner.wait_for_result()
        if config().debug:
            print("    worker exit code", result.exit_code)
        if result.exit_code == 0 and runs_at_import(result.mutant_name):
            # That run also is the second run of confirm_survivors
            import_time_mutants.append(result.mutant_name)
            return
        if result.exit_code == 0 and result.mutant_name in unconfirmed:
            unconfirmed.remove(result.mutant_name)
            confirming.add(result.mutant_name)
            # The result just drained left a worker free
            submit(result.mutant_name, None, whole_suite_seconds)  # None: the whole suite
            return
        if result.mutant_name in confirming and status_by_exit_code[result.exit_code] == "killed":
            result.exit_code = KILLED_BY_WHOLE_SUITE_EXIT_CODE
        _register_mutant_result(result, mutation_data_by_mutant_name)
        count_tried += 1

    # A mutant that is tested again must not keep the killers of an earlier run: it may now survive, time
    # out, or be tested without record_all_killers. Checked once, so runs that never recorded pay nothing.
    forget_killers = config().record_all_killers or killers_dir().exists()

    # Run estimated fast mutants first, calculated as the estimated time for a surviving mutant.
    mutants = sorted(mutants, key=lambda x: estimated_worst_case_time(x[0], x[1]))
    # Before the other mutants, so that a suite that cannot run like this ends the run right away
    import_time_suite_seconds = 0.0
    if any(
        (mutant_names or result is None) and runs_at_import(mutant_name.replace("__init__.", ""))
        for _, mutant_name, result in mutants
    ):
        import_time_suite_seconds = _seconds_of_suite_in_new_process(whole_suite_seconds + collection_seconds)

    start = datetime.now()
    interrupted = False
    runner.startup()
    previous_handlers = _stop_on_termination_signals()
    try:
        print("Running mutation testing")

        # A test that fails in a worker without any mutant would kill every survivor in its second run
        if config().confirm_survivors and runs_tests:
            submit("no_mutant", None, whole_suite_seconds)
            check = runner.wait_for_result()
            killers_file(check.mutant_name).unlink(missing_ok=True)  # written with record_all_killers
            take_first_failure(check.mutant_name)
            if status_by_exit_code[check.exit_code] == "timeout":
                print("The whole test suite ran out of time in a worker process without a mutant.")
                print("Raise timeout_multiplier or timeout_constant.")
                raise SystemExit(1)
            if check.exit_code != 0:
                print(f"The whole test suite fails in a worker process without a mutant (exit code {check.exit_code}),")
                print("so confirm_survivors would count every survivor as killed. Another process_isolation may help.")
                if config().process_isolation != ProcessIsolation.FORKSERVER:  # its workers never show their output
                    print("Set debug = true to see which test failed.")
                raise SystemExit(1)
            # A worker can need longer than the clean run did, e.g. when that one ran in parallel
            whole_suite_seconds = max(whole_suite_seconds, check.duration)

        # Now do mutation. _any_mutant_to_test() repeats which of these mutants run tests: keep them in step.
        for mutation_data, mutant_name, result in mutants:
            mutant_name = mutant_name.replace("__init__.", "")
            tests = get_tests_to_run_for_mutant(mutation_data, mutant_name)
            estimated_time_of_tests = sum(state().duration_by_test[test_name] for test_name in tests)
            mutation_data.estimated_time_of_tests_by_mutant[mutant_name] = estimated_time_of_tests
            print_stats(source_file_mutation_data_by_path)

            # Rerun mutant if it's explicitly mentioned, but otherwise let the result stand
            if not mutant_names and result is not None:
                continue

            if forget_killers:
                killers_file(mutant_name).unlink(missing_ok=True)

            if not tests and runs_at_import(mutant_name):
                mutation_data_by_mutant_name[mutant_name] = mutation_data
                import_time_mutants.append(mutant_name)
                continue

            if not tests:
                mutation_data.exit_code_by_key[mutant_name] = 33
                mutation_data.save()
                continue

            failed_type_check_mutant = mutants_caught_by_type_checker.get(mutant_name)
            if failed_type_check_mutant:
                mutation_data.exit_code_by_key[mutant_name] = 37
                mutation_data.type_check_error_by_key[mutant_name] = failed_type_check_mutant.error.error_description
                mutation_data.save()
                continue

            # Block for a free worker slot before submitting more work.
            while not runner.has_capacity():
                drain_one_result()

            mutation_data_by_mutant_name[mutant_name] = mutation_data
            take_first_failure(mutant_name)  # an interrupted run can leave one, which is not about this run
            if config().confirm_survivors and not tests >= all_tests:
                unconfirmed.add(mutant_name)
            submit(mutant_name, list(tests), estimated_time_of_tests)

        # A survivor can be submitted again while the results come in. shutdown() ends the work then.
        if not config().confirm_survivors:
            runner.signal_work_complete()

        try:
            while runner.pending_count() > 0:
                drain_one_result()
        except ChildProcessError:
            pass

        for import_time_result in _run_in_new_processes(import_time_mutants, max_children, import_time_suite_seconds):
            if status_by_exit_code[import_time_result.exit_code] == "killed":
                import_time_result.exit_code = KILLED_BY_WHOLE_SUITE_EXIT_CODE
            _register_mutant_result(import_time_result, mutation_data_by_mutant_name)
            count_tried += 1
            print_stats(source_file_mutation_data_by_path)
    except KeyboardInterrupt:
        print("Stopping...")
        runner.stop_all_workers()
        interrupted = True
    finally:
        runner.shutdown()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)

    # The results of the mutants of this run, including those kept from an earlier run
    exit_code_by_key = {mutant_name: m.exit_code_by_key[mutant_name] for m, mutant_name, result in mutants}

    # ``on_dependency_change = "confirm"`` tested on the kept stats. A kill there is
    # real, so the stats are collected again only when a mutant of this run is not.
    # Done here, not by calling ``_run`` again: that would see the same change and loop.
    # A mutant marked "no tests" never reached a worker, so it is not in
    # ``mutation_data_by_mutant_name``; the list of this run is the source.
    if not interrupted and config().on_dependency_change == "confirm" and _changed_dependency_files():
        unconfirmed_stats = [
            (mutation_data, mutant_name)
            for mutation_data, mutant_name, result in mutants
            if status_by_exit_code[mutation_data.exit_code_by_key[mutant_name.replace("__init__.", "")]] != "killed"
        ]
        if unconfirmed_stats:
            print(
                f"    {len(unconfirmed_stats)} mutant(s) were not killed on the kept stats; collecting the stats again"
            )
            state().duration_by_test.clear()
            state().tests_by_mangled_function_name.clear()
            state().function_dependencies.clear()
            state().lines_by_function_and_test.clear()
            state().line_source_hash_by_function.clear()
            run_stats_collection(runner)
            save_stats()
            retested, stopped = _retest_unconfirmed_mutants(
                unconfirmed_stats,
                runner,
                max_children,
                source_file_mutation_data_by_path,
                mutants_caught_by_type_checker,
            )
            count_tried += retested
            interrupted = stopped
            exit_code_by_key = {
                mutant_name: m.exit_code_by_key[mutant_name] for m, mutant_name, result in mutants
            }

    print_stats(source_file_mutation_data_by_path, force_output=True)
    print()
    # On Windows, Python before 3.13 reads a clock that moves in steps of 1 to 16 ms, so a run with
    # nothing left to test can take no measurable time. ``confirm`` can add mutants after the first
    # timing, so the rate counts those too.
    elapsed_seconds = (datetime.now() - start).total_seconds()
    mutations_per_second = count_tried / elapsed_seconds if elapsed_seconds else 0.0
    print(f"{mutations_per_second:.2f} mutations/second")

    if mutant_names:
        print()
        print("Mutant results")
        print("--------------")
        # If the user gave a specific list of mutants, print result for these specifically
        for mutant_name, exit_code in sorted(exit_code_by_key.items()):
            print(emoji_by_status.get(status_by_exit_code[exit_code], "?"), mutant_name)

        print()

    return run_exit_code(exit_code_by_key.values(), interrupted=interrupted)


def _retest_unconfirmed_mutants(
    unconfirmed: list[tuple[SourceFileMutationData, str]],
    runner: MutantRunner,
    max_children: int,
    source_file_mutation_data_by_path: dict[str, SourceFileMutationData],
    mutants_caught_by_type_checker: dict[str, FailedTypeCheckMutant],
) -> tuple[int, bool]:
    """Test the mutants that ``confirm`` did not kill, on the stats just collected.

    The runner of the first pass is already shut down, and collecting the stats
    used it, so this starts it again. A mutant that still has no tests, and does
    not run at import, stays "no tests": the fresh stats did not reach it either.

    Returns how many mutants were tested and whether the user stopped the run.
    """
    import_time_functions = state().import_time_functions if config().test_import_time_mutants else set()
    pending: list[tuple[SourceFileMutationData, str, list[str], float]] = []
    import_time_mutants: list[str] = []
    mutation_data_by_mutant_name: dict[str, SourceFileMutationData] = {}
    for mutation_data, mutant_name in unconfirmed:
        stored_name = mutant_name.replace("__init__.", "")
        tests = get_tests_to_run_for_mutant(mutation_data, stored_name)
        estimated_time_of_tests = sum(state().duration_by_test[test_name] for test_name in tests)
        mutation_data.estimated_time_of_tests_by_mutant[stored_name] = estimated_time_of_tests
        runs_at_import = (
            mangled_name_from_mutant_name(stored_name) in import_time_functions
            and stored_name not in mutants_caught_by_type_checker
        )
        if not tests and runs_at_import:
            mutation_data_by_mutant_name[stored_name] = mutation_data
            import_time_mutants.append(stored_name)
            continue
        if not tests:
            mutation_data.exit_code_by_key[stored_name] = 33
            mutation_data.save()
            continue
        pending.append((mutation_data, stored_name, list(tests), estimated_time_of_tests))

    if not pending and not import_time_mutants:
        print_stats(source_file_mutation_data_by_path, force_output=True)
        return 0, False

    stopped = False
    count_tried = 0
    if pending:
        with CatchOutput(spinner_title="Running clean tests") as output_catcher:
            clean_test_exit_code = runner.run_clean_tests(tests=set())
            if clean_test_exit_code != 0:
                output_catcher.dump_output()
                print("Failed to run clean test")
                exit(1)
        print("    done")
        run_forced_fail_test(runner)

        mutation_data_by_mutant_name.update(
            {mutant_name: mutation_data for mutation_data, mutant_name, tests, time in pending}
        )

        def drain_one_result() -> None:
            nonlocal count_tried
            result = runner.wait_for_result()
            _register_mutant_result(result, mutation_data_by_mutant_name)
            count_tried += 1
            print_stats(source_file_mutation_data_by_path)

        runner.startup()
        try:
            for mutation_data, mutant_name, tests, estimated_time_of_tests in pending:
                while not runner.has_capacity():
                    drain_one_result()
                take_first_failure(mutant_name)
                cfg = config()
                cpu_time_limit_s = ceil((estimated_time_of_tests + cfg.timeout_constant) * cfg.timeout_multiplier * 2)
                runner.submit(mutant_name, tests, cpu_time_limit_s, estimated_time_of_tests)
            runner.signal_work_complete()
            while runner.pending_count() > 0:
                drain_one_result()
        except KeyboardInterrupt:
            print("Stopping...")
            runner.stop_all_workers()
            stopped = True
        finally:
            runner.shutdown()

    if import_time_mutants and not stopped:
        whole_suite_seconds = sum(state().duration_by_test.values())
        for import_time_result in _run_in_new_processes(import_time_mutants, max_children, whole_suite_seconds):
            if status_by_exit_code[import_time_result.exit_code] == "killed":
                import_time_result.exit_code = KILLED_BY_WHOLE_SUITE_EXIT_CODE
            _register_mutant_result(import_time_result, mutation_data_by_mutant_name)
            count_tried += 1
            print_stats(source_file_mutation_data_by_path)
    return count_tried, stopped


def _any_mutant_to_test(
    mutants: list[tuple[SourceFileMutationData, str, int | None]],
    mutants_caught_by_type_checker: dict[str, FailedTypeCheckMutant],
) -> bool:
    """Whether `mutmut run` without mutant names will run tests: a mutant without a result has tests, as the loop picks them."""
    for mutation_data, mutant_name, result in mutants:
        mutant_name = mutant_name.replace("__init__.", "")
        if (
            result is None
            and mutant_name not in mutants_caught_by_type_checker
            and get_tests_to_run_for_mutant(mutation_data, mutant_name)
        ):
            return True
    return False


def tests_for_mutant_names(mutant_names: tuple[str, ...] | list[str]) -> set[str]:
    tests: set[str] = set()
    for mutant_name in mutant_names:
        if any(ch in mutant_name for ch in "*?["):
            function_pattern = mutant_name.rpartition("__mutmut_")[0] if "__mutmut_" in mutant_name else mutant_name
            for name, tests_of_this_name in state().tests_by_mangled_function_name.items():
                if fnmatch.fnmatch(name, function_pattern):
                    tests |= set(tests_of_this_name)
        else:
            tests |= set(state().tests_by_mangled_function_name[mangled_name_from_mutant_name(mutant_name)])
    return tests


@cli.command()
@click.option(
    "--all", type=bool, is_flag=False, flag_value=True, default=False, help="Include mutants killed by the tests."
)
def results(all: bool) -> None:
    for path in walk_mutatable_files():
        m = SourceFileMutationData(path=path)
        m.load()
        for k, v in m.exit_code_by_key.items():
            status = status_by_exit_code[v]
            if status == "killed" and not all:
                continue
            print(f"    {k}: {status}")


@cli.command()
@click.argument("paths", nargs=-1, type=click.Path(exists=True, path_type=Path))
@click.option(
    "--output",
    default="html",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory to write the report to.",
)
@click.option("--show-killed", is_flag=True, default=False, help="Include mutants killed by tests and type checker.")
def export_html(paths: tuple[Path, ...], output: Path, show_killed: bool) -> None:
    """Write a static HTML report of the results of the last run, with one page per source file.

    PATHS are the source files, or directories of source files, to report on. The default is all of them."""
    reports = write_html_report(output, show_killed=show_killed, selected=paths)
    if not reports and paths:
        raise click.ClickException(f"No mutation results for {', '.join(str(p) for p in paths)}")
    if not reports:
        print('No previous mutation data found. Run "mutmut run" first.')
        return
    files = "file" if len(reports) == 1 else "files"
    print(f"Saved HTML report for {len(reports)} {files} to {output / 'index.html'}")


@cli.command()
@click.argument("mutant_name")
def show(mutant_name: str) -> None:
    m = find_mutant(mutant_name)
    status = status_by_exit_code[m.exit_code_by_key[mutant_name]]
    print(f"# {mutant_name}: {status}")
    # A changed function resets its verdicts, but what was recorded stays until its mutants are tested again.
    first_failure = m.first_failing_test_by_key.get(mutant_name)
    if status == "killed" and (killers := describe_killers(mutant_name, first_failure)):
        print(f"# {killers}")
    print(get_diff_for_mutant(mutant_name, path=m.path))
    return


@cli.command()
@click.argument("mutant_name")
def apply(mutant_name: str) -> None:
    # try:
    apply_mutant(mutant_name)
    # except FileNotFoundError as e:
    #     print(e)


@cli.command()
@click.option("--show-killed", is_flag=True, default=False, help="Display mutants killed by tests and type checker.")
def browse(show_killed: bool) -> None:
    run_result_browser(show_killed=show_killed)


if __name__ == "__main__":
    # Run as `python -m mutmut`, this file is the module `__main__`, and what it defines is
    # pickled as `__main__.<name>`. A spawned worker, the only kind on Windows, cannot find
    # that: Python does not fill in `__main__` for it when that is the __main__.py of a
    # package. So run the imported module, as the `mutmut` command does.
    from mutmut.__main__ import cli as cli_of_the_imported_module

    cli_of_the_imported_module()
