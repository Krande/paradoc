"""Request bodies: refused as soon as they pass the limit, without being held in memory, and with an answer."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import subprocess
import sys
import tracemalloc
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

import paradoc  # noqa: E402
from paradoc.docstore import LocalDocStore  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import db as db_module  # noqa: E402
from paradoc.serve.app import create_app  # noqa: E402

MB = 1024 * 1024
LIMIT = 8 * MB
JSON_LIMIT = 64 * 1024
PIECE = 64 * 1024
FILE = "/api/scopes/shared/docs/doc/bundle/assets/big.bin"
PROJECT = "aaaaaaaa-0000-4000-8000-000000000001"
USER = auth_module.User(
    id="11111111-0000-4000-8000-000000000001",
    iss="test",
    subject="one",
    email="one@example.com",
    display_name="one",
    groups=frozenset(),
    is_admin=False,
)
ADMIN = replace(USER, is_admin=True)
BOTH_FORMS = pytest.mark.parametrize("stated", [True, False], ids=["content-length", "chunked"])


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "store"
    folder.mkdir()
    return folder


@pytest.fixture
def app(root, monkeypatch):
    """The app with sign-in off, so that everyone is an admin."""
    monkeypatch.delenv("PARADOC_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("PARADOC_DATABASE_URL", raising=False)
    monkeypatch.setenv("PARADOC_MAX_UPLOAD_MB", "8")
    return create_app(doc_store=LocalDocStore(root))


@pytest.fixture
def signed_app(root, monkeypatch):
    """The app with sign-in on, and stand-ins for what it asks the database."""
    provider = {"name": "test", "issuer": "https://issuer.invalid", "client_id": "test"}
    monkeypatch.setenv("PARADOC_AUTH_ENABLED", "true")
    monkeypatch.setenv("PARADOC_OIDC_PROVIDERS_JSON", json.dumps([provider]))

    async def resolve(request, token):
        return {"paradoc_admin": ADMIN, "paradoc_one": USER}.get(token)

    def answer(value):
        async def stand_in(*args, **kwargs):
            return value

        return stand_in

    monkeypatch.setattr(auth_module, "_resolve_api_token", resolve)
    for name, value in {
        "is_project_member": False,
        "create_api_token": {"id": "1"},
        "create_project": {"id": PROJECT},
        "update_project": {"id": PROJECT},
        "add_project_member": True,
        "project_exists": True,
        "user_exists": True,
    }.items():
        monkeypatch.setattr(db_module, name, answer(value))
    app = create_app(doc_store=LocalDocStore(root))
    app.state.db_pool = object()
    return app


def _send(app, method: str, path: str, size: int, stated: int | None = None, first: bytes = b"", token: str = ""):
    """Call ``app`` with a body of ``size`` bytes, made up piece by piece as the app asks for it.

    ``stated`` is the Content-Length. Gives the status, the text, how much of the body was taken, and the
    peak of the memory allocated meanwhile.
    """
    taken = 0
    sent = []

    async def receive():
        nonlocal taken
        if taken >= size:
            return {"type": "http.request", "body": b"", "more_body": False}
        piece = (first if taken == 0 else b"").ljust(min(PIECE, size - taken), b" ")
        taken += len(piece)
        return {"type": "http.request", "body": piece, "more_body": taken < size}

    async def send(message):
        sent.append(message)

    head = [(b"host", b"test")]
    if token:
        head.append((b"authorization", f"Bearer {token}".encode()))
    if stated is not None:
        head.append((b"content-length", str(stated).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": head,
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }
    tracemalloc.start()
    try:
        asyncio.run(app(scope, receive, send))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    text = b"".join(m.get("body", b"") for m in sent[1:])
    return SimpleNamespace(status=sent[0]["status"], text=text.decode(), taken=taken, peak=peak)


def _assert_file_refused(res):
    assert res.status == 413
    detail = json.loads(res.text)["detail"]
    assert "assets/big.bin" in detail
    assert "8 MB" in detail
    assert "smaller" in detail


def test_stated_size_over_the_limit_is_not_collected(app, root):
    res = _send(app, "PUT", FILE, 40 * MB, stated=40 * MB)
    _assert_file_refused(res)
    assert res.peak < 4 * MB
    # The rest is read, or the client would not get the answer.
    assert res.taken == 40 * MB
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("stated", [None, 10, "nonsense"], ids=["none", "too small", "not a number"])
def test_size_is_counted_whatever_is_stated(app, root, stated):
    res = _send(app, "PUT", FILE, 40 * MB, stated=stated)
    _assert_file_refused(res)
    assert res.peak < 4 * MB
    assert res.taken == 40 * MB
    assert list(root.iterdir()) == []


@BOTH_FORMS
def test_file_of_exactly_the_limit_is_stored(app, root, stated):
    res = _send(app, "PUT", FILE, LIMIT, stated=LIMIT if stated else None)
    assert res.status == 200, res.text
    assert json.loads(res.text) == {"status": "ok", "size": LIMIT}
    stored = [p for p in root.rglob("*") if p.is_file()]
    assert [(p.name, p.stat().st_size) for p in stored] == [("big.bin", LIMIT)]


@BOTH_FORMS
def test_one_byte_over_the_limit_is_refused(app, root, stated):
    _assert_file_refused(_send(app, "PUT", FILE, LIMIT + 1, stated=LIMIT + 1 if stated else None))
    assert list(root.iterdir()) == []


def test_a_refused_body_is_dropped_up_to_a_bound(app, monkeypatch):
    from paradoc.serve import body

    monkeypatch.setattr(body, "MAX_DROPPED", 10 * MB)
    endless = _send(app, "PUT", FILE, 40 * MB)
    _assert_file_refused(endless)
    assert 10 * MB < endless.taken <= 10 * MB + PIECE
    # Nothing is gained by reading a part of a body that is known to be longer.
    stated = _send(app, "PUT", FILE, 40 * MB, stated=40 * MB)
    _assert_file_refused(stated)
    assert stated.taken == 0


# ── JSON routes ──────────────────────────────────────────────────────

JSON_ROUTES = pytest.mark.parametrize(
    "method, path, good, status",
    [
        ("POST", "/api/me/tokens", {"name": "a"}, 200),
        ("POST", "/api/admin/projects", {"slug": "a", "name": "A"}, 201),
        ("PATCH", f"/api/admin/projects/{PROJECT}", {"name": "A"}, 200),
        ("POST", f"/api/admin/projects/{PROJECT}/members", {"user_id": USER.id}, 201),
    ],
    ids=["token", "new project", "change project", "member"],
)


@JSON_ROUTES
@BOTH_FORMS
def test_json_over_the_limit_is_refused(signed_app, method, path, good, status, stated):
    # Valid JSON, but for its size: it is filled up with spaces.
    size = 20 * MB
    res = _send(
        signed_app,
        method,
        path,
        size,
        stated=size if stated else None,
        first=json.dumps(good).encode(),
        token="paradoc_admin",
    )
    assert res.status == 413
    assert "64 kB" in json.loads(res.text)["detail"]
    assert res.taken == size
    assert res.peak < 4 * MB


@JSON_ROUTES
def test_json_up_to_the_limit_is_accepted(signed_app, method, path, good, status):
    first = json.dumps(good).encode()
    for size in (len(first), JSON_LIMIT):
        res = _send(signed_app, method, path, size, stated=size, first=first, token="paradoc_admin")
        assert res.status == status, res.text
    assert _send(signed_app, method, path, JSON_LIMIT + 1, first=first, token="paradoc_admin").status == 413


@JSON_ROUTES
@pytest.mark.parametrize("malformed", [b"", b"{"], ids=["empty", "cut off"])
def test_malformed_json_fails_as_before(signed_app, method, path, good, status, malformed):
    with pytest.raises(json.JSONDecodeError):
        _send(signed_app, method, path, len(malformed), stated=len(malformed), first=malformed, token="paradoc_admin")


# ── Who may send a body ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "method, path",
    [
        ("PUT", FILE),
        ("POST", "/api/me/tokens"),
        ("POST", "/api/admin/projects"),
        ("PATCH", f"/api/admin/projects/{PROJECT}"),
        ("POST", f"/api/admin/projects/{PROJECT}/members"),
    ],
)
def test_without_sign_in_nothing_of_the_body_is_read(signed_app, method, path):
    res = _send(signed_app, method, path, MB)
    assert (res.status, res.taken) == (401, 0)


@pytest.mark.parametrize(
    "method, path",
    [
        ("PUT", FILE.replace("/shared/", f"/project:{PROJECT}/")),
        ("POST", "/api/admin/projects"),
        ("PATCH", f"/api/admin/projects/{PROJECT}"),
        ("POST", f"/api/admin/projects/{PROJECT}/members"),
    ],
)
def test_without_the_right_to_write_nothing_of_the_body_is_read(signed_app, method, path):
    res = _send(signed_app, method, path, MB, token="paradoc_one")
    assert (res.status, res.taken) == (403, 0)


# ── A real server ────────────────────────────────────────────────────

SERVER = """
import socket, sys
from pathlib import Path
import uvicorn
from paradoc.docstore import LocalDocStore
from paradoc.serve.app import create_app

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen()
config = uvicorn.Config(create_app(doc_store=LocalDocStore(Path(sys.argv[1]))), log_level="warning")
print(sock.getsockname()[1], flush=True)
uvicorn.Server(config).run(sockets=[sock])
"""


@pytest.fixture
def server(root, tmp_path):
    """A server in a process of its own. Its port listens before it is printed, so there is nothing to wait for."""
    pytest.importorskip("uvicorn")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARADOC_")}
    env["PARADOC_MAX_UPLOAD_MB"] = "8"
    env["PYTHONPATH"] = os.pathsep.join([str(Path(paradoc.__file__).parents[1]), env.get("PYTHONPATH", "")])
    log = tmp_path / "server.log"
    with (
        log.open("wb") as err,
        subprocess.Popen(
            [sys.executable, "-c", SERVER, str(root)], stdout=subprocess.PIPE, stderr=err, env=env
        ) as proc,
    ):
        try:
            port = proc.stdout.readline()
            assert port, log.read_text()
            yield SimpleNamespace(pid=proc.pid, port=int(port))
        finally:
            proc.kill()


def _upload(server, size: int, stated: bool):
    """PUT ``size`` bytes, made up while they are sent, on a connection that ends with the answer."""
    piece = bytes(PIECE)
    headers = {"Connection": "close", **({"Content-Length": str(size)} if stated else {})}
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=60)
    try:
        body = (piece for _ in range(size // PIECE))
        conn.request("PUT", FILE, body=body, headers=headers, encode_chunked=not stated)
        res = conn.getresponse()
        return SimpleNamespace(status=res.status, text=res.read().decode())
    finally:
        conn.close()


@BOTH_FORMS
def test_client_gets_the_reason(server, root, stated):
    _assert_file_refused(_upload(server, 100 * MB, stated))
    assert list(root.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="reads the server's peak memory from /proc")
@BOTH_FORMS
def test_server_does_not_grow_with_a_refused_body(server, stated):
    def peak() -> int:
        found = re.search(r"VmHWM:\s+(\d+) kB", Path(f"/proc/{server.pid}/status").read_text())
        if found is None:
            pytest.skip("this system does not tell a process's peak memory")
        return int(found[1]) * 1024

    # What the server loads for its first upload is no part of the comparison.
    assert _upload(server, PIECE, True).status == 200
    before = peak()
    assert _upload(server, 100 * MB, stated).status == 413
    assert peak() - before < 30 * MB


def test_publish_shows_the_file_and_the_reason(server, root, tmp_path, capsys):
    typer = pytest.importorskip("typer")
    from paradoc.cli.publish import _put

    path = tmp_path / "big.bin"
    path.write_bytes(bytes(30 * MB))
    with pytest.raises(typer.Exit):
        _put(f"http://127.0.0.1:{server.port}{FILE}", "paradoc_x", path, "assets/big.bin")
    message = capsys.readouterr().err
    assert "HTTP 413" in message
    assert "assets/big.bin" in message
    assert "8 MB" in message
    assert list(root.iterdir()) == []
