"""A program that has drawn its plots ends, also when a process still holds the browser's error output."""

import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

import paradoc
from paradoc import plot_drawing

pytest.importorskip("logistro")

# Starts the way each program below does. Every browser gets a companion that writes a line to the browser's
# error output and then holds it, until the test's "stop" file is there.
PRELUDE = """
import logging, os, pathlib, subprocess, sys

import logistro
import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio

work = pathlib.Path(sys.argv[1])
logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
logging.getLogger("browser_proc").setLevel(logging.DEBUG)

HOLD = '''
import pathlib, sys, time
print("held by a leftover process", file=sys.stderr, flush=True)
end = time.time() + 300
while time.time() < end and not pathlib.Path(sys.argv[1]).exists():
    time.sleep(0.1)
'''
get_pipe_logger = logistro.getPipeLogger


def get_held_pipe_logger(name, *args, **kwargs):
    pipe, logger = get_pipe_logger(name, *args, **kwargs)
    if name == "browser_proc":
        with open(work / "browsers", "a") as f:
            f.write("x")
        quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
        subprocess.Popen([sys.executable, "-c", HOLD, str(work / "stop")], stderr=pipe, **quiet)
    return pipe, logger


def plot(key):
    from paradoc.db import dataframe_to_plot_data

    df = pd.DataFrame({"x": [1, 2, 3], "y": [3, 1, 2]})
    return dataframe_to_plot_data(df=df, key=key, plot_type="line", caption=key, x_column="x", y_columns=["y"])


def build():
    from paradoc import OneDoc
    from paradoc.db import DbManager

    (work / "doc" / "00-main").mkdir(parents=True)
    (work / "doc" / "00-main" / "a.md").write_text("# A\\n\\n{{__p0__}}\\n\\n{{__p1__}}{plt:width:500}\\n")
    db = DbManager(work / "doc" / "data.db")
    for key in ("p0", "p1"):
        db.add_plot(plot(key))
    db.connection.close()
    one = OneDoc(source_dir=work / "doc", work_dir=work / "out")
    one.get_ast()
    return one
"""


def run(tmp_path, body, limit=20):
    """Run ``body`` after the prelude, which must end within ``limit`` seconds of being done. Its stderr."""
    script = tmp_path / "program.py"
    script.write_text(PRELUDE + body + '\n(work / "done").write_text("")\n', encoding="utf-8")
    src = str(pathlib.Path(paradoc.__file__).parents[1])
    path = os.pathsep.join(p for p in (src, os.environ.get("PYTHONPATH")) if p)
    err = tmp_path / "stderr.txt"
    with open(err, "wb") as f:
        program = subprocess.Popen(
            [sys.executable, str(script), str(tmp_path)],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": path},
            stdin=subprocess.DEVNULL,
            stdout=f,
            stderr=f,
        )
        try:
            started = time.monotonic()
            while program.poll() is None and not (tmp_path / "done").exists():
                assert time.monotonic() - started < 180, "the program didn't get done"
                time.sleep(0.05)
            try:
                code = program.wait(limit)
            except subprocess.TimeoutExpired:
                pytest.fail(f"the program was done, and still ran {limit} s later")
        finally:
            (tmp_path / "stop").touch()  # ends the companions
            program.kill()
            program.wait()
    text = err.read_text(encoding="utf-8", errors="replace")
    assert code == 0, text
    return text


def browsers(tmp_path):
    return len((tmp_path / "browsers").read_text())


