"""mutate_only_covered_lines must give a re-run the mutants of a run from scratch (#555)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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


def make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / "covered_pkg").mkdir(parents=True)
    (project / "covered_pkg" / "__init__.py").write_text("")
    (project / "covered_pkg" / "thing.py").write_text(SOURCE)
    (project / "tests").mkdir()
    (project / "tests" / "test_thing.py").write_text(TEST_OF_HELPER)
    (project / "pyproject.toml").write_text(PYPROJECT)
    return project


def test_rerun_after_more_lines_are_covered_gives_the_mutants_of_a_run_from_scratch(tmp_path: Path):
    """The first run leaves mutated code of thing.py in mutants/. Coverage of the second run was measured on
    that code, whose lines are not those of the source, so most of `other` looked uncovered and got no mutants."""
    project = make_project(tmp_path)

    assert run_mutmut(project).keys() == {"covered_pkg.thing.x_helper__mutmut_1"}

    (project / "tests" / "test_thing.py").write_text(TEST_OF_BOTH)
    os.utime(project / "covered_pkg" / "thing.py")  # like an edit: the file is mutated again
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert len(from_scratch) == 9
    assert rerun == from_scratch


def test_rerun_after_a_change_of_disable_mutation_types_gives_the_mutants_of_a_run_from_scratch(tmp_path: Path):
    """thing.py is mutated again after the change, although its source did not change. Coverage must then be
    measured on its source: on the mutated code of the first run, lines of `other` looked covered and got mutants."""
    project = make_project(tmp_path)
    run_mutmut(project)

    (project / "pyproject.toml").write_text(
        PYPROJECT.replace("[tool.mutmut]", '[tool.mutmut]\ndisable_mutation_types = ["number"]')
    )
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert from_scratch.keys() == {"covered_pkg.thing.x_helper__mutmut_1"}
    assert rerun == from_scratch


def test_edit_with_the_old_mtime_refreshes_the_copy_before_measuring_coverage(tmp_path: Path):
    project = make_project(tmp_path)
    source = project / "covered_pkg" / "thing.py"
    before = source.stat()
    assert run_mutmut(project).keys() == {"covered_pkg.thing.x_helper__mutmut_1"}

    source.write_text(SOURCE.replace("a - b", "a - 2"))
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    (project / "tests" / "test_thing.py").write_text(TEST_OF_BOTH)
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)
    assert any("x_other" in key for key in from_scratch)
    assert rerun == from_scratch


@pytest.mark.parametrize(
    "meta_content",
    [
        None,
        "{",
        '{"exit_code_by_key": {"x": []}, "durations_by_key": {}, "estimated_durations_by_key": {}}',
    ],
    ids=["missing", "truncated", "invalid_structure"],
)
def test_rerun_with_unusable_meta_restores_source_before_measuring_coverage(tmp_path: Path, meta_content: str | None):
    project = make_project(tmp_path)
    assert run_mutmut(project).keys() == {"covered_pkg.thing.x_helper__mutmut_1"}

    (project / "tests" / "test_thing.py").write_text(TEST_OF_BOTH)
    meta_path = project / "mutants" / "covered_pkg" / "thing.py.meta"
    if meta_content is None:
        meta_path.unlink()
    else:
        meta_path.write_text(meta_content, encoding="utf-8")

    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert len(from_scratch) == 9
    assert rerun == from_scratch
