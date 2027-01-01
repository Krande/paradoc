"""A database that is replaced in storage is served in its new state, by every store that reads it."""

from __future__ import annotations

import asyncio
import hashlib
import os
import pathlib
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from paradoc.db import DbManager, ThreeDData, dataframe_to_table_data
from paradoc.docstore import LocalDocStore
from paradoc.docstore.base import UPLOAD_CLAIM_FILE, DocExistsError
from paradoc.docstore.scope import Scope

DOC = "doc_a"
WINDOWS = os.name == "nt"
WAIT = 60  # seconds until an event that never comes fails the test; a slow disk alone must not


@pytest.fixture
def database(tmp_path):
    """The bytes of a database whose table t1 holds one text; texts of one length give files of one size."""

    def _make(text: str) -> bytes:
        path = tmp_path / f"source_{text}.sqlite"
        if not path.exists():
            db = DbManager(path)
            frame = pd.DataFrame({"a": [text]})
            db.add_table(dataframe_to_table_data(key="t1", df=frame, caption="", show_index=False))
            db.close()
        return path.read_bytes()

    return _make


class Folder:
    """Documents in a folder."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.bundle = self.root / "shared" / DOC
        self.bundle.mkdir(parents=True)
        self.path = self.bundle / "paradoc.sqlite"

    def open(self) -> LocalDocStore:
        return LocalDocStore(self.root)

    def replace(self, data: bytes, while_read_by: LocalDocStore | None = None) -> None:
        """Replace the database from outside, as another program does.

        Windows refuses that while a connection is open. There it goes through the store that reads.
        """
        if WINDOWS and while_read_by is not None:
            return while_read_by.put_bundle_file(DOC, "paradoc.sqlite", data)
        new = self.bundle / "new"
        new.write_bytes(data)
        os.replace(new, self.path)

    def remove(self) -> None:
        self.path.unlink()

    def add_file(self, rel: str, data: bytes) -> None:
        path = self.bundle / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


class Objects:
    """Documents in an object store. Counts the requests for the database, and calls the hooks a test sets."""

    KEY = f"shared/{DOC}/paradoc.sqlite"

    def __init__(self, tmp_path):
        self.memory = pytest.importorskip("obstore.store").MemoryStore()
        self.cache_dir = tmp_path / "cache"
        self.folder = self.cache_dir / "shared" / DOC
        self.heads = 0
        self.gets = 0
        self.after_head = lambda: None
        self.after_get = lambda: None
        self.etags = True

    def open(self):
        from paradoc.docstore.s3 import S3DocStore

        store = S3DocStore(bucket="bucket", endpoint="http://localhost:1", region="us-east-1", cache_dir=self.cache_dir)
        store._store = self
        return store

    def _meta(self, meta):
        return dict(meta) if self.etags else {**meta, "e_tag": None}

    def head(self, key):
        self.heads += 1
        meta = self._meta(self.memory.head(key))
        self.after_head()
        return meta

    def get(self, key):
        if key != self.KEY:
            return self.memory.get(key)
        self.gets += 1
        got = self.memory.get(key)
        self.after_get()
        return _Got(self._meta(got.meta), got)

    def add_file(self, rel: str, data: bytes) -> None:
        self.memory.put(f"shared/{DOC}/{rel}", data)

    def replace(self, data: bytes, while_read_by=None) -> None:
        self.memory.put(self.KEY, data)

    def remove(self) -> None:
        self.memory.delete(self.KEY)

    def copies(self) -> list[str]:
        return sorted(p.name for p in self.folder.iterdir()) if self.folder.exists() else []


class _Got:
    def __init__(self, meta, got):
        self.meta = meta
        self.stream = got.stream


@pytest.fixture
def folder(tmp_path):
    return Folder(tmp_path)


@pytest.fixture
def objects(tmp_path):
    return Objects(tmp_path)


@pytest.fixture(params=["folder", "objects"])
def storage(request):
    return request.getfixturevalue(request.param)


# For tests in which another program replaces the file while a read has it open.
not_on_windows = pytest.mark.skipif(WINDOWS, reason="Windows refuses to replace a file that is open")


@pytest.fixture
def windows_rule(monkeypatch):
    """Everywhere as on Windows: a database can't be replaced or removed while a connection is open."""
    if WINDOWS:
        return
    from paradoc.docstore import _databases, local

    monkeypatch.setattr(local, "_KEEP_OPEN", False, raising=False)
    lock = threading.Lock()  # nothing is opened between the check and the change
    opened = []
    open_existing = _databases._open_existing

    def register(path):
        with lock:
            opened.append((path, open_existing(path)))
            return opened[-1][1]

    def refusing(change, position):
        def changed(*args, dir_fd=None, **kwargs):
            path = os.fspath(args[position])
            with lock:
                for open_path, manager in opened:
                    # `rmtree` gives the name in an open folder; the tests have one database then.
                    if manager.connection is not None and path in (str(open_path), open_path.name):
                        raise PermissionError(13, "Access is denied", path)
                return change(*args, **kwargs) if dir_fd is None else change(*args, dir_fd=dir_fd, **kwargs)

        return changed

    monkeypatch.setattr(_databases, "_open_existing", register)
    monkeypatch.setattr(os, "replace", refusing(os.replace, 1))
    unlink = refusing(os.unlink, 0)
    monkeypatch.setattr(os, "unlink", unlink)
    # Python 3.10's Path.unlink holds os.unlink from its import, so a patch of os alone misses it.
    if hasattr(pathlib, "_NormalAccessor"):
        monkeypatch.setattr(pathlib._NormalAccessor, "unlink", staticmethod(unlink))


