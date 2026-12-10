import re
from pathlib import Path

from mutmut.stats import status_by_exit_code
from mutmut.ui.html_report import write_html_report
from tests.e2e.e2e_utils import E2E_PROJECTS
from tests.e2e.e2e_utils import change_cwd
from tests.e2e.e2e_utils import run_mutmut_on_project


def test_html_report_lists_every_mutant_mutmut_results_lists(tmp_path: Path):
    """The report shows the same mutants, with the same statuses, as `mutmut results --all`."""
    exit_code_by_key = run_mutmut_on_project("my_lib")["mutants/src/my_lib/__init__.py.meta"]

    with change_cwd(E2E_PROJECTS / "my_lib"):
        write_html_report(tmp_path, show_killed=True)

    page = (tmp_path / "src" / "my_lib" / "__init__.py.html").read_text(encoding="utf-8")
    listed = re.findall(r'<details id="([^"]+)"><summary><code>[^<]*</code> <span class="[^"]*">([^<]*)</span>', page)
    # every mutant is listed exactly once
    assert len(listed) == len(dict(listed))
    assert dict(listed) == {key: status_by_exit_code[exit_code] for key, exit_code in exit_code_by_key.items()}

    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    headers = re.findall(r"<th>(.*?)</th>", index)[1:]
    total = re.search(r"<tfoot><tr><td>Total</td>(.*?)</tr></tfoot>", index)
    assert total
    cells = dict(zip(headers, re.findall(r"<td>(.*?)</td>", total.group(1)), strict=True))
    statuses = [status for _, status in listed]
    assert cells["Survived"] == str(statuses.count("survived"))
    assert cells["No tests"] == str(statuses.count("no tests"))
    assert cells["Segfault"] == str(statuses.count("segfault"))
    assert cells["Killed"] == str(statuses.count("killed"))
    assert cells["Total"] == str(len(exit_code_by_key))
