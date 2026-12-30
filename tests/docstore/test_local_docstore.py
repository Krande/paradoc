"""LocalDocStore: read paths & path-traversal protection."""

import asyncio
import hashlib
from pathlib import Path

import pandas as pd
import pytest

from paradoc.db import DbManager, ThreeDData, dataframe_to_table_data
from paradoc.docstore import LocalDocStore, local, write_manifest
from paradoc.docstore.scope import Scope


def _build_single_doc_bundle(tmp_path, doc_id="my_doc"):
    """Create a minimal bundle with a sqlite + a glb asset."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    write_manifest(bundle, doc_id=doc_id)

    db = DbManager(bundle / "paradoc.sqlite")
    df = pd.DataFrame({"a": [1, 2]})
    db.add_table(dataframe_to_table_data(key="t1", df=df, caption="x", show_index=False))

    glb_dir = bundle / "assets" / "3d"
    glb_dir.mkdir(parents=True)
    glb_bytes = b"GLBfake_content_bytes_xyz" * 200  # ~5KB
    glb_file = glb_dir / "fig1.glb"
    glb_file.write_bytes(glb_bytes)

    db.add_three_d(
        ThreeDData(
            key="fig1",
            glb_path="assets/3d/fig1.glb",
            format="glb",
            camera_pos="iso_3",
            caption="Caption",
            sha256=hashlib.sha256(glb_bytes).hexdigest(),
            size=len(glb_bytes),
            source_type="cad_model_file",
        )
    )
    db.close()
    return bundle, doc_id, glb_bytes


def test_get_table_round_trip(tmp_path):
    bundle, doc_id, _ = _build_single_doc_bundle(tmp_path)
    store = LocalDocStore(bundle)
    table = store.get_table(doc_id, "t1")
    assert table is not None
    assert table.key == "t1"


def test_get_three_d_meta_round_trip(tmp_path):
    bundle, doc_id, glb_bytes = _build_single_doc_bundle(tmp_path)
    store = LocalDocStore(bundle)
    meta = store.get_three_d_meta(doc_id, "fig1")
    assert meta is not None
    assert meta.size == len(glb_bytes)
    assert meta.sha256 == hashlib.sha256(glb_bytes).hexdigest()


def test_open_binary_streams_chunks(tmp_path):
    bundle, doc_id, glb_bytes = _build_single_doc_bundle(tmp_path)
    store = LocalDocStore(bundle)

    async def read_all():
        gen = await store.open_binary(doc_id, "fig1", chunk_size=1024)
        chunks = []
        async for chunk in gen:
            chunks.append(chunk)
        return b"".join(chunks)

    out = asyncio.run(read_all())
    assert out == glb_bytes


def test_open_binary_unknown_key(tmp_path):
    bundle, doc_id, _ = _build_single_doc_bundle(tmp_path)
    store = LocalDocStore(bundle)

    async def go():
        await store.open_binary(doc_id, "nope")

    with pytest.raises(KeyError):
        asyncio.run(go())


def test_traversal_attempt_rejected(tmp_path):
    # Multi-doc store: an empty root (no manifest, no db file) keeps `_is_single_doc()`
    # False, so the scope-relative traversal guard in `_bundle_dir` runs
    # (single-doc mode treats the root as the bundle and ignores doc_id).
    store = LocalDocStore(tmp_path)
    with pytest.raises((PermissionError, FileNotFoundError)):
        store._bundle_dir("../escape", Scope.shared())


def test_list_doc_ids_single(tmp_path):
    bundle, doc_id, _ = _build_single_doc_bundle(tmp_path)
    store = LocalDocStore(bundle)
    assert store.list_doc_ids() == [doc_id]


def test_republish_replaces_cached_metadata(tmp_path):
    """Uploading a new sqlite for an existing doc must not keep serving the old 3D metadata from the cached
    connection (a stale size truncates the streamed blob)."""
    (tmp_path / "v1").mkdir()
    (tmp_path / "v2").mkdir()
    src, doc_id, glb_bytes = _build_single_doc_bundle(tmp_path / "v1")
    root = tmp_path / "root"
    root.mkdir()
    store = LocalDocStore(root)
    for p in sorted(src.rglob("*")):
        if p.is_file():
            store.put_bundle_file(doc_id, p.relative_to(src).as_posix(), p.read_bytes())
    first = store.get_three_d_meta(doc_id, "fig1")
    assert first is not None and first.size == len(glb_bytes)

    src2, _, glb2 = _build_single_doc_bundle(tmp_path / "v2")
    glb2 = glb2 + b"more"
    (src2 / "assets" / "3d" / "fig1.glb").write_bytes(glb2)
    db = DbManager(src2 / "paradoc.sqlite")
    meta = db.get_three_d("fig1")
    meta.size, meta.sha256 = len(glb2), hashlib.sha256(glb2).hexdigest()
    db.add_three_d(meta)
    db.close()
    for p in sorted(src2.rglob("*")):
        if p.is_file():
            store.put_bundle_file(doc_id, p.relative_to(src2).as_posix(), p.read_bytes())

    second = store.get_three_d_meta(doc_id, "fig1")
    assert second is not None
    assert second.size == len(glb2)
    assert second.sha256 == hashlib.sha256(glb2).hexdigest()


def _files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def test_root_bundle_without_database_is_a_single_doc(tmp_path):
    write_manifest(tmp_path, doc_id="plain")
    before = _files(tmp_path)
    store = LocalDocStore(tmp_path)

    assert store.list_doc_ids() == ["plain"]
    assert store.list_doc_ids(Scope.user("u1")) == []
    assert store.get_bundle_manifest("plain").doc_id == "plain"
    assert store.get_table("plain", "nope") is None
    assert store.get_plot("plain", "nope") is None
    assert store.get_three_d_meta("plain", "nope") is None
    assert store.get_three_d_poster("plain", "nope") is None
    with pytest.raises(KeyError):
        asyncio.run(store.open_binary("plain", "nope"))
    # As for a root bundle with a database, its files can't be replaced or deleted through the store.
    with pytest.raises(PermissionError):
        store.put_bundle_file("plain", "files/a.txt", b"a")
    with pytest.raises(PermissionError):
        store.delete_doc("plain")
    # Looking for a key must not create a database in the served folder.
    assert _files(tmp_path) == before


def test_root_database_without_manifest_is_a_single_doc(tmp_path):
    bundle, _, _ = _build_single_doc_bundle(tmp_path)
    (bundle / "manifest.json").unlink()
    store = LocalDocStore(bundle)
    assert store.list_doc_ids() == ["bundle"]
    assert store.get_table("bundle", "t1") is not None


def test_root_database_with_an_unreadable_manifest_is_listed_by_its_folder(tmp_path, caplog):
    bundle, _, _ = _build_single_doc_bundle(tmp_path)
    (bundle / "manifest.json").write_bytes(b"")
    store = LocalDocStore(bundle)
    assert [store.list_doc_ids() for _ in range(3)] == [["bundle"]] * 3
    assert len(caplog.records) == 1
    assert store.get_table("bundle", "t1") is not None


def test_root_bundle_written_after_the_store_was_created(tmp_path):
    src, doc_id, _ = _build_single_doc_bundle(tmp_path)
    root = tmp_path / "root"
    store = LocalDocStore(root)
    assert store.list_doc_ids() == []

    write_manifest(root, doc_id=doc_id)
    assert store.list_doc_ids() == [doc_id]
    assert store.get_table(doc_id, "t1") is None

    # The database is copied after the manifest: an earlier miss must not hide it.
    (root / "paradoc.sqlite").write_bytes((src / "paradoc.sqlite").read_bytes())
    assert store.get_table(doc_id, "t1") is not None


@pytest.mark.parametrize(
    "text", ['{"docId": "other", "sections": []}', '{"doc_id": ', "[]"], ids=["export", "cut", "list"]
)
def test_other_manifest_in_a_multi_doc_root_is_not_a_bundle(tmp_path, text):
    """A static export also has a manifest.json, of another form."""
    write_manifest(tmp_path / "shared" / "plain", doc_id="plain")
    (tmp_path / "manifest.json").write_text(text, encoding="utf-8")
    assert LocalDocStore(tmp_path).list_doc_ids() == ["plain"]


# ---------------- resolved paths ----------------


@pytest.mark.parametrize(
    "path, expected",
    [
        (r"\\?\D:\x", r"D:\x"),
        (r"\\?\UNC\server\share\x", r"\\server\share\x"),
        (r"\\?\Volume{0a}\x", r"\\?\Volume{0a}\x"),
        (r"D:\x", r"D:\x"),
        ("/x", "/x"),
    ],
)
def test_the_prefix_of_a_windows_path_is_removed(path, expected):
    assert local._without_prefix(path) == expected


@pytest.mark.parametrize("given, expected", [(r"D:\x", r"D:\x"), (r"\\?\D:\x", r"\\?\D:\x")])
def test_only_a_prefix_that_was_not_given_is_removed(given, expected):
    """Otherwise an absolute doc_id with the prefix, refused until now, would be let through."""

    class Given:
        def __str__(self):
            return given

        def resolve(self):
            return Path(r"\\?\D:\x")

    assert str(local._resolve(Given())) == expected


def test_a_bundle_folder_is_resolved_without_the_prefix(tmp_path, monkeypatch):
    store = LocalDocStore(tmp_path)
    resolved = []
    resolve = local._resolve
    monkeypatch.setattr(local, "_resolve", lambda path: resolved.append(path) or resolve(path))
    assert store.get_table("gone", "t1") is None
    assert resolved == [tmp_path.resolve() / "shared", tmp_path.resolve() / "shared" / "gone"]


@pytest.mark.parametrize("outside", ["..", "../other", "a/../../other", "absolute"])
def test_paths_outside_are_refused(tmp_path, outside):
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "f.txt").write_bytes(b"x")
    root = tmp_path / "root"
    (root / "shared" / "doc" / "files").mkdir(parents=True)
    store = LocalDocStore(root)
    path = str(tmp_path / "other") if outside == "absolute" else outside

    with pytest.raises(PermissionError):
        store.get_table(path, "t1")
    for doc_id, rel_path in ((path, "f.txt"), ("doc", f"{path}/f.txt")):
        with pytest.raises(PermissionError):
            store.put_bundle_file(doc_id, rel_path, b"y")
    with pytest.raises(PermissionError):
        store.delete_doc(path)
    with pytest.raises(PermissionError):
        store.get_static_images_bytes(path)
    assert store.get_file_bytes(path, "f.txt") is None
    assert store.get_file_bytes("doc", str(tmp_path / "other" / "f.txt")) is None
    assert store.get_file_bytes("doc", "../../../../other/f.txt") is None
    assert (tmp_path / "other" / "f.txt").read_bytes() == b"x"
