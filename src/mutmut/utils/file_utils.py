from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterable
from collections.abc import Iterator
from contextlib import contextmanager
from os import walk
from os.path import isdir
from os.path import isfile
from pathlib import Path

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir
from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.source_index import SourceIndex
from mutmut.mutation.source_index import SourceVersion
from mutmut.mutation.source_index import current_generation_fingerprint
from mutmut.mutation.source_index import digest_of_file
from mutmut.mutation.source_index import stat_of_source
from mutmut.mutation.source_index import target_path_identity


@contextmanager
def change_cwd(path: Path | str) -> Iterator[None]:
    old_cwd = Path(os.getcwd()).resolve()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old_cwd)


def walk_all_files() -> Iterator[tuple[str, str]]:
    for path in config().source_paths:
        if not isdir(path):
            if isfile(path):
                yield "", str(path)
                continue
        for root, dirs, files in walk(path):
            for filename in files:
                yield root, filename


def walk_source_files() -> Iterator[Path]:
    for root, filename in walk_all_files():
        if filename.endswith(".py"):
            yield Path(root) / filename


def _matches_disk_case(path: Path) -> bool:
    parts = path.parts
    return bool(parts) and Path(os.path.realpath(path)).parts[-len(parts) :] == parts


def _prefer_source_path(existing: Path, candidate: Path) -> Path:
    existing_has_dotdot = ".." in existing.parts
    candidate_has_dotdot = ".." in candidate.parts
    if existing_has_dotdot != candidate_has_dotdot:
        return existing if not existing_has_dotdot else candidate
    if os.name == "nt":
        existing_matches_case = _matches_disk_case(existing)
        candidate_matches_case = _matches_disk_case(candidate)
        if existing_matches_case != candidate_matches_case:
            return existing if existing_matches_case else candidate
    return existing


def partition_source_files(source_files: Iterable[Path] | None = None) -> tuple[list[Path], list[Path]]:
    """Split source files into deduplicated (mutatable, ignored) lists by physical target.

    When multiple source_paths entries alias the same destination inside mutants_dir:
    - If any alias is ignored (not config().should_mutate(path)), the physical target is ignored.
    - Otherwise, one canonical path owns the generated file, .meta, .spans, and SourceIndex entry.
    """
    cfg = config()
    mutants_dir = get_mutants_dir()
    all_paths = list(walk_source_files()) if source_files is None else list(source_files)

    ignored_by_target: dict[str, Path] = {}
    for path in all_paths:
        if not cfg.should_mutate(path):
            target = target_path_identity(mutants_dir / path)
            existing = ignored_by_target.get(target)
            ignored_by_target[target] = path if existing is None else _prefer_source_path(existing, path)

    mutatable_by_target: dict[str, Path] = {}
    for path in all_paths:
        target = target_path_identity(mutants_dir / path)
        if target in ignored_by_target:
            continue
        existing = mutatable_by_target.get(target)
        mutatable_by_target[target] = path if existing is None else _prefer_source_path(existing, path)

    return list(mutatable_by_target.values()), list(ignored_by_target.values())


def walk_mutatable_files() -> Iterator[Path]:
    mutatable, _ = partition_source_files()
    yield from mutatable


def _copy_file(source: str | Path, destination: str | Path) -> None:
    if os.path.islink(source) and not os.path.exists(source):
        if os.path.lexists(destination):
            os.unlink(destination)
        os.symlink(os.readlink(source), destination)
    elif isfile(source):
        shutil.copy2(source, destination)
    # Anything else is a socket, a named pipe or a device, e.g. the socket of a running
    # service in the project. Such a file cannot be copied, and reading one can block.


def _resolves_into_mutants_dir(target_path: Path) -> bool:
    """An absolute source path or one like "../shared" can point at the project's own files."""
    return target_path.parent.resolve().is_relative_to(get_mutants_dir().resolve())


