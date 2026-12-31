"""
Test the trampoline setup.
The functions under test are similar to how file_mutation.py would output the mutated code.
"""

import asyncio
import inspect
import os
import subprocess
import sys
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from typing_extensions import Self

import mutmut.mutation.trampoline
import mutmut.reachability
from mutmut.core import MutmutProgrammaticFailException
from mutmut.mutation.trampoline import get_mutant_under_test
from mutmut.mutation.trampoline import set_dependency_tracking_depth
from mutmut.mutation.trampoline import set_mutant_under_test
from mutmut.mutation.trampoline import wrap_in_trampoline
from mutmut.mutation.trampoline_templates import build_mutants_dict_and_name

mutants_simple_func = {}
mutants_generator_func = {}
mutants_returning_generator_func = {}
mutants_async_func = {}
mutants_async_generator_func = {}
mutants_cleanup_async_gen = {}
mutants_recovering_async_gen = {}
mutants_echo_async_gen = {}
mutants_somenumber__init__ = {}
mutants_somenumber_add = {}
mutants_somenumber_negate = {}
mutants_somenumber_add_zero = {}


@wrap_in_trampoline(mutants_simple_func)
def simple_func(a: int, b: int) -> int:
    return a + b


def simple_func_orig(a: int, b: int) -> int:
    return a + b


def simple_func_1(a: int, b: int) -> int:
    return a - b


@wrap_in_trampoline(mutants_generator_func)
def generator_func(numbers: list[int]):
    for n in numbers:
        yield n * 2


def generator_func_orig(numbers: list[int]):
    for n in numbers:
        yield n * 2


def generator_func_1(numbers: list[int]):
    for n in numbers:
        yield n * 3


@wrap_in_trampoline(mutants_returning_generator_func)
def returning_generator_func(numbers: list[int]):
    for n in numbers:
        yield n * 2
    return "done"


def returning_generator_func_orig(numbers: list[int]):
    for n in numbers:
        yield n * 2
    return "done"


def returning_generator_func_1(numbers: list[int]):
    for n in numbers:
        yield n * 3
    return "done"


@wrap_in_trampoline(mutants_async_func)
async def async_func(a: int, b: int):
    await asyncio.sleep(0)
    return a + b


async def async_func_orig(a: int, b: int):
    await asyncio.sleep(0)
    return a + b


async def async_func_1(a: int, b: int):
    await asyncio.sleep(0)
    return a - b


@wrap_in_trampoline(mutants_async_generator_func)
async def async_generator_func(numbers: list[int]):
    for n in numbers:
        await asyncio.sleep(0)
        yield n * 2


async def async_generator_func_orig(numbers: list[int]):
    for n in numbers:
        await asyncio.sleep(0)
        yield n * 2


async def async_generator_func_1(numbers: list[int]):
    for n in numbers:
        await asyncio.sleep(-1)
        yield n * 3


# Async generators exercising the full protocol (close/throw/send) forwarded through the trampoline.
# These need only an _mutmut_orig entry; the trampoline always runs the original here.


@wrap_in_trampoline(mutants_cleanup_async_gen)
async def cleanup_async_gen(log: list):
    try:
        for n in [1, 2, 3]:
            yield n
    finally:
        log.append("cleaned-up")


async def cleanup_async_gen_orig(log: list):
    try:
        for n in [1, 2, 3]:
            yield n
    finally:
        log.append("cleaned-up")


@wrap_in_trampoline(mutants_recovering_async_gen)
async def recovering_async_gen():
    try:
        yield 1
        yield 2
    except ValueError:
        yield "recovered"


async def recovering_async_gen_orig():
    try:
        yield 1
        yield 2
    except ValueError:
        yield "recovered"


@wrap_in_trampoline(mutants_echo_async_gen)
async def echo_async_gen(received: list):
    while True:
        value = yield
        received.append(value)


async def echo_async_gen_orig(received: list):
    while True:
        value = yield
        received.append(value)


