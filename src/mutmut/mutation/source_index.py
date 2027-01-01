from __future__ import annotations

import builtins
import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

from mutmut import __version__
from mutmut.configuration import config
from mutmut.configuration import get_mutants_dir

# On Windows it is the time of creation.
_CTIME_SHOWS_EDITS = os.name != "nt"


class ResourceCopy(NamedTuple):
    # None means the last copy may have been interrupted.
    digest: str | None
    pending: bool
    always_copy: bool = False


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


def target_path_identity(path: Path) -> str:
    """Canonical identity of a path inside the mutants directory without following a leaf symlink."""
    return os.path.normcase(os.path.normpath(os.path.join(os.path.realpath(path.parent), path.name)))


def current_generation_fingerprint() -> str | None:
    """Return the active mutant-generation config fingerprint, or None if unavailable."""
    cfg = config()
    fingerprint_fn = getattr(cfg, "config_fingerprint", None)
    if not callable(fingerprint_fn):
        return None
    fingerprint = fingerprint_fn()
    if not isinstance(fingerprint, dict):
        return None
    generation_fp = fingerprint.get("mutant_generation")
    return generation_fp if isinstance(generation_fp, str) else None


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
        self.generation_fingerprint_by_source: dict[str, str] = {}
        self.resources: dict[str, ResourceCopy] = {}
        self._changed = False

    @classmethod
    def load(cls) -> SourceIndex:
        index = cls()
        try:
            data = json.loads(index.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise TypeError("Source index must be a JSON object")
            # Another version of mutmut may generate other mutants from the same source.
            if data.get("version") == cls.format_version and data.get("mutmut_version") == __version__:
                raw_sources = data["sources"]
                if not isinstance(raw_sources, dict):
                    raise TypeError("Source index sources must be a JSON object")
                index.version_by_source = {
                    source: SourceVersion(digest, tuple(stat)) for source, (digest, stat) in raw_sources.items()
                }
                raw_fps = data.get("generation_fingerprints")
                if isinstance(raw_fps, dict):
                    index.generation_fingerprint_by_source = {
                        source: fp
                        for source, fp in raw_fps.items()
                        if isinstance(source, str) and isinstance(fp, str) and source in index.version_by_source
                    }
                for key, (digest, pending, always_copy) in data.get("resources", {}).items():
                    if (
                        (digest is None or isinstance(digest, str))
                        and isinstance(pending, bool)
                        and isinstance(always_copy, bool)
                    ):
                        index.resources[key] = ResourceCopy(digest, pending, always_copy)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass  # Missing or damaged, which only means that the mutants are generated again.
        return index

    def set_resource(self, key: str, copy: ResourceCopy) -> None:
        if self.resources.get(key) != copy:
            self.resources[key] = copy
            self._changed = True

    def save(self, *, copying: builtins.set[str] | None = None) -> None:
        if not self._changed and not copying:
            return
        # Not in place: a run that is stopped while it writes must not lose the whole index.
        temporary_path = self.path.with_suffix(".tmp")
        payload: dict[str, object] = {
            "version": self.format_version,
            "mutmut_version": __version__,
            "sources": self.version_by_source,
        }
        if self.generation_fingerprint_by_source:
            payload["generation_fingerprints"] = self.generation_fingerprint_by_source
        # A hard stop during a batch leaves only its planned writes uncertain.
        # Keep the live receipts intact until each actual copy starts.
        if self.resources or copying:
            payload["resources"] = self.resources | dict.fromkeys(copying or (), ResourceCopy(None, True))
        temporary_path.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary_path, self.path)
        self._changed = bool(copying)

    def set(self, source: Path, version: SourceVersion, *, generation_fingerprint: str | None = None) -> None:
        key = str(source)
        self.version_by_source[key] = version
        if generation_fingerprint is None:
            self.generation_fingerprint_by_source.pop(key, None)
        else:
            self.generation_fingerprint_by_source[key] = generation_fingerprint
        self._changed = True

    def generation_fingerprint(self, source: Path) -> str | None:
        return self.generation_fingerprint_by_source.get(str(source))

    def source_keys_with_different_generation_fingerprint(self, expected: str, targets: builtins.set[str]) -> list[str]:
        """Return indexed source keys targeting ``targets`` whose generation fingerprint differs from ``expected``."""
        if not targets or not self.generation_fingerprint_by_source:
            return []
        mutants_dir = self.path.parent
        return [
            source_key
            for source_key, fp in self.generation_fingerprint_by_source.items()
            if fp != expected and target_path_identity(mutants_dir / source_key) in targets
        ]

    def forget_targets(self, targets: builtins.set[str]) -> None:
        """Forget every entry whose destination in the mutants directory matches any target identity."""
        if not targets or (not self.version_by_source and not self.generation_fingerprint_by_source):
            return
        mutants_dir = self.path.parent
        to_remove = [
            source_key
            for source_key in self.version_by_source
            if target_path_identity(mutants_dir / source_key) in targets
        ]
        for source_key in to_remove:
            del self.version_by_source[source_key]
            self.generation_fingerprint_by_source.pop(source_key, None)
            self._changed = True
        stale_fps = [
            source_key
            for source_key in self.generation_fingerprint_by_source
            if target_path_identity(mutants_dir / source_key) in targets
        ]
        for source_key in stale_fps:
            del self.generation_fingerprint_by_source[source_key]
            self._changed = True

    def forget(self, sources: Iterable[Path]) -> None:
        source_list = list(sources)
        if not source_list or (not self.version_by_source and not self.generation_fingerprint_by_source):
            return
        mutants_dir = self.path.parent
        targets: set[str] = set()
        for source in source_list:
            key = str(source)
            if self.version_by_source.pop(key, None) is not None:
                self._changed = True
            if self.generation_fingerprint_by_source.pop(key, None) is not None:
                self._changed = True
            targets.add(target_path_identity(mutants_dir / source))
        self.forget_targets(targets)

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
            # Update version_by_source directly so any recorded generation fingerprint is preserved.
            self.version_by_source[str(source)] = SourceVersion(known.digest, stat)
            self._changed = True
        return True
