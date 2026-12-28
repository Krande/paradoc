"""Lazy plot endpoints: ``<doc>/plots-index`` and ``<doc>/plots/{key}/figure``.

The reader fetches the small index at load and one plot's figure when it goes interactive. New
bundles carry ``static/plots_index.json`` + ``static/_plots/<key>.json``; bundles published
before that have only ``static/plots.json`` and are served out of it.
"""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.docstore.static_plots import (  # noqa: E402
    PLOT_INDEX_FILE,
    compact_json,
    index_from_bulk,
    plot_file_name,
)
from paradoc.serve import create_app  # noqa: E402

PLOTS = {
    "sine": {"key": "sine", "plot_type": "line", "figure": {"data": [{"y": [0, 1, 0]}]}, "caption": "Sine"},
    "bars": {"key": "bars", "plot_type": "bar", "figure": {"data": [{"type": "bar"}]}, "caption": "Bars"},
}


def _single_doc_bundle(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "static").mkdir(parents=True)
    write_manifest(bundle, doc_id="doc")
    (bundle / "paradoc.sqlite").touch()  # marks the root as a single-doc bundle
    return bundle


def _bundle(tmp_path, *, split: bool):
    bundle = _single_doc_bundle(tmp_path)
    static = bundle / "static"
    # A legacy bundle as it was published: pretty-printed bulk file only.
    (static / "plots.json").write_text(json.dumps(PLOTS, indent=2), encoding="utf-8")
    if split:
        for key, plot in PLOTS.items():
            p = static / plot_file_name(key)
            p.parent.mkdir(exist_ok=True)
            p.write_text(compact_json(plot), encoding="utf-8")
        (static / PLOT_INDEX_FILE).write_text(compact_json(index_from_bulk(PLOTS)), encoding="utf-8")
    return bundle


@pytest.mark.parametrize("split", [True, False], ids=["split", "legacy-bulk"])
def test_plot_index_lists_keys_without_figures(tmp_path, split):
    client = TestClient(create_app(doc_store=LocalDocStore(_bundle(tmp_path, split=split))))
    res = client.get("/api/docs/doc/plots-index")
    assert res.status_code == 200
    index = res.json()
    assert set(index) == {"sine", "bars"}
    assert index["sine"]["caption"] == "Sine"
    assert index["sine"]["file"] == "_plots/sine.json"
    assert "figure" not in index["sine"]


@pytest.mark.parametrize("split", [True, False], ids=["split", "legacy-bulk"])
def test_plot_figure_serves_one_plot(tmp_path, split):
    client = TestClient(create_app(doc_store=LocalDocStore(_bundle(tmp_path, split=split))))
    res = client.get("/api/docs/doc/plots/bars/figure")
    assert res.status_code == 200
    assert res.json() == PLOTS["bars"]
    assert client.get("/api/docs/doc/plots/nope/figure").status_code == 404


def test_plot_index_empty_without_plots(tmp_path):
    bundle = _single_doc_bundle(tmp_path)
    client = TestClient(create_app(doc_store=LocalDocStore(bundle)))
    assert client.get("/api/docs/doc/plots-index").json() == {}
    assert client.get("/api/docs/doc/plots/sine/figure").status_code == 404


def test_plot_figure_key_cannot_escape_static(tmp_path):
    bundle = _bundle(tmp_path, split=True)
    (bundle / "secret.json").write_text('{"x": 1}', encoding="utf-8")
    client = TestClient(create_app(doc_store=LocalDocStore(bundle)))
    # A key that is not a plain file name maps to a hashed file name, never a path.
    assert client.get("/api/docs/doc/plots/..%2F..%2Fsecret/figure").status_code == 404
    assert plot_file_name("../../secret").startswith("_plots/")
    assert "/" not in plot_file_name("a/b")[len("_plots/") :]


def test_local_store_static_file_bytes_stays_in_static(tmp_path):
    bundle = _bundle(tmp_path, split=True)
    (bundle / "outside.json").write_text("{}", encoding="utf-8")
    store = LocalDocStore(bundle)
    assert store.get_static_file_bytes("doc", PLOT_INDEX_FILE) is not None
    assert store.get_static_file_bytes("doc", "../outside.json") is None