class SomeNumber:
    @wrap_in_trampoline(mutants_somenumber__init__)
    def __init__(self, number: int):
        self.number = number

    def SomeNumberǁ__init__orig(self, number: int):
        self.number = number

    def SomeNumberǁ__init__1(self, number: int):
        self.number = None  # type: ignore

    @wrap_in_trampoline(mutants_somenumber_add)
    def add(self, number: int) -> Self:
        self.number += number
        return self

    def SomeNumberǁadd_orig(self, number: int) -> Self:
        self.number += number
        return self

    def SomeNumberǁadd_1(self, number: int) -> Self:
        self.number -= number
        return self

    @staticmethod
    @wrap_in_trampoline(mutants_somenumber_negate)
    def negate(number: int) -> int:
        return -number

    @staticmethod
    def SomeNumberǁnegate_orig(number: int) -> int:
        return -number

    @staticmethod
    def SomeNumberǁnegate_1(number: int) -> int:
        return +number

    @classmethod
    @wrap_in_trampoline(mutants_somenumber_add_zero, is_classmethod=True)
    def add_zero(cls, number: int) -> Self:
        return cls(number + 0)

    @classmethod
    def SomeNumberǁadd_zero_orig(cls, number: int) -> Self:
        return cls(number + 0)

    @classmethod
    def SomeNumberǁadd_zero_1(cls, number: int) -> Self:
        return cls(number + 1)


class SomeNumberChild(SomeNumber):
    def __init__(self, number: int):
        super().__init__(number)


mutants_simple_func["_mutmut_orig"] = simple_func_orig
mutants_simple_func["simple_func__mutmut_1"] = simple_func_1
mutants_generator_func["_mutmut_orig"] = generator_func_orig
mutants_generator_func["generator_func__mutmut_1"] = generator_func_1
mutants_returning_generator_func["_mutmut_orig"] = returning_generator_func_orig
mutants_returning_generator_func["returning_generator_func__mutmut_1"] = returning_generator_func_1
mutants_async_func["_mutmut_orig"] = async_func_orig
mutants_async_func["async_func__mutmut_1"] = async_func_1
mutants_async_generator_func["_mutmut_orig"] = async_generator_func_orig
mutants_async_generator_func["async_generator_func__mutmut_1"] = async_generator_func_1
mutants_cleanup_async_gen["_mutmut_orig"] = cleanup_async_gen_orig
mutants_recovering_async_gen["_mutmut_orig"] = recovering_async_gen_orig
mutants_echo_async_gen["_mutmut_orig"] = echo_async_gen_orig
mutants_somenumber__init__["_mutmut_orig"] = SomeNumber.SomeNumberǁ__init__orig
mutants_somenumber__init__["SomeNumberǁ__init___mutmut_1"] = SomeNumber.SomeNumberǁ__init__1
mutants_somenumber_add["_mutmut_orig"] = SomeNumber.SomeNumberǁadd_orig
mutants_somenumber_add["SomeNumberǁadd__mutmut_1"] = SomeNumber.SomeNumberǁadd_1
mutants_somenumber_negate["_mutmut_orig"] = SomeNumber.SomeNumberǁnegate_orig
mutants_somenumber_negate["SomeNumberǁnegate__mutmut_1"] = SomeNumber.SomeNumberǁnegate_1
mutants_somenumber_add_zero["_mutmut_orig"] = SomeNumber.SomeNumberǁadd_zero_orig
mutants_somenumber_add_zero["SomeNumberǁadd_zero__mutmut_1"] = SomeNumber.SomeNumberǁadd_zero_1


