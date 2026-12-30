"""Making an uploaded version of a document live, for the stores that keep versions (see ``versions.py``)."""

from __future__ import annotations

import logging
import time
from abc import abstractmethod
from typing import Any, Callable, Iterator, Mapping, Optional

from .base import FileStore, _default_shared_scope
from .manifest import MAX_MANIFEST_SIZE, BundleManifest
from .scope import Scope
from .transfer import FileBusyError, StoredFile
from .versions import (
    PUBLISH_WITHIN_S,
    DocAtVersion,
    PublishError,
    Root,
    StoredEntry,
    VersionGoneError,
    is_version_id,
    parse_manifest,
    unneeded,
)

_logger = logging.getLogger(__name__)

# How often a change of the manifest is tried when others change it at the same time.
_ATTEMPTS = 20
# How many files an error names.
_NAMED = 20


class RootChangedError(Exception):
    """The document's manifest is no longer the one that a write was to replace."""


class VersionedStore(FileStore):
    keeps_versions = True

    # Whether `_alone` keeps out every process that uses the storage. Where it doesn't, the manifest is only replaced
    # if it is still the one that was read, and whoever takes a right away changes the manifest after that.
    _alone_everywhere = False

    @abstractmethod
    def _read_root(self, doc_id: str, scope: Scope) -> Root:
        """The document's own ``manifest.json``, also for a document that is not there. A failed read is an error."""

    @abstractmethod
    def _write_root(self, doc_id: str, scope: Scope, data: bytes, expected: Root) -> Root:
        """Replace ``expected`` in one step; raises :class:`RootChangedError` when another one is stored by now."""

    @abstractmethod
    def _open_manifest(self, doc_id: DocAtVersion, scope: Scope) -> Optional[StoredFile]:
        """The version's own ``manifest.json``."""

    @abstractmethod
    def _stored_entries(self, doc_id: str, scope: Scope, version: Optional[str] = None) -> Iterator[StoredEntry]:
        """The files of one version, or of all, without the document's own manifest and claim."""

    @abstractmethod
    def _has_version(self, doc_id: DocAtVersion, scope: Scope) -> bool:
        """Whether the version's own ``manifest.json`` is stored. It is the first file that goes with a version."""

    @abstractmethod
    def _remove_version(self, doc_id: str, scope: Scope, version: str, rel_paths: list[str]) -> None:
        """Remove these files, all of the version, its ``manifest.json`` first."""

    # ---------------- reading ----------------

    def at_version(self, doc_id: str, *, scope: Optional[Scope] = None) -> DocAtVersion:
        if isinstance(doc_id, DocAtVersion):
            return doc_id
        s = scope if scope is not None else _default_shared_scope()
        return DocAtVersion(doc_id, self._read_root(doc_id, s).version)

    def check_version(self, doc_id: str, *, scope: Optional[Scope] = None) -> None:
        s = scope if scope is not None else _default_shared_scope()
        if isinstance(doc_id, DocAtVersion) and doc_id.asked and not self._has_version(doc_id, s):
            raise VersionGoneError(f"version {doc_id.version} of {str(doc_id)!r} is gone")

    # ---------------- publishing ----------------

    def check_upload_version(self, doc_id: DocAtVersion, *, scope: Scope) -> None:
        self._upload_target(doc_id, "manifest.json", scope)
        root = self._read_root(doc_id, scope)
        self._check_not_replaced(root, doc_id)
        if root.version == doc_id.version:
            raise PublishError(f"version {doc_id.version} is live already: upload under a new id")

    @staticmethod
    def _check_not_replaced(root: Root, doc: DocAtVersion) -> None:
        if doc.version in root.replaced:
            raise PublishError(f"version {doc.version} was replaced by a later one: upload under a new id")

    def publish_version(
        self, doc_id: str, version: str, files: Mapping[str, int], *, scope: Scope, owner: Optional[str] = None
    ) -> None:
        if not is_version_id(version):
            raise ValueError(f"{version!r} is no version id")
        doc = DocAtVersion(doc_id, version)
        self._upload_target(doc, "manifest.json", scope)
        with self._alone(doc_id, scope):
            if owner is not None:
                self.check_upload(doc_id, "manifest.json", owner, scope=scope)
            root = self._read_root(doc_id, scope)
            if root.version != version:
                self._check_not_replaced(root, doc)
                manifest = self._check_complete(doc, files, scope)
                if owner is None and self._end_claim(doc_id, scope):
                    root = self._read_root(doc_id, scope)
                root = self._make_live(doc, manifest, root, scope, owner)
            try:
                for old, rel_paths in unneeded(self._stored_entries(doc_id, scope), root, time.time()).items():
                    self._remove_version(doc_id, scope, old, rel_paths)
            except Exception as exc:
                _logger.warning(
                    "could not remove all old versions of %r, the next publish tries again: %r", doc_id, exc
                )

    def _check_complete(self, doc: DocAtVersion, files: Mapping[str, int], scope: Scope) -> dict[str, Any]:
        """The manifest of the version, when all its ``files`` are there."""
        stored = {entry.rel_path: entry for entry in self._stored_entries(doc, scope, doc.version)}
        wrong = [
            f"{rel} ({f'{stored[rel].size} of {size} bytes' if rel in stored else 'missing'})"
            for rel, size in files.items()
            if rel not in stored or stored[rel].size != size
        ]
        if wrong:
            more = f" and {len(wrong) - _NAMED} more" if len(wrong) > _NAMED else ""
            raise PublishError(f"not all files have arrived: {', '.join(wrong[:_NAMED])}{more}")
        if time.time() - max((entry.modified for entry in stored.values()), default=0.0) >= PUBLISH_WITHIN_S:
            raise PublishError("the upload is too old and about to be removed: upload the files again")
        opened = self._open_manifest(doc, scope)
        manifest = parse_manifest(opened.read_all()) if opened and opened.size <= MAX_MANIFEST_SIZE else None
        if opened is not None:
            opened.close()
        try:
            BundleManifest(**(manifest or {}))
        except ValueError:
            raise PublishError("the manifest.json of the bundle can't be read") from None
        return manifest or {}

    def _make_live(
        self, doc: DocAtVersion, manifest: dict[str, Any], root: Root, scope: Scope, owner: Optional[str]
    ) -> Root:
        doc_id = str(doc)
        for _ in range(_ATTEMPTS):
            try:
                if owner is not None:
                    if not self._alone_everywhere:
                        # From here on the write below fails if the claim ends: who ends it changes the manifest next.
                        root = self._write_root(doc_id, scope, root.marked(), root)
                    if self.check_upload(doc_id, "manifest.json", owner, scope=scope) is None:
                        raise PublishError("the document was deleted meanwhile: publish it again")
                data = root.with_version(doc.version, manifest, time.time())
                if len(data) > MAX_MANIFEST_SIZE:
                    raise PublishError("the manifest.json of the bundle is too large")
                root = self._write_root(doc_id, scope, data, root)
            except RootChangedError:
                root = self._read_root(doc_id, scope)
                if root.version == doc.version:
                    return root
                self._check_not_replaced(root, doc)
                continue
            if not self._alone_everywhere and not self._has_version(doc, scope):
                self._remove_root(doc_id, scope, root)
                raise PublishError("the document was deleted meanwhile: publish it again")
            return root
        raise FileBusyError(f"{doc_id!r} is being changed by others all the time")

    def _remove_root(self, doc_id: str, scope: Scope, expected: Root) -> None:
        """Remove the document's manifest if it is still this one: another process deleted the rest meanwhile."""

    def _end_claim(self, doc_id: str, scope: Scope) -> bool:
        if not super()._end_claim(doc_id, scope):
            return False
        if not self._alone_everywhere:
            # An upload whose claim was looked at just before is not made live after this.
            self._change_root(doc_id, scope, lambda root: root.marked() if root.is_object else None)
        return True

    @staticmethod
    def _live_manifest(data: bytes) -> dict[str, Any]:
        """The manifest that is to replace the one of the live version, before anything is stored."""
        manifest = parse_manifest(data)
        if manifest is None:
            raise PublishError("this manifest.json can't be read")
        return manifest

    def _replace_live_manifest(self, doc: DocAtVersion, manifest: dict[str, Any], scope: Scope) -> None:
        """For a manifest.json that is stored without an upload id, as the other files are: in the live version."""

        def change(root: Root) -> bytes:
            if root.version != doc.version:
                raise FileBusyError(f"another version of {str(doc)!r} was just made live")
            return root.with_manifest(manifest)

        self._change_root(str(doc), scope, change)

    def _change_root(self, doc_id: str, scope: Scope, change: Callable[[Root], Optional[bytes]]) -> None:
        """Store what ``change`` makes of the document's manifest, unless that is None."""
        for _ in range(_ATTEMPTS):
            root = self._read_root(doc_id, scope)
            data = change(root)
            if data is None:
                return
            try:
                self._write_root(doc_id, scope, data, root)
                return
            except RootChangedError:
                continue
        raise FileBusyError(f"{doc_id!r} is being changed by others all the time")