def text(store, doc_id=DOC):
    table = store.get_table(doc_id, "t1")
    return None if table is None else table.cells[0].value


@pytest.fixture
def held_read(monkeypatch):
    """Hold the first read of a table inside the database until `release` is set."""

    class Held:
        reached = threading.Event()
        release = threading.Event()

    original = DbManager.get_table
    first = threading.Lock()

    def get_table(self, key):
        if first.acquire(blocking=False):
            result = original(self, key)
            Held.reached.set()
            assert Held.release.wait(WAIT)
            assert original(self, key) == result  # the connection still answers, from the same content
            return result
        return original(self, key)

    monkeypatch.setattr(DbManager, "get_table", get_table)
    yield Held
    Held.release.set()


# ---------------- both stores ----------------


def test_replaced_content_of_the_same_size_is_seen_by_every_store(storage, database):
    old, new = database("one"), database("two")
    assert len(old) == len(new)
    storage.replace(old)
    stores = [storage.open(), storage.open()]
    assert [text(s) for s in stores] == ["one", "one"]
    storage.replace(new)
    assert [text(s) for s in stores] == ["two", "two"]


def test_an_upload_through_one_store_is_seen_by_another(tmp_path, folder, database):
    folder.replace(database("one"))
    reader, writer = folder.open(), folder.open()
    assert text(reader) == "one"
    writer.put_bundle_file(DOC, "paradoc.sqlite", database("two"))
    assert (text(reader), text(writer)) == ("two", "two")
    assert [p.name for p in folder.bundle.iterdir()] == ["paradoc.sqlite"]


def test_a_deleted_database_is_not_served(storage, database):
    storage.replace(database("one"))
    store = storage.open()
    assert text(store) == "one"
    storage.remove()
    assert text(store) is None
    storage.replace(database("two"))
    assert text(store) == "two"


def test_a_document_without_a_database_has_no_tables_until_one_is_uploaded(storage, tmp_path, database):
    store = storage.open()
    assert text(store) is None
    assert store.get_plot(DOC, "p1") is None
    assert store.get_three_d_meta(DOC, "m1") is None
    assert not list(tmp_path.rglob("*.sqlite*"))
    storage.replace(database("one"))
    assert text(store) == "one"


