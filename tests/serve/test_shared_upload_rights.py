"""Uploads into the shared scope: every signed-in user may add a new document and, for an hour, repeat that upload.

Any other existing document is overwritten by admins only.
"""

from __future__ import annotations

import errno
import json
import os
import pathlib
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import (
    TimeoutError as StillRunning,  # its own class in Python 3.10
)
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import DbManager, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore, base  # noqa: E402
from paradoc.docstore.scope import Scope  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import db as db_module  # noqa: E402
from paradoc.serve.app import create_app  # noqa: E402

RESOLVE_API_TOKEN = auth_module._resolve_api_token
PROJECT = "aaaaaaaa-0000-4000-8000-000000000001"


def _user(name: str, number: int, is_admin: bool = False):
    return auth_module.User(
        id=f"11111111-0000-4000-8000-{number:012d}",
        iss="test",
        subject=name,
        email=f"{name}@example.com",
        display_name=name,
        groups=frozenset(),
        is_admin=is_admin,
    )


USERS = {
    "paradoc_one": _user("one", 1),
    "paradoc_two": _user("two", 2),
    "paradoc_admin": _user("admin", 3, is_admin=True),
}


def _local_store(tmp_path):
    return LocalDocStore(tmp_path / "store")


def _s3_store(tmp_path):
    pytest.importorskip("obstore")
    from obstore.store import MemoryStore

    from paradoc.docstore.s3 import S3DocStore

    store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="us-east-1", cache_dir=tmp_path / "cache")
    store._store = MemoryStore()
    return store


@pytest.fixture(params=[_local_store, _s3_store], ids=["local", "s3"])
def store(request, tmp_path):
    return request.param(tmp_path)


@pytest.fixture
def app(store, monkeypatch):
    """The app with sign-in enabled; API tokens are looked up in USERS instead of a database."""
    provider = {"name": "test", "issuer": "https://issuer.invalid", "client_id": "test"}
    monkeypatch.setenv("PARADOC_AUTH_ENABLED", "true")
    monkeypatch.setenv("PARADOC_OIDC_PROVIDERS_JSON", json.dumps([provider]))
    monkeypatch.setenv("PARADOC_MAX_UPLOAD_MB", "8")

    async def resolve(request, token):
        return USERS.get(token)

    async def is_member(pool, *, project_id, user_id):
        return project_id == PROJECT

    monkeypatch.setattr(auth_module, "_resolve_api_token", resolve)
    monkeypatch.setattr(db_module, "is_project_member", is_member)
    app = create_app(doc_store=store)
    app.state.db_pool = object()
    return app


def _client(app, name: str) -> TestClient:
    return TestClient(app, headers={"Authorization": f"Bearer paradoc_{name}"})


def _put(client, doc_id: str, rel: str, body: bytes = b"{}", scope: str = "shared"):
    return client.put(f"/api/scopes/{scope}/docs/{doc_id}/bundle/{rel}", content=body)


def _files(store, doc_id: str, scope=None) -> list[str]:
    return [f.rel_path for f in store.list_bundle_files(doc_id, scope=scope)]


BUNDLE = {
    "manifest.json": b'{"paradoc_version": "0", "doc_id": "doc"}',
    "assets/presets.json": b'{"v": 1}',
    "static/manifest.json": b'{"v": 1}',
    "static/tables.json": b'{"v": 1}',
}


def _publish(client, doc_id: str = "doc", scope: str = "shared"):
    for rel, body in BUNDLE.items():
        res = _put(client, doc_id, rel, body, scope)
        assert res.status_code == 200, res.text


def _assert_untouched(app, store, doc_id: str = "doc"):
    one = _client(app, "one")
    for docs in ("/api/docs", "/api/scopes/shared/docs"):
        assert one.get(f"{docs}/{doc_id}/manifest").content == b'{"v": 1}'
        assert one.get(f"{docs}/{doc_id}/tables").content == b'{"v": 1}'
        listed = one.get(f"{docs}/{doc_id}/manifest/files").json()
        assert {f["path"] if "path" in f else f["rel_path"] for f in listed["files"]} == set(BUNDLE)
    assert _files(store, doc_id) == sorted(BUNDLE)


def test_needs_sign_in(app, store):
    assert _put(TestClient(app), "doc", "manifest.json").status_code == 401
    assert _files(store, "doc") == []


def test_user_adds_a_new_document_of_several_files(app, store):
    _publish(_client(app, "one"))
    _assert_untouched(app, store)


CLAIM = ".upload-claim.json"


