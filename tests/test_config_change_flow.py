"""Mutant generation like in `mutmut run`: changes to the source or config between runs."""

import os
import time
from pathlib import Path

import pytest

from mutmut.__main__ import MutantGenerationStats
from mutmut.__main__ import _mutant_filters_changed
from mutmut.__main__ import create_mutants
from mutmut.configuration import reset_config
from mutmut.mutation import source_index
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.source_index import digest_of_source
from mutmut.state import reset_state
from mutmut.stats import save_stats
from mutmut.utils.file_utils import copy_src_dir

SOURCE = Path("src/mymod.py")


@pytest.fixture(autouse=True)
def fresh_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    SOURCE.parent.mkdir()
    SOURCE.write_text("def foo():\n    return 1 + 2\n")
    # older than the mutants on any file system
    a_minute_ago = time.time() - 60
    os.utime(SOURCE, (a_minute_ago, a_minute_ago))


def _generate(config: str = "") -> tuple[MutantGenerationStats, int]:
    """Generate the mutants and save the stats, like `mutmut run`. Return what was done and the number of mutants."""
    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config}\n')
    reset_config()
    copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    stats = create_mutants(max_children=1)
    save_stats()

    data = SourceFileMutationData(path=SOURCE)
    data.load()
    return stats, len(data.exit_code_by_key)


def _edit_with_the_old_mtime() -> None:
    """Change the source, which then has one mutant, but neither its size nor its mtime."""
    before = SOURCE.stat()
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (SOURCE.stat().st_size, SOURCE.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)


@pytest.fixture
def hashed(monkeypatch):
    """The contents hashed to find out whether a source file changed."""
    contents = []

    def digest(content):
        contents.append(content)
        return digest_of_source(content)

    monkeypatch.setattr(source_index, "digest_of_source", digest)
    return contents


@pytest.mark.usefixtures("project")
def test_unchanged_config_keeps_the_mutants():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("config", ["", "check_only_ctime = true"])
def test_edit_with_the_old_mtime_regenerates_the_mutants(config):
    assert _generate(config) == (MutantGenerationStats(mutated=1), 3)
    _edit_with_the_old_mtime()
    assert _generate(config) == (MutantGenerationStats(mutated=1), 1)
    assert _generate(config) == (MutantGenerationStats(unmodified=1), 1)


@pytest.mark.usefixtures("project")
def test_source_files_are_hashed_unless_only_the_ctime_is_checked(hashed):
    _generate()
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)
    assert hashed == [SOURCE.read_bytes()]

    assert _generate("check_only_ctime = true") == (MutantGenerationStats(unmodified=1), 3)
    assert len(hashed) == (2 if os.name == "nt" else 1)


@pytest.mark.usefixtures("project")
@pytest.mark.skipif(os.name == "nt", reason="the ctime is the time of creation there")
def test_touched_source_file_is_hashed_once_and_keeps_its_mutants(hashed):
    config = "check_only_ctime = true"
    _generate(config)
    before = SOURCE.stat()
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns - 10**9))

    assert _generate(config) == (MutantGenerationStats(unmodified=1), 3)
    assert _generate(config) == (MutantGenerationStats(unmodified=1), 3)
    assert len(hashed) == 1


@pytest.mark.usefixtures("project")
def test_on_windows_the_ctime_is_not_trusted(monkeypatch, hashed):
    config = "check_only_ctime = true"
    _generate(config)
    index = source_index.SourceIndex.load()
    monkeypatch.setattr(source_index, "_CTIME_SHOWS_EDITS", False)
    reset_config()

    assert index.is_unchanged(SOURCE)
    assert len(hashed) == 1


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("copy_again", [False, True])
def test_source_restored_after_an_interrupted_run_regenerates_the_mutants(copy_again):
    original = SOURCE.read_bytes()
    before = SOURCE.stat()
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    generated = Path("mutants", SOURCE).read_bytes()

    # The copy is then newer than the original, like a file with mutants.
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, (before.st_mtime + 30,) * 2)
    copy_src_dir(copy_python_files_again=copy_again)  # interrupted before generation
    assert Path("mutants", SOURCE).read_bytes() == SOURCE.read_bytes()

    SOURCE.write_bytes(original)
    os.utime(SOURCE, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert Path("mutants", SOURCE).read_bytes() == generated


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "content", [None, "{", "[]", "{}", '{"version": 0, "sources": {}}', '{"version": 1, "sources": 1}']
)
def test_unusable_index_regenerates_the_mutants_and_keeps_their_results(content):
    """No index is also what a mutants directory of an older version has."""
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    data.exit_code_by_key = dict.fromkeys(data.exit_code_by_key, 1)
    data.save()
    index = Path("mutants/mutmut-sources.json")
    if content is None:
        index.unlink()
    else:
        index.write_text(content)

    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    data.load()
    assert set(data.exit_code_by_key.values()) == {1}
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "config, mutants",
    [
        ('disable_mutation_types = ["number"]', 1),
        ("do_not_mutate_patterns = ['2']", 0),
        ("do_not_mutate_node_patterns = ['2']", 2),
    ],
)
def test_changed_config_regenerates_the_mutants_of_unchanged_files(config, mutants):
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert _generate(config) == (MutantGenerationStats(mutated=1), mutants)
    assert _generate(config) == (MutantGenerationStats(unmodified=1), mutants)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)


@pytest.mark.usefixtures("project")
def test_pattern_moved_to_the_other_option_regenerates_the_mutants():
    assert _generate("do_not_mutate_patterns = ['2']") == (MutantGenerationStats(mutated=1), 0)
    assert _generate("do_not_mutate_node_patterns = ['2']") == (MutantGenerationStats(mutated=1), 2)
