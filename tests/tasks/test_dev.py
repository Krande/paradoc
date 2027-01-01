"""Tests for `paradoc dev` helpers.

The pure helpers (`_with_reload_script`, `_is_ignored`,
`_own_output`), and the loop itself on a small
document: real builds in child processes, real file events.
"""

from __future__ import annotations

import asyncio
import errno
import http.client
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import dev
from paradoc.tasks.config import load_task_config
from paradoc.tasks.dev import _is_ignored, _own_output, _with_reload_script

# ---------------- reload script injection ----------------


def test_reload_script_comes_first_in_the_head():
    """Tags in the strings of the page's own scripts are left alone."""
    head = b'<!doctype html>\n<html><head lang="en">'
    rest = b"<script>const page = '<head></head><body></body>'</script></head><body>hi</body></html>"
    page = _with_reload_script(head + rest, ws_port=12345)
    assert page.startswith(head + b"<!-- paradoc dev") and page.endswith(b"</script>" + rest)
    assert b"':12345'" in page


def test_reload_script_in_a_page_without_a_head():
    page = _with_reload_script(b"<header>text</header>", ws_port=9000)
    assert b"':9000'" in page and page.endswith(b"</script><header>text</header>")


# ---------------- ignored paths ----------------


def test_is_ignored_filters_cache(tmp_path: Path):
    assert _is_ignored(tmp_path / ".paradoc-cache" / "x.pkl", tmp_path) is True
    assert _is_ignored(tmp_path / "__pycache__" / "tasks.cpython-312.pyc", tmp_path) is True
    assert _is_ignored(tmp_path / ".paradoc-preview" / "ports.json", tmp_path) is True


def test_is_ignored_lets_real_sources_through(tmp_path: Path):
    assert _is_ignored(tmp_path / "tasks.py", tmp_path) is False
    assert _is_ignored(tmp_path / "report" / "00-main" / "intro.md", tmp_path) is False
    assert _is_ignored(tmp_path / "filters.py", tmp_path) is False
    assert _is_ignored(tmp_path / "temp" / "x.md", tmp_path) is False


# ---------------- the preview's own folder ----------------


def test_preview_in_a_work_directory_that_holds_the_source_is_output(tmp_path: Path):
    (tmp_path / "paradoc.toml").write_text("")
    own = _own_output(tmp_path, load_task_config(tmp_path / "paradoc.toml"), tmp_path)
    assert own.covers(tmp_path / ".paradoc-preview" / "sections" / "0.json")
    assert not own.covers(tmp_path / "00-main" / "main.md")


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
    return "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "work" / ".paradoc-preview").rglob("*.json"))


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
        return builds == len(reloads) and text in _bundle_text(tmp_path)

    async def scenario():
        loop = asyncio.create_task(
            dev.serve_and_watch(doc, port=dev._free_port(), work_dir=tmp_path / "work", debounce_ms=50)
        )
        await until(lambda: "serving http" in caplog.text or loop.done())
        assert "111-before" in _bundle_text(tmp_path)
        assert not (tmp_path / "work" / "static").exists()  # the target of the static output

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


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):  # Windows needs a right for it
        pytest.skip("this system cannot make links")


def _edit_file(path: Path, text: str) -> None:
    """In place, so that a link stays one."""
    path.write_text(text)


def _replace_file(path: Path, text: str) -> None:
    """As many editors do: write another file and put it in the place of the old one."""
    other = path.with_name(path.name + ".new")
    other.write_text(text)
    os.replace(other, path)


def _beside_the_link_or_its_target(tmp_path: Path, lib: Path) -> Path:
    """Make both files that `lib/../beside.py` may mean, with `lib` a link to `real/deep`. Returns the one
    this system opens: on Windows the one beside the link, elsewhere the one beside the link's target."""
    both = [tmp_path / "beside.py", tmp_path / "real" / "beside.py"]
    for file in both:
        file.write_text("1")
    (opened,) = [file for file in both if os.path.samefile(file, lib / ".." / "beside.py")]
    return opened


@pytest.mark.parametrize("edit", [_edit_file, _replace_file])
@pytest.mark.parametrize("way", ["folder", "nested_folder", "file", "dots", "dots_after_a_link"])
def test_edit_behind_a_link_is_seen(tmp_path: Path, monkeypatch, caplog, way, edit):
    """Real links and real file events; the build only says which files it read."""
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    doc, real, lib = tmp_path / "doc", tmp_path / "real" / "deep", tmp_path / "lib"
    for folder in (doc / "report", real, tmp_path / "links"):
        folder.mkdir(parents=True)
    (doc / "tasks.py").write_text("")
    target = real / "helper.py"
    target.write_text("1")
    imported = set()
    if way == "folder":
        _link(lib, real)
        imported = {lib / "helper.py"}
    elif way == "nested_folder":
        _link(tmp_path / "links" / "first", tmp_path / "real")
        _link(lib, tmp_path / "links" / "first")
        imported = {lib / "deep" / "helper.py"}
    elif way == "file":
        lib.mkdir()
        _link(lib / "helper.py", target)
        imported = {lib / "helper.py"}
    elif way == "dots":
        imported = {doc / ".." / "real" / "deep" / "helper.py"}
    else:
        _link(lib, real)
        target = _beside_the_link_or_its_target(tmp_path, lib)
        imported = {lib / ".." / "beside.py"}
    for path in tmp_path.rglob("*"):
        if path.is_file():
            os.utime(path, (1, 1))  # long before the build
    builds = []

    async def build(doc_root, **kwargs):
        builds.append(1)
        return dev._Built(tmp_path / "work", set(imported), "")

    monkeypatch.setattr(dev, "_build", build)

    async def scenario():
        loop = asyncio.create_task(dev.serve_and_watch(doc, port=dev._free_port(), debounce_ms=50))
        while "serving http" not in caplog.text:
            assert not loop.done()
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        assert len(builds) == 1
        for count in (2, 3):  # also after the file was replaced once
            edit(target, "2" * count)
            end = time.monotonic() + 20
            while len(builds) < count:
                assert time.monotonic() < end, "the edit was not seen"
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.4)
            assert len(builds) == count
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())


