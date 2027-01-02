mutmut - python mutation tester
===============================

.. image:: https://github.com/boxed/mutmut/actions/workflows/tests.yml/badge.svg
    :target: https://github.com/boxed/mutmut/actions/workflows/tests.yml

.. image:: https://readthedocs.org/projects/mutmut/badge/?version=latest
    :target: https://mutmut.readthedocs.io/en/latest/?badge=latest
    :alt: Documentation Status


Mutmut is a mutation testing system for Python, with a strong focus on ease
of use. If you don't know what mutation testing is try starting with
`this article <https://kodare.net/2016/12/01/mutmut-a-python-mutation-testing-system.html>`_.

Some highlight features:

- Found mutants can be applied on disk with a simple command making it very
  easy to work with the results
- Remembers work that has been done, so you can work incrementally
- Knows which tests to execute, speeding up mutation testing
- Interactive terminal based UI
- Parallel and fast execution

.. image:: browse_screenshot.png


If you want to mutate code outside of functions, you can try using mutmut 2,
which has a different execution model than mutmut 3+.


Requirements
------------

Mutmut runs on Linux, macOS and Windows. Windows has no `fork`, so there mutmut
starts a new Python process for every mutant, which is slower. See
`Process isolation`_.



Install and run
---------------

You can get started with a simple:

.. code-block:: console

    pip install mutmut
    mutmut run

This will run pytest on tests in the "tests" or "test" folder and
it will try to figure out where the code to mutate is.



You can stop the mutation run at any time and mutmut will restart where you
left off.

While it runs, and when it is done, `mutmut run` prints a count per result:

.. code-block:: console

    🎉 1925 🫥 2245  ⏰ 11  🤔 0  🙁 1014  🔇 0  🧙 0

- 🎉 killed: a test failed with the mutant, which is what you want
- 🫥 no tests: no test runs the mutated code, so nothing was run for the mutant. A function that only runs while its module is
  imported, e.g. one that builds a table at module level, is also reported like this:
  it has already run when the first test starts, so no test is seen to call it. See ``test_import_time_mutants``
- ⏰ timeout: the tests took much longer with the mutant than without it, e.g. because of an endless loop
- 🤔 suspicious: the test run ended in a way mutmut can't tell apart from a broken setup, e.g. with an unknown exit code
- 🙁 survived: every test passed with the mutant. These are the ones to look at
- 🔇 skipped: the mutant was skipped
- 🧙 caught by type check: the type checker in ``type_check_command`` rejected the mutant, so no test was run
- 💥 segfault: the tests crashed with the mutant (only shown when there is one)
- 🚨 pytest error: pytest itself failed with an internal error with the mutant, e.g. because a hook in ``conftest.py``
  raised an exception, so no test result says if the mutant was caught (only shown when there is one)

`mutmut export-cicd-stats` writes these counts to ``mutants/mutmut-cicd-stats.json``,
and `mutmut badge` turns them into a mutation score.

To work with the results, use `mutmut browse` where you can see the mutants,
retest them when you've updated your tests.

For a killed mutant, `mutmut show <mutant>` and `mutmut browse --show-killed` name
the first test that failed, which is where its run stopped. Other tests may catch it
too, see `Record every killing test`_.

When a mutant that removes code, like ``x = foo(a)`` -> ``x = None``, survives,
`browse` hides the other mutants inside that code, because they are shadowed by
it. Press `s` to show them.

You can also write a mutant to disk from the `browse` interface, or via
`mutmut apply <mutant>`. You should **REALLY** have the file you mutate under
source code control and committed before you apply a mutant!

To read the results in a browser, or share them with someone who doesn't run
mutmut, `mutmut export-html` writes a static report to `html/` (change it with
`--output`), with one page per source file. Pass files or directories, like
`mutmut export-html src/my_lib/`, to report on only those. Use `--only-survivors`
to include only files with surviving mutants. The summary counts all mutants
in those files. Each page highlights lines with mutants and shows the diff of
each mutant under the line it changes. Like `browse`, it hides killed mutants unless
you pass `--show-killed`, and lists shadowed mutants inside the mutant that
shadows them. The report only reads the results of the last `mutmut run`; use
`browse` to retest. You may want to add `html/` to your `.gitignore`.


If during the installation you get an error for the `libcst` dependency mentioning the lack of a rust compiler on your system, it is because your architecture does not have a prebuilt binary for `libcst` and it requires both `rustc` and `cargo` from the `rust toolchain <https://www.rust-lang.org/tools/install>`_ to be built. This is known for at least the `x86_64-darwin` architecture.


Wildcards for testing mutants
-----------------------------

Unix filename pattern matching style on mutants is supported. Example:

.. code-block:: console

    mutmut run "my_module*"
    mutmut run "my_module.my_function*"

In the `browse` TUI you can press `f` to retest a function, and `m` to retest
an entire module.


Preparing a run
---------------

`mutmut prepare` does what `mutmut run` does before it tests the mutants, and
stops there: it generates the mutants, and collects which tests reach which
function and how long they take. The next `mutmut run` uses what it saved, for
example from a ``mutants/`` directory that you keep in a cache:

