from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from threading import Lock
from typing import Any

from rich.text import Text

from mutmut.mutation.data import SourceFileMutationData
from mutmut.mutation.diff_apply import apply_mutant
from mutmut.mutation.diff_apply import get_diff_for_mutant
from mutmut.runners.harness import describe_killers
from mutmut.stats import Stat
from mutmut.stats import collect_stat
from mutmut.stats import emoji_by_status
from mutmut.stats import status_by_exit_code
from mutmut.utils.file_utils import walk_mutatable_files


def run_result_browser(*, show_killed: bool) -> None:
    """Run the interactive result browser.

    Creates and runs the ResultBrowser Textual app."""

    from rich.console import RenderableType
    from rich.syntax import Syntax
    from textual import work
    from textual.app import App
    from textual.containers import Container
    from textual.widget import Widget
    from textual.widgets import DataTable
    from textual.widgets import Footer
    from textual.widgets import Static
    from textual.worker import get_current_worker

    class ResultBrowser(App[None]):
        CSS_PATH = "result_browser_layout.tcss"
        BINDINGS = [
            ("q", "quit()", "Quit"),
            ("r", "retest_mutant()", "Retest mutant"),
            ("f", "retest_function()", "Retest function"),
            ("m", "retest_module()", "Retest module"),
            ("a", "apply_mutant()", "Apply mutant to disk"),
            ("t", "view_tests()", "View tests for mutant"),
            ("s", "toggle_shadowed()", "Show/hide shadowed mutants"),
        ]

        columns = [
            ("path", "Path"),
        ] + [(status, Text(emoji, justify="right")) for status, emoji in emoji_by_status.items()]

        cursor_type = "row"
        source_file_mutation_data_and_stat_by_path: dict[str, tuple[SourceFileMutationData, Stat]] = {}
        path_by_name: dict[str, Path] = {}
        shadowed_by_key: dict[str, str] = {}
        show_shadowed = False
        selected_path: str | None = None
        diff_load_lock = Lock()

        def compose(self) -> Iterable[Any]:
            with Container(classes="container"):
                yield DataTable(id="files")
                yield DataTable(id="mutants")
            with Widget(id="diff_view_widget"):
                yield Static(id="description")
                yield Static(id="diff_view")
            yield Footer()

        def on_mount(self) -> None:
            # noinspection PyTypeChecker
            files_table: DataTable[Any] = self.query_one("#files")  # type: ignore[assignment]
            files_table.cursor_type = "row"
            for key, label in self.columns:
                files_table.add_column(key=key, label=label)

            # noinspection PyTypeChecker
            mutants_table: DataTable[Any] = self.query_one("#mutants")  # type: ignore[assignment]
            mutants_table.cursor_type = "row"
            mutants_table.add_columns("name", "status")

            self.read_data()
            self.populate_files_table()

        def read_data(self) -> None:
            self.source_file_mutation_data_and_stat_by_path = {}
            self.path_by_name: dict[str, Path] = {}
            self.shadowed_by_key = {}

            for p in walk_mutatable_files():
                source_file_mutation_data = SourceFileMutationData(path=p)
                source_file_mutation_data.load()
                stat = collect_stat(source_file_mutation_data)

                self.source_file_mutation_data_and_stat_by_path[str(p)] = source_file_mutation_data, stat
                for name in source_file_mutation_data.exit_code_by_key:
                    self.path_by_name[name] = p
                self.shadowed_by_key.update(source_file_mutation_data.shadowed_by_key())

        def populate_files_table(self) -> None:
            # noinspection PyTypeChecker
            files_table: DataTable[Any] = self.query_one("#files")  # type: ignore[assignment]
            # TODO: restore selection
            selected_row = files_table.cursor_row
            files_table.clear()

            for p, (source_file_mutation_data, stat) in sorted(self.source_file_mutation_data_and_stat_by_path.items()):
                row = [p] + [
                    Text(str(getattr(stat, k.replace(" ", "_"))), justify="right") for k, _ in self.columns[1:]
                ]
                files_table.add_row(*row, key=str(p))

            files_table.move_cursor(row=selected_row)

        def populate_mutants_table(self) -> None:
            # noinspection PyTypeChecker
            mutants_table: DataTable[Any] = self.query_one("#mutants")  # type: ignore[assignment]
            mutants_table.clear()
            if self.selected_path is None:
                return

            source_file_mutation_data, stat = self.source_file_mutation_data_and_stat_by_path[self.selected_path]
            for k, v in source_file_mutation_data.exit_code_by_key.items():
                status = status_by_exit_code[v]
                if self.is_listed(status) and (self.show_shadowed or k not in self.shadowed_by_key):
                    mutants_table.add_row(k, emoji_by_status[status], key=k)

        def is_listed(self, status: str) -> bool:
            return status not in ("killed", "caught by type check") or show_killed

        def on_data_table_row_highlighted(self, event: Any) -> None:
            if not event.row_key or not event.row_key.value:
                return
            if event.data_table.id == "files":
                self.selected_path = event.row_key.value
                self.populate_mutants_table()
            else:
                assert event.data_table.id == "mutants"
                # noinspection PyTypeChecker
                description_view: Static = self.query_one("#description")  # type: ignore[assignment]
                mutant_name = event.row_key.value
                path = self.path_by_name.get(mutant_name)
                source_file_mutation_data, stat = self.source_file_mutation_data_and_stat_by_path[str(path)]

                exit_code = source_file_mutation_data.exit_code_by_key[mutant_name]
                status = status_by_exit_code[exit_code]
                estimated_duration = source_file_mutation_data.estimated_time_of_tests_by_mutant.get(mutant_name, "?")
                duration = source_file_mutation_data.durations_by_key.get(mutant_name, "?")
                type_check_error = source_file_mutation_data.type_check_error_by_key.get(mutant_name, "?")

                view_tests_description = "(press t to view tests executed for this mutant)"

                match status:
                    case "killed":
                        description = f"Killed ({exit_code=}): Mutant caused a test to fail 🎉"
                        first_failure = source_file_mutation_data.first_failing_test_by_key.get(mutant_name)
                        if killers := describe_killers(mutant_name, first_failure, limit=5):
                            description += f"\n {killers}"
                    case "survived":
                        description = f"Survived ({exit_code=}): No test detected this mutant. {view_tests_description}"
                    case "skipped":
                        description = f"Skipped ({exit_code=})"
                    case "check was interrupted by user":
                        description = f"User interrupted ({exit_code=})"
                    case "caught by type check":
                        description = f"Caught by type checker ({exit_code=}): {type_check_error}"
                    case "timeout":
                        description = (
                            f"Timeout ({exit_code=}): Timed out because tests did not finish within {duration:.3f} seconds. "
                            f"Tests without mutation took {estimated_duration:.3f} seconds. {view_tests_description}"
                        )
                    case "no tests":
                        description = (
                            f"Untested ({exit_code=}): Skipped because selected tests do not execute this code."
                        )
                    case "segfault":
                        description = f"Segfault ({exit_code=}): Running pytest with this mutant segfaulted."
                    case "pytest error":
                        description = f"Pytest error ({exit_code=}): Pytest itself failed with an internal error with this mutant."
                    case "suspicious":
                        description = (
                            f"Unknown ({exit_code=}): Running pytest with this mutant resulted in an unknown exit code."
                        )
                    case "not checked":
                        description = "Not checked in the last mutmut run."
                    case _:
                        description = f"Unknown status ({exit_code=}, {status=})"

                shadowed_count = sum(
                    1
                    for k, shadowing_key in self.shadowed_by_key.items()
                    if shadowing_key == mutant_name
                    and self.is_listed(status_by_exit_code[source_file_mutation_data.exit_code_by_key[k]])
                )
                if shadowed_count:
                    mutants = "mutant" if shadowed_count == 1 else "mutants"
                    description += (
                        f"\n It shadows {shadowed_count} {mutants} in the code it removes (press s to show/hide them)."
                    )
                if mutant_name in self.shadowed_by_key:
                    description += (
                        f"\n Shadowed by {self.shadowed_by_key[mutant_name]}, which removes this code and survived."
                    )
                # Text, not str: brackets in a test ID or a type error are not console markup
                description_view.update(Text(f"\n {description}\n"))

                diff_view: Static = self.query_one("#diff_view")  # type: ignore[assignment]
                diff_view.update("<loading code diff...>")

                self.load_diff(mutant_name, path, diff_view)

        @work(exclusive=True, thread=True, group="load_diff")
        def load_diff(self, mutant_name: str, path: Path | None, diff_view: Static) -> None:
            """Load the diff for a mutant and display it.

            Only one diff is loaded at a time, and moving on to another mutant cancels the loads
            that have not started yet. Otherwise moving through a long list of mutants piles up
            loads for diffs that are never going to be displayed."""
            worker = get_current_worker()

            with self.diff_load_lock:
                if worker.is_cancelled:
                    return

                try:
                    update: RenderableType = Syntax(get_diff_for_mutant(mutant_name, path=path), "diff")
                except Exception as e:
                    update = f"<{type(e)} {e}>"

            if worker.is_cancelled:
                return

            self.call_from_thread(diff_view.update, update)

        def retest(self, pattern: str | None) -> None:
            if pattern is None:
                return
            self._run_subprocess_command("run", [pattern])

        def view_tests(self, mutant_name: str | None) -> None:
            if mutant_name is None:
                return
            self._run_subprocess_command("tests-for-mutant", [mutant_name])

        def _run_subprocess_command(self, command: str, args: list[str]) -> None:
            with self.suspend():
                browse_index = sys.argv.index("browse")
                initial_args = sys.argv[:browse_index]
                subprocess_args = [sys.executable, *initial_args, command, *args]
                print(">", *subprocess_args)
                subprocess.run(subprocess_args)
                input("press enter to return to browser")

            self.read_data()
            self.populate_files_table()

        def get_mutant_name_from_selection(self) -> str | None:
            # noinspection PyTypeChecker
            mutants_table: DataTable[Any] = self.query_one("#mutants")  # type: ignore[assignment]
            if mutants_table.cursor_row is None or not mutants_table.is_valid_row_index(mutants_table.cursor_row):
                return None

            result: str = mutants_table.get_row_at(mutants_table.cursor_row)[0]
            return result

        def action_retest_mutant(self) -> None:
            self.retest(self.get_mutant_name_from_selection())

        def action_retest_function(self) -> None:
            name = self.get_mutant_name_from_selection()
            if name is not None:
                self.retest(name.rpartition("__mutmut_")[0] + "__mutmut_*")

        def action_retest_module(self) -> None:
            name = self.get_mutant_name_from_selection()
            if name is not None:
                self.retest(name.rpartition(".")[0] + ".*")

        def action_apply_mutant(self) -> None:
            # noinspection PyTypeChecker
            mutants_table: DataTable[Any] = self.query_one("#mutants")  # type: ignore[assignment]
            if mutants_table.cursor_row is None or not mutants_table.is_valid_row_index(mutants_table.cursor_row):
                return
            apply_mutant(mutants_table.get_row_at(mutants_table.cursor_row)[0])

        def action_view_tests(self) -> None:
            name = self.get_mutant_name_from_selection()
            if name is not None:
                self.view_tests(name)

        def action_toggle_shadowed(self) -> None:
            self.show_shadowed = not self.show_shadowed
            self.populate_mutants_table()

    ResultBrowser().run()