def is_png(path, width, height):
    data = path.read_bytes()
    size = (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    return data[:8] == b"\x89PNG\r\n\x1a\n" and data.rstrip().endswith(b"IEND\xaeB`\x82") and size == (width, height)


HOLD_THE_PIPE = """
logistro.getPipeLogger = get_held_pipe_logger
"""

FAIL_THE_FIRST_START = """
import choreographer
import plotly.io._kaleido

plotly.io._kaleido.get_chrome = lambda *args, **kwargs: None  # no download
populate_targets = choreographer.Browser.populate_targets
calls = []


async def fail_once(self):
    calls.append(self)
    if len(calls) == 1:
        raise RuntimeError("Could not get targets")
    await populate_targets(self)


choreographer.Browser.populate_targets = fail_once
"""


def assert_built(tmp_path):
    images = next((tmp_path / "out").rglob("p0.png")).parent
    assert is_png(images / "p0.png", 800, 600) and is_png(images / "p1.png", 500, 600)


def test_a_leftover_process_does_not_hold_a_build(tmp_path):
    err = run(tmp_path, HOLD_THE_PIPE + "build()")

    assert_built(tmp_path)
    assert browsers(tmp_path) == 1
    assert "browser_proc: held by a leftover process" in err


def test_a_browser_that_failed_to_start_does_not_hold_a_build(tmp_path):
    run(tmp_path, FAIL_THE_FIRST_START + "build()\nassert len(calls) > 1")

    assert_built(tmp_path)


def test_a_leftover_process_does_not_hold_single_pictures(tmp_path):
    body = """
from paradoc.db.plot_renderer import PlotRenderer

build()._render_plots([(plot("p"), 300, 200, work / "single.png", go.Figure())], batch=False)
renderer = PlotRenderer()
for format in ("png", "jpeg", "svg"):
    renderer.render_to_image(plot("p"), output_path=work / f"to_file.{format}", format=format)
assert "base64," in renderer.render_to_image(plot("p"))
"""
    run(tmp_path, HOLD_THE_PIPE + body)

    assert browsers(tmp_path) == 6
    assert is_png(tmp_path / "single.png", 300, 200)
    assert is_png(tmp_path / "to_file.png", 800, 600)
    assert (tmp_path / "to_file.jpeg").read_bytes().endswith(b"\xff\xd9")
    assert (tmp_path / "to_file.svg").read_text(encoding="utf-8").rstrip().endswith("</svg>")


def test_a_normal_build_gives_the_same_pictures_and_no_warning(tmp_path):
    body = """
one = build()
for key, width in (("p0", 800), ("p1", 500)):
    fig = one.plot_renderer._create_figure(plot(key))
    fig.update_layout(width=width, height=600)
    fig.write_image(work / f"{key}.png", width=width, height=600)
"""
    err = run(tmp_path, body)

    assert_built(tmp_path)
    for name in ("p0.png", "p1.png"):
        assert next((tmp_path / "out").rglob(name)).read_bytes() == (tmp_path / name).read_bytes()
    assert "paradoc.plot_drawing" not in err


def test_an_error_of_the_browser_is_reported(tmp_path):
    body = r"""
from choreographer.browsers import Chromium

from paradoc.db.plot_renderer import PlotRenderer

code = "import sys; sys.stderr.write('no display\\nlast words'); sys.exit(3)"
Chromium.get_cli = lambda self: [sys.executable, "-c", code]
try:
    PlotRenderer().render_to_image(plot("p"), output_path=work / "p.png")
except Exception as e:
    print("raised:", type(e).__name__)
"""
    err = run(tmp_path, body)

    assert "raised: BrowserFailedError" in err
    assert "browser_proc: no display" in err
    assert "browser_proc: last words" in err


def test_what_the_browser_writes_last_is_logged(tmp_path):
    # This process holds the pipe itself, and writes to it when there is nothing left to do but end.
    body = r"""
from paradoc.plot_drawing import draw

pipe, _ = draw(logistro.getPipeLogger, "browser_proc")
(work / "done").write_text("")
os.write(pipe, b"line\n" * 5000 + b"the very last line\n")
"""
    err = run(tmp_path, body)

    assert err.count("browser_proc: line") == 5000
    assert "browser_proc: the very last line" in err


def test_a_process_that_keeps_writing_does_not_disturb_the_end(tmp_path):
    body = """
from paradoc.plot_drawing import draw

HOLD = HOLD.replace("time.sleep(0.1)", "print('more', file=sys.stderr, flush=True)")
os.close(draw(get_held_pipe_logger, "browser_proc")[0])
"""
    assert "browser_proc: more" in run(tmp_path, body)


@pytest.fixture
def unknown_library(monkeypatch):
    """Forgets, before and after the test, what the library was found to look like."""
    caches = (plot_drawing._reader_is_as_expected, plot_drawing._warn_different)
    for cache in caches:
        cache.cache_clear()
    yield monkeypatch
    for cache in caches:
        cache.cache_clear()


def no_thread(name, *args, **kwargs):
    return os.open(os.devnull, os.O_WRONLY), None


def never_a_daemon(name, *args, **kwargs):
    r, w = os.pipe()
    threading.Thread(target=lambda: (os.read(r, 1), os.close(r)), name=f"{name}Thread", daemon=False).start()
    return w, None


@pytest.mark.parametrize("other", [None, no_thread, never_a_daemon, lambda: None])
def test_a_library_that_looks_different_is_left_alone(unknown_library, caplog, other):
    if other is None:
        unknown_library.delattr("logistro.getPipeLogger")
    else:
        unknown_library.setattr("logistro.getPipeLogger", other)

    threads = [plot_drawing.draw(threading.current_thread) for _ in range(3)]

    assert threads == [threading.current_thread()] * 3
    assert [r.name for r in caplog.records] == ["paradoc.plot_drawing"]


def test_a_reader_that_is_no_daemon_all_the_same_is_noticed(unknown_library, caplog):
    for _ in range(2):
        os.close(plot_drawing.draw(never_a_daemon, "browser_proc")[0])

    assert [r.name for r in caplog.records] == ["paradoc.plot_drawing"]


def test_draw_raises_what_the_function_raises():
    error = KeyError("from the function")

    def fail():
        raise error

    with pytest.raises(KeyError) as caught:
        plot_drawing.draw(fail)

    assert caught.value is error
