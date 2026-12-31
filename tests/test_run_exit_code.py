import pytest
from click.testing import CliRunner

import mutmut.__main__
from mutmut.__main__ import cli
from mutmut.stats import run_exit_code
from mutmut.stats import run_exit_code_by_status
from mutmut.stats import status_by_exit_code


@pytest.mark.parametrize(
    "exit_codes, expected",
    [
        ([], 0),
        ([1], 0),  # killed
        ([37], 0),  # caught by type check
        ([34], 0),  # skipped
        ([0], 2),  # survived
        ([33], 2),  # no tests
        ([5], 2),  # no tests, from pytest
        ([36], 4),  # timeout
        ([-24, 24, 152, 255], 4),  # timeout from SIGXCPU or the wall clock
        ([35], 8),  # suspicious
        ([99], 8),  # an exit code mutmut doesn't know is suspicious
        ([-11], 16),  # segfault
        ([-9], 16),
        ([3], 32),  # pytest error
        ([None], 1),  # not checked
        ([2], 0),  # killed, by a KeyboardInterrupt
        ([1, 0, 36], 6),
        ([0, 33, 0], 2),
        ([1, 0, 36, 35, -11, 3, None], 63),
    ],
)
def test_run_exit_code(exit_codes, expected):
    assert run_exit_code(exit_codes, interrupted=False) == expected


def test_run_exit_code_when_interrupted():
    assert run_exit_code([], interrupted=True) == 1
    assert run_exit_code([1, 1], interrupted=True) == 1
    assert run_exit_code([1, 0], interrupted=True) == 3


def test_run_exit_code_covers_every_status():
    assert set(run_exit_code_by_status) == set(status_by_exit_code.values())


@pytest.mark.parametrize("code", [0, 2, 6, 63])
def test_run_exits_with_the_code_only_with_exit_code_flag(monkeypatch, code):
    calls = []

    def fake_run(mutant_names, max_children):
        calls.append((tuple(mutant_names), max_children))
        return code

    monkeypatch.setattr(mutmut.__main__, "_run", fake_run)

    assert CliRunner().invoke(cli, ["run", "--max-children", "3", "my_lib.*"]).exit_code == 0
    result = CliRunner().invoke(cli, ["run", "--exit-code", "--max-children", "3", "my_lib.*"])
    assert result.exit_code == code, result.output
    assert calls == [(("my_lib.*",), 3), (("my_lib.*",), 3)]
