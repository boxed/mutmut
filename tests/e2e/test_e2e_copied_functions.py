import json
import os
import subprocess
import sys
from pathlib import Path


def test_changed_copied_callee_retests_only_the_caller(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\nonly_mutate = ["src/caller.py"]\n')
    (source / "caller.py").write_text(
        "from helper import adjust, other\n"
        "def total(x): return adjust(x + 1)\n"
        "def independent(x): return other(x + 1)\n"
    )
    helper = source / "helper.py"
    helper.write_text("def adjust(value=0): return value + 2\ndef other(x): return x\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_calls.py").write_text(
        "from caller import total, independent\n"
        "def test_total(): assert total(4) == 7\n"
        "def test_independent(): assert independent(4) == 5\n"
    )
    generated = tmp_path / "mutants"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))

    def run():
        result = subprocess.run(
            [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (generated / "src/helper.py").read_bytes() == helper.read_bytes()
        assert not (generated / "src/helper.py.meta").exists()
        verdicts = json.loads((generated / "src/caller.py.meta").read_text())["exit_code_by_key"]
        return {key: value for key, value in verdicts.items() if ".x_total__" in key}, result.stdout

    first, _ = run()
    assert first and set(first.values()) == {1}
    helper.write_text("def adjust(value=0): return 7\ndef other(x): return x\n")
    warm, output = run()
    generated.rename(tmp_path / "previous")
    cold, _ = run()
    assert cold.keys() == first.keys() and set(cold.values()) == {0}
    assert warm == cold
    assert f"Re-testing {len(first)} mutant(s) whose tests reach changed functions" in output


def test_copied_helper_hits_do_not_mask_uncovered_mutants(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\nonly_mutate = ["src/caller.py"]\n')
    (source / "caller.py").write_text("def c(x): return x + 1\n")
    (source / "helper.py").write_text("def h(x): return x\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("from helper import h\n\ndef test_h(): assert h(1) == 1\n")
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert result.returncode == 1
    assert "could not find any test case for any mutant" in result.stdout
    assert "tests recorded trampoline hits but none match any mutant key" not in result.stdout
