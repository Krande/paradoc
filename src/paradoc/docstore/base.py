"""Backend-neutral interface for serving a doc bundle.

Phase 5 and Phase 10 both consume this. The two implementations
(`LocalDocStore` and the future `S3DocStore`) share a contract that's
small enough to be obvious but specific enough to support chunked
binary streaming.

Each read method takes a :class:`paradoc.docstore.scope.Scope` so the
DocStore can resolve to ``<root>/<scope.prefix()>/<doc_id>/...``.
``Scope.shared()`` is the default for backwards-compat with single-doc
deployments; ``user`` and ``project`` scopes only make sense for
multi-doc S3-backed deployments.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, AsyncIterator, Callable, Optional, Sequence, TypeVar

from paradoc.db.models import PlotData, TableData, ThreeDData

from .scope import Scope

if TYPE_CHECKING:
    from .manifest import BundleManifest


_T = TypeVar("_T")
_R = TypeVar("_R")


def few_at_a_time(action: Callable[[_T], _R], items: Sequence[_T]) -> list[_R]:
    """``action`` of each item, in order; up to eight run at once, as each may wait for a remote storage."""
    if len(items) <= 1:
        return [action(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        return list(pool.map(action, items))


def _default_shared_scope() -> Scope:
    """Default scope for backwards-compat single-doc deployments."""
    return Scope.shared()


@dataclass(frozen=True)
class BundleFileEntry:
    """One file inside a doc bundle, as surfaced to the file-manifest UI.

    `rel_path` is bundle-relative (forward slashes), `size` is in bytes,
    `content_type` is a best-effort mimetype guess used by the frontend's
    "preview / download" affordance.
    """

    rel_path: str
    size: int
    content_type: str


@dataclass(frozen=True)
class DocGroup:
    """A named bucket of doc IDs surfaced to the doc-switcher UI.

    `key` is the stable identifier the API returns (e.g. ``"shared"``);
    `label` is what the UI shows. The `shared`/`user`/`project` split
    reflects the ownership model the deployment expects, but the backend
    is free to add or rename groups — the frontend renders whatever
    groups come back, in order.
    """

    key: str
    label: str
    doc_ids: tuple[str, ...]


def check_doc_id(doc_id: str) -> None:
    """Refuse a doc id that is not one plain path segment (empty, ``.``/``..``, or with a separator)."""
    if not doc_id or doc_id in (".", "..") or "/" in doc_id or "\\" in doc_id:
        raise PermissionError(f"doc_id {doc_id!r} is not a single path segment")


class ThreadedChunks:
    """Async iterator over a blocking ``read``, called once per chunk in a worker thread.

    The event loop stays free while storage answers, and only the chunk being sent is held in memory.
    ``read`` returns ``b""`` at the end. ``close`` runs in a worker thread too, at the end or in
    :meth:`aclose`. It is a class and not an async generator because closing a generator that was
    never started skips its ``finally``, which would leave the source open.
    """

    def __init__(self, read: Callable[[], bytes], close: Optional[Callable[[], None]] = None) -> None:
        self._read = read
        self._close = close
        self._done = False

    def __aiter__(self) -> "ThreadedChunks":
        return self

    async def __anext__(self) -> bytes:
        if not self._done:
            chunk = await asyncio.to_thread(self._read)
            if chunk:
                return chunk
            await self.aclose()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._done = True
        close, self._close = self._close, None
        if close is not None:
            await asyncio.to_thread(close)


class DocStore(ABC):
    """Read-only access to a built doc bundle, independent of storage.

    Path-style methods take a :class:`Scope` and resolve to
    ``<root>/<scope.prefix()>/<doc_id>/...``. When no scope is passed,
    they default to ``Scope.shared()`` for backwards-compat.
    """

    @abstractmethod
    def list_doc_ids(self, scope: Optional["Scope"] = None) -> list[str]:
        """All doc IDs the store can serve within ``scope``.

        A document whose manifest can't be read is left out, with a warning in the log, and does not
        keep the others from being listed.
        """

    def list_manifests(self, scope: Optional["Scope"] = None) -> list[tuple[str, Optional["BundleManifest"]]]:
        """The documents of :meth:`list_doc_ids`, each with its manifest, or None where there is none.

        For a store that reads the manifests to list the documents, this saves reading them twice.
        """

        def read(doc_id: str):
            try:
                return doc_id, self.get_bundle_manifest(doc_id, scope=scope)
            except Exception:
                return doc_id, None

        return few_at_a_time(read, self.list_doc_ids(scope))

    def list_bundle_files(self, doc_id: str, *, scope: Optional["Scope"] = None) -> list[BundleFileEntry]:
        """Enumerate every file inside the doc's bundle directory.

        Used by the options-panel "Files" view so users can inspect
        exactly what's shipped in a report — markdown sections, GLBs,
        baked FEA artefacts, posters, the SQLite db, the lot.

        Default returns an empty list; backends override.
        """
        return []

    def delete_doc(self, doc_id: str, *, scope: Optional["Scope"] = None) -> int:
        """Remove every file of the doc's bundle within ``scope``.

        Returns the number of files removed; 0 means there was no such doc. Implementations must
        refuse a ``doc_id`` that is not a single path segment. Read-only stores raise
        ``NotImplementedError``.
        """
        raise NotImplementedError

    def put_bundle_file(
        self,
        doc_id: str,
        rel_path: str,
        data: bytes,
        *,
        scope: Optional["Scope"] = None,
    ) -> None:
        """Write ``data`` to ``<bundle>/<rel_path>`` within the doc.

        Used by the upload route the ``paradoc publish`` CLI hits.
        Implementations must reject path-traversal and overwrite-safe
        the destination atomically when possible. Read-only stores
        raise ``NotImplementedError``.
        """
        raise NotImplementedError

    def get_file_bytes(
        self,
        doc_id: str,
        rel_path: str,
        *,
        scope: Optional["Scope"] = None,
    ) -> Optional[bytes]:
        """Return raw bytes of ``<bundle>/files/<rel_path>``.

        Backs the ``/api/docs/{doc_id}/files/{path}`` route so plain
        markdown image refs (``![](files/cad.png)``) work without going
        through the IndexedDB-embedding round-trip the static-mode SPA
        relies on. Implementations must reject any ``rel_path`` that
        escapes the bundle root (``..``, absolute paths, etc.).
        Returns ``None`` when the file is missing.
        """
        return None

    def get_bundle_manifest(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional["BundleManifest"]:
        """Return the parsed ``<bundle>/manifest.json`` for ``doc_id``.

        Used by aggregation endpoints (``/api/landing``) that want
        published_at + git provenance per doc without paying for the
        full static-bundle read. ``None`` if the manifest is missing or
        unparseable; callers fall back to id-only display.
        """
        return None

    def list_doc_groups(self) -> list[DocGroup]:
        """Return docs partitioned into named groups for the UI dropdown.

        Default implementation lists shared-scope docs and emits empty
        ``user`` / ``project`` placeholders. A future user-aware version
        will accept a :class:`paradoc.serve.auth.User` and surface the
        user's accessible projects.
        """
        all_ids = tuple(self.list_doc_ids(_default_shared_scope()))
        return [
            DocGroup(key="shared", label="Shared", doc_ids=all_ids),
            DocGroup(key="user", label="My docs", doc_ids=()),
            DocGroup(key="project", label="Project", doc_ids=()),
        ]

    @abstractmethod
    def get_table(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[TableData]: ...

    @abstractmethod
    def get_plot(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[PlotData]: ...

    @abstractmethod
    def get_three_d_meta(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[ThreeDData]: ...

    @abstractmethod
    async def open_binary(
        self,
        doc_id: str,
        key: str,
        *,
        scope: Optional["Scope"] = None,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[bytes]:
        """Open the binary payload (currently glb) and return its chunks of `chunk_size` bytes.

        The default size keeps the cost of one thread switch per chunk small beside the reading itself.
        Awaited on the event loop, so implementations must not block it (see :class:`ThreadedChunks`).
        A missing asset raises ``KeyError`` or ``FileNotFoundError`` here, not at the first chunk. The
        result has ``aclose()``, as an async generator has; a caller that stops early must await it.
        """

    def get_three_d_fea_artefact(
        self,
        doc_id: str,
        key: str,
        filename: str,
        *,
        scope: Optional["Scope"] = None,
    ) -> Optional[bytes]:
        """Return the bytes of an FEA artefact bundle file, or ``None``.

        The exporter copies adapy's `_assets/<case>/fea.*` tree under
        `<bundle>/assets/3d/<key>/` so the bundled report carries the
        same artefacts the standalone viewer's `load_fea_streaming.ts`
        path consumes (mesh GLB, edge / element sidecars, per-field
        blobs, manifest). This method resolves `<filename>` against
        that subtree with path-traversal protection.

        Default returns None; backends override.
        """
        return None

    def get_three_d_poster(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the poster PNG bytes for a 3D asset, or None.

        Reads `metadata.image_path` from the ThreeDData row (set by the
        figure-source filters) and fetches that bundle-relative path
        directly — bypasses the `files/`-scoped `get_file_bytes` so we
        can reach `assets/3d/<key>.png` which lives outside the
        bundle's user-files subtree.

        Default implementation returns None; backends override.
        """
        return None

    def get_static_manifest_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of the doc's static manifest.json.

        That's the DocManifest the frontend's static-mode loader expects
        (sections list, doc metadata) — distinct from the BundleManifest
        at the bundle root, which is paradoc-serve discovery metadata.
        Default implementation returns None; backends override.
        """
        return None

    def get_static_section_bytes(self, doc_id: str, idx: int, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of a section JSON (export_static layout)."""
        return None

    def get_static_plots_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of `static/plots.json` (pre-rendered Plotly
        figures keyed by plot key) — what the static-mode loader fetches as
        `plots.json` and the REST loader now consumes via the bulk endpoint.
        """
        return None

    def get_static_tables_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of `static/tables.json`."""
        return None

    def get_static_file_bytes(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of `static/<rel>`, or None when absent.

        Generic accessor for the static-export files that have no dedicated method (the plot index
        and the per-plot files, see `paradoc.docstore.static_plots`). `rel` is bundle-static-relative
        and must not escape `static/`.
        """
        return None

    def get_static_file_tag(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[str]:
        """Return a string that changes whenever `static/<rel>` is replaced, without reading the file.

        Lets a caller keep what it derived from the file for as long as the file is the same, whoever
        replaces it. None when the file is absent or the store can't tell: then nothing may be kept.
        """
        return None

    def get_static_images_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of `static/images.json` (embedded base64 image
        payloads keyed by image path)."""
        return None

    def get_presets_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        """Return the raw bytes of `assets/presets.json` — the camera
        preset map adapy emits at compile time. The 3D viewer needs this
        to mirror the static PNG's camera framing (preset names alone
        aren't enough; the viewer needs `distance`, `target`, etc.).
        """
        return None
