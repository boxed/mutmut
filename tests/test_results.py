import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from mutmut.__main__ import cli


@pytest.mark.parametrize(
    ("args", "expected_output"),
    [
        ([], "    foo.x_foo__mutmut_2: survived\n"),
        (["--all"], "    foo.x_foo__mutmut_1: killed\n    foo.x_foo__mutmut_2: survived\n"),
        (["--all", "true"], "    foo.x_foo__mutmut_1: killed\n    foo.x_foo__mutmut_2: survived\n"),
        (["--all", "false"], "    foo.x_foo__mutmut_2: survived\n"),
    ],
)
def test_results_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], expected_output: str) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mutants").mkdir()
    (tmp_path / "foo.py").write_text("def foo():\n    return 1\n")
    (tmp_path / "pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["foo.py"]\n')
    (tmp_path / "mutants" / "foo.py.meta").write_text(
        json.dumps(
            {
                "exit_code_by_key": {"foo.x_foo__mutmut_1": 1, "foo.x_foo__mutmut_2": 0},
                "hash_by_function_name": {},
                "type_check_error_by_key": {},
                "durations_by_key": {},
                "estimated_durations_by_key": {},
            }
        )
    )

    result = CliRunner().invoke(cli, ["results", *args])

    assert result.exit_code == 0, result.output
    assert result.output == expected_output
