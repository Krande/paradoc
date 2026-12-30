"""`paradoc dev <doc_id>` — build + serve + watch + live-reload.

The local-development loop:

1. Run `build_document(doc_root)` in a child process. Whatever
   paradoc.toml says about outputs and their target, it exports the web
   page with its reader into a folder of the preview's own,
   `<work_dir>/.paradoc-preview`.
2. Spin up a plain `http.server` over that folder so the
   browser can fetch index.html + JSON + GLBs. It listens on this
   computer only, unless another host is asked for.
3. Spin up a `websockets` server on a sibling port that the injected
   reload script connects to.
4. Add a tiny `<script>` to `index.html` as it is sent, which opens the
   WS and reloads the page on any message. The file stays as built.
5. Use `watchdog` to observe source-side files (tasks.py, filters.py,
   paradoc.toml, every `.md` under report/, and the modules these
   import). On change, rebuild and broadcast a reload message.

Every build has a process of its own: a module stays loaded in the
process that imported it, so an edited helper would keep running its
old code. The child's log records are handled here, as if the build ran
in this process.

Rebuilds use paradoc.tasks' on-disk cache, so unchanged cells don't
re-execute. A pure markdown edit reruns the compile step without
touching the task DAG at all.

Failures during rebuild are logged and the browser keeps the previous
bundle — you don't get a half-broken page from a transient typo.

Dependencies:
- `watchdog` for filesystem events
- `websockets` for the reload channel
- `http.server` (stdlib) for the static server
"""

from __future__ import annotations

import asyncio
import functools
import io
import logging
import logging.handlers
import multiprocessing
import os
import re
import socket
import socketserver
import sys
import sysconfig
import threading
import time
import traceback
from pathlib import Path
from typing import Optional

from paradoc.frontend.local_access import LocalRequestHandler, host_allowed
from paradoc.own_output import OwnOutput, default_work_dir

from .config import TaskConfig, load_task_config
from .orchestrator import build_document, generated_dirs

logger = logging.getLogger(__name__)


_RELOAD_SCRIPT_TEMPLATE = """
<!-- paradoc dev: auto-reload on rebuild -->
<script>
(function() {{
  let attempts = 0;
  function connect() {{
    const ws = new WebSocket('ws://' + window.location.hostname + ':{ws_port}');
    ws.onmessage = function(ev) {{
      try {{
        const msg = JSON.parse(ev.data);
        if (msg.event === 'reload') location.reload();
      }} catch (_) {{ location.reload(); }}
    }};
    ws.onclose = function() {{
      attempts++;
      // Backoff cap at ~5s; reconnect aggressively so a fresh build
      // brings the page back automatically.
      setTimeout(connect, Math.min(5000, 250 * attempts));
    }};
    ws.onerror = function() {{ ws.close(); }};
    ws.onopen = function() {{ attempts = 0; }};
  }}
  connect();
}})();
</script>
""".strip()

#: In the work directory: the web page the preview shows.
_PREVIEW_DIR = ".paradoc-preview"


def _with_reload_script(html: bytes, ws_port: int) -> bytes:
    """The page with the reload script as the first thing in its head.

    Not before `</body>` or `</head>`: the reader's own script comes before those and has both in its strings.
    Nothing but the doctype comes before the first `<head>`."""
    script = _RELOAD_SCRIPT_TEMPLATE.format(ws_port=ws_port).encode()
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
        sock.bind((address, port))
    except OSError:
        sock.close()
        raise
    return sock


def _free_port(preferred: Optional[int] = None, host: str = "localhost") -> int:
    """Return `preferred` if it is free on every address of `host`, or else an OS-assigned port that is."""
    addresses = _addresses(host)
    for attempt in [preferred or 0] + [0] * 20:
        port = attempt
        socks = []
        try:
            for address in addresses:
                socks.append(_listen(address, port))
                port = socks[0].getsockname()[1]
            return port
        except OSError as exc:
            error = exc
        finally:
            for sock in socks:
                sock.close()
    raise error


