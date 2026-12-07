import sys

from inline_snapshot import snapshot

from tests.e2e.e2e_utils import run_mutmut_on_project

# Mutants on lines that no test runs: the else branch of make_greeter's inner function, the
# recursion of fibonacci, which the tests only call with 1, and the code under `if False:`.
UNREACHED_MUTANTS = [
    *(f"my_lib.x_make_greeter__mutmut_{i}" for i in range(5, 8)),
    *(f"my_lib.x_fibonacci__mutmut_{i}" for i in range(3, 10)),
    *(f"my_lib.x_create_a_segfault_when_mutated__mutmut_{i}" for i in range(2, 4)),
]


def test_my_lib_result_snapshot():
    result = run_mutmut_on_project("my_lib")
    if sys.version_info < (3, 12):
        # Without sys.monitoring, the stats run records no lines, so these mutants get every test
        # of their function and survive instead of having no test that reaches them.
        mutants = result["mutants/src/my_lib/__init__.py.meta"]
        for mutant in UNREACHED_MUTANTS:
            assert mutants[mutant] == 0, mutant
            mutants[mutant] = 33
    if sys.platform == "win32":
        # ctypes turns the access violation into an OSError on Windows, so that mutant is killed by a failing test.
        mutants = result["mutants/src/my_lib/__init__.py.meta"]
        assert mutants["my_lib.x_create_a_segfault_when_mutated__mutmut_1"] == 1
        mutants["my_lib.x_create_a_segfault_when_mutated__mutmut_1"] = -11
    assert result == snapshot(
        {
            "mutants/src/my_lib/__init__.py.meta": {
                "my_lib.x_hello__mutmut_1": 1,
                "my_lib.x_hello__mutmut_2": 1,
                "my_lib.x_hello__mutmut_3": 1,
                "my_lib.x_badly_tested__mutmut_1": 0,
                "my_lib.x_badly_tested__mutmut_2": 0,
                "my_lib.x_badly_tested__mutmut_3": 0,
                "my_lib.x_untested__mutmut_1": 33,
                "my_lib.x_untested__mutmut_2": 33,
                "my_lib.x_untested__mutmut_3": 33,
                "my_lib.x_make_greeter__mutmut_1": 1,
                "my_lib.x_make_greeter__mutmut_2": 1,
                "my_lib.x_make_greeter__mutmut_3": 1,
                "my_lib.x_make_greeter__mutmut_4": 1,
                "my_lib.x_make_greeter__mutmut_5": 33,
                "my_lib.x_make_greeter__mutmut_6": 33,
                "my_lib.x_make_greeter__mutmut_7": 33,
                "my_lib.x_fibonacci__mutmut_1": 1,
                "my_lib.x_fibonacci__mutmut_2": 0,
                "my_lib.x_fibonacci__mutmut_3": 33,
                "my_lib.x_fibonacci__mutmut_4": 33,
                "my_lib.x_fibonacci__mutmut_5": 33,
                "my_lib.x_fibonacci__mutmut_6": 33,
                "my_lib.x_fibonacci__mutmut_7": 33,
                "my_lib.x_fibonacci__mutmut_8": 33,
                "my_lib.x_fibonacci__mutmut_9": 33,
                "my_lib.x_async_consumer__mutmut_1": 1,
                "my_lib.x_async_consumer__mutmut_2": 1,
                "my_lib.x_async_generator__mutmut_1": 1,
                "my_lib.x_async_generator__mutmut_2": 1,
                "my_lib.x_simple_consumer__mutmut_1": 1,
                "my_lib.x_simple_consumer__mutmut_2": 1,
                "my_lib.x_simple_consumer__mutmut_3": 1,
                "my_lib.x_simple_consumer__mutmut_4": 1,
                "my_lib.x_simple_consumer__mutmut_5": 1,
                "my_lib.x_simple_consumer__mutmut_6": 0,
                "my_lib.x_simple_consumer__mutmut_7": 1,
                "my_lib.x_double_generator__mutmut_1": 1,
                "my_lib.x_double_generator__mutmut_2": 1,
                "my_lib.x_double_generator__mutmut_3": 0,
                "my_lib.x_double_generator__mutmut_4": 0,
                "my_lib.xǁPointǁ__init____mutmut_1": 1,
                "my_lib.xǁPointǁ__init____mutmut_2": 1,
                "my_lib.xǁPointǁabs__mutmut_1": 33,
                "my_lib.xǁPointǁabs__mutmut_2": 33,
                "my_lib.xǁPointǁabs__mutmut_3": 33,
                "my_lib.xǁPointǁabs__mutmut_4": 33,
                "my_lib.xǁPointǁabs__mutmut_5": 33,
                "my_lib.xǁPointǁabs__mutmut_6": 33,
                "my_lib.xǁPointǁadd__mutmut_1": 0,
                "my_lib.xǁPointǁadd__mutmut_2": 1,
                "my_lib.xǁPointǁadd__mutmut_3": 1,
                "my_lib.xǁPointǁadd__mutmut_4": 0,
                "my_lib.xǁPointǁto_origin__mutmut_1": 1,
                "my_lib.xǁPointǁto_origin__mutmut_2": 1,
                "my_lib.xǁPointǁto_origin__mutmut_3": 0,
                "my_lib.xǁPointǁto_origin__mutmut_4": 0,
                "my_lib.xǁPointǁ__len____mutmut_1": 33,
                "my_lib.xǁPointǁfrom_coords__mutmut_1": 1,
                "my_lib.xǁPointǁfrom_coords__mutmut_2": 0,
                "my_lib.xǁPointǁfrom_coords__mutmut_3": 1,
                "my_lib.xǁPointǁfrom_coords__mutmut_4": 1,
                "my_lib.xǁPointǁfrom_coords__mutmut_5": 1,
                "my_lib.xǁPointǁfrom_coords__mutmut_6": 1,
                "my_lib.xǁPointǁpragma_on_staticmethod_decorator__mutmut_1": 1,
                "my_lib.xǁPointǁpragma_on_staticmethod_decorator__mutmut_2": 1,
                "my_lib.xǁPointǁpragma_on_staticmethod_decorator__mutmut_3": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_1": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_2": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_3": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_4": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_5": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_6": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_7": 1,
                "my_lib.xǁPointǁpragma_on_classmethod_decorator__mutmut_8": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_1": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_2": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_3": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_4": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_5": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_6": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_7": 1,
                "my_lib.xǁPointǁskip_multi_decorator__mutmut_8": 1,
                "my_lib.x_escape_sequences__mutmut_1": 1,
                "my_lib.x_escape_sequences__mutmut_2": 0,
                "my_lib.x_escape_sequences__mutmut_3": 1,
                "my_lib.x_escape_sequences__mutmut_4": 0,
                "my_lib.x_create_a_segfault_when_mutated__mutmut_1": -11,
                "my_lib.x_create_a_segfault_when_mutated__mutmut_2": 33,
                "my_lib.x_create_a_segfault_when_mutated__mutmut_3": 33,
                "my_lib.x_some_func__mutmut_1": 0,
                "my_lib.x_some_func__mutmut_2": 0,
                "my_lib.x_some_func__mutmut_3": 1,
                "my_lib.x_func_with_star__mutmut_1": 1,
                "my_lib.x_func_with_star__mutmut_2": 1,
                "my_lib.x_func_with_star__mutmut_3": 1,
                "my_lib.x_func_with_arbitrary_args__mutmut_1": 1,
                "my_lib.xǁColorǁasync_get__mutmut_1": 1,
                "my_lib.xǁColorǁasync_get__mutmut_2": 0,
                "my_lib.xǁColorǁasync_get_all__mutmut_1": 1,
                "my_lib.xǁColorǁasync_get_all__mutmut_2": 0,
                "my_lib.xǁColorǁis_primary__mutmut_1": 1,
                "my_lib.xǁColorǁdarken__mutmut_1": 0,
                "my_lib.xǁColorǁdarken__mutmut_2": 1,
                "my_lib.xǁColorǁfrom_name__mutmut_1": 1,
                "my_lib.xǁ_PrivateClassǁget_question__mutmut_1": 0,
                "my_lib.xǁ_PrivateClassǁget_question__mutmut_2": 0,
                "my_lib.xǁ_PrivateClassǁget_question__mutmut_3": 0,
                "my_lib.xǁ_PrivateClassǁget_answer__mutmut_1": 0,
                "my_lib.x_divide__mutmut_1": 1,
                "my_lib.x_write_into_file__mutmut_1": 1,
                "my_lib.x_write_into_file__mutmut_2": 1,
                "my_lib.x_write_into_file__mutmut_3": 1,
                "my_lib.x_write_into_file__mutmut_4": 1,
                "my_lib.x_write_into_file__mutmut_5": 1,
                "my_lib.x_write_into_file__mutmut_6": 1,
                "my_lib.x_write_into_file__mutmut_7": 1,
                "my_lib.x_write_into_file__mutmut_8": 0,
                "my_lib.x_write_into_file__mutmut_9": 1,
                "my_lib.x_write_into_file__mutmut_10": 1,
            }
        }
    )
