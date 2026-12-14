"""Synthetic benchmark for the mutmut side of type check filtering (issue #660).

Generates mutated files with ``mutate_file_contents``, fakes type checker errors inside a fraction of the mutants,
and times ``filter_mutants_with_type_checker`` with the type checker itself stubbed out. That leaves only what mutmut
does to map error lines to mutants.

For comparison it also times the approach used before the fix: parsing each mutated file with errors with libcst,
wrapping it in a ``MetadataWrapper`` and resolving ``PositionProvider`` positions. It checks that both approaches
map the errors to the same mutants. That comparison runs last, since libcst's parser holds on to memory.

Usage:
    uv run python scripts/benchmark_type_check_filter.py [--files 5] [--functions 10] [--error-fraction 0.6]
                                                     [--skip-libcst]
"""

import argparse
import random
import resource
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import libcst as cst

from mutmut.mutation import file_mutation
from mutmut.mutation.data import MutantLineSpans
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.type_checking import TypeCheckingError
from mutmut.utils.format_utils import get_mutant_name
from mutmut.utils.format_utils import is_mutated_method_name

WORK_DIR = Path(__file__).resolve().parent.parent / "tmp" / "benchmark_type_check_filter"
MUTANTS_DIR = WORK_DIR / "mutants"
MAX_MUTATED_LINES = 2_000_000

FUNCTION_TEMPLATES = [
    """
def compute_{i}(a: int, b: int) -> int:
    total = a + b * 2
    if total > 10 and a < b:
        total -= 3
    for x in range(5):
        total += x % 4
    return total // 2
""",
    """
def describe_{i}(name: str, count: int = 3) -> str:
    prefix = "item"
    if count >= 1 or name == "x":
        prefix = prefix + "s"
    parts = [prefix, name, str(count + 1)]
    return "-".join(parts)
""",
    """
def flags_{i}(values: list[int]) -> dict[str, bool]:
    result = {{"empty": not values, "big": len(values) > 100}}
    result["neg"] = any(v < 0 for v in values)
    result["even"] = sum(values) % 2 == 0
    return result
""",
]

CLASS_TEMPLATE = """
class Thing{i}:
    def __init__(self, x: int) -> None:
        self.x = x + 1

    def scaled(self, factor: float = 1.5) -> float:
        if self.x > 0:
            return self.x * factor
        return -self.x / factor
"""


class Deadline:
    def __init__(self, seconds: float):
        self.end = time.perf_counter() + seconds

    def check(self, what: str) -> None:
        if time.perf_counter() > self.end:
            sys.exit(f"Deadline exceeded during {what}; use fewer --files/--functions")


def make_source(functions: int) -> str:
    parts = []
    for i in range(functions):
        if i % 5 == 4:
            parts.append(CLASS_TEMPLATE.format(i=i))
        else:
            parts.append(FUNCTION_TEMPLATES[i % len(FUNCTION_TEMPLATES)].format(i=i))
    return "\n".join(parts)


def generate(
    files: int, functions: int, error_fraction: float, deadline: Deadline
) -> tuple[list[TypeCheckingError], dict[str, int | float]]:
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR)
    package_dir = MUTANTS_DIR / "src" / "bench"
    package_dir.mkdir(parents=True)

    rng = random.Random(0)
    source = make_source(functions)
    errors: list[TypeCheckingError] = []
    stats: dict[str, int | float] = {"lines": 0, "mutants": 0, "files_with_errors": 0}
    start = time.perf_counter()
    for f in range(files):
        relative_path = f"src/bench/mod_{f}.py"
        mutated = mutate_file_contents(relative_path, source)
        path = package_dir / f"mod_{f}.py"
        path.write_text(mutated.code, encoding="utf-8")
        # written next to the mutated file, as a real run does
        MutantLineSpans(path=relative_path, span_by_function_name=mutated.line_span_by_function_name).save()
        stats["lines"] += mutated.code.count("\n") + 1
        stats["mutants"] += len(mutated.mutant_names)
        if stats["lines"] > MAX_MUTATED_LINES:
            sys.exit(f"Generated more than {MAX_MUTATED_LINES} mutated lines; use fewer --files/--functions")

        file_errors = [
            TypeCheckingError(file_path=path, line_number=span.end, error_description="synthetic error")
            for name, span in mutated.line_span_by_function_name.items()
            if is_mutated_method_name(name) and not name.endswith("__mutmut_orig") and rng.random() < error_fraction
        ]
        if file_errors:
            stats["files_with_errors"] += 1
        errors.extend(file_errors)
        deadline.check("generation")
    stats["generate_seconds"] = time.perf_counter() - start
    return errors, stats