def test_which_loaded_modules_are_of_the_user(tmp_path: Path, monkeypatch):
    environment, project = tmp_path / "env", tmp_path / "project"
    stdlib = environment / "lib" / "python3"
    packages = stdlib / "site-packages"
    for folder in (packages / "linked_out", project / "src", project / "package"):
        folder.mkdir(parents=True)
    _link(tmp_path / "env_link", environment)
    _link(packages / "package", project / "package")
    _link(project / "vendored", packages / "linked_out")
    _link(project / "helper.py", stdlib / "helper.py")
    monkeypatch.setattr(dev.sysconfig, "get_path", lambda name: str(stdlib if "stdlib" in name else packages))
    through_link = tmp_path / "env_link" / "lib" / "python3"
    installed = [
        stdlib / "json.py",
        through_link / "json.py",
        packages / "a.py",
        through_link / "site-packages" / "a.py",
        packages / "package" / "a.py",
        project / ".." / "env" / "lib" / "python3" / "json.py",
        Path(dev.__file__),
    ]
    of_the_user = [
        project / "src" / "a.py",
        project / "package" / "a.py",
        project / "vendored" / "a.py",
        project / "helper.py",
    ]
    monkeypatch.setattr(dev.sys, "modules", {})
    assert dev._user_files(set(map(str, installed))) == set()
    assert dev._user_files(set(map(str, of_the_user))) == set(of_the_user)
    dots = stdlib / ".." / ".." / ".." / "project" / "src" / "a.py"
    assert {p.resolve() for p in dev._user_files({str(dots)})} == {(project / "src" / "a.py").resolve()}


def test_dots_after_a_link_lead_to_the_file_the_system_opens(tmp_path: Path, monkeypatch):
    lib = tmp_path / "lib"
    (tmp_path / "real" / "deep").mkdir(parents=True)
    _link(lib, tmp_path / "real" / "deep")
    opened = _beside_the_link_or_its_target(tmp_path, lib)
    monkeypatch.setattr(dev.sys, "modules", {})
    (found,) = dev._user_files({str(lib / ".." / "beside.py")})
    assert os.path.samefile(found, opened)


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


def _addresses_of_this_machine() -> list[str]:
    """127.0.0.1, ::1 if there is one, and the address other computers use, if any."""
    found = dev._addresses("localhost")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))  # sends nothing
            found.append(sock.getsockname()[0])
        except OSError:
            pass
    return list(dict.fromkeys(found))


async def _served(tmp_path: Path, monkeypatch, caplog, check, **options) -> None:
    """Run `check(port, ws_port)` in a thread while the loop serves a page; the build is a stand-in."""
    doc, bundle = tmp_path / "doc", tmp_path / "bundle"
    doc.mkdir()
    bundle.mkdir()
    (bundle / "index.html").write_text("<body>built</body>")
    (bundle / "other.txt").write_text("other")

    async def build(doc_root, **kwargs):
        return dev._Built(bundle, set(), "")

    monkeypatch.setattr(dev, "_build", build)
    host = options.get("host", "localhost")
    port, ws_port = dev._free_port(None, host), dev._free_port(None, host)
    loop = asyncio.create_task(dev.serve_and_watch(doc, port=port, ws_port=ws_port, **options))
    while "serving http" not in caplog.text:
        assert not loop.done(), loop.exception()
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.2)
    try:
        await asyncio.to_thread(check, port, ws_port)
    finally:
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop


def _page(address: str, port: int, path: str = "/", **headers) -> tuple[int, str]:
    connection = http.client.HTTPConnection(address, port, timeout=5)
    connection.request("GET", path, headers=headers)
    response = connection.getresponse()
    text = response.read().decode()
    connection.close()
    return response.status, text


def _url(address: str, port: int) -> str:
    return f"ws://[{address}]:{port}" if ":" in address else f"ws://{address}:{port}"


def test_only_this_computer_reaches_the_page_and_its_reload_channel(tmp_path: Path, monkeypatch, caplog):
    websocket = pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    addresses = _addresses_of_this_machine()
    monkeypatch.setenv("no_proxy", ",".join(addresses))

    def check(port, ws_port):
        # Both, as a browser may take either for "localhost".
        for address in dev._addresses("localhost"):
            status, text = _page(address, port)
            assert status == 200 and f"':{ws_port}'" in text
            assert _page(address, port, path="/index.html?a=1") == (200, text)
            assert _page(address, port, path="/other.txt") == (200, "other")
            websocket.create_connection(_url(address, ws_port), timeout=5).close()
        for address in set(addresses) - {"127.0.0.1", "::1"}:
            for closed in (port, ws_port):
                with pytest.raises(OSError):
                    socket.create_connection((address, closed), timeout=2).close()
        for page in ("http://localhost:1", "http://127.0.0.1:1", "http://[::1]:1"):
            websocket.create_connection(_url("127.0.0.1", ws_port), timeout=5, origin=page).close()
        for page in ("https://other.example.com", "http://other.example.com", "null", "file://"):
            with pytest.raises(websocket.WebSocketBadStatusException, match="403"):
                websocket.create_connection(_url("127.0.0.1", ws_port), timeout=5, origin=page)
        websocket.create_connection(_url("127.0.0.1", ws_port), timeout=5, suppress_origin=True).close()
        # A name that somebody else pointed at this computer.
        assert _page("127.0.0.1", port, Host="rebound.example.com")[0] == 403
        with pytest.raises(websocket.WebSocketBadStatusException):
            websocket.create_connection(_url("127.0.0.1", ws_port), timeout=5, host="rebound.example.com")

    with caplog.at_level(logging.INFO):
        asyncio.run(_served(tmp_path, monkeypatch, caplog, check))
    assert "serving http://localhost:" in caplog.text
    assert (tmp_path / "bundle" / "index.html").read_text() == "<body>built</body>"


