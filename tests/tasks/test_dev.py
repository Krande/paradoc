"""Tests for `paradoc dev` helpers.

The pure helpers (`_inject_reload_script`, `_is_ignored`,
`_resolve_bundle_dir`, `_watch_paths`), and the loop itself on a small
document: real builds in child processes, real file events.
"""

from __future__ import annotations

import asyncio
import http.client
import logging
import os
import signal
import socket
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
        return tmp_path / "work", set(imported)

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

    async def build(doc_root, **kwargs):
        return bundle, set()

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


def _page(address: str, port: int, **headers) -> tuple[int, str]:
    connection = http.client.HTTPConnection(address, port, timeout=5)
    connection.request("GET", "/", headers=headers)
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
            websocket.create_connection(_url(address, ws_port), timeout=5).close()
        for address in set(addresses) - {"127.0.0.1", "::1"}:
            for closed in (port, ws_port):
                with pytest.raises(OSError):
                    socket.create_connection((address, closed), timeout=2).close()
        # A name that somebody else pointed at this computer.
        assert _page("127.0.0.1", port, Host="rebound.example.com")[0] == 403
        with pytest.raises(websocket.WebSocketBadStatusException):
            websocket.create_connection(_url("127.0.0.1", ws_port), timeout=5, host="rebound.example.com")

    with caplog.at_level(logging.INFO):
        asyncio.run(_served(tmp_path, monkeypatch, caplog, check))
    assert "serving http://localhost:" in caplog.text


def test_host_option_opens_the_page_to_the_network(tmp_path: Path, monkeypatch, caplog):
    websocket = pytest.importorskip("websocket")
    pytest.importorskip("watchdog")
    addresses = [address for address in _addresses_of_this_machine() if ":" not in address]
    monkeypatch.setenv("no_proxy", ",".join(addresses))

    def check(port, ws_port):
        for address in addresses:
            assert _page(address, port, Host="any-name")[0] == 200
            websocket.create_connection(_url(address, ws_port), timeout=5, origin="http://any-name").close()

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