class TestSimpleFunc:
    def test_trampoline_simple_func_original(self):
        set_mutant_under_test("")
        assert simple_func(2, 3) == 5, "Should call original function"

    def test_trampoline_simple_func_mutated(self):
        set_mutant_under_test("test_trampoline.simple_func__mutmut_1")
        assert simple_func(2, 3) == -1, "Should call mutated function"

    def test_trampoline_simple_func_other_module(self):
        # if we have the same mutant name in a different module, we should not mutate
        set_mutant_under_test("other_test_trampoline.simple_func__mutmut_1")
        assert simple_func(2, 3) == 5, "Should call mutated function"

    def test_trampoline_survives_cleared_environ(self):
        # Tests that scrub os.environ (patch.dict(..., clear=True)) used to
        # make the trampoline fall back to the original function. See #511.
        set_mutant_under_test("test_trampoline.simple_func__mutmut_1")
        with patch.dict(os.environ, {"IN_DOCKER": "1"}, clear=True):
            assert "MUTANT_UNDER_TEST" not in os.environ
            assert simple_func(2, 3) == -1, "Should still call mutated function"

    def test_trampoline_ignores_env_var_changed_in_process(self):
        """
        The active mutant changes only through set_mutant_under_test(), not through MUTANT_UNDER_TEST.

        The trampoline reads a module global on every call instead of os.environ, which costs
        about ten times as much. The env var is read once, when the module is imported.
        """
        set_mutant_under_test("")
        os.environ["MUTANT_UNDER_TEST"] = "test_trampoline.simple_func__mutmut_1"
        assert simple_func(2, 3) == 5, "Should call original function"
        assert get_mutant_under_test() == ""


@pytest.mark.parametrize(
    ("env_var", "value", "getter"),
    [
        pytest.param("MUTANT_UNDER_TEST", "pkg.func__mutmut_1", "get_mutant_under_test", id="mutant-under-test"),
        pytest.param("MUTMUT_DEPENDENCY_DEPTH", "1", "get_dependency_tracking_depth", id="dependency-tracking-depth"),
    ],
)
def test_new_process_reads_env_var_on_import(env_var, value, getter):
    """
    A process that mutmut did not set up takes the active mutant and the dependency tracking depth from its environment.

    pytest-xdist workers of the stats run and subprocesses that tests start import the
    trampoline module fresh and only inherit MUTANT_UNDER_TEST and MUTMUT_DEPENDENCY_DEPTH.
    """
    code = f"from mutmut.mutation.trampoline import {getter}; print({getter}())"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, env_var: value},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == value


class TestAsyncAndGeneratorFunc:
    def test_generator_func_original(self):
        set_mutant_under_test("")
        assert list(generator_func([1, 2, 3])) == [2, 4, 6], "Should call original func"

    def test_generator_func_mutated(self):
        set_mutant_under_test("test_trampoline.generator_func__mutmut_1")
        assert list(generator_func([1, 2, 3])) == [3, 6, 9], "Should call mutated func"

    def test_generator_func_return_value_original(self):
        set_mutant_under_test("")

        def consume():
            result = yield from returning_generator_func([1, 2, 3])
            yield result

        assert list(consume()) == [2, 4, 6, "done"], "Should forward the return value"

    def test_generator_func_return_value_mutated(self):
        set_mutant_under_test("test_trampoline.returning_generator_func__mutmut_1")

        def consume():
            result = yield from returning_generator_func([1, 2, 3])
            yield result

        assert list(consume()) == [3, 6, 9, "done"], "Should forward the return value"

    @pytest.mark.asyncio
    async def test_async_func_original(self):
        set_mutant_under_test("")
        assert await async_func(2, 3) == 5, "Should call original func"

    @pytest.mark.asyncio
    async def test_async_func_mutated(self):
        set_mutant_under_test("test_trampoline.async_func__mutmut_1")
        assert await async_func(2, 3) == -1, "Should call mutated func"

    @pytest.mark.asyncio
    async def test_async_generator_func_original(self):
        set_mutant_under_test("")
        result = []
        async for n in async_generator_func([1, 2, 3]):
            result.append(n)
        assert result == [2, 4, 6], "Should call original func"

    @pytest.mark.asyncio
    async def test_async_generator_func_mutated(self):
        set_mutant_under_test("test_trampoline.async_generator_func__mutmut_1")
        result = []
        async for n in async_generator_func([1, 2, 3]):
            result.append(n)
        assert result == [3, 6, 9], "Should call mutated func"

    def test_simple_func_is_no_coroutine(self):
        """Normal functions should stay normal functions"""
        assert not inspect.iscoroutinefunction(simple_func)
        assert not inspect.isgeneratorfunction(simple_func)
        assert not inspect.isasyncgenfunction(simple_func)

    def test_async_func_is_coroutine(self):
        """The decorated functions should still be coroutines (e.g. checked by FastAPI)"""
        assert inspect.iscoroutinefunction(async_func)

    def test_generator_funcs_is_generator(self):
        """The decorated functions should still be generators"""
        assert inspect.isgeneratorfunction(generator_func)

    def test_async_generator_is_asyncgen(self):
        """The decorated functions should still be async generators"""
        assert inspect.isasyncgenfunction(async_generator_func)