def _copy_is_up_to_date(source_path: Path, target_path: Path, source_index: SourceIndex) -> bool:
    """Whether the copy of a source file in the mutants directory can stay as it is.

    For a Python file, mutmut trusts the recorded source digest when the per-file generation
    fingerprint in ``mutmut-sources.json`` matches the current config and
    ``mutate_only_covered_lines`` is disabled. A Python file without an index entry, or whose
    recorded generation fingerprint does not match the current config, is never treated as up to
    date.

    When either the recorded or current generation fingerprint is unavailable (for example, an
    older cache without per-file fingerprints), mutmut falls back to requiring the source file to
    be older than its copy with a matching digest.

    With ``mutate_only_covered_lines``, a Python file that is not older than its copy, or whose
    ``.meta`` file is missing or unusable, is copied again so coverage is measured on the
    unmutated source rather than old mutated code (including when a coarse file system clock
    gives both the same timestamp).

    Refresh a data file when the source is newer or its contents changed since the last copy.
    A test may have edited the copy, so compare the source with the index. Outside the mutants
    directory, keep the existing timestamp check.
    """
    if not target_path.exists():
        return False
    if source_path.suffix == ".py":
        recorded_fp = source_index.generation_fingerprint(source_path)
        current_fp = current_generation_fingerprint()
        if recorded_fp is not None and current_fp is not None and recorded_fp != current_fp:
            return False
        if getattr(config(), "mutate_only_covered_lines", False):
            try:
                source_mtime = os.path.getmtime(source_path)
                target_mtime = os.path.getmtime(target_path)
            except OSError:
                return False
            return (
                source_mtime < target_mtime
                and source_index.is_unchanged(source_path)
                and SourceFileMutationData(path=source_path).load()
            )
        if recorded_fp is None or current_fp is None:
            try:
                source_mtime = os.path.getmtime(source_path)
                target_mtime = os.path.getmtime(target_path)
            except OSError:
                return False
            return source_mtime < target_mtime and source_index.is_unchanged(source_path)
        return source_index.is_unchanged(source_path)
    try:
        source_mtime = os.path.getmtime(source_path)
        target_mtime = os.path.getmtime(target_path)
    except OSError:
        return False
    return source_mtime <= target_mtime and (
        not isfile(source_path) or source_index.is_unchanged(source_path) or not _resolves_into_mutants_dir(target_path)
    )


def _reset_meta_verdicts(path: Path | str) -> None:
    data = SourceFileMutationData(path=path)
    if not data.load(ignore_os_errors=False):
        return
    if any(exit_code is not None for exit_code in data.exit_code_by_key.values()):
        data.exit_code_by_key = dict.fromkeys(data.exit_code_by_key, None)
        data.save()


def reset_stale_meta_verdicts(source_index: SourceIndex, targets: set[str]) -> None:
    """Persist verdict resets for target files whose recorded generation fingerprint mismatches current config.

    Must run before forgetting those entries from ``source_index`` so an interruption or
    temporary ``only_mutate`` exclusion cannot leave stale verdicts behind after the old
    fingerprint is removed.
    """
    current_fp = current_generation_fingerprint()
    if current_fp is None or not targets:
        return
    for stale_key in source_index.source_keys_with_different_generation_fingerprint(current_fp, targets):
        _reset_meta_verdicts(stale_key)


