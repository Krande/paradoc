"""Who the preview's relay and asset server answer: real servers and real handshakes."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time

import pytest

from paradoc.frontend import http_server, ws_server
from paradoc.frontend.local_access import host_allowed, origin_allowed

websocket = pytest.importorskip("websocket")

LOCAL_PAGES = ["http://localhost:5173", "http://127.0.0.1:13580", "http://[::1]:5173", "http://localhost"]
DISK_PAGES = ["null", "file://"]
FOREIGN_PAGES = [
    "https://example.com",
    "http://example.com:5173",
    "http://localhost.example.com",
    "http://127.0.0.1.example.com",
    "http://localhost@example.com",
    "http://[broken",
    "",
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _until(condition, message: str) -> None:
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end, message
        time.sleep(0.02)


def _other_address() -> str:
    """An address of this machine that other computers can use. Connecting a UDP socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
            address = sock.getsockname()[0]
        except OSError:
            address = "127.0.0.1"
    if address.startswith("127.") or address == "0.0.0.0":
        pytest.skip("this machine has no other address")
    return address


def _start_relay(monkeypatch, host: str) -> int:
    monkeypatch.setattr(ws_server, "SHUTDOWN_REQUESTED", False)
    port = _free_port()
    thread = threading.Thread(target=ws_server.run_server, args=(host, port), daemon=True)
    thread.start()
    _until(lambda: ws_server.ping_ws_server("127.0.0.1", port), "the relay did not start")
    monkeypatch.setattr(ws_server, "relay_thread", thread, raising=False)
    return port


@pytest.fixture
def relay(monkeypatch):
    yield _start_relay(monkeypatch, "localhost")
    ws_server.SHUTDOWN_REQUESTED = True
    ws_server.relay_thread.join(10)


def _connect(port: int, origin: str | None = None, host: str | None = None):
    return websocket.create_connection(
        f"ws://127.0.0.1:{port}", timeout=5, origin=origin, host=host, suppress_origin=origin is None
    )


def _ask(ws, kind: str, **more) -> None:
    ws.send(json.dumps({"kind": kind, **more}))


def _next_is_pong(ws) -> bool:
    """Whether nothing was sent to the client before the answer to this ping."""
    ws.send("__ping__")
    return ws.recv() == "__pong__"


@pytest.mark.parametrize("origin", [None, *LOCAL_PAGES, *DISK_PAGES])
def test_relay_accepts_programs_and_pages_of_this_computer(relay, origin):
    ws = _connect(relay, origin)
    assert _next_is_pong(ws)
    ws.close()


@pytest.mark.parametrize("origin", [page for page in FOREIGN_PAGES if page])
def test_relay_refuses_a_page_from_the_web(relay, origin):
    with pytest.raises(websocket.WebSocketBadStatusException) as refused:
        _connect(relay, origin)
    assert refused.value.status_code == 403


@pytest.mark.parametrize("origin", [None, "http://rebound.example.com:13579", "null"])
def test_relay_refuses_a_foreign_name_that_leads_here(relay, origin):
    with pytest.raises(websocket.WebSocketBadStatusException) as refused:
        _connect(relay, origin, host=f"rebound.example.com:{relay}")
    assert refused.value.status_code == 403


@pytest.mark.parametrize("origin", DISK_PAGES)
def test_page_from_disk_receives_documents_and_sends_none(relay, origin):
    program, page, other = _connect(relay), _connect(relay, origin), _connect(relay, LOCAL_PAGES[0])
    _ask(page, "frontend_heartbeat", frontend_id="reader")
    assert json.loads(page.recv())["kind"] == "heartbeat_ack"
    assert ws_server.get_connected_frontends("127.0.0.1", relay) == ["reader"]

    _ask(page, "manifest", manifest={"docId": "forged"})
    page.send("<p>forged</p>")
    page.send("")
    page.send_binary(b"forged")
    _ask(page, "get_log_file_path")
    assert _next_is_pong(page) and _next_is_pong(program) and _next_is_pong(other)

    _ask(program, "manifest", manifest={"docId": "doc"})
    for client in (page, other):
        assert json.loads(client.recv())["manifest"] == {"docId": "doc"}
    for client in (program, page, other):
        client.close()


@pytest.mark.parametrize("origin", DISK_PAGES)
def test_page_from_disk_cannot_stop_the_relay(relay, origin):
    page = _connect(relay, origin)
    _ask(page, "shutdown")
    assert _next_is_pong(page)
    assert ws_server.SHUTDOWN_REQUESTED is False
    page.close()