mutants_func_with_defaults = {}
mutants_async_func_with_defaults = {}
mutants_generator_func_with_defaults = {}
mutants_async_generator_func_with_defaults = {}
mutants_holder_make = {}


@wrap_in_trampoline(mutants_func_with_defaults)
def func_with_defaults(name: str, greeting: str = "hello", *, punct: str = "!") -> str:
    return greeting + " " + name + punct


def func_with_defaults__mutmut_orig(name: str, greeting: str = "hello", *, punct: str = "!") -> str:
    return greeting + " " + name + punct


mutants_func_with_defaults["_mutmut_orig"] = func_with_defaults__mutmut_orig


@wrap_in_trampoline(mutants_async_func_with_defaults)
async def async_func_with_defaults(a: int, b: int = 2, *, c: int = 3) -> int:
    return a + b + c


@wrap_in_trampoline(mutants_generator_func_with_defaults)
def generator_func_with_defaults(a: int, b: int = 2, *, c: int = 3):
    yield a + b + c


@wrap_in_trampoline(mutants_async_generator_func_with_defaults)
async def async_generator_func_with_defaults(a: int, b: int = 2, *, c: int = 3):
    yield a + b + c


class DefaultsHolder:
    @classmethod
    @wrap_in_trampoline(mutants_holder_make, is_classmethod=True)
    def make(cls, size: int = 4, *, fill: str = "x") -> str:
        return fill * size

    @classmethod
    def make__mutmut_orig(cls, size: int = 4, *, fill: str = "x") -> str:
        return fill * size


mutants_holder_make["_mutmut_orig"] = DefaultsHolder.make__mutmut_orig


class TestDefaultsArePreserved:
    """Code that reads ``__defaults__`` or ``__kwdefaults__`` gets the function's own values."""

    def test_function_defaults(self):
        assert func_with_defaults.__defaults__ == ("hello",)
        assert func_with_defaults.__kwdefaults__ == {"punct": "!"}

    @pytest.mark.parametrize(
        "func",
        [async_func_with_defaults, generator_func_with_defaults, async_generator_func_with_defaults],
    )
    def test_defaults_of_async_and_generator_functions(self, func):
        assert func.__defaults__ == (2,)
        assert func.__kwdefaults__ == {"c": 3}

    def test_function_without_defaults(self):
        assert simple_func.__defaults__ is None
        assert simple_func.__kwdefaults__ is None

    def test_classmethod_defaults(self):
        assert DefaultsHolder.make.__func__.__defaults__ == (4,)
        assert DefaultsHolder.make.__func__.__kwdefaults__ == {"fill": "x"}

    def test_calls_still_use_the_defaults_of_the_called_function(self):
        set_mutant_under_test("")
        assert func_with_defaults("ada") == "hello ada!"
        assert func_with_defaults("ada", "hi", punct="?") == "hi ada?"
        assert DefaultsHolder.make() == "xxxx"
        assert DefaultsHolder.make(2, fill="y") == "yy"

    def test_defaults_are_the_originals_while_a_mutant_is_active(self):
        """Like ``inspect.signature``, the attributes describe the function as written."""
        mutants_func_with_defaults["func_with_defaults__mutmut_1"] = lambda name, greeting="XX", *, punct="!": "mutated"
        try:
            set_mutant_under_test("test_trampoline.func_with_defaults__mutmut_1")
            assert func_with_defaults("ada") == "mutated"
            assert func_with_defaults.__defaults__ == ("hello",)
        finally:
            del mutants_func_with_defaults["func_with_defaults__mutmut_1"]
            set_mutant_under_test("")

    def test_signature_is_unchanged(self):
        assert (
            str(inspect.signature(func_with_defaults))
            == "(name: str, greeting: str = 'hello', *, punct: str = '!') -> str"
        )
        # the wrapper's own signature can still be read
        assert inspect.signature(func_with_defaults, follow_wrapped=False) == inspect.signature(func_with_defaults)


