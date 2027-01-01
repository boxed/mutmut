"""Mutant generation like in `mutmut run`: changes to the source or config between runs."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

import mutmut.__main__ as mutmut_main
from mutmut.__main__ import MutantGenerationStats
from mutmut.__main__ import _mutant_filters_changed
from mutmut.__main__ import _run
from mutmut.__main__ import cli
from mutmut.__main__ import collect_or_load_stats
from mutmut.__main__ import create_mutants
from mutmut.configuration import config as load_config
from mutmut.configuration import reset_config
from mutmut.mutation import source_index
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.source_index import digest_of_source
from mutmut.runners.harness import ListAllTestsResult
from mutmut.state import reset_state
from mutmut.state import state
from mutmut.stats import load_config_fingerprint
from mutmut.stats import save_stats
from mutmut.utils.file_utils import copy_also_copy_files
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


def _generate(config: str = "", *, save_stats_after: bool = True) -> tuple[MutantGenerationStats, int]:
    """Generate the mutants and save the stats, like `mutmut run`. Return what was done and the number of mutants."""
    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config}\n')
    reset_config()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    copy_also_copy_files(reusable=reusable)
    stats = create_mutants(max_children=1, reusable=reusable)
    if save_stats_after:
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


def test_restored_mutants_dir_reuses_mutants_when_checkout_is_newer(tmp_path, monkeypatch, hashed):
    """Restoring a cached mutants/ directory into a fresher checkout reuses matching files."""
    first_checkout = tmp_path / "first"
    ci_checkout = tmp_path / "ci"
    files = {
        Path("src/a.py"): "def a():\n    return 1 + 2\n",
        Path("src/b.py"): "def b():\n    return 3 * 4\n",
    }
    for rel, content in files.items():
        (first_checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (first_checkout / rel).write_text(content)

    monkeypatch.chdir(first_checkout)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    reset_config()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    copy_also_copy_files(reusable=reusable)
    stats = create_mutants(max_children=1, reusable=reusable)
    save_stats()
    assert stats == MutantGenerationStats(mutated=2)
    generated_before = {rel: (first_checkout / "mutants" / rel).read_bytes() for rel in files}

    newer = time.time() + 60
    for rel, content in files.items():
        (ci_checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        target = ci_checkout / rel
        target.write_text(content)
        os.utime(target, (newer, newer))
    shutil.copytree(first_checkout / "mutants", ci_checkout / "mutants")

    monkeypatch.chdir(ci_checkout)
    Path("pyproject.toml").write_text('[tool.mutmut]\nsource_paths = ["src"]\n')
    reset_config()
    hashed.clear()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    copy_also_copy_files(reusable=reusable)
    stats = create_mutants(max_children=1, reusable=reusable)
    save_stats()

    assert stats == MutantGenerationStats(unmodified=2)
    assert len(hashed) == 2
    assert {rel: (ci_checkout / "mutants" / rel).read_bytes() for rel in files} == generated_before


@pytest.mark.usefixtures("project")
def test_newer_source_with_changed_content_regenerates_the_mutants():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    newer = time.time() + 60
    SOURCE.write_text("def foo():\n    return 10000\n")
    os.utime(SOURCE, (newer, newer))

    assert _generate() == (MutantGenerationStats(mutated=1), 1)
    assert _generate() == (MutantGenerationStats(unmodified=1), 1)


@pytest.mark.usefixtures("project")
def test_mutate_only_covered_lines_touch_and_disable_regenerate():
    config = "mutate_only_covered_lines = true"
    state()._covered_lines = {str((Path("mutants") / SOURCE).resolve()): {2}}
    stats, count = _generate(config)
    assert stats == MutantGenerationStats(mutated=1)
    assert count == 3

    newer = time.time() + 60
    os.utime(SOURCE, (newer, newer))
    stats, count = _generate(config)
    assert stats == MutantGenerationStats(mutated=1)
    assert count == 3

    state()._covered_lines = None
    assert _generate("mutate_only_covered_lines = false") == (MutantGenerationStats(mutated=1), 3)


@pytest.mark.usefixtures("project")
def test_default_generation_fingerprint_is_that_of_earlier_versions():
    # A new hash makes everyone who upgrades test all their mutants again.
    _generate()
    assert load_config().config_fingerprint()["mutant_generation"] == "2e38e77b22c3"

    _generate("mutate_only_covered_lines = true")
    assert load_config().config_fingerprint()["mutant_generation"] != "2e38e77b22c3"


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("seconds_after_copy", [-60, 60], ids=["older_source", "newer_source"])
def test_another_version_of_mutmut_generates_the_mutants_again_and_keeps_the_results(monkeypatch, seconds_after_copy):
    _generate()
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    data.exit_code_by_key = dict.fromkeys(data.exit_code_by_key, 1)
    data.save()
    mtime = time.time() + seconds_after_copy
    os.utime(SOURCE, (mtime, mtime))
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)

    monkeypatch.setattr(source_index, "__version__", "another version")
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    data.load()
    assert set(data.exit_code_by_key.values()) == {1}
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


def _set_source(text: str) -> None:
    SOURCE.write_text(text, encoding="utf-8")
    a_minute_ago = time.time() - 60
    os.utime(SOURCE, (a_minute_ago, a_minute_ago))


def _results() -> dict[str, int | None]:
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    return {key.rpartition(".")[2]: exit_code for key, exit_code in data.exit_code_by_key.items()}


def _save_results(exit_code: int) -> None:
    data = SourceFileMutationData(path=SOURCE)
    data.load()
    data.exit_code_by_key = dict.fromkeys(data.exit_code_by_key, exit_code)
    data.save()


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "edited, expected",
    [
        ("def foo(a):\n    print(-a)  # comment\n    a += 1\n    return a + 1\n", [1, 1, 1, 1, 1, 1, 1]),
        ("def foo(a):\n    print(-a)\n    a += 1\n    return a + 1  # pragma: no mutate\n", [1, 1, 1, 1, 1]),
        ("def foo(a):\n    print(-a)\n    a += 1  # pragma: no mutate\n    return a + 1\n", [1, 1, None, None]),
        ("def foo(a):\n    print(-a)  # pragma: no mutate\n    a += 1\n    return a + 1\n", [None] * 5),
    ],
    ids=["comment", "pragma_on_last_line", "pragma_on_middle_line", "pragma_on_first_line"],
)
def test_comments_keep_only_the_results_of_the_same_mutants(edited, expected):
    _set_source("def foo(a):\n    print(-a)\n    a += 1\n    return a + 1\n")
    _generate()
    _save_results(1)

    _set_source(edited)
    _generate()
    assert list(_results().values()) == expected


@pytest.mark.usefixtures("project")
def test_pragma_in_one_of_two_functions_with_the_same_name():
    first = "def foo(a):\n    print(-a)\n    return a + 1\n"
    second = "def foo(a):\n    return -a\n"
    _set_source(first + second)
    _generate()
    _save_results(1)

    _set_source(first.replace("print(-a)", "print(-a)  # pragma: no mutate") + second)
    _generate()
    assert set(_results().values()) == {None}


@pytest.mark.usefixtures("project")
def test_function_name_normalized_by_python():
    _set_source("def to_\N{MICRO SIGN}s(a):\n    return a + 1\n")
    assert _generate() == (MutantGenerationStats(mutated=1), 2)


@pytest.mark.usefixtures("project")
def test_newly_covered_lines_keep_only_the_results_of_the_same_mutants():
    config = "mutate_only_covered_lines = true"
    _set_source("def foo(a):\n    if a:\n        return a - 1\n    return a + 1\n")
    covered_file = str((Path("mutants") / SOURCE).resolve())
    state()._covered_lines = {covered_file: {2, 4}}
    _generate(config)
    before = _results()
    _save_results(1)

    state()._covered_lines = {covered_file: {2, 3, 4}}
    os.utime(SOURCE)
    _generate(config)
    after = _results()
    assert len(after) > len(before)
    assert set(after.values()) == {None}


@pytest.mark.usefixtures("project")
def test_results_of_versions_without_mutant_hashes_are_kept(monkeypatch):
    _generate()
    _save_results(1)
    meta_path = Path("mutants", f"{SOURCE}.meta")
    meta = json.loads(meta_path.read_text())
    del meta["hash_by_key"]
    meta_path.write_text(json.dumps(meta))

    monkeypatch.setattr(source_index, "__version__", "another version")
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert set(_results().values()) == {1}


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("also_copy", ['also_copy = ["src/"]', 'also_copy = ["src/mymod.py"]'])
def test_also_copy_overlapping_source_paths_regenerates_mutants(also_copy):
    assert _generate(also_copy) == (MutantGenerationStats(mutated=1), 3)
    generated = Path("mutants", SOURCE).read_bytes()
    assert b"x_foo__mutmut_1" in generated

    newer = time.time() + 60
    os.utime(SOURCE, (newer, newer))
    assert _generate(also_copy) == (MutantGenerationStats(mutated=1), 3)
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()


def test_also_copy_overlapping_dotdot_source_paths_regenerates_mutants(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pkg_mod = Path("src/pkg/mod.py")
    pkg_mod.parent.mkdir(parents=True)
    pkg_mod.write_text("def foo():\n    return 1 + 2\n")
    a_minute_ago = time.time() - 60
    os.utime(pkg_mod, (a_minute_ago, a_minute_ago))

    for source_paths in ('["src/../src"]', '["src/pkg/../pkg/mod.py"]'):
        shutil.rmtree("mutants", ignore_errors=True)
        Path("pyproject.toml").write_text(
            f'[tool.mutmut]\nsource_paths = {source_paths}\nalso_copy = ["src/pkg/mod.py"]\n'
        )
        reset_config()
        reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
        copy_also_copy_files(reusable=reusable)
        assert create_mutants(max_children=1, reusable=reusable) == MutantGenerationStats(mutated=1)
        save_stats()
        assert b"x_foo__mutmut_1" in Path("mutants/src/pkg/mod.py").read_bytes()

        newer = time.time() + 60
        os.utime(pkg_mod, (newer, newer))
        reset_config()
        reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
        assert len(reusable) == 1
        copy_also_copy_files(reusable=reusable)
        assert reusable == set()
        reloaded_index = source_index.SourceIndex.load()
        assert reloaded_index.version_by_source == {}
        assert reloaded_index.generation_fingerprint_by_source == {}
        assert create_mutants(max_children=1, reusable=reusable) == MutantGenerationStats(mutated=1)
        save_stats()
        assert b"x_foo__mutmut_1" in Path("mutants/src/pkg/mod.py").read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.parametrize("also_copy", ['also_copy = ["src/pkg/MOD.py"]', 'also_copy = ["src/pkg/mod.PY"]'])
def test_also_copy_overlapping_source_paths_different_case_regenerates_mutants(tmp_path, monkeypatch, also_copy):
    monkeypatch.chdir(tmp_path)
    pkg_mod = Path("src/pkg/mod.py")
    pkg_mod.parent.mkdir(parents=True)
    pkg_mod.write_text("def foo():\n    return 1 + 2\n")
    a_minute_ago = time.time() - 60
    os.utime(pkg_mod, (a_minute_ago, a_minute_ago))

    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src/pkg"]\n{also_copy}\n')
    reset_config()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    copy_also_copy_files(reusable=reusable)
    assert create_mutants(max_children=1, reusable=reusable) == MutantGenerationStats(mutated=1)
    save_stats()
    assert b"x_foo__mutmut_1" in Path("mutants/src/pkg/mod.py").read_bytes()

    newer = time.time() + 60
    os.utime(pkg_mod, (newer, newer))
    reset_config()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    assert len(reusable) == 1
    copy_also_copy_files(reusable=reusable)
    assert reusable == set()
    reloaded_index = source_index.SourceIndex.load()
    assert reloaded_index.version_by_source == {}
    assert reloaded_index.generation_fingerprint_by_source == {}
    assert create_mutants(max_children=1, reusable=reusable) == MutantGenerationStats(mutated=1)
    save_stats()
    assert b"x_foo__mutmut_1" in Path("mutants/src/pkg/mod.py").read_bytes()


@pytest.mark.usefixtures("project")
def test_toggling_file_between_mutated_and_ignored_regenerates_mutants():
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()

    assert _generate('do_not_mutate = ["*mymod.py"]') == (MutantGenerationStats(ignored=1), 3)
    assert Path("mutants", SOURCE).read_text() == SOURCE.read_text()
    assert str(SOURCE) not in source_index.SourceIndex.load().version_by_source

    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()


@pytest.mark.usefixtures("project")
def test_ignored_file_index_is_forgotten_before_copy_is_overwritten(monkeypatch):
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert str(SOURCE) in source_index.SourceIndex.load().version_by_source
    original_copy = shutil.copy
    seen_in_index_before_copy = []

    def interrupted_copy(src, dst, *args, **kwargs):
        seen_in_index_before_copy.append(str(SOURCE) in source_index.SourceIndex.load().version_by_source)
        original_copy(src, dst, *args, **kwargs)
        raise KeyboardInterrupt("simulated kill during copy")

    monkeypatch.setattr(shutil, "copy", interrupted_copy)
    with pytest.raises(KeyboardInterrupt, match="simulated kill during copy"):
        _generate('do_not_mutate = ["*mymod.py"]')

    assert seen_in_index_before_copy == [False]
    assert str(SOURCE) not in source_index.SourceIndex.load().version_by_source

    monkeypatch.setattr(shutil, "copy", original_copy)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{",
        "{}",
        "[]",
        '{"exit_code_by_key": null, "durations_by_key": {}, "estimated_durations_by_key": {}}',
    ],
)
def test_unusable_meta_with_valid_index_regenerates_mutants(content):
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    meta_path = Path("mutants") / f"{SOURCE}.meta"
    if content is None:
        meta_path.unlink()
    else:
        meta_path.write_text(content)

    newer = time.time() + 60
    os.utime(SOURCE, (newer, newer))
    assert _generate() == (MutantGenerationStats(mutated=1), 3)


def _generate_with_source_paths(source_paths: list[str], config: str = "") -> MutantGenerationStats:
    paths_toml = ", ".join(f'"{p}"' for p in source_paths)
    Path("pyproject.toml").write_text(f"[tool.mutmut]\nsource_paths = [{paths_toml}]\n{config}\n")
    reset_config()
    reusable = copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    copy_also_copy_files(reusable=reusable)
    stats = create_mutants(max_children=1, reusable=reusable)
    save_stats()
    return stats


def test_alias_dotdot_source_path_ignored_then_restored_regenerates_mutants(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pkg_mod = Path("pkg/mymod.py")
    pkg_mod.parent.mkdir()
    pkg_mod.write_text("def foo():\n    return 1 + 2\n")
    a_minute_ago = time.time() - 60
    os.utime(pkg_mod, (a_minute_ago, a_minute_ago))

    assert _generate_with_source_paths(["pkg/mymod.py"]) == MutantGenerationStats(mutated=1)
    assert str(pkg_mod) in source_index.SourceIndex.load().version_by_source
    assert b"x_foo__mutmut_1" in Path("mutants", pkg_mod).read_bytes()

    assert _generate_with_source_paths(["pkg/../pkg/mymod.py"], 'do_not_mutate = ["*mymod.py"]') == (
        MutantGenerationStats(ignored=1)
    )
    assert source_index.SourceIndex.load().version_by_source == {}
    assert Path("mutants", pkg_mod).read_text() == pkg_mod.read_text()
    assert b"x_foo__mutmut_1" not in Path("mutants", pkg_mod).read_bytes()

    newer = time.time() + 60
    os.utime(pkg_mod, (newer, newer))
    stats = _generate_with_source_paths(["pkg/mymod.py"])
    assert stats.mutated == 1
    assert stats.unmodified == 0
    assert b"x_foo__mutmut_1" in Path("mutants", pkg_mod).read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.usefixtures("project")
def test_alias_case_source_path_ignored_then_restored_regenerates_mutants():
    assert _generate_with_source_paths(["src/mymod.py"]) == MutantGenerationStats(mutated=1)
    assert str(SOURCE) in source_index.SourceIndex.load().version_by_source
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()

    assert _generate_with_source_paths(["SRC/mymod.py"], 'do_not_mutate = ["*mymod.py"]') == MutantGenerationStats(
        ignored=1
    )
    assert source_index.SourceIndex.load().version_by_source == {}
    assert Path("mutants", SOURCE).read_text() == SOURCE.read_text()
    assert b"x_foo__mutmut_1" not in Path("mutants", SOURCE).read_bytes()

    newer = time.time() + 60
    os.utime(SOURCE, (newer, newer))
    stats = _generate_with_source_paths(["src/mymod.py"])
    assert stats.mutated == 1
    assert stats.unmodified == 0
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()


@pytest.mark.usefixtures("project")
def test_create_mutants_drops_alias_from_reusable_and_forgets_index():
    assert _generate_with_source_paths(["src/mymod.py"]) == MutantGenerationStats(mutated=1)
    assert str(SOURCE) in source_index.SourceIndex.load().version_by_source

    Path("pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["src/mymod.py", "src/../src/mymod.py"]\ndo_not_mutate = ["*..*"]\n'
    )
    reset_config()
    stats = create_mutants(max_children=1, reusable={SOURCE})
    assert stats == MutantGenerationStats(ignored=1)
    assert source_index.SourceIndex.load().version_by_source == {}
    assert Path("mutants", SOURCE).read_text() == SOURCE.read_text()
    assert b"x_foo__mutmut_1" not in Path("mutants", SOURCE).read_bytes()

    assert _generate_with_source_paths(["src/mymod.py"]) == MutantGenerationStats(mutated=1)
    assert str(SOURCE) in source_index.SourceIndex.load().version_by_source

    Path("pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["src/../src/mymod.py"]\ndo_not_mutate = ["*mymod.py"]\n'
    )
    reset_config()
    assert create_mutants(max_children=1, reusable={SOURCE}) == MutantGenerationStats(ignored=1)
    assert source_index.SourceIndex.load().version_by_source == {}
    assert Path("mutants", SOURCE).read_text() == SOURCE.read_text()


def _setup_alias_cli_project(project_dir: Path) -> Path:
    alpha = project_dir / "pkg" / "alpha.py"
    beta = project_dir / "pkg" / "beta.py"
    tests_file = project_dir / "tests" / "test_pkg.py"
    alpha.parent.mkdir(parents=True)
    tests_file.parent.mkdir(parents=True)
    alpha.write_text("def alpha(x):\n    return x + 1\n", encoding="utf-8")
    beta.write_text("def beta(x):\n    return x * 2\n", encoding="utf-8")
    tests_file.write_text(
        "from pkg.alpha import alpha\n"
        "from pkg.beta import beta\n\n"
        "def test_alpha():\n    assert alpha(1) == 2\n\n"
        "def test_beta():\n    assert beta(3) == 6\n",
        encoding="utf-8",
    )
    a_minute_ago = time.time() - 60
    os.utime(alpha, (a_minute_ago, a_minute_ago))
    os.utime(beta, (a_minute_ago, a_minute_ago))
    return alpha


def _write_alias_config(project_dir: Path, source_paths: list[str], also_copy: list[str] | None = None) -> None:
    lines = ["[tool.mutmut]", f"source_paths = {json.dumps(source_paths)}"]
    if also_copy is not None:
        lines.append(f"also_copy = {json.dumps(also_copy)}")
    (project_dir / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_mutmut_cli(project_dir: Path, max_children: int) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-m", "mutmut", "run", "--max-children", str(max_children)],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _assert_clean_alpha_state(project_dir: Path, result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "4/4" in result.stdout, result.stdout
    assert "🎉 4" in result.stdout, result.stdout
    assert "no tests" not in result.stdout.lower(), result.stdout

    meta_text = (project_dir / "mutants" / "pkg" / "alpha.py.meta").read_text(encoding="utf-8")
    assert "pkg....pkg" not in meta_text
    meta = json.loads(meta_text)
    assert meta["exit_code_by_key"] == {
        "pkg.alpha.x_alpha__mutmut_1": 1,
        "pkg.alpha.x_alpha__mutmut_2": 1,
    }

    index_data = json.loads((project_dir / "mutants" / "mutmut-sources.json").read_text(encoding="utf-8"))
    assert set(index_data["sources"]) == {str(Path("pkg/alpha.py")), str(Path("pkg/beta.py"))}


@pytest.mark.parametrize(
    "alias_paths",
    [
        ["pkg/alpha.py", "pkg/../pkg/alpha.py"],
        ["pkg/../pkg/alpha.py", "pkg/alpha.py"],
    ],
    ids=["canonical_first", "dotdot_first"],
)
@pytest.mark.parametrize("max_children", [1, 2])
@pytest.mark.parametrize("also_copy", [None, ["pkg/alpha.py"]], ids=["no_also_copy", "overlap_also_copy"])
def test_duplicate_dotdot_alias_three_round_run_keeps_canonical_meta(tmp_path, alias_paths, max_children, also_copy):
    alpha = _setup_alias_cli_project(tmp_path)

    _write_alias_config(tmp_path, ["pkg/alpha.py", "pkg/beta.py"])
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))

    _write_alias_config(tmp_path, [*alias_paths, "pkg/beta.py"], also_copy=also_copy)
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))

    _write_alias_config(tmp_path, ["pkg/alpha.py", "pkg/beta.py"])
    newer = time.time() + 60
    os.utime(alpha, (newer, newer))
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path matching")
@pytest.mark.parametrize(
    "alias_paths",
    [
        ["pkg/alpha.py", "PKG/alpha.py"],
        ["PKG/alpha.py", "pkg/alpha.py"],
    ],
    ids=["canonical_first", "upper_first"],
)
@pytest.mark.parametrize("max_children", [1, 2])
@pytest.mark.parametrize("also_copy", [None, ["pkg/alpha.py"]], ids=["no_also_copy", "overlap_also_copy"])
def test_duplicate_case_alias_three_round_run_keeps_canonical_meta_windows(
    tmp_path, alias_paths, max_children, also_copy
):
    alpha = _setup_alias_cli_project(tmp_path)

    _write_alias_config(tmp_path, ["pkg/alpha.py", "pkg/beta.py"])
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))

    _write_alias_config(tmp_path, [*alias_paths, "pkg/beta.py"], also_copy=also_copy)
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))

    _write_alias_config(tmp_path, ["pkg/alpha.py", "pkg/beta.py"])
    newer = time.time() + 60
    os.utime(alpha, (newer, newer))
    _assert_clean_alpha_state(tmp_path, _run_mutmut_cli(tmp_path, max_children))


@pytest.mark.usefixtures("project")
def test_valid_zero_mutant_file_is_reused_when_newer():
    empty = Path("src/__init__.py")
    empty.write_text("")
    assert _generate() == (MutantGenerationStats(mutated=2), 3)

    newer = time.time() + 60
    os.utime(empty, (newer, newer))
    os.utime(SOURCE, (newer, newer))
    assert _generate() == (MutantGenerationStats(unmodified=2), 3)


def test_missing_stats_fingerprint_does_not_reuse_newer_checkout_after_config_change(tmp_path, monkeypatch):
    content = "def foo():\n    return 1 + 2\n"
    first_checkout = tmp_path / "first"
    ci_checkout = tmp_path / "ci"
    ci_checkout_2 = tmp_path / "ci2"

    (first_checkout / SOURCE).parent.mkdir(parents=True)
    (first_checkout / SOURCE).write_text(content)
    a_minute_ago = time.time() - 60
    os.utime(first_checkout / SOURCE, (a_minute_ago, a_minute_ago))
    monkeypatch.chdir(first_checkout)
    stats, count = _generate('disable_mutation_types = ["number"]', save_stats_after=False)
    assert stats == MutantGenerationStats(mutated=1)
    assert count == 1
    assert not (first_checkout / "mutants" / "mutmut-stats.json").exists()
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b

    newer = time.time() + 60
    (ci_checkout / SOURCE).parent.mkdir(parents=True)
    (ci_checkout / SOURCE).write_text(content)
    os.utime(ci_checkout / SOURCE, (newer, newer))
    shutil.copytree(first_checkout / "mutants", ci_checkout / "mutants")
    monkeypatch.chdir(ci_checkout)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    assert fp_a != fp_b
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_a

    even_newer = newer + 60
    (ci_checkout_2 / SOURCE).parent.mkdir(parents=True)
    (ci_checkout_2 / SOURCE).write_text(content)
    os.utime(ci_checkout_2 / SOURCE, (even_newer, even_newer))
    shutil.copytree(ci_checkout / "mutants", ci_checkout_2 / "mutants")
    monkeypatch.chdir(ci_checkout_2)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)


def test_interrupted_config_b_before_stats_does_not_reuse_under_config_a(tmp_path, monkeypatch):
    class _StubRunner:
        def startup(self) -> None:
            pass

        def signal_work_complete(self) -> None:
            pass

        def pending_count(self) -> int:
            return 0

        def shutdown(self) -> None:
            pass

    content = "def foo():\n    return 1 + 2\n"
    config_a = '[tool.mutmut]\nsource_paths = ["src"]\n'
    config_b = '[tool.mutmut]\nsource_paths = ["src"]\ndisable_mutation_types = ["number"]\n'
    captured_stats: list[MutantGenerationStats] = []
    captured_verdicts_after_generation: list[set[int | None]] = []
    real_create_mutants = mutmut_main.create_mutants

    def record_create_mutants(*args, **kwargs):
        stats = real_create_mutants(*args, **kwargs)
        captured_stats.append(stats)
        data = SourceFileMutationData(path=SOURCE)
        if data.load():
            captured_verdicts_after_generation.append(set(data.exit_code_by_key.values()))
        return stats

    def save_stats_only(*args, **kwargs):
        save_stats()

    def fail_before_stats(*args, **kwargs):
        raise RuntimeError("interrupted before saving stats")

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(mutmut_main, "get_mutant_runner", lambda _max_children: _StubRunner())
    monkeypatch.setattr(mutmut_main, "create_mutants", record_create_mutants)

    def _prepare_checkout(path: Path, cfg: str, mtime: float) -> None:
        (path / SOURCE).parent.mkdir(parents=True, exist_ok=True)
        (path / SOURCE).write_text(content)
        os.utime(path / SOURCE, (mtime, mtime))
        (path / "pyproject.toml").write_text(cfg)

    checkout_a = tmp_path / "checkout_a"
    a_minute_ago = time.time() - 60
    _prepare_checkout(checkout_a, config_a, a_minute_ago)
    monkeypatch.chdir(checkout_a)
    monkeypatch.setattr(mutmut_main, "collect_or_load_stats", save_stats_only)
    reset_config()
    reset_state()
    assert _run([], max_children=1) == 2
    assert captured_stats[-1] == MutantGenerationStats(mutated=1)
    fingerprint_a = load_config_fingerprint()
    generated_a = (checkout_a / "mutants" / SOURCE).read_bytes()
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fingerprint_a["mutant_generation"]
    data_a = SourceFileMutationData(path=SOURCE)
    assert data_a.load() is True
    assert len(data_a.exit_code_by_key) == 3

    # Config B runs generation, then aborts before collect_or_load_stats persists B's fingerprint.
    (checkout_a / "pyproject.toml").write_text(config_b)
    monkeypatch.setattr(mutmut_main, "collect_or_load_stats", fail_before_stats)
    reset_config()
    reset_state()
    with pytest.raises(RuntimeError, match="interrupted before saving stats"):
        _run([], max_children=1)
    assert load_config_fingerprint() == fingerprint_a
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fingerprint_a["mutant_generation"]
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b
    data_b_disk = SourceFileMutationData(path=SOURCE)
    assert data_b_disk.load() is True
    assert len(data_b_disk.exit_code_by_key) == 1
    data_b_disk.exit_code_by_key = dict.fromkeys(data_b_disk.exit_code_by_key, 1)
    data_b_disk.save()

    # Switching back to A in a newer checkout must regenerate all 3 mutants and reset stale verdicts.
    checkout_a2 = tmp_path / "checkout_a2"
    newer = time.time() + 60
    _prepare_checkout(checkout_a2, config_a, newer)
    shutil.copytree(checkout_a / "mutants", checkout_a2 / "mutants")
    monkeypatch.chdir(checkout_a2)
    monkeypatch.setattr(mutmut_main, "collect_or_load_stats", save_stats_only)
    reset_config()
    reset_state()
    assert _run([], max_children=1) == 2
    assert captured_stats[-1] == MutantGenerationStats(mutated=1)
    assert captured_verdicts_after_generation[-1] == {None}
    data_a2 = SourceFileMutationData(path=SOURCE)
    assert data_a2.load() is True
    assert len(data_a2.exit_code_by_key) == 3
    assert set(data_a2.exit_code_by_key.values()) == {33}
    assert (checkout_a2 / "mutants" / SOURCE).read_bytes() == generated_a
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fingerprint_a["mutant_generation"]

    # An uninterrupted Config B run records B's per-file fingerprint and reuses it on a newer checkout.
    checkout_b = tmp_path / "checkout_b"
    _prepare_checkout(checkout_b, config_b, a_minute_ago)
    monkeypatch.chdir(checkout_b)
    reset_config()
    reset_state()
    assert _run([], max_children=1) == 2
    assert captured_stats[-1] == MutantGenerationStats(mutated=1)
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b

    checkout_b_ci = tmp_path / "checkout_b_ci"
    _prepare_checkout(checkout_b_ci, config_b, newer)
    shutil.copytree(checkout_b / "mutants", checkout_b_ci / "mutants")
    monkeypatch.chdir(checkout_b_ci)
    reset_config()
    reset_state()
    assert _run([], max_children=1) == 2
    assert captured_stats[-1] == MutantGenerationStats(unmodified=1)
    data_b_ci = SourceFileMutationData(path=SOURCE)
    assert data_b_ci.load() is True
    assert len(data_b_ci.exit_code_by_key) == 1


def test_print_time_estimates_under_new_config_does_not_reuse_stale_mutants(tmp_path, monkeypatch):
    class _ListOnlyRunner:
        def list_all_tests(self) -> ListAllTestsResult:
            return ListAllTestsResult(ids=set())

    content = "def foo():\n    return 1 + 2\n"
    config_b = 'disable_mutation_types = ["number"]'
    first_checkout = tmp_path / "first"
    ci_checkout = tmp_path / "ci"
    ci_checkout_2 = tmp_path / "ci2"

    (first_checkout / SOURCE).parent.mkdir(parents=True)
    (first_checkout / SOURCE).write_text(content)
    a_minute_ago = time.time() - 60
    os.utime(first_checkout / SOURCE, (a_minute_ago, a_minute_ago))
    monkeypatch.chdir(first_checkout)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    data_a = SourceFileMutationData(path=SOURCE)
    assert data_a.load() is True
    data_a.exit_code_by_key = dict.fromkeys(data_a.exit_code_by_key, 1)
    data_a.save()

    # Simulate `mutmut print-time-estimates` under config B rewriting mutmut-stats.json without regenerating mutants.
    (first_checkout / "pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config_b}\n')
    reset_config()
    reset_state()
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fp_a
    collect_or_load_stats(_ListOnlyRunner())
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    assert _mutant_filters_changed() is False
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_a

    # Restoring mutants/ into a newer checkout under config B must still regenerate and reset stale verdicts.
    newer = time.time() + 60
    (ci_checkout / SOURCE).parent.mkdir(parents=True)
    (ci_checkout / SOURCE).write_text(content)
    os.utime(ci_checkout / SOURCE, (newer, newer))
    shutil.copytree(first_checkout / "mutants", ci_checkout / "mutants")
    monkeypatch.chdir(ci_checkout)
    assert _generate(config_b) == (MutantGenerationStats(mutated=1, unmodified=0), 1)
    data_b = SourceFileMutationData(path=SOURCE)
    assert data_b.load() is True
    assert set(data_b.exit_code_by_key.values()) == {None}
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b

    # A subsequent newer checkout under config B reuses the regenerated mutant.
    even_newer = newer + 60
    (ci_checkout_2 / SOURCE).parent.mkdir(parents=True)
    (ci_checkout_2 / SOURCE).write_text(content)
    os.utime(ci_checkout_2 / SOURCE, (even_newer, even_newer))
    shutil.copytree(ci_checkout / "mutants", ci_checkout_2 / "mutants")
    monkeypatch.chdir(ci_checkout_2)
    assert _generate(config_b) == (MutantGenerationStats(unmodified=1), 1)


def test_narrowing_and_reexpanding_source_paths_across_config_change_regenerates_excluded_file(tmp_path, monkeypatch):
    mod = Path("src/mod.py")
    other = Path("src/other.py")
    mod_content = "def foo():\n    return 1 + 2\n"
    other_content = "def bar():\n    return 3 + 4\n"
    config_b = 'disable_mutation_types = ["number"]'
    first_checkout = tmp_path / "first"
    ci_checkout = tmp_path / "ci"

    for rel, content in ((mod, mod_content), (other, other_content)):
        (first_checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (first_checkout / rel).write_text(content)
        a_minute_ago = time.time() - 60
        os.utime(first_checkout / rel, (a_minute_ago, a_minute_ago))

    monkeypatch.chdir(first_checkout)
    assert _generate_with_source_paths(["src/mod.py", "src/other.py"]) == MutantGenerationStats(mutated=2)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    for rel in (mod, other):
        data = SourceFileMutationData(path=rel)
        assert data.load() is True
        assert len(data.exit_code_by_key) == 3
        data.exit_code_by_key = dict.fromkeys(data.exit_code_by_key, 1)
        data.save()

    # Round 2: switch to config B while narrowing source_paths to only src/other.py.
    assert _generate_with_source_paths(["src/other.py"], config_b) == MutantGenerationStats(mutated=1)
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fp_a
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    other_data = SourceFileMutationData(path=other)
    assert other_data.load() is True
    assert len(other_data.exit_code_by_key) == 1
    index_after_round2 = source_index.SourceIndex.load()
    assert index_after_round2.generation_fingerprint(mod) == fp_a
    assert index_after_round2.generation_fingerprint(other) == fp_b

    # Round 3: re-expand source_paths under config B on a newer checkout with restored mutants/.
    newer = time.time() + 60
    for rel, content in ((mod, mod_content), (other, other_content)):
        (ci_checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (ci_checkout / rel).write_text(content)
        os.utime(ci_checkout / rel, (newer, newer))
    shutil.copytree(first_checkout / "mutants", ci_checkout / "mutants")
    monkeypatch.chdir(ci_checkout)
    assert _generate_with_source_paths(["src/mod.py", "src/other.py"], config_b) == MutantGenerationStats(
        mutated=1, unmodified=1
    )

    reloaded_other = SourceFileMutationData(path=other)
    assert reloaded_other.load() is True
    assert len(reloaded_other.exit_code_by_key) == 1

    reloaded_mod = SourceFileMutationData(path=mod)
    assert reloaded_mod.load() is True
    assert len(reloaded_mod.exit_code_by_key) == 1
    assert set(reloaded_mod.exit_code_by_key.values()) == {None}

    index_after_round3 = source_index.SourceIndex.load()
    assert index_after_round3.generation_fingerprint(mod) == fp_b
    assert index_after_round3.generation_fingerprint(other) == fp_b


def test_first_failing_test_preserved_when_reusing_newer_checkout(tmp_path, monkeypatch):
    content = "def foo():\n    return 1 + 2\n"
    first_checkout = tmp_path / "first"
    ci_checkout = tmp_path / "ci"

    (first_checkout / SOURCE).parent.mkdir(parents=True)
    (first_checkout / SOURCE).write_text(content)
    a_minute_ago = time.time() - 60
    os.utime(first_checkout / SOURCE, (a_minute_ago, a_minute_ago))
    monkeypatch.chdir(first_checkout)
    assert _generate() == (MutantGenerationStats(mutated=1), 3)

    data = SourceFileMutationData(path=SOURCE)
    assert data.load() is True
    mutant_name = next(iter(data.exit_code_by_key))
    killer = "tests/test_mymod.py::test_foo"
    data.exit_code_by_key[mutant_name] = 1
    data.first_failing_test_by_key[mutant_name] = killer
    data.save()

    newer = time.time() + 60
    (ci_checkout / SOURCE).parent.mkdir(parents=True)
    (ci_checkout / SOURCE).write_text(content)
    os.utime(ci_checkout / SOURCE, (newer, newer))
    shutil.copytree(first_checkout / "mutants", ci_checkout / "mutants")
    monkeypatch.chdir(ci_checkout)
    assert _generate() == (MutantGenerationStats(unmodified=1), 3)

    reloaded = SourceFileMutationData(path=SOURCE)
    assert reloaded.load() is True
    assert reloaded.first_failing_test_by_key == {mutant_name: killer}

    result = CliRunner().invoke(cli, ["show", mutant_name], catch_exceptions=False)
    assert result.exit_code == 0
    assert f"first failing test: {killer}" in result.output


@pytest.mark.usefixtures("project")
def test_mismatched_fp_interrupted_after_copy_src_dir_does_not_inherit_stale_verdicts():
    class _ListOnlyRunner:
        def list_all_tests(self) -> ListAllTestsResult:
            return ListAllTestsResult(ids=set())

    config_b = 'disable_mutation_types = ["operator"]'
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    data_a = SourceFileMutationData(path=SOURCE)
    assert data_a.load() is True
    keys_a = list(data_a.exit_code_by_key)
    assert len(keys_a) == 3
    data_a.exit_code_by_key = dict(zip(keys_a, [1, 0, 0], strict=True))
    data_a.save()

    # Switch to config B and simulate `print-time-estimates` rewriting mutmut-stats.json to B's fingerprint.
    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config_b}\n')
    reset_config()
    reset_state()
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fp_a
    collect_or_load_stats(_ListOnlyRunner())
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    assert _mutant_filters_changed() is False
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_a

    # Interrupt right after copy_src_dir forgets the mismatched SourceIndex entry, before create_mutants runs.
    copy_src_dir(copy_python_files_again=_mutant_filters_changed())
    assert str(SOURCE) not in source_index.SourceIndex.load().version_by_source
    interrupted_meta = SourceFileMutationData(path=SOURCE)
    assert interrupted_meta.load() is True
    assert set(interrupted_meta.exit_code_by_key.values()) == {None}

    # Retry config B: only the 2 number mutants remain and none inherit A's [1, 0] verdicts.
    assert _generate(config_b) == (MutantGenerationStats(mutated=1), 2)
    data_b = SourceFileMutationData(path=SOURCE)
    assert data_b.load() is True
    assert len(data_b.exit_code_by_key) == 2
    assert set(data_b.exit_code_by_key.values()) == {None}
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b


@pytest.mark.usefixtures("project")
def test_only_mutate_temporary_exclusion_across_config_change_resets_verdicts():
    other = Path("src/other.py")
    other.write_text("def bar():\n    return 3 + 4\n")
    a_minute_ago = time.time() - 60
    os.utime(other, (a_minute_ago, a_minute_ago))

    config_b = 'disable_mutation_types = ["operator"]'
    config_b_excluded = f'{config_b}\nonly_mutate = ["src/other.py"]'

    assert _generate() == (MutantGenerationStats(mutated=2), 3)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    data_a = SourceFileMutationData(path=SOURCE)
    assert data_a.load() is True
    keys_a = list(data_a.exit_code_by_key)
    assert len(keys_a) == 3
    data_a.exit_code_by_key = dict(zip(keys_a, [1, 0, 0], strict=True))
    data_a.save()

    # Round 2: switch to config B while excluding src/mymod.py via only_mutate.
    assert _generate(config_b_excluded) == (MutantGenerationStats(mutated=1, ignored=1), 3)
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fp_a
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    index_after_round2 = source_index.SourceIndex.load()
    assert str(SOURCE) not in index_after_round2.version_by_source
    assert index_after_round2.generation_fingerprint(other) == fp_b
    meta_after_round2 = SourceFileMutationData(path=SOURCE)
    assert meta_after_round2.load() is True
    assert set(meta_after_round2.exit_code_by_key.values()) == {None}

    # Round 3: re-include src/mymod.py under config B; verdicts must stay reset to None.
    assert _generate(config_b) == (MutantGenerationStats(mutated=1, unmodified=1), 2)
    data_b = SourceFileMutationData(path=SOURCE)
    assert data_b.load() is True
    assert len(data_b.exit_code_by_key) == 2
    assert set(data_b.exit_code_by_key.values()) == {None}
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b


@pytest.mark.usefixtures("project")
def test_mismatched_fp_meta_permission_error_on_copy_src_dir_does_not_inherit_stale_verdicts(monkeypatch):
    class _ListOnlyRunner:
        def list_all_tests(self) -> ListAllTestsResult:
            return ListAllTestsResult(ids=set())

    config_b = 'disable_mutation_types = ["operator"]'
    assert _generate() == (MutantGenerationStats(mutated=1), 3)
    fp_a = load_config().config_fingerprint()["mutant_generation"]
    data_a = SourceFileMutationData(path=SOURCE)
    assert data_a.load() is True
    keys_a = list(data_a.exit_code_by_key)
    assert len(keys_a) == 3
    data_a.exit_code_by_key = dict(zip(keys_a, [1, 0, 0], strict=True))
    data_a.save()

    # Switch to config B and simulate `print-time-estimates` rewriting mutmut-stats.json to B's fingerprint.
    Path("pyproject.toml").write_text(f'[tool.mutmut]\nsource_paths = ["src"]\n{config_b}\n')
    reset_config()
    reset_state()
    fp_b = load_config().config_fingerprint()["mutant_generation"]
    assert fp_b != fp_a
    collect_or_load_stats(_ListOnlyRunner())
    assert load_config_fingerprint()["mutant_generation"] == fp_b
    assert _mutant_filters_changed() is False
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_a

    real_open = open
    failed_once = False
    meta_resolved = data_a.meta_path.resolve()

    def fail_once_on_meta_open(file, *args, **kwargs):
        nonlocal failed_once
        if not failed_once and isinstance(file, (str, os.PathLike)) and Path(file).resolve() == meta_resolved:
            failed_once = True
            raise PermissionError("temporary meta access denied")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fail_once_on_meta_open)

    with pytest.raises(PermissionError, match="temporary meta access denied"):
        copy_src_dir(copy_python_files_again=_mutant_filters_changed())

    assert failed_once is True
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_a
    assert b"x_foo__mutmut_1" in Path("mutants", SOURCE).read_bytes()

    # Retry config B after the temporary PermissionError clears: only the 2 number mutants remain, all None.
    assert _generate(config_b) == (MutantGenerationStats(mutated=1), 2)
    data_b = SourceFileMutationData(path=SOURCE)
    assert data_b.load() is True
    assert len(data_b.exit_code_by_key) == 2
    assert set(data_b.exit_code_by_key.values()) == {None}
    assert source_index.SourceIndex.load().generation_fingerprint(SOURCE) == fp_b
