"""`paradoc dev` as a user starts it: the command in a process of its own, and its page in a browser."""

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

import paradoc

PATIENCE = 90  # seconds; a build on a busy machine takes some of them


class Preview:
    def __init__(self, cwd: Path, folder: str, log: Path):
        from paradoc.tasks.dev import _free_port

        self.log = log
        self.url = f"http://localhost:{_free_port()}/"
        port = self.url.rstrip("/").rsplit(":", 1)[1]
        source = str(Path(paradoc.__file__).parents[1])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (source, os.environ.get("PYTHONPATH"))))}
        with open(log, "wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "paradoc.cli_app", "dev", folder, "--port", port],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # a group of its own, to end the build's process with it
            )

    def text(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")

    def wait_for(self, text: str, count: int = 1) -> None:
        end = time.monotonic() + PATIENCE
        while self.text().count(text) < count:
            assert self.process.poll() is None, f"the preview has ended:\n{self.text()}"
            assert time.monotonic() < end, f"{text!r} is not in the log:\n{self.text()}"
            time.sleep(0.05)

    def stop(self) -> None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.process.pid)], capture_output=True)
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait(timeout=30)


@pytest.fixture
def start_preview(tmp_path):
    started = []

    def start(cwd: Path, folder: str) -> Preview:
        started.append(Preview(cwd, folder, tmp_path / "preview.log"))
        started[-1].wait_for("serving http")
        return started[-1]

    yield start
    for preview in started:
        preview.stop()


@pytest.fixture
def doc(tmp_path) -> Path:
    doc = tmp_path / "doc"
    (doc / "00-main").mkdir(parents=True)
    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe first text.\n")
    (doc / "tasks.py").write_text("from paradoc.tasks import task\n\n\n@task\ndef number():\n    return 1\n")
    (doc / "paradoc.toml").write_text('[build.default]\noutputs = ["static"]\n')
    return doc


@pytest.fixture
def script_errors(page) -> list:
    """What the browser reports of scripts that fail, in any page the test opens."""
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    return errors


def _shows(page, text: str) -> None:
    page.get_by_text(text, exact=True).first.wait_for(timeout=PATIENCE * 1000)


def test_the_page_shows_the_document_and_follows_an_edit(doc, page, script_errors, start_preview):
    preview = start_preview(doc.parent, "doc")
    page.goto(preview.url)
    _shows(page, "The first text.")

    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe second text.\n")
    _shows(page, "The second text.")
    assert page.get_by_text("The first text.").count() == 0
    assert script_errors == []

    # What the preview writes is no edit.
    time.sleep(1.5)
    assert preview.text().count("rebuilding...") == 1, preview.text()


@pytest.mark.parametrize("config", ["", '[build.default]\noutputs = ["html"]\n'], ids=["empty", "html"])
def test_the_page_shows_the_document_whatever_the_outputs(doc, page, script_errors, start_preview, config):
    (doc / "paradoc.toml").write_text(config)
    preview = start_preview(doc, ".")
    page.goto(preview.url)
    _shows(page, "The first text.")
    assert script_errors == []

    # The work directory is in the document's folder here: nothing written there is an edit.
    time.sleep(1.5)
    assert preview.text().count("rebuilding...") == 0, preview.text()


def test_the_page_follows_changed_settings_of_the_static_output(doc, page, script_errors, start_preview):
    config = '[build.default]\noutputs = ["static"]\n[build.default.static]\ntarget = "{}"\ninclude_frontend = false\n'
    (doc / "paradoc.toml").write_text(config.format("temp/doc/static"))
    preview = start_preview(doc, ".")
    page.goto(preview.url)
    _shows(page, "The first text.")

    link = 'header_links = [{ label = "Another page", href = "https://example.com/" }]\n'
    (doc / "paradoc.toml").write_text(config.format("elsewhere") + link)
    _shows(page, "Another page")
    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe second text.\n")
    _shows(page, "The second text.")
    assert script_errors == []

    # Another source directory gives another work directory, and the page is in that one from then on.
    (doc / "text" / "00-main").mkdir(parents=True)
    (doc / "text" / "00-main" / "main.md").write_text("# A heading\n\nThe third text.\n")
    (doc / "paradoc.toml").write_text('[paradoc]\nsource_dir = "text"\n' + config.format("elsewhere"))
    _shows(page, "The third text.")

    # The preview has a folder of its own, and leaves the published one alone.
    assert not (doc / "elsewhere").exists()
    with urllib.request.urlopen(preview.url + "manifest.json") as response:
        assert response.status == 200
