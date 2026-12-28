"""A re-run after a function changed must give the results of a run from scratch."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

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
