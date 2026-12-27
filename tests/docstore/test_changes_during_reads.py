"""Reads from a folder in which documents are stored and deleted meanwhile."""

from __future__ import annotations

import asyncio
import functools
import logging
import pathlib
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pytest

from paradoc.db import DbManager, PlotData, ThreeDData, dataframe_to_table_data
from paradoc.docstore import LocalDocStore, write_manifest

DOC = "doc_a"
GLB = b"glb" * 100
STRESS_S = 8  # a slow machine ends the test with real files after this time, with fewer rounds


@pytest.fixture(scope="module")
def bundle(tmp_path_factory) -> Path:
    """A document with one item of every kind; the tests work on copies."""
    out = tmp_path_factory.mktemp("source") / DOC
    out.mkdir()
    write_manifest(out, doc_id=DOC)
    for rel, data in {
        "files/a.txt": b"file",
        "static/manifest.json": b"{}",
        "static/sections/0.json": b"section",
        "assets/presets.json": b"presets",
        "assets/3d/m1.glb": GLB,
        "assets/3d/m1.png": b"poster",
        "assets/3d/m1/mesh.bin": b"mesh",
    }.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(data)
    db = DbManager(out / "paradoc.sqlite")
    frame = pd.DataFrame({"a": ["x"]})
    db.add_table(dataframe_to_table_data(key="t1", df=frame, caption="", show_index=False))
    db.add_plot(PlotData(key="p1", plot_type="custom", data={}, caption=""))
    db.add_three_d(
        ThreeDData(
            key="m1",
            glb_path="assets/3d/m1.glb",
            format="glb",
            camera_pos="iso_3",
            caption="",
            sha256="0" * 64,
            size=len(GLB),
            source_type="cad_model_file",
            metadata={"image_path": "assets/3d/m1.png"},
        )
    )
    db.close()
    return out


@pytest.fixture
def root(tmp_path, bundle) -> Path:
    shutil.copytree(bundle, tmp_path / "root" / "shared" / DOC)
    return tmp_path / "root"


def _download(store, doc_id):
    async def read():
        try:
            chunks = await store.open_binary(doc_id, "m1")
        except (KeyError, FileNotFoundError):
            return None
        return b"".join([chunk async for chunk in chunks])

    return asyncio.run(read())


def _upload(store, doc_id):
    store.put_bundle_file(doc_id, "files/new.txt", b"new")
    return store.get_file_bytes(doc_id, "new.txt")


DATABASE_READS = {
    "table": lambda store, doc_id: store.get_table(doc_id, "t1"),
    "plot": lambda store, doc_id: store.get_plot(doc_id, "p1"),
    "3d-meta": lambda store, doc_id: store.get_three_d_meta(doc_id, "m1"),
}
FILE_READS = {
    "file": lambda store, doc_id: store.get_file_bytes(doc_id, "a.txt"),
    "static-file": lambda store, doc_id: store.get_static_file_bytes(doc_id, "sections/0.json"),
    "static-file-tag": lambda store, doc_id: store.get_static_file_tag(doc_id, "sections/0.json"),
    "section": lambda store, doc_id: store.get_static_section_bytes(doc_id, 0),
    "presets": lambda store, doc_id: store.get_presets_bytes(doc_id),
    "3d-poster": lambda store, doc_id: store.get_three_d_poster(doc_id, "m1"),
    "3d-fea": lambda store, doc_id: store.get_three_d_fea_artefact(doc_id, "m1", "mesh.bin"),
    "3d-blob": _download,
    "bundle-manifest": lambda store, doc_id: store.get_bundle_manifest(doc_id),
}
READS = {**DATABASE_READS, **FILE_READS}
LISTINGS = {
    "list-files": lambda store, doc_id: store.list_bundle_files(doc_id),
    "list-documents": lambda store, doc_id: store.list_doc_ids(),
}
CHANGES = {"upload": _upload, "delete": lambda store, doc_id: store.delete_doc(doc_id)}
ACTIONS = {**READS, **LISTINGS, **CHANGES}

by_name = pytest.mark.parametrize("name", ACTIONS)


# ---------------- a path is looked up while its file is being deleted ----------------