class TestAsyncGeneratorProtocolForwarding:
    """The async-generator wrapper must transparently forward aclose/athrow/asend.

    Regression tests for https://github.com/boxed/mutmut/issues/525: a bare ``async for`` in the
    wrapper only forwards iteration, so close/throw/send hit the wrapper instead of the wrapped
    generator -- breaking deterministic cleanup and exception injection.
    """

    @pytest.mark.asyncio
    async def test_aclose_runs_cleanup_synchronously(self):
        set_mutant_under_test("")
        log: list = []
        agen = cleanup_async_gen(log)
        assert await agen.__anext__() == 1

        await agen.aclose()

        # The finally: block must run synchronously as part of aclose(), not deferred to GC.
        assert log == ["cleaned-up"]

    @pytest.mark.asyncio
    async def test_athrow_is_forwarded_into_generator(self):
        set_mutant_under_test("")
        agen = recovering_async_gen()
        assert await agen.__anext__() == 1

        # The exception must land at the generator's yield point, where its except handles it.
        assert await agen.athrow(ValueError("boom")) == "recovered"

        await agen.aclose()

    @pytest.mark.asyncio
    async def test_unhandled_athrow_propagates(self):
        set_mutant_under_test("")
        agen = recovering_async_gen()
        assert await agen.__anext__() == 1

        with pytest.raises(KeyError):
            await agen.athrow(KeyError("nope"))

    @pytest.mark.asyncio
    async def test_asend_is_forwarded_into_generator(self):
        set_mutant_under_test("")
        received: list = []
        agen = echo_async_gen(received)
        await agen.asend(None)  # prime
        await agen.asend("first")
        await agen.asend("second")
        await agen.aclose()

        assert received == ["first", "second"]


class TestSimpleClassMethods:
    def test_trampoline_simple_methods_original(self):
        set_mutant_under_test("")
        n = SomeNumber(123)
        assert n.number == 123, "Should call original __init__"

        n.add(1)
        assert n.number == 124, "Should call original add"

    def test_trampoline_simple_methods_init_mutated(self):
        set_mutant_under_test("test_trampoline.SomeNumberǁ__init___mutmut_1")
        n = SomeNumber(123)
        assert n.number is None, "Should call mutated __init__"

    def test_trampoline_sipmle_methods_add_mutated(self):
        set_mutant_under_test("test_trampoline.SomeNumberǁadd__mutmut_1")
        n = SomeNumber(123)
        assert n.number == 123, "Should call original __init__"

        n.add(1)
        assert n.number == 122, "Should call mutated add"


class TestStaticMethods:
    def test_trampoline_staticmethod_original(self):
        set_mutant_under_test("")
        assert SomeNumber.negate(123) == -123, "Should call original negate on class"
        assert SomeNumber(1).negate(123) == -123, "Should call original negate on instance"

    def test_trampoline_staticmethod_mutated(self):
        set_mutant_under_test("test_trampoline.SomeNumberǁnegate__mutmut_1")
        assert SomeNumber.negate(123) == 123, "Should call mutated negate on class"
        assert SomeNumber(1).negate(123) == 123, "Should call mutated negate on instance"


