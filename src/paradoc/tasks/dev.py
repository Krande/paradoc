"""`paradoc dev <doc_id>` — build + serve + watch + live-reload.

The local-development loop:

1. Run `build_document(doc_root)` in a child process. Whatever
   paradoc.toml says about outputs and their target, it exports the web
   page with its reader into a folder of this build's own,
   `<work_dir>/.paradoc-preview/<port>/<number>`. The other outputs are
   built only when they are asked for (`also`).
2. Spin up a plain `http.server` over the folder of the last complete
   build so the browser can fetch index.html + JSON + GLBs. It listens
   on this computer only, unless another host is asked for.
3. Spin up a `websockets` server on a sibling port that the injected
   reload script connects to. It tells the number of the build shown,
   on connecting and after each build.
4. Add a tiny `<script>` to `index.html` as it is sent, which opens the
   WS and reloads the page when another build than its own is shown.
   It goes back to the heading the reader was at. The file stays as
   built.
5. Use `watchdog` to observe source-side files (tasks.py, filters.py,
   paradoc.toml, everything in the source directory that the build does
   not write itself, what links in it lead to, and the modules the
   first two import). What a task declares as its outputs is no source.
   On change, rebuild and broadcast a reload message.

Every build has a process of its own: a module stays loaded in the
process that imported it, so an edited helper would keep running its
old code. The child's log records are handled here, as if the build ran
in this process.

Rebuilds use paradoc.tasks' on-disk cache, so unchanged cells don't
re-execute. A pure markdown edit reruns the compile step without
touching the task DAG at all.

Failures during a build are logged, and the page shows the message over
the text of the last good build until the next one — you don't get a
half-broken page from a transient typo. The page also lists what a build
lost of the content. A failed first build has no text to show, only the
message; the loop goes on all the same.

Dependencies:
- `watchdog` for filesystem events
- `websockets` for the reload channel
- `http.server` (stdlib) for the static server
"""

from __future__ import annotations

import asyncio
import errno
import functools
import io
import json
import logging
import logging.handlers
import multiprocessing
import os
import re
import shutil
import socket
import socketserver
import sys
import sysconfig
import threading
import time
import traceback
from pathlib import Path
from stat import S_ISDIR
from typing import Callable, Iterable, NamedTuple, Optional

from paradoc.exceptions import BuildFailed
from paradoc.frontend.local_access import LocalRequestHandler, host_allowed, own_page
from paradoc.own_output import OwnOutput, default_work_dir

from .config import TaskConfig, load_task_config
from .executors import _own_search_path
from .orchestrator import build_document, generated_dirs

logger = logging.getLogger(__name__)


_RELOAD_SCRIPT_TEMPLATE = """
<!-- paradoc dev: auto-reload on rebuild -->
<script>
(function() {
  const build = %BUILD%;
  let attempts = 0;
  let offline = false;
  let status = {};

  // Where the reader is: the headings above, the nearest first, and how far each is from the top. Noted
  // before a reload, and null again once the new page is there or the reader has moved.
  const KEY = 'paradoc-dev-place';
  let place = JSON.parse(sessionStorage.getItem(KEY));
  sessionStorage.removeItem(KEY);
  const config = window.__PARADOC_CONFIG__ = window.__PARADOC_CONFIG__ || {};
  if (place) config.zoom = place.zoom;
  let outline = new Set();
  function scroller() { return document.querySelector('[data-search-root]'); }
  function headings(root) {
    return Array.from(root.querySelectorAll('h1,h2,h3,h4,h5,h6')).filter(function(h) { return outline.has(h.id); });
  }
  function distance(root, heading) {
    return heading.getBoundingClientRect().top - root.getBoundingClientRect().top;
  }
  function reload() {
    const root = scroller();
    if (root && !place) {
      const all = headings(root).map(function(h) { return [h.id, distance(root, h)]; });
      const above = all.filter(function(h) { return h[1] < root.clientHeight / 3; });
      place = { headings: above.length ? above.reverse() : all.slice(0, 1), left: root.scrollLeft, zoom: config.zoom };
    }
    if (place) sessionStorage.setItem(KEY, JSON.stringify(place));
    location.reload();
  }
  async function goBack() {
    try {
      const manifest = await (await fetch('manifest.json', { cache: 'no-store' })).json();
      outline = new Set(manifest.sections.map(function(s) { return s.id; }));
    } catch (_) {}  // there is no page yet
    const found = place ? place.headings.findIndex(function(h) { return outline.has(h[0]); }) : -1;
    if (found < 0) { place = null; return; }
    const id = place.headings[found][0];
    const wanted = found ? 16 : place.headings[0][1];  // the noted one is gone: start at the one before it
    for (const taken of ['wheel', 'touchstart', 'pointerdown', 'keydown']) {
      window.addEventListener(taken, function() { place = null; }, { capture: true, once: true, passive: true });
    }
    // Chapters are drawn one by one and images arrive later: aim again until nothing has moved for a while.
    // Counted in frames, as a page in the background draws none.
    let frames = 0, still = 0;
    (function aim() {
      if (!place) return;
      const root = scroller();
      const heading = root && headings(root).find(function(h) { return h.id === id; });
      if (heading) {
        const top = root.scrollTop, off = distance(root, heading) - wanted;
        if (Math.abs(off) > 1) root.scrollTop = top + off;
        root.scrollLeft = place.left;
        still = root.scrollTop === top ? still + 1 : 0;
      } else {
        window.dispatchEvent(new CustomEvent('paradoc:reveal', { detail: { id: id } }));
      }
      if (still > 150 || ++frames > 3600) place = null;
      requestAnimationFrame(aim);
    })();
  }

  function draw() {
    if (!document.body) return;  // DOMContentLoaded draws it
    let box = document.getElementById('paradoc-dev');
    if (!box) {
      box = document.createElement('div');
      box.id = 'paradoc-dev';
      box.style.cssText = 'position:fixed;left:0;bottom:0;z-index:2147483647;max-width:calc(100% - 12rem);' +
        'font:13px sans-serif;color:#fff';
      box.innerHTML = '<details open style="padding:4px 8px;background:#a11"><summary style="cursor:pointer">' +
        '</summary><pre style="margin:4px 0;max-height:30vh;overflow:auto;white-space:pre-wrap"></pre></details>' +
        '<div style="padding:2px 8px;background:#8a4b00">No connection to the preview: this text may be old.</div>';
      document.body.appendChild(box);
    }
    const [details, line] = box.children;
    const [title, message] = details.children;
    details.hidden = !status.problem;
    title.textContent = !status.failed ? 'Parts of the document are missing.' :
      build ? 'The last build failed. This is the text of an earlier one.' : 'The build failed.';
    message.textContent = status.problem || '';
    line.hidden = !offline;
  }
  function connect() {
    const ws = new WebSocket('ws://' + window.location.hostname + ':%WS_PORT%');
    ws.onmessage = function(ev) {
      status = JSON.parse(ev.data);
      // 0: no build has succeeded yet. What this page shows is better than nothing.
      if (status.build && status.build !== build) reload();
      else draw();
    };
    ws.onclose = function() {
      attempts++;
      offline = attempts > 1;
      draw();
      // Backoff cap at ~5s; reconnect aggressively so a fresh build
      // brings the page back automatically.
      setTimeout(connect, Math.min(5000, 250 * attempts));
    };
    ws.onerror = function() { ws.close(); };
    ws.onopen = function() { attempts = 0; offline = false; draw(); };
  }
  document.addEventListener('DOMContentLoaded', draw);
  goBack();
  connect();
})();
</script>
""".strip()

