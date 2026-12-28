from dataclasses import fields

from mutmut.stats import Stat
from mutmut.stats import _format


def make_stat(**counts: int) -> Stat:
    return Stat(**{field.name: counts.get(field.name, 0) for field in fields(Stat)})


def test_progress_line_without_segfaults():
    line = _format(make_stat(total=5, not_checked=1, killed=3, survived=1))

    assert line == "4/5  🎉 3 🫥 0  ⏰ 0  🤔 0  🙁 1  🔇 0  🧙 0"


def test_progress_line_shows_segfaults_when_there_are_any():
    line = _format(make_stat(total=5, killed=3, survived=1, segfault=1))

    assert line == "5/5  🎉 3 🫥 0  ⏰ 0  🤔 0  🙁 1  🔇 0  🧙 0  💥 1"


def test_progress_line_shows_pytest_errors_when_there_are_any():
    line = _format(make_stat(total=5, killed=3, survived=1, pytest_error=1))

    assert line == "5/5  🎉 3 🫥 0  ⏰ 0  🤔 0  🙁 1  🔇 0  🧙 0  🚨 1"