def test_host_option_opens_the_page_to_the_network(tmp_path: Path, monkeypatch, caplog):
    websocket = pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    addresses = [address for address in _addresses_of_this_machine() if ":" not in address]
    monkeypatch.setenv("no_proxy", ",".join(addresses))

    def check(port, ws_port):
        for address in addresses:
            assert _page(address, port, Host="any-name")[0] == 200
            for name, page in ((address, f"http://{address}:{port}"), ("any-name", f"http://any-name:{port}")):
                websocket.create_connection(_url(address, ws_port), timeout=5, host=name, origin=page).close()
            for page in ("http://other.example.com", "null"):
                with pytest.raises(websocket.WebSocketBadStatusException, match="403"):
                    websocket.create_connection(_url(address, ws_port), timeout=5, host="any-name", origin=page)

    with caplog.at_level(logging.INFO):
        asyncio.run(_served(tmp_path, monkeypatch, caplog, check, host="0.0.0.0"))
    assert "serving http://0.0.0.0:" in caplog.text


def test_a_port_in_use_on_the_address_is_not_taken():
    for address in dev._addresses("localhost"):
        with dev._listen(address, 0) as taken:
            taken.listen()
            port = taken.getsockname()[1]
            assert dev._free_port(port) != port
    # In use on another address only: free.
    others = set(_addresses_of_this_machine()) - {"127.0.0.1", "::1"}
    for address in others:
        with dev._listen(address, 0) as taken:
            taken.listen()
            port = taken.getsockname()[1]
            assert dev._free_port(port) == port


@pytest.mark.parametrize("address", dev._addresses("localhost"))
def test_the_port_of_a_server_that_has_just_ended_is_free(address):
    server = dev._listen(address, 0)
    server.listen()
    port = server.getsockname()[1]
    with socket.create_connection((address, port), timeout=5) as client:
        connection, _ = server.accept()
        connection.close()  # by the server first: the system keeps this connection for a while
        assert client.recv(1) == b""
    server.close()
    assert dev._free_port(port) == port


def test_a_preview_takes_the_port_of_the_last_one_when_the_asked_one_is_in_use(tmp_path: Path, caplog):
    with dev._listen("127.0.0.1", 0) as taken:
        taken.listen()
        asked = taken.getsockname()[1]
        first = dev._choose_ports(tmp_path, "localhost", asked, asked)
        assert asked not in first
        assert f"port {asked} is in use, the preview gets port {first[0]}" in caplog.text
        caplog.clear()
        assert dev._choose_ports(tmp_path, "localhost", asked, asked) == first
        assert "does not follow" not in caplog.text
        with dev._listen("127.0.0.1", first[0]) as other:
            other.listen()
            assert dev._choose_ports(tmp_path, "localhost", asked, asked)[0] not in (asked, first[0])
    (tmp_path / dev._LAST_PORTS).write_text(f"[{first[0]}, {first[1]}]")
    caplog.clear()
    assert dev._choose_ports(tmp_path, "localhost", asked, first[1]) == (asked, first[1])
    assert f"the last preview had the ports {first[0]} and {first[1]}" in caplog.text


def _built_here(doc: Path, tmp_path: Path, monkeypatch) -> dev._Built:
    """What the child would report, built in this process so that a test can change what it uses."""
    sent = []

    class Connection:
        def send(self, message):
            sent.append(message)

    monkeypatch.setattr(dev.sys, "dont_write_bytecode", True)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    options = dict(profile="default", no_cache=False, work_dir=tmp_path / "work")
    try:
        dev._build_child(Connection(), logging.INFO, doc, {**options, "preview_dir": tmp_path / "page"})
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
    kind, result = sent[-1]
    assert kind == "done"
    return result


def test_a_page_that_is_not_complete_is_not_shown(doc: Path, tmp_path: Path, monkeypatch, caplog):
    """The export itself fails: it enters that in the errors and returns."""
    from paradoc.io.ast.exporter import ASTExporter

    def fail(self, output_dir):
        raise OSError("no space left")

    monkeypatch.setattr(ASTExporter, "_copy_frontend_for_static", fail)
    assert _built_here(doc, tmp_path, monkeypatch).folder is None


@pytest.mark.parametrize("reader", ["missing", "cut_off", "damaged"])
def test_a_page_without_its_reader_is_not_shown(doc: Path, tmp_path: Path, monkeypatch, caplog, reader):
    from paradoc.io.ast import exporter

    package = tmp_path / "package"
    archive = package / "frontend" / "resources" / "frontend.zip"
    archive.parent.mkdir(parents=True)
    if reader != "missing":
        data = bytearray((Path(exporter.__file__).parents[2] / archive.relative_to(package)).read_bytes())
        middle = len(data) // 2
        data[middle : middle + 100] = bytes(100)
        archive.write_bytes(data if reader == "damaged" else data[:middle])
    monkeypatch.setattr(exporter, "__file__", str(package / "io" / "ast" / "exporter.py"))
    built = _built_here(doc, tmp_path, monkeypatch)
    assert (tmp_path / "page" / "manifest_files.json").is_file()
    assert (tmp_path / "page" / "index.html").exists() == (reader == "damaged")
    assert built.folder is None
    assert "not complete" in built.problem and "'frontend'" in built.problem