class Lookups:
    """Counts the calls of ``Path.resolve`` and lets chosen ones answer as Windows can during a delete."""

    def __init__(self, monkeypatch):
        self.count = 0
        self.elsewhere = ()
        resolve = pathlib.Path.resolve

        def answer(path, *args, **kwargs):
            number, self.count = self.count, self.count + 1
            if number in self.elsewhere:
                # Each deleted file gets a name of its own there.
                return Path(Path(path).absolute().anchor, "$Extend", "$Deleted", f"{number:016X}")
            return resolve(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "resolve", answer)

    def start(self, elsewhere=()):
        self.count, self.elsewhere = 0, elsewhere


@pytest.fixture
def lookups(monkeypatch):
    return Lookups(monkeypatch)


@pytest.mark.parametrize("doc_id", [DOC, "gone"])
@by_name
def test_one_lookup_that_answers_with_a_path_elsewhere_changes_nothing(name, doc_id, root, lookups, tmp_path):
    def run(elsewhere=()):
        copy = tmp_path / "copy"
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(root, copy)
        store = LocalDocStore(copy)
        lookups.start(elsewhere)
        result = ACTIONS[name](store, doc_id)
        return result is not None if name == "static-file-tag" else result

    expected = run()
    if name != "upload":
        assert bool(expected) == (doc_id == DOC or name == "list-documents")
    calls = lookups.count
    assert calls
    for number in range(calls):
        assert run({number}) == expected, f"lookup {number} of {calls}"
        assert lookups.count == calls + 1


def test_several_lookups_in_a_row_that_answer_with_other_paths_change_nothing(root, lookups):
    store = LocalDocStore(root)
    lookups.start({1, 2, 3})
    assert store.get_table(DOC, "t1") is not None


def test_a_path_that_never_settles_is_refused(root, lookups):
    store = LocalDocStore(root)
    lookups.start(range(1, 1000))
    with pytest.raises(PermissionError, match="escapes"):
        store.get_table(DOC, "t1")
    assert lookups.count < 10


def test_a_path_without_links_is_looked_up_once(root, lookups):
    store = LocalDocStore(root)
    lookups.start()
    store.get_table(DOC, "t1")
    assert lookups.count == 2  # the folder of the scope and that of the document


# ---------------- paths that lead outside ----------------


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("links can't be created here")


def _refused(action, store, doc_id) -> bool:
    """Whether nothing was read or changed, with an error or without."""
    try:
        return not action(store, doc_id)
    except PermissionError as exc:
        assert "secret" in doc_id or "secret" not in str(exc)  # not where a link leads
        return True


@pytest.mark.parametrize("name", [n for n in ACTIONS if n != "list-documents"])
def test_a_document_that_is_a_link_to_the_outside_is_refused(name, root, bundle, tmp_path, caplog):
    outside = tmp_path / "secret"
    shutil.copytree(bundle, outside)
    before = sorted(outside.rglob("*"))
    _link(root / "shared" / "linked", outside)
    store = LocalDocStore(root)
    with caplog.at_level(logging.WARNING):
        assert _refused(ACTIONS[name], store, "linked")
    assert sorted(outside.rglob("*")) == before
    assert repr(str(outside.resolve())) in caplog.text


@pytest.mark.parametrize(
    "name, folder",
    [
        ("file", "files"),
        ("static-file", "static/sections"),
        ("static-file-tag", "static/sections"),
        ("section", "static/sections"),
        ("presets", "assets"),
        ("3d-poster", "assets"),
        ("3d-fea", "assets/3d/m1"),
        ("3d-blob", "assets"),
        ("upload", "files"),
    ],
)
def test_a_file_that_is_a_link_to_the_outside_is_refused(name, folder, root, bundle, tmp_path, caplog):
    outside = tmp_path / "secret"
    shutil.copytree(bundle, outside)
    before = sorted(outside.rglob("*"))
    changed = root / "shared" / DOC / folder
    if folder == "files" or folder == "assets/3d/m1":
        # These two folders are where their check starts, so the link is the file in it.
        for entry in list(changed.iterdir()):
            entry.unlink()
            _link(entry, outside / folder / entry.name)
        _link(changed / "new.txt", outside / "files" / "a.txt")
    else:
        shutil.rmtree(changed)
        _link(changed, outside / folder)
    store = LocalDocStore(root)
    with caplog.at_level(logging.WARNING):
        assert _refused(ACTIONS[name], store, DOC)
    assert sorted(outside.rglob("*")) == before
    assert (outside / "files" / "a.txt").read_bytes() == b"file"
    assert "secret" in caplog.text