@pytest.mark.parametrize("storage", [pytest.param("folder", marks=not_on_windows), "objects"], indirect=True)
def test_a_read_under_way_is_not_disturbed_by_a_replacement(storage, database, held_read):
    storage.replace(database("one"))
    store = storage.open()
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(text, store)
        assert held_read.reached.wait(WAIT)
        storage.replace(database("two"))
        assert text(store) == "two"
        held_read.release.set()
        # What was stored when the request began, or something newer.
        assert under_way.result(WAIT) in ("one", "two")
    assert text(store) == "two"


def test_many_threads_read_while_the_database_is_replaced(storage, database):
    versions = [database(f"v{i}") for i in range(6)]
    storage.replace(versions[0])
    store = storage.open()
    stored = 0
    done = threading.Event()

    def read():
        while not done.is_set():
            began = stored
            assert int(text(store)[1:]) >= began

    with ThreadPoolExecutor(4) as pool:
        readers = [pool.submit(read) for _ in range(4)]
        try:
            for number, data in enumerate(versions):
                storage.replace(data, while_read_by=store)
                stored = number
                assert text(store) == f"v{number}"
        finally:
            done.set()
        for reader in readers:
            reader.result(WAIT)


def test_threads_that_read_at_once_get_their_own_rows(storage, tmp_path):
    keys = ["ta", "tb", "tc", "td"]
    path = tmp_path / "four_tables.sqlite"
    db = DbManager(path)
    for key in keys:
        frame = pd.DataFrame({"a": [key] * 5})
        db.add_table(dataframe_to_table_data(key=key, df=frame, caption=key, show_index=False))
    db.close()
    storage.replace(path.read_bytes())
    store = storage.open()

    def read(key):
        for _ in range(200):
            table = store.get_table(DOC, key)
            assert (table.key, [c.value for c in table.cells]) == (key, [key] * 5)

    with ThreadPoolExecutor(len(keys)) as pool:
        list(pool.map(read, keys))


def test_a_replacement_during_a_3d_download_and_table_reads(storage, tmp_path):
    """Each read gives the rows of one version, the download is complete, and new rows follow at once."""
    glb = bytes(range(256)) * 64
    keys = ["ta", "tb"]

    def make(version: int) -> bytes:
        path = tmp_path / f"version_{version}.sqlite"
        db = DbManager(path)
        for key in keys:
            frame = pd.DataFrame({"a": [f"{key} {version}"] * 50})
            db.add_table(dataframe_to_table_data(key=key, df=frame, caption=str(version), show_index=False))
        sha = hashlib.sha256(glb).hexdigest()
        db.add_three_d(
            ThreeDData(
                key="m1",
                glb_path="assets/3d/m1.glb",
                format="glb",
                camera_pos="iso_3",
                caption=str(version),
                sha256=sha,
                size=len(glb),
                source_type="cad_model_file",
            )
        )
        db.close()
        return path.read_bytes()

    versions = [make(i) for i in range(5)]
    storage.add_file("assets/3d/m1.glb", glb)
    storage.replace(versions[0])
    store = storage.open()
    stored = 0
    started, done = threading.Event(), threading.Event()

    def rows(key) -> int:
        """The version of the rows, which must all be of the same one and of the table asked for."""
        table = store.get_table(DOC, key)
        version = int(table.caption)
        assert (table.key, [c.value for c in table.cells]) == (key, [f"{key} {version}"] * 50)
        return version

    def read(key):
        while not done.is_set():
            began = stored
            assert rows(key) >= began

    async def download():
        chunks = await store.open_binary(DOC, "m1", chunk_size=1024)
        got = await anext(chunks)
        started.set()
        assert await asyncio.to_thread(done.wait, WAIT)  # the replacements happen in the middle
        async for chunk in chunks:
            got += chunk
        return got

    with ThreadPoolExecutor(5) as pool:
        under_way = pool.submit(asyncio.run, download())
        readers = [pool.submit(read, key) for key in keys * 2]
        try:
            assert started.wait(WAIT)
            for number, data in enumerate(versions):
                storage.replace(data, while_read_by=store)
                stored = number
                assert [rows(key) for key in keys] == [number] * 2
                assert store.get_three_d_meta(DOC, "m1").caption == str(number)
        finally:
            done.set()
        for reader in readers:
            reader.result(WAIT)
        assert under_way.result(WAIT) == glb


