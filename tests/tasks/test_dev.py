"""Tests for `paradoc dev` helpers.

The pure helpers (`_inject_reload_script`, `_is_ignored`,
`_resolve_bundle_dir`, `_watch_paths`), and the loop itself on a small
document: real builds in child processes, real file events.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import paradoc
from paradoc.tasks import dev
from paradoc.tasks.dev import (
    _INJECTION_MARKER,
    _inject_reload_script,
    _is_ignored,
    _resolve_bundle_dir,
    _watch_paths,
)

# ---------------- reload script injection ----------------


def test_inject_reload_script_inserts_before_body(tmp_path: Path):
    html = tmp_path / "index.html"
    html.write_text("<html><body>hi</body></html>")
    _inject_reload_script(html, ws_port=12345)
    out = html.read_text()
    assert _INJECTION_MARKER in out
    assert "ws://" in out
    assert "12345" in out
    # script lands before </body>
    assert out.index("paradoc dev") < out.index("</body>")


def test_inject_reload_script_is_idempotent(tmp_path: Path):
    html = tmp_path / "index.html"
    html.write_text("<html><body>hi</body></html>")
    _inject_reload_script(html, ws_port=12345)
    first = html.read_text()
    _inject_reload_script(html, ws_port=12345)
    assert html.read_text() == first  # no duplicate inject


def test_inject_reload_script_no_body_tag_appends(tmp_path: Path):
    """Robust to malformed HTML — append at the end."""
    html = tmp_path / "index.html"
    html.write_text("<html>no body tag here</html>")
    _inject_reload_script(html, ws_port=9000)
    assert _INJECTION_MARKER in html.read_text()


def test_inject_reload_script_missing_file_is_warning_not_error(tmp_path: Path):
    """A missing index.html shouldn't raise — log + carry on."""
    _inject_reload_script(tmp_path / "absent.html", ws_port=8000)


# ---------------- ignored paths ----------------


def test_is_ignored_filters_cache(tmp_path: Path):
    assert _is_ignored(tmp_path / ".paradoc-cache" / "x.pkl", tmp_path) is True
    assert _is_ignored(tmp_path / "__pycache__" / "tasks.cpython-312.pyc", tmp_path) is True
    assert _is_ignored(tmp_path / "temp" / "x.txt", tmp_path) is True
    assert _is_ignored(tmp_path / ".cache" / "y.json", tmp_path) is True
    assert _is_ignored(tmp_path / "static_output" / "manifest.json", tmp_path) is True


def test_is_ignored_lets_real_sources_through(tmp_path: Path):
    assert _is_ignored(tmp_path / "tasks.py", tmp_path) is False
    assert _is_ignored(tmp_path / "report" / "00-main" / "intro.md", tmp_path) is False
    assert _is_ignored(tmp_path / "filters.py", tmp_path) is False


# ---------------- watch path resolution ----------------


def test_watch_paths_includes_report_when_present(tmp_path: Path):
    doc = tmp_path / "doc"
    doc.mkdir()
    (doc / "tasks.py").write_text("")
    (doc / "filters.py").write_text("")
    (doc / "paradoc.toml").write_text("")
    (doc / "report").mkdir()
    (doc / "report" / "intro.md").write_text("")

    paths = _watch_paths(doc)
    assert (doc / "tasks.py") in paths
    assert (doc / "filters.py") in paths
    assert (doc / "paradoc.toml") in paths
    assert (doc / "report") in paths


def test_watch_paths_falls_back_to_doc_root_without_report(tmp_path: Path):
    doc = tmp_path / "doc"
    doc.mkdir()
    (doc / "tasks.py").write_text("")
    paths = _watch_paths(doc)
    assert doc in paths


def test_watch_paths_skips_missing_files(tmp_path: Path):
    doc = tmp_path / "doc"
    doc.mkdir()
    # only tasks.py exists; filters.py + paradoc.toml don't
    (doc / "tasks.py").write_text("")
    paths = _watch_paths(doc)
    assert (doc / "tasks.py") in paths
    assert (doc / "filters.py") not in paths
    assert (doc / "paradoc.toml") not in paths


# ---------------- bundle dir resolution ----------------


def test_resolve_bundle_dir_finds_static_subdir(tmp_path: Path):
    work_dir = tmp_path / "work"
    static = work_dir / "_build" / "static"
    static.mkdir(parents=True)
    (static / "index.html").write_text("")
    one = SimpleNamespace(work_dir=str(work_dir))
    assert _resolve_bundle_dir(one) == static


