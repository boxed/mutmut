from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from os import walk
from os.path import isdir
from os.path import isfile
from pathlib import Path

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir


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


def walk_mutatable_files() -> Iterator[Path]:
    cfg = config()
    for path in walk_source_files():
        if cfg.should_mutate(path):
            yield path


def _copy_file(source: str | Path, destination: str | Path) -> None:
    if os.path.islink(source) and not os.path.exists(source):
        if os.path.lexists(destination):
            os.unlink(destination)
        os.symlink(os.readlink(source), destination)
    else:
        shutil.copy2(source, destination)


def copy_src_dir() -> None:
    mutants_dir = get_mutants_dir()
    for root, name in walk_all_files():
        source_path = Path(root) / name
        target_path = mutants_dir / root / name

        if target_path.exists():
            continue

        if isdir(source_path):
            shutil.copytree(source_path, target_path, copy_function=_copy_file)
        else:
            target_path.parent.mkdir(exist_ok=True, parents=True)
            # copy mtime, so we later know that when source_mtime == target_mtime, the file is not (yet) mutated.
            _copy_file(source_path, target_path)


def copy_also_copy_files() -> None:
    assert isinstance(config().also_copy, list)
    mutants_dir = get_mutants_dir()
    for path in config().also_copy:
        print("     also copying", path)
        path = Path(path)
        destination = mutants_dir / path
        if not path.exists():
            continue
        if path.is_file():
            destination.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(path, destination)
        else:
            shutil.copytree(path, destination, copy_function=_copy_file, dirs_exist_ok=True)
            # An entry like `../shared` is copied to `mutants/../shared`, which is in the project, not
            # in mutants_dir: the files there that are not in the source are the project's own.
            if destination.resolve().is_relative_to(mutants_dir.resolve()):
                remove_files_missing_from_source(path, destination)


def _overlaps_source_paths(path: Path) -> bool:
    resolved = path.resolve()
    for source_path in config().source_paths:
        source = Path(source_path).resolve()
        if resolved == source or source in resolved.parents or resolved in source.parents:
            return True
    return False


def remove_files_missing_from_source(source: Path, destination: Path) -> None:
    """Remove files from the mutants/ copy that were deleted in the project.

    copytree with dirs_exist_ok never deletes anything, so a deleted test module would
    otherwise keep running from mutants/. __pycache__ is left alone, and source paths
    are skipped because mutants/ has mutmut's own files there.
    """
    if _overlaps_source_paths(source):
        return
    for root, dirs, files in walk(destination, topdown=False):
        root_path = Path(root)
        if "__pycache__" in root_path.relative_to(destination).parts:
            continue
        relative_root = root_path.relative_to(destination)
        for name in files:
            if not os.path.lexists(source / relative_root / name):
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
