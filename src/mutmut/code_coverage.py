from __future__ import annotations

import contextlib
import os
import signal
import sys
import tempfile
from collections.abc import Iterable
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field
from multiprocessing import get_context
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING
from typing import NoReturn

import coverage
from coverage import CoverageData
from coverage.exceptions import CoverageException

from mutmut.configuration import get_mutants_dir

if TYPE_CHECKING:
    from mutmut.runners.harness import TestRunner


@dataclass
class CoverageInfo:
    """What coverage.py knows about the source files, keyed by resolved path in the mutants directory.

    `covered_lines` are the lines that actually executed. `excluded_lines` are the lines
    coverage.py was told to ignore (`# pragma: no cover`, `exclude_lines`, `exclude_also`).
    The two are kept apart rather than subtracted, because an excluded line that runs is
    also a covered line, and the two are used differently: coverage.py reports only the
    *first* line of each excluded statement, so those have to be expanded to full
    statements before they mean anything to the mutation visitor.
    """

    covered_lines: dict[str, set[int]] = field(default_factory=dict)
    excluded_lines: dict[str, set[int]] = field(default_factory=dict)


# Returns a set of lines that are covered in this file gvein the covered_lines dict
#  returned by gather_coverage
# None means it's not enabled, set() means no lines are covered
def get_covered_lines_for_file(filename: str, covered_lines: dict[str, set[int]] | None) -> set[int] | None:
    if covered_lines is None or filename is None:
        return None

    abs_filename = str((get_mutants_dir() / filename).resolve())
    lines: set[int] = set()
    if abs_filename in covered_lines:
        lines = set(covered_lines[abs_filename])

    return lines


# Returns the lines coverage.py excludes from measurement in this file, given the
# excluded_lines dict returned by gather_coverage. An empty set means nothing is excluded,
# which is also what we get when the feature is disabled.
def get_excluded_lines_for_file(filename: str, excluded_lines: dict[str, set[int]] | None) -> set[int]:
    if excluded_lines is None or filename is None:
        return set()

    abs_filename = str((get_mutants_dir() / filename).resolve())
    return set(excluded_lines.get(abs_filename, ()))


def gather_coverage(runner: TestRunner, source_files: Iterable[Path]) -> CoverageInfo:
    """Gathers coverage for the given source files in a throwaway child process.

    Returns the covered and excluded lines of each of them. Forking keeps the test
    suite's imports out of the main process, which imports the same modules again
    later and cannot always survive it (#528).
    """
    if sys.platform == "win32":
        with get_context("spawn").Pool(1) as pool:
            spawned_result: CoverageInfo = pool.apply(_gather_coverage_in_spawned_process, (runner, source_files))
        return spawned_result

    from mutmut.workers.isolation import run_in_fork_with_result

    result: CoverageInfo = run_in_fork_with_result(_gather_coverage_in_this_process, runner, source_files)
    return result


def _gather_coverage_in_spawned_process(runner: TestRunner, source_files: Iterable[Path]) -> CoverageInfo:
    """Sets up what a forked child would have inherited, then measures."""
    from mutmut.configuration import config
    from mutmut.utils.file_utils import setup_source_paths

    setup_source_paths()
    if not config().debug:
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    return _gather_coverage_in_this_process(runner, source_files)


@contextlib.contextmanager
def _save_coverage_from_forked_children(cov: coverage.Coverage) -> Iterator[None]:
    """Make forked children save their coverage when they end with ``os._exit`` or SIGTERM.

    SIGTERM is how ``multiprocessing.Pool`` ends its workers. `os._exit` is replaced before the tests
    are imported, so that ``from os import _exit`` in a test gets the replacement too."""
    if not hasattr(os, "fork"):
        yield
        return

    measuring_pid = os.getpid()
    original_exit = os._exit
    active = True

    def save() -> None:
        cov.stop()
        cov.save()

    def save_and_exit(status: int) -> NoReturn:
        try:
            if active and os.getpid() != measuring_pid:
                save()
        finally:
            original_exit(status)

    def save_and_terminate(signum: int, frame: FrameType | None) -> None:
        try:
            save()
        finally:
            # End by the signal, so the parent sees the exit status it expects.
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    def handle_sigterm_in_child() -> None:
        # A handler of the tests' own stays: they may rely on what it does.
        if active and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            signal.signal(signal.SIGTERM, save_and_terminate)

    # Can't be unregistered, hence `active`.
    os.register_at_fork(after_in_child=handle_sigterm_in_child)
    os._exit = save_and_exit
    try:
        yield
    finally:
        active = False
        os._exit = original_exit


def _gather_coverage_in_this_process(runner: TestRunner, source_files: Iterable[Path]) -> CoverageInfo:
    """The actual measurement. Pollutes the calling process; see gather_coverage."""
    # Run the tests and gather coverage. When mutants_dir lives outside the
    # project root, coverage.py's default cwd-based filter would ignore it
    # unless we explicitly point `source` at the mutants directory.
    resolved_mutants = get_mutants_dir().resolve()
    source = (
        [str(resolved_mutants)]
        if resolved_mutants.is_dir() and not resolved_mutants.is_relative_to(Path.cwd().resolve())
        else None
    )
    with tempfile.TemporaryDirectory(prefix="mutmut-coverage-", ignore_cleanup_errors=True) as temp_dir:
        cov = coverage.Coverage(data_file=str(Path(temp_dir) / ".coverage"), source=source)
        cov.set_option("run:parallel", True)
        # The lines are looked up by absolute path below.
        cov.set_option("run:relative_files", False)
        with _save_coverage_from_forked_children(cov):
            runner.collect_main_test_coverage(cov)
        cov.save()

        # Build mapping of filenames to covered lines
        # The CoverageData object is a wrapper around sqlite, and this
        # will make it more efficient to access the data
        info = CoverageInfo()
        coverage_data: CoverageData = cov.get_data()
        # Not cov.combine(): it renames the files as [coverage:paths] says.
        for data_file in Path(temp_dir).iterdir():
            if str(data_file) != coverage_data.data_filename():
                child_data = CoverageData(basename=str(data_file))
                # A child that was killed while it saved leaves an incomplete file.
                with contextlib.suppress(CoverageException):
                    child_data.read()
                    coverage_data.update(child_data)

        for filename in source_files:
            abs_filename = str((resolved_mutants / filename).resolve())
            info.covered_lines[abs_filename] = set(coverage_data.lines(abs_filename) or [])
            info.excluded_lines[abs_filename] = _excluded_lines(cov, abs_filename)

        return info


# Asks coverage.py which lines of this file are excluded from measurement.
# This is analysis of the source, not of the collected data, so it is also
# correct for files the test run never imported.
def _excluded_lines(cov: coverage.Coverage, abs_filename: str) -> set[int]:
    try:
        _, _, excluded, _, _ = cov.analysis2(abs_filename)
    except CoverageException:
        # Unparseable or missing source: nothing we can say about it
        return set()

    return set(excluded)