# ---------------- folder ----------------


def test_a_database_rewritten_in_place_is_read_again(folder, database):
    folder.replace(database("one"))
    store = folder.open()
    assert text(store) == "one"
    # Immediately: the file's times need not differ from those of the first content.
    folder.path.write_bytes(database("two"))
    assert text(store) == "two"


@not_on_windows
def test_a_database_replaced_during_a_read_is_read_again(folder, database, held_read):
    folder.replace(database("one"))
    store = folder.open()
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(text, store)
        assert held_read.reached.wait(WAIT)
        folder.replace(database("two"))
        held_read.release.set()
        assert under_way.result(WAIT) == "two"


@not_on_windows
def test_a_read_that_fails_because_of_a_replacement_is_repeated(folder, database, monkeypatch):
    folder.replace(database("one"))
    store = folder.open()
    original = DbManager.get_table
    failures = []

    def get_table(self, key):
        if not failures:
            failures.append(key)
            folder.replace(database("two"))
            raise ValueError("half of one content and half of another")
        return original(self, key)

    monkeypatch.setattr(DbManager, "get_table", get_table)
    assert text(store) == "two"


@not_on_windows
def test_replacements_in_quick_succession_do_not_fail_a_read(folder, database, monkeypatch):
    folder.replace(database("one"))
    store = folder.open()
    original = DbManager.get_table
    replacements = iter(["two", "one"] * 10)

    def get_table(self, key):
        result = original(self, key)
        new = next(replacements, None)
        if new is not None:
            folder.replace(database(new))
        return result

    monkeypatch.setattr(DbManager, "get_table", get_table)
    assert text(store) == "one"
    assert next(replacements, None) is None


def test_copies_removed_in_quick_succession_do_not_fail_a_read(objects, database, monkeypatch):
    objects.replace(database("one"))
    store = objects.open()
    fetch = store._fetch_copy
    removals = iter(range(20))

    def fetch_copy(*args):
        copy, keep = fetch(*args)
        if next(removals, None) is not None:
            copy.unlink()
        return copy, keep

    monkeypatch.setattr(store, "_fetch_copy", fetch_copy)
    assert text(store) == "one"


def test_an_unchanged_file_keeps_its_connection(folder, database, monkeypatch):
    from paradoc.docstore import _databases, local

    monkeypatch.setattr(local, "_KEEP_OPEN", True)
    folder.replace(database("one"))
    later = time.time() + 60
    monkeypatch.setattr(_databases.time, "time", lambda: later)
    opened = _count_opened(monkeypatch)
    store = folder.open()
    assert [text(store) for _ in range(5)] == ["one"] * 5
    assert len(opened) == 1


def test_the_number_of_open_connections_is_bounded(folder, database, monkeypatch):
    from paradoc.docstore import _databases, local

    monkeypatch.setattr(local, "_KEEP_OPEN", True)
    later = time.time() + 60
    monkeypatch.setattr(_databases.time, "time", lambda: later)
    monkeypatch.setattr(_databases, "MAX_IDLE", 3)
    opened = _count_opened(monkeypatch)
    docs = [f"doc_{i}" for i in range(8)]
    for doc_id in docs:
        bundle = folder.root / "shared" / doc_id
        bundle.mkdir()
        (bundle / "paradoc.sqlite").write_bytes(database("one"))
    store = folder.open()
    assert [text(store, d) for d in docs] == ["one"] * 8
    assert len(opened) == 8
    assert sum(m.connection is not None for m in opened) == 3


