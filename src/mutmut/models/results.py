"""Result data models for worker/fork server communication."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

from mutmut.stats import format_line_ranges
from mutmut.stats import parse_line_ranges


@dataclass
class StatsResult:
    """Stats collected by a forked child, serialized back to the parent.

    The forkserver runner collects stats inside a forked child (so the parent
    never imports pytest). The child cannot mutate the parent's ``state()``
    directly, so it packs the collected data into this picklable structure and
    the parent merges it back in.
    """

    exit_code: int
    tests_by_mangled_function_name: dict[str, set[str]]
    duration_by_test: dict[str, float]
    stats_time: float
    function_dependencies: dict[str, set[str]]
    #: Lines of each mutated function that each test ran, see ``mutmut.reachability``
    lines_by_function_and_test: dict[str, dict[str, set[int]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a picklable dict (sets become lists)."""
        return {
            "exit_code": self.exit_code,
            "tests_by_mangled_function_name": {k: list(v) for k, v in self.tests_by_mangled_function_name.items()},
            "duration_by_test": self.duration_by_test,
            "stats_time": self.stats_time,
            "function_dependencies": {k: list(v) for k, v in self.function_dependencies.items()},
            "lines_by_function_and_test": {
                function: {test: format_line_ranges(lines) for test, lines in lines_by_test.items()}
                for function, lines_by_test in self.lines_by_function_and_test.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatsResult:
        """Deserialize from the dict produced by :meth:`to_dict`."""
        return cls(
            exit_code=data["exit_code"],
            tests_by_mangled_function_name={k: set(v) for k, v in data["tests_by_mangled_function_name"].items()},
            duration_by_test=data["duration_by_test"],
            stats_time=data["stats_time"],
            function_dependencies={k: set(v) for k, v in data["function_dependencies"].items()},
            lines_by_function_and_test={
                function: {test: parse_line_ranges(lines) for test, lines in lines_by_test.items()}
                for function, lines_by_test in data.get("lines_by_function_and_test", {}).items()
            },
        )
