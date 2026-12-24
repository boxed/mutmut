"""Puts the Python state of the project back to what it was after the tests were collected.

A forked worker gets this from the operating system. A warm worker tests several mutants in one
process, so what one mutant leaves behind in the project's modules must not reach the next one.
"""

from __future__ import annotations

import builtins
import gc
import os
import sys
from collections import OrderedDict
from collections import deque
from collections.abc import Iterable
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from threading import local
from types import CellType
from types import FunctionType
from types import MemberDescriptorType
from types import MethodType
from types import ModuleType
from typing import Any

_MISSING = object()
_ATOMS = (int, bool, float, complex, str, bytes, type(None))
# OrderedDict before dict, since dict's methods would break its order.
_CONTAINERS: tuple[Any, ...] = (OrderedDict, dict, list, set, deque, bytearray)
_LRU_CACHE = type(lru_cache(lambda: None))
# Attributes of classes and modules that Python manages itself. Every module holds the builtins.
_MANAGED = {"__dict__", "__weakref__", "__abstractmethods__", "__slotnames__", "_abc_impl", "__builtins__"}


def _is_below(module: Any, roots: set[Path]) -> bool:
    names = _dict_of(module) or {}
    # A package without an __init__.py has no file, only directories.
    places = [names.get("__file__"), *(names.get("__path__") or ())]
    return any(
        isinstance(place, str) and not roots.isdisjoint(Path(os.path.abspath(place)).parents) for place in places
    )


# None of these use getattr(), which may call the __getattr__ or __getattribute__ of the project.
def _dict_of(owner: Any) -> Any:
    kind = local if issubclass(type(owner), local) else object
    try:
        return kind.__getattribute__(owner, "__dict__")
    except AttributeError:
        return None


def _namespace(owner: Any) -> dict[str, Any] | None:
    namespace = _dict_of(owner)
    if namespace is None:
        return None
    return {name: value for name, value in namespace.items() if name not in _MANAGED}


def _slot_content(slot: MemberDescriptorType, owner: Any) -> Any:
    try:
        return slot.__get__(owner)
    except AttributeError:
        return _MISSING


def _entries_of(cache: Any) -> dict[Any, Any]:
    """The dictionary of a ``functools`` cache itself, which only its C code may change."""
    is_bounded = cache.cache_parameters()["maxsize"] is not None
    for content in gc.get_referents(cache):
        if type(content) is dict and content is not _dict_of(cache):
            if not is_bounded or any(type(entry).__name__ == "_lru_list_elem" for entry in content.values()):
                return content
    return {}


class CannotRestore(Exception):
    pass


