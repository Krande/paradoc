"""S3DocStore on a bundle that has no sqlite file, against an in-memory object store (no network)."""

from __future__ import annotations

import asyncio

import pytest

obstore = pytest.importorskip("obstore")

from obstore.store import MemoryStore  # noqa: E402

from paradoc.db import DbManager, PlotData  # noqa: E402
from paradoc.docstore.s3 import S3DocStore  # noqa: E402


def test_unknown_keys_of_a_bundle_without_database(tmp_path):
    store = S3DocStore(
        bucket="demo-bucket", endpoint="http://localhost:1", region="us-east-1", cache_dir=tmp_path / "cache"
    )
    store._store = MemoryStore()
    obstore.put(store._store, "shared/plain/manifest.json", b"{}")

    assert store.get_table("plain", "p") is None
    assert store.get_plot("plain", "p") is None
    assert store.get_three_d_meta("plain", "p") is None
    assert store.get_three_d_poster("plain", "p") is None
    with pytest.raises(KeyError):
        asyncio.run(store.open_binary("plain", "p"))

    # The miss is not remembered: a database that arrives later is read.
    db = DbManager(tmp_path / "new.sqlite")
    db.add_plot(PlotData(key="p", plot_type="plotly", data={}, caption="c"))
    db.close()
    obstore.put(store._store, "shared/plain/paradoc.sqlite", (tmp_path / "new.sqlite").read_bytes())
    assert store.get_plot("plain", "p") is not None
