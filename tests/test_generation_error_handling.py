import os
import shutil
import signal
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

import mutmut.__main__
from mutmut.__main__ import InvalidGeneratedSyntaxException
from mutmut.__main__ import MutantGenerationWorkerDiedException
from mutmut.__main__ import create_file_mutants
from mutmut.__main__ import create_mutants
from mutmut.configuration import config

source_dir = Path(__file__).parent / "data" / "test_generation"
source_dir = source_dir.relative_to(Path.cwd())


def test_mutant_generation_raises_exception_on_invalid_syntax(monkeypatch):
    mutmut._reset_globals()

    shutil.rmtree("mutants", ignore_errors=True)

    source_files = [
        source_dir / "valid_syntax_1.py",
        source_dir / "valid_syntax_2.py",
        source_dir / "valid_syntax_3.py",
        source_dir / "valid_syntax_4.py",
        source_dir / "invalid_syntax.py",
    ]
    monkeypatch.setattr(mutmut.__main__, "walk_source_files", lambda: source_files)
    monkeypatch.setattr(config(), "should_mutate", lambda _path: True)

    # should raise an exception, because we copy the invalid_syntax.py file and then verify
    # if it is valid syntax
    with pytest.raises(InvalidGeneratedSyntaxException) as excinfo:
        # should raise a warning, because libcst is not able to parse invalid_syntax.py
        with pytest.warns(SyntaxWarning):
            create_mutants(max_children=2)
    assert "invalid_syntax.py" in str(excinfo.value)


def test_unchanged_and_not_mutated_files_start_no_worker_process(monkeypatch):
    """Under the spawn start method, the only one on Windows, each worker is a new interpreter."""
    mutmut._reset_globals()

    shutil.rmtree("mutants", ignore_errors=True)

    source_files = [source_dir / f"valid_syntax_{i}.py" for i in range(1, 5)]
    monkeypatch.setattr(mutmut.__main__, "walk_source_files", lambda: source_files)
    monkeypatch.setattr(config(), "should_mutate", lambda _path: True)
    stats = create_mutants(max_children=2)
    assert (stats.mutated, stats.unmodified, stats.ignored) == (4, 0, 0)
    function_hashes = dict(mutmut.__main__.state().current_function_hashes)
    assert function_hashes

    # a file changed since its mutants were made still goes to a worker
    older = os.path.getmtime(source_files[0]) - 10
    os.utime(Path("mutants") / source_files[0], (older, older))
    stats = create_mutants(max_children=2)
    assert (stats.mutated, stats.unmodified, stats.ignored) == (1, 3, 0)

    monkeypatch.setattr(mutmut.__main__, "ProcessPoolExecutor", None)
    mutmut.__main__.state().current_function_hashes.clear()
    stats = create_mutants(max_children=2)
    assert (stats.mutated, stats.unmodified, stats.ignored) == (0, 4, 0)
    assert mutmut.__main__.state().current_function_hashes == function_hashes

    monkeypatch.setattr(config(), "should_mutate", lambda path: path != source_files[3])
    stats = create_mutants(max_children=2)
    assert (stats.mutated, stats.unmodified, stats.ignored) == (0, 3, 1)


@contextmanager
def fail_after(seconds: int):
    def on_timeout(signum, frame):
        raise TimeoutError(f"still running after {seconds}s")

    previous_handler = signal.signal(signal.SIGALRM, on_timeout)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)


def create_file_mutants_or_get_killed(path: Path, *, check_up_to_date: bool = True):
    # Runs in a worker process. Die the way the kernel kills a process that uses too much memory.
    if path.name == "valid_syntax_3.py":
        os.kill(os.getpid(), signal.SIGKILL)
    return create_file_mutants(path, check_up_to_date=check_up_to_date)


@pytest.mark.skipif(sys.platform == "win32", reason="Uses SIGALRM and SIGKILL, which Windows lacks")
def test_mutant_generation_fails_when_a_worker_dies(monkeypatch):
    mutmut._reset_globals()

    shutil.rmtree("mutants", ignore_errors=True)

    source_files = [
        source_dir / "valid_syntax_1.py",
        source_dir / "valid_syntax_2.py",
        source_dir / "valid_syntax_3.py",
        source_dir / "valid_syntax_4.py",
    ]
    monkeypatch.setattr(mutmut.__main__, "walk_source_files", lambda: source_files)
    monkeypatch.setattr(mutmut.__main__, "create_file_mutants", create_file_mutants_or_get_killed)
    monkeypatch.setattr(config(), "should_mutate", lambda _path: True)

    # used to wait forever for the result of the killed worker
    with fail_after(30), pytest.raises(MutantGenerationWorkerDiedException) as excinfo:
        create_mutants(max_children=2)
    assert "valid_syntax_3.py" in str(excinfo.value)
    assert "--max-children" in str(excinfo.value)