# ── The parsed plots.json is kept only while the stored file is the same ──

FIGURE = "/api/docs/doc/plots/sine/figure"


def _bulk(caption: str) -> bytes:
    return json.dumps({"sine": {**PLOTS["sine"], "caption": caption}}).encode("utf-8")


class _CountingReads:
    """Mixin: counts the reads of plots.json, and may hold one back after it has opened the file."""

    reads = 0
    hold = None

    def open_static_file(self, doc_id, rel, **kwargs):
        stored = super().open_static_file(doc_id, rel, **kwargs)
        if rel != "plots.json":
            return stored
        self.reads += 1
        if self.hold is not None:
            has_content, go_on = self.hold
            self.hold = None
            has_content.set()
            go_on.wait(60)
        return stored


class _LocalStore(_CountingReads, LocalDocStore):
    pass


def _s3_store(tmp_path, objects=None):
    pytest.importorskip("obstore")
    from obstore.store import MemoryStore

    from paradoc.docstore.s3 import S3DocStore

    class _S3Store(_CountingReads, S3DocStore):
        pass

    store = _S3Store(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=tmp_path / "cache")
    store._store = objects if objects is not None else MemoryStore()
    return store


@pytest.fixture(params=["local", "s3"])
def two_servers(request, tmp_path):
    """Two stores over the same storage, as in two server processes."""
    if request.param == "local":
        root = tmp_path / "root"
        root.mkdir()
        return _LocalStore(root), _LocalStore(root)
    first = _s3_store(tmp_path / "a")
    return first, _s3_store(tmp_path / "b", first._store)


def _upload(client, data: bytes):
    assert client.put("/api/scopes/shared/docs/doc/bundle/static/plots.json", content=data).status_code == 200


def test_bulk_plots_are_read_once_while_unchanged(two_servers):
    store, _ = two_servers
    client = TestClient(create_app(doc_store=store))
    _upload(client, _bulk("first"))
    for _ in range(3):
        assert client.get(FIGURE).json()["caption"] == "first"
    assert store.reads == 1


@pytest.mark.parametrize("writer", [0, 1], ids=["same-process", "other-process"])
def test_replaced_or_deleted_plots_are_not_served(two_servers, writer):
    clients = [TestClient(create_app(doc_store=s)) for s in two_servers]
    reader = clients[0]
    _upload(clients[writer], _bulk("first"))
    assert reader.get(FIGURE).json()["caption"] == "first"
    _upload(clients[writer], _bulk("the second"))
    assert reader.get(FIGURE).json()["caption"] == "the second"
    assert reader.get("/api/docs/doc/plots-index").json()["sine"]["caption"] == "the second"
    assert clients[writer].delete("/api/scopes/shared/docs/doc").status_code == 200
    assert reader.get(FIGURE).status_code == 404
    assert reader.get("/api/docs/doc/plots-index").json() == {}


@pytest.mark.parametrize("change", ["upload", "delete"])
def test_a_read_under_way_does_not_bring_old_plots_back(two_servers, change):
    store, _ = two_servers
    client = TestClient(create_app(doc_store=store))
    _upload(client, _bulk("first"))
    has_content, go_on = store.hold = (threading.Event(), threading.Event())
    with ThreadPoolExecutor(1) as pool:
        under_way = pool.submit(client.get, FIGURE)
        try:
            assert has_content.wait(60)
            if change == "upload":
                _upload(client, _bulk("the second"))
            else:
                assert client.delete("/api/scopes/shared/docs/doc").status_code == 200
        finally:
            go_on.set()
        under_way.result()
    after = client.get(FIGURE)
    if change == "upload":
        assert after.json()["caption"] == "the second"
    else:
        assert after.status_code == 404


def test_plots_of_a_store_that_cannot_tell_a_change_are_not_kept(tmp_path):
    class Store(_LocalStore):
        def get_static_file_tag(self, *args, **kwargs):
            return None

    store = Store(tmp_path)
    client = TestClient(create_app(doc_store=store))
    _upload(client, _bulk("first"))
    assert [client.get(FIGURE).json()["caption"] for _ in range(2)] == ["first", "first"]
    assert store.reads == 2