#: In the work directory: a folder for each port with the web page of each build, and _LAST_PORTS.
_PREVIEW_DIR = ".paradoc-preview"
#: The ports of the preview started last.
_LAST_PORTS = "ports.json"


def _with_reload_script(html: bytes, ws_port: int, build: int = 0) -> bytes:
    """The page with the reload script as the first thing in its head.

    Not before `</body>` or `</head>`: the reader's own script comes before those and has both in its strings.
    Nothing but the doctype comes before the first `<head>`."""
    script = _RELOAD_SCRIPT_TEMPLATE.replace("%WS_PORT%", str(ws_port)).replace("%BUILD%", str(build)).encode()
    head = re.search(rb"<head(\s[^>]*)?>", html, re.IGNORECASE)
    start = head.end() if head else 0
    return html[:start] + script + html[start:]


def _addresses(host: str) -> list[str]:
    """The addresses to listen on for `host`.

    "localhost" is both 127.0.0.1 and ::1 where the computer has it: a browser may try either first, and
    one that nobody listens on can cost seconds, or lead to another program's server."""
    if host == "localhost":
        found = ["127.0.0.1", "::1"]
    else:
        infos = socket.getaddrinfo(host or None, None, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
        found = list(dict.fromkeys(info[4][0] for info in infos))
    return [address for address in found if ":" not in address or _has_ipv6()]


def _has_ipv6() -> bool:
    try:
        _listen("::1", 0).close()
        return True
    except OSError:
        return False


def _listen(address: str, port: int) -> socket.socket:
    """A socket bound to the address."""
    sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sock.family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if sys.platform != "win32":  # there it would share the port with a running server
            # Without it, the closed connections of a server that has ended keep its port for a minute.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((address, port))
    except OSError:
        sock.close()
        raise
    return sock


def _answers(address: str, port: int) -> bool:
    """Whether a server listens there. macOS lets another one have the port of one that listens on all addresses."""
    address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(address, address)
    try:
        socket.create_connection((address, port), timeout=0.3).close()
        return True
    except OSError:
        return False


def _free_port(
    preferred: Optional[int] = None, host: str = "localhost", last: Optional[int] = None, taken: Optional[int] = None
) -> int:
    """Return `preferred` if it is free on every address of `host`, or else `last` if that is, or else an
    OS-assigned port that is. Never `taken`, which another server is about to get."""
    addresses = _addresses(host)
    for attempt in [port for port in (preferred, last) if port] + [0] * 20:
        port = attempt
        socks = []
        try:
            for address in addresses:
                if attempt and _answers(address, port):
                    raise OSError(errno.EADDRINUSE, f"port {port} is in use")
                socks.append(_listen(address, port))
                port = socks[0].getsockname()[1]
                if port == taken:
                    raise OSError(errno.EADDRINUSE, f"port {port} is taken")
            return port
        except OSError as exc:
            error = exc
        finally:
            for sock in socks:
                sock.close()
    raise error


class _Previews:
    """The folders the builds write, each a new one, and which of them is shown: the last complete one."""

    def __init__(self, port: int, ws_port: int) -> None:
        self.port = port
        self.ws_port = ws_port
        #: The folder and the number of the build. Replaced as one: the servers read it in other threads.
        self.shown: tuple[Optional[Path], int] = (None, 0)
        self._made: list[Path] = []
        self._failed = False
        self._problem = ""

    def new_folder(self, preview_dir: Path) -> Path:
        """Where the next build writes. Removes the builds that are no longer shown.

        Not at the moment another one is shown, as requests may still be reading the one before."""
        for folder in self._made:
            if folder != self.shown[0]:
                shutil.rmtree(folder, ignore_errors=True)
        self._made = [folder for folder in self._made if os.path.exists(folder)]
        folder = preview_dir / str(self.port)
        if all(folder != made.parent for made in self._made):
            shutil.rmtree(folder, ignore_errors=True)  # of a preview that was killed: this one has its port
        # A time, so that a page of an earlier preview on this port does not have the number too.
        number = max(int(time.time() * 1000), self.shown[1] + 1)
        self._made.append(folder / str(number))
        return self._made[-1]

    def show(self, folder: Path, problem: str = "") -> None:
        """Show a complete build; `problem` lists what it lost of the content."""
        self.shown = (folder, max(int(time.time() * 1000), self.shown[1] + 1))
        self._failed, self._problem = False, problem

    def fail(self, problem: str) -> None:
        """Keep what is shown, and say why it is not the newest."""
        self._failed, self._problem = True, problem

    def status(self) -> str:
        """What a page is told on connecting and after each build."""
        return json.dumps({"build": self.shown[1], "failed": self._failed, "problem": self._problem})

    def remove(self) -> None:
        for folder in {made.parent for made in self._made}:
            shutil.rmtree(folder, ignore_errors=True)


def _last_ports(preview_dir: Path) -> tuple[Optional[int], Optional[int]]:
    """The HTTP and the WebSocket port of the preview started last; None where that is not known."""
    try:
        port, ws_port = json.loads((preview_dir / _LAST_PORTS).read_text(encoding="utf-8"))
        return int(port), int(ws_port)
    except (OSError, ValueError, TypeError):
        return None, None


def _choose_ports(preview_dir: Path, host: str, port: int, ws_port: int) -> tuple[int, int]:
    """The asked ones if they are free, or else those of the last preview, which open pages still ask."""
    last = _last_ports(preview_dir)
    chosen = _free_port(port, host, last[0])
    ports = chosen, _free_port(ws_port, host, last[1], taken=chosen)
    if port and chosen != port:
        logger.warning(f"port {port} is in use, the preview gets port {chosen}")
    if last[0] and ports != last and not _answers(_addresses(host)[0], last[0]):
        logger.warning(
            f"the last preview had the ports {last[0]} and {last[1]}, this one has {ports[0]} and {ports[1]}: "
            "a page that is still open from it does not follow this one"
        )
        if chosen != last[0]:
            shutil.rmtree(preview_dir / str(last[0]), ignore_errors=True)
    preview_dir.mkdir(parents=True, exist_ok=True)
    (preview_dir / _LAST_PORTS).write_text(json.dumps(ports), encoding="utf-8")
    return ports


#: Until a build has succeeded. The reload script adds why.
_NO_PAGE = b"<!doctype html><html><head><title>paradoc dev</title></head><body>There is no page yet.</body></html>"


class _BundleServer(threading.Thread):
    """`http.server` running in a background thread over the folder shown, on one address."""

    def __init__(self, previews: _Previews, address: str = "127.0.0.1") -> None:
        super().__init__(daemon=True, name=f"paradoc-dev-http-{address}")
        port = previews.port

        class _Handler(LocalRequestHandler):
            def __init__(self, *args, **kwargs):
                self.folder, self.build = previews.shown
                super().__init__(*args, directory=str(self.folder), **kwargs)

            def send_head(self):
                index = Path(self.directory) / "index.html"
                is_index = Path(self.translate_path(self.path)) in (index, index.parent)
                if self.folder is None:
                    if not is_index:
                        return self.send_error(404)
                    html = _NO_PAGE
                elif is_index and index.is_file():
                    html = index.read_bytes()
                else:
                    return super().send_head()
                page = _with_reload_script(html, previews.ws_port, self.build)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                return io.BytesIO(page)

            def end_headers(self):
                # The next build has the same names, and can have a file with the same time in seconds.
                self.send_header("Cache-Control", "no-store")
                super().end_headers()

            def log_message(self, fmt, *args):
                logger.debug("http: " + fmt % args)

        # Bound here, not in the thread, so that a port taken meanwhile ends the command with the reason.
        self._httpd = socketserver.ThreadingTCPServer((address, port), _Handler, bind_and_activate=False)
        self._httpd.daemon_threads = True
        self._httpd.socket.close()
        self._httpd.socket = _listen(address, port)
        self._httpd.server_address = self._httpd.socket.getsockname()
        self._httpd.server_activate()

    def run(self) -> None:
        self._httpd.serve_forever()

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _ReloadBus:
    """Async fan-out for reload events to every connected WS client. A new one gets `status()` at once."""

    def __init__(self, status: Callable[[], str]) -> None:
        self._status = status
        self._clients: set = set()
        self._lock = asyncio.Lock()

    async def register(self, ws) -> None:
        async with self._lock:
            self._clients.add(ws)
        await ws.send(self._status())

    async def unregister(self, ws) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def broadcast(self, message: str) -> None:
        async with self._lock:
            stale = []
            for ws in self._clients:
                try:
                    await ws.send(message)
                except Exception:
                    stale.append(ws)
            for ws in stale:
                self._clients.discard(ws)


def _refuse_foreigners(listens_on: str):
    """Any web page may open a WebSocket to this computer, and would be told what is wrong in the document."""

    def check(ws, request):
        origins = request.headers.get_all("Origin")
        if not all(own_page(origin, request.headers.get("Host"), listens_on) for origin in origins):
            return ws.respond(403, "Not a page of this server\n")
        if any(not host_allowed(host, listens_on) for host in request.headers.get_all("Host")):
            return ws.respond(403, "Not a name of this computer\n")
        return None

    return check


async def _ws_handler(ws, bus: _ReloadBus) -> None:
    try:
        await bus.register(ws)
        # Keep the connection open; we don't expect inbound traffic.
        async for _ in ws:
            pass
    finally:
        await bus.unregister(ws)


class _Sources(NamedTuple):
    folders: set[Path]
    """To watch with everything in them: the source directory, and those that links in it lead to."""
    links: set[Path]
    """Files in them that are links. A watcher tells nothing of what is behind a link."""
    entries: set[Path]
    """Every file in them, and the links to folders."""


# From here on, files and folders are looked at with os.path: on Windows one that is just being deleted, but still
# open somewhere (the watcher has folders open), refuses every look. Path.is_dir() and the like raise that up to
# Python 3.13; os.path takes it as not there.
def _sources(source_dir: Path, own_output: OwnOutput) -> _Sources:
    found = _Sources(set(), set(), set())
    waiting = [source_dir.resolve()]
    while waiting:
        top = waiting.pop()
        if not os.path.isdir(top) or any(folder == top or folder in top.parents for folder in found.folders):
            continue
        found.folders.add(top)
        for folder, names, files in os.walk(top):
            if Path(folder) != top and ("conda-meta" in names or "pyvenv.cfg" in files):
                names.clear()  # an installed environment, of tens of thousands of files
                continue
            names[:] = [name for name in names if not _is_ignored(Path(folder, name), top, own_output)]
            paths = {Path(folder, name) for name in own_output.not_written(folder, files) if not _is_of_editor(name)}
            found.entries.update(paths)
            # Folders with a dot hold environments and caches, with thousands of links.
            if any(part.startswith(".") for part in Path(folder).relative_to(top).parts):
                continue
            found.links.update(filter(os.path.islink, paths))
            linked = {path for path in (Path(folder, name) for name in names) if os.path.islink(path)}
            found.entries.update(linked)
            waiting += [path.resolve() for path in linked if not path.name.startswith(".")]
    return found


class _Changes:
    """Tells the edits that need another build from what the tasks of the build before wrote.

    It compares the files before and after a build, and when something has changed since. The events of the
    watcher only say when to look: they come up to half a second late, so not whether the build had ended."""

    #: Builds in a row for nothing but the same files that changed during the build before.
    LIMIT = 2

    def __init__(self, look: Callable[[], dict[Path, object]]) -> None:
        self._look = look
        self._outputs: set[Path] = set()
        self._before: dict[Path, object] = {}
        self._after: dict[Path, object] = {}
        self._during: set[Path] = set()
        self._again: set[Path] = set()
        self._builds = 0

    def build_starts(self) -> None:
        self._before = self._look()

    def build_ended(self, outputs: set[Path], old: Iterable[Path]) -> bool:
        """Whether a source has changed since the build began. `old`: files known since, but older than that."""
        self._outputs = outputs
        self._after = self._look()
        self._before.update((path, self._after.get(path)) for path in old)
        self._during = self._between(self._before, self._after)
        return bool(self._during)

    def need_a_build(self) -> bool:
        if self._between(self._after, self._look()):
            self._again, self._builds = set(), 0
            return True
        if not self._during:
            return False
        if not self._during <= self._again:
            self._builds = 0
        self._again |= self._during
        if self._builds < self.LIMIT:
            self._builds += 1
            return True
        logger.warning(
            f"not building again for {', '.join(map(str, sorted(self._during)))}: changed during each of the last "
            "builds. Files that a task writes belong in its `outputs=`, then they start no build. An edit of your own "
            "is shown after the next change"
        )
        self._during = set()
        return False

    def _between(self, one: dict[Path, object], other: dict[Path, object]) -> set[Path]:
        changed = {path for path in one.keys() | other.keys() if one.get(path) != other.get(path)}
        return {path for path in changed if not self._is_output(path)}

    def _is_output(self, path: Path) -> bool:
        return any(place in self._outputs or not self._outputs.isdisjoint(place.parents) for place in _places(path))


def _state(path: Path) -> Optional[tuple]:
    """Changes with the file, also when another one takes its place. None when there is none."""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino,) if S_ISDIR(stat.st_mode) else (stat.st_ino, stat.st_mtime_ns, stat.st_size)


