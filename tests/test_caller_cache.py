"""Regression tests for caller verdicts after a callee changes (#597)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _run(project: Path) -> dict[str, int | None]:
    process = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=project,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    meta = project / "mutants/src/prices/total.py.meta"
    return json.loads(meta.read_text())["exit_code_by_key"]


@pytest.mark.parametrize("only_callers", [False, True])
def test_changed_callee_invalidates_transitive_callers(tmp_path: Path, only_callers: bool):
    package = tmp_path / "src/prices"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["src/prices"]\n' + ('only_mutate = ["*total.py"]\n' if only_callers else "")
    )
    (package / "total.py").write_text(
        "from prices.rates import shipping\n\n"
        "def discounted(value):\n    return shipping(value)\n\n"
        "def checkout(count):\n    return discounted(count * 5)\n"
    )
    callee = package / "rates.py"
    callee.write_text("def shipping(value):\n    return value + 2\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_total.py").write_text(
        "from prices.total import checkout\n\ndef test_one():\n    assert checkout(1) == 7\n"
    )

    original = _run(tmp_path)
    assert any("checkout" in name for name in original)
    assert any("discounted" in name for name in original)
    assert set(original.values()) == {1}

    # Restoring a source file from an archive can also restore its old mtime.
    timestamp = callee.stat().st_mtime_ns
    callee.write_text(callee.read_text().replace("value + 2", "7".ljust(9)))
    os.utime(callee, ns=(timestamp, timestamp))
    warm = _run(tmp_path)
    (tmp_path / "mutants").rename(tmp_path / "previous")
    cold = _run(tmp_path)
    assert set(cold.values()) == {0}
    assert warm == cold