@pytest.fixture
def clock(monkeypatch):
    """The time the upload hour is counted with; ``clock.now`` is set by the test."""
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(base, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def _claim(store, doc_id: str = "doc"):
    """The stored claim, read past the store's own methods."""
    if isinstance(store, LocalDocStore):
        path = store.root / "shared" / doc_id / CLAIM
        return path.read_bytes() if path.exists() else None
    try:
        return bytes(store._store.get(f"shared/{doc_id}/{CLAIM}").bytes())
    except FileNotFoundError:
        return None


def _write_claim(store, data: bytes, doc_id: str = "doc"):
    if isinstance(store, LocalDocStore):
        (store.root / "shared" / doc_id / CLAIM).write_bytes(data)
    else:
        store._store.put(f"shared/{doc_id}/{CLAIM}", data)


def _assert_refused(app, name: str, doc_id: str = "doc"):
    for rel in (*BUNDLE, "files/extra.txt"):
        res = _put(_client(app, name), doc_id, rel, b'{"v": 2}')
        assert res.status_code == 403, rel
        assert "another document id" in res.json()["detail"]
        assert "admin" in res.json()["detail"]


def _database(tmp_path, caption: str, **row) -> bytes:
    path = tmp_path / f"{caption}.sqlite"
    db = DbManager(path)
    values = {"glb_path": "assets/3d/fig.glb", "sha256": "0", "size": 1, "source_type": "test", **row}
    db.add_three_d(ThreeDData(key="fig", caption=caption, **values))
    db.close()
    return path.read_bytes()


def test_other_user_cannot_overwrite(app, store):
    _publish(_client(app, "one"))
    _assert_refused(app, "two")
    _assert_untouched(app, store)


def test_uploader_repeats_a_whole_upload(app, store, clock):
    _publish(_client(app, "one"))
    claim = _claim(store)
    clock.now += 3000
    _publish(_client(app, "one"))
    _assert_untouched(app, store)
    assert claim is not None and _claim(store) == claim


def test_uploader_repeats_an_interrupted_upload(app, store):
    one = _client(app, "one")
    for rel in list(BUNDLE)[:2]:
        assert _put(one, "doc", rel, b'{"v": 0}').status_code == 200
    _publish(one)
    _assert_untouched(app, store)


def test_uploader_replaces_a_file_and_the_database(app, store, tmp_path):
    one = _client(app, "one")
    _publish(one)
    assert _put(one, "doc", "static/manifest.json", b'{"v": 2}').status_code == 200
    for caption in ("first", "second"):
        assert _put(one, "doc", "paradoc.sqlite", _database(tmp_path, caption)).status_code == 200
        # Reading it opens the connection that the next upload has to drop.
        assert one.get("/api/docs/doc/3d/fig/meta").json()["caption"] == caption
    assert one.get("/api/docs/doc/manifest").json() == {"v": 2}


def test_uploader_is_known_by_id_not_by_name_or_email(app, store, monkeypatch):
    _publish(_client(app, "one"))
    monkeypatch.setitem(USERS, "paradoc_same_id", replace(USERS["paradoc_one"], email="x@example.com", subject="x"))
    monkeypatch.setitem(USERS, "paradoc_same_email", replace(USERS["paradoc_one"], id=USERS["paradoc_two"].id))
    assert _put(_client(app, "same_id"), "doc", "manifest.json", BUNDLE["manifest.json"]).status_code == 200
    _assert_refused(app, "same_email")
    _assert_untouched(app, store)


def test_the_hour_counts_from_the_first_file(app, store, clock):
    one = _client(app, "one")
    _publish(one)
    claim = _claim(store)
    clock.now += 3599
    _publish(one)
    _assert_refused(app, "two")
    assert _claim(store) == claim
    clock.now += 1
    _assert_refused(app, "one")
    assert _claim(store) == claim
    _assert_untouched(app, store)


def test_document_without_a_claim_is_refused(app, store):
    for rel, body in BUNDLE.items():
        store.put_bundle_file("doc", rel, body)
    _assert_refused(app, "one")
    _assert_untouched(app, store)
    assert _claim(store) is None


@pytest.mark.parametrize("claim", [b"", b"\xff", b"{", b"[]", b"{}", b'{"owner": null, "started_at": "x"}'])
def test_unreadable_claim_is_refused(app, store, claim):
    _publish(_client(app, "one"))
    _write_claim(store, claim)
    _assert_refused(app, "one")
    _assert_untouched(app, store)


# Addresses below a bundle that no store can keep a file at.
UNSTORABLE = {
    "bundle": "%2E",
    "bundle-with-slash": "%2E/",
    "bundle-from-below": "a/%2E%2E",
    "nul": "a%00b",
    "too-long": "n" * 1100,
    "too-long-in-a-new-folder": "a/" + "n" * 1100,
}
unstorable = pytest.mark.parametrize("rel", UNSTORABLE.values(), ids=UNSTORABLE.keys())
local_only = pytest.mark.parametrize("store", [_local_store], indirect=True, ids=["local"])


@unstorable
@pytest.mark.parametrize("name", ["one", "admin"])
def test_path_that_names_no_file_does_not_take_a_free_id(app, store, rel, name):
    assert _put(_client(app, name), "doc", rel).status_code == 400
    assert _claim(store) is None
    _publish(_client(app, "two"))
    _assert_untouched(app, store)


def _assert_refused_without_a_trace(app, store, name, rel):
    _publish(_client(app, "one"))
    claim = _claim(store)
    assert _put(_client(app, name), "doc", rel).status_code == 400
    assert claim is not None and _claim(store) == claim
    _publish(_client(app, "one"))
    _assert_untouched(app, store)


@unstorable
@pytest.mark.parametrize("name", ["one", "admin"])
def test_path_that_names_no_file_does_not_end_the_uploaders_time(app, store, rel, name):
    _assert_refused_without_a_trace(app, store, name, rel)


@local_only
@pytest.mark.parametrize("rel", ["static", "static/", "manifest.json/x", "manifest.json/x/y", "a/" + "n" * 300])
@pytest.mark.parametrize("name", ["one", "admin"])
def test_path_that_the_folder_has_no_room_for_does_not_end_the_uploaders_time(app, store, rel, name):
    """An existing folder, a path through a file, and a name only a file system finds too long."""
    _assert_refused_without_a_trace(app, store, name, rel)


def test_first_file_that_fails_to_be_stored_leaves_the_id_free(app, store, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_bundle_file", fail)
        with pytest.raises(OSError, match="no space"):
            _put(_client(app, "one"), "doc", "manifest.json")
    assert _claim(store) is None
    _publish(_client(app, "two"))
    _assert_untouched(app, store)


@local_only
def test_first_file_that_is_cut_off_leaves_the_id_free(app, store, monkeypatch):
    write = pathlib.Path.write_bytes

    def write_half(self, data):
        write(self, data[: len(data) // 2])
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "write_bytes", write_half)
        with pytest.raises(OSError, match="no space"):
            _put(_client(app, "one"), "doc", "a/b.txt", b"1234")
    assert _claim(store) is None and _files(store, "doc") == []
    # Neither is the folder left, which would refuse a file of its name.
    assert _put(_client(app, "two"), "doc", "a").status_code == 200


def test_failed_first_file_keeps_the_claim_when_another_file_is_stored(app, store, monkeypatch):
    put = store.put_bundle_file

    def store_another_and_fail(doc_id, rel_path, data, *, scope):
        put(doc_id, "static/tables.json", b"{}", scope=scope)
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_bundle_file", store_another_and_fail)
        with pytest.raises(OSError, match="no space"):
            _put(_client(app, "one"), "doc", "manifest.json")
    assert _files(store, "doc") == ["static/tables.json"]
    _assert_refused(app, "two")
    _publish(_client(app, "one"))


@pytest.mark.parametrize("name", ["one", "admin"])
@pytest.mark.parametrize("scope", ["shared", "user:me"])
def test_document_id_with_a_backslash_is_refused(app, store, scope, name):
    client = _client(app, name)
    if scope == "shared":
        _publish(_client(app, "one"))
    else:
        _publish(client, scope=scope)
    claim = _claim(store)
    assert _put(client, "doc%5Cstatic", "manifest.json", b'{"v": 2}', scope).status_code == 400
    folder = Scope.shared() if scope == "shared" else Scope.user(USERS[f"paradoc_{name}"].id)
    assert _files(store, "doc\\static", folder) == []
    assert _files(store, "doc", folder) == sorted(BUNDLE)
    assert client.get(f"/api/scopes/{scope}/docs/doc/manifest").json() == {"v": 1}
    if scope == "shared":
        assert claim is not None and _claim(store) == claim
        _publish(_client(app, "one"))


@pytest.mark.parametrize("files", [BUNDLE, {}], ids=["with-files", "claim-only"])
@pytest.mark.parametrize("repair", ["upload", "delete"])
def test_admin_repairs_a_claim_left_empty_by_a_crash(app, store, repair, files):
    if files:
        _publish(_client(app, "one"))
    elif isinstance(store, LocalDocStore):
        (store.root / "shared" / "doc").mkdir(parents=True)
    _write_claim(store, b"")
    admin = _client(app, "admin")
    for name in ("one", "two"):
        res = _put(_client(app, name), "doc", "manifest.json")
        assert res.status_code == 403
        assert "is damaged" in res.json()["detail"] and "admin can repair" in res.json()["detail"]
    if repair == "upload":
        _publish(admin)
        _assert_refused(app, "one")
        assert "is damaged" not in _put(_client(app, "one"), "doc", "manifest.json").json()["detail"]
        _assert_untouched(app, store)
        assert admin.delete("/api/scopes/shared/docs/doc").status_code == 200
    else:
        res = admin.delete("/api/scopes/shared/docs/doc")
        assert (res.status_code, res.json()["files"]) == (200, len(files) or 1)
    assert admin.delete("/api/scopes/shared/docs/doc").status_code == 404
    _publish(_client(app, "two"))
    _assert_untouched(app, store)


@pytest.fixture
def refuse_claim(monkeypatch):
    """Refuse to open the claim file, as Windows does while another process has it open or removes it."""
    refused = []
    original = pathlib.Path.open

    def set_number(number: int):
        def refusing(self, mode="r", *args, **kwargs):
            if self.name == CLAIM and len(refused) < number:
                refused.append(mode)
                raise PermissionError(13, "Access is denied", str(self))
            return original(self, mode, *args, **kwargs)

        refused.clear()
        monkeypatch.setattr(pathlib.Path, "open", refusing)
        return refused

    return set_number


@pytest.mark.parametrize("store", [_local_store], indirect=True, ids=["local"])
def test_a_claim_that_is_refused_for_a_moment_is_tried_again(app, store, refuse_claim):
    refused = refuse_claim(2)
    store._write_upload_claim("doc", b"{}", Scope.shared(), create=True)
    assert refused == ["xb", "xb"]
    refused = refuse_claim(2)
    assert store._read_upload_claim("doc", Scope.shared()) == b"{}"
    assert len(refused) == 2
    refused = refuse_claim(2)
    store._write_upload_claim("doc", b"[]", Scope.shared(), create=False)
    assert refused == ["wb", "wb"]
    assert _claim(store) == b"[]"

    # The same over the routes.
    assert _client(app, "admin").delete("/api/scopes/shared/docs/doc").status_code == 200
    for name in ("one", "one", "admin"):
        refused = refuse_claim(2)
        assert _put(_client(app, name), "doc", "manifest.json", BUNDLE["manifest.json"]).status_code == 200
        assert len(refused) == 2
    _assert_refused(app, "one")


@pytest.mark.parametrize("store", [_local_store], indirect=True, ids=["local"])
def test_a_claim_that_could_not_be_written_is_not_left_empty(app, store, monkeypatch):
    original = pathlib.Path.open

    class Full:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.fh.close()

        def write(self, data):
            raise OSError(28, "No space left on device")

    def opened(self, mode="r", *args, **kwargs):
        fh = original(self, mode, *args, **kwargs)
        return Full(fh) if mode == "xb" else fh

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "open", opened)
        res = _put(_client(app, "one"), "doc", "manifest.json")
    assert res.status_code == 507
    assert "manifest.json" in res.json()["detail"]
    assert _claim(store) is None
    assert [p for p in store.root.rglob("*") if p.is_file()] == []
    _publish(_client(app, "two"))


def test_a_delete_during_an_upload_waits_for_the_file(app, store, monkeypatch):
    """The file being stored goes with the document, instead of staying behind without a claim."""
    storing, go_on, deleting = threading.Event(), threading.Event(), threading.Event()
    put, delete = store.put_bundle_file, store.delete_doc

    def held_put(*args, **kwargs):
        storing.set()
        assert go_on.wait(20)
        return put(*args, **kwargs)

    def seen_delete(*args, **kwargs):
        deleting.set()
        return delete(*args, **kwargs)

    monkeypatch.setattr(store, "put_bundle_file", held_put)
    monkeypatch.setattr(store, "delete_doc", seen_delete)
    with ThreadPoolExecutor(2) as pool:
        upload = pool.submit(_put, _client(app, "one"), "doc", "manifest.json")
        assert storing.wait(20)
        removal = pool.submit(_client(app, "admin").delete, "/api/scopes/shared/docs/doc")
        try:
            assert deleting.wait(20)
            with pytest.raises(StillRunning):
                removal.result(0.3)
        finally:
            go_on.set()
        assert upload.result(20).status_code == 200
        assert removal.result(20).json()["files"] == 1
    assert _files(store, "doc") == [] and _claim(store) is None
    # The id is free: another user can take it.
    assert _put(_client(app, "two"), "doc", "manifest.json").status_code == 200


class FileAccesses:
    """Counts the looks at files of a document and does something before a chosen one."""

    def __init__(self, monkeypatch, folder):
        self.count, self.chosen, self.act = 0, None, None

        def wrap(owner, name):
            original = getattr(owner, name)

            def counted(path, *args, **kwargs):
                if isinstance(path, (str, pathlib.Path)) and pathlib.Path(folder) in (
                    pathlib.Path(path),
                    *pathlib.Path(path).parents,
                ):
                    number, self.count = self.count, self.count + 1
                    if number == self.chosen:
                        self.act()
                return original(path, *args, **kwargs)

            monkeypatch.setattr(owner, name, counted)

        for name in ("stat", "lstat", "open"):
            wrap(pathlib.Path, name)
        wrap(os, "scandir")

    def start(self, chosen=None, act=None):
        self.count, self.chosen, self.act = 0, chosen, act


@pytest.mark.parametrize("store", [_local_store], indirect=True, ids=["local"])
@pytest.mark.parametrize("claimed", [True, False], ids=["claimed", "unclaimed"])
@pytest.mark.parametrize("change", ["deleted", "refused"])
def test_a_check_survives_a_change_before_any_look_at_a_file(store, tmp_path, monkeypatch, change, claimed):
    """The document is deleted by another process, or Windows refuses a file for a moment."""
    shared, owner = Scope.shared(), USERS["paradoc_one"].id
    folder = tmp_path / "store" / "shared" / "doc"
    source = tmp_path / "source"
    (source / "files" / "sub").mkdir(parents=True)
    (source / "files" / "sub" / "a.txt").write_bytes(b"a")
    claim = json.dumps({"owner": owner, "started_at": time.time()}).encode()
    if claimed:
        (source / CLAIM).write_bytes(claim)
    folder.parent.mkdir(parents=True)

    def refuse():
        raise PermissionError(13, "Access is denied")

    accesses = FileAccesses(monkeypatch, folder)

    def check(chosen=None):
        accesses.start()
        shutil.rmtree(folder, ignore_errors=True)
        shutil.copytree(source, folder)
        accesses.start(chosen, refuse if change == "refused" else lambda: shutil.rmtree(folder))
        try:
            return store.check_upload("doc", "files/sub/b.txt", owner, scope=shared)
        except base.DocExistsError:
            return "exists"

    expected = claim if claimed else "exists"
    assert check() == expected
    calls = accesses.count
    assert calls > 3
    for number in range(calls):
        found = check(number)
        assert found == expected or (change == "deleted" and found is None), f"look {number} of {calls}"


@pytest.mark.parametrize("store", [_local_store], indirect=True, ids=["local"])
def test_a_document_deleted_by_another_process_has_no_claim_to_end(app, store, tmp_path, monkeypatch):
    _publish(_client(app, "one"))
    read = store._read_upload_claim

    def read_then_deleted(*args):
        raw = read(*args)
        shutil.rmtree(tmp_path / "store" / "shared" / "doc")
        return raw

    monkeypatch.setattr(store, "_read_upload_claim", read_then_deleted)
    assert _put(_client(app, "admin"), "doc", "files/a.txt").status_code == 200
    assert _files(store, "doc") == ["files/a.txt"] and _claim(store) is None


def test_an_upload_during_a_delete_waits_for_its_end(app, store, monkeypatch):
    """A document whose claim is deleted, but not yet all its files, is not taken for a finished one."""
    _publish(_client(app, "one"))
    half, go_on, looked = threading.Event(), threading.Event(), threading.Event()
    delete, has_files = store.delete_doc, store._has_files

    def slow_delete(doc_id, *, scope):
        with store._alone(doc_id, scope):
            if isinstance(store, LocalDocStore):
                (store.root / "shared" / doc_id / CLAIM).unlink()
            else:
                store._store.delete(f"shared/{doc_id}/{CLAIM}")
            half.set()
            assert go_on.wait(20)
            return delete(doc_id, scope=scope)

    def seen_look(*args):
        found = has_files(*args)
        looked.set()
        return found

    monkeypatch.setattr(store, "delete_doc", slow_delete)
    monkeypatch.setattr(store, "_has_files", seen_look)
    with ThreadPoolExecutor(2) as pool:
        removal = pool.submit(_client(app, "admin").delete, "/api/scopes/shared/docs/doc")
        try:
            assert half.wait(20)
            upload = pool.submit(_put, _client(app, "two"), "doc", "manifest.json")
            assert looked.wait(20)
            with pytest.raises(StillRunning):
                upload.result(0.3)
        finally:
            go_on.set()
        assert removal.result(20).status_code == 200
        assert upload.result(20).status_code == 200
    assert _files(store, "doc") == ["manifest.json"]


@pytest.mark.parametrize(
    "admin_email, status", [("admin@example.com", 200), (None, 403), ("x@example.com", 403)], ids=str
)
def test_token_of_an_admin_overwrites_only_with_the_accepted_address(app, store, monkeypatch, admin_email, status):
    """``email`` is the address shown for the user, ``admin_email`` the one that gives admin rights."""
    _publish(_client(app, "one"))
    row = {"id": "u", "oidc_iss": "test", "oidc_sub": "u", "email": "admin@example.com", "display_name": "u"}

    async def resolve(pool, digest):
        return {**row, "admin_email": admin_email}

    monkeypatch.setattr(auth_module, "_resolve_api_token", RESOLVE_API_TOKEN)
    monkeypatch.setattr(db_module, "resolve_api_token", resolve)
    config = replace(app.state.auth_config, admin_emails=frozenset({"admin@example.com"}))
    monkeypatch.setattr(app.state, "auth_config", config)
    assert _put(_client(app, "x"), "doc", "static/manifest.json", b'{"v": 1}').status_code == status
    _assert_untouched(app, store)


@pytest.mark.parametrize("rel", ["static/manifest.json", "files/extra.txt"], ids=["replaces", "adds"])
def test_admin_write_ends_the_uploaders_time(app, store, rel):
    _publish(_client(app, "one"))
    assert _put(_client(app, "admin"), "doc", rel, b'{"v": 3}').status_code == 200
    files = _files(store, "doc")
    _assert_refused(app, "one")
    assert _files(store, "doc") == files
    if rel == "static/manifest.json":
        assert _client(app, "one").get("/api/docs/doc/manifest").json() == {"v": 3}


def test_uploaders_time_ends_before_the_admins_file_is_stored(app, store, monkeypatch):
    _publish(_client(app, "one"))
    put = store.put_bundle_file

    def fail(*args, **kwargs):
        raise OSError("no space")

    monkeypatch.setattr(store, "put_bundle_file", fail)
    with pytest.raises(OSError):
        _put(_client(app, "admin"), "doc", "static/manifest.json", b'{"v": 3}')
    monkeypatch.setattr(store, "put_bundle_file", put)
    _assert_refused(app, "one")
    _assert_untouched(app, store)


def test_admin_write_during_the_uploaders_request_wins(app, store, monkeypatch):
    _publish(_client(app, "one"))
    look = type(store).check_upload

    def look_then_admin_writes(self, *args, **kwargs):
        found = look(self, *args, **kwargs)
        monkeypatch.setattr(type(store), "check_upload", look)
        assert _put(_client(app, "admin"), "doc", "static/manifest.json", b'{"v": 3}').status_code == 200
        return found

    monkeypatch.setattr(type(store), "check_upload", look_then_admin_writes)
    assert _put(_client(app, "one"), "doc", "static/manifest.json", b'{"v": 2}').status_code == 403
    assert _client(app, "one").get("/api/docs/doc/manifest").json() == {"v": 3}


def test_refused_admin_upload_does_not_end_the_uploaders_time(app, store):
    _publish(_client(app, "one"))
    admin = _client(app, "admin")
    assert _put(admin, "doc", "%2E%2E/doc2/x").status_code == 400
    assert _put(admin, "doc", "x", b"x" * (8 * 1024 * 1024 + 1)).status_code == 413
    _publish(_client(app, "one"))


def test_admin_upload_to_a_new_id_leaves_no_claim(app, store):
    _publish(_client(app, "admin"))
    assert _claim(store) is None
    _assert_refused(app, "one")
    _assert_untouched(app, store)


def test_new_upload_after_a_delete_starts_a_new_hour(app, store, clock):
    _publish(_client(app, "one"))
    clock.now += 3000
    assert _client(app, "admin").delete("/api/scopes/shared/docs/doc").status_code == 200
    _publish(_client(app, "one"))
    clock.now += 3000
    _publish(_client(app, "one"))
    clock.now += 600
    _assert_refused(app, "one")


CLAIM_ADDRESSES = [
    "doc/bundle/.upload-claim.json",
    "doc/bundle/%2Eupload-claim%2Ejson",
    "doc/bundle/.Upload-Claim.JSON",
    "doc/bundle/%2E/.upload-claim.json",
    "doc/bundle/static%2F..%2F.upload-claim.json",
    "doc/bundle//.upload-claim.json",
    "doc/bundle/.upload-claim.json/",
    "doc/bundle/.upload-claim.json/x",
    "%2E/bundle/doc/.upload-claim.json",
]


@pytest.mark.parametrize("name", ["one", "two", "admin"])
@pytest.mark.parametrize("address", CLAIM_ADDRESSES)
def test_claim_file_cannot_be_uploaded(app, store, address, name):
    _publish(_client(app, "one"))
    claim = _claim(store)
    res = _client(app, name).put(f"/api/scopes/shared/docs/{address}", content=b'{"owner": "x"}')
    assert res.status_code in (400, 403)
    assert claim is not None and _claim(store) == claim
    _assert_untouched(app, store)


@pytest.mark.parametrize("name", ["one", "admin"])
@pytest.mark.parametrize("rel", [CLAIM, f"%2E/{CLAIM}", f"{CLAIM}/x", ".UPLOAD-claim.json"])
def test_claim_file_cannot_be_the_first_upload(app, store, rel, name):
    assert _put(_client(app, name), "doc", rel).status_code == 400
    assert _claim(store) is None
    _publish(_client(app, "two"))


def test_claim_file_with_a_backslash(app, store):
    _publish(_client(app, "one"))
    claim = _claim(store)
    _put(_client(app, "one"), "doc", "%5C.upload-claim.json")
    assert _claim(store) == claim


def test_claim_file_cannot_be_downloaded(app, store, tmp_path):
    one = _client(app, "one")
    # A second document whose id is a folder name that the file routes look in.
    for doc_id in ("doc", "files", "static"):
        _publish(one, doc_id)
    claim = _claim(store)
    assert claim and _claim(store, "files")
    row = {"glb_path": CLAIM, "size": len(claim), "metadata": {"image_path": CLAIM}}
    assert _put(one, "doc", "paradoc.sqlite", _database(tmp_path, "row", **row)).status_code == 200

    quiet = TestClient(app, headers=one.headers, raise_server_exceptions=False)
    for docs in ("/api/docs", "/api/scopes/shared/docs"):
        for address in (
            f"doc/files/{CLAIM}",
            f"doc/files/%2E%2E/{CLAIM}",
            f"doc/files/%2E%2E%2F{CLAIM}",
            f"doc/files/%5C..%5C{CLAIM}",
            f"%2E/files/{CLAIM}",
            f"%2E/files/files/{CLAIM}",
            f"doc/3d/fig/fea/{CLAIM}",
            f"doc/3d/fig/fea/%2E%2E/%2E%2E/%2E%2E/{CLAIM}",
            f"doc/3d/%2E/fea/%2E%2E/%2E%2E/{CLAIM}",
            "doc/3d/fig/poster",
            "doc/3d/fig/blob",
            f"doc/plots/%2E%2E%2F{CLAIM}/figure",
        ):
            res = quiet.get(f"{docs}/{address}")
            assert res.status_code == 404, address
            assert b"started_at" not in res.content, address
        for doc_id in ("doc", "%2E"):
            assert CLAIM not in quiet.get(f"{docs}/{doc_id}/manifest/files").text


@pytest.mark.parametrize(
    "path",
    [
        CLAIM,
        f"./{CLAIM}",
        f"/{CLAIM}",
        f"assets/../{CLAIM}",
        f"assets/3d/../../{CLAIM}",
        f"../doc/{CLAIM}",
        f"../other/{CLAIM}",
        f"{CLAIM}/",
        f".\\{CLAIM}",
        ".Upload-Claim.json",
        f"{CLAIM}.",
        f"{CLAIM}::$DATA",
    ],
)
def test_a_database_that_names_the_claim_file_does_not_give_it_out(app, store, tmp_path, path):
    one = _client(app, "one")
    _publish(one)
    _publish(one, "other")
    row = {"glb_path": path, "size": len(_claim(store)), "metadata": {"image_path": path}}
    assert _put(one, "doc", "paradoc.sqlite", _database(tmp_path, "row", **row)).status_code == 200
    for docs in ("/api/docs", "/api/scopes/shared/docs"):
        assert one.get(f"{docs}/doc/3d/fig/meta").status_code == 200
        for kind in ("blob", "poster"):
            res = one.get(f"{docs}/doc/3d/fig/{kind}")
            assert res.status_code == 404, kind
            assert b"started_at" not in res.content


def test_linked_file_does_not_give_out_the_claim_file(app, store, tmp_path):
    if not isinstance(store, LocalDocStore):
        pytest.skip("folders only")
    one = _client(app, "one")
    _publish(one)
    folder = store.root / "shared" / "doc"
    (folder / "second-name").hardlink_to(folder / CLAIM)
    row = {"glb_path": "second-name", "size": 10, "metadata": {"image_path": "second-name"}}
    assert _put(one, "doc", "paradoc.sqlite", _database(tmp_path, "row", **row)).status_code == 200
    for kind in ("blob", "poster"):
        assert one.get(f"/api/docs/doc/3d/fig/{kind}").status_code == 404


def test_admin_cannot_write_into_a_document_through_the_scope_folder(app, store):
    _publish(_client(app, "one"))
    res = _client(app, "admin").put("/api/scopes/shared/docs/%2E/bundle/doc/static/manifest.json", content=b"x")
    assert res.status_code == 400
    _assert_untouched(app, store)


def test_other_user_cannot_add_files_to_an_existing_document(app, store):
    _publish(_client(app, "one"))
    assert _put(_client(app, "two"), "doc", "files/extra.txt").status_code == 403
    _assert_untouched(app, store)


def test_partly_stored_document_counts_as_existing(app, store):
    # One file and no manifest: neither store lists it as a complete document.
    store.put_bundle_file("doc", "static/tables.json", b'{"v": 1}')
    for name in ("one", "two"):
        assert _put(_client(app, name), "doc", "manifest.json").status_code == 403
    assert _files(store, "doc") == ["static/tables.json"]


def test_existence_does_not_come_from_the_document_list(app, store, monkeypatch):
    _publish(_client(app, "one"))
    monkeypatch.setattr(store, "list_doc_ids", lambda scope=None: [])
    assert _put(_client(app, "two"), "doc", "files/extra.txt").status_code == 403


def test_admin_overwrites_and_the_id_is_free_again_after_a_delete(app, store):
    admin = _client(app, "admin")
    _publish(_client(app, "one"))
    assert _put(admin, "doc", "static/manifest.json", b'{"v": 2}').status_code == 200
    assert admin.get("/api/docs/doc/manifest").json() == {"v": 2}

    res = admin.delete("/api/scopes/shared/docs/doc")
    assert res.json()["files"] == len(BUNDLE)
    _publish(_client(app, "two"))
    _assert_untouched(app, store)


@pytest.mark.parametrize("scope", ["user:me", f"project:{PROJECT}"])
def test_personal_and_project_documents_can_be_overwritten(app, store, scope):
    one = _client(app, "one")
    _publish(one, scope=scope)
    _publish(one, scope=scope)
    assert _put(one, "doc", "static/manifest.json", b'{"v": 2}', scope).status_code == 200
    assert one.get(f"/api/scopes/{scope}/docs/doc/manifest").json() == {"v": 2}


def test_short_address_set_has_no_upload(app, store):
    _publish(_client(app, "one"))
    for name in ("two", "admin"):
        res = _client(app, name).put("/api/docs/doc/bundle/manifest.json", content=b"x")
        assert res.status_code in (404, 405)
    _assert_untouched(app, store)


@pytest.mark.parametrize(
    "address",
    [
        "%2E/bundle/doc/static/manifest.json",
        "%2E/bundle/doc%2Fstatic%2Fmanifest.json",
        "%2E%2E/bundle/shared/doc/static/manifest.json",
        "other/bundle/%2E%2E/doc/static/manifest.json",
        "%64oc/bundle/static/manifest.json",
        "doc/bundle/static%2Fmanifest.json",
        "doc%2Fstatic/bundle/manifest.json",
        "doc%5Cstatic/bundle/manifest.json",
    ],
)
def test_another_spelling_does_not_get_past_the_check(app, store, address):
    _publish(_client(app, "one"))
    res = _client(app, "two").put(f"/api/scopes/shared/docs/{address}", content=b'{"v": 2}')
    assert 400 <= res.status_code < 500
    _assert_untouched(app, store)
    assert _files(store, "other") == []


def test_linked_folder_is_the_document_it_points_to(app, store, tmp_path):
    if not isinstance(store, LocalDocStore):
        pytest.skip("folders only")
    _publish(_client(app, "one"))
    (store.root / "shared" / "alias").symlink_to(store.root / "shared" / "doc", target_is_directory=True)
    assert _put(_client(app, "two"), "alias", "static/tables.json", b"x").status_code == 403
    _assert_untouched(app, store)


def test_refused_or_invalid_upload_does_not_reserve_the_id(app, store):
    one = _client(app, "one")
    assert _put(one, "doc", "manifest.json", b"x" * (8 * 1024 * 1024 + 1)).status_code == 413
    assert _put(one, "doc", "%2E%2E/doc2/manifest.json").status_code == 400
    _publish(_client(app, "two"))
    _assert_untouched(app, store)


def test_simultaneous_uploads_of_one_new_id_have_one_winner(app, store, monkeypatch):
    # Hold every request after its first look at the store, so that all of them saw a free id.
    n = 6
    barrier = threading.Barrier(n)
    look = type(store).check_upload
    waited = threading.local()

    def look_then_wait(self, *args, **kwargs):
        found = look(self, *args, **kwargs)
        if not getattr(waited, "done", False):
            waited.done = True
            barrier.wait(timeout=20)
        return found

    async def resolve(request, token):
        return _user(token, 100 + int(token.rsplit("_", 1)[1]))

    monkeypatch.setattr(auth_module, "_resolve_api_token", resolve)
    monkeypatch.setattr(type(store), "check_upload", look_then_wait)

    def upload(i: int) -> int:
        return _put(_client(app, str(i)), "doc", "manifest.json", str(i).encode()).status_code

    with ThreadPoolExecutor(n) as pool:
        codes = list(pool.map(upload, range(n)))
    assert sorted(codes) == [200] + [403] * (n - 1)
    monkeypatch.setattr(type(store), "check_upload", look)
    winner = codes.index(200)
    assert _files(store, "doc") == ["manifest.json"]
    assert _put(_client(app, str(winner)), "doc", "static/tables.json").status_code == 200


def test_parallel_files_of_one_upload_are_all_stored(app, store):
    one = _client(app, "one")
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda i: _put(one, "doc", f"static/sections/{i}.json").status_code, range(24)))
    assert codes == [200] * 24
    assert len(_files(store, "doc")) == 24