class _Counts(list):
    """The number of rebuilds for each edit."""

    #: The events of each edit and the watches at the end. For the message of an assertion: a text, as pytest cuts
    #: the repr of anything else, and in one line, as its summary may show only the first.
    report = ""


def _rebuilds_after(doc: Path, monkeypatch, caplog, *edits, observers=None) -> _Counts:
    """How many rebuilds each edit starts. Real file events; the build is a stand-in that writes the page.

    `observers` gets the observer."""
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    observers = [] if observers is None else observers
    start, dispatch, events = Observer.start, FileSystemEventHandler.dispatch, []

    def noted_start(self):
        observers.append(self)
        start(self)

    def noted_dispatch(self, event):
        if event.event_type in dev._CHANGES:
            places = " -> ".join(
                os.path.relpath(path, doc.parent) for path in (event.src_path, event.dest_path) if path
            )
            events.append(f"{event.event_type} {places}")
        dispatch(self, event)

    monkeypatch.setattr(Observer, "start", noted_start)
    monkeypatch.setattr(FileSystemEventHandler, "dispatch", noted_dispatch)
    monkeypatch.chdir(doc.parent)
    builds = []

    async def build(doc_root, **kwargs):
        builds.append(1)
        folder = kwargs.get("preview_dir", doc.parent / "page")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text("page")
        return dev._Built(folder, set(), "")

    monkeypatch.setattr(dev, "_build", build)
    for path in doc.parent.rglob("*"):
        if path.is_file():
            os.utime(path, (1, 1))  # long before the first build
    counts = _Counts()

    async def scenario():
        loop = asyncio.create_task(dev.serve_and_watch(doc, port=dev._free_port(), debounce_ms=100))
        try:
            while "serving http" not in caplog.text:
                assert not loop.done(), loop.exception()
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.4)
            for number, edit in enumerate(edits):
                before = len(builds)
                events.append(f"[edit {number}]")
                await asyncio.to_thread(edit)
                end = time.monotonic() + 3
                while len(builds) == before and time.monotonic() < end:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.6)  # for one too many
                counts.append(len(builds) - before)
            assert not loop.done()
        finally:
            threads = [("dispatcher", observer) for observer in observers]
            for observer in observers:
                for emitter in observer.emitters:
                    place = os.path.relpath(emitter.watch.path, doc.parent)
                    threads.append((place + "/**" * emitter.watch.is_recursive, emitter))
            watches = [f"{name} {'alive' if thread.is_alive() else 'ENDED'}" for name, thread in threads]
            counts.report = f"rebuilds {counts}; events: {', '.join(events)}; at the end: {', '.join(watches)}"
            print(counts.report)  # for a failure in here
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    return counts


def _document(tmp_path: Path, source_dir: str = "", text_in: str = "doc") -> Path:
    doc = tmp_path / "doc"
    for folder in (doc / "report", tmp_path / text_in / "00-main"):
        folder.mkdir(parents=True, exist_ok=True)
    (tmp_path / text_in / "00-main" / "a.md").write_text("# A\n")
    (doc / "tasks.py").write_text("")
    (doc / "paradoc.toml").write_text(f'[paradoc]\nsource_dir = "{source_dir}"\n' if source_dir else "")
    return doc


def test_an_edit_in_a_source_directory_elsewhere_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path, "../chapters", "chapters")
    text = tmp_path / "chapters" / "00-main" / "a.md"
    counts = _rebuilds_after(doc, monkeypatch, caplog, lambda: text.write_text("# B\n"))
    assert counts == [1], counts.report


def test_an_edit_beside_a_report_folder_that_is_not_the_source_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    (doc / "top.md").write_text("1")
    edits = [lambda: (doc / "top.md").write_text("2"), lambda: (doc / "00-main" / "a.md").write_text("# B\n")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 1], counts.report


def test_a_new_filters_file_beside_the_source_directory_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path, "report", "doc/report")
    edits = [lambda: (doc / "filters.py").write_text("# 1"), lambda: (doc / "no_source.txt").write_text("1")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 0], counts.report


def test_an_edit_in_a_folder_named_temp_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    for folder in (doc / "00-main" / "temp", doc / "temp"):
        folder.mkdir()
        (folder / "b.md").write_text("1")
    edits = [
        lambda: (doc / "00-main" / "temp" / "b.md").write_text("2"),
        lambda: (doc / "temp" / "b.md").write_text("2"),
    ]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 1], counts.report


def test_an_edit_behind_a_link_in_the_source_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    shared, part = tmp_path / "shared", tmp_path / "part"
    for folder in (shared, part, tmp_path / "later"):
        folder.mkdir()
        (folder / "b.md").write_text("1")
    _link(doc / "00-main" / "b.md", shared / "b.md")
    _link(doc / "00-main" / "part", part)
    edits = [
        lambda: _edit_file(shared / "b.md", "2"),
        lambda: _replace_file(shared / "b.md", "3"),
        lambda: (part / "b.md").write_text("2"),
        lambda: (part / "new.md").write_text("1"),
        lambda: _link(doc / "00-main" / "later", tmp_path / "later"),
        lambda: (tmp_path / "later" / "b.md").write_text("2"),
    ]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1] * len(edits), counts.report


