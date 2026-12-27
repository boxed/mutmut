from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir

# On Windows it is the time of creation.
_CTIME_SHOWS_EDITS = os.name != "nt"


class SourceVersion(NamedTuple):
    """What a source file was when its mutants were generated."""

    digest: str
    #: mtime, ctime, size and inode. Tools can set the mtime back after an edit, but not the ctime.
    stat: tuple[int, int, int, int]


def stat_of_source(path: Path) -> tuple[int, int, int, int]:
    s = path.stat()
    return s.st_mtime_ns, s.st_ctime_ns, s.st_size, s.st_ino


def digest_of_source(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class SourceIndex:
    """The version of each source file that the mutants in the mutants directory were generated from.

    It is one small file, so that checking every source file takes little more than reading them.
    A source file without an entry gets its mutants generated again. So the entry must be removed
    before the generated file is overwritten, for the case that mutmut is stopped in between.
    """

    format_version = 1

    def __init__(self) -> None:
        self.path = get_mutants_dir() / "mutmut-sources.json"
        self.version_by_source: dict[str, SourceVersion] = {}
        self._changed = False

    @classmethod
    def load(cls) -> SourceIndex:
        index = cls()
        try:
            data = json.loads(index.path.read_text(encoding="utf-8"))
            if data["version"] == cls.format_version:
                index.version_by_source = {
                    source: SourceVersion(digest, tuple(stat)) for source, (digest, stat) in data["sources"].items()
                }
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Missing or damaged, which only means that the mutants are generated again.
        return index

    def save(self) -> None:
        if not self._changed:
            return
        # Not in place: a run that is stopped while it writes must not lose the whole index.
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(
            json.dumps({"version": self.format_version, "sources": self.version_by_source}), encoding="utf-8"
        )
        os.replace(temporary_path, self.path)
        self._changed = False

    def set(self, source: Path, version: SourceVersion) -> None:
        self.version_by_source[str(source)] = version
        self._changed = True

    def forget(self, sources: Iterable[Path]) -> None:
        for source in sources:
            if self.version_by_source.pop(str(source), None) is not None:
                self._changed = True

    def is_unchanged(self, source: Path) -> bool:
        """Whether the source file is still what its mutants were generated from."""
        known = self.version_by_source.get(str(source))
        if known is None:
            return False
        try:
            stat = stat_of_source(source)
            if config().check_only_ctime and _CTIME_SHOWS_EDITS and stat == known.stat:
                return True
            if digest_of_source(source.read_bytes()) != known.digest:
                return False
        except OSError:
            return False
        if stat != known.stat:
            # Touched or checked out again. Save that, so that the next run need not read it for the ctime check.
            self.set(source, SourceVersion(known.digest, stat))
        return True
