"""Run the test suite as several pytest processes side by side, as CI does.

    python scripts/run_test_parts.py [--jobs N] [pytest options]

The parts are fixed folders rather than work handed out test by test, because the browser tests have to
stay together in one process: they share a WebSocket server on a fixed port and unpack the web reader
into the source tree. That process must not run other tests that use asyncio either (see
tests/conftest.py). The tests that print a PDF with tectonic share a part too: on Windows, two processes
that fill its cache at the same time can get in each other's way.

The last part is every test the other parts do not name, so a new folder or file always runs, and runs
once. Exits with 1 when any part fails, finds no tests or does not finish in time.

Before a part is ended for its time, its process prints where each of its threads stands (HangReport in
tests/conftest.py). That and the processes it left running follow its output.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: Folders of tests/, in parts that take about equally long.
PARTS = {
    "frontend": ["frontend"],
    "export": ["export", "sample_docs", "equations", "substitution"],
    "tasks": ["tasks", "docx_cross"],
}
REST = "rest"

#: A part that hangs is ended after this many seconds, so that its output is still shown.
TIME_LIMIT = 30 * 60

#: A part whose tests are over (pytest has printed its last line) gets this long to end its process.
END_LIMIT = 5 * 60

#: The threads are printed this many seconds before either limit.
REPORT_AHEAD = 30


def selections() -> dict[str, list[str]]:
    """What each part passes to pytest: its folders, or for the last one everything but those."""
    chosen = {part: [f"tests/{folder}" for folder in folders] for part, folders in PARTS.items()}
    named = [path for paths in chosen.values() for path in paths]
    if len(named) != len(set(named)):
        raise SystemExit(f"A folder is in two parts: {sorted(named)}")
    # A folder that is gone would only fail its own part; naming it here says why.
    missing = [path for path in named if not (ROOT / path).is_dir()]
    if missing:
        raise SystemExit(f"No such test folder: {', '.join(missing)}. Correct PARTS in {pathlib.Path(__file__).name}.")
    chosen[REST] = ["tests", *(f"--ignore={path}" for path in named)]
    return chosen


def summary(output: str) -> list[str]:
    """The failed tests pytest lists at its end, and its last line (the counts)."""
    # What faulthandler prints in a part that hangs starts with this line.
    lines = re.split(r"^Timeout \(\d+:\d\d:\d\d", output, maxsplit=1, flags=re.MULTILINE)[0].rstrip().splitlines()
    heads = [i for i, line in enumerate(lines) if re.match(r"=+ short test summary info =+$", line)]
    return lines[heads[-1] + 1 :] if heads else lines[-1:]


def process_table() -> list[tuple[int, int, float, str]]:
    """Every process: its id, its parent's id, its age in seconds and its command."""
    if os.name == "nt":
        script = (
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $now = Get-Date; "
            "Get-CimInstance Win32_Process | Where-Object CreationDate | ForEach-Object { [pscustomobject]@{ "
            "pid = $_.ProcessId; parent = $_.ParentProcessId; age = ($now - $_.CreationDate).TotalSeconds; "
            "command = if ($_.CommandLine) { $_.CommandLine } else { $_.Name } } } | ConvertTo-Json -Compress"
        )
        command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
        found = json.loads(subprocess.check_output(command, stdin=subprocess.DEVNULL, timeout=60))
        return [(row["pid"], row["parent"], row["age"], row["command"]) for row in found]
    table = []
    lines = subprocess.check_output(["ps", "-A", "-ww", "-o", "pid=,ppid=,etime=,args="], timeout=60)
    for line in lines.decode(errors="replace").splitlines():
        pid, parent, age, command = line.split(None, 3)
        # [[days-]hours:]minutes:seconds
        days, _, clock = age.rpartition("-")
        seconds = sum(int(value) * 60**i for i, value in enumerate(reversed(clock.split(":"))))
        table.append((int(pid), int(parent), int(days or 0) * 86400 + seconds, command))
    return table