def _count_opened(monkeypatch) -> list[DbManager]:
    from paradoc.docstore import _databases

    opened = []
    original = _databases._open_existing

    def open_existing(path):
        manager = original(path)
        opened.append(manager)
        return manager

    monkeypatch.setattr(_databases, "_open_existing", open_existing)
    return opened


# ---------------- folder: changes through the store while the database is open ----------------


def _until(condition) -> None:
    ends = time.monotonic() + WAIT
    while not condition():
        assert time.monotonic() < ends
        time.sleep(0.005)


@pytest.fixture
def steady_readers(folder, database):
    """A store that four threads read from all the time."""
    folder.replace(database("v0"))
    store = folder.open()
    done = threading.Event()

    def read():
        while not done.is_set():
            assert text(store) in (None, *(f"v{i}" for i in range(10)))

    with ThreadPoolExecutor(4) as pool:
        readers = [pool.submit(read) for _ in range(4)]
        try:
            yield store
        finally:
            done.set()
        for reader in readers:
            reader.result(WAIT)


def test_uploads_succeed_while_readers_keep_coming(windows_rule, steady_readers, folder, database):
    for i in range(10):
        steady_readers.put_bundle_file(DOC, "paradoc.sqlite", database(f"v{i}"))
        assert text(steady_readers) == f"v{i}"
    assert [p.name for p in folder.bundle.iterdir()] == ["paradoc.sqlite"]


def test_uploads_of_one_document_at_once_all_succeed(windows_rule, steady_readers, folder, database):
    contents = [database(f"v{i}") for i in range(8)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda data: steady_readers.put_bundle_file(DOC, "paradoc.sqlite", data), contents))
    assert folder.path.read_bytes() in contents


def test_a_delete_succeeds_while_readers_keep_coming(windows_rule, steady_readers, folder):
    folder.add_file("static/manifest.json", b"{}")
    assert steady_readers.delete_doc(DOC) == 2
    assert not folder.bundle.exists()
    assert text(steady_readers) is None


def test_uploads_with_a_claim_and_deletes_at_once_do_not_wait_for_each_other(
    windows_rule, steady_readers, folder, database
):
    """An upload holds the document's lock while it waits for the readers; nothing takes them the other way round."""
    scope = Scope.shared()
    data = database("v1")
    assert steady_readers.delete_doc(DOC) == 1

    def own(i):
        try:
            claim = steady_readers.check_upload(DOC, "paradoc.sqlite", "a", scope=scope)
            steady_readers.put_own_file(DOC, "paradoc.sqlite", data, "a", scope=scope, claim=claim)
        except DocExistsError:
            pass  # an admin's upload or a delete came in between

    def admin(i):
        steady_readers.put_file_ending_claim(DOC, "paradoc.sqlite", data, scope=scope)

    actions = [own, own, admin, lambda i: steady_readers.delete_doc(DOC)] * 6
    with ThreadPoolExecutor(6) as pool:
        for done in [pool.submit(action, i) for i, action in enumerate(actions)]:
            done.result(WAIT)
    steady_readers.delete_doc(DOC)
    own(0)
    assert text(steady_readers) == "v1"
    assert sorted(p.name for p in folder.bundle.iterdir()) == [UPLOAD_CLAIM_FILE, "paradoc.sqlite"]


@pytest.fixture
def claimed(folder, database):
    """A store with a document of two files and the claim of its upload."""
    folder.replace(database("one"))
    (folder.bundle / "static").mkdir()
    (folder.bundle / "static" / "a.txt").write_text("a")
    (folder.bundle / UPLOAD_CLAIM_FILE).write_text("{}")
    return folder.open()


