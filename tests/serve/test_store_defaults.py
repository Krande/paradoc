"""The routes over a store that has only the methods every store had before files were opened."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.docstore import DocStore  # noqa: E402
from paradoc.serve import create_app  # noqa: E402

PLOTS = {"p": {"figure": {"data": []}, "caption": "P"}}


class Dedicated(DocStore):
    """Each static file comes from the method of its own; there is no `get_static_file_bytes`."""

    def list_doc_ids(self, scope=None):
        return ["doc"]

    def get_table(self, doc_id, key, *, scope=None):
        return None

    get_plot = get_three_d_meta = get_table

    def open_three_d(self, doc_id, key, *, scope=None):
        raise KeyError(key)

    def get_static_manifest_bytes(self, doc_id, *, scope=None):
        return b'{"manifest": 1}'

    def get_static_section_bytes(self, doc_id, idx, *, scope=None):
        return b'{"section": %d}' % idx if idx in (0, 12) else None

    def get_static_plots_bytes(self, doc_id, *, scope=None):
        return json.dumps(PLOTS).encode()

    def get_static_tables_bytes(self, doc_id, *, scope=None):
        return b'{"tables": 1}'

    def get_static_images_bytes(self, doc_id, *, scope=None):
        return b'{"images": 1}'


class General(Dedicated):
    """The dedicated methods find nothing, and the general one has every file."""

    def _none(self, *args, **kwargs):
        return None

    get_static_manifest_bytes = get_static_section_bytes = get_static_plots_bytes = _none
    get_static_tables_bytes = get_static_images_bytes = _none

    def get_static_file_bytes(self, doc_id, rel, *, scope=None):
        files = {
            "manifest.json": b'{"manifest": 1}',
            "sections/0.json": b'{"section": 0}',
            "sections/12.json": b'{"section": 12}',
            "plots.json": json.dumps(PLOTS).encode(),
            "tables.json": b'{"tables": 1}',
            "images.json": b'{"images": 1}',
        }
        return files.get(rel)


@pytest.mark.parametrize("store", [Dedicated, General])
@pytest.mark.parametrize(
    "route, expected",
    [
        ("manifest", {"manifest": 1}),
        ("sections/0", {"section": 0}),
        ("sections/12", {"section": 12}),
        ("plots", PLOTS),
        ("tables", {"tables": 1}),
        ("images", {"images": 1}),
        ("plots/p/figure", PLOTS["p"]),
    ],
)
def test_a_static_file_comes_from_the_method_the_store_has(store, route, expected):
    res = TestClient(create_app(doc_store=store())).get(f"/api/docs/doc/{route}")
    assert (res.status_code, res.json()) == (200, expected)


@pytest.mark.parametrize("store", [Dedicated, General])
def test_the_plot_index_and_missing_files(store):
    client = TestClient(create_app(doc_store=store()))
    assert client.get("/api/docs/doc/plots-index").json()["p"]["caption"] == "P"
    for route in ("sections/1", "sections/-1", "plots/none/figure"):
        assert client.get(f"/api/docs/doc/{route}").status_code == 404