def copy_src_dir(*, copy_python_files_again: bool = False) -> set[Path]:
    """Copy the source files to the mutants directory, except those whose copy is up to date.

    With `copy_python_files_again`, every Python file is copied again, like a changed one, so that
    it is mutated again. Mutmut does this after a change of the config that filters mutants.

    Unchanged Python files whose recorded generation fingerprint matches the current config are
    reused by digest even when their source modification time is not older than the copy in the
    mutants directory (unless `mutate_only_covered_lines` is enabled).

    Returns the Python source paths that were verified up to date against the source index so
    mutant generation can reuse them without hashing them again."""
    mutants_dir = get_mutants_dir()
    source_index = SourceIndex.load()
    outdated: list[tuple[Path, Path]] = []
    reusable: set[Path] = set()
    for root, name in walk_all_files():
        source_path = Path(root) / name
        target_path = mutants_dir / root / name
        if (copy_python_files_again and source_path.suffix == ".py") or not _copy_is_up_to_date(
            source_path, target_path, source_index
        ):
            outdated.append((source_path, target_path))
        elif source_path.suffix == ".py":
            reusable.add(source_path)

    outdated_targets: set[str] = set()
    if outdated:
        outdated_targets = {target_path_identity(target_path) for _, target_path in outdated}
        reset_stale_meta_verdicts(source_index, outdated_targets)

    source_index.forget(source_path for source_path, _ in outdated)
    source_index.save()

    if outdated_targets and reusable:
        reusable.difference_update([p for p in reusable if target_path_identity(mutants_dir / p) in outdated_targets])

    for source_path, target_path in outdated:
        if isdir(source_path):
            shutil.copytree(source_path, target_path, copy_function=_copy_file)
        else:
            target_path.parent.mkdir(exist_ok=True, parents=True)
            if source_path.suffix != ".py" and isfile(source_path) and _resolves_into_mutants_dir(target_path):
                # A test can leave a link here. copy2 would follow it, even to a directory.
                if target_path.is_symlink() or not target_path.is_dir():
                    target_path.unlink(missing_ok=True)
                else:
                    _remove_copy_of_missing_path(target_path)  # a directory replaced by a file
                source_stat = stat_of_source(source_path)
                _copy_file(source_path, target_path)
                source_index.set(source_path, SourceVersion(digest_of_file(target_path), source_stat))
            else:
                _copy_file(source_path, target_path)
    source_index.save()

    for path in config().source_paths:
        if isdir(path):
            remove_files_missing_from_source(path, mutants_dir / path)
        elif not os.path.lexists(path) and isfile(mutants_dir / path):
            for suffix in ("", ".meta", ".spans"):
                _remove_copy_of_missing_path(mutants_dir / f"{path}{suffix}")

    return reusable


def _package_dir(path: Path) -> Path | None:
    """The outermost package that the module at `path` is in, or None for a top-level module."""
    package = None
    for parent in path.parents:
        if not (parent / "__init__.py").is_file():
            break
        package = parent
    return package


def incomplete_packages_message() -> str | None:
    """Explain how to configure mutmut when `source_paths` names single modules of a package and
    other modules of that package are missing from the mutants directory. None if none are missing.

    Such a package can still work, e.g. when the tests import nothing but the named modules, so
    this is an explanation for a run that failed and not a check of the config."""
    mutants_dir = get_mutants_dir()
    source_paths: list[str] = []
    only_mutate: list[str] = []
    missing: list[str] = []
    for path in config().source_paths:
        package = _package_dir(path) if isfile(path) else None
        missing_from_package = (
            [p.as_posix() for p in sorted(package.rglob("*.py")) if not (mutants_dir / p).exists()] if package else []
        )
        missing += [p for p in missing_from_package if p not in missing]
        source_path = f"{package.as_posix()}/" if package and missing_from_package else path.as_posix()
        if source_path not in source_paths:
            source_paths.append(source_path)
        only_mutate.append(f"{path.as_posix()}/*" if isdir(path) else path.as_posix())

    if not missing:
        return None

    examples = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
    return (
        "source_paths names single files inside a package, and mutmut copies only what source_paths names.\n"
        f"The rest of the package is missing from {mutants_dir.as_posix()}/, so the tests may be unable to import it: {examples}\n"
        "To mutate only some files of a package, set source_paths to the package and list the files in only_mutate:\n"
        "\n"
        f"    source_paths = {json.dumps(source_paths)}\n"
        f"    only_mutate = {json.dumps(only_mutate)}\n"
        "\n"
        "(This is the pyproject.toml syntax. In setup.cfg, put each path on a line of its own.)"
    )


