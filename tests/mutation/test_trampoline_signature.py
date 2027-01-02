"""A mutated function has the parameters of the function it replaces (#691), and default values that can be mutated."""

import asyncio
import functools
import inspect
import json
import os
import subprocess
import sys
import textwrap
import traceback
from pathlib import Path
from types import ModuleType

import pytest

import mutmut.mutation.trampoline
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.mutation.trampoline import MutantDict
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.mutation.trampoline import wrap_in_trampoline

SOURCE = '''
from __future__ import annotations
import functools


def keeps_wrapped(function):
    @functools.wraps(function)
    def inner(*args, **kwargs):
        return function(*args, **kwargs)
    return inner


@trampoline()
def every_kind(a: int, b: str = "x", /, c=3, *rest, d, e=5, **others) -> int:
    """Doc."""
    return a, b, c, rest, d, e, others

@trampoline()
def keyword_only(*, a, b=2): return a, b

@trampoline()
def only_rest(*args, **kwargs): return args, kwargs

@trampoline()
def no_parameters(): return 1

@trampoline()
def shadows_builtins(list, BaseException=1, GeneratorExit=2, **module): return list, BaseException, GeneratorExit, module

@trampoline()
def generator(a, b=2): yield a, b

@trampoline()
async def coroutine(a, b=2): return a, b

@trampoline()
async def async_generator(a, *, b=2): yield a, b

@keeps_wrapped
@trampoline()
def decorated(a, b=2): return a, b


class Class:
    @trampoline()
    def method(self, a, b=2, __private=3): return a, b, __private

    @classmethod
    @trampoline(is_classmethod=True)
    def class_method(cls, a, b=2): return a, b

    @staticmethod
    @trampoline()
    def static_method(a, b=2): return a, b
'''

GET = {
    "every_kind": lambda m: m.every_kind,
    "keyword_only": lambda m: m.keyword_only,
    "only_rest": lambda m: m.only_rest,
    "no_parameters": lambda m: m.no_parameters,
    "shadows_builtins": lambda m: m.shadows_builtins,
    "generator": lambda m: m.generator,
    "coroutine": lambda m: m.coroutine,
    "async_generator": lambda m: m.async_generator,
    "decorated": lambda m: m.decorated,
    "method": lambda m: m.Class.method,
    "bound method": lambda m: m.Class().method,
    "class_method": lambda m: m.Class.class_method,
    "static_method": lambda m: m.Class.static_method,
    "partial": lambda m: functools.partial(m.every_kind, 1),
}

READ = {
    "getfullargspec": inspect.getfullargspec,
    "signature": lambda f: str(inspect.signature(f)),
    "signature of the function itself": lambda f: str(inspect.signature(f, follow_wrapped=False)),
    "signature with evaluated annotations": lambda f: str(inspect.signature(f, eval_str=True)),
    "defaults": lambda f: (f.__defaults__, f.__kwdefaults__),
    "code": lambda f: (
        f.__code__.co_name,
        f.__code__.co_argcount,
        f.__code__.co_posonlyargcount,
        f.__code__.co_kwonlyargcount,
        f.__code__.co_varnames[: len(inspect.signature(f, follow_wrapped=False).parameters)],
    ),
    "globals": lambda f: f.__globals__["__name__"],
    "names": lambda f: (f.__name__, f.__qualname__, f.__module__, f.__doc__),
    "error of a wrong call": lambda f: f(1, 2, 3, 4, 5, 6, d=1, unknown=2),
}


def _load(trampoline) -> ModuleType:
    module = ModuleType("signatures")
    module.trampoline = trampoline
    exec(compile(SOURCE, "signatures.py", "exec", dont_inherit=True), vars(module))
    return module


def _identity(is_classmethod=False):
    return lambda function: function


def _mutated(is_classmethod=False):
    def decorator(function):
        mutants = MutantDict()
        wrapper = wrap_in_trampoline(mutants, is_classmethod=is_classmethod)(function)
        mutants["_mutmut_orig"] = function
        return wrapper

    return decorator


@pytest.fixture
def modules(monkeypatch):
    set_mutant_under_test("")
    plain, mutated = _load(_identity), _load(_mutated)
    monkeypatch.setitem(sys.modules, "signatures", plain)
    return plain, mutated