def test_an_edit_during_the_first_build_rebuilds(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    edited = []

    def during_the_build(*args):
        """Called when the servers start: the build has read the text, and nothing is watched yet."""
        if not edited:
            edited.append((doc / "00-main" / "a.md").write_text("# B\n"))
        return start(*args)

    start = dev._BundleServer.start
    monkeypatch.setattr(dev._BundleServer, "start", during_the_build)
    _rebuilds_after(doc, monkeypatch, caplog, lambda: None)
    assert edited and caplog.text.count("rebuilding...") == 1


def test_the_source_directory_can_change_while_the_preview_runs(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path, "report", "doc/report")
    other = tmp_path / "other"
    edits = [
        lambda: (doc / "paradoc.toml").write_text("[paradoc\n"),  # an error: the sources stay as they were
        lambda: (doc / "report" / "00-main" / "a.md").write_text("# B\n"),
        lambda: (doc / "paradoc.toml").write_text('[paradoc]\nsource_dir = "../other"\n'),
        lambda: other.mkdir(),
        lambda: (other / "a.md").write_text("# C\n"),
        lambda: (doc / "report" / "00-main" / "a.md").write_text("# D\n"),
    ]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 1, 1, 1, 1, 0], counts.report


def test_what_git_editors_and_installers_write_for_themselves_starts_no_rebuild(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    text = doc / "00-main"
    (doc / ".git").mkdir()
    (doc / ".git" / "index").write_text("1")
    environment = doc / ".pixi" / "envs" / "default"
    (environment / "conda-meta").mkdir(parents=True)
    names = [".a.md.swp", ".a.md.swo", "4913", "a.md~", "#a.md#", ".goutputstream-AB12", "a.md___jb_tmp___"]
    names += ["a.md.bak", "a.md.tmp", "~$a.docx", ".~lock.a.odt#"]

    def write_names():
        for name in names:
            (text / name).write_text("1")

    def write_index():
        (doc / ".git" / "index.lock").write_text("2")
        os.replace(doc / ".git" / "index.lock", doc / ".git" / "index")

    def install():
        (environment / "conda-meta" / "a.json").write_text("1")
        (environment / "a.txt").write_text("1")

    edits = [write_names, write_index, install, lambda: (text / "a.md").write_text("# B\n")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [0, 0, 0, 1], counts.report


def test_saving_by_a_new_file_and_a_rename_rebuilds_once(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    text = doc / "00-main" / "a.md"

    def slowly():
        other = text.with_name("a.md.tmp")
        other.write_text("# B")
        time.sleep(0.5)  # longer than edits are gathered
        os.replace(other, text)

    def with_a_backup():
        os.replace(text, text.with_name("a.md~"))
        text.write_text("# C\n")

    edits = [slowly, lambda: _replace_file(text, "# D\n"), with_a_backup]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 1, 1], counts.report


def test_the_help_says_that_only_the_web_page_is_built():
    from typer.testing import CliRunner

    from paradoc.tasks.cli import app

    result = CliRunner().invoke(app, ["dev", "--help"], env={"COLUMNS": "200", "TERM": "dumb"})
    assert "Builds only the web page it shows." in result.output and "--also" in result.output


def _writing_document(tmp_path: Path, folder: str, declared: bool) -> Path:
    """A task writes the time into <folder>/r.txt, and waits for a moment where a file `slow` is."""
    doc = tmp_path / "doc"
    (doc / "00-main").mkdir(parents=True)
    (doc / "00-main" / "a.md").write_text("# A\n\nThe text 0.\n")
    (doc / "tasks.py").write_text(
        "import time\nfrom pathlib import Path\nfrom paradoc.tasks import task\n\nHERE = Path(__file__).parent\n\n"
        f"@task{f'(outputs=[{folder!r} + chr(47) + {chr(39)}r.txt{chr(39)}])' if declared else ''}\n"
        "def write():\n"
        f"    out = HERE / {folder!r} / 'r.txt'\n    out.parent.mkdir(exist_ok=True)\n"
        "    out.write_text(str(time.time_ns()))\n"
        "    if (HERE.parent / 'slow').exists():\n"
        "        (HERE.parent / 'running').touch()\n        time.sleep(1)\n"
        "    return 1\n"
    )
    return doc


class _Loop:
    """The real loop with real builds."""

    def __init__(self, doc: Path, work: Path, caplog, **options) -> None:
        self.work, self.caplog = work, caplog
        self.ws_port = dev._free_port()
        ports = {"port": dev._free_port(), "ws_port": self.ws_port}
        options = {**ports, "work_dir": work, "debounce_ms": 100, **options}
        self.task = asyncio.create_task(dev.serve_and_watch(doc, **options))

    def builds(self) -> int:
        return self.caplog.text.count("rebuilding...")

    async def until(self, condition) -> None:
        end = time.monotonic() + 60
        while not condition():
            assert time.monotonic() < end and not self.task.done(), self.caplog.text
            await asyncio.sleep(0.02)

    async def rest(self) -> int:
        """Wait until no build has run for a while. Returns how many there were since the start."""
        await self.until(lambda: "serving http" in self.caplog.text)
        quiet, seen = time.monotonic(), None
        while time.monotonic() - quiet < 1.2:
            state = (self.builds(), self.caplog.text.count("reloading clients"))
            if state != seen or state[0] != state[1]:
                quiet, seen = time.monotonic(), state
                assert state[0] < 12, "the builds do not end"
            await asyncio.sleep(0.02)
        return self.builds()

    def shows(self, text: str) -> bool:
        pages = sorted(self.work.glob(".paradoc-preview/*/*/sections/0.json"))
        return text in pages[-1].read_text(encoding="utf-8")

    async def stop(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


# Undeclared: once more for the file, and with --no-cache, where the task writes in each build, twice.
@pytest.mark.parametrize("folder", ["results", "temp"])
@pytest.mark.parametrize(
    "declared, no_cache, at_start, for_an_edit",
    [(True, False, 0, 1), (True, True, 0, 1), (False, False, 1, 1), (False, True, 2, 3)],
    ids=["declared", "declared-no_cache", "undeclared", "undeclared-no_cache"],
)
def test_what_a_task_writes_starts_no_endless_rebuilds(
    tmp_path: Path, caplog, folder, declared, no_cache, at_start, for_an_edit
):
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    doc = _writing_document(tmp_path, folder, declared)
    caplog.set_level(logging.INFO)

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog, no_cache=no_cache)
        try:
            assert await loop.rest() == at_start
            (doc / "00-main" / "a.md").write_text("# A\n\nThe text 1.\n")
            await loop.until(lambda: loop.builds() > at_start)
            assert await loop.rest() == at_start + for_an_edit
            assert loop.shows("1.")
            before = loop.builds()
            (doc / folder / "r.txt").write_text("by hand")  # after a build: an edit, but of a declared file
            await asyncio.sleep(1)
            assert (await loop.rest() > before) is not declared
        finally:
            await loop.stop()

        warnings = [record.getMessage() for record in caplog.records if "not building again" in record.getMessage()]
        # Once for each time it stopped: at the start and after each of the two edits.
        assert len(warnings) == (3 if no_cache and not declared else 0)
        assert all("r.txt" in warning and "`outputs=`" in warning for warning in warnings)

        if not no_cache:  # started again with everything in the cache
            caplog.clear()
            loop = _Loop(doc, tmp_path / "work", caplog)
            try:
                first = await loop.rest()
                assert first == (0 if declared else at_start - 1)
            finally:
                await loop.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
def test_an_edit_during_a_build_is_shown_also_when_a_task_writes(tmp_path: Path, caplog, declared):
    """During the first build, during a later one, and during the last one before the loop stops for the file."""
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    doc = _writing_document(tmp_path, "results", declared)
    (tmp_path / "slow").touch()
    caplog.set_level(logging.INFO)
    text, running = doc / "00-main" / "a.md", tmp_path / "running"

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog, no_cache=True)

        async def edit_during_a_build(number):
            running.unlink(missing_ok=True)
            await loop.until(running.exists)
            text.write_text(f"# A\n\nThe text {number}.\n")

        try:
            await edit_during_a_build(1)
            await loop.rest()
            assert loop.shows("1.")
            text.write_text("# A\n\nThe text 2.\n")
            await edit_during_a_build(3)
            if not declared:
                await edit_during_a_build(4)
                await edit_during_a_build(5)
            await loop.rest()
            assert loop.shows("5." if not declared else "3.")
        finally:
            await loop.stop()

    asyncio.run(scenario())


def test_the_same_files_changed_during_builds_start_two_more(caplog):
    # Without a separator, so that the message has the same names on every system.
    written, edited = "written_by_a_task.txt", "edited_by_hand.txt"
    files = {Path(written): 1, Path(edited): 1}
    changes = dev._Changes(lambda: dict(files))

    def build(*names):
        changes.build_starts()
        for name in names:
            files[Path(name)] += 1
        return changes.build_ended(set(), ())

    assert not build() and not changes.need_a_build()
    assert build(written) and changes.need_a_build()
    assert build(written) and changes.need_a_build()
    assert build(written, edited) and changes.need_a_build()  # another file: it counts from the start
    assert build(written) and changes.need_a_build()
    assert build(written) and not changes.need_a_build()
    assert written in caplog.text and edited not in caplog.text
    assert not changes.need_a_build() and caplog.text.count("not building again") == 1
    files[Path(written)] += 1  # after the build
    assert changes.need_a_build()


def test_a_declared_output_that_holds_the_text_does_not_hide_edits(tmp_path: Path):
    outputs = [tmp_path, tmp_path / "00-main", tmp_path / "00-main" / "made", tmp_path / "results"]
    assert dev._output_places(outputs, tmp_path, tmp_path) == {p.resolve() for p in outputs[2:]}


LISTED_TASKS = "from paradoc.tasks import task\n\n\n@task\ndef number():\n    return 1\n"
LISTED_FILTERS = """from paradoc.filters import Filter, attr


class Word(Filter):
    @attr
    def shown(self):
        return "{}"


word = Word(name="word")
"""


def _listing_document(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """The document, and the folder of the package its settings list the modules of."""
    doc, package = tmp_path / "doc", tmp_path / "lib" / "listed_in_dev"
    (doc / "00-main").mkdir(parents=True)
    package.mkdir(parents=True)
    (doc / "00-main" / "a.md").write_text("# A\n\nIt is ${ word.shown }.\n")
    (doc / "paradoc.toml").write_text(
        '[tasks]\nmodules = ["listed_in_dev.numbers"]\n[filters]\nmodules = ["listed_in_dev.words"]\n'
    )
    (package / "__init__.py").write_text("")
    (package / "numbers.py").write_text(LISTED_TASKS)
    (package / "words.py").write_text(LISTED_FILTERS.format("text-0"))
    monkeypatch.syspath_prepend(str(package.parent))
    return doc, package


async def _problem(loop: _Loop, text: str, failed: bool = True) -> None:
    """Wait until an open page is told of a problem with this text, in a build that failed or that it shows."""
    import websocket

    def told() -> dict:
        connection = websocket.create_connection(f"ws://127.0.0.1:{loop.ws_port}", timeout=5)
        try:
            return json.loads(connection.recv())
        finally:
            connection.close()

    await loop.until(lambda: "serving http" in loop.caplog.text)
    end = time.monotonic() + 30
    while True:
        await asyncio.sleep(0.1)
        status = await asyncio.to_thread(told)
        if status["failed"] is failed and text in status["problem"]:
            return
        assert time.monotonic() < end, status


def test_a_missing_label_is_told_in_the_page_that_shows_the_document(doc: Path, tmp_path: Path, caplog):
    pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    (doc / "report" / "00-main" / "main.md").write_text("# Title\n\nThe text.\n\nSee @fig:nope.\n")
    caplog.set_level(logging.INFO)

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog)
        try:
            await _problem(loop, "reference 'fig:nope': in 00-main/main.md, line 5", failed=False)
            assert loop.shows("¿fig:nope?")
        finally:
            await loop.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["numbers.py", "words.py"])