def test_resolve_bundle_dir_falls_back_to_work_dir(tmp_path: Path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    one = SimpleNamespace(work_dir=str(work_dir))
    # No index.html anywhere -> falls back to work_dir.
    assert _resolve_bundle_dir(one) == work_dir


# ---------------- the loop ----------------


@pytest.fixture
def doc(tmp_path: Path, monkeypatch) -> Path:
    """A document whose tasks.py and filters.py each import a helper from beside the document."""
    doc = tmp_path / "doc"
    (doc / "report" / "00-main").mkdir(parents=True)
    (doc / "report" / "00-main" / "main.md").write_text("# Title\n\nThe text is ${ texts.shown }.\n")
    (doc / "paradoc.toml").write_text(
        '[paradoc]\nsource_dir = "report"\n[build.default]\noutputs = ["static"]\n'
        f'[build.default.static]\ntarget = "{(tmp_path / "work" / "static").as_posix()}"\ninclude_frontend = false\n'
    )
    (doc / "tasks.py").write_text(
        "from paradoc.tasks import task\nimport dev_task_helper\n"
        "@task\ndef number():\n    return dev_task_helper.number()\n"
    )
    (doc / "filters.py").write_text(
        textwrap.dedent(
            """
            from paradoc.filters import Filter, attr
            from paradoc.tasks import TaskHandle
            import dev_filter_helper

            class Texts(Filter):
                @attr
                def shown(self):
                    return f"{self.task.results()[0]}-{dev_filter_helper.word()}"

            texts = Texts(name="texts", task=TaskHandle.unbound("_paradoc_tasks_doc.number"))
            """
        )
    )
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "dev_task_helper.py").write_text("def number():\n    return 111\n")
    (lib / "dev_filter_helper.py").write_text("def word():\n    return 'before'\n")
    monkeypatch.syspath_prepend(str(lib))
    return doc


def _bundle_text(tmp_path: Path) -> str:
    return "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "work" / "static").rglob("*.json"))


def test_loop_shows_an_edited_helper_and_survives_a_failing_build(doc: Path, tmp_path: Path, monkeypatch, caplog):
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    lib = tmp_path / "lib"
    reloads = []

    async def broadcast(self, message):
        reloads.append(message)

    monkeypatch.setattr(dev._ReloadBus, "broadcast", broadcast)

    async def until(condition):
        end = time.monotonic() + 60
        while not condition():
            assert time.monotonic() < end, caplog.text
            await asyncio.sleep(0.05)

    def shows(text):
        """Read the bundle only between builds: a file open here could not be replaced on Windows. No
        build can start while this runs, as the loop runs in the same thread."""
        builds = caplog.text.count("rebuilding...")
        ended = len(reloads) + caplog.text.count("build failed")
        return builds == ended and text in _bundle_text(tmp_path)

    async def scenario():
        loop = asyncio.create_task(
            dev.serve_and_watch(doc, port=dev._free_port(), work_dir=tmp_path / "work", debounce_ms=50)
        )
        await until(lambda: "serving http" in caplog.text or loop.done())
        assert "111-before" in _bundle_text(tmp_path)

        (lib / "dev_task_helper.py").write_text("def number():\n    return 222\n")
        await until(lambda: shows("222-before"))

        (lib / "dev_filter_helper.py").write_text("def word():\n    return 'after_'\n")
        await until(lambda: shows("222-after_"))

        (lib / "dev_task_helper.py").write_text("def number(:\n")
        await until(lambda: "build failed" in caplog.text)
        assert "SyntaxError" in caplog.text and not loop.done()

        (lib / "dev_task_helper.py").write_text("raise SystemExit(7)\n")
        await until(lambda: "exit code 7" in caplog.text)

        (lib / "dev_task_helper.py").write_text("def number():\n    return 333\n")
        await until(lambda: shows("333-after_"))

        # An editor may write another file and put it in the place of the old one.
        for text in ("444", "555"):
            config = doc / "paradoc.toml"
            other = doc / "paradoc.toml.new"
            other.write_text(config.read_text() + f"# {text}\n")
            builds = caplog.text.count("rebuilding...")
            os.replace(other, config)
            await until(lambda: caplog.text.count("rebuilding...") > builds and shows("333-after_"))
            await asyncio.sleep(0.5)

        # The builds read all these files, which is no reason for another one.
        await asyncio.sleep(1.5)
        builds = caplog.text.count("rebuilding...")
        await asyncio.sleep(1.5)
        assert caplog.text.count("rebuilding...") == builds

        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())


def test_failing_first_build_ends_the_loop_with_its_error_logged(doc: Path, tmp_path: Path, caplog):
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    (doc / "tasks.py").write_text("raise ValueError('no such number')\n")
    with pytest.raises(dev.BuildProcessError):
        asyncio.run(dev.serve_and_watch(doc, port=dev._free_port(), work_dir=tmp_path / "work"))
    assert "ValueError: no such number" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGINT")
def test_interrupt_ends_the_build_too(doc: Path, tmp_path: Path):
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    pid_file = tmp_path / "pid"
    (tmp_path / "lib" / "dev_task_helper.py").write_text(
        "import os, time\nfrom pathlib import Path\ndef number():\n"
        f"    Path({str(pid_file)!r}).write_text(str(os.getpid()))\n    time.sleep(120)\n"
    )
    env = {**os.environ}
    env["PYTHONPATH"] = os.pathsep.join((str(Path(paradoc.__file__).parents[1]), str(tmp_path / "lib")))
    command = [sys.executable, "-m", "paradoc.tasks.cli", "dev", str(doc), "--work-dir", str(tmp_path / "work")]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        end = time.monotonic() + 60
        while not (pid_file.exists() and pid_file.read_text()):
            assert time.monotonic() < end and process.poll() is None
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)  # to the parent alone, unlike Ctrl-C in a terminal
        output, _ = process.communicate(timeout=30)
    finally:
        process.kill()
    assert "stopped." in output and "Traceback" not in output
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
