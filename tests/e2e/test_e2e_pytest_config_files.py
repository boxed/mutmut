import os
import subprocess
import sys

import pytest


def _mutmut_run(project):
    return subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=project,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )


@pytest.mark.parametrize("name", ["pytest.ini", ".pytest.ini", "tox.ini"])
def test_pythonpath_of_a_pytest_config_file_points_at_the_mutated_code(tmp_path, name):
    """Without a copy pytest uses the file of the project directory, and `pythonpath` is relative to the file."""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    (tmp_path / name).write_text("[pytest]\npythonpath = src\n")

    result = _mutmut_run(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1/1  🎉 1" in result.stdout


def test_conftest_of_the_project_directory_is_used(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "conftest.py").write_text("import pytest\n\n\n@pytest.fixture\ndef two():\n    return 2\n")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add(two):\n    assert add(two, 3) == 5\n"
    )
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["calc.py"]\n')

    result = _mutmut_run(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1/1  🎉 1" in result.stdout


def test_conftest_is_loaded_once_when_the_pytest_config_is_above_the_project(tmp_path):
    """pytest loads the conftest.py of the project directory then. With a copy, its option would be added twice."""
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "tests").mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (project / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (project / "conftest.py").write_text(
        'def pytest_addoption(parser):\n    parser.addoption("--slow", action="store_true")\n'
    )
    (project / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (project / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')

    result = _mutmut_run(project)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1/1  🎉 1" in result.stdout
    assert not (project / "mutants" / "conftest.py").exists()
