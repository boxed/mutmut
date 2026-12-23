"""Calls made only by fork children still belong to the test which waits for them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = """\
import os
from age import adult, check, fork_in_function


def test_native():
    assert adult(20)


def test_boundary():
    assert check(20)
    pid = os.fork()
    if not pid:
        try:
            ok = check(18)
        except BaseException:
            os._exit(1)
        os._exit(0 if ok else 1)
    assert os.waitpid(pid, 0)[1] == 0


def test_later():
    pass


def test_fork_in_function():
    assert fork_in_function(18)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
@pytest.mark.parametrize("stats_args", ["", 'pytest_add_cli_args_stats_run = ["-n", "1"]'], ids=["serial", "xdist"])
def test_stats_include_calls_before_child_exit(tmp_path: Path, stats_args: str) -> None:
    (tmp_path / "pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{stats_args}\n')
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "age.py").write_text(
        "import os\n\n"
        "def adult(age):\n    return age >= 18\n\n"
        "def check(age):\n    if age == 20:\n        return True\n    return adult(age)\n\n"
        "def fork_in_function(age):\n"
        "    pid = os.fork()  # pragma: no mutate\n"
        "    if not pid:  # pragma: no mutate\n"
        "        ok = age >= 18\n"
        "        os._exit(0 if ok else 1)  # pragma: no mutate\n"
        "    return os.waitpid(pid, 0)[1] == 0  # pragma: no mutate\n"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_age.py").write_text(TESTS)
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    mutants = tmp_path / "mutants"
    stats = json.loads((mutants / "mutmut-stats.json").read_text())
    outcomes = json.loads((mutants / "src" / "age.py.meta").read_text())["exit_code_by_key"]
    assert {key: value for key, value in outcomes.items() if ".x_adult__" in key} == {
        "age.x_adult__mutmut_1": 1,
        "age.x_adult__mutmut_2": 1,
    }
    boundary = "tests/test_age.py::test_boundary"
    assert sorted(stats["tests_by_mangled_function_name"]["age.x_adult"]) == [
        boundary,
        "tests/test_age.py::test_native",
    ]
    assert stats["tests_by_mangled_function_name"]["age.x_check"] == [boundary]
    assert stats["function_dependencies"]["age.x_adult"] == ["age.x_check"]
    # The parent runs only the early return. Its partial line data would hide the child's branch.
    assert boundary not in stats["lines_by_function_and_test"].get("age.x_check", {})
    if sys.version_info >= (3, 12):
        assert "tests/test_age.py::test_native" in stats["lines_by_function_and_test"]["age.x_adult"]
    # This function was already on the stack at fork. Its child never enters another trampoline.
    assert {key: value for key, value in outcomes.items() if ".x_fork_in_function__" in key} == {
        "age.x_fork_in_function__mutmut_1": 1,
        "age.x_fork_in_function__mutmut_2": 1,
        "age.x_fork_in_function__mutmut_3": 1,
    }