class BuildProcessError(RuntimeError):
    """A build in a child process failed. Not raised any more: the page shows the error, and the loop goes on."""


class _Built(NamedTuple):
    folder: Optional[Path]
    """None when the build failed."""
    files: set[Path]
    """What it imported, and where a module it did not find would be."""
    problem: str
    """Why it failed, or what it lost of the content."""
    outputs: set[Path] = frozenset()
    """What its tasks declare with `outputs`, as far as the build got."""


class _ToParent(logging.handlers.QueueHandler):
    """Sends log records over the pipe, their traceback already formatted, and at the end the result."""

    def enqueue(self, record: logging.LogRecord) -> None:
        if self.queue is not None:
            self.queue.send(("log", record))

    def finish(self, result: _Built) -> None:
        with self.lock:  # other threads may still log
            self.queue.send(("done", result))
            self.queue = None


def _build_child(connection, log_level: int, doc_root: Path, build_kwargs: dict) -> None:
    """Build the document; send log records, then what came of it."""
    sys.dont_write_bytecode = True  # a .pyc counts as current for an edit of the same size in the same second
    to_parent = _ToParent(connection)
    logging.getLogger().handlers[:] = [to_parent]
    logging.getLogger().setLevel(log_level)
    bundle_dir = None
    files = set()
    missing = set()
    problem = ""
    has_reader = True
    runners = []
    try:
        try:
            build_document(doc_root, runner_hooks={"after_expand": runners.append}, **build_kwargs)
        except BuildFailed as exc:  # after every output is written
            problem = str(exc)
            has_reader = all(error.name != "frontend" for error in exc.errors)  # else half of it can be there
        page = build_kwargs["preview_dir"]
        # The export writes the list last, but also when the reader could not be unpacked.
        if not has_reader or not all((page / name).is_file() for name in ("index.html", "manifest_files.json")):
            raise RuntimeError(f"the web page is not complete. {problem}")
        bundle_dir = page
    except KeyboardInterrupt:
        return  # Ctrl-C reaches both processes; the parent ends the loop
    except Exception as exc:  # noqa: BLE001
        logger.error(f"build failed: {exc}", exc_info=True)
        problem = f"{type(exc).__name__}: {exc}"
        # A module that fails is not among the loaded ones, but is the one to be edited next.
        files = {frame.f_code.co_filename for frame, _ in traceback.walk_tb(exc.__traceback__)}
        files.add(getattr(exc, "filename", None))  # of a syntax error
        if isinstance(exc, ModuleNotFoundError) and exc.name:
            missing = _where_it_would_be(exc.name)
    outputs = set().union(*(runner.declared_outputs() for runner in runners))
    to_parent.finish(_Built(bundle_dir, _user_files(files) | missing, problem, outputs))


