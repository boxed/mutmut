"""mutate_only_covered_lines must give a re-run the mutants of a run from scratch (#555)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PYPROJECT = """\
[tool.mutmut]
source_paths = ["covered_pkg/"]
mutate_only_covered_lines = true

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["."]
"""

SOURCE = """\
import os


def helper(a, b):
    return a + b


def other(a, b):
    c = a - b
    d = c * 2
    e = d + 1
    return e
"""

TEST_OF_HELPER = """\
from covered_pkg.thing import helper


def test_helper():
    assert helper(1, 2) == 3
"""

TEST_OF_BOTH = """\
from covered_pkg.thing import helper, other


def test_helper():
    assert helper(1, 2) == 3


def test_other():
    assert other(5, 2) == 7
"""


def run_mutmut(project: Path) -> dict[str, int | None]:
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "2"],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert result.returncode == 0, f"exit code {result.returncode}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
    meta = json.loads((project / "mutants" / "covered_pkg" / "thing.py.meta").read_text(encoding="utf-8"))
    exit_code_by_key: dict[str, int | None] = meta["exit_code_by_key"]
    return exit_code_by_key


def test_rerun_after_more_lines_are_covered_gives_the_mutants_of_a_run_from_scratch(tmp_path: Path):
    """The first run leaves mutated code of thing.py in mutants/. Coverage of the second run was measured on
    that code, whose lines are not those of the source, so most of `other` looked uncovered and got no mutants."""
    project = tmp_path / "project"
    (project / "covered_pkg").mkdir(parents=True)
    (project / "covered_pkg" / "__init__.py").write_text("")
    source = project / "covered_pkg" / "thing.py"
    source.write_text(SOURCE)
    (project / "tests").mkdir()
    (project / "tests" / "test_thing.py").write_text(TEST_OF_HELPER)
    (project / "pyproject.toml").write_text(PYPROJECT)

    assert run_mutmut(project).keys() == {"covered_pkg.thing.x_helper__mutmut_1"}

    (project / "tests" / "test_thing.py").write_text(TEST_OF_BOTH)
    os.utime(source)  # like an edit: the file is mutated again
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert len(from_scratch) == 9
    assert rerun == from_scratch
