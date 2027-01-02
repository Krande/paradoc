"""The servers of the browser tests end with the test, and one that does not fails it."""

import http.server
import threading

import pytest

from . import servers


def test_a_server_is_gone_after_its_test():
    before = set(threading.enumerate())
    with servers.http_server(http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)):
        assert set(threading.enumerate()) - before
    assert not [thread for thread in set(threading.enumerate()) - before if thread.name.endswith("(serve_forever)")]


def test_a_server_that_does_not_stop_fails_the_test(monkeypatch):
    monkeypatch.setattr(servers, "STOP_LIMIT", 0.3)
    end = threading.Event()

    def stuck_here():
        end.wait(30)

    thread = threading.Thread(target=stuck_here, daemon=True)
    thread.start()
    try:
        with pytest.raises(pytest.fail.Exception, match="(?s)The server did not stop within .* in stuck_here"):
            servers.stop_server(thread, lambda: None, "The server")
    finally:
        end.set()
