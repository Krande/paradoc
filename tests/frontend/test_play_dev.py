"""`paradoc dev` as a user starts it: the command in a process of its own, and its page in a browser."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

import paradoc

PATIENCE = 90  # seconds; a build on a busy machine takes some of them


class Preview:
    def __init__(self, cwd: Path, folder: str, log: Path, port: int = 0, options: tuple = ()):
        from paradoc.tasks.dev import _free_port

        self.log = log
        self.port = port or _free_port()
        self.url = f"http://localhost:{self.port}/"
        source = str(Path(paradoc.__file__).parents[1])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (source, os.environ.get("PYTHONPATH"))))}
        with open(log, "wb") as output:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "paradoc.cli_app", "dev", folder, "--port", str(self.port), *options],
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

    def start(cwd: Path, folder: str, port: int = 0, options: tuple = ()) -> Preview:
        started.append(Preview(cwd, folder, tmp_path / f"preview{len(started)}.log", port, options))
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
    assert page.get_by_test_id("version-gone").count() == 0  # the notice of a server that keeps versions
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


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def test_every_page_fetched_during_a_build_is_complete(doc, start_preview):
    text = "# A heading\n\nText.\n\n# Another heading\n\nThe text number 0.\n"
    (doc / "00-main" / "main.md").write_text(text)
    preview = start_preview(doc.parent, "doc")
    whole = len(_get(preview.url))
    done = threading.Event()
    answers, wrong = [], []

    def fetch():
        while not done.is_set():
            try:
                page = _get(preview.url)
                answers.append(page)
                if b"paradoc dev" not in page or abs(len(page) - whole) > 100:
                    wrong.append(f"a page of {len(page)} bytes instead of {whole}")
                json.loads(_get(preview.url + "manifest.json"))
                assert b"The" in _get(preview.url + "sections/1.json")
            except Exception as exc:  # noqa: BLE001
                wrong.append(repr(exc))
            del answers[:-1]

    thread = threading.Thread(target=fetch)
    thread.start()
    try:
        for number in (1, 2, 3):
            (doc / "00-main" / "main.md").write_text(text.replace("number 0", f"number {number}"))
            preview.wait_for("reloading clients", number)
    finally:
        done.set()
        thread.join()
    assert answers and wrong == []
    assert b"3" in _get(preview.url + "sections/1.json")
    # The one shown and, until the next build, the one before.
    assert len(list(doc.parent.glob("temp/doc/.paradoc-preview/*/*/index.html"))) == 2


def test_an_open_page_follows_a_preview_that_was_started_again(doc, page, script_errors, start_preview):
    first = start_preview(doc.parent, "doc")
    page.goto(first.url)
    _shows(page, "The first text.")
    offline = page.get_by_text("No connection to the preview")
    assert not offline.is_visible()

    first.stop()
    offline.wait_for(timeout=PATIENCE * 1000)
    _shows(page, "The first text.")

    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe second text.\n")
    second = start_preview(doc.parent, "doc", first.port)
    assert f"serving http://localhost:{first.port}/" in second.text()
    _shows(page, "The second text.")
    offline.wait_for(state="hidden")
    assert script_errors == []


TASKS = "from paradoc.tasks import task\n\n\n@task\ndef number():\n    return 1\n"
# In a message, markup is text. As HTML it would run.
FAILING = "raise ValueError('<img src=x onerror=\"document.title=1\"> is no number')\n"
MESSAGE = 'ValueError: <img src=x onerror="document.title=1"> is no number'


def test_the_page_shows_why_a_build_failed_until_the_next_good_one(doc, page, script_errors, start_preview):
    preview = start_preview(doc.parent, "doc")
    page.goto(preview.url)
    _shows(page, "The first text.")

    (doc / "tasks.py").write_text(FAILING)
    _shows(page, MESSAGE)
    assert page.get_by_text("The last build failed.").is_visible()
    assert page.get_by_text("The first text.").is_visible()
    assert page.locator("img[src=x]").count() == 0
    page.reload()  # told on connecting too
    _shows(page, MESSAGE)
    _shows(page, "The first text.")

    (doc / "tasks.py").write_text(TASKS)
    page.get_by_text("The last build failed.").wait_for(state="hidden", timeout=PATIENCE * 1000)
    _shows(page, "The first text.")
    assert script_errors == []


def test_the_page_lists_what_a_build_lost(doc, page, script_errors, start_preview):
    preview = start_preview(doc.parent, "doc")
    page.goto(preview.url)
    _shows(page, "The first text.")

    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe second text.\n\n![A picture](gone.png)\n")
    _shows(page, "The second text.")
    page.get_by_text("Parts of the document are missing.").wait_for()
    assert "gone.png" in page.locator("#paradoc-dev pre").inner_text()

    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe third text.\n")
    _shows(page, "The third text.")
    assert not page.get_by_text("Parts of the document are missing.").is_visible()
    assert script_errors == []


@pytest.mark.parametrize("file, text", [("tasks.py", FAILING), ("paradoc.toml", "[build.default\n")])
def test_an_error_at_the_start_is_shown_and_can_be_repaired(doc, page, script_errors, start_preview, file, text):
    good = (doc / file).read_text()
    (doc / file).write_text(text)
    preview = start_preview(doc.parent, "doc")
    page.goto(preview.url)
    _shows(page, "The build failed.")
    message = page.locator("#paradoc-dev pre").inner_text()
    assert message == MESSAGE if file == "tasks.py" else "TOMLDecodeError" in message

    (doc / file).write_text(good)
    _shows(page, "The first text.")
    assert not page.get_by_text("The build failed.").is_visible()
    assert script_errors == []


def _chapters(before: int = 3, section: str = "## Section {n}b\n\n", gone: int = 0) -> str:
    """Eight chapters with two sections each; `before` paragraphs of the first section come before the rest."""
    text = ""
    for n in range(1, 9):
        text += f"# Chapter {n}\n\n## Section {n}a\n\n" + "Some words in a paragraph. " * 40 + "\n\n"
        text += ("Text above. " * 60 + "\n\n") * before
        text += ("" if n == gone else section.format(n=n)) + ("Words of the section. " * 50 + "\n\n") * 6
    return text


DISTANCE = """(name) => {
    const root = document.querySelector('[data-search-root]')
    const heading = root && [...root.querySelectorAll('h1,h2')].find((h) => h.textContent.endsWith(name))
    return heading ? heading.getBoundingClientRect().top - root.getBoundingClientRect().top : null
}"""


@pytest.mark.parametrize("page_view", [True, False], ids=["page_view", "scroll_view"])
def test_the_reader_stays_at_the_heading_when_the_page_reloads(doc, page, script_errors, start_preview, page_view):
    main = doc / "00-main" / "main.md"
    main.write_text(_chapters())
    preview = start_preview(doc.parent, "doc")
    page.add_init_script(f"localStorage.setItem('paradoc-page-view', '{int(page_view)}')")
    page.goto(preview.url)
    page.locator("h1").first.wait_for(timeout=PATIENCE * 1000)
    if page_view:
        for _ in range(2):
            page.get_by_role("button", name="Zoom out").click()
    zoom = page.get_by_role("button", name="Fit page to width")
    shown_zoom = zoom.inner_text() if page_view else None
    page.get_by_role("link", name="Section 6b").first.click()
    page.wait_for_function(f"Math.abs(({DISTANCE})('Section 6b')) < 40")
    time.sleep(3)  # the reader holds the heading for a while
    page.mouse.move(640, 400)
    page.mouse.wheel(0, 300)
    page.wait_for_timeout(500)
    was = page.evaluate(DISTANCE, "Section 6b")
    assert was < -200

    def edit(text: str) -> None:
        page.evaluate("window.oldPage = true")
        main.write_text(text)
        page.wait_for_function("!window.oldPage", timeout=PATIENCE * 1000)

    def is_at(heading: str, distance: float) -> None:
        near = f"Math.abs(({DISTANCE})('{heading}') - ({distance})) <= 2"
        page.wait_for_function(f"({DISTANCE})('{heading}') !== null && {near}")
        page.wait_for_timeout(1000)
        assert page.evaluate(near), page.evaluate(DISTANCE, heading)

    edit(_chapters(before=8))  # longer above
    is_at("Section 6b", was)
    edit(_chapters(before=1))  # shorter
    is_at("Section 6b", was)
    if page_view:
        assert zoom.inner_text() == shown_zoom
    edit(_chapters(gone=6))
    is_at("Section 6a", 16)
    assert script_errors == []


@pytest.mark.parametrize("options, built", [((), set()), (("--also", "docx", "--also", "odt"), {".docx", ".odt"})])
def test_other_formats_are_built_only_when_asked_for(doc, start_preview, options, built):
    (doc / "paradoc.toml").write_text('[build.default]\noutputs = ["docx", "html", "static"]\n')
    preview = start_preview(doc.parent, "doc", options=options)
    (doc / "00-main" / "main.md").write_text("# A heading\n\nThe second text.\n")
    preview.wait_for("reloading clients")
    assert b"second" in _get(preview.url + "sections/0.json")

    made = {path.suffix for path in doc.parent.glob("temp/doc/_dist/*") if path.stem == "doc"}
    assert made == built
    left_out = "html" if built else "docx, html"
    assert f"not built here: {left_out} (outputs of the profile 'default')" in preview.text()
