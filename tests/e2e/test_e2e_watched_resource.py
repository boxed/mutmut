import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "history", ["rerun", "prepare", "also_copy", "added", "legacy", "switch", "interrupted", "restored"]
)
def test_rerun_reads_the_current_watched_file(tmp_path: Path, history: str):
    package = tmp_path / "src/pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def answer():\n    return 10\n")
    (tmp_path / "tests").mkdir()
    resource = Path("tests/value.txt" if history == "restored" else "src/pkg/value.txt")
    source = tmp_path / resource
    if history != "added":
        source.write_text("10")
    paths = 'source_paths = ["src"]'
    if history == "also_copy":
        paths = 'source_paths = ["src/pkg/__init__.py"]\nalso_copy = ["src/pkg/value.txt"]'
    config = tmp_path / "pyproject.toml"
    config.write_text(f"""[tool.mutmut]
{paths}
cache_invalidation_files = ["{resource.parent.as_posix()}/*.txt"]
on_dependency_change = "rerun"
use_git_change_detection = false
mutate_only_covered_lines = true
""")
    (tmp_path / "tests/test_answer.py").write_text(f"""import os
from pathlib import Path
import pkg

def test_answer():
    path = Path("{resource.as_posix()}")
    value = path.read_text() if path.is_file() else "10"
    phase = os.getenv("MUTANT_UNDER_TEST")
    if phase == "mutant_generation":
        Path("../coverage-value").write_text(value)
    if phase == "pkg.x_answer__mutmut_1":
        Path("../worker-value").write_text(value)
    assert pkg.answer() <= int(value)
""")

    def run(*args: str, expected: int = 0):
        result = subprocess.run([sys.executable, "-m", "mutmut", *args, "--max-children", "1"], cwd=tmp_path)
        assert result.returncode == expected

    worker = tmp_path / "worker-value"
    coverage = tmp_path / "coverage-value"
    staged = tmp_path / "mutants" / resource
    other = package / "other.txt"
    if history == "restored":
        # tests/ is copied every run. A verdict reached while the file is missing
        # must not be reused if the same bytes come back.
        source.write_text("11")
        run("run", "--exit-code", expected=2)
        assert worker.read_text() == "11"
        worker.unlink()
        source.unlink()
    if history in ("prepare", "legacy", "switch", "interrupted"):
        # Stats will record 11, but the worker will read a test's edit to the copy.
        source.write_text("11")
        if history == "interrupted":
            other.write_text("11")
        run("prepare", "--no-stats")
        staged.write_text("10")
    run("run", "--exit-code")
    assert coverage.read_text() == worker.read_text() == "10"
    worker.unlink()
    coverage.unlink()

    if history == "prepare":
        # Pruning the copy leaves the stats and the old verdict in place.
        source.unlink()
        run("prepare", "--no-stats")
        assert not staged.exists()
    elif history == "legacy":
        # Before copy tracking, both files and stats could agree while the verdict was stale.
        staged.write_text("11")
        index = tmp_path / "mutants/mutmut-sources.json"
        data = json.loads(index.read_text())
        data.pop("resources", None)
        index.write_text(json.dumps(data))
    elif history == "switch":
        # A temporary also_copy overwrites the edit without changing the final config or source.
        original = config.read_text()
        config.write_text(original + 'also_copy = ["src/pkg/value.txt"]\n')
        run("prepare", "--no-stats")
        config.write_text(original)
    elif history == "interrupted":
        # Stop after one of two writes, before the batch can save the completed copies.
        source.write_text("12")
        other.write_text("12")
        interrupt_copy(tmp_path)
        assert sum(p.read_text() == "12" for p in staged.parent.glob("*.txt")) == 1
        other.write_text("11")
    mtime = source.stat().st_mtime_ns if source.exists() else None
    source.write_text("11")
    if mtime is not None:
        os.utime(source, ns=(mtime, mtime))
    if history == "also_copy":
        # The copy already matches, but the cached verdict still belongs to 10.
        staged.write_text("11")
        run("prepare", "--no-stats")
    if history in ("added", "also_copy", "restored"):
        # A lost stats file can leave previously decided mutants in place.
        (tmp_path / "mutants/mutmut-stats.json").write_text("{")
        assert not worker.exists()

    run("run", "--exit-code", expected=2)
    assert coverage.read_text() == worker.read_text() == "11"
    worker.unlink()
    if history == "also_copy":
        # An edit to a disposable copy must be reset without rerunning the mutant.
        staged.write_text("99")
    run("run", "--exit-code", expected=2)
    assert not worker.exists()
    assert staged.read_text() == "11"
    if history == "interrupted":
        assert staged.with_name("other.txt").read_text() == "11"


def interrupt_copy(tmp_path: Path):
    script = """import os
from mutmut.__main__ import cli
from mutmut.utils import file_utils

copy = file_utils._copy_file
def stop(src, dst):
    copy(src, dst)
    if str(src).endswith(".txt"):
        os._exit(86)

file_utils._copy_file = stop
cli()
"""
    result = subprocess.run([sys.executable, "-c", script, "prepare", "--no-stats"], cwd=tmp_path)
    assert result.returncode == 86
