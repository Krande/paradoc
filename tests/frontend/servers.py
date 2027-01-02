"""Servers for the browser tests, each in a thread that is stopped again."""

from __future__ import annotations

import sys
import threading
import time
import traceback
from contextlib import contextmanager

import pytest

#: A server that has not stopped after this many seconds fails the test.
STOP_LIMIT = 20.0


def stop_server(thread: threading.Thread, ask, what: str) -> None:
    """Ask a server to stop, and fail when its thread has not ended in time."""
    # From a thread of its own: `shutdown()` of an http.server waits for the server without a limit.
    threading.Thread(target=ask, daemon=True).start()
    thread.join(STOP_LIMIT)
    if thread.is_alive():
        frame = sys._current_frames().get(thread.ident)
        stands = "".join(traceback.format_stack(frame)) if frame else "unknown"
        pytest.fail(f"{what} did not stop within {STOP_LIMIT:.0f} s. It stands at:\n{stands}", pytrace=False)


@contextmanager
def http_server(httpd):
    """Run a server of `http.server` or `socketserver`; gives its address, without a slash at the end."""
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        stop_server(thread, httpd.shutdown, "The HTTP server")
        httpd.server_close()


@contextmanager
def uvicorn_server(app):
    """Serve an app with uvicorn on a free port; gives its address, without a slash at the end."""
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                pytest.fail("The uvicorn server did not start.")
            time.sleep(0.05)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        stop_server(thread, lambda: setattr(server, "should_exit", True), "The uvicorn server")
