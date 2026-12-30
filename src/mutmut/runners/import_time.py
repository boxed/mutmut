"""Find the functions that run while the tests are collected, for ``test_import_time_mutants``.

It takes a new process: in one that has imported the project before, nothing runs at import again.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.trampoline import set_dependency_tracking_depth
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.runners.harness import CollectTestsFailedException
from mutmut.runners.harness import PytestRunner
from mutmut.state import state
from mutmut.utils.file_utils import setup_source_paths


def find_import_time_functions() -> set[str]:
    """The mangled names of the mutated functions that are called while pytest collects the tests."""
    with tempfile.TemporaryDirectory(prefix="import-time-", dir=get_mutants_dir()) as directory:
        result_path = Path(directory).resolve() / "functions.json"
        process = subprocess.run(
            [sys.executable, "-m", "mutmut.runners.import_time", str(result_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if process.returncode != 0:
            print(process.stdout)
            raise CollectTestsFailedException()
        return set(json.loads(result_path.read_text(encoding="utf-8")))


def main(result_path: Path) -> None:
    setup_source_paths()
    os.environ["PY_IGNORE_IMPORTMISMATCH"] = "1"  # like the stats run
    # The whole suite tests these mutants, so how deep in the stack a function is called does not matter.
    config().max_stack_depth = -1
    set_dependency_tracking_depth(-1)
    test_runner = PytestRunner()
    set_mutant_under_test("stats")
    test_runner.list_all_tests()
    result_path.write_text(json.dumps(sorted(state()._stats)), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
