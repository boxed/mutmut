import json
import os
import subprocess
import sys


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

    def run():
        result = subprocess.run(
            [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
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

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert result.returncode == 1
    assert "could not find any test case for any mutant" in result.stdout
    assert "tests recorded trampoline hits but none match any mutant key" not in result.stdout


def test_active_profiler_does_not_stop_the_run(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\nonly_mutate = ["src/caller.py"]\n')
    (tmp_path / "src" / "caller.py").write_text("from helper import h\n\ndef c(x): return h(x) + 1\n")
    (tmp_path / "src" / "helper.py").write_text("def h(x): return x\n")
    (tmp_path / "tests" / "conftest.py").write_text(
        "import sys\n\ndef pytest_configure(config):\n    sys.setprofile(lambda *args: None)\n"
    )
    (tmp_path / "tests" / "test_a.py").write_text("from caller import c\n\ndef test_c(): assert c(1) == 2\n")

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=90,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    # sys.monitoring, which mutmut uses from Python 3.12 on, works next to a profiler.
    warned = "Warning: a profiler was active during the stats run" in result.stdout
    assert warned == (sys.version_info < (3, 12))