def _also_copy_python_targets(path: Path, destination: Path) -> list[str]:
    if path.is_file():
        if destination.suffix.lower() != ".py":
            return []
        return [target_path_identity(destination)]
    targets: list[str] = []

    def _collect(current_src: Path, current_dst: Path, ancestors: frozenset[str]) -> None:
        real_dir = os.path.normcase(os.path.realpath(current_src, strict=True))
        if real_dir in ancestors:
            raise ValueError(f"Symlink cycle detected in also_copy path: {current_src}")
        next_ancestors = ancestors | {real_dir}
        with os.scandir(current_src) as entries:
            for entry in entries:
                child_src = current_src / entry.name
                child_dst = current_dst / entry.name
                if entry.is_dir(follow_symlinks=True):
                    _collect(child_src, child_dst, next_ancestors)
                elif entry.name.lower().endswith(".py"):
                    targets.append(target_path_identity(child_dst))

    _collect(path, destination, frozenset())
    return targets


def copy_also_copy_files(reusable: set[Path] | None = None) -> None:
    assert isinstance(config().also_copy, list)
    mutants_dir = get_mutants_dir()
    source_index = SourceIndex.load()

    # Forget overwritten Python files before copying so overlapping also_copy entries
    # cannot leave raw source files looking like generated mutants.
    if source_index.version_by_source or reusable:
        overwritten_targets: set[str] = set()
        for raw in config().also_copy:
            path = Path(raw)
            if path.exists():
                overwritten_targets.update(_also_copy_python_targets(path, mutants_dir / path))
        if overwritten_targets:
            reset_stale_meta_verdicts(source_index, overwritten_targets)
            source_index.forget_targets(overwritten_targets)
            source_index.save()
            if reusable is not None:
                reusable.difference_update(
                    [p for p in reusable if target_path_identity(mutants_dir / p) in overwritten_targets]
                )

    for path in config().also_copy:
        print("     also copying", path)
        path = Path(path)
        destination = mutants_dir / path
        if not path.exists():
            if not os.path.lexists(path):
                _remove_copy_of_missing_path(destination)
            continue
        if path.is_file():
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(path, destination)
        else:
            shutil.copytree(path, destination, copy_function=_copy_file, dirs_exist_ok=True)
            remove_files_missing_from_source(path, destination)

    for copied_test_file in mutants_dir.glob("test*.py"):
        if not os.path.lexists(copied_test_file.name):
            _remove_copy_of_missing_path(copied_test_file)


def _remove_copy_of_missing_path(destination: Path) -> None:
    """Remove the copy of a file or directory that is gone from the project, if the copy is in the mutants directory."""
    if get_mutants_dir().resolve() not in destination.resolve().parents:
        return
    if destination.is_dir() and not destination.is_symlink():
        shutil.rmtree(destination)
    elif os.path.lexists(destination):
        destination.unlink()


def remove_files_missing_from_source(source: Path, destination: Path) -> None:
    if get_mutants_dir().resolve() not in destination.resolve().parents:
        return
    for root, dirs, files in walk(destination, topdown=False):
        root_path = Path(root)
        if "__pycache__" in root_path.relative_to(destination).parts:
            continue
        relative_root = root_path.relative_to(destination)
        for name in files:
            owner = name.rpartition(".")[0] if name.endswith((".meta", ".spans")) else name
            if not any(os.path.lexists(source / relative_root / n) for n in (name, owner)):
                (root_path / name).unlink()
        for name in dirs:
            copied_dir = root_path / name
            if name != "__pycache__" and not (source / relative_root / name).exists():
                shutil.rmtree(copied_dir)


SOURCE_CODE_PATHS = [Path("."), Path("src"), Path("source")]


def mutated_source_paths(mutants_dir: Path) -> list[Path]:
    """The directories under ``mutants_dir`` that the mutated source code is imported from."""
    return [(mutants_dir / path).resolve() for path in SOURCE_CODE_PATHS if (mutants_dir / path).exists()]


def setup_source_paths() -> None:
    # ensure that the mutated source code can be imported by the tests
    for mutated_path in mutated_source_paths(get_mutants_dir()):
        sys.path.insert(0, str(mutated_path))

    # ensure that the original code CANNOT be imported by the tests
    for path in SOURCE_CODE_PATHS:
        for i in range(len(sys.path)):
            while i < len(sys.path) and Path(sys.path[i]).resolve() == path.resolve():
                del sys.path[i]