@pytest.fixture
def refused_claim(monkeypatch):
    """Refuse to remove the claim file so many times, as Windows does while a request reads it."""
    from paradoc.docstore import local

    def _refuse(times, meanwhile=lambda: None):
        refusals = []
        unlink = os.unlink

        def refusing(path, *args, **kwargs):
            # `rmtree` gives the name in an open folder on Linux, and the whole path on Windows.
            if os.path.basename(os.fspath(path)) == UPLOAD_CLAIM_FILE and len(refusals) < times:
                refusals.append(path)
                meanwhile()
                raise PermissionError(13, "Access is denied", os.fspath(path))
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", refusing)
        monkeypatch.setattr(local.time, "sleep", lambda seconds: None)
        return refusals

    return _refuse


@pytest.mark.parametrize("times", [1, 2])
def test_a_delete_goes_on_when_the_claim_is_refused_for_a_moment(claimed, folder, refused_claim, times):
    refusals = refused_claim(times)
    assert claimed.delete_doc(DOC) == 2
    assert len(refusals) == times
    assert not folder.bundle.exists()


def test_a_delete_is_done_when_another_process_removes_the_refused_folder(claimed, folder, refused_claim):
    refusals = refused_claim(1, meanwhile=lambda: shutil.rmtree(folder.bundle))
    assert claimed.delete_doc(DOC) == 2
    assert len(refusals) == 1
    assert not folder.bundle.exists()


def test_a_delete_fails_when_the_claim_stays_refused(claimed, folder, refused_claim):
    refusals = refused_claim(1000)
    with pytest.raises(PermissionError):
        claimed.delete_doc(DOC)
    assert 1 < len(refusals) < 1000
    assert (folder.bundle / UPLOAD_CLAIM_FILE).exists()


def test_an_upload_waits_for_a_read_and_holds_back_only_its_document(windows_rule, folder, database, held_read):
    folder.replace(database("one"))
    other = folder.root / "shared" / "doc_b"
    other.mkdir()
    (other / "paradoc.sqlite").write_bytes(database("six"))
    store = folder.open()
    with ThreadPoolExecutor(3) as pool:
        under_way = pool.submit(text, store)
        assert held_read.reached.wait(WAIT)
        upload = pool.submit(store.put_bundle_file, DOC, "paradoc.sqlite", database("two"))
        try:
            _until(lambda: store._databases._changing)
            later = pool.submit(text, store)
            assert text(store, "doc_b") == "six"
            assert not upload.done() and not later.done()
        finally:
            held_read.release.set()
        upload.result(WAIT)
        assert later.result(WAIT) == "two"
        assert under_way.result(WAIT) in ("one", "two")


@pytest.mark.parametrize("action", ["upload", "delete"])
def test_a_read_that_does_not_end_fails_the_change(windows_rule, folder, database, held_read, monkeypatch, action):
    from paradoc.docstore import _databases

    monkeypatch.setattr(_databases, "CHANGE_WAIT_S", 0.2)
    folder.replace(database("one"))
    folder.add_file("static/manifest.json", b"{}")
    store = folder.open()
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(text, store)
        assert held_read.reached.wait(WAIT)
        with pytest.raises(TimeoutError, match="still being read"):
            if action == "upload":
                store.put_bundle_file(DOC, "paradoc.sqlite", database("two"))
            else:
                store.delete_doc(DOC)
        assert text(store) == "one"
        assert sorted(p.name for p in folder.bundle.iterdir()) == ["paradoc.sqlite", "static"]
        assert (folder.bundle / "static" / "manifest.json").exists()
        held_read.release.set()
        assert under_way.result(WAIT) == "one"
    store.put_bundle_file(DOC, "paradoc.sqlite", database("two"))
    assert text(store) == "two"


def test_an_idle_store_does_not_block_an_upload_through_another(windows_rule, folder, database, monkeypatch):
    from paradoc.docstore import _databases

    later = time.time() + 60  # the file is old enough for its connection to be kept
    monkeypatch.setattr(_databases.time, "time", lambda: later)
    folder.replace(database("one"))
    reader, writer = folder.open(), folder.open()
    assert text(reader) == "one"
    writer.put_bundle_file(DOC, "paradoc.sqlite", database("two"))
    assert text(reader) == "two"


