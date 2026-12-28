import json
import os
import subprocess
import sys

import pytest
from inline_snapshot import snapshot

from tests.e2e.e2e_utils import run_mutmut_on_project


def test_mutate_only_covered_lines_result_snapshot():
    assert run_mutmut_on_project("mutate_only_covered_lines") == snapshot(
        {
            "mutants/src/mutate_only_covered_lines/__init__.py.meta": {
                "mutate_only_covered_lines.x_hello_mutate_only_covered_lines__mutmut_1": 1,
                "mutate_only_covered_lines.x_hello_mutate_only_covered_lines__mutmut_2": 1,
                "mutate_only_covered_lines.x_hello_mutate_only_covered_lines__mutmut_3": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_1": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_2": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_3": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_4": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_5": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_6": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_7": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_8": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_9": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_10": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_11": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_12": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_13": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_14": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_15": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_16": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_17": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_18": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_19": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_20": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_21": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_22": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_23": 0,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_24": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_25": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_26": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_27": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_28": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_29": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_30": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_31": 1,
                "mutate_only_covered_lines.x_mutate_only_covered_lines_multiline__mutmut_32": 1,
            },
            "mutants/src/mutate_only_covered_lines/exclude_me.py.meta": {
                "mutate_only_covered_lines.exclude_me.x_excluded_branch__mutmut_1": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_branch__mutmut_2": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_branch__mutmut_3": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_by_coverage_config__mutmut_1": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_by_coverage_config__mutmut_2": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_1": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_2": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_3": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_4": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_5": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_6": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_7": 1,
                "mutate_only_covered_lines.exclude_me.x_excluded_case__mutmut_8": 1,
            },
            "mutants/src/mutate_only_covered_lines/omit_me.py.meta": {},
        }
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Forking not supported on Windows")
def test_mutate_only_covered_lines_includes_forked_children(tmp_path):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "tests").mkdir()
    (project / "src" / "age.py").write_text(
        "def native(age):\n    return age >= 18\n\ndef child_only(age):\n    return age >= 18\n"
    )
    (project / "tests" / "test_age.py").write_text(
        "import os\n"
        "from age import native, child_only\n"
        "\n"
        "def test_age():\n"
        "    assert native(20)\n"
        "    pid = os.fork()\n"
        "    if not pid:\n"
        "        os._exit(0 if child_only(18) else 1)\n"
        "    assert os.waitpid(pid, 0)[1] == 0\n"
    )
    (project / "pyproject.toml").write_text(
        "[tool.mutmut]\n"
        'source_paths = ["src"]\n'
        "mutate_only_covered_lines = true\n"
        "\n"
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["src"]\n'
    )

    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "1"],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    meta = json.loads((project / "mutants" / "src" / "age.py.meta").read_text(encoding="utf-8"))
    assert set(meta["exit_code_by_key"]) == {
        "age.x_child_only__mutmut_1",
        "age.x_child_only__mutmut_2",
        "age.x_native__mutmut_1",
        "age.x_native__mutmut_2",
    }