class TestClassMethods:
    def test_trampoline_classmethod_original(self):
        set_mutant_under_test("")
        # on class
        assert type(SomeNumber.add_zero(123)) is SomeNumber, "Should use the class"
        assert SomeNumber.add_zero(123).number == 123, "Should use the original method"
        # on instance
        assert type(SomeNumber(1).add_zero(123)) is SomeNumber, "Should use the class"
        assert SomeNumber(1).add_zero(123).number == 123, "Should use the original method"

    def test_trampoline_classmethod_mutated(self):
        set_mutant_under_test("test_trampoline.SomeNumberǁadd_zero__mutmut_1")
        # on class
        assert type(SomeNumber.add_zero(123)) is SomeNumber, "Should use the class"
        assert SomeNumber.add_zero(123).number == 124, "Should use the mutated method"
        # on instance
        assert type(SomeNumber(1).add_zero(123)) is SomeNumber, "Should use the class"
        assert SomeNumber(1).add_zero(123).number == 124, "Should use the mutated method"

    def test_trampoline_classmethod_baseclass_original(self):
        set_mutant_under_test("")
        assert type(SomeNumberChild.add_zero(123)) is SomeNumberChild, "Should use the subclass"
        # assert type(SomeNumberChild(1).add_zero(123)) is SomeNumberChild, 'Should use the subclass'
        # assert SomeNumberChild.add_zero(123).number == 123, 'Should use the subclass'


mutants_return_value = {}
mutants_call_return_value = {}


@wrap_in_trampoline(mutants_return_value)
def return_value(a: int) -> int:
    return a


def x_return_value__mutmut_orig(a: int) -> int:
    return a


@wrap_in_trampoline(mutants_call_return_value)
def call_return_value(a: int) -> int:
    return return_value(a)


def x_call_return_value__mutmut_orig(a: int) -> int:
    return return_value(a)


mutants_return_value["_mutmut_orig"] = x_return_value__mutmut_orig
mutants_call_return_value["_mutmut_orig"] = x_call_return_value__mutmut_orig


class TestStatsRun:
    @pytest.fixture
    def recorded_hits(self, monkeypatch):
        """Run the trampolines in stats mode and collect the hits they record."""
        hits = []
        monkeypatch.setattr(
            mutmut.mutation.trampoline,
            "record_trampoline_hit",
            lambda name, caller=None: hits.append(name),
        )
        set_mutant_under_test("stats")
        set_dependency_tracking_depth(-1)
        return hits

    def test_dependency_tracking_depth_set_in_process_limits_hits(self, recorded_hits):
        """
        The stats run records only calls up to the dependency tracking depth given to set_dependency_tracking_depth().

        A call at depth 1 (return_value called by call_return_value) is not recorded with depth 1.
        """
        set_dependency_tracking_depth(1)
        assert call_return_value(2) == 2
        assert recorded_hits == [f"{__name__}.x_call_return_value"]

        recorded_hits.clear()
        set_dependency_tracking_depth(-1)
        assert call_return_value(2) == 2
        assert recorded_hits == [f"{__name__}.x_call_return_value", f"{__name__}.x_return_value"]

    def test_qualified_name_is_built_once_per_trampoline(self, recorded_hits, monkeypatch):
        """
        The stats run builds the qualified name of a trampolined function on its first call only.

        A function in an inner loop runs millions of times in one test.
        """
        mutants = {}

        @wrap_in_trampoline(mutants)
        def return_value_once(a: int) -> int:
            return a

        def x_return_value_once__mutmut_orig(a: int) -> int:
            return a

        mutants["_mutmut_orig"] = x_return_value_once__mutmut_orig
        mangle = Mock(wraps=mutmut.mutation.trampoline.mangled_name_from_mutant_name)
        monkeypatch.setattr(mutmut.mutation.trampoline, "mangled_name_from_mutant_name", mangle)

        for _ in range(3):
            assert return_value_once(2) == 2

        assert recorded_hits == [f"{__name__}.x_return_value_once"] * 3
        assert mangle.call_count == 1


def test_call_from_class_body_before_mutants_dict_is_filled():
    """A method called while its class body runs has no mutants-dict entry yet.

    The generated code fills ``_mutmut_orig`` after the class statement, so a
    class attribute computed from one of its own methods used to raise
    ``KeyError: '_mutmut_orig'``. See boxed/mutmut#699.
    """
    mutants = {}

    class C:
        @staticmethod
        @wrap_in_trampoline(mutants)
        def compute(x):
            return x * 2

        CONST = compute(21)

    assert C.CONST == 42