def test_file_stored_by_a_parallel_request_during_the_check(app, store, monkeypatch):
    one = _client(app, "one")
    has_files = type(store)._has_files

    def store_another_first(self, *args):
        monkeypatch.setattr(type(store), "_has_files", has_files)
        assert _put(one, "doc", "static/tables.json").status_code == 200
        return has_files(self, *args)

    monkeypatch.setattr(type(store), "_has_files", store_another_first)
    assert _put(one, "doc", "manifest.json").status_code == 200


def test_sign_in_disabled_overwrites(store, monkeypatch):
    monkeypatch.delenv("PARADOC_AUTH_ENABLED", raising=False)
    client = TestClient(create_app(doc_store=store))
    _publish(client)
    assert _put(client, "doc", "static/manifest.json", b'{"v": 2}').status_code == 200
    assert client.get("/api/docs/doc/manifest").json() == {"v": 2}


@pytest.fixture
def server_url(app):
    """The app on a real socket, on a port the system picks."""
    uvicorn = pytest.importorskip("uvicorn")
    import socket
    import time

    # No lifespan: it would replace the stand-in pool.
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        server.should_exit = True
        thread.join(timeout=20)


def test_publish_command_shows_why_an_overwrite_is_refused(app, store, server_url, monkeypatch, tmp_path, capsys):
    typer = pytest.importorskip("typer")
    from typer.testing import CliRunner

    import paradoc
    from paradoc.cli import publish as publish_module

    class FakeDoc:
        def __init__(self, source_dir, work_dir):
            self.build_dir = tmp_path / "bundle"

        def compile(self, *args, **kwargs):
            # Large enough not to fit in the socket buffers, and sorted before manifest.json.
            for rel, body in {**BUNDLE, "assets/big.bin": b"x" * 7_000_000}.items():
                target = self.build_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)

    monkeypatch.setattr(paradoc, "OneDoc", FakeDoc)
    monkeypatch.setenv("PARADOC_VIEWER_URL", server_url)
    (tmp_path / "src").mkdir()
    cli = typer.Typer()
    cli.command()(publish_module.publish)

    def run(name, *extra):
        monkeypatch.setenv("PARADOC_VIEWER_TOKEN", f"paradoc_{name}")
        return CliRunner().invoke(cli, [str(tmp_path / "src"), "--doc-id", "doc", "--scope", "shared", *extra])

    first = run("one")
    assert first.exit_code == 0, first.output
    before = _files(store, "doc")
    version = store.at_version("doc").version
    assert version

    # The uploader may repeat the command.
    again = run("one")
    assert again.exit_code == 0, again.output
    assert store.at_version("doc").version not in ("", version)

    # A file that is new in the bundle must not reach the stored document before the refusal.
    (tmp_path / "bundle" / "assets" / "a-new-file.bin").write_bytes(b"new")
    res = run("two")
    assert res.exit_code == 1
    assert "HTTP 403" in res.output
    assert "another document id" in res.output
    assert _files(store, "doc") == before

    # The refusal arrives also when the refused file is a large one, and over the size limit.
    large = tmp_path / "large.bin"
    large.write_bytes(b"y" * 30_000_000)
    with pytest.raises(typer.Exit):
        publish_module._put(
            f"{server_url}/api/scopes/shared/docs/doc/bundle/assets/big.bin", "paradoc_two", large, "assets/big.bin"
        )
    assert "another document id" in capsys.readouterr().err


