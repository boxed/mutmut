import json
import os
import subprocess
import sys


def test_mutant_that_breaks_a_pytest_hook_is_a_pytest_error(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    (tmp_path / "src" / "calc.py").write_text("def one():\n    return 1\n")
    (tmp_path / "tests" / "conftest.py").write_text(
        "from calc import one\n\ndef pytest_runtest_logreport(report):\n"
        "    if report.when == 'call' and report.passed and one() != 1:\n        raise RuntimeError('broken hook')\n"
    )
    (tmp_path / "tests" / "test_calc.py").write_text("from calc import one\n\ndef test_one():\n    assert one() > 0\n")

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1", "--exit-code"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert result.returncode == 32, result.stdout + result.stderr
    meta = json.loads((tmp_path / "mutants" / "src" / "calc.py.meta").read_text(encoding="utf-8"))
    assert meta["exit_code_by_key"] == {"calc.x_one__mutmut_1": 3}
    assert "🚨 1" in result.stdout