@pytest.mark.parametrize("origin", [None, LOCAL_PAGES[0]])
def test_program_or_local_page_stops_the_relay(relay, origin):
    client = _connect(relay, origin)
    _ask(client, "shutdown")
    assert json.loads(client.recv()) == {"kind": "shutdown_ack"}
    client.close()
    ws_server.relay_thread.join(10)
    assert not ws_server.relay_thread.is_alive()


def test_relay_started_for_the_network_takes_its_names_there(monkeypatch):
    address = _other_address()
    monkeypatch.setenv("no_proxy", f"127.0.0.1,{address}")
    port = _start_relay(monkeypatch, "0.0.0.0")
    try:
        assert ws_server.ping_ws_server(address, port)
        _connect(port, host=f"some-name:{port}").close()
        with pytest.raises(websocket.WebSocketBadStatusException):
            _connect(port, "https://example.com")
    finally:
        ws_server.SHUTDOWN_REQUESTED = True
        ws_server.relay_thread.join(10)


@pytest.fixture
def assets(tmp_path):
    """The port of an asset server of a folder with one file."""
    folder = tmp_path / "dist"
    (folder / "doc").mkdir(parents=True)
    (folder / "doc" / "manifest.json").write_text('{"docId": "doc"}')
    port = _free_port()
    before = os.getcwd()
    assert http_server.ensure_http_server("localhost", port, folder)
    # A change of the working directory would last: don't let it reach the other tests.
    after = os.getcwd()
    os.chdir(before)
    return port, before, after


def _get(port: int, path: str = "/doc/manifest.json", method: str = "GET", **headers):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request(method, path, headers=headers)
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response, body


def test_asset_server_leaves_the_working_directory(assets):
    port, before, after = assets
    assert after == before
    assert _get(port)[1] == b'{"docId": "doc"}'


@pytest.mark.parametrize("method", ["GET", "OPTIONS"])
@pytest.mark.parametrize("origin", [*LOCAL_PAGES, *DISK_PAGES])
def test_asset_server_lets_pages_of_this_computer_read(assets, origin, method):
    response, _ = _get(assets[0], method=method, Origin=origin)
    assert response.status == 200
    assert response.getheader("Access-Control-Allow-Origin") == origin
    assert response.getheader("Vary") == "Origin"


@pytest.mark.parametrize("origin", FOREIGN_PAGES)
def test_asset_server_lets_no_page_from_the_web_read(assets, origin):
    response, _ = _get(assets[0], Origin=origin)
    assert response.getheader("Access-Control-Allow-Origin") is None
    assert response.getheader("Vary") == "Origin"


def test_asset_server_refuses_a_foreign_name_that_leads_here(assets):
    response, body = _get(assets[0], Host="rebound.example.com")
    assert response.status == 403 and b"docId" not in body


def test_asset_server_lists_no_folder_for_a_page_from_disk(assets):
    assert _get(assets[0], "/doc/", Origin="null")[0].status == 404
    assert b"manifest.json" in _get(assets[0], "/doc/")[1]


def test_asset_server_answers_a_broken_request(assets):
    with socket.create_connection(("127.0.0.1", assets[0]), timeout=5) as sock:
        sock.sendall(b"GET / HTTP/x\r\n\r\n")
        assert b"400" in sock.recv(4096)


@pytest.mark.parametrize("server", ["relay", "assets"])
def test_not_reachable_by_another_address(request, server):
    address = _other_address()
    port = request.getfixturevalue(server)
    port = port if server == "relay" else port[0]
    with pytest.raises(OSError):
        socket.create_connection((address, port), timeout=2).close()


@pytest.mark.parametrize(
    "header, listens_on, allowed",
    [
        ("localhost:1", "localhost", True),
        ("LOCALHOST", "localhost", True),
        ("127.0.0.1:1", "127.0.0.1", True),
        ("[::1]:1", "::1", True),
        (None, "localhost", True),
        ("example.com", "localhost", False),
        ("192.0.2.1:1", "127.0.0.1", False),
        ("[broken", "localhost", False),
        ("example.com", "0.0.0.0", True),
        ("example.com", "", True),
    ],
)
def test_host_names(header, listens_on, allowed):
    assert host_allowed(header, listens_on) is allowed


def test_origins():
    assert all(map(origin_allowed, [None, *LOCAL_PAGES, *DISK_PAGES]))
    assert not any(map(origin_allowed, FOREIGN_PAGES))
