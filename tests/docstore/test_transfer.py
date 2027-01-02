"""Files that go into and out of both stores a piece at a time."""

from __future__ import annotations

import errno
import json
import os
import time

import pytest

from paradoc.docstore import LocalDocStore, local, write_manifest
from paradoc.docstore.manifest import MAX_MANIFEST_SIZE
from paradoc.docstore.transfer import (
    PIECE_SIZE,
    FileBusyError,
    FileReplacedError,
    UploadEndedError,
)

DOC = "doc"
OLD = bytes(range(256)) * 5000  # 1.3 MB: several pieces
NEW = OLD[::-1] + b"new"
MB = 1024 * 1024
not_on_windows = pytest.mark.skipif(os.name == "nt", reason="Windows refuses to replace a file that is open")


class Folder:
    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.store = LocalDocStore(self.root)

    def files(self) -> list[str]:
        """Everything that is stored, also what no reader sees."""
        return sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())


class Objects:
    def __init__(self, tmp_path):
        self.obstore = pytest.importorskip("obstore")
        from obstore.store import MemoryStore

        from paradoc.docstore.s3 import S3DocStore

        self.store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=tmp_path / "cache")
        self.store._store = MemoryStore()

    def files(self) -> list[str]:
        return sorted(o["path"] for batch in self.obstore.list(self.store._store) for o in batch)


@pytest.fixture(params=[Folder, Objects], ids=["folder", "objects"])
def storage(request, tmp_path):
    return request.param(tmp_path)


@pytest.fixture
def folder(tmp_path):
    return Folder(tmp_path)


def _stage(store, data: bytes, rel="files/a.bin"):
    staged = store.stage_file(DOC, rel)
    for start in range(0, len(data), MB):
        staged.write(bytearray(data[start : start + MB]))
    return staged


# ---------------- into the store ----------------


@pytest.mark.parametrize("size", [0, 1, 5 * MB, 12 * MB + 1], ids=str)
def test_a_staged_file_is_there_once_it_is_stored(storage, size):
    data = os.urandom(size)
    store = storage.store
    store.put_bundle_file(DOC, "files/a.bin", OLD)
    staged = _stage(store, data)
    content = staged.finish()
    assert store.get_file_bytes(DOC, "a.bin") == OLD
    assert [f.rel_path for f in store.list_bundle_files(DOC)] == ["files/a.bin"]
    store.put_bundle_file(DOC, "files/a.bin", content)
    assert store.get_file_bytes(DOC, "a.bin") == data
    staged.abort()  # changes nothing any more
    assert store.get_file_bytes(DOC, "a.bin") == data
    assert storage.files() == [f"shared/{DOC}/files/a.bin"]


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("size", [0, 3 * MB, 12 * MB], ids=str)
def test_an_aborted_file_leaves_nothing(storage, size, finished):
    staged = _stage(storage.store, bytes(size))
    if finished:
        staged.finish()
    staged.abort()
    staged.abort()
    assert storage.files() == []
    for late in (lambda: staged.write(b"x"), staged.finish, lambda: storage.store.put_bundle_file(DOC, "a", staged)):
        with pytest.raises(UploadEndedError):
            late()
    assert storage.files() == []


def test_a_staged_file_does_not_make_a_document(storage):
    staged = _stage(storage.store, OLD)
    assert storage.store.list_doc_ids() == []
    assert storage.store._has_files(DOC, local._default_shared_scope()) is False
    staged.abort()


@pytest.mark.parametrize("rel", ["../a", ".upload-claim.json", "a\0b"])
def test_no_file_is_staged_for_a_path_that_is_refused(storage, rel):
    with pytest.raises(PermissionError):
        storage.store.stage_file(DOC, rel)
    assert storage.files() == []


def test_of_two_files_staged_for_one_path_the_last_stored_is_there_whole(storage):
    store = storage.store
    first, second = store.stage_file(DOC, "files/a.bin"), store.stage_file(DOC, "files/a.bin")
    for start in range(0, len(NEW), PIECE_SIZE):
        first.write(OLD[start : start + PIECE_SIZE])
        second.write(NEW[start : start + PIECE_SIZE])
    for staged, data in ((second, NEW), (first, OLD)):
        store.put_bundle_file(DOC, "files/a.bin", staged.finish())
        assert store.get_file_bytes(DOC, "a.bin") == data
    assert storage.files() == [f"shared/{DOC}/files/a.bin"]


def test_a_stored_database_is_the_staged_one(storage, tmp_path):
    from paradoc.db import DbManager, PlotData

    for caption in ("first", "second"):
        db = DbManager(tmp_path / f"{caption}.sqlite")
        db.add_plot(PlotData(key="p", plot_type="custom", data={}, caption=caption))
        db.close()
        staged = _stage(storage.store, (tmp_path / f"{caption}.sqlite").read_bytes(), "paradoc.sqlite")
        storage.store.put_bundle_file(DOC, "paradoc.sqlite", staged.finish())
        assert storage.store.get_plot(DOC, "p").caption == caption


