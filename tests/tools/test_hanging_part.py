"""scripts/run_test_parts.py on made-up parts that hang: what the log and the summary say."""

import pathlib
import re
import shutil
import sys

import pytest

TESTS = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = TESTS.parent / "scripts"

# A packaged test run ships tests/ without scripts/. Skipped before the import, which would fail there.
if not (SCRIPTS / "run_test_parts.py").is_file():
    pytest.skip("tests the repository's scripts/, which are not here", allow_module_level=True)

sys.path.insert(0, str(SCRIPTS))

import run_test_parts  # noqa: E402

CHILD = "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)  # left over'])"

IN_A_TEST = f"""
import subprocess, sys, time

def test_fails_first():
    assert False

def stands_here():
    time.sleep(60)

def test_hangs():
    child = {CHILD}
    try:
        stands_here()
    finally:
        child.kill()
"""

# Python waits for a thread that is no daemon after everything of pytest is gone.
AFTER_THE_TESTS = """
import threading, time

def stands_here():
    time.sleep(60)

def test_passes():
    threading.Thread(target=stands_here).start()
"""


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """Run one made-up part under short limits. Returns the exit code, the part's output and the summary."""

    def _run(text: str, **limits) -> tuple[int, str, str]:
        made_up = tmp_path / "tests" / "made_up"
        made_up.mkdir(parents=True)
        # conftest.py imports helper modules that lie beside it.
        for module in TESTS.glob("*.py"):
            if not module.name.startswith("test_"):
                shutil.copy(module, tmp_path / "tests")
        (made_up / "test_made_up.py").write_text(text, encoding="utf-8")
        monkeypatch.setattr(run_test_parts, "ROOT", tmp_path)
        monkeypatch.setattr(run_test_parts, "selections", lambda: {"made_up": ["tests/made_up"]})
        for name, seconds in limits.items():
            monkeypatch.setattr(run_test_parts, name, seconds, raising=False)
        monkeypatch.setattr(sys, "argv", ["run_test_parts.py"])
        code = run_test_parts.main()
        output, _, summary = capsys.readouterr().out.partition("Summary of all parts")
        return code, output, summary

    return _run


def test_a_part_that_hangs_in_a_test_says_where(run):
    code, output, summary = run(IN_A_TEST, TIME_LIMIT=10, REPORT_AHEAD=5)

    assert code == 1
    assert "made_up: NOT FINISHED after" in summary
    # A failed test before the one that hangs does not stop the report.
    assert "in stands_here" in output and "in test_hangs" in output
    assert "# left over" in output, "the child process is missing"
    assert "stands_here" not in summary


def test_a_part_that_does_not_end_after_its_tests_says_where(run):
    code, output, summary = run(AFTER_THE_TESTS, TIME_LIMIT=30, END_LIMIT=4, REPORT_AHEAD=2)

    assert code == 1
    title = re.search(r"made_up: TESTS PASSED, BUT THE PROCESS DID NOT END after (\d+) s", summary)
    assert title and int(title[1]) < 30, summary
    assert re.search(r"=+ 1 passed in .* =+$", summary, re.MULTILINE), "the line with the counts is missing"
    # Python is past pytest, at the wait for its threads.
    assert "in stands_here" in output and "in _shutdown" in output


def test_a_process_whose_parent_is_gone_is_listed(monkeypatch):
    table = [
        (1, 0, 9000, "init"),
        (10, 1, 9000, "older than the part"),
        (20, 5, 100, "the part"),
        (21, 20, 90, "a child"),
        (22, 21, 80, "a grandchild"),
        (30, 1, 70, "taken over by process 1"),
        (31, 77, 60, "names a parent that ended"),
        (40, 5, 50, "another part"),
        (5, 1, 9000, "the runner"),
    ]
    monkeypatch.setattr(run_test_parts, "process_table", lambda: table)
    listed = [line.split(": ", 1)[1] for line in run_test_parts.left_running(20, 100).splitlines()[1:]]
    assert listed == ["a child", "a grandchild", "taken over by process 1", "names a parent that ended"]