class _LibcstCollector(cst.CSTVisitor):
    """The mutated method ranges the filter used to compute by resolving libcst positions."""

    METADATA_DEPENDENCIES = (cst.metadata.PositionProvider,)

    def __init__(self) -> None:
        self.ranges: list[tuple[str, int, int]] = []

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
        if is_mutated_method_name(node.name.value):
            range = self.get_metadata(cst.metadata.PositionProvider, node)
            self.ranges.append((node.name.value, range.start.line, range.end.line))
        return False


def time_libcst(errors: list[TypeCheckingError], deadline: Deadline) -> tuple[dict[str, float], set[str]]:
    """Time each step of the libcst approach, and return the names of the mutants it maps the errors to."""
    times = dict.fromkeys(["read", "cst.parse_module", "MetadataWrapper()", "visit (PositionProvider)"], 0.0)
    names: set[str] = set()
    for path in sorted({e.file_path for e in errors}):
        t0 = time.perf_counter()
        source = path.read_text(encoding="utf-8")
        t1 = time.perf_counter()
        module = cst.parse_module(source)
        t2 = time.perf_counter()
        wrapper = cst.MetadataWrapper(module)
        t3 = time.perf_counter()
        collector = _LibcstCollector()
        wrapper.visit(collector)
        t4 = time.perf_counter()
        times["read"] += t1 - t0
        times["cst.parse_module"] += t2 - t1
        times["MetadataWrapper()"] += t3 - t2
        times["visit (PositionProvider)"] += t4 - t3

        relative_path = path.relative_to(MUTANTS_DIR)
        for error in errors:
            if error.file_path == path:
                name = next(n for n, start, end in collector.ranges if start <= error.line_number <= end)
                names.add(get_mutant_name(relative_path, name))
        deadline.check("libcst comparison")
    return times, names


def time_filter(errors: list[TypeCheckingError]) -> tuple[float, set[str]]:
    """Time the real filter_mutants_with_type_checker with the type checker stubbed out."""
    with (
        patch("mutmut.mutation.file_mutation.run_type_checker", return_value=errors),
        patch(
            "mutmut.mutation.file_mutation.config",
            return_value=SimpleNamespace(type_check_command=["stub"]),
        ),
        patch("mutmut.mutation.file_mutation.get_mutants_dir", return_value=MUTANTS_DIR),
        patch("mutmut.mutation.data.get_mutants_dir", return_value=MUTANTS_DIR),
    ):
        start = time.perf_counter()
        skipped = file_mutation.filter_mutants_with_type_checker()
    return time.perf_counter() - start, set(skipped)


def peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / 1024 / 1024 if sys.platform == "darwin" else rss / 1024


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--files", type=int, default=5, help="number of mutated files")
    parser.add_argument("--functions", type=int, default=10, help="functions/classes per source file")
    parser.add_argument("--error-fraction", type=float, default=0.6, help="fraction of mutants with a type error")
    parser.add_argument("--deadline", type=float, default=55, help="abort after this many seconds")
    parser.add_argument("--skip-libcst", action="store_true", help="skip the comparison with the libcst approach")
    args = parser.parse_args()
    deadline = Deadline(args.deadline)
    with (
        patch("mutmut.mutation.file_mutation.get_mutants_dir", return_value=MUTANTS_DIR),
        patch("mutmut.mutation.data.get_mutants_dir", return_value=MUTANTS_DIR),
    ):
        errors, stats = generate(args.files, args.functions, args.error_fraction, deadline)
    print(
        f"{args.files} mutated files, {stats['lines']:,} lines, {stats['mutants']:,} mutants, "
        f"{len(errors):,} type errors in {stats['files_with_errors']} files"
    )
    print(f"  generating mutants (mutate_file_contents): {stats['generate_seconds']:6.2f} s  (for reference)")
    print(f"  peak RSS after generation: {peak_rss_mb():.0f} MB")

    filter_seconds, skipped = time_filter(errors)
    print(f"filter_mutants_with_type_checker (type checker stubbed): {filter_seconds:6.2f} s")
    print(f"  peak RSS: {peak_rss_mb():.0f} MB")
    assert len(skipped) == len(errors), f"expected {len(errors)} mutants to be skipped, got {len(skipped)}"

    if args.skip_libcst:
        return
    steps, libcst_skipped = time_libcst(errors, deadline)
    total_steps = sum(steps.values())
    print("For comparison, the libcst approach used before:")
    for step, seconds in steps.items():
        print(f"  {step:<26} {seconds:6.2f} s  {seconds / total_steps:5.1%}")
    print(f"  {'total':<26} {total_steps:6.2f} s  ({total_steps / filter_seconds:,.0f}x slower)")
    print(f"  peak RSS: {peak_rss_mb():.0f} MB")
    assert libcst_skipped == skipped, "the libcst approach maps the errors to different mutants"


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(WORK_DIR, ignore_errors=True)
