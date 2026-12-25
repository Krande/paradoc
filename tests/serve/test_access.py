"""Who may read, upload and delete in a scope, through the HTTP app with sign-in required.

The requests carry real API tokens and nothing of the access check is replaced: the control-plane queries
run as written, against an in-memory SQLite database that stands in for the Postgres pool.
"""

import dataclasses
import datetime
import hashlib
import re
import sqlite3

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
pytest.importorskip("asyncpg")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import ThreeDData  # noqa: E402
from paradoc.docstore import DocStore  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import create_app  # noqa: E402

MEMBER = "11111111-0000-4000-8000-000000000001"
OUTSIDER = "11111111-0000-4000-8000-000000000002"
ADMIN = "11111111-0000-4000-8000-000000000003"
USERS = {"member": MEMBER, "outsider": OUTSIDER, "admin": ADMIN}

ACTIVE = "aaaaaaaa-0000-4000-8000-000000000001"
ARCHIVED = "aaaaaaaa-0000-4000-8000-000000000002"
UNKNOWN = "aaaaaaaa-0000-4000-8000-000000000003"

DOC = "doc"
FILE = f"docs/{DOC}/files/a.txt"

SCHEMA = """
CREATE TABLE users (id TEXT PRIMARY KEY, oidc_iss TEXT, oidc_sub TEXT, display_name TEXT, email TEXT,
                    last_seen_at TEXT, admin_email TEXT, UNIQUE (oidc_iss, oidc_sub));
CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, shelf_base_url TEXT,
                       created_at TEXT DEFAULT CURRENT_TIMESTAMP, archived_at TEXT);
CREATE TABLE project_members (project_id TEXT, user_id TEXT, role TEXT DEFAULT 'member',
                              added_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (project_id, user_id));
CREATE TABLE api_tokens (id TEXT PRIMARY KEY, user_id TEXT, name TEXT, token_hash BLOB UNIQUE,
                         created_at TEXT DEFAULT CURRENT_TIMESTAMP, last_used_at TEXT, revoked_at TEXT);
"""