def _user_files(more: set) -> set[Path]:
    """The modules this process has loaded, and `more`, without the installed ones and paradoc."""
    folders = [sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")]
    installed = {Path(folder).resolve() for folder in (*folders, Path(__file__).parents[1])}
    real = functools.lru_cache(maxsize=None)(Path.resolve)

    def is_installed(path: Path) -> bool:
        """Found in one of these folders, whatever links lead to it. Where the file or a folder inside
        links to does not matter: a package may be linked into an environment, and a helper out of one."""
        return "site-packages" in path.parts or any(real(parent) in installed for parent in path.parents)

    files = set()
    for file in {getattr(module, "__file__", None) for module in list(sys.modules.values())} | more:
        if isinstance(file, str) and file.endswith(".py"):
            path = _without_dots(Path(file).absolute())
            if not is_installed(path):
                files.add(path)
    return files


def _where_it_would_be(module: str) -> set[Path]:
    """The files and folders that would be this module, which no import finds yet."""
    parent, _, name = module.rpartition(".")
    if parent:
        folders = list(getattr(sys.modules.get(parent), "__path__", ()))
    else:
        before, after = _own_search_path()
        folders = before + after
    places = [Path(folder).absolute() / name for folder in folders if Path(folder).is_dir()]
    return {_without_dots(path) for place in places for path in (place, place.with_name(f"{name}.py"))}


def _without_dots(path: Path) -> Path:
    """The path without `..`, for the file the system opens. After a link, `..` leads to the parent of the
    folder the link points to; on Windows to the parent of the link, as `..` is removed there as text first."""
    if ".." not in path.parts:
        return path
    if sys.platform == "win32":
        return Path(os.path.normpath(path))
    clean = Path(path.anchor)
    for part in path.parts[1:]:
        clean = clean.resolve().parent if part == ".." else clean / part
    return clean


def _places(path: Path) -> set[Path]:
    """Where a change of a file is seen: watchers follow no links and may tell the real path. For a file
    that is a link, its target, and the link itself, which can be replaced."""
    return {path.parent.resolve() / path.name, path.resolve()}


async def _build(doc_root: Path, **build_kwargs) -> _Built:
    """Build in a child process. The child ends with this call, also when that is cancelled."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    log_level = min(logging.getLogger().getEffectiveLevel(), logger.getEffectiveLevel())
    # Not a daemon: those may not have processes of their own, and a task may want some.
    child = context.Process(target=_build_child, args=(sender, log_level, doc_root, build_kwargs))
    child.start()
    sender.close()

    def receive() -> Optional[_Built]:
        with receiver:
            while True:
                try:
                    kind, value = receiver.recv()
                except (EOFError, OSError):
                    return None
                if kind == "done":
                    return value
                target = logging.getLogger(value.name)
                if target.isEnabledFor(value.levelno):
                    target.handle(value)

    result = asyncio.get_running_loop().run_in_executor(None, receive)
    try:
        built = await asyncio.shield(result)
        await asyncio.to_thread(_end, child, 10.0)
    except BaseException:
        _end(child, 2.0)  # it may have got the same Ctrl-C: let it end by itself
        raise
    if built is None:
        problem = f"its process ended with exit code {child.exitcode}"
        logger.error(f"build failed: {problem}")
        return _Built(None, set(), problem)
    return built


def _end(child, patience: float) -> None:
    child.join(patience)
    for stop in (child.terminate, child.kill):
        if child.exitcode is None:
            stop()
            child.join(2.0)


def _preview_dir(doc_root: Path, config: TaskConfig, work_dir: Optional[Path]) -> Path:
    return Path(work_dir or default_work_dir(config.source_dir or doc_root)).resolve() / _PREVIEW_DIR


def _load_config(doc_root: Path, profile: str) -> Optional[TaskConfig]:
    """None for a paradoc.toml with an error, which the build reports."""
    try:
        return load_task_config(doc_root / "paradoc.toml", profile=profile)
    except Exception:  # noqa: BLE001
        return None


def _own_output(doc_root: Path, config: TaskConfig, work_dir: Optional[Path]) -> OwnOutput:
    """What a build with these settings writes: no change of the document."""
    source_dir = config.source_dir or doc_root
    work_dir = Path(work_dir or default_work_dir(source_dir))
    # The work directory as a whole, also where it is beside the source directory: tasks can write there.
    # The preview is named too: a work directory that holds the source is not left out as a whole.
    folders = [work_dir, _preview_dir(doc_root, config, work_dir), *generated_dirs(doc_root, config, None)]
    return OwnOutput(source_dir, work_dir, folders)


#: Folders that are neither a source nor, in every case, known as the build's own output.
_IGNORED = {".paradoc-cache", "__pycache__", ".git", _PREVIEW_DIR}

#: Swap, backup, lock and temporary files of editors.
_OF_EDITORS = re.compile(
    r"\..*\.(sw[a-z]|kate-swp)|4913|.*~|#.*#|\.#.*|\.goutputstream-.*|.*___jb_(tmp|old)___|.*\.(bak|tmp|vsctmp)"
    r"|~\$.*|\.~lock\..*#"
)


def _is_of_editor(name: str) -> bool:
    return _OF_EDITORS.fullmatch(name) is not None


def _is_ignored(path: Path, top: Path, own_output: Optional[OwnOutput] = None) -> bool:
    """True if an event for this path in the watched folder `top` should be skipped: the build writes it, or
    Python, git or an editor does for itself."""
    if own_output is not None and own_output.covers(path):
        return True
    parts = path.relative_to(top).parts if top in path.parents or path == top else path.parts
    return any(part in _IGNORED for part in parts) or _is_of_editor(path.name)


def _output_places(outputs: Iterable[Path], doc_root: Path, source_dir: Path) -> set[Path]:
    """Where the declared outputs are. Not a folder that holds the text: it would hide every edit."""
    texts = [doc_root, source_dir, source_dir / "00-main", source_dir / "01-app"]
    kept = {folder for text in map(Path.resolve, texts) for folder in (text, *text.parents)}
    return set().union(*map(_places, outputs)) - kept


async def serve_and_watch(
    doc_root: Path,
    *,
    port: int = 8765,
    ws_port: Optional[int] = None,
    host: str = "localhost",
    profile: str = "default",
    no_cache: bool = False,
    work_dir: Optional[Path] = None,
    debounce_ms: int = 300,
    also: Iterable[str] = (),
) -> None:
    """Run the dev loop until interrupted.

    Args
    ----
    port : int
        HTTP port for the static bundle. Default 8765. When it is in use,
        the one the last preview of the document had, or any free one.
    ws_port : int | None
        WebSocket port for reload messages. Default: `port` + 1, or as
        for `port` when that is in use.
    host : str
        Name or address to listen on. Default: this computer only. Any
        other one ("0.0.0.0" for all) lets everyone who can reach it read
        the built document and its folder.
    profile : str
        Build profile from paradoc.toml.
    no_cache : bool
        Skip the on-disk task cache (forces full re-execution every
        rebuild). Usually want False; the cache makes incremental
        rebuilds fast.
    work_dir : Path | None
        Override OneDoc's work directory.
    debounce_ms : int
        Coalesce filesystem events within this window so an editor's
        write+rename pattern doesn't trigger duplicate rebuilds.
    also : Iterable[str]
        Formats to build beside the web page each time, such as "docx".
        The outputs of the profile are not built otherwise.
    """
    try:
        import websockets
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "paradoc dev needs `watchdog` and `websockets` (already pinned in "
            "the prod env). Re-run with the env that has them."
        ) from exc

    doc_root = doc_root.resolve()
    if not doc_root.is_dir():
        raise FileNotFoundError(doc_root)

    addresses = _addresses(host)
    config = _load_config(doc_root, profile) or TaskConfig(pixi_toml=None, envs={}, fanout_overrides={})
    http_port, ws_port_resolved = _choose_ports(
        _preview_dir(doc_root, config, work_dir), host, port, ws_port if ws_port is not None else port + 1
    )
    previews = _Previews(http_port, ws_port_resolved)

    also = list(also)
    logger.info(f"building the {' and the '.join(['web page', *also])} after each change")
    left_out = [output for output in config.outputs if output not in (*also, "static")]
    if left_out:
        logger.info(
            f"not built here: {', '.join(left_out)} (outputs of the profile {profile!r}). `--also {left_out[0]}` "
            "builds that one too, `paradoc build` builds them all"
        )

    # Watchdog observer in a background thread; bridge into the
    # asyncio loop via call_soon_threadsafe.
    loop = asyncio.get_running_loop()
    last_event_at = 0.0
    pending_rebuild = asyncio.Event()
    own_output = _own_output(doc_root, config, work_dir)
    handler_failed = False

    class _Handler(FileSystemEventHandler):
        def __init__(self, top: Optional[Path] = None, only: Optional[set[Path]] = None) -> None:
            self.top = top
            self.only = only

        def on_any_event(self, event):
            nonlocal last_event_at, handler_failed
            if event.event_type not in _CHANGES:
                return
            if event.is_directory and event.event_type == "modified":
                return  # an entry in it has changed, which has an event of its own
            try:
                paths = [Path(os.fsdecode(p)) for p in (event.src_path, event.dest_path) if p]
                counts = any(
                    p in self.only if self.top is None else not _is_ignored(p, self.top, own_output) for p in paths
                )
            except Exception as exc:  # noqa: BLE001
                # It would end the watcher's only thread, and no edit would be seen any more. Comparing the files
                # decides about a build anyway.
                counts = True
                if not handler_failed:
                    handler_failed = True
                    logger.warning(f"could not tell whether {event.src_path} is a source: {exc!r}")
            if counts:
                last_event_at = time.monotonic()
                loop.call_soon_threadsafe(pending_rebuild.set)

    observer = Observer()
    single_files: set[Path] = set()
    file_handler = _Handler(only=single_files)
    file_folders: set[Path] = set()
    source_watches: dict[Path, object] = {}
    warned: set[Path] = set()

    def watch(handler, folder: Path, recursive: bool):
        """None, with one warning, for a folder that cannot be watched."""
        try:
            return observer.schedule(handler, str(folder), recursive=recursive)
        except OSError as exc:
            if folder not in warned:
                logger.warning(f"changes in {folder} are not seen: {exc}")
            warned.add(folder)
            return None

    def watch_place(place: Path) -> None:
        """Watch its folder or, until there is one, for the first missing folder on the way to it."""
        while True:
            first = place
            while not os.path.isdir(first.parent) and first != first.parent:
                first = first.parent
            single_files.add(first)
            folder = first.parent
            if folder not in file_folders and watch(file_handler, folder, recursive=False) is not None:
                file_folders.add(folder)
            if first == place or not os.path.exists(first):
                return  # else it was made just before it was watched for

    def replace_ended_watches() -> None:
        """Watch again where a watch has ended by itself: when its folder was deleted, on Windows after other errors
        too. The observer keeps it, and takes it for the one asked for when the folder is to be watched again."""
        ended = [emitter for emitter in observer.emitters if not emitter.is_alive()]
        for emitter in ended:
            if emitter.stopped_event.is_set():
                # Unscheduling stops it once more, which on Windows closes a handle that may be another watch's by now.
                emitter.on_thread_stop = lambda: None
            observer.unschedule(emitter.watch)
            if emitter.watch.is_recursive:
                source_watches.pop(Path(emitter.watch.path), None)
            else:
                file_folders.discard(Path(emitter.watch.path))
        for emitter in ended:
            folder, recursive = Path(emitter.watch.path), emitter.watch.is_recursive
            if not os.path.isdir(folder):
                watch_place(folder)  # for when it is made again
                continue
            new_watch = watch(_Handler(folder) if recursive else file_handler, folder, recursive)
            if new_watch is not None and recursive:
                source_watches[folder] = new_watch
            elif new_watch is not None:
                file_folders.add(folder)
        if ended:
            pending_rebuild.set()  # what was changed meanwhile had no event

    def watch_files(files: set[Path]) -> set[Path]:
        """Watch their folders: an editor may replace a file, which ends a watch on the file itself,
        and Windows can only watch folders. Returns those not watched before."""
        places = set().union(*map(_places, files))
        new_files = places - single_files
        single_files.update(places)
        file_folders.intersection_update([folder for folder in file_folders if os.path.isdir(folder)])
        for place in places:
            watch_place(place)
        return new_files

    def watch_sources() -> None:
        """Watch the sources as the settings and the links are now."""
        nonlocal config, own_output
        replace_ended_watches()
        config = _load_config(doc_root, profile) or config
        own_output = _own_output(doc_root, config, work_dir)
        source_dir = config.source_dir or doc_root
        sources = _sources(source_dir, own_output)
        for folder in source_watches.keys() - sources.folders:
            observer.unschedule(source_watches.pop(folder))
        for folder in sources.folders - source_watches.keys():
            source_watch = watch(_Handler(folder), folder, recursive=True)
            if source_watch is not None:
                source_watches[folder] = source_watch
        # Files that are not there yet too: they count from when they are.
        files = {doc_root / name for name in ("tasks.py", "filters.py", "paradoc.toml")} | sources.links
        if not os.path.isdir(source_dir):
            files.add(source_dir)
        watch_files(files)

    def look() -> dict[Path, object]:
        entries = _sources(config.source_dir or doc_root, _own_output(doc_root, config, work_dir)).entries
        return {path: _state(path) for path in entries | single_files}

    changes = _Changes(look)
    outputs: set[Path] = set()

    async def build() -> _Built:
        nonlocal outputs
        watch_sources()
        changes.build_starts()
        started = time.time()
        folder = previews.new_folder(_preview_dir(doc_root, config, work_dir))
        built = await _build(
            doc_root, profile=profile, no_cache=no_cache, work_dir=work_dir, preview_dir=folder, also=also
        )
        old = {file for file in watch_files(built.files) if _modified(file) < started}
        declared = _output_places(built.outputs, doc_root, config.source_dir or doc_root)
        outputs = declared if built.folder is not None else outputs | declared  # it may have failed before some
        if changes.build_ended(outputs, old):
            pending_rebuild.set()
        return built

    http_servers: list[_BundleServer] = []
    observer.start()
    try:
        # Initial build.
        logger.info(f"initial build of {doc_root.name}...")
        built = await build()
        if built.folder is None:
            previews.fail(built.problem)
            logger.error(f"the initial build of {doc_root.name} failed, waiting for a change")
        else:
            logger.info(f"bundle at {built.folder}")
            previews.show(built.folder, built.problem)

        # HTTP server threads.
        for address in addresses:
            http_servers.append(_BundleServer(previews, address))
            http_servers[-1].start()
        shown = f"[{host}]" if ":" in host else host or "0.0.0.0"
        logger.info(f"serving http://{shown}:{http_port}/  (ws :{ws_port_resolved})")

        # Reload bus + WS server.
        bus = _ReloadBus(previews.status)
        check = _refuse_foreigners(addresses[0])
        async with websockets.serve(
            lambda ws: _ws_handler(ws, bus), addresses, ws_port_resolved, process_request=check
        ):
            await _rebuild_loop(
                pending_rebuild,
                bus,
                previews,
                build,
                changes,
                replace_ended_watches,
                debounce_ms=debounce_ms,
                last_event_at_ref=lambda: last_event_at,
            )
    finally:
        observer.stop()
        observer.join(timeout=2.0)
        for http_server in http_servers:
            http_server.shutdown()
        previews.remove()


async def _rebuild_loop(
    pending: asyncio.Event,
    bus: _ReloadBus,
    previews: _Previews,
    build,
    changes: _Changes,
    replace_ended_watches: Callable[[], None],
    *,
    debounce_ms: int,
    last_event_at_ref,
) -> None:
    """Wait for filesystem events, debounce, rebuild, broadcast reload."""
    while True:
        waiting = asyncio.create_task(pending.wait())
        try:
            while not waiting.done():
                replace_ended_watches()
                # Not wait_for: before Python 3.12 it loses a cancel that comes together with an edit.
                await asyncio.wait({waiting}, timeout=1.0)
        finally:
            waiting.cancel()
        # Debounce: wait until events stop arriving for `debounce_ms`.
        while True:
            await asyncio.sleep(debounce_ms / 1000.0)
            if time.monotonic() - last_event_at_ref() >= debounce_ms / 1000.0:
                break
        pending.clear()
        if not changes.need_a_build():
            continue

        logger.info("rebuilding...")
        t0 = time.monotonic()
        built = await build()
        if built.folder is None:
            previews.fail(built.problem)
            await bus.broadcast(previews.status())
            continue

        previews.show(built.folder, built.problem)
        elapsed = (time.monotonic() - t0) * 1000
        logger.info(f"rebuild done in {elapsed:.0f} ms — reloading clients")
        await bus.broadcast(previews.status())


# What the build itself does to the files, opening and closing them, is no change.
_CHANGES = {"created", "modified", "deleted", "moved"}


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
