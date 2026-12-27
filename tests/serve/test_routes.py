"""How the routes are registered: both document address sets, login, scopes and the page fallback.

These mistakes leave the OpenAPI output and the route order as they are, so comparing those does not find them.
"""

import hashlib
import inspect
import json
import re

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import (  # noqa: E402
    DbManager,
    PlotData,
    TableCell,
    TableColumn,
    TableData,
    ThreeDData,
)
from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import create_app  # noqa: E402
from paradoc.serve import db as db_module  # noqa: E402

ME = "11111111-2222-3333-4444-555555555555"
ITEM = "aaaaaaaa-0000-0000-0000-000000000001"

UNSCOPED = "/api/docs"
SCOPED = "/api/scopes/{scope}/docs"

# Every document route that exists in both address sets, with an address that answers 200.
DOCUMENT_ROUTES = {
    "": "",
    "/{doc_id}/manifest": "/doc/manifest",
    "/{doc_id}/manifest/files": "/doc/manifest/files",
    "/{doc_id}/sections/{idx}": "/doc/sections/0",
    "/{doc_id}/plots": "/doc/plots",
    "/{doc_id}/plots-index": "/doc/plots-index",
    "/{doc_id}/plots/{key}": "/doc/plots/p",
    "/{doc_id}/plots/{key}/figure": "/doc/plots/p/figure",
    "/{doc_id}/tables": "/doc/tables",
    "/{doc_id}/tables/{key}": "/doc/tables/t",
    "/{doc_id}/images": "/doc/images",
    "/{doc_id}/presets": "/doc/presets",
    "/{doc_id}/3d/{key}/meta": "/doc/3d/m/meta",
    "/{doc_id}/3d/{key}/blob": "/doc/3d/m/blob",
    "/{doc_id}/3d/{key}/poster": "/doc/3d/m/poster",
    "/{doc_id}/3d/{key}/fea/{filename:path}": "/doc/3d/m/fea/sub/field.bin",
    "/{doc_id}/files/{rel_path:path}": "/doc/files/sub/note.txt",
}


def _user(is_admin=False):
    return auth_module.User(
        id=ME,
        iss="test",
        subject=ME,
        email="someone@example.com",
        display_name="Someone",
        groups=frozenset(),
        is_admin=is_admin,
    )


def _bundle(scope_root, label, doc_id="doc"):
    """A bundle that has something for every document route, all of it containing ``label``."""
    bundle = scope_root / doc_id
    glb = f"glb {label}".encode()
    files = {
        "static/manifest.json": json.dumps({"label": label}),
        "static/sections/0.json": json.dumps({"label": label}),
        # No plot index: the server derives it, and the single figures, from this file and caches it.
        "static/plots.json": json.dumps({"p": {"caption": label, "figure": {}}}),
        "static/tables.json": json.dumps({"label": label}),
        "static/images.json": json.dumps({"label": label}),
        "assets/presets.json": json.dumps({"label": label}),
        "assets/3d/m.png": f"png {label}",
        "assets/3d/m/sub/field.bin": f"field {label}",
        "files/sub/note.txt": f"note {label}",
    }
    for rel_path, text in files.items():
        path = bundle / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (bundle / "assets/3d/m.glb").write_bytes(glb)
    write_manifest(bundle, doc_id=doc_id)

    db = DbManager(bundle / "paradoc.sqlite")
    db.add_table(
        TableData(
            key="t",
            columns=[TableColumn(name="a", data_type="string")],
            cells=[TableCell(row_index=0, column_name="a", value=label)],
            caption=label,
        )
    )
    db.add_plot(PlotData(key="p", plot_type="line", data={}, caption=label))
    db.add_three_d(
        ThreeDData(
            key="m",
            glb_path="assets/3d/m.glb",
            caption=label,
            sha256=hashlib.sha256(glb).hexdigest(),
            size=len(glb),
            source_type="cad_model_file",
            metadata={"image_path": "assets/3d/m.png"},
        )
    )
    db.close()


def _store(root):
    """The same document id in the shared and in the personal scope, with different content."""
    _bundle(root / "shared", "shared")
    _bundle(root / "shared", "shared", doc_id="only-shared")
    _bundle(root / "users" / ME, "personal")
    return root