class _BundleServer(threading.Thread):
    """`http.server` running in a background thread over a directory, on one address.

    `root` can be set to another directory while it runs."""

    def __init__(self, root: Path, port: int, ws_port: int, address: str = "127.0.0.1") -> None:
        super().__init__(daemon=True, name=f"paradoc-dev-http-{address}")
        self.root = root
        bundle = self

        class _Handler(LocalRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(bundle.root), **kwargs)

            def send_head(self):
                index = Path(self.directory) / "index.html"
                if Path(self.translate_path(self.path)) not in (index, index.parent) or not index.is_file():
                    return super().send_head()
                page = _with_reload_script(index.read_bytes(), ws_port)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return io.BytesIO(page)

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
    """Async fan-out for reload events to every connected WS client."""

    def __init__(self) -> None:
        self._clients: set = set()
        self._lock = asyncio.Lock()

    async def register(self, ws) -> None:
        async with self._lock:
            self._clients.add(ws)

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


def _refuse_foreign_names(listens_on: str):
    def check(ws, request):
        if any(not host_allowed(host, listens_on) for host in request.headers.get_all("Host")):
            return ws.respond(403, "Not a name of this computer\n")
        return None

    return check


async def _ws_handler(ws, bus: _ReloadBus) -> None:
    await bus.register(ws)
    try:
        # Keep the connection open; we don't expect inbound traffic.
        async for _ in ws:
            pass
    finally:
        await bus.unregister(ws)


def _watch_paths(doc_root: Path) -> list[Path]:
    """Files/dirs the dev loop watches for rebuilds.

    Includes the doc root's tasks.py / filters.py / paradoc.toml plus
    the markdown source tree under report/ if present (the verification
    layout) or the doc_root itself otherwise. Excludes the
    `.paradoc-cache/` so the cache writes don't trigger spurious
    rebuilds.
    """
    candidates = [
        doc_root / "tasks.py",
        doc_root / "filters.py",
        doc_root / "paradoc.toml",
    ]
    report_dir = doc_root / "report"
    if report_dir.is_dir():
        candidates.append(report_dir)
    else:
        # Fall back to the doc_root itself for docs with markdown at top level.
        candidates.append(doc_root)
    return [p for p in candidates if p.exists()]


class BuildProcessError(RuntimeError):
    """A build in a child process failed; the child has logged why."""


class _ToParent(logging.handlers.QueueHandler):
    """Sends log records over the pipe, their traceback already formatted, and at the end the result."""

    def enqueue(self, record: logging.LogRecord) -> None:
        if self.queue is not None:
            self.queue.send(("log", record))

    def finish(self, result: tuple[Optional[Path], set[Path]]) -> None:
        with self.lock:  # other threads may still log
            self.queue.send(("done", result))
            self.queue = None


def _build_child(connection, log_level: int, doc_root: Path, build_kwargs: dict) -> None:
    """Build the document; send log records, then the files it imported and its bundle folder."""
    sys.dont_write_bytecode = True  # a .pyc counts as current for an edit of the same size in the same second
    to_parent = _ToParent(connection)
    logging.getLogger().handlers[:] = [to_parent]
    logging.getLogger().setLevel(log_level)
    bundle_dir = None
    files = set()
    try:
        config = load_task_config(doc_root / "paradoc.toml", profile=build_kwargs["profile"])
        preview_dir = _preview_dir(doc_root, config, build_kwargs["work_dir"])
        build_document(doc_root, fail_on_block_errors=False, preview_dir=preview_dir, **build_kwargs)
        bundle_dir = preview_dir
    except KeyboardInterrupt:
        return  # Ctrl-C reaches both processes; the parent ends the loop
    except Exception as exc:  # noqa: BLE001
        logger.error(f"build failed: {exc}", exc_info=True)
        # A module that fails is not among the loaded ones, but is the one to be edited next.
        files = {frame.f_code.co_filename for frame, _ in traceback.walk_tb(exc.__traceback__)}
        files.add(getattr(exc, "filename", None))  # of a syntax error
    to_parent.finish((bundle_dir, _user_files(files)))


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


