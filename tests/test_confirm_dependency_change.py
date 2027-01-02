"""``on_dependency_change = "confirm"`` tests on the kept stats before recollecting (#755)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import mutmut
from mutmut.__main__ import SourceFileMutationData
from mutmut.__main__ import _run
from mutmut.__main__ import status_by_exit_code
from mutmut.configuration import reset_config
from mutmut.state import reset_state

PROCESS_ISOLATIONS = ["fork", "forkserver", "spawn"]


def _write_config(
    *,
    process_isolation: str,
    on_dependency_change: str = "confirm",
    confirm_survivors: bool = False,
    extra: str = "",
) -> None:
    Path("pyproject.toml").write_text(
        "[tool.mutmut]\n"
        f'process_isolation = "{process_isolation}"\n'
        f'on_dependency_change = "{on_dependency_change}"\n'
        f"confirm_survivors = {'true' if confirm_survivors else 'false'}\n"
        'cache_invalidation_files = ["data.txt"]\n'
        f"{extra}",
        encoding="utf-8",
    )
    reset_config()
    reset_state()
    mutmut._reset_globals()


def _verdicts(path: str = "src/app/__init__.py") -> dict[str, str]:
    data = SourceFileMutationData(path=Path(path))
    data.load()
    return {name: status_by_exit_code[code] for name, code in data.exit_code_by_key.items()}


@pytest.mark.parametrize("process_isolation", PROCESS_ISOLATIONS)
def test_confirm_all_killed_skips_stats_and_refreshes_baseline(process_isolation, tmp_path, monkeypatch, capsys):
    if process_isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    monkeypatch.chdir(tmp_path)
    Path("src/app").mkdir(parents=True)
    Path("src/app/__init__.py").write_text("def add(x):\n    return x + 1\n", encoding="utf-8")
    Path("tests").mkdir()
    Path("tests/test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(1) == 2\n",
        encoding="utf-8",
    )
    Path("data.txt").write_text("v1\n", encoding="utf-8")

    _write_config(process_isolation=process_isolation)
    _run((), 2)
    assert set(_verdicts().values()) == {"killed"}
    capsys.readouterr()

    # Changing the watched file triggers confirm; every mutant is killed, so stats are not recollected.
    Path("data.txt").write_text("v2\n", encoding="utf-8")
    _write_config(process_isolation=process_isolation)
    _run((), 2)
    out = capsys.readouterr().out
    assert "testing on the kept stats: data.txt" in out
    assert "collecting the stats again" not in out
    assert set(_verdicts().values()) == {"killed"}

    # The baseline was refreshed, so a second run without changes tests nothing.
    _write_config(process_isolation=process_isolation)
    _run((), 2)
    out = capsys.readouterr().out
    assert "testing on the kept stats" not in out
    assert "Running clean tests" not in out
    assert "collecting the stats again" not in out


@pytest.mark.parametrize("process_isolation", PROCESS_ISOLATIONS)
def test_confirm_recollects_stats_in_fresh_process_and_refreshes_baseline(
    process_isolation, tmp_path, monkeypatch, capsys
):
    if process_isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    monkeypatch.chdir(tmp_path)
    Path("src/app").mkdir(parents=True)
    Path("src/app/__init__.py").write_text("def add(x):\n    return x + 1\n", encoding="utf-8")
    Path("tests").mkdir()
    # A cached helper hides calls if fresh stats run in the same process that already ran the tests.
    Path("tests/test_app.py").write_text(
        "from functools import lru_cache\n"
        "from pathlib import Path\n\n"
        "from app import add\n\n\n"
        "@lru_cache\n"
        "def _mode():\n"
        "    return Path('data.txt').read_text(encoding='utf-8').strip()\n\n\n"
        "def test_add():\n"
        "    if _mode() == 'on':\n"
        "        assert add(1) == 2\n",
        encoding="utf-8",
    )
    Path("data.txt").write_text("off\n", encoding="utf-8")

    _write_config(process_isolation=process_isolation)
    _run((), 2)
    assert set(_verdicts().values()) == {"no tests"}
    capsys.readouterr()

    # Flipping data.txt makes test_add call add(); fresh stats must run in a new process to see it.
    Path("data.txt").write_text("on\n", encoding="utf-8")
    _write_config(process_isolation=process_isolation)
    _run((), 2)
    out = capsys.readouterr().out
    assert "testing on the kept stats: data.txt" in out
    assert "collecting the stats again" in out
    assert set(_verdicts().values()) == {"killed"}

    # The baseline was refreshed, so a later unchanged run tests nothing.
    _write_config(process_isolation=process_isolation)
    _run((), 2)
    out = capsys.readouterr().out
    assert "testing on the kept stats" not in out
    assert "Running clean tests" not in out


@pytest.mark.parametrize("process_isolation", PROCESS_ISOLATIONS)
def test_confirm_keeps_confirm_survivors_in_second_pass(process_isolation, tmp_path, monkeypatch):
    if process_isolation != "spawn" and sys.platform == "win32":
        pytest.skip("fork is not available on Windows")
    monkeypatch.chdir(tmp_path)
    Path("src/app").mkdir(parents=True)
    Path("src/app/__init__.py").write_text(
        "def answer():\n    return 6 * 7\n\n\ndef extra(x):\n    return x + 1\n",
        encoding="utf-8",
    )
    Path("tests").mkdir()
    Path("tests/conftest.py").write_text(
        "from pathlib import Path\n\n"
        "import pytest\n\n"
        "from app import answer\n\n\n"
        "@pytest.fixture(scope='session')\n"
        "def the_answer():\n"
        "    if Path('data.txt').read_text(encoding='utf-8').strip() == 'on':\n"
        "        return answer()\n"
        "    return 42\n",
        encoding="utf-8",
    )
    Path("tests/test_first.py").write_text(
        "from app import extra\n\n\n"
        "def test_has_answer(the_answer):\n"
        "    assert the_answer\n\n\n"
        "def test_extra():\n"
        "    assert extra(1) == 2\n",
        encoding="utf-8",
    )
    Path("tests/test_second.py").write_text(
        "def test_the_answer(the_answer):\n    assert the_answer == 42\n",
        encoding="utf-8",
    )
    Path("data.txt").write_text("off\n", encoding="utf-8")

    _write_config(process_isolation=process_isolation, confirm_survivors=True)
    _run((), 2)

    Path("data.txt").write_text("on\n", encoding="utf-8")
    _write_config(process_isolation=process_isolation, confirm_survivors=True)
    _run((), 2)

    answer_verdicts = {k: v for k, v in _verdicts().items() if k.startswith("app.x_answer__mutmut_")}
    assert answer_verdicts
    assert set(answer_verdicts.values()) == {"killed"}


def test_confirm_does_not_recollect_for_mutants_caught_by_type_checker(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("src/app").mkdir(parents=True)
    Path("src/app/__init__.py").write_text("def add(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    Path("tests").mkdir()
    Path("tests/test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(1) == 2\n",
        encoding="utf-8",
    )
    Path("data.txt").write_text("v1\n", encoding="utf-8")

    caught = {"app.x_add__mutmut_2": SimpleNamespace(error=SimpleNamespace(error_description="rejected"))}
    monkeypatch.setattr(mutmut.__main__, "filter_mutants_with_type_checker", lambda: caught)

    extra = 'type_check_command = ["mypy"]\n'
    _write_config(process_isolation="spawn", extra=extra)
    _run((), 2)
    assert _verdicts()["app.x_add__mutmut_2"] == "caught by type check"
    capsys.readouterr()

    Path("data.txt").write_text("v2\n", encoding="utf-8")
    _write_config(process_isolation="spawn", extra=extra)
    _run((), 2)
    out = capsys.readouterr().out
    assert "testing on the kept stats: data.txt" in out
    assert "collecting the stats again" not in out
    assert _verdicts()["app.x_add__mutmut_2"] == "caught by type check"