def _client(root, user=None, pool=None, **kwargs):
    app = create_app(doc_store=LocalDocStore(root), **kwargs)
    app.dependency_overrides[auth_module.current_user] = lambda: user or _user()
    # No lifespan (TestClient not used as a context manager), so the pool is whatever we set.
    app.state.db_pool = pool
    return TestClient(app)


@pytest.fixture(scope="module")
def documents(tmp_path_factory):
    return _client(_store(tmp_path_factory.mktemp("routes")))


def _api_routes(app):
    return [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/")]


def _statuses(app, routes):
    """``{(method, path): status}`` of a request without a token to each route."""
    client = TestClient(app)
    return {
        (method, r.path): client.request(method, re.sub(r"\{[^}]+\}", "1", r.path)).status_code
        for r in routes
        for method in r.methods
    }


def test_both_address_sets_have_the_same_document_routes(documents):
    paths = [r.path for r in _api_routes(documents.app) if r.methods == {"GET"}]
    for base in (UNSCOPED, SCOPED):
        assert sorted(p[len(base) :] for p in paths if p.startswith(base)) == sorted(DOCUMENT_ROUTES)


@pytest.mark.parametrize("address", DOCUMENT_ROUTES.values(), ids=DOCUMENT_ROUTES.keys())
def test_document_route_answers_the_same_in_both_sets_and_keeps_scopes_apart(documents, address):
    unscoped = documents.get(f"/api/docs{address}")
    shared = documents.get(f"/api/scopes/shared/docs{address}")
    personal = documents.get(f"/api/scopes/user:me/docs{address}")

    assert unscoped.status_code == 200
    assert shared.status_code == 200
    assert shared.content == unscoped.content
    assert shared.headers == unscoped.headers

    assert personal.status_code == 200
    assert personal.content != shared.content


def test_blob_can_be_cached_and_revalidated(documents):
    # Only that the headers are there; what they say is not fixed here.
    headers = documents.get("/api/docs/doc/3d/m/blob").headers
    assert {"etag", "cache-control", "content-length"} <= set(headers)


def test_document_handlers_that_read_the_store_run_in_the_threadpool(documents):
    # A plain `def` handler runs in the threadpool. In an `async def` one the store's blocking reads would stop
    # the event loop. The upload has to await the request body, and the blob route streams.
    on_the_loop = [
        r.path
        for r in _api_routes(documents.app)
        if r.path.startswith((UNSCOPED, SCOPED))
        and not r.path.endswith(("/blob", "/bundle/{rel_path:path}"))
        and inspect.iscoroutinefunction(r.endpoint)
    ]
    assert on_the_loop == []


def test_upload_goes_to_the_scope_in_the_address(tmp_path):
    # An admin: nobody else may change a shared document that is there already.
    client = _client(_store(tmp_path), user=_user(is_admin=True))
    for scope, folder, other in (
        ("user:me", tmp_path / "users" / ME, tmp_path / "shared"),
        ("shared", tmp_path / "shared", tmp_path / "users" / ME),
    ):
        name = f"{folder.name}.txt"
        res = client.put(f"/api/scopes/{scope}/docs/doc/bundle/files/{name}", content=b"new")
        assert res.status_code == 200
        assert (folder / "doc/files" / name).read_bytes() == b"new"
        assert not (other / "doc/files" / name).exists()


def test_project_scope_is_refused_without_a_database(documents):
    assert documents.get(f"/api/scopes/project:{ITEM}/docs").status_code == 403


def test_routes_without_a_scope_need_a_login(tmp_path, monkeypatch):
    provider = {"name": "test", "issuer": "https://issuer.invalid", "client_id": "client"}
    monkeypatch.setenv("PARADOC_AUTH_ENABLED", "true")
    monkeypatch.setenv("PARADOC_OIDC_PROVIDERS_JSON", json.dumps([provider]))
    app = create_app(doc_store=LocalDocStore(tmp_path))

    public = {"/api/health", "/api/info"}
    routes = [r for r in _api_routes(app) if "{scope}" not in r.path and r.path not in public]
    assert {"/api/docs", "/api/landing", "/api/library", "/api/me", "/api/admin/users"} <= {r.path for r in routes}
    assert {k: v for k, v in _statuses(app, routes).items() if v != 401} == {}


@pytest.mark.parametrize("is_admin, expected", [(False, 403), (True, 503)])
def test_admin_routes_need_an_admin(tmp_path, monkeypatch, is_admin, expected):
    async def current_user():
        return _user(is_admin)

    # `require_admin` calls `current_user` itself, so an override of the dependency does not reach it.
    monkeypatch.setattr(auth_module, "current_user", lambda request: current_user())
    app = create_app(doc_store=LocalDocStore(tmp_path))
    app.dependency_overrides[auth_module.current_user] = current_user

    routes = [r for r in _api_routes(app) if r.path.startswith("/api/admin")]
    assert routes
    # An admin gets past the check, and is then told that there is no database.
    assert {k: v for k, v in _statuses(app, routes).items() if v != expected} == {}


def test_two_apps_in_one_process_keep_their_documents_apart(tmp_path):
    for name in ("one", "two"):
        _bundle(tmp_path / name / "shared", name)
    clients = {name: _client(tmp_path / name) for name in ("one", "two")}
    for address in ("/doc/plots-index", "/doc/plots/p/figure", "/doc/tables/t"):
        for name, client in clients.items():
            assert name in client.get(f"/api/docs{address}").text


def test_page_fallback_comes_after_every_other_route(tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("the page")
    client = _client(tmp_path / "store", static_dir=static)

    assert [r.path for r in client.app.routes if r.path.startswith("/{")] == [client.app.routes[-1].path]
    assert client.get("/library").text == "the page"
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/config.js").text != "the page"


def test_api_tokens_can_be_created_listed_and_revoked(tmp_path, monkeypatch):
    rows = {}

    async def create_api_token(pool, *, user_id, name, token_hash):
        rows[ITEM] = {"id": ITEM, "user_id": user_id, "name": name, "hash": token_hash}
        return {"id": ITEM, "name": name}

    async def list_api_tokens(pool, user_id):
        return [{"id": r["id"], "name": r["name"]} for r in rows.values() if r["user_id"] == user_id]

    async def revoke_api_token(pool, *, token_id, user_id):
        return rows.pop(token_id, None) is not None

    for fake in (create_api_token, list_api_tokens, revoke_api_token):
        monkeypatch.setattr(db_module, fake.__name__, fake)
    client = _client(tmp_path, pool=object())

    created = client.post("/api/me/tokens", json={"name": "laptop"})
    assert created.status_code == 200
    assert rows[ITEM]["hash"] == hashlib.sha256(created.json()["token"].encode()).digest()
    assert client.get("/api/me/tokens").json() == {"tokens": [{"id": ITEM, "name": "laptop"}]}
    assert client.delete(f"/api/me/tokens/{ITEM}").json() == {"status": "revoked"}
    assert client.delete(f"/api/me/tokens/{ITEM}").status_code == 404


def test_admin_creates_a_project_and_becomes_its_owner(tmp_path, monkeypatch):
    members = []

    async def create_project(pool, slug, name):
        return {"id": ITEM, "slug": slug, "name": name}

    async def add_project_member(pool, project_id, user_id, role="member"):
        members.append((project_id, user_id, role))
        return True

    async def current_user():
        return _user(is_admin=True)

    monkeypatch.setattr(db_module, "create_project", create_project)
    monkeypatch.setattr(db_module, "add_project_member", add_project_member)
    monkeypatch.setattr(auth_module, "current_user", lambda request: current_user())
    client = _client(tmp_path, user=_user(is_admin=True), pool=object())

    res = client.post("/api/admin/projects", json={"slug": "first", "name": "First"})
    assert res.status_code == 201
    assert res.json() == {"id": ITEM, "slug": "first", "name": "First", "member_count": 1}
    assert members == [(ITEM, ME, "owner")]
    assert client.post("/api/admin/projects", json={"slug": "Not valid", "name": "x"}).status_code == 400