@pytest.mark.parametrize("outside", ["..", "../../secret", f"{DOC}/../../../secret", "absolute"])
@pytest.mark.parametrize("name", [n for n in ACTIONS if n != "list-documents"])
def test_a_doc_id_that_leads_outside_is_refused(name, outside, root, bundle, tmp_path):
    secret = tmp_path / "secret"
    shutil.copytree(bundle, secret)
    before = sorted(tmp_path.rglob("*"))
    doc_id = str(secret) if outside == "absolute" else outside
    assert _refused(ACTIONS[name], LocalDocStore(root), doc_id)
    assert sorted(tmp_path.rglob("*")) == before


def test_a_link_inside_the_document_is_followed(root):
    _link(root / "shared" / DOC / "files" / "b.txt", root / "shared" / DOC / "files" / "a.txt")
    assert LocalDocStore(root).get_file_bytes(DOC, "b.txt") == b"file"


# ---------------- a file is deleted between the look at it and the read ----------------


@pytest.fixture
def before_open(monkeypatch):
    """Call a function with the path of each file that is about to be opened through a Path."""

    def _set(call):
        original = pathlib.Path.open

        def opening(path, *args, **kwargs):
            call(path)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, "open", opening)

        # Python 3.14 reads without `Path.open`.
        read_bytes = pathlib.Path.read_bytes
        monkeypatch.setattr(pathlib.Path, "read_bytes", lambda path: (call(path), read_bytes(path))[1])

    return _set


OPENED = [n for n in FILE_READS if n not in ("static-file-tag", "bundle-manifest")]


@pytest.mark.parametrize("name", OPENED)
def test_a_file_deleted_just_before_it_is_opened_is_missing(name, root, before_open):
    store = LocalDocStore(root)
    assert READS[name](store, DOC)
    deleted = []

    def delete(path):
        if path.exists():
            deleted.append(path)
            path.unlink()

    before_open(delete)
    assert READS[name](store, DOC) is None
    assert deleted


@pytest.mark.parametrize("name", OPENED)
def test_a_file_that_is_refused_once_is_read(name, root, before_open):
    """Windows refuses access for a moment while a file is being deleted or written."""
    store = LocalDocStore(root)
    expected = READS[name](store, DOC)
    refused = []

    def refuse(path):
        if not refused:
            refused.append(path)
            raise PermissionError(13, "Access is denied", str(path))

    before_open(refuse)
    assert READS[name](store, DOC) == expected
    assert refused


# ---------------- real files, all the time ----------------


def _insist(change):
    """Do ``change``. Windows refuses it while a reader has the file open: then again, for a while."""
    ends = time.monotonic() + 20
    while True:
        try:
            return change()
        except OSError as exc:
            # A refusal by the store itself has no error number of Windows.
            if getattr(exc, "winerror", None) is None or time.monotonic() > ends:
                raise


def test_reads_go_on_while_a_document_is_stored_and_deleted_many_times(tmp_path, bundle, request):
    """Each read finds the item or nothing. How often a read meets a change is left to chance: hence the rounds."""
    root = tmp_path / "root"
    (root / "shared").mkdir(parents=True)
    store = LocalDocStore(root)
    stored = ["paradoc.sqlite", "files/a.txt", "static/sections/0.json", "assets/3d/m1.glb", "manifest.json"]
    files = [(rel, (bundle / rel).read_bytes()) for rel in stored]
    reads = {**READS, **LISTINGS}
    done = threading.Event()

    def read(first: int) -> set[tuple[str, bool]]:
        order = [*reads.items()][first:] + [*reads.items()][:first]
        seen = set()
        while not done.is_set():
            for name, action in order:
                seen.add((name, bool(action(store, DOC))))
        return seen

    # Otherwise the writer waits up to 5 ms for the readers after every file operation.
    request.addfinalizer(functools.partial(sys.setswitchinterval, sys.getswitchinterval()))
    sys.setswitchinterval(1e-4)
    with ThreadPoolExecutor(3) as pool:
        readers = [pool.submit(read, i % len(reads)) for i in range(3)]
        try:
            ends = time.monotonic() + STRESS_S
            rounds = 0
            while rounds < 400 and time.monotonic() < ends and not any(r.done() for r in readers):
                for rel, data in files:
                    _insist(lambda: store.put_bundle_file(DOC, rel, data))
                _insist(lambda: store.delete_doc(DOC))
                assert not (root / "shared" / DOC).exists()
                rounds += 1
        finally:
            done.set()
        seen = set().union(*(r.result(60) for r in readers))
    print(f"{rounds} rounds")
    assert {found for _, found in seen} == {True, False}