def left_running(part_pid: int, seconds: float) -> str:
    """The processes below a part, and those started since it began whose own parent is gone.

    The second kind can be the part's too: a process whose parent ended is no longer found below it.
    """
    try:
        table = [row for row in process_table() if "<defunct>" not in row[3]]
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return f"The processes still running could not be listed: {error}"
    known = {pid for pid, *_ in table}
    below = {part_pid}
    while more := {pid for pid, parent, *_ in table if parent in below} - below:
        below |= more
    # Without its parent a process belongs to process 1, or on Windows still names the parent.
    alone = {pid for pid, parent, age, _ in table if age <= seconds + 1 and (parent == 1 or parent not in known)}
    lines = [f"Processes still running below the part's own ({part_pid}), or started since without a parent:"]
    for pid, parent, age, command in table:
        if pid != part_pid and pid in below | alone:
            command = " ".join(command.split())[:300]
            lines.append(f"    {pid} (parent {parent}, {age:.0f} s old): {command}")
    return "\n".join(lines if len(lines) > 1 else [*lines, "    none"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="parts at a time (default: processors)")
    args, options = parser.parse_known_args()

    waiting = selections()
    # The base folder pytest clears in a run of one process. The parts get a folder each in it: pytest
    # empties the one it is given when it starts.
    temp = ROOT / "temp"
    shutil.rmtree(temp, ignore_errors=True)
    logs = temp / "logs"
    logs.mkdir(parents=True, exist_ok=True)

    print(f"Running {len(waiting)} parts, {args.jobs} at a time. Each part's output follows when it ends.", flush=True)
    running: dict[str, tuple[subprocess.Popen, float]] = {}
    over: dict[str, float] = {}  # the parts whose tests are over, and since when
    results: dict[str, tuple[str, list[str]]] = {}
    # A test's output can hold characters that the console's encoding on Windows does not have.
    sys.stdout.reconfigure(errors="replace")
    try:
        while waiting or running:
            while waiting and len(running) < max(1, args.jobs):
                part = next(iter(waiting))
                # No cache of the last failures: the parts would write the same file.
                command = [sys.executable, "-m", "pytest", *waiting.pop(part), f"--basetemp=temp/part-{part}"]
                command += ["-p", "no:cacheprovider", *options]
                # The part writes pytest's exit status here once pytest has printed its last line.
                ended = logs / f"{part}.ended"
                ended.unlink(missing_ok=True)
                report = {
                    "ended": str(ended),
                    "while_testing": TIME_LIMIT - REPORT_AHEAD,
                    "after_tests": END_LIMIT - REPORT_AHEAD,
                }
                with open(logs / f"{part}.log", "wb") as log:
                    process = subprocess.Popen(
                        command,
                        cwd=ROOT,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        env={**os.environ, "PARADOC_TEST_PART": json.dumps(report)},
                    )
                running[part] = (process, time.monotonic())

            time.sleep(0.2)
            for part, (process, started) in list(running.items()):
                now = time.monotonic()
                seconds = now - started
                ended = logs / f"{part}.ended"
                if part not in over and ended.is_file():
                    over[part] = now
                code = process.poll()
                if code is None and (now - over[part] < END_LIMIT if part in over else seconds < TIME_LIMIT):
                    continue
                state = "passed" if code == 0 else "NOT FINISHED" if code is None else f"FAILED (exit code {code})"
                remaining = ""
                if code is None:
                    if part in over:
                        tests = "PASSED" if ended.read_text() == "0" else "FAILED"
                        state = f"TESTS {tests}, BUT THE PROCESS DID NOT END"
                    remaining = "\n" + left_running(process.pid, seconds)
                    process.kill()
                    process.wait()
                del running[part]
                output = (logs / f"{part}.log").read_text(errors="replace") + remaining
                title = f"{part}: {state} after {seconds:.0f} s"
                results[part] = (title, summary(output))
                print(f"\n{'#' * 20} {title} {'#' * 20}\n{output}", flush=True)
    finally:
        for process, _ in running.values():
            process.kill()

    print(f"\n{'#' * 20} Summary of all parts {'#' * 20}")
    for title, lines in results.values():
        print("\n".join([title, *(f"    {line}" for line in lines)]))
    failed = [title for title, _ in results.values() if ": passed after" not in title]
    print(f"{len(failed)} of {len(results)} parts failed." if failed else "All parts passed.", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