@pytest.mark.parametrize("read", READ)
@pytest.mark.parametrize("name", GET)
def test_a_mutated_function_looks_like_the_original(modules, name, read):
    def result(module):
        try:
            value = READ[read](GET[name](module))
        except (AttributeError, TypeError) as error:
            return f"{type(error).__name__}: {error}"
        return "a coroutine or generator" if hasattr(value, "close") or hasattr(value, "aclose") else value

    plain, mutated = modules
    assert result(mutated) == result(plain)


def test_arguments_reach_the_original(modules):
    _, m = modules
    assert m.every_kind(1, "y", 4, 5, 6, d=7, z=8) == (1, "y", 4, (5, 6), 7, 5, {"z": 8})
    assert m.keyword_only(a=1) == (1, 2)
    assert m.only_rest(1, 2, a=3) == ((1, 2), {"a": 3})
    assert m.no_parameters() == 1
    assert m.shadows_builtins(1, module=2) == (1, 1, 2, {"module": 2})
    assert list(m.generator(1)) == [(1, 2)]
    assert asyncio.run(m.coroutine(1)) == (1, 2)
    assert m.Class().method(1) == (1, 2, 3)
    assert m.Class.static_method(1) == (1, 2)


def test_a_classmethod_without_a_named_cls():
    mutants = MutantDict()

    class Class:
        @classmethod
        @wrap_in_trampoline(mutants, is_classmethod=True)
        def method(*args, k=1):
            raise AssertionError("the trampoline calls the original, not this function")

        @classmethod
        def method__mutmut_orig(*args, k=1):
            return args, k

    mutants["_mutmut_orig"] = Class.method__mutmut_orig
    set_mutant_under_test("")

    assert Class.method(1, 2, k=3) == ((Class, 1, 2), 3)


def test_a_traceback_shows_no_unrelated_line_of_mutmut(modules):
    """The code of the wrapper is not in a file, so its frame has no source line."""
    mutants = MutantDict()

    @wrap_in_trampoline(mutants)
    def fail():
        raise ValueError

    mutants["_mutmut_orig"] = fail.__wrapped__
    with pytest.raises(ValueError) as error:
        fail()
    frames = traceback.extract_tb(error.value.__traceback__)
    assert [(Path(f.filename).name, f.name, f.line) for f in frames[1:]] == [
        ("trampoline.py", "fail", ""),
        (Path(__file__).name, "fail", "raise ValueError"),
    ]


class TestMutantsOfDefaults:
    def _function(self):
        mutants = MutantDict()

        @wrap_in_trampoline(mutants)
        def f(a=1, *, b=2):
            return a, b

        def x_f__mutmut_1(a=100, *, b=2):
            return a, b

        def x_f__mutmut_2(a=1, *, b=None):
            return a, b

        mutants["x_f__mutmut_1"] = x_f__mutmut_1
        mutants["x_f__mutmut_2"] = x_f__mutmut_2
        mutants["_mutmut_orig"] = f.__wrapped__
        return f

    @pytest.fixture(autouse=True)
    def _no_mutant(self, monkeypatch):
        monkeypatch.setattr(mutmut.mutation.trampoline, "_update_defaults", {})
        set_mutant_under_test("")
        yield
        set_mutant_under_test("")

    def test_a_call_uses_the_defaults_of_the_active_mutant(self):
        f = self._function()
        assert f() == (1, 2)
        set_mutant_under_test(f"{__name__}.x_f__mutmut_1")
        assert f() == (100, 2)
        assert f(5) == (5, 2)
        set_mutant_under_test(f"{__name__}.x_f__mutmut_2")
        assert f() == (1, None)
        set_mutant_under_test(f"{__name__}.x_g__mutmut_1")
        assert f() == (1, 2)
        set_mutant_under_test("other_module.x_f__mutmut_1")
        assert f() == (1, 2)

    def test_a_function_defined_while_its_mutant_is_active(self):
        """A new process imports the code with the mutant active."""
        set_mutant_under_test(f"{__name__}.x_f__mutmut_1")
        f = self._function()
        assert f() == (100, 2)
        set_mutant_under_test("")
        assert f() == (1, 2)

    def test_both_functions_of_a_module_that_was_reloaded(self):
        earlier, later = self._function(), self._function()
        set_mutant_under_test(f"{__name__}.x_f__mutmut_1")
        assert earlier() == later() == (100, 2)
        set_mutant_under_test("")
        assert earlier() == later() == (1, 2)