@pytest.fixture
def refused_stat(folder, monkeypatch):
    """Refuse some looks at the database, by number, as Windows does while a file is being deleted."""

    def _refuse(refused):
        numbers = iter(range(1000))
        stat = os.stat

        def refusing(path, *args, **kwargs):
            if os.fspath(path) == str(folder.path) and next(numbers) in refused:
                raise PermissionError(13, "Access is denied", str(path))
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", refusing)

    return _refuse


@pytest.mark.parametrize("number", [0, 1], ids=["before-the-read", "after-the-read"])
def test_a_look_at_the_file_that_is_refused_once_is_repeated(folder, database, refused_stat, number):
    folder.replace(database("one"))
    store = folder.open()
    refused_stat({number})
    assert text(store) == "one"


def test_a_file_that_stays_refused_is_an_error(folder, database, refused_stat, monkeypatch):
    from paradoc.docstore import local

    monkeypatch.setattr(local.time, "sleep", lambda seconds: None)
    folder.replace(database("one"))
    store = folder.open()
    refused_stat(range(1000))
    with pytest.raises(PermissionError):
        text(store)


def test_a_folder_that_is_refused_once_and_then_gone_is_an_unknown_document(folder, monkeypatch):
    store = folder.open()
    exists = pathlib.Path.exists
    refusals = []

    def refusing(self, **kwargs):
        if self == folder.bundle and not refusals:
            refusals.append(self)
            folder.bundle.rmdir()
            raise PermissionError(13, "Access is denied", str(self))
        return exists(self, **kwargs)

    monkeypatch.setattr(pathlib.Path, "exists", refusing)
    assert text(store) is None
    assert len(refusals) == 1


def test_a_failed_change_lets_the_readers_go_on(folder, database):
    folder.replace(database("one"))
    store = folder.open()
    with pytest.raises(ValueError):
        with store._databases.alone(str(folder.path)):
            raise ValueError
    assert text(store) == "one"


def test_a_change_inside_a_read_of_the_same_thread_is_an_error(folder, database):
    from paradoc.docstore._databases import FileVersion

    folder.replace(database("one"))
    databases = folder.open()._databases
    with databases.use("key", FileVersion.of(folder.path), folder.path):
        with pytest.raises(RuntimeError, match="same thread"):
            with databases.alone("key"):
                pass


# ---------------- object store ----------------


def test_an_unchanged_object_is_downloaded_once_also_after_a_restart(objects, database):
    objects.replace(database("one"))
    store = objects.open()
    assert [text(store) for _ in range(3)] == ["one"] * 3
    assert text(objects.open()) == "one"
    assert (objects.heads, objects.gets) == (4, 1)


def test_a_cache_folder_that_survives_a_restart_does_not_hide_a_new_upload(objects, database):
    objects.replace(database("one"))
    assert text(objects.open()) == "one"
    objects.replace(database("two"))
    assert text(objects.open()) == "two"
    assert len(objects.copies()) == 1


def test_a_cached_file_without_a_version_is_not_trusted(objects, database):
    objects.replace(database("two"))
    objects.folder.mkdir(parents=True)
    (objects.folder / "paradoc.sqlite").write_bytes(database("one"))
    assert text(objects.open()) == "two"
    assert "paradoc.sqlite" not in objects.copies()


def test_an_upload_during_a_download_is_not_undone_by_it(objects, database):
    objects.replace(database("one"))
    store = objects.open()
    reached, release = threading.Event(), threading.Event()

    def hold():
        objects.after_get = lambda: None
        reached.set()
        assert release.wait(WAIT)

    objects.after_get = hold
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(text, store)
        assert reached.wait(WAIT)
        store_2 = objects.open()
        objects.replace(database("two"))
        assert text(store_2) == "two"
        release.set()
        assert under_way.result(WAIT) == "one"
    assert text(store) == "two"
    assert text(store_2) == "two"
    assert text(objects.open()) == "two"