# ── Files that are too large to be held in memory ────────────────────

LARGE = b"0123456789abcdef" * 160_000  # 2.5 MB


def _assert_nothing_under_way(store):
    if isinstance(store, LocalDocStore):
        assert not (store.root / ".uploads").exists()


def test_a_large_file_has_the_same_rights(app, store):
    one, two, admin = (_client(app, name) for name in ("one", "two", "admin"))
    assert _put(one, "doc", "files/a.bin", LARGE).status_code == 200
    claim = _claim(store)
    assert claim is not None
    assert _put(two, "doc", "files/a.bin", LARGE[::-1]).status_code == 403
    assert _put(two, "doc", CLAIM, LARGE).status_code == 400
    assert _put(one, "doc", CLAIM, LARGE).status_code == 400
    assert _put(admin, "doc", CLAIM, LARGE).status_code == 400
    assert one.get("/api/docs/doc/files/a.bin").content == LARGE
    assert _claim(store) == claim
    assert _put(admin, "doc", "files/a.bin", LARGE[::-1]).status_code == 200
    assert _put(one, "doc", "files/a.bin", LARGE).status_code == 403
    assert one.get("/api/docs/doc/files/a.bin").content == LARGE[::-1]
    _assert_nothing_under_way(store)


def test_a_large_first_file_that_fails_to_be_stored_leaves_the_id_free(app, store, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_bundle_file", fail)
        with pytest.raises(OSError, match="no space"):
            _put(_client(app, "one"), "doc", "files/a.bin", LARGE)
    assert _claim(store) is None and _files(store, "doc") == []
    _assert_nothing_under_way(store)
    assert _put(_client(app, "two"), "doc", "files/a.bin", LARGE).status_code == 200


def test_a_claim_that_ends_while_a_large_file_arrives_refuses_it(app, store, monkeypatch):
    _publish(_client(app, "one"))
    stage = store.stage_file

    def stage_then_admin_writes(*args, **kwargs):
        monkeypatch.setattr(store, "stage_file", stage)
        assert _put(_client(app, "admin"), "doc", "static/manifest.json", b'{"v": 1}').status_code == 200
        return stage(*args, **kwargs)

    monkeypatch.setattr(store, "stage_file", stage_then_admin_writes)
    assert _put(_client(app, "one"), "doc", "files/a.bin", LARGE).status_code == 403
    _assert_untouched(app, store)
    _assert_nothing_under_way(store)


@local_only
@pytest.mark.parametrize("name", ["one", "admin"])
@pytest.mark.parametrize("body", [b"1234", LARGE], ids=["small", "large"])
@pytest.mark.parametrize("full", ["part", "copy"])
def test_a_full_disk_is_told_and_leaves_nothing(app, store, monkeypatch, full, body, name):
    """The part file has no room, or its copy when the document is on another file system."""
    from paradoc.serve import body as body_module

    no_space = OSError(errno.ENOSPC, "No space left on device")
    dropped = []
    drop = body_module.Body.drop

    async def seen_drop(self):
        dropped.append(self.received)
        await drop(self)

    def write_half(path, data):
        with open(path, "wb") as fh:
            fh.write(data[: len(data) // 2])
        raise no_space

    def other_file_system(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    with monkeypatch.context() as patch:
        patch.setattr(body_module.Body, "drop", seen_drop)
        if full == "copy":
            patch.setattr(os, "replace", other_file_system)
            patch.setattr(shutil, "copyfile", lambda source, target: write_half(target, body))
        elif body is LARGE:
            from paradoc.docstore import local

            patch.setattr(local._PartFile, "_write", lambda self, data: write_half(self.path, data))
        else:
            patch.setattr(pathlib.Path, "write_bytes", write_half)
        res = _put(_client(app, name), "doc", "files/a.bin", body)
    assert res.status_code == 507
    assert "files/a.bin" in res.json()["detail"]
    assert len(dropped) == 1
    assert [p for p in store.root.rglob("*") if p.is_file()] == []
    _assert_nothing_under_way(store)
    # The id is free.
    assert _put(_client(app, "two"), "doc", "files/a.bin", body).status_code == 200