def test_an_edit_of_a_listed_module_rebuilds(tmp_path: Path, monkeypatch, caplog, name):
    pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    doc, package = _listing_document(tmp_path, monkeypatch)
    good = (package / name).read_text()
    caplog.set_level(logging.INFO)

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog)
        try:
            assert await loop.rest() == 0 and loop.shows("text-0")
            (package / name).write_text(good.replace("text-0", "text-1").replace("return 1", "return 2"))
            await loop.until(lambda: loop.builds() == 1)
            assert await loop.rest() == 1 and loop.shows("text-1" if name == "words.py" else "text-0")
            (package / name).write_text("def broken(:\n")
            await _problem(loop, "SyntaxError")
            (package / name).write_text(good.replace("text-0", "text-2"))
            await loop.until(lambda: caplog.text.count("reloading clients") == 2)
            assert loop.shows("text-2" if name == "words.py" else "text-0")
        finally:
            await loop.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["numbers.py", "words.py", "package", "import"])
def test_a_missing_module_can_be_made_while_the_preview_runs(tmp_path: Path, monkeypatch, caplog, missing):
    """At the start; the listed one, the package it is in, or one that a listed one imports."""
    pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    doc, package = _listing_document(tmp_path, monkeypatch)
    away = tmp_path / "away"
    gone, name = {
        "package": (package, "listed_in_dev"),
        "import": (package.parent / "imported_in_dev.py", "imported_in_dev"),
    }.get(missing, (package / missing, f"listed_in_dev.{missing[:-3]}"))
    if missing == "import":
        gone.write_text("")
        (package / "numbers.py").write_text("import imported_in_dev\n" + LISTED_TASKS)
    os.replace(gone, away)
    caplog.set_level(logging.INFO)

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog)
        try:
            await _problem(loop, f"No module named '{name}'")
            os.replace(away, gone)
            await loop.until(lambda: "reloading clients" in caplog.text)
            assert loop.shows("text-0")
        finally:
            await loop.stop()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for pixi is a shell script")