async def _build(doc_root: Path, **build_kwargs) -> tuple[Optional[Path], set[Path]]:
    """Build in a child process. Returns the bundle folder, None when the build failed, and the
    files it imported. The child ends with this call, also when that is cancelled."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    log_level = min(logging.getLogger().getEffectiveLevel(), logger.getEffectiveLevel())
    # Not a daemon: those may not have processes of their own, and a task may want some.
    child = context.Process(target=_build_child, args=(sender, log_level, doc_root, build_kwargs))
    child.start()
    sender.close()

    def receive() -> Optional[tuple[Optional[Path], set[Path]]]:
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
        logger.error(f"build failed: its process ended with exit code {child.exitcode}")
        return None, set()
    return built


def _end(child, patience: float) -> None:
    child.join(patience)
    for stop in (child.terminate, child.kill):
        if child.exitcode is None:
            stop()
            child.join(2.0)


def _preview_dir(doc_root: Path, config: TaskConfig, work_dir: Optional[Path]) -> Path:
    return Path(work_dir or default_work_dir(config.source_dir or doc_root)).resolve() / _PREVIEW_DIR


def _own_output(doc_root: Path, profile: str, work_dir: Optional[Path]) -> OwnOutput:
    """What the build of this profile writes: no change of the document."""
    config = load_task_config(doc_root / "paradoc.toml", profile=profile)
    source_dir = config.source_dir or doc_root
    work_dir = Path(work_dir or default_work_dir(source_dir))
    # The work directory as a whole, also where it is beside the source directory: tasks can write there.
    # The preview is named too: a work directory that holds the source is not left out as a whole.
    folders = [work_dir, _preview_dir(doc_root, config, work_dir), *generated_dirs(doc_root, config, None)]
    return OwnOutput(source_dir, work_dir, folders)


def _is_ignored(path: Path, doc_root: Path, own_output: Optional[OwnOutput] = None) -> bool:
    """True if a file event should be skipped (what the build writes, temp,
    pycache, etc.)."""
    if own_output is not None and own_output.covers(path):
        return True
    parts = path.relative_to(doc_root).parts if doc_root in path.parents or path == doc_root else path.parts
    ignored_segments = {".paradoc-cache", "__pycache__", "_build", "temp", ".cache", "static_output"}
    return any(seg in ignored_segments for seg in parts)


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
) -> None:
    """Run the dev loop until interrupted.

    Args
    ----
    port : int
        HTTP port for the static bundle. Default 8765.
    ws_port : int | None
        WebSocket port for reload messages. Default: an OS-assigned
        free port.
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
    http_port = _free_port(port, host)
    ws_port_resolved = _free_port(ws_port if ws_port is not None else port + 1, host)

    # Initial build.
    logger.info(f"initial build of {doc_root.name}...")
    build_started = time.time()
    bundle_dir, imported = await _build(doc_root, profile=profile, no_cache=no_cache, work_dir=work_dir)
    if bundle_dir is None:
        raise BuildProcessError(f"the initial build of {doc_root.name} failed, see the log")
    logger.info(f"bundle at {bundle_dir}")

    # HTTP server threads.
    http_servers = [_BundleServer(bundle_dir, http_port, ws_port_resolved, address) for address in addresses]
    for http_server in http_servers:
        http_server.start()
    shown = f"[{host}]" if ":" in host else host or "0.0.0.0"
    logger.info(f"serving http://{shown}:{http_port}/  (ws :{ws_port_resolved})")

    # Reload bus + WS server.
    bus = _ReloadBus()
    check = _refuse_foreign_names(addresses[0])
    async with websockets.serve(lambda ws: _ws_handler(ws, bus), addresses, ws_port_resolved, process_request=check):
        # Watchdog observer in a background thread; bridge into the
        # asyncio loop via run_coroutine_threadsafe.
        loop = asyncio.get_running_loop()
        last_event_at = 0.0
        pending_rebuild = asyncio.Event()
        own_output = _own_output(doc_root, profile, work_dir)

        def before_build() -> None:
            nonlocal own_output
            try:
                own_output = _own_output(doc_root, profile, work_dir)
            except Exception:  # noqa: BLE001
                pass  # an error in paradoc.toml: the build reports it

        class _Handler(FileSystemEventHandler):
            def __init__(self, only: Optional[set[Path]] = None) -> None:
                self.only = only

            def on_any_event(self, event):
                nonlocal last_event_at
                if event.event_type not in _CHANGES:
                    return
                if event.is_directory and event.event_type == "modified":
                    return  # an entry in it has changed, which has an event of its own
                paths = [Path(os.fsdecode(p)) for p in (event.src_path, event.dest_path) if p]
                if any(
                    not _is_ignored(p, doc_root, own_output) if self.only is None else p in self.only for p in paths
                ):
                    last_event_at = time.monotonic()
                    loop.call_soon_threadsafe(pending_rebuild.set)

        observer = Observer()
        watched = _watch_paths(doc_root)
        for folder in filter(Path.is_dir, watched):
            observer.schedule(_Handler(), str(folder), recursive=True)
        observer.start()

        imported_files: set[Path] = set()
        import_handler = _Handler(only=imported_files)
        import_folders: set[Path] = set()

        def watch_files(files: set[Path], since: float) -> None:
            """Watch their folders: an editor may replace a file, which ends a watch on the file itself,
            and Windows can only watch folders.

            `since` is when the build that read them began: no event told of an edit after that."""
            nonlocal last_event_at
            places = set().union(*map(_places, files))
            new_files = places - imported_files
            imported_files.update(places)
            for folder in {file.parent for file in places} - import_folders:
                try:
                    observer.schedule(import_handler, str(folder), recursive=False)
                except OSError as exc:
                    logger.warning(f"changes in {folder} are not seen: {exc}")
                import_folders.add(folder)
            if any(_modified(file) >= since for file in new_files):
                last_event_at = time.monotonic()
                pending_rebuild.set()

        def show(folder: Path) -> None:
            for http_server in http_servers:
                http_server.root = folder

        watch_files(imported.union(filter(Path.is_file, watched)), build_started)

        try:
            await _rebuild_loop(
                pending_rebuild,
                bus,
                doc_root,
                profile=profile,
                no_cache=no_cache,
                work_dir=work_dir,
                show=show,
                debounce_ms=debounce_ms,
                last_event_at_ref=lambda: last_event_at,
                before_build=before_build,
                watch_imported=watch_files,
            )
        finally:
            observer.stop()
            observer.join(timeout=2.0)
            for http_server in http_servers:
                http_server.shutdown()


