"""S3-backed `DocStore` via `obstore`.

Layout in S3 mirrors the local scope-aware layout::

    s3://<bucket>/<prefix?>/<scope_kind>/<scope_id?>/<doc_id>/manifest.json
    s3://<bucket>/<prefix?>/<scope_kind>/<scope_id?>/<doc_id>/paradoc.sqlite
    s3://<bucket>/<prefix?>/<scope_kind>/<scope_id?>/<doc_id>/assets/3d/<key>.glb
    ...

Where ``<scope_kind>/<scope_id?>`` comes from :meth:`Scope.prefix`:
``shared`` / ``users/<user_id>`` / ``projects/<project_id>``.

The sqlite database is downloaded to a local cache; we never run sqlite
over HTTP. Every read asks the storage for the object's ETag first, and
uses a local copy only when it was downloaded with that same ETag. Glb
bytes stream directly from S3 via obstore range reads.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional, TypeVar, Union
from urllib.parse import urlparse

from paradoc.db import DbManager
from paradoc.db.models import PlotData, TableData, ThreeDData

from ._databases import OpenDatabases, read_attempts
from .base import (
    UPLOAD_CLAIM_FILE,
    DocExistsError,
    FileStore,
    _default_shared_scope,
    _upload_lock,
    check_doc_id,
    few_at_a_time,
    is_claim_path,
)
from .manifest import BundleManifest, UnreadableManifests, check_manifest_size
from .transfer import (
    PIECE_SIZE,
    FileReplacedError,
    StagedFile,
    StoredFile,
    UploadEndedError,
)

if TYPE_CHECKING:
    from .scope import Scope

_T = TypeVar("_T")

# An unfinished download this old was left behind by a process that ended.
_ABANDONED_AFTER_S = 3600

_MAX_KEY_BYTES = 1024

# An upload goes to the storage in parts of this size, the smallest that S3 takes; one that fits into a single
# part is stored with a plain PUT. At most this and the part being sent are in memory.
_PART_SIZE = 5 * 1024 * 1024

_logger = logging.getLogger(__name__)


def _remove_file(path: Path) -> None:
    """Remove a file nobody needs; one that is still open on Windows is left for a later time."""
    try:
        path.unlink()
    except OSError:
        pass


def _env_first(*names: str) -> Optional[str]:
    """Return the first non-empty value among the given env var names, else None."""
    for name in names:
        val = os.environ.get(name, "")
        if val and val.strip():
            return val.strip()
    return None


class _StoredObject(StoredFile):
    """The answer to one GET request, read as it arrives."""

    def __init__(self, store, key: str, got) -> None:
        super().__init__(got.meta["size"], got.meta.get("e_tag"))
        self._store, self._key, self._got = store, key, got
        self._stream = None
        self._held = bytearray()

    def _go_to(self, start: int, end: int) -> None:
        from obstore.exceptions import PreconditionError

        # A request of its own for that range, which the storage refuses when the object was replaced.
        options = {"range": (start, end), **({"if_match": self.tag} if self.tag else {})}
        try:
            self._got = self._store.get(self._key, options=options)
        except (FileNotFoundError, PreconditionError) as exc:
            raise FileReplacedError(self._key) from exc

    def _next(self, size: int) -> bytes:
        if self._stream is None:
            self._stream = iter(self._got.stream(min_chunk_size=PIECE_SIZE))
        while len(self._held) < size:
            data = next(self._stream, None)
            if data is None:
                break
            self._held += data
        piece = bytes(self._held[:size])
        del self._held[:size]
        return piece

    def close(self) -> None:
        # Without a reference to it, the request ends.
        self._got = self._stream = None
        self._held = bytearray()


class _StagedObject(StagedFile):
    """An upload in parts, which the storage makes one object of, readable from then on, when it is stored."""

    def __init__(self, store, key: str) -> None:
        import obstore as _obstore

        super().__init__()
        self._key = key
        self.writer = _obstore.open_writer(store, key, buffer_size=_PART_SIZE, max_concurrency=1)

    def _write(self, data: Union[bytes, bytearray]) -> None:
        self.writer.write(data)

    def _abort(self) -> None:
        error = UploadEndedError("aborted")
        try:
            self.writer.__exit__(type(error), error, None)
        except Exception as exc:
            _logger.warning("the unfinished upload of %r could not be removed from the storage: %r", self._key, exc)


class S3DocStore(FileStore):
    """DocStore over an S3 (or S3-compatible) prefix.

    Requires `obstore` to be installed. The sqlite db is downloaded to
    a local cache directory once per version of the stored object.
    """

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str = "",
        endpoint: Optional[str] = None,
        region: Optional[str] = None,
        db_filename: str = "paradoc.sqlite",
        cache_dir: Optional[Path] = None,
    ) -> None:
        self.bucket = bucket
        self.prefix = prefix.rstrip("/")
        # Resolve endpoint/region from env so the helm chart's
        # AWS_ENDPOINT_URL / AWS_REGION env vars actually flow through to
        # the obstore client config — otherwise `_build_store` couldn't
        # tell whether to apply the path-style + plain-HTTP defaults that
        # non-AWS S3 (Garage, MinIO) require. Empty strings are treated as
        # missing because Forgejo expands unset secrets that way.
        self.endpoint = endpoint or _env_first("AWS_ENDPOINT_URL", "AWS_ENDPOINT")
        self.region = region or _env_first("AWS_REGION", "AWS_DEFAULT_REGION")
        self.db_filename = db_filename
        self.cache_dir = Path(cache_dir or Path(tempfile.gettempdir()) / "paradoc-s3-cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._store = self._build_store()
        self._databases = OpenDatabases(on_replaced=_remove_file)
        self._unreadable = UnreadableManifests()
        # One download of a database at a time; docs share the locks, so their number stays fixed.
        self._download_locks = tuple(threading.Lock() for _ in range(64))

    @classmethod
    def from_url(cls, url: str, *, db_filename: str = "paradoc.sqlite") -> "S3DocStore":
        """Build from an `s3://bucket/prefix` URL."""
        parsed = urlparse(url)
        if parsed.scheme != "s3":
            raise ValueError(f"expected s3:// URL, got {url!r}")
        return cls(bucket=parsed.netloc, prefix=parsed.path.lstrip("/"), db_filename=db_filename)

    def _build_store(self):
        try:
            from obstore.store import S3Store  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "obstore is required for S3DocStore. Install the `serve` extra " "(pip install paradoc[serve])."
            ) from exc

        kwargs: dict = {"bucket": self.bucket}
        if self.region:
            kwargs["region"] = self.region
        if self.endpoint:
            kwargs["endpoint"] = self.endpoint
            # Match upload_examples.py: a custom endpoint nearly always
            # means a non-AWS S3 (Garage, MinIO, LocalStack) which only
            # supports path-style and frequently runs over plain HTTP
            # inside a cluster. Without these the obstore client either
            # rejects the http:// scheme outright (BadScheme) or builds a
            # virtual-hosted URL the backend can't route, and every
            # list/get silently fails.
            kwargs["allow_http"] = True
            kwargs["virtual_hosted_style_request"] = False
        return S3Store(**kwargs)

    # ---------------- key helpers ----------------

    def _scope_prefix(self, scope: "Scope") -> str:
        """Full key prefix up to and including the scope segment.

        Joins ``self.prefix`` (the store-level prefix from the s3://
        URL) with ``scope.prefix()`` (``shared`` / ``users/<id>`` /
        ``projects/<id>``).
        """
        sp = scope.prefix()
        return f"{self.prefix}/{sp}" if self.prefix else sp

    def _doc_prefix(self, doc_id: str, scope: "Scope") -> str:
        if "/" in doc_id or doc_id.startswith(".."):
            raise PermissionError(f"doc_id {doc_id!r} is not a single path segment")
        return f"{self._scope_prefix(scope)}/{doc_id}"

    def _key(self, doc_id: str, scope: "Scope", *path: str) -> str:
        return "/".join([self._doc_prefix(doc_id, scope), *path])

    # ---------------- DocStore interface ----------------

    def list_doc_ids(self, scope: Optional["Scope"] = None) -> list[str]:
        return [doc_id for doc_id, _ in self.list_manifests(scope)]

    def list_manifests(self, scope: Optional["Scope"] = None) -> list[tuple[str, Optional[BundleManifest]]]:
        """Costs one GET request a document: a listing doesn't tell whether a manifest can be read.

        A document without a manifest, or whose manifest the storage doesn't return now, is listed.
        """
        s = scope if scope is not None else _default_shared_scope()
        errors: dict[str, Exception] = {}

        def read(doc_id: str) -> Optional[BundleManifest]:
            try:
                raw = self._fetch_manifest(self._key(doc_id, s, "manifest.json"))
                return None if raw is None else BundleManifest(**json.loads(raw))
            except PermissionError:
                return None  # a name that is not allowed as a doc_id
            except Exception as exc:
                errors[doc_id] = exc
                return None

        doc_ids = self._list_stored_ids(s)
        manifests = few_at_a_time(read, doc_ids)
        self._unreadable.report(self._scope_prefix(s), errors)
        return [(d, manifest) for d, manifest in zip(doc_ids, manifests) if d not in errors]

    def _list_stored_ids(self, s: "Scope") -> list[str]:
        """The names directly below the scope's prefix, whatever is stored there."""
        # Prefer `list_with_delimiter` so we get the per-doc subdirectories
        # back as `common_prefixes` directly, instead of paginating every
        # object in the bucket and reducing to first-segments. Trailing
        # slash matters: obstore evaluates prefixes on a path-segment
        # basis, so `examples/` matches `examples/foo` but not
        # `examples-other/foo` (and without the slash, listing is
        # technically still correct but less obviously scoped).
        try:
            import obstore as _obstore
        except ImportError:
            return []

        # Listing is bounded by the scope: enumerate only the immediate
        # children of `<store_prefix>/<scope.prefix()>/`.
        scope_prefix = self._scope_prefix(s)
        list_prefix = scope_prefix + "/" if scope_prefix else None
        try:
            result = _obstore.list_with_delimiter(self._store, prefix=list_prefix)
            common = result["common_prefixes"] if isinstance(result, dict) else getattr(result, "common_prefixes", [])
        except Exception as exc:
            # Surface the error in logs rather than returning [] silently —
            # an empty doc list looked identical to "everything's fine but
            # nothing's published" and made this hard to diagnose.
            import logging

            logging.getLogger(__name__).warning("S3DocStore.list_doc_ids via list_with_delimiter failed: %r", exc)
            return self._list_doc_ids_via_flat_listing(list_prefix)

        strip_len = len(list_prefix) if list_prefix else 0
        seen: set[str] = set()
        for cp in common:
            cp_str = str(cp).rstrip("/")
            seg = cp_str[strip_len:] if list_prefix and cp_str.startswith(list_prefix) else cp_str
            seg = seg.split("/", 1)[0]
            if seg:
                seen.add(seg)
        return sorted(seen)

    def _list_doc_ids_via_flat_listing(self, list_prefix: Optional[str]) -> list[str]:
        """Fallback for backends that don't support `list_with_delimiter` —
        paginate every object and reduce to first-segment-after-prefix.
        """
        try:
            stream = self._store.list(prefix=list_prefix)
        except Exception:
            return []
        seen: set[str] = set()
        strip_len = len(list_prefix) if list_prefix else 0
        try:
            for batch in stream:
                # `batch` is a Sequence[ObjectMeta]; ObjectMeta is a dict.
                for entry in batch:
                    key = entry["path"] if isinstance(entry, dict) else getattr(entry, "path", "")
                    rel = key[strip_len:] if strip_len and key.startswith(list_prefix or "") else key
                    first = rel.split("/", 1)[0]
                    if first and "." not in first:
                        seen.add(first)
        except Exception:
            return sorted(seen)
        return sorted(seen)

    def _read_db(self, doc_id: str, scope: "Scope", read: Callable[[DbManager], Optional[_T]]) -> Optional[_T]:
        """What ``read`` finds in the doc's database as it is stored now; None without a database.

        Costs one HEAD request while the stored object stays the same. An error of the storage is
        raised: without an answer nothing says that the local copy is current.
        """
        object_key = self._key(doc_id, scope, self.db_filename)
        # Keyed by (scope, doc) so the same doc_id under different scopes doesn't collide.
        folder = self.cache_dir / scope.prefix() / doc_id
        try:
            etag = self._store.head(object_key).get("e_tag")
        except FileNotFoundError:
            self._forget_copies(folder)
            return None
        copy = self._copy_path(folder, object_key, etag) if etag else None
        keep = True
        for _ in read_attempts():
            if copy is not None:
                try:
                    with self._databases.use(str(folder), copy.name, copy, keep=keep) as db:
                        return read(db)
                except FileNotFoundError:
                    pass  # not downloaded yet, or removed by another process that shares the folder
            fetched = self._fetch_copy(object_key, folder, copy if keep else None)
            if fetched is None:
                self._forget_copies(folder)
                return None
            copy, keep = fetched
        raise RuntimeError(f"the local copy of {object_key!r} was removed before every attempt to read it")

    def _copy_path(self, folder: Path, object_key: str, etag: str) -> Path:
        """Where the copy of this version belongs. The cache folder may serve several storages."""
        identity = json.dumps([self.endpoint, self.bucket, object_key, etag])
        name = Path(self.db_filename)
        return folder / f"{name.stem}-{hashlib.sha256(identity.encode()).hexdigest()[:32]}{name.suffix}"

    def _fetch_copy(self, object_key: str, folder: Path, wanted: Optional[Path]) -> Optional[tuple[Path, bool]]:
        """Download the database, unless another thread just did and ``wanted`` is there.

        Returns the path of the copy and whether it may be kept, or None when there is no such object.
        """
        with self._download_locks[hash(object_key) % len(self._download_locks)]:
            if wanted is not None and wanted.exists():
                return wanted, True
            try:
                got = self._store.get(object_key)
            except FileNotFoundError:
                return None
            # The ETag that came with these bytes: the object can have changed since the HEAD request.
            etag = got.meta.get("e_tag")
            name = Path(self.db_filename)
            part = folder / f"{name.stem}-{uuid.uuid4().hex}.part"
            copy = self._copy_path(folder, object_key, etag) if etag else part
            try:
                folder.mkdir(parents=True, exist_ok=True)
                with part.open("wb") as fh:
                    for piece in got.stream(min_chunk_size=PIECE_SIZE):
                        fh.write(piece)
                    fh.flush()
                    os.fsync(fh.fileno())
                if etag:
                    os.replace(part, copy)
            except FileNotFoundError:
                pass  # the folder was removed meanwhile (`delete_doc`); the caller tries again
            except OSError:
                _remove_file(part)
                # Windows: another process has the same version in place, and open.
                if not (etag and copy.exists()):
                    raise
            except Exception:  # the storage broke off
                _remove_file(part)
                raise
            if not etag:
                # Nothing would tell this version from the next, so the copy serves one request.
                return part, False
            self._remove_copies(folder, keep=copy)
            return copy, True

    def _forget_copies(self, folder: Path) -> None:
        self._databases.forget(str(folder))
        self._remove_copies(folder, keep=None)

    def _remove_copies(self, folder: Path, keep: Optional[Path]) -> None:
        """Remove the copies of other versions, also those of earlier processes."""
        name = Path(self.db_filename)
        try:
            for path in list(folder.iterdir()):
                if path == keep or not (path.name == name.name or path.name.startswith(f"{name.stem}-")):
                    continue
                if path.suffix == ".part" and time.time() - path.stat().st_mtime < _ABANDONED_AFTER_S:
                    continue
                _remove_file(path)
        except OSError:
            pass  # no such folder, or another process removes the same files

    def get_table(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[TableData]:
        s = scope if scope is not None else _default_shared_scope()
        return self._read_db(doc_id, s, lambda db: db.get_table(key))

    def get_plot(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[PlotData]:
        s = scope if scope is not None else _default_shared_scope()
        return self._read_db(doc_id, s, lambda db: db.get_plot(key))

    def list_bundle_files(self, doc_id: str, *, scope: Optional["Scope"] = None) -> list:
        import mimetypes

        from .base import BundleFileEntry

        s = scope if scope is not None else _default_shared_scope()
        # Bundle prefix is `<scope.prefix()>/<doc_id>/` — list everything
        # under it and surface as bundle-relative paths.
        bundle_prefix = self._key(doc_id, s) + "/"
        try:
            stream = self._store.list(prefix=bundle_prefix)
        except Exception:
            return []
        out: list[BundleFileEntry] = []
        strip = len(bundle_prefix)
        try:
            for batch in stream:
                for entry in batch:
                    key = entry["path"] if isinstance(entry, dict) else getattr(entry, "path", "")
                    if not key.startswith(bundle_prefix):
                        continue
                    rel = key[strip:]
                    if not rel or rel == UPLOAD_CLAIM_FILE:
                        continue
                    size = entry.get("size", 0) if isinstance(entry, dict) else int(getattr(entry, "size", 0))
                    ctype, _ = mimetypes.guess_type(rel)
                    out.append(BundleFileEntry(rel_path=rel, size=int(size), content_type=ctype or ""))
        except Exception:
            return out
        out.sort(key=lambda e: e.rel_path)
        return out

    def get_three_d_meta(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[ThreeDData]:
        s = scope if scope is not None else _default_shared_scope()
        return self._read_db(doc_id, s, lambda db: db.get_three_d(key))

    def open_three_d_fea_artefact(
        self, doc_id: str, key: str, filename: str, *, scope: Optional["Scope"] = None
    ) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        clean = filename.replace("\\", "/").strip("/")
        if not clean or ".." in clean.split("/") or "/" in key or ".." in key:
            return None
        # Bundle layout: <scope>/<doc_id>/assets/3d/<key>/<filename>.
        # Compose the key the same way; no separate guarded prefix
        # because the docstore's own _key helper already roots us in
        # the bundle.
        return self._open_object(self._key(doc_id, s, "assets", "3d", key, *clean.split("/")))

    def open_three_d_poster(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        meta = self.get_three_d_meta(doc_id, key, scope=s)
        if meta is None or not isinstance(meta.metadata, dict):
            return None
        image_path = meta.metadata.get("image_path")
        if not image_path:
            return None
        # Same path-traversal guard as get_file_bytes — the value
        # originated from the figure-source filter, but defense-in-depth
        # keeps a bad metadata write from reaching elsewhere in the
        # bucket. No `files/` prefix here: posters live under
        # `<bundle>/assets/3d/`.
        clean = image_path.replace("\\", "/").strip("/")
        if not clean or ".." in clean.split("/") or is_claim_path(clean):
            return None
        return self._open_object(self._key(doc_id, s, *clean.split("/")))

    def open_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        # Reject path-traversal attempts. Posix-normalised, we expect a
        # purely-relative path with no `..` segments. The S3 key path is
        # joined with '/' so even a leading slash would corrupt the key.
        clean = rel_path.replace("\\", "/").strip("/")
        if not clean or ".." in clean.split("/"):
            return None
        parts = clean.split("/")
        # Probe `files/<rel>` first — that's where source-side assets
        # the markdown referenced literally (`![](files/x.png)`, the
        # ``cad.stp`` doc_figure_sources convention) live. If that
        # misses, fall through to `static/<rel>`: the static-export
        # pipeline copies rendered plots into ``static/images/<key>.png``
        # (per ``_export_images_for_static``) while leaving the section
        # AST's Image src as the original ``images/<key>.png`` — the
        # frontend constructs ``/api/docs/<id>/files/images/<key>.png``
        # from that src, so without this fallback DB-backed plots
        # (`${ historical_trends }` substitutions) 404 in REST mode
        # despite the file being present in the bundle.
        primary = self._open_object(self._key(doc_id, s, "files", *parts))
        if primary is not None:
            return primary
        return self._open_object(self._key(doc_id, s, "static", *parts))

    def delete_doc(self, doc_id: str, *, scope: Optional["Scope"] = None) -> int:
        import shutil

        import obstore as _obstore

        s = scope if scope is not None else _default_shared_scope()
        check_doc_id(doc_id)
        # Trailing slash: `docs/foo/` must not also match `docs/foobar/...`.
        prefix = self._doc_prefix(doc_id, s) + "/"
        with _upload_lock(doc_id):
            keys = [obj["path"] for batch in _obstore.list(self._store, prefix=prefix) for obj in batch]
            if keys:
                _obstore.delete(self._store, keys)
            # The local copy of the database is of no use any more.
            folder = self.cache_dir / s.prefix() / doc_id
            self._databases.forget(str(folder))
            shutil.rmtree(folder, ignore_errors=True)
            return len([key for key in keys if key != prefix + UPLOAD_CLAIM_FILE] or keys)

    def _upload_target(self, doc_id: str, rel_path: str, scope: "Scope") -> str:
        check_doc_id(doc_id)
        clean = rel_path.replace("\\", "/").strip("/")
        if any(part in ("", ".", "..") for part in clean.split("/")):
            raise PermissionError(f"invalid rel_path: {rel_path!r}")
        if is_claim_path(clean):
            raise PermissionError(f"rel_path {rel_path!r} is reserved")
        key = self._key(doc_id, scope, *clean.split("/"))
        # obstore takes no ASCII control character, S3 no longer key.
        if any(ord(c) < 32 or ord(c) == 127 for c in doc_id + clean) or len(key.encode()) > _MAX_KEY_BYTES:
            raise PermissionError(f"{doc_id!r} with rel_path {rel_path!r} is no valid object key")
        return key

    def _has_files(self, doc_id: str, scope: "Scope") -> bool:
        import obstore as _obstore

        return any(len(batch) > 0 for batch in _obstore.list(self._store, prefix=self._key(doc_id, scope) + "/"))

    def _read_upload_claim(self, doc_id: str, scope: "Scope") -> Optional[bytes]:
        try:
            return bytes(self._store.get(self._key(doc_id, scope, UPLOAD_CLAIM_FILE)).bytes())
        except FileNotFoundError:
            return None

    def _write_upload_claim(self, doc_id: str, data: bytes, scope: "Scope", *, create: bool) -> None:
        import obstore as _obstore

        key = self._key(doc_id, scope, UPLOAD_CLAIM_FILE)
        try:
            _obstore.put(self._store, key, data, mode="create" if create else "overwrite")
        except _obstore.exceptions.AlreadyExistsError as exc:
            raise DocExistsError(doc_id) from exc

    def _undo_first_upload(self, doc_id: str, rel_path: str, scope: "Scope") -> None:
        import obstore as _obstore

        prefix = self._key(doc_id, scope) + "/"
        keys = [obj["path"] for batch in _obstore.list(self._store, prefix=prefix) for obj in batch]
        if set(keys) <= {self._upload_target(doc_id, rel_path, scope), prefix + UPLOAD_CLAIM_FILE}:
            _obstore.delete(self._store, keys)

    def stage_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> StagedFile:
        s = scope if scope is not None else _default_shared_scope()
        return _StagedObject(self._store, self._upload_target(doc_id, rel_path, s))

    def put_bundle_file(
        self,
        doc_id: str,
        rel_path: str,
        data: Union[bytes, StagedFile],
        *,
        scope: Optional["Scope"] = None,
    ) -> None:
        import obstore as _obstore

        s = scope if scope is not None else _default_shared_scope()
        key = self._upload_target(doc_id, rel_path, s)
        if isinstance(data, _StagedObject):
            data.commit(data.writer.close)
        else:
            _obstore.put(self._store, key, data)

    def get_bundle_manifest(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[BundleManifest]:
        s = scope if scope is not None else _default_shared_scope()
        # Bundle manifest sits at the bundle root, NOT under static/ —
        # static/manifest.json is the DocManifest the SPA reads.
        try:
            raw = self._fetch_manifest(self._key(doc_id, s, "manifest.json"))
            return None if raw is None else BundleManifest(**json.loads(raw))
        except Exception:
            return None

    def open_static_file(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        parts = rel.split("/")
        if not rel or any(p in ("", ".", "..") for p in parts) or "\\" in rel:
            return None
        s = scope if scope is not None else _default_shared_scope()
        return self._open_object(self._key(doc_id, s, "static", *parts))

    def get_static_file_tag(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[str]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            return self._store.head(self._key(doc_id, s, "static", *rel.split("/"))).get("e_tag")
        except Exception:
            # Absent or unreachable: the caller reads the object itself and keeps nothing.
            return None

    def open_presets(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        return self._open_object(self._key(doc_id, s, "assets", "presets.json"))

    def _open_object(self, key: str) -> Optional[StoredFile]:
        try:
            return _StoredObject(self._store, key, self._store.get(key))
        except Exception:
            # Any failure surfaces as a 404 to the API client, not only a missing object. Acceptable:
            # missing static/ output is the only realistic failure mode.
            return None

    def _fetch_manifest(self, key: str) -> Optional[bytes]:
        """The content of a bundle's manifest; raises ``ValueError`` for one that is too large to be read."""
        stored = self._open_object(key)
        if stored is None:
            return None
        check_manifest_size(stored.size)
        try:
            return stored.read_all()
        except Exception:
            return None

    def open_three_d(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> StoredFile:
        s = scope if scope is not None else _default_shared_scope()
        meta = self.get_three_d_meta(doc_id, key, scope=s)
        if meta is None:
            raise KeyError(f"3D asset not found: doc_id={doc_id!r} key={key!r}")
        if ".." in meta.glb_path.split("/") or is_claim_path(meta.glb_path):
            raise PermissionError(f"3D asset path is not a bundle file: {meta.glb_path!r}")
        stored = self._open_object(self._key(doc_id, s, *meta.glb_path.split("/")))
        if stored is None:
            raise FileNotFoundError(f"3D asset file missing in the storage: {meta.glb_path!r}")
        return stored