class ProjectState:
    """The state reachable from the modules below ``root`` and from ``extra``, as it is now.

    That is the attributes of the project's modules, classes and objects, those of other objects
    they hold, the contents of containers, closures, ``functools`` caches, ``os.environ``,
    ``sys.path`` and the working directory. State that only a third-party module or C code
    holds is not covered.
    """

    def __init__(self, root: Path, extra: Iterable[Any] = ()) -> None:
        # Of a project behind a link, Python has the source under the real path and pytest the tests under the other.
        self._roots = {root, root.resolve()}
        self._known_modules = set(sys.modules)
        self._project_modules = {
            name: module for name, module in list(sys.modules.items()) if _is_below(module, self._roots)
        }
        self._environ = dict(os.environ)
        self._cwd = os.getcwd()
        self._sys_path = list(sys.path)
        self._containers: list[tuple[Any, Any, Any]] = []
        self._namespaces: list[tuple[Any, dict[str, Any]]] = []
        self._slots: list[tuple[Any, MemberDescriptorType, Any]] = []
        self._cells: list[tuple[CellType, Any]] = []
        self._caches: list[tuple[Any, Any, list[Any]]] = []
        # restore() handles os.environ itself, and exec() puts the builtins into the dictionary it is given.
        seen = {id(os.environ), id(getattr(os, "environb", None)), id(vars(builtins))}
        self._record([*self._project_modules.values(), *extra], seen)

    def _is_of_the_project(self, value: Any) -> bool:
        kind = type(value)
        if issubclass(kind, ModuleType):
            return value.__name__ in self._project_modules
        return (value if issubclass(kind, type) else kind).__module__ in self._project_modules

    def _record(self, values: Iterable[Any], seen: set[int]) -> None:
        """Record what is reachable from ``values``.

        Of an object that is not of the project, such as a ``SimpleNamespace``, only the attributes
        are recorded, not those of the next such object: they may lead anywhere, even into pytest."""
        held_by_project = list(values)
        held_by_others: list[Any] = []
        while held_by_project or held_by_others:
            todo = held_by_project or held_by_others
            value = todo.pop()
            # Not isinstance(), which believes a proxy that says it is a dict.
            kind = type(value)
            if kind in _ATOMS or id(value) in seen:
                continue
            seen.add(id(value))
            container_type = next((base for base in _CONTAINERS if issubclass(kind, base)), None)
            if container_type is not None:
                # With the methods of the builtin type: the project may define what those of a subclass do.
                is_dict = container_type in (OrderedDict, dict)
                copy = container_type(container_type.items(value) if is_dict else container_type.__iter__(value))
                self._containers.append((container_type, value, copy))
                todo.extend(copy)
                if isinstance(copy, dict):
                    todo.extend(copy.values())
            elif issubclass(kind, tuple):
                todo.extend(tuple.__iter__(value))
            elif issubclass(kind, frozenset):
                todo.extend(frozenset.__iter__(value))
            elif issubclass(kind, (staticmethod, classmethod)):
                todo.append(value.__func__)
            elif kind is MethodType:
                todo.extend((value.__self__, value.__func__))
            elif issubclass(kind, property):
                todo.extend((value.fget, value.fset, value.fdel))
            elif kind is CellType:
                try:
                    content = value.cell_contents
                except ValueError:  # The cell is empty.
                    continue
                self._cells.append((value, content))
                todo.append(content)
            elif kind is FunctionType:
                if value.__module__ in self._project_modules:
                    todo.extend((value.__defaults__, value.__kwdefaults__, value.__closure__, value.__dict__))
            elif kind is ContextVar:
                try:
                    todo.append(value.get())
                except LookupError:
                    pass
            elif kind is _LRU_CACHE:
                entries = _entries_of(value)
                self._caches.append((value, value.cache_info(), [*entries, *entries.values()]))
                todo.extend(entries.values())
                todo.extend(content for content in gc.get_referents(value) if content is not entries)
            if self._is_of_the_project(value):
                self._record_attributes(value, held_by_project)
            elif todo is held_by_project and not issubclass(kind, (type, ModuleType, FunctionType)):
                try:
                    namespace = _namespace(value)
                except Exception:  # A proxy without a target, for example.
                    continue
                if namespace is not None:
                    self._namespaces.append((value, namespace))
                    held_by_others.extend(namespace.values())

    def _record_attributes(self, value: Any, todo: list[Any]) -> None:
        namespace = _namespace(value)
        if namespace is not None:
            self._namespaces.append((value, namespace))
            todo.extend(namespace.values())
        if issubclass(type(value), (type, ModuleType)):
            return
        todo.append(type(value))
        for cls in type(value).__mro__:
            if cls.__module__ in self._project_modules:
                for slot in vars(cls).values():
                    if isinstance(slot, MemberDescriptorType):
                        content = _slot_content(slot, value)
                        self._slots.append((value, slot, content))
                        todo.append(content)

    def restore(self) -> None:
        """Put the state back, or raise CannotRestore, after which the process is of no more use."""
        for cache, info, known_entries in self._caches:
            if info.currsize == 0:
                cache.cache_clear()
                continue
            entries = _entries_of(cache)
            # The number of misses starts again when a test empties the cache.
            is_unchanged = [*map(id, entries), *map(id, entries.values())] == [*map(id, known_entries)]
            if not is_unchanged or cache.cache_info().misses != info.misses:
                # Python cannot remove only the new entries, and a test may rely on the others.
                raise CannotRestore(f"The cache of {cache.__wrapped__} had entries and got others")
        for cell, content in self._cells:
            cell.cell_contents = content
        for container_type, container, copy in self._containers:
            container_type.clear(container)
            if container_type is OrderedDict:  # Its update() calls the __setitem__ of a subclass.
                for key, value in copy.items():
                    OrderedDict.__setitem__(container, key, value)
            elif container_type in (dict, set):
                container_type.update(container, copy)
            else:
                container_type.extend(container, copy)
        for owner, slot, content in self._slots:
            if content is not _MISSING:
                slot.__set__(owner, content)
            elif _slot_content(slot, owner) is not _MISSING:
                slot.__delete__(owner)
        for owner, namespace in self._namespaces:
            self._restore_namespace(owner, namespace)
        # A project module that a test imported may have run mutated code: import it again next time.
        for name in set(sys.modules) - self._known_modules:
            if _is_below(sys.modules[name], self._roots):
                del sys.modules[name]
        sys.modules.update(self._project_modules)
        if dict(os.environ) != self._environ:
            os.environ.clear()
            os.environ.update(self._environ)
        sys.path[:] = self._sys_path
        os.chdir(self._cwd)

    @staticmethod
    def _restore_namespace(owner: Any, namespace: dict[str, Any]) -> None:
        # Not setattr() and delattr(): the project may define what they do.
        is_class = issubclass(type(owner), type)
        current = _namespace(owner) or {}
        for name in current.keys() - namespace.keys():
            if is_class:
                type.__delattr__(owner, name)
            else:
                del _dict_of(owner)[name]
        for name, value in namespace.items():
            if current.get(name, _MISSING) is not value:
                if is_class:
                    type.__setattr__(owner, name, value)
                else:
                    _dict_of(owner)[name] = value
