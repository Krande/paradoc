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
import json
import posixpath
import re
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Callable,
    Mapping,
    Optional,
    Sequence,
    TypeVar,
    Union,
)

from paradoc.db.models import PlotData, TableData, ThreeDData

from .scope import Scope
from .transfer import OpenFile, StagedFile, StagedInMemory, StoredFile
from .versions import VERSIONS_FOLDER, DocAtVersion, VersionGoneError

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
    if _name_anywhere(doc_id) == VERSIONS_FOLDER:
        raise PermissionError(f"doc_id {doc_id!r} is reserved")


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


# Created with the first file of a new document: says who is uploading it and since when. That user may add and
# replace its files until the time is over; a repeated upload does not change it.
UPLOAD_CLAIM_FILE = ".upload-claim.json"
UPLOAD_CLAIM_TTL_S = 3600.0
# What a claim is replaced with when an admin writes to the document: nobody's.
_ENDED_CLAIM = b'{"owner": null}'
# For a store without locks of its own, chosen by document id.
_upload_locks = tuple(threading.RLock() for _ in range(64))


def _upload_lock(doc_id: str) -> threading.RLock:
    return _upload_locks[hash(doc_id.casefold()) % len(_upload_locks)]


def _name_anywhere(part: str) -> str:
    """The one spelling for all names of a path segment that some file system takes for the same file.

    Some ignore case, trailing dots and spaces, or take a part after a colon as a stream of the file.
    """
    return part.casefold().split(":")[0].rstrip(". ")


def is_manifest_path(rel_path: str) -> bool:
    """Whether a bundle-relative path is the ``manifest.json`` of the bundle, on any file system."""
    return _name_anywhere(posixpath.normpath(rel_path.replace("\\", "/")).strip("/")) == "manifest.json"


def is_claim_path(rel_path: str) -> bool:
    """Whether a bundle-relative path is the claim file, or below it, on any file system."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p not in ("", ".")]
    return bool(parts) and _name_anywhere(parts[0]) == UPLOAD_CLAIM_FILE


def is_reserved_path(rel_path: str) -> bool:
    """Whether a bundle-relative path is, or is below, what the store keeps beside the files of a bundle."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p not in ("", ".")]
    return bool(parts) and _name_anywhere(parts[0]) in (UPLOAD_CLAIM_FILE, VERSIONS_FOLDER)


class DocExistsError(Exception):
    """An upload that may only add a new document, or repeat its own, would change another one."""


class DamagedClaimError(DocExistsError):
    """The doc's claim can't be read, as after a crash while it was written: only an admin can go on.

    An admin's upload replaces it with an ended one, an admin's delete removes it.
    """