class SqlitePool:
    """The few asyncpg pool methods the server uses, running its Postgres SQL on SQLite."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def run(self, sql, *args):
        sql = re.sub(r"\$(\d+)(::uuid)?", r"?\1", sql).replace("NOW()", "CURRENT_TIMESTAMP")
        rows = [dict(r) for r in self.db.execute(sql, args).fetchall()]
        for row in rows:
            for name, value in row.items():
                if name.endswith("_at") and value is not None:
                    row[name] = datetime.datetime.fromisoformat(value)
        return rows

    async def fetch(self, sql, *args):
        return self.run(sql, *args)

    async def fetchrow(self, sql, *args):
        return next(iter(self.run(sql, *args)), None)

    async def execute(self, sql, *args):
        self.run(sql, *args)


class MemoryStore(DocStore):
    """One document per scope; the bytes of every asset name the scope they belong to."""

    def __init__(self, scopes):
        self.docs = {prefix: {DOC: f"content of {prefix}".encode()} for prefix in scopes}
        self.sha256 = None  # overrides the hash recorded for the 3D blob

    def _get(self, doc_id, scope):
        return self.docs.get(scope.prefix(), {}).get(doc_id)

    def list_doc_ids(self, scope=None):
        return sorted(self.docs.get(scope.prefix() if scope else "shared", {}))

    def get_table(self, doc_id, key, *, scope=None):
        return None

    def get_plot(self, doc_id, key, *, scope=None):
        return None

    def get_file_bytes(self, doc_id, rel_path, *, scope=None):
        return self._get(doc_id, scope)

    def get_three_d_poster(self, doc_id, key, *, scope=None):
        return self._get(doc_id, scope)

    def get_three_d_fea_artefact(self, doc_id, key, filename, *, scope=None):
        return self._get(doc_id, scope)

    def get_three_d_meta(self, doc_id, key, *, scope=None):
        data = self._get(doc_id, scope)
        if data is None:
            return None
        sha256 = hashlib.sha256(data).hexdigest() if self.sha256 is None else self.sha256
        return ThreeDData(key=key, glb_path="a.glb", sha256=sha256, size=len(data), source_type="test")

    async def open_binary(self, doc_id, key, *, scope=None, chunk_size=1024):
        async def chunks():
            yield self._get(doc_id, scope)

        return chunks()

    def put_bundle_file(self, doc_id, rel_path, data, *, scope=None):
        self.docs.setdefault(scope.prefix(), {})[doc_id] = data

    def delete_doc(self, doc_id, *, scope=None):
        return 1 if self.docs.get(scope.prefix(), {}).pop(doc_id, None) is not None else 0


class Server:
    def __init__(self, auth_enabled=True):
        prefixes = ["shared", *(f"users/{u}" for u in USERS.values()), *(f"projects/{p}" for p in (ACTIVE, ARCHIVED))]
        self.store = MemoryStore(prefixes)
        self.pool = SqlitePool()
        for name, uid in USERS.items():
            email = f"{name}@example.com"
            self.pool.run("INSERT INTO users VALUES ($1, 'test', $2, $2, $3, NULL, $3)", uid, name, email)
            digest = hashlib.sha256(f"paradoc_{name}".encode()).digest()
            self.pool.run("INSERT INTO api_tokens (id, user_id, token_hash) VALUES ($1, $2, $3)", name, uid, digest)
        for pid, slug in ((ACTIVE, "active"), (ARCHIVED, "archived")):
            self.pool.run("INSERT INTO projects (id, slug, name) VALUES ($1, $2, $2)", pid, slug)
            self.pool.run("INSERT INTO project_members (project_id, user_id) VALUES ($1, $2)", pid, MEMBER)

        self.app = create_app(doc_store=self.store)
        if auth_enabled:
            provider = auth_module.ProviderConfig("test", "https://issuer.invalid", "client", "client")
            admins = frozenset({"admin@example.com"})
            auth_module.install(self.app, auth_module.AuthConfig(True, (provider,), admin_emails=admins))
        # The lifespan doesn't run (TestClient isn't a context manager here), so this pool stays.
        self.app.state.db_pool = self.pool
        self.client = TestClient(self.app)

    def request(self, method, path, user=None, headers=None, **kwargs):
        headers = dict(headers or {})
        if user is not None:
            headers["Authorization"] = f"Bearer paradoc_{user}"
        return self.client.request(method, path, headers=headers, **kwargs)

    def get(self, path, user=None, **kwargs):
        return self.request("GET", path, user, **kwargs)

    def archive(self, project_id):
        assert self.request("DELETE", f"/api/admin/projects/{project_id}", "admin").status_code == 204

    def scoped_routes(self):
        """(method, path below the scope) of every route the app has for a scope."""
        out = []
        for route in self.app.routes:
            path = getattr(route, "path", "")
            if path.startswith("/api/scopes/{scope}/"):
                path = path.removeprefix("/api/scopes/{scope}/").replace("{doc_id}", DOC).replace("{idx}", "0")
                out += [(method, re.sub(r"\{[^}]*\}", "a.txt", path)) for method in sorted(route.methods)]
        return out


@pytest.fixture
def server(monkeypatch):
    for name in ("PARADOC_AUTH_ENABLED", "PARADOC_OIDC_PROVIDERS_JSON", "PARADOC_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    server = Server()
    server.archive(ARCHIVED)
    return server


def _assert_closed(server, scope, user, status):
    routes = server.scoped_routes()
    assert {"GET", "PUT", "DELETE"} <= {method for method, _ in routes}
    before = {prefix: dict(docs) for prefix, docs in server.store.docs.items()}
    answers = set()
    for method, path in routes:
        res = server.request(method, f"/api/scopes/{scope}/{path}", user, content=b"new" if method == "PUT" else None)
        assert res.status_code == status, (method, path)
        answers.add(res.text)
    assert server.store.docs == before
    return answers


@pytest.mark.parametrize("scope", ["project:active", f"project:{ACTIVE}", "user:me"])
def test_a_member_and_an_owner_read_upload_and_delete(server, scope):
    prefix = f"users/{MEMBER}" if scope == "user:me" else f"projects/{ACTIVE}"
    base = f"/api/scopes/{scope}"
    assert server.get(f"{base}/docs", "member").json()["docs"] == [DOC]
    assert server.get(f"{base}/{FILE}", "member").text == f"content of {prefix}"
    assert server.request("PUT", f"{base}/docs/new/bundle/a.txt", "member", content=b"new").status_code == 200
    assert server.store.docs[prefix]["new"] == b"new"
    assert server.request("DELETE", f"{base}/docs/new", "member").status_code == 200
    assert "new" not in server.store.docs[prefix]


@pytest.mark.parametrize("scope", ["shared", "user:me", "project:active", f"project:{ACTIVE}"])
@pytest.mark.parametrize("user", [None, "nobody"])
def test_no_or_a_wrong_token_opens_nothing(server, scope, user):
    _assert_closed(server, scope, user, 401)


@pytest.mark.parametrize("scope", ["project:active", f"project:{ACTIVE}"])
@pytest.mark.parametrize("user", ["outsider", "admin"])
def test_a_project_is_closed_to_non_members(server, scope, user):
    _assert_closed(server, scope, user, 403)


def test_a_removed_member_is_locked_out(server):
    url = f"/api/admin/projects/{ACTIVE}/members/{MEMBER}"
    assert server.request("DELETE", url, "outsider").status_code == 403
    assert server.request("DELETE", url, "admin").status_code == 204
    _assert_closed(server, f"project:{ACTIVE}", "member", 403)


def test_a_personal_scope_is_the_callers_own(server):
    assert server.get(f"/api/scopes/user:me/{FILE}", "member").text == f"content of users/{MEMBER}"
    assert server.get(f"/api/scopes/user:me/{FILE}", "outsider").text == f"content of users/{OUTSIDER}"
    _assert_closed(server, f"user:{MEMBER}", "outsider", 400)


def test_an_archived_project_answers_like_an_unknown_one(server):
    scopes = ["project:archived", f"project:{ARCHIVED}", "project:unknown", f"project:{UNKNOWN}"]
    answers = [_assert_closed(server, scope, "member", 403) for scope in scopes]
    assert all(a == answers[0] and len(a) == 1 for a in answers)


def test_an_archived_project_is_not_listed_but_stays_manageable(server):
    refs = [s["ref"] for s in server.get("/api/library", "member").json()["scopes"]]
    assert refs == ["user:me", "shared", "project:active"]
    assert [p["slug"] for p in server.get("/api/landing", "member").json()["projects"]] == ["active"]

    projects = server.get("/api/admin/projects", "admin").json()["projects"]
    assert {p["slug"]: p["archived_at"] is not None for p in projects} == {"active": False, "archived": True}
    members = server.get(f"/api/admin/projects/{ARCHIVED}/members", "admin").json()["members"]
    assert [m["user_id"] for m in members] == [MEMBER]
    renamed = server.request("PATCH", f"/api/admin/projects/{ARCHIVED}", "admin", json={"name": "Renamed"})
    assert renamed.json()["name"] == "Renamed"


# ── What a cache may keep ────────────────────────────────────────────

ASSETS = [f"docs/{DOC}/{p}" for p in ("files/a.txt", "3d/fig/poster", "3d/fig/fea/a.bin", "3d/fig/blob")]
SCOPES = ["/api/scopes/user:me", "/api/scopes/project:active", f"/api/scopes/project:{ACTIVE}", "/api/scopes/shared"]


@pytest.mark.parametrize("asset", ASSETS)
@pytest.mark.parametrize("base", [*SCOPES, "/api"])
def test_with_sign_in_an_asset_is_private_and_asked_for_again(server, base, asset):
    url = f"{base}/{asset}"
    first = server.get(url, "member")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, no-cache"

    etag = first.headers["etag"]
    for sent in (etag, f"W/{etag}", f'"other", {etag}'):
        again = server.get(url, "member", headers={"If-None-Match": sent})
        assert (again.status_code, again.content) == (304, b"")
        assert again.headers["cache-control"] == "private, no-cache"
        assert again.headers["etag"] == etag

    # Knowing the ETag doesn't replace the token.
    assert server.get(url, headers={"If-None-Match": etag}).status_code == 401


@pytest.mark.parametrize("asset", ASSETS)
def test_an_etag_gives_nothing_to_another_user_or_after_archiving(server, asset):
    personal = f"/api/scopes/user:me/{asset}"
    etag = server.get(personal, "member").headers["etag"]
    other = server.get(personal, "outsider", headers={"If-None-Match": etag})
    assert (other.status_code, other.text) == (200, f"content of users/{OUTSIDER}")

    project = f"/api/scopes/project:{ACTIVE}/{asset}"
    etag = server.get(project, "member").headers["etag"]
    assert server.get(project, "outsider", headers={"If-None-Match": etag}).status_code == 403
    server.archive(ACTIVE)
    assert server.get(project, "member", headers={"If-None-Match": etag}).status_code == 403


@pytest.mark.parametrize("asset", ASSETS)
def test_a_changed_asset_is_sent_again(server, asset):
    url = f"/api/scopes/user:me/{asset}"
    etag = server.get(url, "member").headers["etag"]
    server.store.docs[f"users/{MEMBER}"][DOC] = b"changed"
    res = server.get(url, "member", headers={"If-None-Match": etag})
    assert (res.status_code, res.content) == (200, b"changed")
    assert res.headers["etag"] != etag


def test_a_blob_without_a_recorded_hash_is_never_taken_as_unchanged(server):
    # The empty ETag is the same for every such blob, whoever it belongs to.
    server.store.sha256 = ""
    url = f"/api/scopes/user:me/docs/{DOC}/3d/fig/blob"
    etag = server.get(url, "member").headers["etag"]
    res = server.get(url, "outsider", headers={"If-None-Match": etag})
    assert (res.status_code, res.text) == (200, f"content of users/{OUTSIDER}")


@pytest.mark.parametrize("asset", ASSETS)
def test_without_sign_in_the_headers_allow_any_cache(monkeypatch, asset):
    monkeypatch.delenv("PARADOC_AUTH_ENABLED", raising=False)
    res = Server(auth_enabled=False).get(f"/api/{asset}")
    is_blob = asset.endswith("/blob")
    assert res.headers["cache-control"] == (
        "public, max-age=31536000, immutable" if is_blob else "public, max-age=3600"
    )
    assert ("etag" in res.headers) == is_blob


class _Claims:
    """Stands in for the check of a sign-in token: every such token carries these claims."""

    def __init__(self, provider):
        self.provider = provider
        self.claims = {}

    async def verify(self, token):
        return self.claims, self.provider


@pytest.fixture
def sign_in(server):
    """Signs the member in with the given claims; returns what the server says of them."""
    provider = auth_module.ProviderConfig("test", "test", "client", "client")
    server.app.state.auth_verifier = _Claims(provider)

    def _sign_in(**claims):
        server.app.state.auth_verifier.claims = {"sub": "member", **claims}
        return server.client.get("/api/me", headers={"Authorization": "Bearer signed-in"}).json()

    return _sign_in


@pytest.mark.parametrize(
    "claims, is_admin",
    [
        ({"email": "Admin@Example.com"}, True),
        ({"email": "admin@example.com", "email_verified": True}, True),
        ({"email": "admin@example.com", "email_verified": False}, False),
        ({"email": "admin@example.com", "email_verified": "false"}, False),
        ({"preferred_username": "admin@example.com"}, False),
        ({"email": "other@example.com", "preferred_username": "admin@example.com"}, False),
        ({"email": ["admin@example.com"]}, False),
        ({}, False),
    ],
)
def test_an_api_token_is_admin_only_where_signing_in_is(server, sign_in, claims, is_admin):
    me = sign_in(**claims)
    by_token = server.get("/api/me", "member").json()
    assert (me["is_admin"], by_token["is_admin"]) == (is_admin, is_admin)
    assert by_token["email"] == me["email"]
    assert server.get("/api/admin/users", "member").status_code == (200 if is_admin else 403)


def test_every_sign_in_renews_the_address_that_gives_admin_rights(server, sign_in):
    def by_token():
        return server.get("/api/me", "member").json()["is_admin"]

    sign_in(email="admin@example.com")
    assert by_token()
    sign_in(email="admin@example.com", email_verified=False)
    assert not by_token()
    sign_in(email="admin@example.com", email_verified=True)
    assert by_token()
    sign_in()
    assert not by_token()


def test_a_user_from_before_the_address_was_stored_has_no_admin_token(server):
    assert server.get("/api/me", "admin").json()["is_admin"]
    server.pool.run("UPDATE users SET admin_email = NULL")
    me = server.get("/api/me", "admin").json()
    assert (me["email"], me["is_admin"]) == ("admin@example.com", False)


def test_an_address_taken_off_the_list_ends_admin_tokens_at_once(server):
    assert server.get("/api/admin/users", "admin").status_code == 200
    config = server.app.state.auth_config
    server.app.state.auth_config = dataclasses.replace(config, admin_emails=frozenset())
    assert server.get("/api/admin/users", "admin").status_code == 403