def test_a_task_that_runs_in_an_env_works_and_its_outputs_start_no_rebuild(tmp_path: Path, monkeypatch, caplog):
    """In a second process; only `pixi` is replaced, by a program that runs the rest of the command."""
    pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    doc = _writing_document(tmp_path, "results", declared=True)
    tasks = (doc / "tasks.py").read_text().replace("@task(", '@task(env="other", ')
    tasks = tasks.replace("str(time.time_ns())", "str(time.time_ns()) + os.environ['IN_ENV']")
    (doc / "tasks.py").write_text("import os\n" + tasks)
    (doc / "pixi.toml").write_text("")
    (doc / "paradoc.toml").write_text('[paradoc]\npixi_toml = "pixi.toml"\n[paradoc.envs]\nother = "other"\n')
    program = tmp_path / "bin" / "pixi"
    program.parent.mkdir()
    # pixi run --manifest-path <toml> -e <env> python -m ...
    program.write_text(f'#!/bin/sh\nshift 6\nexport IN_ENV=yes\nexec "{sys.executable}" "$@"\n')
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(program.parent), prepend=os.pathsep)
    monkeypatch.setenv("PYTHONPATH", str(Path(paradoc.__file__).parents[1]))
    caplog.set_level(logging.INFO)

    async def scenario():
        loop = _Loop(doc, tmp_path / "work", caplog, no_cache=True)
        try:
            assert await loop.rest() == 0 and loop.shows("0.")
            first = (doc / "results" / "r.txt").read_text()
            assert first.endswith("yes")
            (doc / "00-main" / "a.md").write_text("# A\n\nThe text 1.\n")
            await loop.until(lambda: loop.builds() == 1)
            assert await loop.rest() == 1 and loop.shows("1.")
            assert (doc / "results" / "r.txt").read_text() != first
            (doc / "tasks.py").write_text((doc / "tasks.py").read_text().replace("return 1", "raise ValueError('no')"))
            await _problem(loop, "ValueError: no")
        finally:
            await loop.stop()

    asyncio.run(scenario())


def test_the_two_servers_never_get_one_port(tmp_path: Path, monkeypatch):
    first, second = dev._free_port(), dev._free_port()
    (tmp_path / dev._LAST_PORTS).write_text(f"[{first}, {second}]")
    port, ws_port = dev._choose_ports(tmp_path, "localhost", second, second)
    assert port == second and ws_port not in (0, second)

    listen, given = dev._listen, []

    def give_the_taken_one_first(address, port):
        given.append(port)
        return listen(address, second if given == [0] else port)

    monkeypatch.setattr(dev, "_listen", give_the_taken_one_first)
    assert dev._free_port(taken=second) != second and given.count(0) == 2


def _make(doc: Path) -> None:
    (doc / "sub" / "report").mkdir(parents=True)
    (doc / "sub" / "report" / "a.md").write_text("# A\n")


def _source_made_removed_and_made_again(tmp_path: Path) -> tuple[Path, list]:
    doc = _document(tmp_path, "sub/report")
    report = doc / "sub" / "report"

    return doc, [
        (doc / "sub").mkdir,
        report.mkdir,
        lambda: (report / "a.md").write_text("# A\n"),
        lambda: shutil.rmtree(doc / "sub"),
        lambda: _make(doc),
        lambda: (report / "a.md").write_text("# B\n"),
    ]