def test_what_a_killed_server_left_is_removed_after_an_hour(folder):
    parts = folder.root / ".uploads"
    parts.mkdir(parents=True)
    for name, age in (("old.part", 3700), ("recent.part", 3500)):
        (parts / name).write_bytes(b"x")
        os.utime(parts / name, (time.time() - age,) * 2)
    folder.store.remove_abandoned_uploads()
    assert folder.files() == [".uploads/recent.part"]
    os.utime(parts / "recent.part", (0, 0))
    folder.store.put_bundle_file(DOC, "a", b"x")
    assert folder.files() == [f"shared/{DOC}/a"]


def test_a_document_on_another_file_system_gets_a_copy(folder, monkeypatch):
    replace = os.replace

    def refusing(source, target):
        if os.path.dirname(source) != os.path.dirname(target):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        replace(source, target)

    monkeypatch.setattr(os, "replace", refusing)
    folder.store.put_bundle_file(DOC, "files/a.bin", _stage(folder.store, OLD).finish())
    assert folder.store.get_file_bytes(DOC, "a.bin") == OLD
    assert folder.files() == [f"shared/{DOC}/files/a.bin"]


@pytest.mark.parametrize("staged", [True, False])
def test_a_file_that_stays_in_use_is_kept_and_the_new_one_is_gone(folder, monkeypatch, staged):
    """Windows refuses to replace a file that is open."""
    folder.store.put_bundle_file(DOC, "files/a.bin", OLD)
    tries = []

    def refuse(source, target):
        tries.append(target)
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(os, "replace", refuse)
    monkeypatch.setattr(
        local, "time", type("Clock", (), {"sleep": lambda s: None, "time": time.time, "monotonic": time.monotonic})
    )
    with pytest.raises(FileBusyError, match="a.bin"):
        data = _stage(folder.store, NEW).finish() if staged else NEW
        folder.store.put_bundle_file(DOC, "files/a.bin", data)
    assert len(tries) > 5
    assert folder.store.get_file_bytes(DOC, "a.bin") == OLD
    assert folder.files() == [f"shared/{DOC}/files/a.bin"]


# ---------------- out of the store ----------------


@not_on_windows
def test_a_file_replaced_while_it_is_read_stays_the_one_that_was_opened(storage):
    store = storage.store
    store.put_bundle_file(DOC, "files/a.bin", OLD)
    stored = store.open_file(DOC, "a.bin")
    got = stored.piece()
    store.put_bundle_file(DOC, "files/a.bin", NEW)
    assert len(got) == PIECE_SIZE
    assert got + stored.read_all() == OLD
    after = store.open_file(DOC, "a.bin")
    assert after.tag != stored.tag
    assert after.read_all() == NEW


def test_a_part_of_a_file(storage):
    storage.store.put_bundle_file(DOC, "files/a.bin", OLD)
    for start, end in ((0, len(OLD)), (0, 1), (300_000, 900_001), (len(OLD) - 1, len(OLD))):
        stored = storage.store.open_file(DOC, "a.bin")
        stored.only(start, end)
        assert stored.left == end - start
        assert stored.read_all() == OLD[start:end]


def test_a_part_of_an_object_replaced_meanwhile_is_refused(tmp_path):
    store = Objects(tmp_path).store
    store.put_bundle_file(DOC, "files/a.bin", OLD)
    replaced, deleted = store.open_file(DOC, "a.bin"), store.open_file(DOC, "a.bin")
    store.put_bundle_file(DOC, "files/a.bin", NEW)
    with pytest.raises(FileReplacedError):
        replaced.only(10, 20)
    store.delete_doc(DOC)
    with pytest.raises(FileReplacedError):
        deleted.only(10, 20)


@not_on_windows
def test_a_file_that_gets_shorter_while_it_is_read_is_an_error(folder):
    folder.store.put_bundle_file(DOC, "files/a.bin", OLD)
    stored = folder.store.open_file(DOC, "a.bin")
    stored.piece()
    os.truncate(folder.root / "shared" / DOC / "files" / "a.bin", 10)
    with pytest.raises(OSError, match="too early"):
        stored.read_all()


def test_a_manifest_over_the_limit_is_not_read(storage, tmp_path, caplog):
    store = storage.store
    for doc_id in ("large", "small"):
        write_manifest(tmp_path / doc_id, doc_id=doc_id)
        text = (tmp_path / doc_id / "manifest.json").read_bytes()
        size = MAX_MANIFEST_SIZE + (doc_id == "large")
        store.put_bundle_file(doc_id, "manifest.json", text.ljust(size))
        assert json.loads(text)["doc_id"] == doc_id
    assert store.list_doc_ids() == ["small"]
    assert store.get_bundle_manifest("large") is None
    assert store.get_bundle_manifest("small").doc_id == "small"
    assert "'large'" in caplog.text and str(MAX_MANIFEST_SIZE) in caplog.text
