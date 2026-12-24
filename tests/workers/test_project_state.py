"""Tests for putting the state of a project back, which keeps the mutants of a warm worker apart."""

import functools
import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from mutmut.workers.project_state import CannotRestore
from mutmut.workers.project_state import ProjectState

MODULE = """
import functools
import threading
from collections import OrderedDict, UserDict, deque
from contextvars import ContextVar
from os import environ
from types import SimpleNamespace
from typing import NamedTuple

number = 1
options = {"level": 1, "nested": [1, {"deep": 1}]}
names = ["a"]
tags = {"a"}
queue = deque(["a"], maxlen=3)
buffer = bytearray(b"a")
ordered = OrderedDict([("a", 1), ("b", 2)])


class ReadOnly(dict):
    def _refuse(self, *args, **kwargs):
        raise TypeError("read-only")

    __setitem__ = update = clear = copy = _refuse


read_only = ReadOnly(a=1)


class LeastRecentlyUsed(OrderedDict):
    def __getitem__(self, key):
        self.move_to_end(key)
        return super().__getitem__(key)

    def __setitem__(self, key, value):
        super().__setitem__(key, value + 0)
        self.move_to_end(key, last=False)


used = LeastRecentlyUsed(a=1, b=2)
simple = SimpleNamespace(level=1, names=["a"])
user_dict = UserDict(a=1)
empty = SimpleNamespace()
variable = ContextVar("variable")
variable.set(["a"])
with_default = ContextVar("with_default", default=["a"])
local = threading.local()
local.level = 1


class Settings:
    level = 1

    def __init__(self):
        self.level = 2

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value + 0)


class Slotted:
    __slots__ = ("filled", "empty")

    def __init__(self):
        self.filled = 1


class SlotTwice(Slotted):
    __slots__ = ("filled",)

    def __init__(self):
        super().__init__()
        Slotted.filled.__set__(self, 99)

    def __getattr__(self, name):
        raise RuntimeError("only for attributes that are used")


class LooksLikeADict:
    @property
    def __class__(self):
        return dict


class ClaimsToBeAType:
    level = 1

    @property
    def __class__(self):
        return type


class NotIterable(NamedTuple):
    names: list

    def __iter__(self):
        raise TypeError("not iterable")


class Service:
    def __init__(self):
        self.ready = threading.Event()


class Token(str):
    used = False


class CopiesItsDict:
    level = 1

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        return dict(value) if name == "__dict__" else value


class Registry:
    def __init__(self):
        self.names = ["a"]

    def add(self, name):
        self.names.append(name)
        return self.names


token = Token("a")
copies_its_dict = CopiesItsDict()
add = Registry().add
settings = Settings()
slotted = Slotted()
slot_twice = SlotTwice()
proxy = LooksLikeADict()
claims_to_be_a_type = ClaimsToBeAType()
not_iterable = NotIterable(["a"])
app = SimpleNamespace(service=Service())
executed = {}
exec("version = 1", executed)  # Puts the builtins there too.


def default_argument(items=[]):
    items.append(1)
    return len(items)


def make_counter():
    count = 0

    def counter():
        nonlocal count
        count += 1
        return count

    return counter


counter = make_counter()


@functools.lru_cache
def cached():
    return number
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    package = tmp_path / "stateful_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "state.py").write_text(MODULE)
    (package / "late.py").write_text("")
    (package / "no_init").mkdir()
    (package / "no_init" / "early.py").write_text("")
    (package / "no_init" / "late.py").write_text("names = []\n")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("stateful_pkg.state")
    yield module
    for name in [name for name in sys.modules if name.partition(".")[0] == "stateful_pkg"]:
        del sys.modules[name]


def _set(name, value):
    return lambda module: setattr(module, name, value)


@pytest.mark.parametrize(
    ("change", "read", "expected"),
    [
        (_set("number", 2), lambda m: m.number, 1),
        (_set("added", 2), lambda m: hasattr(m, "added"), False),
        (lambda m: delattr(m, "number"), lambda m: m.number, 1),
        (lambda m: m.options.update(level=2, added=1), lambda m: m.options, {"level": 1, "nested": [1, {"deep": 1}]}),
        (lambda m: m.options["nested"][1].clear(), lambda m: m.options["nested"], [1, {"deep": 1}]),
        (lambda m: m.names.append("b"), lambda m: m.names, ["a"]),
        (lambda m: m.tags.add("b"), lambda m: m.tags, {"a"}),
        (lambda m: m.queue.append("b"), lambda m: list(m.queue), ["a"]),
        (lambda m: m.buffer.extend(b"b"), lambda m: m.buffer, bytearray(b"a")),
        (lambda m: m.ordered.move_to_end("a"), lambda m: list(m.ordered), ["a", "b"]),
        (lambda m: dict.__setitem__(m.read_only, "b", 1), lambda m: dict(m.read_only), {"a": 1}),
        (lambda m: m.used.__delitem__("a"), lambda m: list(m.used), ["b", "a"]),
        (lambda m: setattr(m.simple, "level", 5), lambda m: m.simple.level, 1),
        (lambda m: m.simple.names.append("b"), lambda m: m.simple.names, ["a"]),
        (lambda m: setattr(m.empty, "added", 5), lambda m: hasattr(m.empty, "added"), False),
        (lambda m: m.variable.get().append("b"), lambda m: m.variable.get(), ["a"]),
        (lambda m: m.with_default.get().append("b"), lambda m: m.with_default.get(), ["a"]),
        (lambda m: m.user_dict.update(b=1), lambda m: dict(m.user_dict), {"a": 1}),
        (lambda m: setattr(m.local, "level", 5), lambda m: m.local.level, 1),
        (lambda m: setattr(m.Settings, "level", 5), lambda m: m.Settings.level, 1),
        (lambda m: setattr(m.Settings, "added", 5), lambda m: hasattr(m.Settings, "added"), False),
        (lambda m: setattr(m.settings, "level", 5), lambda m: m.settings.level, 2),
        (lambda m: setattr(m.settings, "added", 5), lambda m: hasattr(m.settings, "added"), False),
        (lambda m: setattr(m.slotted, "filled", 5), lambda m: m.slotted.filled, 1),
        (lambda m: setattr(m.slotted, "empty", 5), lambda m: hasattr(m.slotted, "empty"), False),
        (_set("number", 1), lambda m: m.Slotted.filled.__get__(m.slot_twice), 99),
        (lambda m: setattr(m.token, "used", True), lambda m: m.token.used, False),
        (lambda m: setattr(m.copies_its_dict, "level", 5), lambda m: m.copies_its_dict.level, 1),
        (lambda m: setattr(m.claims_to_be_a_type, "level", 5), lambda m: m.claims_to_be_a_type.level, 1),
        (lambda m: m.not_iterable.names.append("b"), lambda m: m.not_iterable.names, ["a"]),
        (lambda m: m.app.service.ready.set(), lambda m: m.app.service.ready.is_set(), False),
        (lambda m: m.executed.update(version=2), lambda m: m.executed["version"], 1),
        (lambda m: m.add("b"), lambda m: m.add("c"), ["a", "c"]),
        (lambda m: m.default_argument(), lambda m: m.default_argument(), 1),
        (lambda m: m.counter(), lambda m: m.counter(), 1),
    ],
)
def test_puts_the_state_of_the_project_back(project, change, read, expected):
    state = ProjectState(Path.cwd())
    change(project)

    state.restore()

    assert read(project) == expected


def test_empties_function_caches(project):
    state = ProjectState(Path.cwd())
    project.number = 2
    assert project.cached() == 2

    state.restore()

    assert project.cached() == 1


@pytest.mark.parametrize("maxsize", [None, 2])
def test_keeps_a_function_cache_that_had_entries_and_refuses_when_it_got_more(project, maxsize):
    cached_by_key = project.cached_by_key = functools.lru_cache(maxsize)(lambda key: {"key": key})
    cached_by_key("import")["changed on"] = "import"
    state = ProjectState(Path.cwd())

    cached_by_key("import")["changed on"] = "test"
    state.restore()
    assert cached_by_key("import") == {"key": "import", "changed on": "import"}
    assert cached_by_key.cache_info().misses == 1

    cached_by_key("test")
    with pytest.raises(CannotRestore):
        state.restore()


@pytest.mark.parametrize("maxsize", [None, 1, 2])
def test_refuses_when_a_function_cache_was_emptied_and_filled_again(project, maxsize):
    cached = project.cached_again = functools.lru_cache(maxsize)(lambda: project.number)
    cached()
    state = ProjectState(Path.cwd())

    project.number = 2
    cached.cache_clear()
    cached()

    with pytest.raises(CannotRestore):
        state.restore()


def test_restores_a_project_that_is_reached_through_a_link(project, tmp_path):
    link = tmp_path / "link"
    if sys.platform == "win32":  # A symlink needs more rights there.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(tmp_path)], check=True)
    else:
        link.symlink_to(tmp_path)
    state = ProjectState(link)
    project.number = 2

    state.restore()

    assert project.number == 1


def test_restores_more_than_once(project):
    state = ProjectState(Path.cwd())
    for _ in range(2):
        project.names.append("b")
        state.restore()
        assert project.names == ["a"]


def test_restores_the_values_it_was_given(project):
    parameters = [{"value": [1]}]
    state = ProjectState(Path.cwd(), extra=parameters)
    parameters[0]["value"].append(2)

    state.restore()

    assert parameters == [{"value": [1]}]


def test_leaves_other_modules_alone(project, monkeypatch):
    monkeypatch.setattr(sys, "flag_of_this_test", 1, raising=False)
    state = ProjectState(Path.cwd())
    sys.flag_of_this_test = 2  # type: ignore[attr-defined]

    state.restore()

    assert sys.flag_of_this_test == 2  # type: ignore[attr-defined]


def test_puts_the_process_state_back_and_forgets_modules_imported_since(project, tmp_path, monkeypatch):
    monkeypatch.setenv("KEPT", "1")
    state = ProjectState(Path.cwd())
    sys_path = list(sys.path)
    os.environ["KEPT"] = "2"
    os.environ["ADDED"] = "1"
    os.chdir(tmp_path.parent)
    sys.path.append("added")
    importlib.import_module("stateful_pkg.late")
    del sys.modules["stateful_pkg.state"]
    importlib.import_module("stateful_pkg.state")

    state.restore()

    assert os.environ["KEPT"] == "1"
    assert "ADDED" not in os.environ
    # What a subprocess inherits, which is not what os.environ says when only its dict is put back.
    code = "import os; raise SystemExit('ADDED' in os.environ)"
    subprocess.run([sys.executable, "-c", code], check=True)
    assert Path.cwd() == tmp_path
    assert sys.path == sys_path
    assert "stateful_pkg.late" not in sys.modules
    assert sys.modules["stateful_pkg.state"] is project


def test_accepts_a_module_that_answers_any_attribute(project, monkeypatch):
    class AnswersAll(ModuleType):  # Like torch.classes.
        def __getattr__(self, name):
            return object()

    monkeypatch.setitem(sys.modules, "answers_all", AnswersAll("answers_all"))
    state = ProjectState(Path.cwd())
    project.number = 2

    state.restore()

    assert project.number == 1


def test_imports_a_module_of_a_package_without_init_again(project):
    importlib.import_module("stateful_pkg.no_init.early")
    state = ProjectState(Path.cwd())
    package = sys.modules["stateful_pkg.no_init"]
    importlib.import_module("stateful_pkg.no_init.late").names.append("a")

    state.restore()

    assert not hasattr(package, "late")
    assert importlib.import_module("stateful_pkg.no_init.late").names == []