async def _rebuild_loop(
    pending: asyncio.Event,
    bus: _ReloadBus,
    doc_root: Path,
    *,
    profile: str,
    no_cache: bool,
    work_dir: Optional[Path],
    show,
    debounce_ms: int,
    last_event_at_ref,
    before_build,
    watch_imported,
) -> None:
    """Wait for filesystem events, debounce, rebuild, broadcast reload."""
    while True:
        await pending.wait()
        # Debounce: wait until events stop arriving for `debounce_ms`.
        while True:
            await asyncio.sleep(debounce_ms / 1000.0)
            if time.monotonic() - last_event_at_ref() >= debounce_ms / 1000.0:
                break
        pending.clear()

        logger.info("rebuilding...")
        before_build()
        t0 = time.monotonic()
        started = time.time()
        bundle_dir, imported = await _build(doc_root, profile=profile, no_cache=no_cache, work_dir=work_dir)
        watch_imported(imported, started)
        if bundle_dir is None:
            continue  # the log says why

        show(bundle_dir)
        elapsed = (time.monotonic() - t0) * 1000
        logger.info(f"rebuild done in {elapsed:.0f} ms — reloading clients")
        await bus.broadcast('{"event":"reload"}')


# What the build itself does to the files, opening and closing them, is no change.
_CHANGES = {"created", "modified", "deleted", "moved"}


def _modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