class DocStore(ABC):
    """Read-only access to a built doc bundle, independent of storage.

    Path-style methods take a :class:`Scope` and resolve to
    ``<root>/<scope.prefix()>/<doc_id>/...``. When no scope is passed,
    they default to ``Scope.shared()`` for backwards-compat.
    """

    # Whether the store has the versions that `publish_version` makes live, see `versions.py`. One that has them takes
    # a :class:`DocAtVersion` as the ``doc_id`` of every read, and of `stage_file` and the methods that store a file.
    keeps_versions = False

    def at_version(self, doc_id: str, *, scope: Optional["Scope"] = None) -> str:
        """``doc_id`` at the version that is live now, so that several reads give files of one version.

        One that names a version stays as it is. Raises :class:`VersionGoneError` when that can't be had.
        """
        if isinstance(doc_id, DocAtVersion):
            raise VersionGoneError(f"this store has no versions of {str(doc_id)!r}")
        return doc_id

    def check_version(self, doc_id: str, *, scope: Optional["Scope"] = None) -> None:
        """After a file was not found: raise :class:`VersionGoneError` if the reader's version itself is gone."""

    def check_upload_version(self, doc_id: DocAtVersion, *, scope: "Scope") -> None:
        """Raise :class:`PublishError` for a version that is live or was: it takes no files any more."""

    def publish_version(
        self, doc_id: str, version: str, files: Mapping[str, int], *, scope: "Scope", owner: Optional[str] = None
    ) -> None:
        """Make an uploaded version live, in one step for every reader, and remove what is no longer needed.

        ``files`` has the size of every file by its path. Raises :class:`PublishError` when one is not there with that
        size, or the version can't be made live otherwise. With ``owner``, a user who may only change a document
        they are uploading, it raises :class:`DocExistsError` as :meth:`check_upload` does; without, it ends the claim
        of the document's uploader. A repeated call does nothing.
        """
        raise NotImplementedError

    def _alone(self, doc_id: str, scope: "Scope") -> AbstractContextManager[None]:
        """Held while the document is changed. The thread that holds it may take it again.

        Order: a change takes this first and then waits for the reads of the document's database. So nothing that
        reads from a database may take it.
        """
        return _upload_lock(doc_id)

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

        Returns the number of files removed; 0 means there was no such doc. The upload claim counts
        only when nothing else was stored. Implementations must refuse a ``doc_id`` that is not a single
        path segment, and hold the doc's upload lock: an upload must not store its claim before the delete
        and its file after it. Read-only stores raise ``NotImplementedError``.
        """
        raise NotImplementedError

    def stage_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> StagedFile:
        """Begin the upload of a file that is too large to hold in memory, without changing the doc.

        What its ``finish()`` returns goes to :meth:`put_bundle_file` or a method that calls it. Whoever
        stages a file calls its ``abort()`` in the end. Raises ``PermissionError`` for an id or path that no
        file can be stored under. The default collects the file in memory; backends override.
        """
        self._upload_target(doc_id, rel_path, scope if scope is not None else _default_shared_scope())
        return StagedInMemory()

    def remove_abandoned_uploads(self) -> None:
        """Remove what uploads of a server that was killed have left, if the store can tell."""

    def put_bundle_file(
        self,
        doc_id: str,
        rel_path: str,
        data: Union[bytes, StagedFile],
        *,
        scope: Optional["Scope"] = None,
    ) -> None:
        """Store ``data`` as ``<bundle>/<rel_path>`` within the doc, in one step for every reader.

        Used by the upload route the ``paradoc publish`` CLI hits. ``data`` is the content, or what the
        ``finish()`` of a file from :meth:`stage_file` of the same doc and path returned. Implementations
        must reject path-traversal. The upload claim is not a bundle file: writing it raises
        ``PermissionError``. :class:`~paradoc.docstore.transfer.FileBusyError` says that the file is there
        and can't be replaced now. Read-only stores raise ``NotImplementedError``.
        """
        raise NotImplementedError

    def _upload_target(self, doc_id: str, rel_path: str, scope: "Scope"):
        """Where an upload goes; raises ``PermissionError`` for an id or path that no file can be stored under.

        Every upload goes through this before it reads or writes a claim.
        """
        return None

    def _has_files(self, doc_id: str, scope: "Scope") -> bool:
        """Whether any file is stored under this id.

        Asks the storage itself, never a cached listing, and lets its errors through.
        """
        raise NotImplementedError

    def _read_upload_claim(self, doc_id: str, scope: "Scope") -> Optional[bytes]:
        """The content of the doc's ``UPLOAD_CLAIM_FILE``, or None when there is none."""
        return None

    def _write_upload_claim(self, doc_id: str, data: bytes, scope: "Scope", *, create: bool) -> None:
        """Write the claim; with ``create`` raise :class:`DocExistsError` when there is one already."""
        raise NotImplementedError

    def _undo_first_upload(self, doc_id: str, rel_path: str, scope: "Scope") -> None:
        """Remove the new claim and what a failed upload left of its file, unless the doc has other files."""
        raise NotImplementedError

    def check_upload(self, doc_id: str, rel_path: str, owner: str, *, scope: "Scope") -> Optional[bytes]:
        """The claim that lets ``owner`` add or replace this file now; None when the id is free.

        Raises :class:`DocExistsError` when the doc exists otherwise, complete or not: it has files but no
        claim, or a claim that is somebody else's, over or (:class:`DamagedClaimError`) unreadable.
        """
        check_doc_id(doc_id)
        self._upload_target(doc_id, rel_path, scope)
        raw = self._read_upload_claim(doc_id, scope)
        if raw is None:
            if not self._has_files(doc_id, scope):
                return None
            # A parallel request may have stored the claim and the first file since the look above, or be deleting
            # the document, claim first: look again when it is done.
            with self._alone(doc_id, scope):
                raw = self._read_upload_claim(doc_id, scope)
                if raw is None:
                    if not self._has_files(doc_id, scope):
                        return None
                    raise DocExistsError(doc_id)
        try:
            claim = json.loads(raw)
            valid = claim["owner"] == owner and time.time() - claim["started_at"] < UPLOAD_CLAIM_TTL_S
        except (ValueError, KeyError, TypeError) as exc:
            raise DamagedClaimError(doc_id) from exc
        if not valid:
            raise DocExistsError(doc_id)
        return raw

    def put_own_file(
        self,
        doc_id: str,
        rel_path: str,
        data: Union[bytes, StagedFile],
        owner: str,
        *,
        scope: "Scope",
        claim: Optional[bytes],
    ) -> None:
        """Store a file of the doc ``owner`` is uploading; ``claim`` is what :meth:`check_upload` returned.

        A free id is claimed exclusively, so of several users uploading the same new id one goes on and the
        others get :class:`DocExistsError`, as does an upload whose claim has ended since the check. When the
        first file can't be stored, the id is free again.
        """
        with self._alone(doc_id, scope):
            new = self._take_claim(doc_id, rel_path, owner, scope, claim)[1]
            try:
                self.put_bundle_file(doc_id, rel_path, data, scope=scope)
            except Exception:
                if new is not None:
                    self._give_up_claim(doc_id, rel_path, scope, new)
                raise

    def _take_claim(
        self, doc_id: str, rel_path: str, owner: str, scope: "Scope", claim: Optional[bytes]
    ) -> tuple[bytes, Optional[bytes]]:
        """The claim that ``owner`` has now, and again if it is a new one; ``claim`` is an earlier look's."""
        if claim is None:
            # Look again: another request may have claimed the id since.
            claim = self.check_upload(doc_id, rel_path, owner, scope=scope)
            if claim is None:
                new = json.dumps({"owner": owner, "started_at": time.time()}).encode("utf-8")
                self._write_upload_claim(doc_id, new, scope, create=True)
                return new, new
        elif self._read_upload_claim(doc_id, scope) != claim:
            raise DocExistsError(doc_id)
        return claim, None

    def _give_up_claim(self, doc_id: str, rel_path: str, scope: "Scope", new: bytes) -> None:
        """After the first file could not be stored."""
        # The error to report is why the file was not stored, not that the storage fails here too.
        with suppress(Exception):
            if self._read_upload_claim(doc_id, scope) == new:
                self._undo_first_upload(doc_id, rel_path, scope)

    def put_file_ending_claim(
        self, doc_id: str, rel_path: str, data: Union[bytes, StagedFile], *, scope: "Scope"
    ) -> None:
        """Store a file as :meth:`put_bundle_file` does, after ending the claim of the doc's uploader, if any."""
        self._upload_target(doc_id, rel_path, scope)
        with self._alone(doc_id, scope):
            self._end_claim(doc_id, scope)
            self.put_bundle_file(doc_id, rel_path, data, scope=scope)

    def _end_claim(self, doc_id: str, scope: "Scope") -> bool:
        """End the claim of the doc's uploader; False when there is none."""
        if self._read_upload_claim(doc_id, scope) in (None, _ENDED_CLAIM):
            return False
        self._write_upload_claim(doc_id, _ENDED_CLAIM, scope, create=False)
        return True

    # What the server sends goes through the `open_*` methods, so that a large file is not held in memory. Their
    # defaults read it whole, for a store that has only the `get_*_bytes` methods. `FileStore` is the reverse.

    def open_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        """Open what :meth:`get_file_bytes` returns; None when the file is missing."""
        return OpenFile.of_bytes(self.get_file_bytes(doc_id, rel_path, scope=scope))

    def open_three_d_fea_artefact(
        self, doc_id: str, key: str, filename: str, *, scope: Optional["Scope"] = None
    ) -> Optional[StoredFile]:
        """Open what :meth:`get_three_d_fea_artefact` returns; None when the file is missing."""
        return OpenFile.of_bytes(self.get_three_d_fea_artefact(doc_id, key, filename, scope=scope))

    def open_three_d_poster(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        """Open what :meth:`get_three_d_poster` returns; None when there is no poster."""
        return OpenFile.of_bytes(self.get_three_d_poster(doc_id, key, scope=scope))

    def open_static_file(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        """Open what :meth:`get_static_file_bytes` returns; None when the file is missing.

        A path that leads outside may raise ``PermissionError`` here. The files that have a method of their own
        come from that one first: a store may have no other.
        """
        section = re.fullmatch(r"sections/(0|[1-9][0-9]*)\.json", rel)
        if section is not None:
            data = self.get_static_section_bytes(doc_id, int(section[1]), scope=scope)
        elif rel == "manifest.json":
            data = self.get_static_manifest_bytes(doc_id, scope=scope)
        elif rel == "plots.json":
            data = self.get_static_plots_bytes(doc_id, scope=scope)
        elif rel == "tables.json":
            data = self.get_static_tables_bytes(doc_id, scope=scope)
        elif rel == "images.json":
            data = self.get_static_images_bytes(doc_id, scope=scope)
        else:
            data = None
        if data is None:
            data = self.get_static_file_bytes(doc_id, rel, scope=scope)
        return OpenFile.of_bytes(data)

    def open_presets(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        """Open what :meth:`get_presets_bytes` returns; None when the file is missing."""
        return OpenFile.of_bytes(self.get_presets_bytes(doc_id, scope=scope))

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
    def open_three_d(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> StoredFile:
        """Open the binary payload (currently glb) of a 3D asset.

        A missing asset raises ``KeyError`` or ``FileNotFoundError``, a path that leads outside the bundle
        ``PermissionError``.
        """

    async def open_binary(
        self,
        doc_id: str,
        key: str,
        *,
        scope: Optional["Scope"] = None,
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[bytes]:
        """:meth:`open_three_d` for the event loop: the chunks of `chunk_size` bytes, read in worker threads.

        The default size keeps the cost of one thread switch per chunk small beside the reading itself.
        A missing asset raises its error here, not at the first chunk. The result has ``aclose()``, as an
        async generator has; a caller that stops early must await it.
        """
        stored = await asyncio.to_thread(self.open_three_d, doc_id, key, scope=scope)
        return ThreadedChunks(lambda: stored.piece(chunk_size), stored.close)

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


def _content(stored: Optional[StoredFile]) -> Optional[bytes]:
    return None if stored is None else stored.read_all()


class FileStore(DocStore):
    """A store that opens its files: whoever wants the content at once gets it from the `open_*` methods."""

    @abstractmethod
    def open_static_file(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        """As in :class:`DocStore`, whose default would call the methods below, and they this one."""

    def get_file_bytes(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_file(doc_id, rel_path, scope=scope))

    def get_three_d_fea_artefact(
        self, doc_id: str, key: str, filename: str, *, scope: Optional["Scope"] = None
    ) -> Optional[bytes]:
        return _content(self.open_three_d_fea_artefact(doc_id, key, filename, scope=scope))

    def get_three_d_poster(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_three_d_poster(doc_id, key, scope=scope))

    def get_presets_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_presets(doc_id, scope=scope))

    def get_static_file_bytes(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        try:
            return _content(self.open_static_file(doc_id, rel, scope=scope))
        except PermissionError:
            return None

    def get_static_manifest_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_static_file(doc_id, "manifest.json", scope=scope))

    def get_static_section_bytes(self, doc_id: str, idx: int, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return None if idx < 0 else _content(self.open_static_file(doc_id, f"sections/{idx}.json", scope=scope))

    def get_static_plots_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_static_file(doc_id, "plots.json", scope=scope))

    def get_static_tables_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_static_file(doc_id, "tables.json", scope=scope))

    def get_static_images_bytes(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[bytes]:
        return _content(self.open_static_file(doc_id, "images.json", scope=scope))
