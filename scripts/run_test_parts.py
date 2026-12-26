"""Run the test suite as several pytest processes side by side, as CI does.

    python scripts/run_test_parts.py [--jobs N] [pytest options]

The parts are fixed folders rather than work handed out test by test, because the browser tests have to
stay together in one process: they share a WebSocket server on a fixed port and unpack the web reader
into the source tree. That process must not run other tests that use asyncio either (see
tests/conftest.py). The tests that print a PDF with tectonic share a part too: on Windows, two processes
that fill its cache at the same time can get in each other's way.

The last part is every test the other parts do not name, so a new folder or file always runs, and runs
once. Exits with 1 when any part fails, finds no tests or does not finish in time.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: Folders of tests/, in parts that take about equally long without the browser. The longest one goes first.
PARTS = {
    "frontend": ["frontend"],
    "export": ["export", "sample_docs", "equations"],
    "server": ["serve", "substitution", "tasks", "docx_cross"],
}
REST = "rest"

#: A part that hangs is ended after this many seconds, so that its output is still shown.
TIME_LIMIT = 30 * 60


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
    lines = output.rstrip().splitlines()
    heads = [i for i, line in enumerate(lines) if re.match(r"=+ short test summary info =+$", line)]
    return lines[heads[-1] + 1 :] if heads else lines[-1:]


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
                with open(logs / f"{part}.log", "wb") as log:
                    process = subprocess.Popen(
                        command,
                        cwd=ROOT,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                    )
                running[part] = (process, time.monotonic())

            time.sleep(0.2)
            for part, (process, started) in list(running.items()):
                seconds = time.monotonic() - started
                code = process.poll()
                if code is None and seconds < TIME_LIMIT:
                    continue
                if code is None:
                    process.kill()
                    process.wait()
                del running[part]
                state = "passed" if code == 0 else "NOT FINISHED" if code is None else f"FAILED (exit code {code})"
                output = (logs / f"{part}.log").read_text(errors="replace")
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
