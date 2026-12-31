"""``mutmut prepare`` does what ``mutmut run`` does before it tests the mutants, and stops there (#753)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE = "src/prepared_app/__init__.py"
TEST = "tests/test_prepared_app.py"
NAMES = ["prepared_app.x_add__mutmut_1", "prepared_app.x_is_big__mutmut_1", "prepared_app.x_is_big__mutmut_2"]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Every run of a test adds a line to ``runs.txt``, with the mutant that was active."""
    for name, content in {
        SOURCE: "def add(a, b):\n    return a + b\n\n\ndef is_big(n):\n    return n > 10\n",
        TEST: (
            "import os\n\nfrom prepared_app import add, is_big\n\n\n"
            "def log():\n"
            f"    with open({str(tmp_path / 'runs.txt')!r}, 'a') as f:\n"
            "        f.write(os.environ['MUTANT_UNDER_TEST'] + '\\n')\n\n\n"
            "def test_add():\n    log()\n    assert add(1, 2) == 3\n\n\n"
            "def test_is_big():\n    log()\n    assert is_big(20)\n"
        ),
        "pyproject.toml": '[tool.mutmut]\nsource_paths = ["src/"]\n',
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(content, encoding="utf-8")
    return tmp_path


def _mutmut(project: Path, *args: str, exit_code: int = 0) -> str:
    env = {key: value for key, value in os.environ.items() if key != "MUTANT_UNDER_TEST"}
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", *args],
        cwd=project,
        env={**env, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    return result.stdout


def _results(project: Path) -> dict[str, int | None]:
    meta = json.loads((project / "mutants" / f"{SOURCE}.meta").read_text(encoding="utf-8"))
    results: dict[str, int | None] = meta["exit_code_by_key"]
    return results


def _runs(project: Path) -> list[str]:
    """The active mutant of every test run since the last call."""
    path = project / "runs.txt"
    if not path.exists():
        return []
    runs = path.read_text().splitlines()
    path.unlink()
    return runs


def _edit(project: Path, name: str, old: str, new: str) -> None:
    source = (project / name).read_text(encoding="utf-8")
    assert old in source
    (project / name).write_text(source.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize("isolation", ["fork", "forkserver", "spawn"])
def test_prepare_tests_no_mutant_and_run_uses_what_it_saved(project, isolation):
    if isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    _edit(project, "pyproject.toml", "[tool.mutmut]\n", f'[tool.mutmut]\nprocess_isolation = "{isolation}"\n')

    output = _mutmut(project, "prepare")

    assert "3 mutants, 3 of them not checked" in output
    assert _runs(project) == ["stats", "stats"]
    assert _results(project) == dict.fromkeys(NAMES)

    _mutmut(project, "run")

    assert "stats" not in _runs(project)
    assert _results(project) == dict(zip(NAMES, [1, 0, 0], strict=True))


def test_without_stats_no_test_runs(project):
    _edit(project, TEST, "== 3", "== 4")  # so the stats could not be collected

    output = _mutmut(project, "prepare", "--no-stats")

    assert "3 mutants, 3 of them not checked" in output
    assert _runs(project) == []
    assert not (project / "mutants" / "mutmut-stats.json").exists()
    listed = _mutmut(project, "results", "--all", "true")
    assert [line.split(":")[0].strip() for line in listed.splitlines() if "not checked" in line] == NAMES


def test_prepare_fails_when_the_stats_cannot_be_collected(project):
    _edit(project, TEST, "== 3", "== 4")

    assert "failed to collect stats" in _mutmut(project, "prepare", exit_code=1)


@pytest.mark.parametrize("args", [["prepare"], ["prepare", "--no-stats"]], ids=" ".join)
def test_prepare_keeps_the_results_of_unchanged_code(project, args):
    _mutmut(project, "run")
    results = _results(project)
    _runs(project)

    assert "3 mutants, 0 of them not checked" in _mutmut(project, *args)
    assert _results(project) == results

    _edit(project, SOURCE, "a + b", "b + a")

    assert "3 mutants, 1 of them not checked" in _mutmut(project, *args)
    assert _results(project) == {**results, NAMES[0]: None}
    _runs(project)

    _mutmut(project, "run")

    assert _results(project) == results
    assert {run for run in _runs(project) if "__mutmut_" in run} == {NAMES[0]}
