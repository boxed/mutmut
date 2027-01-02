Changelog
---------

Unreleased
~~~~~~~~~~

* Fix mutants keeping their results after ``mutants/mutmut-stats.json`` was deleted, or was cut off by a run that was stopped while writing it. Mutmut took the next run for a first one and recorded the tests, the config and the watched files as they were then, so a test or a config that had changed since the results were made was never noticed, in later runs either. Every mutant is now tested again when the file is missing or cannot be read
* Skip dict keyword mutations whose ``XX``-suffixed name collides with an existing keyword argument in the same call, avoiding a ``SyntaxError`` that breaks compilation of the mutated file
* Copy the files that configure pytest to the mutants directory: ``pytest.ini``, ``.pytest.ini``, ``pytest.toml``, ``.pytest.toml``, ``tox.ini`` and the ``conftest.py`` of the project directory. Without a copy pytest used the config file of the project directory and read its paths relative to that directory, so with ``pythonpath = src`` in ``pytest.ini`` the tests imported the code that is not mutated and the run stopped with "could not find any test case for any mutant". The fixtures of a ``conftest.py`` next to ``pyproject.toml`` were not found. The ``conftest.py`` is not copied when pytest takes its config from a directory above the project, where pytest loads it from the project directory
* Fix ``mutmut show``, ``mutmut apply`` and ``mutmut export-html`` failing with ``AssertionError`` when a function has ``__mutmut_`` in its name, or is a top-level function whose name starts with ``_mutmut_``. Mutmut cut the name of the function out of the name of the mutant at the first ``__mutmut_``, not at the one it appends. If you have such a function, delete the ``mutants`` directory once: the tests of the function are recorded under the cut name there, and its mutants are reported as "no tests" when they are tested again
* Avoid segfaults on macOS with ``process_isolation = "forkserver"`` when tests import a native library that queries the system proxy settings, such as pyarrow. Mutmut sets ``OS_ACTIVITY_MODE=disable`` for the test processes, which turns off the logging of macOS there, unless you set that variable yourself (`#757`)
* Fix files that were deleted from the project staying in the mutants directory: a test file in the project directory, a ``tests`` directory or another ``also_copy`` entry that is gone as a whole, and a source path that names a single file. pytest went on collecting the copy of a deleted or renamed test file there, so its tests still killed mutants. Mutmut removed such copies only inside a directory that still exists
* Fix ``mutmut run`` stopping with "could not find any test case for any mutant" when ``only_mutate`` excludes a file named ``x_*.py`` and the tested functions are in the ``__init__.py`` of its package. Mutmut took the functions of that package for functions outside ``only_mutate``, and did not see that the functions of an excluded file in a package named ``x_*`` are
* Add ``mutmut export-html --only-survivors``, which only reports on the files that have a surviving mutant. The summary still counts all mutants of those files (`#214`)
* Add ``mutmut prepare``, which generates the mutants and collects the stats like ``mutmut run``, and stops before it tests a mutant. With ``--no-stats`` it only generates the mutants, so that ``mutmut results --all true`` can list them without running any test (`#753`)
* Fix the results of a source file getting lost when you stop the run at the moment that mutmut writes them
* Fix the mutants of a property with a setter or a deleter keeping their results after the getter was edited. The mutants are those of the getter, but mutmut compared the hash of the last function with that name, which is the setter. The hash now covers every definition of the name, so mutants of such properties, and of functions with ``@overload`` definitions, are tested again once
* Count a mutant that raises ``KeyboardInterrupt`` in a test as killed. It was reported as "check was interrupted by user", in none of the counts of the progress line. Results of earlier runs are shown this way too. That status is gone: a mutant that is being tested when you stop the run is "not checked", as before. ``check_was_interrupted_by_user`` in ``mutmut-cicd-stats.json`` is now always 0 (`#758`)
* Fix tests with non-ASCII characters in a parametrized test ID not being found against a mutant, which made the mutant suspicious. pytest escaped the ID again when it collected the tests again in the same process, so the recorded test name no longer matched (`#632`)
* Fix ``inspect.getfullargspec`` and ``inspect.signature(..., follow_wrapped=False)`` giving ``(*args, **kwargs)`` for mutated functions, which made ``mutmut run`` stop if the code or its tests read them. The function that replaces a mutated one now has exactly the same parameters. This also makes calls of mutated functions faster (`#691`)
* Fix every mutant of a function being reported as "caught by type check" when the function already has a type error whose message names the copy it is in. mypy does that with ``Name "x" already defined on line 12``, and pyrefly with the name of a class that is defined in the function. Mutmut took the error for a new one in each mutant, because the message differs from that of the unmutated copy
* Add a ``test_import_time_mutants`` config that tests the mutants of functions that run while your code is imported, which were reported as "no tests" or survived. Each of them runs the whole test suite in a new process that imports the code with the mutant active (`#641`)
* Give each test its own time limit when testing a mutant, ``(duration + timeout_constant) * timeout_multiplier``, so that a mutant that hangs in its first test no longer holds a worker for the time limit of all its tests (`#695`)
* Fix mutants being reported as "no tests" when their code is mutated for the first time and its tests did not change, e.g. after a change of ``do_not_mutate`` or ``source_paths``, or without its ``# pragma: no mutate block``. Mutmut now collects the stats of all tests again when it knows no tests for a newly mutated function
* Fix every mutant being reported as killed, without a test being run, when ``mutmut run`` is started under a hard CPU time limit that is lower than the limit mutmut gives a mutant, which is at least 30 seconds with the default timeouts. ``ulimit -t``, ``LimitCPU=`` of systemd and ``docker run --ulimit cpu=...`` set such a limit. A process cannot raise its hard limit, so the worker failed before it ran the tests and ended with exit code 1. Mutmut now stays within the limit that is set, and a mutant that uses it up is a timeout
* Reuse generated mutants from a restored ``mutants/`` directory even when source files have newer modification times, as long as their contents match the recorded source digest and generation fingerprint, and the same version of mutmut generated them. Caches without per-file fingerprints fall back to modification-time checks until regenerated, ``mutate_only_covered_lines`` still re-copies files whose modification time is not older than their copy, and ``mutmut export-html`` no longer warns when a newer file matches its recorded digest (`#741`)
* Add a ``confirm_survivors`` config that runs the whole test suite on every mutant that survived its selected tests, to find the survivors that only look like it because the selection missed a test (`#535`)
* Remove ``setproctitle`` and the ``use_setproctitle`` config. Mutmut no longer shows the name of the mutant in the process list. The config is ignored if you still set it. This also fixes ``mutmut --help`` failing with ``FileNotFoundError`` in a directory without a project to mutate (`#736`)
* Fix ``cache_invalidation_exclude`` and the default exclusions not matching changed files when the project is in a subdirectory of its git repository. Mutmut took the paths from ``git diff``, which are relative to the root of the repository
* Treat a bare string for a list config in ``pyproject.toml`` (such as ``source_paths = "src"``) as a one-item list, like ``setup.cfg``, instead of iterating it character by character
* Fix an edited source file keeping its old mutants and results if a tool set the file's old modification time again. Mutmut now compares the content of Python source files, and generates existing mutants once more to save what they were made from. Results of unchanged functions are kept. A ``check_only_ctime`` config reads only the files whose ``ctime`` changed, for projects where reading all of them is slow (`#728`)
* Fix ``mutmut apply`` changing the line endings of the whole file (CRLF became LF, and on Windows LF became CRLF) and dropping a UTF-8 byte order mark (`#738`)
* Say which test killed a mutant: ``mutmut show <mutant>`` and ``mutmut browse`` name the first test that failed, without ``record_all_killers`` too. Results of earlier runs say it once the mutant is tested again. ``browse`` also lists the tests recorded with ``record_all_killers`` (`#444`)
* Fix ``mutmut browse`` reading brackets in a type checker error, such as ``list[str]``, as console markup and dropping them
* Re-test callers when a helper outside ``only_mutate`` changes. Rebuild existing stats once to record which tests call those helpers (`#720`)
* Fix ``mutmut results --all`` failing with "Option '--all' requires an argument". ``--all true`` still works
* Faster ``mutmut run`` for source files with many mutants: mutmut writes the results of a file after each of its mutants, which now takes about a quarter of the time. The ``.meta`` files in the mutants directory are no longer indented
* Faster ``mutmut run`` when no mutant needs testing, such as a re-run with nothing changed: it skips the clean test run and the forced fail check, which only gate the mutants that run. Such a run no longer stops when the test suite fails on the unmutated code; the first run that tests a mutant still does. Fix such a run sometimes ending with ``ZeroDivisionError`` when it printed the mutations per second (`#704`)
* Add a ``record_all_killers`` config that runs every covering test of a mutant instead of stopping at the first failure, and records each killing test. ``mutmut show <mutant>`` prints them
* Add a ``do_not_mutate_node_patterns`` config. Its regexes skip the smallest node of the syntax tree that contains a match: ``'\bhelp='`` skips one argument of a call, and ``'logger\.\w+\('`` skips a whole call. ``do_not_mutate_patterns`` skips every expression on a matched line (`#713`)
* Add ``mutmut export-html``, which writes a static HTML report of the last run with one page per source file: the source with the lines that have mutants highlighted, and the diff of each mutant under the line it changes. Pass files or directories to report on only those (`#193`)
* Add ``mutmut junitxml``, which prints the results of the last run as JUnit XML with one test case per mutant: a survived mutant is a failure, and a timeout, a segfault or a pytest error an error, each with its diff. ``--suspicious-policy`` and ``--untested-policy`` say how suspicious and untested mutants are reported (`#344`)
* Show the number of mutants that made the tests segfault (💥) in the progress line of ``mutmut run`` when there is one. They were in none of its counts. The README now says what each emoji means (`#560`)
* Report a mutant that makes pytest fail with an internal error as "pytest error" (🚨) instead of killed, since no test failed. Like a segfault, it no longer counts as killed in the mutation score of ``mutmut badge``. Results of earlier runs are shown this way too (`#722`)
* Add ``mutmut run --exit-code``, which makes the exit code say what the run found, with the codes of mutmut 2 added together: 2 if a mutant survived (or has no tests), 4 if one timed out, 8 if one is suspicious, 16 if one segfaulted, and 32 if one made pytest itself fail. 1 means mutmut failed or was stopped. Without the flag nothing changes (`#442`)
* Faster calls of mutated functions, which all go through a trampoline: it looks up the function to call once per active mutant instead of on every call, a synchronous function no longer gets a second wrapper frame, the arguments are no longer copied into a list, and on Python 3.12 and later the stats run sets the caller of each call on the ``ContextVar`` directly. Measured on Python 3.14, a call takes about 200 instead of 600 to 650 ns in a mutant's tests, and about 670 instead of 1,240 ns in the stats run. On pypdf's 69 timed tests, mutmut adds 3.1 s instead of 6.6 s in a mutant's tests (median of 5 runs), and a full run on pypdf takes about 10.1 instead of 13.7 hours (estimated from a sample of its mutants)
* Faster start of each mutant's process with ``process_isolation = "spawn"``, the default on Windows: mutated code and the worker no longer import libcst, which only generating mutants needs. That takes about 0.3 s off every worker start (`#694`)
* Run only the tests that reach the line a mutant changes. On Python 3.12 and later the stats run records with ``sys.monitoring`` which lines of each mutated function every test runs. A mutant then gets only the tests that ran the statement it changes, and a mutant on a line that no test runs is reported as "no tests" without running anything. The line data of a function is only used while its source is the same as in the stats run; older Pythons keep the mapping per function
* Faster ``process_isolation = "spawn"``, the default on Windows: each worker gets its job from a background thread. A job larger than the pipe buffer (4 KiB on Windows) blocked mutmut until the new worker had imported pytest, so few workers ran at once (`#693`)
* Also mutate the methods of nested classes (`#682`)
* Add a ``spawn_mutants_per_worker`` config, which makes ``process_isolation = "spawn"``, the default on Windows, about 2 to 3 times faster on projects where most mutants are killed. A worker then collects the tests once and tests that many mutants. It only settles a mutant when a test fails with it, passes without it and fails with it again; every other mutant is still tested in a new process (`#705`)
* Mutate decorated functions. The decorators stay on the trampoline only, so they run once as without mutmut, and their arguments are not mutated. Still skipped: ``@overload``, ``.setter``/``.getter``/``.deleter`` and ``.register``, which define several functions under one name, caching decorators (``cache``, ``lru_cache``, ``cached_property``), and decorators that compile the function (numba's ``jit``/``njit``/``vectorize``, ``torch.jit.script``) (`#387`, `#623`)
* Mutate floats below 1e-5 or above 1e5 by doubling them instead of adding one, which gave a mutant identical to the original for literals like ``1e16`` (`#238`, `#690`)
* Stop with an error when the forced fail check can't run any test (a pytest internal error, or no tests collected) instead of going on as if it had passed (`#647`, `#649`)
* Stop with an error when the type checker fails to run (an unknown flag, a crash) instead of reading its empty output as no type errors (`#669`)
* Fix files with unchanged source keeping their old mutants after a change of ``disable_mutation_types`` or ``do_not_mutate_patterns`` (`#716`)
* Fix a mutant that makes a test module or a ``conftest.py`` fail to import reported as suspicious under ``spawn`` or ``forkserver`` without collection warmup, instead of killed (`#679`)
* Fix the warning about changed dependency files, which said that cached results were kept although mutmut had reset them because its config changed. ``mutmut run`` now says how many mutants it re-tests for this reason (`#718`)
* Fix the line data of a function being reused after its source changed when a form feed, or another character that ``str.splitlines`` treats as a line break and Python does not, stands above it, which could leave out the test that kills a mutant. ``do_not_mutate_patterns`` also matched the wrong lines after such a character
* Fix a function whose module a test reloads having no lines recorded after the reload, so the test could be left out for a mutant on a line it ran only after the reload
* Fix the lines of a method recorded from a wrapper when a class decorator wraps the methods with ``functools.wraps``, so the test that kills a mutant could be left out and a test that never reaches its line kept. A wrapper that takes the name of the function it wraps but not its ``__wrapped__``, or whose ``__wrapped__`` chain loops, has no lines recorded, and its mutants get every test that calls it
* Fix the mutants of a decorated function getting no tests, or the wrong ones, on Python 3.12 and later. Its lines were counted from its first decorator, but the copy the stats run records only keeps ``staticmethod`` and ``classmethod``, so the lines did not match the source. They are now counted from ``def``
* Fix ``process_isolation = "forkserver"`` storing a duration of 0 for every mutant, so ``mutmut browse`` showed no times
* Fix the wall-clock timeout sending ``SIGXCPU`` to a pid after its worker had exited, when the OS may have given that pid to another process. One refused signal (``PermissionError``) also stopped every later wall-clock timeout of the run (`#670`)
* Fix ``__defaults__`` and ``__kwdefaults__`` of mutated functions being ``None`` since 3.6.0 (`#691`)
* Fix test files deleted from the project still running from the mutants directory (`#636`)
* Fix the stats run failing when a test starts a fresh Python process in the mutants directory and ``mutants_dir`` is an absolute path, or a relative one that points back to that directory: the process read the config mutmut copied there and rejected its ``mutants_dir`` (`#698`)
* Fix ``mutmut print-time-estimates`` deleting the map of which tests cover which functions from the stats cache (`#689`)
* Fix stale results after a function changes: re-test the cached mutants of every function that shares a test with a changed or deleted function. A test such as ``y = g(x); assert f(y) == expected`` kills the mutants of ``g`` through ``f``, which ``g`` never calls, so a change that weakens ``f`` could leave a stale "killed" verdict on ``g`` (`#597`)
* Fix processes that a mutant's tests start and never stop, such as a joblib or multiprocessing pool, outliving the run. Each mutant's worker now leads its own process group, which mutmut ends once the worker has exited. ``SIGTERM`` and ``SIGHUP`` stop a run the way Ctrl-C does. Fix ``process_isolation = "fork"`` crashing with ``KeyError`` when a process that is not a worker exits, e.g. with mutmut as PID 1 in a container (`#584`)
* Fix source files deleted from the project staying in the mutants directory, where tests could still import them (`#472`)
* Fix ``mutmut run`` crashing on a socket or a named pipe in a source path or an ``also_copy`` directory. Such files are left out of the mutants directory (`#517`)
* Fix ``mutate_only_covered_lines`` leaving out mutants when a file is mutated again in a later run: coverage was measured on the mutated code of the last run, whose lines are not those of the source, so covered lines looked uncovered and a re-run had fewer mutants than a run from scratch. A source file that changed is now copied again before coverage is measured. This also brings a changed data file in a source path to the mutants directory, where the copy of the first run used to stay (`#555`)
* Fix a function that is new in a re-run, or newly called by a changed function, reported as "no tests" though a test reaches it, when no test file changed. The tests that reach a changed function are now run again to record which functions they reach
* Fix ``type_check_command`` ending the run with ``Could not find mutant for type error`` when a type error is outside the mutants, e.g. when the source itself has a type error, or when mypy takes the type of an attribute from a mutant like ``self.x = 1`` and then reports the methods above it. A mutant is now filtered out only for a type error that the unmutated copy of its function does not have in the same place; other errors filter out no mutant (`#541`)
* Fix ``python -m mutmut run`` on Windows, which stopped while generating mutants with ``A worker process died unexpectedly``. The ``mutmut`` command was not affected
* Copy ``manage.py`` to the mutants directory by default. Without it, pytest-django found the ``manage.py`` of the project directory and put that directory first on the Python path, so the tests of a Django project ran the code that is not mutated and the run stopped with "could not find any test case for any mutant" (`#456`)
* Copy ``pyrefly.toml`` to the mutants directory by default. Without it, a ``type_check_command`` with pyrefly used the ``pyrefly.toml`` of the project directory and checked the whole project: a type error outside the mutants directory stopped the run with ``ValueError: ... is not in the subpath of ...``, or no mutant was filtered out
* Explain how to use ``only_mutate`` when the stats run fails and ``source_paths`` names a single file inside a package, whose other modules are then not copied (`#723`)
* Fix the ``type_check_command`` that the README gives for pyrefly, which stopped the run when ``.gitignore`` lists ``mutants/``. It now has ``--use-ignore-files=false``
* Fix ``mutate_only_covered_lines`` leaving out mutants on lines that only run in a child process that a test forks, such as a ``multiprocessing.Process``. The workers of a ``multiprocessing.Pool`` count only after ``close()`` and ``join()``, since leaving its ``with`` block terminates them (`#730`)
* Fix ``mutate_only_covered_lines`` generating no mutants when coverage.py is configured with ``relative_files = true``
* Fix ``mutmut run`` stopping with ``PragmaParseError: Cannot open no mutate context`` when a ``# pragma: no mutate block`` comes after the last statement of a block and another pragma follows later in the file (`#748`)
* A ``# pragma: no mutate block`` above the first statement of a file now skips the whole file. It had no effect before, and ``mutmut run`` stopped with ``PragmaParseError`` if the file had another such pragma
* Fix mutants reported as survived, or as having no tests, when only a child process that a test forks calls their function. Rebuild existing stats once to record those calls (`#687`)
* Stop with an explanation when the tests use Hypothesis, since their results can be wrong: with ``process_isolation = "fork"``, a ``@given`` method of a class made mutants look killed that no test kills. Set the new ``allow_hypothesis`` config to run such tests anyway (`#733`)
* Document how to use mutmut with Django (`#456`, `#503`, `#504`)
* Fix ``also_copy`` files whose directory doesn't exist in the mutants directory failing to copy (`#674`)
* Fix ``mutmut run`` stopping with ``SyntaxError: 'break', 'continue' and 'return' cannot appear in an except* block`` when a function has a loop with ``break`` inside ``except*``. ``break`` is no longer mutated to ``return`` there, nor in a loop in the body of a class defined inside a function
* Fix ``mutmut run`` stopping with ``SyntaxError: mapping pattern checks duplicate key`` when mutating a key in a mapping pattern makes it equal to another key, like ``case {0: a, 1: b}`` -> ``case {1: a, 1: b}``. Such mutants are no longer generated
* Fix type checking of module-level ``@overload`` functions: the mutant dict no longer separates the overloads from the implementation (`#663`, `#668`)
* Fix ``mutmut apply``, ``show`` and ``browse`` using the first ``@overload`` stub instead of the implementation (`#671`)
* Faster "Generating mutants" when files have not changed since the last run, and for files that are not mutated: they are handled without starting a worker process. Under the spawn start method, the only one on Windows, every worker started a new Python that imported all of mutmut (`#703`)

3.10.0
~~~~~~

* Add a ``pytest_add_cli_args_clean_run`` config for pytest arguments of the clean run alone. The stats run and the run of each mutant leave them out, so the clean run of a large suite can spread over pytest-xdist workers with ``["-n", "auto"]``

* Add a ``pytest_add_cli_args_stats_run`` config for pytest arguments of the stats run alone. Under pytest-xdist each worker records which of its tests reach which function and returns them to mutmut, so the stats come out the same as a serial run's. Workers of both runs import the mutated code first, whatever ``sys.path`` pytest-xdist froze for them

* Faster calls of mutated functions in every run: the trampoline reads the active mutant from a module global instead of ``os.environ``, which takes 30 to 40 % off each call. ``MUTANT_UNDER_TEST`` and ``MUTMUT_DEPENDENCY_DEPTH`` are read once, when a process imports mutmut; setting them later in a running process has no effect

* Much faster ``type_check_command`` filtering: type errors are mapped to mutants through the line ranges recorded when the mutants were generated, instead of re-parsing every mutated file with a type error with libcst, which took most of the run time on large codebases (`#660`)

* With ``process_isolation = "forkserver"``, run a mutant's fastest tests first, as the other runners do, so a killed mutant doesn't wait behind slow tests (`#652`)

* Fix ``forkserver`` dropping pytest's output when the stats run or the clean run fails (`#662`, `#664`)

* Fix ``mutmut run`` with a ``name__mutmut_*`` pattern running the whole test suite in the clean-test check, and ``?`` or ``[...]`` patterns crashing (`#592`, `#659`)

* Fix modules failing to import when a class's metaclass overrides ``__getattribute__``, for example pypdf's ``CatalogDictionary`` (`#651`)

3.9.0
~~~~~

* Run natively on Windows. A new ``spawn`` value for ``process_isolation`` starts a fresh Python process per mutant, and is used automatically on Windows, where ``fork`` and ``forkserver`` fall back to it with a warning (`#397`, `#640`)

* Add a ``mutants_dir`` config to write mutants, metadata and logs somewhere other than ``./mutants/`` (`#648`)

* Add a ``disable_mutation_types`` config to turn off mutation types that are not useful for your codebase, for example ``["string.lower", "string.upper"]`` (`#579`)

* Add a ``preload_modules`` config to list the modules the fork server imports directly, instead of in a separate ``preload_modules_file`` (`#650`)

* Add ``mutmut.is_mutmut_generated_name`` so tests that inspect modules or classes can skip the functions and dicts mutmut adds to mutated code (`#587`)

* Re-run mutants when tests are edited or added. Previously only source changes invalidated cached results, so a removed assertion left its mutants as killed, and a new test didn't kill survivors until ``mutants/`` was deleted (`#626`, `#635`)

* ``mutmut browse`` hides mutants inside code removed by a surviving mutant (for example the mutants inside ``foo(a + 1)`` when ``x = foo(a + 1)`` -> ``x = None`` survives). Press ``s`` to show them (`#367`, `#628`)

* Much faster runs with many cached mutants: the status line was redrawn on every loop iteration instead of at most every 0.1 seconds. A fully cached run of 58,270 mutants went from 286 s to 69 s (`#413`, `#633`)

* Fix ``typing.Protocol`` classes being mutated. The generated mutant methods became members of the protocol, so classes implementing it no longer conformed, and ``type_check_command`` either crashed with "Could not find mutant for type error" or discarded unrelated mutants as caught by the type checker. Methods of protocols, including default implementations, are no longer mutated (`#590`, `#591`)

* Fix ``type_check_command`` crashing with "Could not find mutant for type error" on the ``# type: ignore`` comments mutmut generates, for example with mypy's ``ignore-without-code`` (`#638`, `#639`)

* Fix every mutant being reported as a segfault on macOS when tests build an HTTP client (requests, httpx, aiohttp), because the system proxy lookup is not fork-safe (`#619`)

* Fix an exception from the test run reporting the mutant as killed instead of suspicious (`#601`, `#621`)

* Fix ``mutmut apply`` writing a mutant into a different function or method with the same name (`#624`, `#625`)

* Fix functions only called at import time being counted as covered by the first test, so their mutants were reported as survived instead of no tests (`#646`)

* Fix "Generating mutants" hanging forever when a worker process dies, for example from running out of memory. It now fails with an error naming the file being processed (`#642`, `#645`)

* Fix stats collection crashing when tests run mutated code in a subprocess with another working directory (`#644`)

* Fix stats collection crashing on ``@dataclass`` methods when ``max_stack_depth`` is set (`#643`)

* Fix a segfault during stats collection on Python < 3.12 when a garbage-collected object has a mutated ``__del__`` (`#596`, `#637`)

* Fix a crash when a ``mutants/*.meta`` file was left empty or truncated by a killed run (`#630`)

* Fix ``**/`` in ``cache_invalidation_files`` and ``cache_invalidation_exclude`` not matching files at the top level of the directory, so ``tests/**/*.py`` missed ``tests/test_ops.py`` (`#627`, `#634`)

* Fix ``# pragma: no mutate`` being ignored on the last line of a multi-line statement (`#629`)

* Fix unary operator removal dropping needed parentheses (`#602`, `#606`)

* Don't produce invalid ``case +2`` mutants from ``case -2`` in ``match`` statements (`#583`, `#589`)

3.8.1
~~~~~

* Fix stats collection crashing with pytest 9.2 (`#615`, `#616`)

* Fix ``# pragma: no mutate`` being ignored inside multi-line statements (`#614`)

* Don't produce equivalent case mutants inside string escape sequences like `` `` and ``\N{...}`` (`#609`, `#611`)

* Fix enums with a custom ``__init__`` failing to import under mutmut (`#600`, `#603`)

* Fix crash when mutating float literals too large for a float, like ``1e999`` (`#604`, `#605`)

* Fix crash when mypy reports no errors (`#598`, `#599`)

3.8.0
~~~~~~~~~~

* Fix obsolete test names never being removed from ``mutants/mutmut-stats.json`` (`#564`)

* Fix ``# pragma: no mutate block`` being silently ignored when placed on an ``else``, ``except``, ``except*`` or ``finally`` header, and on the ``try`` line of a ``try``/``except*`` (`#559`)

* Fix ``# pragma: no mutate`` being silently ignored on ``match`` and ``case`` headers (`#554`)

* Fix mutants being reported as survived when a test uses ``patch.dict(os.environ, ..., clear=True)`` (`#511`, `#552`)

* Fix `mutate_only_covered_lines` mutating code that coverage.py excludes from measurement (`# pragma: no cover`, `exclude_lines`, `exclude_also`) (`#547`)

* Fix mutations that delete ignored code. Dropping a `case` from a `match`, or an argument from a call, is a mutation of the enclosing node, so it used to be made even when the removed lines were themselves ignored (`#547`)

* Fix methods of decorated classes (for example `@dataclass`) not being mutated (`#480`, `#539`)

* Fix time measurement including test setup/teardown instead of only the main test run (`#544`)

* Fix mutants stopped by the CPU-time limit being reported as killed instead of timed out (`#565`)

* Fix ``mutate_only_covered_lines`` breaking when the test suite imports a dependency that cannot be initialized twice in one process, which raised for numpy and libyaml, produced misleading type errors for cryptography, and segfaulted for asyncpg. Coverage is now gathered in a separate process, so the modules the coverage run imports are no longer unloaded and re-imported in the main process (`#528`, `#566`)

* Mutate the condition of ternary expressions (`#196`, `#546`)

* Add a ``process_isolation`` config for choosing which process mutant workers are forked from. The new ``forkserver`` strategy keeps mutmut's main process free of pytest and your ``conftest.py``, routing every fork through a dedicated fork server process, for test setups that are not fork-safe (``gevent``, ``grpc``, ``torch``). Tune what it preloads with ``forkserver_warmup`` (`#578`, `#566`)

* Add a `badge` command that writes a shields.io endpoint file, for publishing the mutation score (`#549`)

* Support python3.15 (`#551`)

3.7.0
~~~~~

* Fix the trampoline dropping a generator's return value, so ``yield from`` on a mutated generator no longer yields ``None`` instead of its result

* Fix async generators, so that `aclose()`/`athrow()` are handled by the `except`/`finally` blocks of the mutated function instead of being swallowed by the trampoline

* Fix `max_stack_depth` when a test changes the working directory (for example via a tmpdir fixture)

* Fix `type_check_command` reporting type errors in copied files that have no mutants

* Per-function source hashing for incremental cache invalidation — only re-test mutants in functions that changed

* Cross-call dependency tracking — invalidate mutants in callers when a called function changes

* Use git to detect non-Python dependency file changes; falls back to a curated file list when git is unavailable

* Add `cache_invalidation_exclude` config to suppress noisy files from change detection

* Add `use_git_change_detection` config (default true) to opt out of git-based detection

* Add `uv.lock`, `poetry.lock`, `Pipfile.lock`, and `pdm.lock` to the list of files copied by default

* Invalidate cached results automatically when result-affecting config fields change

* Make `mutmut browse`, `show` and `apply` much faster and use far less memory, by storing where each mutant is in the mutated file instead of parsing the whole file to find it

3.6.0
~~~~~

* Add `# pragma: no mutate block` and `# pragma: no mutate start/end` comments

* Add `do_not_mutate_patterns` to disable mutations with a regex

* Add `only_mutate` config to select which files get mutated

* Also mutate methods decorated with (only) `@staticmethod` or `@classmethod`

* Add `use_setproctitle` option to disable process renaming (automatically disabled on MacOS)

* Add (unstable) `timeout_multiplier` and `timeout_constant` options

* Rename `paths_to_mutate` to `source_paths`

* Deprecate `tests_dir` in favor of `pytest_add_cli_args_test_selection`

* Change `max_stack_depth` to only consider functions inside `source_paths`

* Disable mutation of enums and `@staticmethod`/`@classmethod` methods when `type_check_command` is set, as these mutations break type checking

* Fix mutation for enum class methods

* Fix mutate_only_covered_lines when project uses custom coverage.py config

* Fix execution when running mutmut via `python -m mutmut run`

* Fix mutation of `class _SomePrivateClass` class methods

* Fix mutation of default args

* Fix `mutmut browse` crash when no file is selected yet

* Fix timeout checker looking up the wrong mutant's expected test time, which could cause mutants to hang

* Compare stats paths after resolving symlinks

* Warn when mutmut cannot match mutants with the collected stats

3.5.0
~~~~~

* Filter mutants based on type annotations. This feature needs to be turned on with the `type_check_command` config.

* Show error message when running on Windows

* Save mutation stats for use with CI/CD pipeline (#460)

* Async functions fixed

* Fix for functions with positional only arguments

* Support signatures with PEP 649 deferred annotations


3.4.0
~~~~~

* Add action to view tests for mutant

* Add basic description for all results in mutmut browse

* Add description for timeout mutants

* Early exit when stats find no tests for any mutant

* Support python 3.14

* Performance improvements

* Fix `mutate_only_covered_lines` when files are excluded from test run

* Add `pytest_add_cli_args` and `pytest_add_cli_args_test_selection` configs

* `mutate_only_covered_lines` added to config to control whether coverage.py is used to filter down mutations

* Filter out identical string mutants with different values

* Handle more exit codes

* Disable common order-randomising pytest plugins, as that can seriously deteriorate mutation testing performance

* Fixed packaging issue


3.3.1
~~~~~

* Increased threshold for mutant timeouts

* Added `tests_dir` config. Accepts a single entry or a list of directories.

* Async generators fixes

* Fixed bad mutations for certain string escape sequences

* Performance fixes

* Various internal bug fixes


3.3.0
~~~~~

* Python 3.13 compatibility!

* New argument `--show-killed` for `mutmut browse`

* Fix to avoid accidentally importing the un-mutated original code

* Handle segfault for mutant subprocesses

* Added mutations for string literals

* Added mutations for common string methods

* Faster mutant generation via subprocesses

* Fix `self` parameter for mutated class methods

* Fix trampoline generation for function calls with 'orig' or 'mutants' as argument names.

* Copy full source directory before creating mutants

* Improved error message when forced fail test fails

* Fixed issue with spaces in the python executable path

* Do not mutate `__new__`

* Annotate mutant dicts (and fixes compatibility with Pydantic)

* Replaced parso with LibCST


3.2.3
~~~~~

* Crash with error message on invalid imports for `src` module

* Autodetect simpler project configurations with `test_*.py` in the dir directly

* Handle filenames (as opposed to dirnames) in paths_to_mutate

* Also copy `setup.cfg` and `pyproject.toml` by default

* Handle single line `paths_to_mutate`


3.2.2
~~~~~

* Fixed crash when running `mutmut results`

3.2.1
~~~~~

* Read `paths_to_mutate` from config file

* Mutate `break` to `return` to avoid timeouts

* Added debug mode. Enable with `debug=True` in `setup.cfg` under `[mutmut]`

* Fixed new test detection. The old code incorrectly detected new tests when there were none, creating a much slower interaction loop for fixing mutants.

* And many more fixes

3.2.0
~~~~~

* Timeouts for mutants implemented.

* Browser: syntax highlighting for diff view

* More fixes for generators.

* Fix for `src`-style layout of projects.

* Fixed bug where mutmut would recollect all tests on every run, slowing down startup.


3.1.0
~~~~~

* Correctly handle mutation for generator functions (`yield`).

* Fixed so that `from __future__` lines are always first.

* If no stats are collected exit directly, as that is a breaking error for mutation testing.

* Changed name mangling to make mutants less likely to trigger name-based python magic, like in pytest where functions named `test_*` have special meaning.


3.0.5
~~~~~

* Another attempt to get the pypi package to work


3.0.4
~~~~~

* Another attempt to get the pypi package to work

3.0.3
~~~~~

* Fixed missing requirement in install package

* Fixed missing file from the install package

3.0.2
~~~~~

* Fixed bad entrypoint definition

* Ignore files that can't be parsed by `parso`


3.0.1
~~~~~

* Missed a file in distribution, so `browse` command was broken.

3.0.0
~~~~~

* Execution model switched to mutation schemata, which enabled parallel execution.

* New terminal UI

* Pytest only, which enabled better integration, cutting execution time significantly.


2.0.0
~~~~~

* New execution model. This should result in some modest speed improvements when using pytest.

* A special execution mode when using the hammett test runner. This is MUCH MUCH faster. Please try it!

* Dropped support for python < 3.7. If you need to use mutmut on older versions of python, please use mutmut 1.9.0

* Some other speed improvements.


1.9.0
~~~~~

* `mutmut run 7` will always rerun the mutant `7`

* `mutmut show <filename>` to show all mutants for that file

* `mutmut run <filename>` to run mutation testing on that file

* New experimental plugin system: create a file `mutmut_config.py` in your base directory. In it you can have an `init()` function, and a `pre_mutation(context)` function. You can set `context.skip = True` to skip a mutant, and you can modify `context.config.runner`, this is useful to limit the tests. Check out the `Context` class for what information you get.

* Better display of `mutmut show`/`mutmut result`

* Fixed a spurious mutant on assigning a local variable with type annotations



1.8.1
~~~~~

* mutmut now will rerun tests without mutation when tests have changed. This avoids a common pitfall of introducing a failing test and then having all mutants killed incorrectly


1.8.0 (2020-03-02)
~~~~~~~~~~~~~~~~~~

* Added `mutmut html` report generation.

1.7.0 (2020-02-29)
~~~~~~~~~~~~~~~~~~

* Bugfix for multiple assignment. Mutmut used to not handle `foo = bar = baz` correctly (Thanks Roxane Bellot!)

* Bugfix for incorrect mutation of "in" operator (Thanks Roxane Bellot!)

* Fixed bug where a mutant survived in the internal AST too long. This could cause mutmut to apply more than one mutant at a time.

* Vastly improved startup performance when resuming a mutation run.

* Added new experimental feature for advanced config at runtime of mutations


1.6.0 (2019-09-21)
~~~~~~~~~~~~~~~~~~

* Add `mutmut show [path to file]` command that shows all mutants for a given file

* Better error messages if .coverage file isn't usable

* Added support for windows paths in tests

* Use the same python executable as mutmut is started as if possible

* Dropped python 2 support

* Added more assignment operator mutations

* Bugfixes


1.5.0 (2019-04-10)
~~~~~~~~~~~~~~~~~~

* New mutation: None -> ''

* Display all diffs for surviving mutants for a specific file with `mutmut show all path/to/file.py`

* Display all diffs for surviving mutants with `mutmut show all`

* Fixed a bug with grouping of the results for `mutmut results`

* Fixed bug where `mutmut show X` sometimes showed no diff

* Fixed bug where `mutmut apply X` sometimes didn't apply a mutation

* Improved error message when trying to find the code

* Fixed incorrect help message

1.4.0 (2019-03-26)
~~~~~~~~~~~~~~~~~~

* New setting: `--test-time-base=15.0`. This flag can be used to avoid issues with timing.

* Post and pre hooks for the mutation step: `--pre-mutation=command` and `--post-mutation=command` if you want to run some command before and after a mutation testing round.

* Fixed a bug with mutation of imports.

* Fixed missing newline at end of the output of mutmut.

* Support for mutating only lines specified by a patch file: `--use-patch-file=foo.patch`.

* Fixed mutation of arguments in function call.

* Looser heuristics for finding the source to mutate. This should mean more projects will just work out of the box.

* Fixed mutation of arguments in function call for python 2.7.

* Fixed a bug where if mutmut couldn't find the test code it thought the tests hadn't changed. Now mutmut treats this situation as the tests always being changed.

* Fixed bug where the function body was skipped for mutation if a return type annotation existed.

*


1.3.1 (2019-01-30)
~~~~~~~~~~~~~~~~~~

* Fixed a bug where mutmut crashed if a file contained exactly zero bytes.


1.3.0 (2019-01-23)
~~~~~~~~~~~~~~~~~~

* Fixed incorrect loading of coverage data when using the `--use-coverage` flag.

* Fixed a bug when updating the cache.

* Fixed incorrect handling of source files that didn't end with a newline.


1.2.0 (2019-01-10)
~~~~~~~~~~~~~~~~~~

* JUnit XML output: Run `mutmut junitxml` to output the results as a JUnit compatible XML file.

* Python 2 compatibility fixes.

* pypy compatibility fixes.

* Fixed an issue where mutmut couldn't kill the spawned test process.

* Travis tests now test much more thoroughly, both python2, 3, pypy and on windows.

* The return code of mutmut now reflects what mutmut found during execution.

* New command line option `--test-time-multiplier` to tweak the detection threshold for mutations that make the code slower.

* Fixed compatibility with Windows.


Thanks goes out Marcelo Da Cruz Pinto, Savo Kovačević,


1.1.0 (2018-12-10)
~~~~~~~~~~~~~~~~~~~

* New mutant: mutate the first argument of function calls to None if it's not already None

* Totally overhauled cache system: now handles duplicates lines correctly.


1.0.1 (2018-11-18)
~~~~~~~~~~~~~~~~~~~

* Minor UX fixes: --version command was broken, incorrect documentation shown, missing newline at the very end.

* Caching the baseline test time. This makes restarting/rechecking existing mutants much faster, with a small risk of that time being out of date.


1.0.0 (2018-11-12)
~~~~~~~~~~~~~~~~~~~

* Totally new user interface! Should be much easier to understand and it's easier to see that something is happening

* Totally new cache handling. Mutmut will now know which mutants are already killed and not try them again, and it will know which mutants to retest if the tests change

* Infinite loop detection now works in Python < 3.3

* Added `--version` flag

* Nice error message when no `.coverage` file is found when using the `--use-coverage` flag

* Fixed crash when using `--use-coverage` flag. Thanks Daniel Hahler!

* Added mutation based on finding on tri.struct


0.0.24 (2018-11-04)
~~~~~~~~~~~~~~~~~~~

* Stopped mutation of type annotation

* Simple infinite loop detection: timeout on 10x the baseline time


0.0.23 (2018-11-03)
~~~~~~~~~~~~~~~~~~~

* Make number_mutation more robust to floats (Thanks Trevin Gandhi!)

* Fixed crash when using Python 3 typing to declare a type but not assigning to that variable



0.0.22 (2018-10-07)
~~~~~~~~~~~~~~~~~~~

* Handle annotated assignment in Python 3.6. Thanks William Orr!


0.0.21 (2018-08-25)
~~~~~~~~~~~~~~~~~~~

* Fixed critical bug: mutmut reported killed mutants as surviving and vice versa.

* Fixed an issue where the install failed on some systems.

* Handle tests dirs spread out in the file system. This is the normal case for django projects for example.

* Fixes for supporting both python 3 and 2.

* Misc mutation fixes.

* Ability to test a single mutation.

* Feature to print the cache (--print-cache).

* Turned off error recovery mode for parso. You will now get exceptions for invalid or unsupported python code.


0.0.20 (2018-08-02)
~~~~~~~~~~~~~~~~~~~

* Changed AST library from baron to parso

* Some usability enhancements suggested by David M. Howcraft


0.0.19 (2018-07-20)
~~~~~~~~~~~~~~~~~~~

* Caching of mutation testing results. This is still rather primitive but can in some cases cut down on rerunning mutmut drastically.

* New mutation IDs. They are now indexed per line instead of an index for the entire file. This means you can apply your mutations in any order you see fit and the rest of the apply commands will be unaffected.


0.0.18 (2018-04-27)
~~~~~~~~~~~~~~~~~~~

* Fixed bug where initial mutation count was wrong, which caused mutmut to miss mutants at the end of the file

* Changed mutation API to always require a `Context` object. This makes is much easier to pass additional data out to the caller

* Support specifying individual files to mutate (thanks Felipe Pontes!)


0.0.16 (2017-10-09)
~~~~~~~~~~~~~~~~~~~

* Improve error message when baron crashes a bit (fixes #10)

* New mutation: right hand side of assignments

* Fixed nasty bug where applying a mutation could apply a different mutation than the one that was found during mutation testing


0.0.14 (2017-09-02)
~~~~~~~~~~~~~~~~~~~

* Don't assume UNIX (fixes github issue #9: didn't work on windows)


0.0.12 (2017-08-27)
~~~~~~~~~~~~~~~~~~~

* Changed default runner to add `-x` flag to pytest. Could radically speed up tests if you're lucky!

* New flag: `--show-times`

* Now warns if a mutation triggers very long test times

* Added a workaround for pytest-testmon (all tests deselected is return code 5 even though it's a success)


0.0.11 (2017-08-03)
~~~~~~~~~~~~~~~~~~~

* Fixed bug that made mutmut crash when setup.cfg was missing


0.0.10 (2017-07-16)
~~~~~~~~~~~~~~~~~~~

* Renamed parameter `--testsdir` to `--tests-dir`

* Refactored handling of setup.cfg file. Much cleaner solution and adds `--dict-synonyms` command line parameter


0.0.9 (2017-07-05)
~~~~~~~~~~~~~~~~~~

* Bug with dict param mutations: it mutated all parameters, this could vastly decrease the odds of finding a mutant

* New mutation: remove the body or return 0 instead of None


0.0.8 (2017-06-28)
~~~~~~~~~~~~~~~~~~

* Previous version had broken version on pypi


0.0.7 (2017-06-28)
~~~~~~~~~~~~~~~~~~

* Fixed bug where pragma didn't work for decorator mutations

* Dict literals looking like `dict(a=foo)` now have mutated keys. You can also declare synonyms in setup.cfg.

* Fix ``from x import *``


0.0.6 (2017-06-13)
~~~~~~~~~~~~~~~~~~

* New mutation: remove decorators!

* Improved status while running. This should make it easier to handle when you hit mutants that cause infinite loops.

* Fixes failing attempts to mutate parentheses. (Thanks Hristo Georgiev!)


0.0.5 (2017-05-06)
~~~~~~~~~~~~~~~~~~

* Try to fix pypi package


0.0.4 (2017-05-06)
~~~~~~~~~~~~~~~~~~

* Try to fix pypi package


0.0.3 (2017-05-05)
~~~~~~~~~~~~~~~~~~

* Python 3 support (as far as baron supports it anyway)

* Try running without mutations first to make sure we can run the test suite cleanly before starting mutation

* Implemented feature to run mutation on covered lines only, this is useful for mutation testing existing tests when you don't have 100% coverage

* Error message on incorrect invocation


0.0.2 (2016-12-01)
~~~~~~~~~~~~~~~~~~

* Tons of fixes


0.0.1 (2016-12-01)
~~~~~~~~~~~~~~~~~~

* Initial version