class TestDispatch:
    def test_calls_follow_every_change_of_the_active_mutant(self):
        """
        Each call of a trampoline goes to the function of the mutant active at that moment, however often it changes.

        The trampoline looks the function up once per active mutant and keeps it, so a stale
        lookup would call the previous mutant's function.
        """
        set_mutant_under_test("")
        assert simple_func(2, 3) == 5
        set_mutant_under_test(f"{__name__}.simple_func__mutmut_1")
        assert simple_func(2, 3) == -1
        set_mutant_under_test(f"other_{__name__}.simple_func__mutmut_1")
        assert simple_func(2, 3) == 5
        set_mutant_under_test(f"{__name__}.simple_func__mutmut_1")
        assert simple_func(2, 3) == -1
        set_mutant_under_test("fail")
        with pytest.raises(MutmutProgrammaticFailException):
            simple_func(2, 3)
        set_mutant_under_test("")
        assert simple_func(2, 3) == 5

    def test_a_mutant_name_equal_to_the_last_one_is_found_again(self):
        """
        A mutant name that equals the active one but is another string object selects the same function.

        The trampoline keeps its lookup for the string object it was made for; another object
        with the same text has to give the same result.
        """
        name = f"{__name__}.simple_func__mutmut_1"
        set_mutant_under_test(name)
        assert simple_func(2, 3) == -1
        set_mutant_under_test("".join(name))
        assert simple_func(2, 3) == -1

    @pytest.mark.parametrize(
        ("active_mutant", "expected", "expected_hits"),
        [
            pytest.param("", "original", [], id="no-mutant"),
            pytest.param(f"{__name__}.x_compute__mutmut_1", "mutant", [], id="own-mutant"),
            pytest.param("stats", "original", [f"{__name__}.x_compute"], id="stats-run"),
        ],
    )
    def test_a_call_before_the_mutants_dict_is_filled_is_not_kept(
        self, monkeypatch, active_mutant, expected, expected_hits
    ):
        """
        A function called before its mutants dict is filled still reaches its mutant and the stats run afterwards.

        A method called from its own class body runs before the dict is filled, and falls back to
        the undecorated function. Keeping that function for the active mutant would leave the
        mutant untested, and the function without stats.
        """
        hits = []
        monkeypatch.setattr(
            mutmut.mutation.trampoline, "record_trampoline_hit", lambda name, caller=None: hits.append(name)
        )
        monkeypatch.setattr(mutmut.reachability, "_line_recorder", None)
        set_dependency_tracking_depth(-1)
        set_mutant_under_test(active_mutant)
        mutants = {}

        @wrap_in_trampoline(mutants)
        def compute():
            return "undecorated"

        assert compute() == "undecorated"
        assert hits == []

        def x_compute__mutmut_orig():
            return "original"

        def x_compute__mutmut_1():
            return "mutant"

        mutants["_mutmut_orig"] = x_compute__mutmut_orig
        mutants["x_compute__mutmut_1"] = x_compute__mutmut_1

        assert compute() == expected
        assert hits == expected_hits

    def test_a_call_before_the_mutants_dict_is_filled_does_not_fail_the_forced_fail_run(self):
        """
        A function called before its mutants dict is filled does not raise in the forced fail run, and raises afterwards.

        A method called from its own class body would otherwise make the import of its module
        fail, which stops pytest itself instead of failing a test.
        """
        set_mutant_under_test("fail")
        mutants = {}

        @wrap_in_trampoline(mutants)
        def compute():
            return "undecorated"

        assert compute() == "undecorated"

        mutants["_mutmut_orig"] = compute.__wrapped__
        with pytest.raises(MutmutProgrammaticFailException):
            compute()

    def test_a_call_while_the_mutants_dict_is_being_filled_is_not_kept(self):
        """
        A function called between the generated assignments to its mutants dict still reaches its mutant afterwards.

        Another thread or a ``__del__`` can call it there. Finding the original but not yet the
        active mutant, and keeping the original, would leave the mutant untested.
        """

        def x_compute__mutmut_orig():
            return "original"

        def x_compute__mutmut_1():
            return "mutant"

        mutants = {}

        @wrap_in_trampoline(mutants)
        def compute():
            return "undecorated"

        namespace = {
            "mutants": mutants,
            "x_compute__mutmut_orig": x_compute__mutmut_orig,
            "x_compute__mutmut_1": x_compute__mutmut_1,
        }
        code = build_mutants_dict_and_name(
            mangled_name="x_compute__mutmut",
            mutants=["x_compute__mutmut_1"],
            mutants_dict_name="mutants",
            class_name=None,
        )
        set_mutant_under_test(f"{__name__}.x_compute__mutmut_1")

        for assignment in code.splitlines():
            compute()
            exec(assignment, namespace)

        assert compute() == "mutant"

    def test_a_synchronous_function_runs_one_frame_below_its_caller(self):
        """
        A synchronous mutated function is called through a single trampoline frame.

        Every call of a mutated function goes through the trampoline, millions of times in a
        large test suite, so a second wrapper frame is measurable. One frame of mutmut stays
        between a function and its caller, which ``warnings.warn(stacklevel=...)`` counts too.
        """
        mutants = {}

        @wrap_in_trampoline(mutants)
        def get_caller_names() -> list[str]:
            raise AssertionError("the trampoline calls the original, not this function")

        def x_get_caller_names__mutmut_orig() -> list[str]:
            frame = sys._getframe(1)
            return [frame.f_code.co_name, frame.f_back.f_code.co_name]

        mutants["_mutmut_orig"] = x_get_caller_names__mutmut_orig
        set_mutant_under_test("")

        # The frame of the trampoline has the name of the function it stands for.
        assert get_caller_names() == ["get_caller_names", "test_a_synchronous_function_runs_one_frame_below_its_caller"]
        assert get_caller_names.__name__ == "get_caller_names"
        assert inspect.signature(get_caller_names) == inspect.signature(x_get_caller_names__mutmut_orig)

    def test_a_classmethod_mutant_binds_to_the_subclass(self):
        """
        An active mutant of a classmethod is bound to the class it is called on, also a subclass.

        The trampoline gets the mutant from the class by name on every call.
        """
        set_mutant_under_test(f"{__name__}.SomeNumberǁadd_zero__mutmut_1")
        result = SomeNumberChild.add_zero(123)
        assert type(result) is SomeNumberChild
        assert result.number == 124