.. code-block:: console

    mutmut prepare
    mutmut run "my_module*"

Results you already have are kept, except those that `mutmut run` would test
again, for example because their code changed. These become "not checked".
`mutmut prepare` exits with 1 if it can't collect the stats, for example because
a test fails.

To only list the mutants, leave out the stats. That runs no tests, unless you use
``mutate_only_covered_lines``:

.. code-block:: console

    mutmut prepare --no-stats
    mutmut results --all true


Exit code
---------

`mutmut run` exits with 0 whatever the mutants did, and with 1 if mutmut itself
fails. With `--exit-code`, the exit code says what the run found instead. It
adds together the codes below that apply:

- 1: mutmut failed, or the run was stopped before it had a result for every mutant
- 2: a mutant survived, or no test reaches it
- 4: a mutant timed out
- 8: a mutant is suspicious
- 16: a mutant made the tests segfault
- 32: a mutant made pytest itself fail with an internal error

So 0 means every mutant was killed or caught by the type checker (skipped
mutants don't count), and 6 means some survived and some timed out. The code
covers the mutants of the run: all of them, or the ones you name, like
`mutmut run --exit-code "my_module*"`. Results from an earlier run count too, so
a run with nothing left to test gives the same code as the run before.


Configuration
-------------

In `setup.cfg` in the root of your project you can configure mutmut if you need to:

.. code-block:: ini

    [mutmut]
    source_paths=src/
    pytest_add_cli_args_test_selection=tests/

If you use `pyproject.toml`, you must specify the paths as array in a `tool.mutmut` section:

.. code-block:: toml

    [tool.mutmut]
    source_paths = [ "src/" ]
    pytest_add_cli_args_test_selection= [ "tests/" ]

See below for more options for configuring mutmut.


Custom mutants directory
~~~~~~~~~~~~~~~~~~~~~~~~

By default, mutmut writes mutated files, metadata, stats, and debug logs into ``mutants/`` in the current working directory. You can point it to a different relative or absolute directory with ``mutants_dir``:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    mutants_dir = ".mutmut-cache"

.. code-block:: ini

    # setup.cfg
    [mutmut]
    mutants_dir = /tmp/my-project-mutants

When ``log_file_path`` is not set explicitly, it defaults to ``<mutants_dir>/mutmut-debug.log``.


"also copy" files
~~~~~~~~~~~~~~~~~

To run the full test suite some files are often needed above the tests and the
source. You can configure to copy extra files that you need by adding
directories and files to `also_copy` in your `setup.cfg`:

.. code-block:: ini

    also_copy=
        iommi/snapshots/
        conftest.py

These are always copied when they exist: `tests/`, `test/`, `test*.py`, `conftest.py`, `setup.cfg`, `pyproject.toml`, `pytest.ini`, `.pytest.ini`, `pytest.toml`, `.pytest.toml`, `tox.ini`, `manage.py`, `pyrefly.toml`, and the lock files `uv.lock`, `poetry.lock`, `Pipfile.lock` and `pdm.lock`.
The exception is `conftest.py` when pytest takes its config from a directory above your project: pytest then loads the `conftest.py` of your project directory itself.


Limit stack depth
~~~~~~~~~~~~~~~~~

In big code bases some functions are called incidentally by huge swaths of the
codebase, but you really don't want tests that hit those executions to count
for mutation testing purposes. Incidentally tested functions lead to slow
mutation testing as hundreds of tests can be checked for things that should
have clean and fast unit tests, and it leads to bad test suites as any
introduced bug in those base functions will lead to many tests that fail which
are hard to understand how they relate to the function with the change.

You can configure mutmut to only count a test as being relevant for a function
if the stack depth is below some limit. Only stack frames from code inside `source_paths`
is counted towards the limit, 3rd party libraries are ignored. In your `setup.cfg` add:

.. code-block:: ini

    max_stack_depth=8

A lower value will increase mutation speed and lead to more localized tests,
but will also lead to more surviving mutants that would otherwise have been
caught.


Which tests run for a mutant
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The stats run records which tests call each mutated function. On Python 3.12
and later it also records, with ``sys.monitoring``, which lines of the function
each test runs. A mutant then only gets the tests that ran the statement it
changes: a test that never gets to that statement cannot notice the mutant. A
mutant on a line that no test runs is reported as "no tests" without running
anything, like a mutant in a function that no test calls.

``mutmut tests-for-mutant <name>`` lists the tests a mutant gets. If a function
changed since the stats run, its mutants get every test that calls it until the
stats are collected again. A change elsewhere, say in a helper that decides
which branch a test takes, is not noticed, just as with the tests per function:
delete ``mutants/mutmut-stats.json`` to collect the stats again.
Mutmut then tests every mutant again: the file also holds what the results were made with, so without it mutmut cannot tell which of them are still right.
Mutants in default argument values always get every test that calls the function. On
older Pythons, mutants get every test that calls their function.


Confirm survivors with the whole test suite
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The tests selected for a mutant can miss one that would kill it. For instance, when a session-scoped fixture
calls a function, only the first test that uses the fixture is seen to call it. Set ``confirm_survivors`` to
run the whole test suite on every mutant that survived its selected tests:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    confirm_survivors = true

The result of the second run is the result of the mutant. The second run takes as long as the whole suite, for
every survivor, and runs in the order pytest gives it. ``max_stack_depth`` does not limit it.

The whole suite has to pass without a mutant, also when you name mutants on the command line, so mutmut first
runs it once in a worker process. So ``mutmut run <mutant>`` runs the whole suite twice before it gets to the
mutant. Any failing test counts as a kill, so the tests have to be stable; if they cannot run several times at
the same time, use ``--max-children 1``. If the run in the worker takes too long, for example after a parallel
clean run, raise ``timeout_multiplier``.

A new, edited or deleted test file makes mutmut test again every survivor, timeout and crash, and every mutant
that only the second run killed. ``conftest.py`` files do not count here: ``on_dependency_change`` handles them,
as for other mutants. A change to source code alone does not do this either, even if it is code that only the
killing test uses.

Only survivors are run again, not mutants reported as "no tests", such as those of a function that only runs
while a module is imported; ``test_import_time_mutants`` is for those. A value that was computed and cached
before the mutant was switched on stays as it was, and the mutant survives. For a value computed at import,
that happens with ``fork`` and with
``forkserver`` and its default warmup. For a value cached at its first use, it happens with ``fork``, whose
mutant processes inherit what the earlier test runs left in mutmut's main process.


Test code that runs at import
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A function can run while a module is imported, for instance to build a table or to register a class. When a test
starts, the module is already imported, with the value that the original function gave. So the mutants of such a
function are reported as "no tests", or as survived if a test also calls the function. Set
``test_import_time_mutants`` to test them:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    test_import_time_mutants = true

Mutmut then collects the tests in a new process in every run, to find the functions that run meanwhile. Their
mutants first run their selected tests, if they have any. Those that are not killed run the whole test suite in a
new process that imports your code with the mutant active, whatever ``process_isolation`` is.

That takes up to one run of the whole suite for every such mutant, so it can be slow in a project with much code
that runs at import. As with ``confirm_survivors``, the whole suite has to pass in a new process without a mutant,
any failing test counts as a kill, and a changed test file makes mutmut test these mutants again, but a change to
other source code does not.

Two kinds of code are not covered: a module that is first imported while a test runs, and a method that is called
in the body of its own class, whose mutants do not exist yet at that time.


Exclude files from mutation
~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default mutmut mutates all python files in `source_paths`.
You can exclude files from mutation in `setup.cfg`:

.. code-block::

    only_mutate=
        src/api/*
        src/services/*
    do_not_mutate=
        *__tests.py

To mutate a single file of a package, use `only_mutate` and keep `source_paths` at the
package or the directory above it. Mutmut copies only what `source_paths` names, so with
`source_paths=src/pkg/calc.py` the rest of `pkg` is missing when the tests import it.


Enable coverage.py filtering of lines to mutate
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default, mutmut will mutate only functions that are called. But, if you would like a finer grained (line-level)
check for coverage, mutmut can use coverage.py to do that.

If you only want to mutate lines that are called (according to coverage.py), you can set
`mutate_only_covered_lines` to `true` in your configuration. The default value is `false`.


.. code-block::

    mutate_only_covered_lines=true

This also honours the lines coverage.py is told to leave out of its measurement, so code
marked with `# pragma: no cover`, or matched by your `exclude_lines`/`exclude_also`
settings, is not mutated either. Such code is not held to your test suite, so mutants
there could only ever show up as survivors.


Filter generated mutants with type checker
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When your project is type checked using `mypy` or `pyrefly`, you can also use it to filter out invalid mutants.
For instance, mutmut mutates `x: str = 'foo'` to `x: str = None` which can easily caught by type checkers.

Using this filter can improve performance and reduce noise, however it can also hide a few relevant mutations:

1. `x: str = None` may not be valid, but if your tests do not detect such a change it indicates that
    the value of `x` is not properly tested (even if your type checker would catch this particular modification)
2. In some edge cases with class properties (usually in the `__init__` method), the way `mypy` and `pyrefly` infer types does not work well
    with the way mutmut mutates code. Some valid mutations like changing `self.x = 123` to `self.x = None` can
    be filtered out, even though the may be valid.

To enable this filtering, configure the `type_check_command` to output json results as follows:

.. code-block::

    # for pyrefly
    type_check_command = ['pyrefly', 'check', '--output-format=json', '--use-ignore-files=false']
    # for mypy
    type_check_command = ['mypy', 'your_source_dir', '--output', 'json', '--disable-error-code', 'unused-ignore']

Without ``--use-ignore-files=false``, `pyrefly` skips the mutants when your ``.gitignore`` lists ``mutants/``.

A mutant is filtered out when the type checker reports an error in the code of that mutant.
An error that the function has in the same place without the mutation is not counted: it was
in your code before, or another mutant caused it (with `mypy`, a mutant that turns
`self.x += 1` into `self.x = 1` can change the type of `self.x` for the whole class).
Such errors, and errors outside the mutated functions, filter out no mutant; those mutants
are tested as usual. Set `debug = true` to see how many errors were left out.

Currently, only `pyrefly` and `mypy` are supported.
With `pyright` and `ty`, mutating a class method `Foo.bar()` can break the types of all methods of `Foo`,
and therefore mutmut cannot match the type error with the mutant that caused the type error.


Record every killing test
~~~~~~~~~~~~~~~~~~~~~~~~~

By default mutmut stops a mutant at the first failing test (``pytest -x``), which is the fastest way to
know whether it was killed. To find redundant tests or the only test that catches a mutant you need
every test that kills it. Set ``record_all_killers`` to run all of a mutant's covering tests and record
each one that fails:

.. code-block::

    record_all_killers=true

Killed mutants then take longer, since every covering test runs. Killing tests are stored per mutant in
``mutants/killers/``, and are not recorded for a mutant that timed out or crashed. ``mutmut show <mutant>`` and
``mutmut browse --show-killed`` show the killing tests. Mutants that already have a result are not tested again, so for them
you still see only the first failing test until you retest them.


Enable debug output (increase verbosity)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default, mutmut "swallows" all the test output etc. so that you get a nice clean output.

If you want to see all the detail to aid with debugging, you can set `debug` to `true` in your configuration.
Note that not all displayed errors are necessarily bad. In particular test runs of the mutated code will lead
to failing tests.

.. code-block::

    debug=true


Process isolation
~~~~~~~~~~~~~~~~~

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    process_isolation = "fork"  # or "forkserver" or "spawn"

``fork`` and ``forkserver`` require ``os.fork``, so they are POSIX-only. On
Windows mutmut always uses ``spawn``, and warns if the config asks for one of
the other two.

``fork`` (default on POSIX)
    Mutmut's main process imports pytest and runs your test suite to collect
    stats, then forks one child per mutant. This is fast and needs no
    configuration, but every mutant worker inherits whatever your test setup
    left behind in that process: monkey-patched sockets, running event loops,
    background threads, open database connections, CUDA contexts. If any of
    that is not fork-safe, the workers can hang, segfault, or report nonsense.

``forkserver``
    Mutmut's main process never imports pytest or your ``conftest.py``. It forks
    a dedicated *fork server* child, and that child does the importing once and
    forks a worker per mutant::

        main process (clean) -> fork server (imports pytest) -> N mutant workers

    Because the fork server only imports and forks, and never runs a test
    itself, every worker starts from the same predictable state. This is the
    same design as the ``forkserver`` start method in Python's
    ``multiprocessing``, and it is still only one pytest import for the whole
    run, so it is not slower than ``fork`` in the normal case.

``spawn`` (default on Windows)
    Mutmut starts a new Python process for every mutant. Nothing is inherited,
    so every worker imports pytest and collects its tests itself, which makes
    this the slowest strategy. Mutmut starts the next worker ahead of time so
    that part of that cost is paid while it waits for a mutant. A mutant that
    runs too long is stopped by wall-clock time only; there is no CPU-time
    limit as with the fork-based strategies. See ``spawn_mutants_per_worker``
    below for a faster variant.

**Which one should you use?** Start with ``fork``. Switch to ``forkserver`` if
your run hangs, crashes, or gives results you cannot reproduce by running the
tests by hand, and your test setup touches something known to be fork-unsafe,
such as ``gevent.monkey.patch_all()``, ``grpc``, or ``torch``. It is also the
better choice if you simply do not want your session-scoped setup living in the
process that forks mutants.


Testing several mutants per spawned process
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

With ``process_isolation = "spawn"``, starting Python and collecting the tests
usually takes longer than testing the mutant. ``spawn_mutants_per_worker`` lets a
worker do that once and then test up to that many mutants:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    spawn_mutants_per_worker = 100  # default: 1

Mutants that share a process could affect each other's results, so mutmut only
trusts such a worker with a kill, and only when the same test fails with the
mutant, passes without it, and fails with it again. Between these runs it puts the
Python state of your project back to what it was after the tests were collected.
Every other mutant is tested again in a process of its own, as without this option.

The fewer mutants survive, the more this saves. A small project, or one with slow
fixtures or many surviving mutants, may even get slower, so compare both. Each worker
collects the whole test suite, which needs more memory.

State that mutmut cannot put back, such as files, the contents of NumPy arrays, or what
the standard library or another library keeps for itself, can still make a mutant count
as killed that survives on its own. If a kill looks wrong, set the option to 1 and run
``mutmut run <mutant>``.

Mutmut ignores this option when ``record_all_killers`` is on, and goes back to one
process per mutant when these workers keep dying or miss most kills. The option needs pytest 7 or later.


Tuning what the fork server preloads
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``forkserver_warmup`` controls how much the fork server imports before it starts
forking workers. It only applies when ``process_isolation = "forkserver"``.
Anything imported in the fork server is inherited by every  worker, and anything
left out is imported in each worker.

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    process_isolation = "forkserver"
    forkserver_warmup = "collect"  # "collect" (default), "import" or "none"

``collect`` (default)
    Run ``pytest --collect-only``, which imports your ``conftest.py``, your
    plugins and your test modules. This is the right default for most projects
    and usually the fastest.

``import``
    Import only the modules listed in ``preload_modules`` (a list of dotted
    module names) and in ``preload_modules_file`` (one dotted module name per
    line; blank lines and ``#`` comments are ignored); the list is imported
    first. Modules that fail to import are skipped. Use this when test *collection*
    itself has side effects you do not want every worker to share, but you still
    want your slow imports warmed up.

``none``
    Import nothing beyond what running a single test requires. This is the
    slowest option, and the most isolated. It is mostly useful for working out
    whether a warmup side effect is what is breaking your run.

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    process_isolation = "forkserver"
    forkserver_warmup = "import"
    preload_modules = ["numpy", "scipy"]
    # or keep the list in a file:
    # preload_modules_file = "mutmut_preload.txt"

If the fork server itself crashes, mutmut starts a new one and re-submits the
mutants that were in flight, up to ``max_forkserver_restarts`` times (default
``3``) before giving up with a ``ForkServerCrashError``:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    max_forkserver_restarts = 3

The fork server and its workers cannot write to the console without mangling
mutmut's progress output, so they log to a file instead. Logging is off unless
you ask for it with ``log_to_file`` (or ``debug``):

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    log_to_file = true
    log_file_path = "mutants/mutmut-debug.log"


Disabling mutation on specific code
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

If you do not want to mutate specific parts of your code, you can disable mutation
via the following options. Examples where this could be relevant:

- If you don't want to test exact log messages (e.g. `logging.info("Foo")` versus the mutated `logging.info("XXFooXX")`)
- Optimizing break instead of continue. The code runs fine when mutating break
  to continue, but it's slower.

Skipping mutation types
^^^^^^^^^^^^^^^^^^^^^^^

You can disable mutation types that are not useful for your codebase. For example,
SQL keywords and HTTP header names are often case-insensitive, so their lowercase
and uppercase string mutants may be equivalent:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    disable_mutation_types = ["string.lower", "string.upper"]

Mutation types use dotted groups. A group name disables every type below it, so
``disable_mutation_types = ["string"]`` disables all string mutations.

The available mutation types are:

- ``argument.keyword``
- ``argument.removal``
- ``assignment``
- ``assignment.augmented``
- ``if_expression``
- ``keyword``
- ``lambda``
- ``match``
- ``name``
- ``number``
- ``operator``
- ``operator.unary``
- ``string.lower``
- ``string.method.swap``
- ``string.upper``
- ``string.wrap``

Skipping via regex
^^^^^^^^^^^^^^^^^^

You can use a regex on the source code, to tell mutmut which expressions it should not mutate:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    do_not_mutate_patterns = [
        # disable mutations of all logger.info/debug/... statements
        'logger\.\w+',
        # disable mutating exceptions
        'raise \w+',
    ]

Mutmut will match the regex on the source code
and skip mutating any expression on the matched lines.

Skipping single nodes via regex
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``do_not_mutate_patterns`` skips every expression that starts on a matched line.
``do_not_mutate_node_patterns`` is more precise: for each match, mutmut skips the smallest
node of the syntax tree that contains the matched code.

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    do_not_mutate_node_patterns = [
        # help texts of command line arguments
        '\bhelp=',
        # names of encodings
        '"utf-8"',
        # logging calls
        'logger\.\w+\(',
    ]

The matched code decides how much mutmut skips:

- ``help=`` selects one argument of a call. Mutmut mutates the other arguments
- ``"utf-8"`` selects a string, in any position
- ``logger.info(`` selects a call with all its arguments
- ``raise ValueError`` selects a ``raise`` statement. Mutmut mutates an ``if`` on the same line
- ``def main(`` selects a function

For instance, with the first pattern mutmut skips ``help`` in this line (its text,
``help=None`` and its removal), and mutates the three other arguments:

.. code-block:: python

    parser.add_argument("--level", type=int, choices=LEVELS, help="how much to log")

Mutmut mutates the code around a selected node as usual: with the pattern ``'\bstyle='``,
``x = Text("a", style="bold")`` gets the mutant ``x = None``.

Mutmut searches each line for matches, and a selected node can span several lines.
Whitespace at both ends of a match is ignored. A match in a comment selects only the comment.

Skipping via code comments
^^^^^^^^^^^^^^^^^^^^^^^^^^

You can use following comments to disable mutation:

- `# pragma: no mutate`: disable mutation on this single line
- `# pragma: no mutate block`: disable mutation in the whole indentation block
- `# pragma: no mutate start/end`: disable mutation between the start and end comments

Skipping single lines
^^^^^^^^^^^^^^^^^^^^^

You can mark lines like this to stop mutating them:

.. code-block:: python

    some_code_here()  # pragma: no mutate


Skipping Code Blocks
^^^^^^^^^^^^^^^^^^^^

You can skip an entire indentation block from mutation using
``# pragma: no mutate block``. This works on any compound statement --
functions, classes, ``if``/``elif``/``else``, loops, context managers, etc.

Both syntax styles are supported:

- ``# pragma: no mutate block``
- ``# pragma: no mutate: block``

**Skipping an entire function or class** -- place the pragma inline on the
definition line. The entire node (including all children) is skipped and no
trampoline is generated:

.. code-block:: python

    def complex_algorithm():  # pragma: no mutate block
        return some_complex_calculation()

    class MySettings:  # pragma: no mutate block
        DEBUG = True
        MAX_RETRIES = 3

**Skipping only the body of a function** -- place the pragma on its own line
inside the function. The function definition (including default arguments) is
still mutable, but the body is suppressed:

.. code-block:: python

    def foo(val=1):
        # pragma: no mutate block
        x = 1
        y = complex_calculation()
        z = x + y

    def bar():
        # this function is still mutated normally
        return 42

**Skipping a whole file** -- place the pragma on its own line above the first
statement:

.. code-block:: python

    # pragma: no mutate block

    import os

**Skipping an ``if`` branch without affecting ``elif``/``else``** -- place
the pragma inline on the ``if``. Only the ``if`` condition and its indented
body are suppressed; sibling branches (``elif``, ``else``) remain mutable
because they exit the original indentation scope:

.. code-block:: python

    if error_condition:  # pragma: no mutate block
        log_error()
        send_alert()
    elif other_condition:
        # still mutated -- this branch is outside the block scope
        handle_other()
    else:
        # still mutated
        handle_success()

The same principle applies to ``for``/``else``, ``while``/``else``,
``try``/``except``/``finally``, and ``match``/``case``.

This is useful for:

- Functions or classes that should be excluded from mutation entirely
- Error-handling branches that are hard to unit test in isolation
- Logging or telemetry blocks that don't affect program correctness
- Generated or boilerplate code within an otherwise mutable function


Skipping Code Regions
^^^^^^^^^^^^^^^^^^^^^

For suppressing mutations across a range of lines regardless of indentation,
use ``# pragma: no mutate start`` and ``# pragma: no mutate end``:

.. code-block:: python

    a = mutate_this()

    # pragma: no mutate start
    b = skip_this()
    c = skip_this_too()
    # pragma: no mutate end

    d = mutate_this_too()

Every line between the markers (inclusive) is suppressed. This works inside
functions, classes, or at module level, and ignores indentation entirely.

An unmatched ``# pragma: no mutate end`` without a preceding ``start`` raises
a ``PragmaParseError`` at parse time.  An unclosed ``# pragma: no mutate start``
(no matching ``end`` before end-of-file) raises a ``PragmaParseError``.
Both errors include the filename and line number.

**Nesting restriction:** opening a new ``block`` or ``start`` context while
another context is already active is not allowed and raises a
``PragmaParseError``.  The error message includes both the offending line and
the line where the existing context was opened.  Close the current context
first (dedent for ``block``, or ``# pragma: no mutate end`` for ``start``)
before opening a new one.


Modifying pytest arguments
~~~~~~~~~~~~~~~~~~~~~~~~~~

You can add and override pytest arguments:

.. code-block:: python

    # for CLI args that select or deselect tests, use `pytest_add_cli_args_test_selection`
    pytest_add_cli_args_test_selection = ["-m", "not fail", "-k", "test_include"]

    # for other CLI args, use `pytest_add_cli_args`
    pytest_add_cli_args = ["-p", "no:some_plugin"] # disable a plugin
    pytest_add_cli_args = ["-o", "xfail_strict=False"] # overrides xfail_strict from your normal config

    # if you want to ignore the normal pytest configuration
    # you can specify a diferent pytest ini file to be used
    pytest_add_cli_args = ["-c", "mutmut_pytest.ini"]
    also_copy = ["mutmut_pytest.ini"]

    # for CLI args of the clean run alone, the run of the unmutated code that decides
    # whether mutation testing starts; the stats run and the run of each mutant leave them
    # out, so the clean run can spread over pytest-xdist workers
    pytest_add_cli_args_clean_run = ["-n", "auto"]

    # for CLI args of the stats run alone, the run that records which tests reach which
    # function; under pytest-xdist each worker records its tests and returns them to mutmut
    pytest_add_cli_args_stats_run = ["-n", "auto"]


Tests that fork
~~~~~~~~~~~~~~~

If a pytest test uses ``os.fork()`` and waits for the child before teardown,
mutmut credits the child's function calls to that test, even when the child
uses ``os._exit()``. The parent only sees its own line numbers, so mutmut
keeps the forking test for all mutants of the functions it calls, including
the function that forks. Other tests retain their line filters.
This also works in pytest-xdist workers.

The child must inherit the running Python interpreter. Starting a new
interpreter with ``subprocess`` or ``exec``, or sharing a worker across
tests, falls outside this support. If an earlier run missed forked calls,
move the existing ``mutants_dir`` (by default ``mutants/``) aside and run
``mutmut run`` again to rebuild both the stats and cached results.


Detecting dependency and config changes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Between runs, mutmut only re-tests mutants in functions whose source changed,
and the mutants of every function that shares a test with a changed or
deleted function, since that test can now pass or fail differently.
Those tests are also run again to record which functions they reach now,
so a function that a changed function newly calls gets its tests.

Mutmut hashes every Python source file to find those that changed, so an edit
is also found if a tool set the old modification time of the file again. In a
project where reading all source files is slow, for example on a network drive,
this option makes mutmut read only the files whose status change time
(``ctime``), modification time, size or inode changed:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    check_only_ctime = true  # default: false

This relies on the file system updating the ``ctime`` on every change. It has
no effect on Windows, which has no such time.

Because mutmut compares source contents, restoring a cached ``mutants/``
directory reuses existing generated mutants even when the source checkout has
newer modification times, as long as each file's content digest and recorded
mutant-generation config fingerprint match, and the same version of mutmut
generated them. When ``mutate_only_covered_lines``
is enabled, files whose modification time is not older than their copy in
``mutants/`` are still copied and generated again so coverage is measured on
the unmutated source.

Changes outside your Python source — a dependency upgrade, a data file, a
config file — cannot be tied to a function, so they would otherwise be missed
and you would get cached results that no longer reflect reality.

To catch this, mutmut detects non-Python files that changed since the last full
run and warns you about them. If your project is a git repository and git is
installed, mutmut uses git (a soft dependency no extra package is required) to
find every changed non-Python file, respecting your `.gitignore`. Python files
are excluded because their changes are already tracked: source files per
function, and test files as described below.

Test files are tracked by their content. If you edit or delete a test file,
mutmut re-runs the mutants of the functions its tests covered, so removing an
assertion won't leave old ``killed`` results around. New tests also re-run the
``survived`` and ``no tests`` mutants of the functions they cover. Changes to a
``conftest.py`` are handled like a dependency file change (see
``on_dependency_change`` below), since they can affect any test.

On a full run with git available, mutmut also records the content hashes of the
tracked non-Python files. This means a later run in an environment without git
(for example a different CI stage) can still detect changes to that known set of
files, even though it cannot discover brand-new ones.

When git is unavailable, mutmut falls back to hashing a curated set of build and
dependency files:

- `pyproject.toml`
- `setup.cfg`
- `setup.py`
- `requirements*.txt`
- `poetry.lock`
- `uv.lock`
- `Pipfile`
- `Pipfile.lock`

You can watch additional files (for example data files your tests depend on)
with the `cache_invalidation_files` config, which accepts glob patterns
resolved against the project root. These are checked even when git ignores them,
and are never dropped by the exclusions below:

.. code-block:: toml

    cache_invalidation_files = [ "queries/*.sql", "config/*.yaml" ]

Git detection reports every changed non-Python file, so mutmut drops files that
practically never affect tests (markdown, `LICENSE`, `CHANGELOG`, `docs/`, git
and editor metadata, ...). Exclude additional noisy files with
`cache_invalidation_exclude` (glob patterns, `*` spans directories):

.. code-block:: toml

    cache_invalidation_exclude = [ "*.json", "fixtures/snapshots/*" ]

When a watched file changes, `on_dependency_change` controls what happens:

- `warn` (default): list the changed files and keep the cache.
- `rerun`: re-test all mutants.
- `ignore`: do nothing.

.. code-block:: toml

    on_dependency_change = "warn"

Git detection is on by default; disable it (forcing the curated-list fallback)
with:

.. code-block:: toml

    use_git_change_detection = false

Changes to mutmut's own result-affecting config (such as `pytest_add_cli_args`,
`type_check_command`, or the timeout settings) are always detected and
invalidate the affected cached results automatically.


Unstable configs
~~~~~~~~~~~~~~~~

Following configurations exist, but may be changed in any minor version.
If you use them, expect that a new version could change or break this feature.


.. code-block:: toml

    # Configure how long mutmut waits before killing a slow mutation
    # Currently calculated as (duration_of_original_tests + timeout_constant) * timeout_multiplier seconds
    timeout_constant = 1.0
    timeout_multiplier = 15.0


Example mutations
-----------------

- Integer literals are changed by adding 1. So 0 becomes 1, 5 becomes 6, etc.
- `<` is changed to `<=`
- break is changed to continue and vice versa

In general the idea is that the mutations should be as subtle as possible.
See `node_mutation.py` for the full list and `test_mutation.py` for tests describing them.


Workflow
--------

This section describes how to work with mutmut to enhance your test suite.

1. Run mutmut with `mutmut run`. A full run is preferred but if you're just
   getting started you can exit in the middle and start working with what you
   have found so far.
2. Show the mutants with `mutmut browse`
3. Find a mutant you want to work on and write a test to try to kill it.
4. Press `r` to rerun the mutant and see if you successfully managed to kill it.

Mutmut keeps the data of what it has done and the mutants in the ``mutants/``
directory (or the directory configured via ``mutants_dir``). If you want to
make sure you run a full mutmut run you can delete this directory to start
from scratch.


Tests that inspect modules or classes
-------------------------------------

To switch between mutants, mutmut adds functions and dicts to the mutated
modules and classes, such as ``x_foo__mutmut_orig``,
``xǁMyClassǁmethod__mutmut_1`` and ``mutants_x_foo__mutmut``. Their names
don't start with an underscore, so a test that walks ``vars()``, ``dir()`` or
``inspect.getmembers()`` sees them as public attributes. A test that checks
every public method has a docstring, for example, fails in the stats run
and no mutants get tested.

Use ``mutmut.is_mutmut_generated_name`` to skip them:

.. code-block:: python

    import mutmut

    public = [
        name for name in vars(MyClass)
        if not name.startswith("_") and not mutmut.is_mutmut_generated_name(name)
    ]


Hypothesis
----------

Mutmut stops when your tests use Hypothesis (``@given``), because the results can be wrong:

- A ``@given`` method of a class fails when it runs again in the same process, since pytest
  creates a new instance of the class each time (``called from multiple different
  executors``). The first ``mutmut run`` then fails at the clean tests, and with
  ``process_isolation = "fork"``, the default on Linux and macOS, the next one reports
  every mutant that the test covers as killed.
- Hypothesis tries new random examples in each run, so a mutant that is killed in one run
  can survive in the next.

To leave these tests out, add ``-m "not hypothesis"`` to your test selection:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    pytest_add_cli_args_test_selection = ["tests/", "-m", "not hypothesis"]

Pytest only uses the last ``-m``, so if you already have one, also in
``pytest_add_cli_args``, combine them there: ``"not slow and not hypothesis"``.

To run them anyway:

.. code-block:: toml

    # pyproject.toml
    [tool.mutmut]
    allow_hypothesis = true  # default: false

If an earlier run used these tests, delete the ``mutants/`` directory once. To avoid the
first problem, do one of these:

- Make the ``@given`` methods functions outside a class.
- Put ``@settings(suppress_health_check=[HealthCheck.differing_executors])`` on them.
- Use ``process_isolation = "forkserver"`` (not on Windows, see `Process isolation`_).

For the second problem, ``@settings(derandomize=True)`` makes Hypothesis try the same
examples in every run.


Django
------

mutmut runs your tests with pytest, and pytest alone does not set up Django: a
module with a ``django.test.TestCase`` fails at collection with
``ImproperlyConfigured``. Install
`pytest-django <https://pytest-django.readthedocs.io>`_ and tell it where the
settings are. It runs ``django.test.TestCase`` tests as they are, so the tests
don't have to be rewritten:

.. code-block:: toml

    # pyproject.toml
    [tool.pytest.ini_options]
    DJANGO_SETTINGS_MODULE = "mysite.settings"
    # only if your tests are in files named tests.py, as `startapp` makes them
    python_files = ["tests.py", "test_*.py"]

    [tool.mutmut]
    # the apps to mutate
    source_paths = ["shop"]
    # what the tests import besides the apps, e.g. the package with the settings
    also_copy = ["mysite"]
    # tests and migrations inside an app are not code to mutate
    do_not_mutate = ["*/tests.py", "*/tests/*", "*/migrations/*"]

Check that ``pytest`` passes in the project directory before you run
``mutmut run``.

mutmut copies ``manage.py`` to the mutants directory by itself. pytest-django
puts the directory that has ``manage.py`` first on the Python path, and looks
for it in the working directory and above. If it finds the one in your project
directory instead, the tests import the code that is not mutated, they all
pass, and the run stops with "could not find any test case for any mutant".


JUnit XML support
-----------------

To better integrate with CI/CD systems, ``mutmut`` can generate a JUnit XML
report from the results of the last run:

.. code-block:: console

    mutmut junitxml

The report is written to stdout. Suspicious and untested mutants are ignored by
default, but their handling can be configured with:

.. code-block:: console

    mutmut junitxml --suspicious-policy=ignore --untested-policy=ignore

The possible values for these policies are:

- ``ignore``: include the mutant as a passed test case
- ``skipped``: include the mutant as skipped
- ``error``: include the mutant as an error
- ``failure``: include the mutant as a failure

Surviving mutants are always reported as failures and timeouts as errors. The
unified diff of a failing mutant is included in the report for debugging.


Mutation score badges
---------------------

`mutmut badge` turns `mutmut export-cicd-stats` output into `Shields endpoint JSON <https://shields.io/badges/endpoint-badge>`_:

.. code-block:: console

    mutmut export-cicd-stats
    mutmut badge --output mutation-score.json

.. code-block:: md

    ![mutation](https://img.shields.io/endpoint?url=https://example.com/mutation-score.json)

Contributing to Mutmut
----------------------

If you wish to contribute to Mutmut, please see our `contributing guide <CONTRIBUTING.rst>`_.
