import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("history", ["rerun", "prepare", "also_copy", "added"])
def test_rerun_reads_the_current_watched_file(tmp_path: Path, history: str):
    package = tmp_path / "src/pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def answer():\n    return 10\n")
    source = package / "value.txt"
    if history != "added":
        source.write_text("10")
    paths = 'source_paths = ["src"]'
    if history == "also_copy":
        paths = 'source_paths = ["src/pkg/__init__.py"]\nalso_copy = ["src/pkg/value.txt"]'
    (tmp_path / "pyproject.toml").write_text(f"""[tool.mutmut]
{paths}
cache_invalidation_files = ["src/pkg/value.txt"]
on_dependency_change = "rerun"
use_git_change_detection = false
mutate_only_covered_lines = true
""")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_answer.py").write_text("""import os
from pathlib import Path
import pkg

def test_answer():
    path = Path(pkg.__file__).with_name("value.txt")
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
    staged = tmp_path / "mutants/src/pkg/value.txt"
    if history == "prepare":
        # Stats will record 11, but the worker will read a test's edit to the copy.
        source.write_text("11")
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
    mtime = source.stat().st_mtime_ns if source.exists() else None
    source.write_text("11")
    if mtime is not None:
        os.utime(source, ns=(mtime, mtime))
    if history == "also_copy":
        # The copy already matches, but the cached verdict still belongs to 10.
        staged.write_text("11")
        run("prepare", "--no-stats")
    if history in ("added", "also_copy"):
        # A lost stats file can leave previously decided mutants in place.
        (tmp_path / "mutants/mutmut-stats.json").write_text("{")
        assert not worker.exists()

    run("run", "--exit-code", expected=2)
    assert coverage.read_text() == worker.read_text() == "11"
    worker.unlink()
    run("run", "--exit-code", expected=2)
    assert not worker.exists()
