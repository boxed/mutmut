from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field


@dataclass
class MutmutState:
    old_function_hashes: dict[str, str] = field(default_factory=dict)
    current_function_hashes: dict[str, str] = field(default_factory=dict)
    # Functions whose tests are still to be found. Their hashes are not saved, so that they stay new.
    functions_without_stats: set[str] = field(default_factory=set)
    function_dependencies: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # Fingerprints loaded from the previous run, used to detect config / dependency
    # changes the per-function source hashes cannot see. Empty when absent (pre-upgrade
    # cache or first run), in which case no invalidation is triggered.
    old_config_fingerprint: dict[str, str] = field(default_factory=dict)
    # Change-detection baselines describe the state at the *last full run*. The ``old_``
    # values are what we compare against; the others are what gets persisted (only
    # refreshed on a full run, so a ``warn`` keeps firing until the cache is rebuilt).
    old_watched_file_hashes: dict[str, str] = field(default_factory=dict)
    watched_file_hashes: dict[str, str] = field(default_factory=dict)
    old_git_commit: str | None = None
    git_commit: str | None = None
    # Hashes of test files (and conftest.py) from the last run, updated every run.
    old_test_file_hashes: dict[str, str] = field(default_factory=dict)
    test_file_hashes: dict[str, str] = field(default_factory=dict)
    # Migrated from module-level globals in mutmut/__init__.py.
    stats_time: float | None = None
    duration_by_test: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    tests_by_mangled_function_name: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    _stats: set[str] = field(default_factory=set)
    # Lines (relative to the function's first line) of each mutated function that each test ran,
    # see mutmut.reachability. Empty where Python has no sys.monitoring.
    lines_by_function_and_test: dict[str, dict[str, set[int]]] = field(default_factory=dict)
    # Hash of each function's source text when its lines were recorded.
    line_source_hash_by_function: dict[str, str] = field(default_factory=dict)
    # With test_import_time_mutants, the functions that ran while the tests were collected, in the last run
    # until this run has found its own.
    import_time_functions: set[str] = field(default_factory=set)
    # Whether the stats run could not record which tests call functions that only_mutate excludes.
    copied_functions_not_tracked: bool = False
    # With on_dependency_change = "confirm", whether a watched file changed and the first pass
    # is testing on the kept stats.
    confirming_dependency_change: bool = False
    _covered_lines: dict[str, set[int]] | None = None
    _excluded_lines: dict[str, set[int]] | None = None


_state: MutmutState | None = None


def state() -> MutmutState:
    global _state
    if _state is None:
        _state = MutmutState()
    return _state


def reset_state() -> None:
    global _state
    _state = None
