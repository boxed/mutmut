"""A test with a non-ASCII parametrized ID must be found again when mutmut runs it against a mutant."""

import json
import os
import subprocess
import sys

import pytest

ISOLATIONS = ["spawn"] if sys.platform == "win32" else ["fork", "forkserver", "spawn"]


@pytest.mark.parametrize("isolation", ISOLATIONS)
def test_non_ascii_parametrize_ids_get_the_same_node_ids_in_every_run(tmp_path, isolation):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.mutmut]\nsource_paths = ["src"]\nprocess_isolation = "{isolation}"\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "calc.py").write_text("def one():\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_calc.py").write_text(
        "import pytest\n"
        "from calc import one\n\n"
        "@pytest.mark.parametrize('label', ['café', 'naïve'], ids=str)\n"
        "def test_one(label):\n"
        "    assert one() >= 1\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    meta = json.loads((tmp_path / "mutants" / "src" / "calc.py.meta").read_text(encoding="utf-8"))
    assert meta["exit_code_by_key"] == {"calc.x_one__mutmut_1": 0}