def test_an_upload_between_the_check_and_the_download(objects, database):
    objects.replace(database("one"))
    store = objects.open()

    def upload():
        objects.after_head = lambda: None
        objects.replace(database("two"))

    objects.after_head = upload
    assert text(store) == "two"
    # The copy is known under the version of its own bytes, so it is not fetched again.
    assert text(store) == "two"
    assert objects.gets == 1


def test_two_first_requests_at_once_share_one_download(objects, database):
    objects.replace(database("one"))
    store = objects.open()
    second_asked = threading.Event()
    objects.after_head = lambda: second_asked.set() if objects.heads == 2 else None
    objects.after_get = lambda: second_asked.wait(WAIT)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: text(store), range(2))) == ["one", "one"]
    assert objects.gets == 1


def test_an_old_copy_is_removed_after_its_last_reader(objects, database, held_read):
    objects.replace(database("one"))
    store = objects.open()
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(text, store)
        assert held_read.reached.wait(WAIT)
        objects.replace(database("two"))
        assert text(store) == "two"
        held_read.release.set()
        assert under_way.result(WAIT) == "one"
    assert len(objects.copies()) == 1


def test_an_old_copy_that_cannot_be_removed_is_left(objects, database, monkeypatch):
    from pathlib import Path

    objects.replace(database("one"))
    store = objects.open()
    assert text(store) == "one"

    def unlink(self, missing_ok=False):
        raise PermissionError("in use")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        objects.replace(database("two"))
        assert text(store) == "two"
        assert len(objects.copies()) == 2
    objects.replace(database("six"))
    assert text(store) == "six"
    assert len(objects.copies()) == 1


def test_a_copy_removed_by_someone_else_is_downloaded_again(objects, database):
    objects.replace(database("one"))
    assert text(objects.open()) == "one"
    for name in objects.copies():
        (objects.folder / name).unlink()
    assert text(objects.open()) == "one"
    assert objects.gets == 2


def test_a_copy_that_is_back_right_after_it_was_missing_is_opened(objects, database, monkeypatch):
    """One reader removes a copy and another downloads it again, while a third fails to open it."""
    from paradoc.docstore import _databases

    objects.replace(database("one"))
    assert text(objects.open()) == "one"
    connect = _databases.sqlite3.connect
    failures = []

    def missing_once(*args, **kwargs):
        if not failures:
            failures.append(args)
            raise _databases.sqlite3.OperationalError("unable to open database file")
        return connect(*args, **kwargs)

    monkeypatch.setattr(_databases.sqlite3, "connect", missing_once)
    assert text(objects.open()) == "one"
    assert len(failures) == 1


def test_an_unreachable_storage_gives_an_error_and_not_the_old_content(objects, database):
    objects.replace(database("one"))
    store = objects.open()
    assert text(store) == "one"

    def fail():
        raise ConnectionError("storage cannot be reached")

    objects.after_head = fail
    with pytest.raises(ConnectionError):
        text(store)


def test_without_an_etag_no_copy_outlives_its_request(objects, database):
    objects.etags = False
    objects.replace(database("one"))
    store = objects.open()
    assert text(store) == "one"
    assert objects.copies() == []
    objects.replace(database("two"))
    assert text(store) == "two"
    assert objects.copies() == []


def test_an_upload_through_the_store_itself(objects, database):
    store = objects.open()
    store._store = objects.memory
    store.put_bundle_file(DOC, "paradoc.sqlite", database("one"))
    assert text(store) == "one"
    store.put_bundle_file(DOC, "paradoc.sqlite", database("two"))
    assert text(store) == "two"
    assert store.delete_doc(DOC) == 1
    assert text(store) is None
    assert objects.copies() == []