class TestLineTracking:
    def test_the_original_is_handed_to_each_new_line_recorder_once(self, monkeypatch):
        """
        In the stats run, a trampoline hands its original function to each line recorder once, not on every call.

        A new recorder, as a new stats run starts one, gets the function on the next call.
        """
        tracked = []
        monkeypatch.setattr(
            mutmut.mutation.trampoline,
            "track_function_lines",
            lambda key, orig: tracked.append((key, orig, mutmut.reachability._line_recorder)),
        )
        monkeypatch.setattr(mutmut.mutation.trampoline, "record_trampoline_hit", lambda name, caller=None: None)
        set_mutant_under_test("stats")
        set_dependency_tracking_depth(-1)
        first_recorder, second_recorder = object(), object()

        monkeypatch.setattr(mutmut.reachability, "_line_recorder", first_recorder)
        for _ in range(3):
            assert return_value(2) == 2
        monkeypatch.setattr(mutmut.reachability, "_line_recorder", second_recorder)
        for _ in range(3):
            assert return_value(2) == 2

        key = f"{__name__}.x_return_value"
        assert tracked == [
            (key, x_return_value__mutmut_orig, first_recorder),
            (key, x_return_value__mutmut_orig, second_recorder),
        ]

    def test_no_function_is_tracked_without_a_line_recorder(self, monkeypatch):
        """
        A stats run without a line recorder (Python before 3.12) hands no function to the recorder.
        """
        tracked = []
        monkeypatch.setattr(mutmut.mutation.trampoline, "track_function_lines", lambda key, orig: tracked.append(key))
        monkeypatch.setattr(mutmut.mutation.trampoline, "record_trampoline_hit", lambda name, caller=None: None)
        monkeypatch.setattr(mutmut.reachability, "_line_recorder", None)
        set_mutant_under_test("stats")

        assert return_value(2) == 2
        assert tracked == []