CODE = """
    class Outer:
        def method(self, a, b=2, *, c=3):
            return a, b, c

        @classmethod
        def class_method(cls, a, b=4):
            return a, b

        @staticmethod
        def static_method(a, b=5):
            return a, b

        class Inner:
            def nested(self, b=6):
                return b

    def function(b=7):
        return b

    def generator(b=8):
        yield b

    async def coroutine(b=9):
        return b

    def default_not_used(b=10):
        return b
"""

TESTS = """
    import asyncio
    import inspect

    import defaults_app as app

    def test_calls():
        assert app.Outer().method(1) == (1, 2, 3)
        assert app.Outer.class_method(1) == (1, 4)
        assert app.Outer.static_method(1) == (1, 5)
        assert app.Outer.Inner().nested() == 6
        assert app.function() == 7
        assert list(app.generator()) == [8]
        assert asyncio.run(app.coroutine()) == 9
        assert app.default_not_used(1) == 1

    def test_signature():
        assert inspect.getfullargspec(app.Outer.method).args == ["self", "a", "b"]
"""


@pytest.mark.parametrize(
    "isolation",
    [
        pytest.param('"fork"', marks=pytest.mark.skipif(sys.platform == "win32", reason="no fork on Windows")),
        pytest.param('"forkserver"', marks=pytest.mark.skipif(sys.platform == "win32", reason="no fork on Windows")),
        '"spawn"',
        '"spawn"\nspawn_mutants_per_worker = 20',
    ],
    ids=["fork", "forkserver", "spawn", "warm spawn"],
)
def test_mutants_of_defaults_are_killed(tmp_path, isolation):
    """If the wrapper kept its own defaults, these mutants would survive without any error."""
    source = tmp_path / "src/defaults_app/__init__.py"
    source.parent.mkdir(parents=True)
    source.write_text(textwrap.dedent(CODE))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_defaults_app.py").write_text(textwrap.dedent(TESTS))
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.mutmut]\nsource_paths = ["src/"]\nprocess_isolation = {isolation}\n'
    )
    env = {key: value for key, value in os.environ.items() if key != "MUTANT_UNDER_TEST"}
    result = subprocess.run(
        [sys.executable, "-m", "mutmut", "run", "--max-children", "2"],
        cwd=tmp_path,
        env={**env, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        timeout=100,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    meta = json.loads((tmp_path / "mutants/src/defaults_app/__init__.py.meta").read_text(encoding="utf-8"))
    exit_codes = {key.partition(".")[2]: code for key, code in meta["exit_code_by_key"].items()}
    survived = {name for name, code in exit_codes.items() if code == 0}
    assert survived == {"x_default_not_used__mutmut_1"}
    assert set(exit_codes.values()) == {0, 1}
    assert len(exit_codes) == 9


@pytest.fixture
def page():
    """`page` of a mutated module. Mutant 1 has `number=2`, and mutant 3 changes the body."""
    mutated = mutate_file_contents("test.py", "def page(number=1, size=20):\n    return (number, size)\n")
    assert mutated.mutant_names[0] == "x_page__mutmut_1"
    set_mutant_under_test("")
    namespace = {"__name__": "signature_test_module"}
    exec(mutated.code, namespace)
    yield namespace["page"]
    set_mutant_under_test("")


def test_signature_shows_the_default_of_the_active_mutant(page):
    set_mutant_under_test("signature_test_module.x_page__mutmut_1")

    assert page() == (2, 20)
    assert str(inspect.signature(page)) == "(number=2, size=20)"


def test_call_with_the_defaults_of_the_signature_runs_the_mutant(page):
    """What a command line or web framework does: read the parameters, fill in the defaults, call."""
    set_mutant_under_test("signature_test_module.x_page__mutmut_1")

    arguments = {name: parameter.default for name, parameter in inspect.signature(page).parameters.items()}

    assert page(**arguments) == (2, 20)


def test_signature_is_that_of_the_source_without_a_mutant_of_a_default(page):
    assert str(inspect.signature(page)) == "(number=1, size=20)"

    set_mutant_under_test("signature_test_module.x_page__mutmut_1")
    set_mutant_under_test("")
    assert str(inspect.signature(page)) == "(number=1, size=20)"

    set_mutant_under_test("signature_test_module.x_page__mutmut_3")
    assert str(inspect.signature(page)) == "(number=1, size=20)"
