"""Printing estimates must not consume a change before the next run."""

import json
import subprocess
import sys

import pytest


def mutmut(project, *args):
    return subprocess.run([sys.executable, "-m", "mutmut", *args], cwd=project, capture_output=True)


def run(project, expected_exit):
    result = mutmut(project, "run", "--max-children", "1", "--exit-code")
    assert result.returncode == expected_exit, (result.stdout, result.stderr)
    return json.loads((project / "mutants/src/calc.py.meta").read_text())["exit_code_by_key"]


@pytest.fixture
def project(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/calc.py").write_text("def add(x, y):\n    return x + y\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_calc.py").write_text(
        "from calc import add\n\n"
        "def test_killer():\n    assert add(8, 3) == 11\n\n"
        "def test_positive():\n    assert add(8, 3) > 0\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n[tool.mutmut]\nsource_paths = ["src"]\n'
    )
    return tmp_path


@pytest.mark.parametrize("option", ["pytest_add_cli_args_test_selection", "pytest_add_cli_args"])
def test_estimates_do_not_consume_a_config_change(project, option):
    assert run(project, 0) == {"calc.x_add__mutmut_1": 1}
    config = project / "pyproject.toml"
    config.write_text(config.read_text() + f'{option} = ["-k", "positive"]\n')
    result = mutmut(project, "print-time-estimates")
    assert result.returncode == 0
    assert b"ms calc.x_add__mutmut_1" in result.stdout
    assert run(project, 2) == {"calc.x_add__mutmut_1": 0}


@pytest.mark.parametrize("missing", [False, True])
def test_estimates_do_not_record_a_test_edit_against_the_old_copy(project, missing):
    source = project / "src/calc.py"
    source.write_text(source.read_text() + "\n\ndef other(x, y):\n    return x + y\n")
    assert run(project, 2) == {"calc.x_add__mutmut_1": 1, "calc.x_other__mutmut_1": 33}

    tests = project / "tests/test_calc.py"
    tests.write_text(tests.read_text() + "    from calc import other\n    assert other(8, 3) == 11\n")
    stats = project / "mutants/mutmut-stats.json"
    meta = project / "mutants/src/calc.py.meta"
    previous_stats = stats.read_bytes()
    previous_meta = meta.read_bytes()
    if missing:
        stats.unlink()
    result = mutmut(project, "print-time-estimates")
    if missing:
        assert result.returncode == 1
        assert b"mutmut prepare" in result.stderr
        assert not stats.exists()
    else:
        assert result.returncode == 0
        assert b"ms calc.x_add__mutmut_1" in result.stdout
        assert b"<no tests> calc.x_other__mutmut_1" in result.stdout
        assert stats.read_bytes() == previous_stats
    assert meta.read_bytes() == previous_meta
    assert run(project, 0) == {"calc.x_add__mutmut_1": 1, "calc.x_other__mutmut_1": 1}


@pytest.mark.parametrize("name", ["other", "renamed"])
def test_estimates_after_generating_new_code_without_stats(project, name):
    source = project / "src/calc.py"
    initial = source.read_text()
    source.write_text(initial + "\n\ndef other(x, y):\n    return x + y\n")
    assert mutmut(project, "prepare", "--max-children", "1").returncode == 0
    assert b"<no tests> calc.x_other__mutmut_1" in mutmut(project, "print-time-estimates").stdout

    source.write_text(initial + f"\n\ndef {name}(x, y):\n    return x - y\n")
    tests = project / "tests/test_calc.py"
    tests.write_text(tests.read_text() + f"    from calc import {name}\n    assert {name}(8, 3) == 5\n")
    assert mutmut(project, "prepare", "--no-stats", "--max-children", "1").returncode == 0
    assert b"ms calc.x_add__mutmut_1" in mutmut(project, "print-time-estimates", "calc.x_add*").stdout
    stats = project / "mutants/mutmut-stats.json"
    before = stats.read_bytes()
    result = mutmut(project, "print-time-estimates")
    assert result.returncode == 1
    assert b"mutmut prepare" in result.stderr
    assert stats.read_bytes() == before

    assert mutmut(project, "prepare", "--max-children", "1").returncode == 0
    assert f"ms calc.x_{name}__mutmut_1".encode() in mutmut(project, "print-time-estimates").stdout