def test_a_source_directory_whose_parent_is_missing_is_seen_when_it_is_made(tmp_path: Path, monkeypatch, caplog):
    doc, edits = _source_made_removed_and_made_again(tmp_path)
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts[:3] == [1, 1, 1] and min(counts) > 0, counts.report
    assert "are not seen" not in caplog.text


@pytest.mark.parametrize("side", ["watcher", "loop"])
def test_a_deleted_folder_that_refuses_every_look_does_not_end_the_watching(tmp_path: Path, monkeypatch, caplog, side):
    """On Windows a deleted folder that is still open somewhere stays for a moment, and a look at it is refused.
    Path.is_dir() and the like raise that up to Python 3.13; they all ask Path.stat()."""
    doc, edits = _source_made_removed_and_made_again(tmp_path)
    deleted, remove, make_again = doc / "sub", edits[3], edits[4]
    refusing = threading.Event()
    stat = Path.stat

    def refused(self, **options):
        on_the_loop = threading.current_thread() is threading.main_thread()
        if refusing.is_set() and on_the_loop == (side == "loop") and (self == deleted or deleted in self.parents):
            raise PermissionError(errno.EACCES, "Access is denied", str(self))
        return stat(self, **options)

    def remove_and_refuse():
        refusing.set()
        remove()

    def allow_and_make_again():
        refusing.clear()
        make_again()

    edits[3:5] = [remove_and_refuse, allow_and_make_again]
    monkeypatch.setattr(Path, "stat", refused)
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts[:3] == [1, 1, 1] and min(counts) > 0, counts.report
    assert "are not seen" not in caplog.text and "could not tell" not in caplog.text


def test_an_error_while_handling_an_event_does_not_end_the_watching(tmp_path: Path, monkeypatch, caplog):
    doc = _document(tmp_path)
    text, is_ignored = doc / "00-main" / "a.md", dev._is_ignored

    def fail_on_the_watcher(*args):
        if threading.current_thread() is threading.main_thread():
            return is_ignored(*args)
        raise ValueError("no answer")

    monkeypatch.setattr(dev, "_is_ignored", fail_on_the_watcher)
    edits = [lambda: text.write_text("# B\n"), lambda: text.write_text("# CC\n")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert min(counts) > 0, counts.report
    assert caplog.text.count("no answer") == 1


def test_a_watch_that_ends_by_itself_is_replaced(tmp_path: Path, monkeypatch, caplog):
    doc, observers = _document(tmp_path), []
    text = doc / "00-main" / "a.md"

    def end_the_watches_and_edit():
        for emitter in observers[0].emitters.copy():
            emitter.stop()
            emitter.join(5)
        text.write_text("# B\n")

    edits = [end_the_watches_and_edit, lambda: text.write_text("# CC\n")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits, observers=observers)
    assert counts == [1, 1], counts.report


def test_a_folder_made_again_is_watched_again(tmp_path: Path, monkeypatch, caplog):
    doc, edits = _source_made_removed_and_made_again(tmp_path)
    remove, make_all, edit = edits[3:]
    make_all()
    # The folder above the source is watched only while there is no source.
    edits = [lambda: shutil.rmtree(doc / "sub" / "report"), lambda: _make(doc), remove, make_all]
    edits += [lambda: shutil.rmtree(doc / "sub" / "report"), lambda: _make(doc), edit]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert min(counts) > 0, counts.report


def test_an_empty_source_directory_that_is_made_again_is_watched_again(tmp_path: Path, monkeypatch, caplog):
    doc, edits = _source_made_removed_and_made_again(tmp_path)
    (doc / "sub" / "report").mkdir(parents=True)
    counts = _rebuilds_after(doc, monkeypatch, caplog, edits[3], edits[4], edits[5])
    assert counts[0] == 0 and min(counts[1:]) > 0, counts.report


@pytest.mark.parametrize("edited", [False, True])
def test_the_loop_ends_at_once_and_leaves_no_task(edited):
    async def scenario():
        pending = asyncio.Event()
        args = (pending, None, None, None, None, lambda: None)
        loop = asyncio.create_task(dev._rebuild_loop(*args, debounce_ms=100, last_event_at_ref=lambda: 0.0))
        await asyncio.sleep(0.05)
        if edited:
            pending.set()
            await asyncio.sleep(0)
        loop.cancel()
        await asyncio.wait({loop}, timeout=5)
        assert loop.cancelled()
        await asyncio.sleep(0)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_a_folder_that_cannot_be_watched_is_named_once(tmp_path: Path, monkeypatch, caplog):
    observers = pytest.importorskip("watchdog.observers")
    doc = _document(tmp_path)
    schedule = observers.Observer.schedule

    def fail(self, handler, path, *, recursive=False, **options):
        if recursive:
            raise OSError("too many watches")
        return schedule(self, handler, path, recursive=recursive, **options)

    monkeypatch.setattr(observers.Observer, "schedule", fail)
    edits = [lambda: (doc / "tasks.py").write_text("# 1"), lambda: (doc / "tasks.py").write_text("# 22")]
    counts = _rebuilds_after(doc, monkeypatch, caplog, *edits)
    assert counts == [1, 1], counts.report
    assert caplog.text.count("are not seen: too many watches") == 1


def test_the_commands_load_without_pandas():
    code = "import sys, paradoc.cli_app; sys.exit('pandas' in sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(Path(paradoc.__file__).parents[1])}
    assert subprocess.run([sys.executable, "-c", code], env=env).returncode == 0


def test_an_unknown_format_is_refused(tmp_path: Path):
    from typer.testing import CliRunner

    from paradoc.tasks.cli import app

    result = CliRunner().invoke(app, ["dev", str(tmp_path), "--also", "docy"], env={"COLUMNS": "200", "TERM": "dumb"})
    assert result.exit_code == 2 and "'docy' is not one of docx, pdf, odt, html" in result.output
