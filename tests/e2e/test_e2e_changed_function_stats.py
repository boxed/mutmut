"""A re-run after a function changed must give the results of a run from scratch."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PYPROJECT = """\
[tool.mutmut]
source_paths = ["src/changed_pkg"]

[tool.pytest.ini_options]
pythonpath = ["src"]
"""

TEST = """\
from changed_pkg.calc import f


def test_f():
    assert f(1) == 4
"""


def run_mutmut(project: Path, *, has_mutants: bool = True) -> dict[str, int | None]:
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "2"],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    assert result.returncode == 0, f"exit code {result.returncode}\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
    if not has_mutants:
        return {}
    meta = json.loads((project / "mutants" / "src" / "changed_pkg" / "calc.py.meta").read_text(encoding="utf-8"))
    exit_code_by_key: dict[str, int | None] = meta["exit_code_by_key"]
    return exit_code_by_key


def test_new_function_called_by_a_changed_function_gets_its_tests(tmp_path: Path):
    """`g` is new in the second run and no test file changed, so the stats had no test for it.

    Its mutants were reported as "no tests", though the test of `f`, which now calls `g`, kills them."""
    project = tmp_path / "project"
    package = project / "src" / "changed_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "calc.py").write_text("def f(x):\n    return x * 3 + 1\n")
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text(TEST)
    (project / "pyproject.toml").write_text(PYPROJECT)
    run_mutmut(project)

    (package / "calc.py").write_text("def g(y):\n    return y + 1\n\n\ndef f(x):\n    return g(x * 3)\n")
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert {key: exit_code for key, exit_code in from_scratch.items() if ".x_g__" in key} == {
        "changed_pkg.calc.x_g__mutmut_1": 1,
        "changed_pkg.calc.x_g__mutmut_2": 1,
    }
    assert rerun == from_scratch


@pytest.mark.parametrize(
    ("config", "source"),
    [
        ('do_not_mutate = ["src/changed_pkg/calc.py"]', "def f(x):\n    return x * 3 + 1\n"),
        ("", "# pragma: no mutate block\ndef f(x):\n    return x * 3 + 1\n"),
        ("", "def f(x):\n    return g(x)\n\n\ndef g(x):  # pragma: no mutate block\n    return x * 3 + 1\n"),
    ],
    ids=["do_not_mutate", "file_pragma", "function_pragma"],
)
def test_code_that_is_mutated_for_the_first_time_gets_its_tests(tmp_path: Path, config: str, source: str):
    """The stats had no tests for it, so all its mutants were reported as "no tests"."""
    project = tmp_path / "project"
    package = project / "src" / "changed_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    # The first run needs a mutant with a test.
    (package / "other.py").write_text("def h(x):\n    return x + 1\n")
    (package / "calc.py").write_text(source)
    (project / "tests").mkdir()
    (project / "tests" / "test_calc.py").write_text(TEST)
    (project / "tests" / "test_other.py").write_text(
        "from changed_pkg.other import h\n\n\ndef test_h():\n    assert h(1) == 2\n"
    )
    (project / "pyproject.toml").write_text(PYPROJECT.replace("\n\n", f"\n{config}\n\n", 1))
    run_mutmut(project, has_mutants=False)

    (package / "calc.py").write_text(
        source.replace("# pragma: no mutate block\n", "").replace("  # pragma: no mutate block", "")
    )
    (project / "pyproject.toml").write_text(PYPROJECT)
    rerun = run_mutmut(project)

    shutil.rmtree(project / "mutants")
    from_scratch = run_mutmut(project)

    assert from_scratch
    assert 33 not in from_scratch.values()
    assert rerun == from_scratch
