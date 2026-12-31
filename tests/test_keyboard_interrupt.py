"""A mutant that raises KeyboardInterrupt is killed, a mutant that the user interrupts has no result (#758)."""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from mutmut.stats import status_by_exit_code

not_on_windows = pytest.mark.skipif(sys.platform == "win32", reason="fork is not available on Windows")
COMMAND = [sys.executable, "-m", "mutmut", "run", "--max-children", "2"]
ENV = {**{k: v for k, v in os.environ.items() if k != "MUTANT_UNDER_TEST"}, "PYTHONIOENCODING": "utf-8"}


def _write_project(path, *, code, test, isolation):
    for name, content in {
        "src/shop/__init__.py": code,
        "tests/test_shop.py": test,
        "pyproject.toml": f'[tool.mutmut]\nsource_paths = ["src/"]\nprocess_isolation = {isolation}\n',
    }.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content, encoding="utf-8")


def _statuses(path):
    meta = json.loads((path / "mutants/src/shop/__init__.py.meta").read_text(encoding="utf-8"))
    return [status_by_exit_code[exit_code] for exit_code in meta["exit_code_by_key"].values()]


@pytest.mark.parametrize(
    "isolation",
    [
        pytest.param('"fork"', marks=not_on_windows),
        pytest.param('"forkserver"', marks=not_on_windows),
        '"spawn"',
        '"spawn"\nspawn_mutants_per_worker = 20',
    ],
    ids=["fork", "forkserver", "spawn", "warm spawn"],
)
def test_a_mutant_that_raises_keyboard_interrupt_is_killed(tmp_path, isolation):
    _write_project(
        tmp_path,
        code='def answer(word):\n    if word == "quit":\n        raise KeyboardInterrupt\n    return word\n',
        test='from shop import answer\n\n\ndef test_answer():\n    assert answer("go") == "go"\n',
        isolation=isolation,
    )
    result = subprocess.run(COMMAND, cwd=tmp_path, env=ENV, capture_output=True, encoding="utf-8", timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
    # == became !=, and the two mutants of the string
    assert _statuses(tmp_path) == ["killed", "survived", "survived"]
    assert "3/3  🎉 1 🫥 0  ⏰ 0  🤔 0  🙁 2 " in result.stdout


@not_on_windows
@pytest.mark.parametrize("isolation", ['"fork"', '"forkserver"', '"spawn"'])
def test_mutants_being_tested_at_ctrl_c_are_not_checked(tmp_path, isolation):
    """Pytest gives them the same exit code, so mutmut must not store it."""
    # Every mutant changes a return value that no test checks, so none can be killed
    functions = "".join(f"\n\ndef f{i}():\n    wait()\n    return {i}\n" for i in range(8))
    tests = "".join(f"\n\ndef test_{i}():\n    shop.f{i}()\n" for i in range(8))
    _write_project(
        tmp_path,
        code=f"import functools\nimport time\n\nwait = functools.partial(time.sleep, 0.2)\n{functions}",
        test=f"import shop\n{tests}",
        isolation=isolation,
    )
    # A shell makes its background jobs ignore SIGINT, and then the workers of this test would too
    program = (
        "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); import mutmut.__main__ as m; m.cli()"
    )
    command = [sys.executable, "-c", program, *COMMAND[3:]]
    output = tmp_path / "output.txt"
    with open(output, "w", encoding="utf-8") as f:
        process = subprocess.Popen(command, cwd=tmp_path, env=ENV, stdout=f, stderr=f, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while "Running mutation testing" not in output.read_text(encoding="utf-8"):
            assert process.poll() is None and time.monotonic() < deadline, output.read_text(encoding="utf-8")
            time.sleep(0.05)
        time.sleep(0.3)
        os.killpg(process.pid, signal.SIGINT)  # as a terminal does: mutmut and its workers all get it
        process.wait(30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)

    assert "Stopping..." in output.read_text(encoding="utf-8")
    if not (tmp_path / "mutants/src/shop/__init__.py.meta").read_text(encoding="utf-8"):
        pytest.skip("Ctrl-C came while mutmut was writing the results, which leaves an empty file")
    statuses = _statuses(tmp_path)
    assert len(statuses) == 8
    assert "not checked" in statuses
    assert set(statuses) <= {"not checked", "survived"}
