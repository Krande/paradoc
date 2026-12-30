"""`LocalDocStore` — reads from a scope-aware directory layout.

Multi-doc layout (scope-aware)::

    <root>/<scope_kind>/<scope_id?>/<doc_id>/{manifest.json, paradoc.sqlite, ...}

Where ``<scope_kind>/<scope_id?>`` comes from :meth:`Scope.prefix`:

  * ``shared``                 — shared content
  * ``users/<user_id>``        — owner-only content
  * ``projects/<project_id>``  — project-scoped content

Single-doc layout (legacy, for the CLI's ``paradoc-serve <bundle>``)::

    <root>/{manifest.json, paradoc.sqlite, ...}

Either file at the root is enough to recognise it: a document without
tables, plots and 3D figures has no database.

In single-doc mode the entire root *is* the bundle and the store
implicitly serves ``Scope.shared()``; non-shared scopes return
``None`` / 404 since there's nowhere for them to live.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import stat
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Optional, TypeVar, Union

from paradoc.db import DbManager
from paradoc.db.models import PlotData, TableData, ThreeDData

from ._databases import FileVersion, OpenDatabases, read_attempts
from .base import (
    UPLOAD_CLAIM_FILE,
    DocExistsError,
    FileStore,
    _default_shared_scope,
    _upload_lock,
    check_doc_id,
    is_claim_path,
)
from .manifest import UnreadableManifests, read_manifest
from .transfer import FileBusyError, OpenFile, StagedFile, StoredFile

if TYPE_CHECKING:
    from .manifest import BundleManifest
    from .scope import Scope

_T = TypeVar("_T")

_logger = logging.getLogger(__name__)

# Windows refuses to replace or remove a file that is open. An idle connection would keep every other
# process from doing so, for as long as this one runs.
_KEEP_OPEN = os.name != "nt"


def _without_prefix(path: str) -> str:
    r"""``\\?\D:\x`` as ``D:\x`` and ``\\?\UNC\server\share`` as ``\\server\share``; others as they are."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path[4:] if re.match(r"\\\\\?\\[A-Za-z]:\\", path) else path


# How often a path is looked up until two results in a row agree.
_LOOKS = 5


def _look_up(path: Path) -> Path:
    r"""``path.resolve()``, without a ``\\?\`` prefix that ``path`` did not have.

    On Windows the result keeps that prefix when the file disappears meanwhile, and is then no longer
    below its own parent folder. A path that is given with the prefix keeps it, as in ``resolve()``.
    """
    resolved = path.resolve()
    return resolved if str(path).startswith("\\\\?\\") else Path(_without_prefix(str(resolved)))


def _resolve(path: Path) -> Path:
    r"""Where ``path`` leads, links followed, also while it is being deleted or replaced.

    Windows opens the file or folder and asks for the name of what it opened. When that is deleted or
    replaced in between, NTFS has already moved it to a name of its own, and the result is for instance
    ``C:\$Extend\$Deleted\000500000000B318``. The next look finds the path itself again, or nothing
    there. So a result that differs from ``path`` counts once a second look confirms it, as it does for
    a link. A path without links takes one look.
    """
    asked = os.path.normcase(os.path.abspath(str(path)))
    resolved = _look_up(path)
    for _ in range(_LOOKS - 1):
        if os.path.normcase(str(resolved)) == asked:
            break
        previous, resolved = resolved, _look_up(path)
        if resolved == previous:
            break
    return resolved


def _log_refused(path: Path, root: Path) -> None:
    """Say where a refused path leads: the error, which a client may see, only says what was asked for."""
    _logger.warning("refused a path that leads to %r, which is not inside %r", str(path), str(root))


def _when_allowed(action: Callable[[], _T]) -> _T:
    """The result of ``action``, tried again for a second while it raises PermissionError.

    Windows refuses access to a file that another process has open, or that is just being deleted.
    """
    for _ in range(20):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()


def _open_file(path: Path) -> Optional[StoredFile]:
    """The file, open for reading, or None when there is none, also when it is deleted just before that."""
    try:
        if not _when_allowed(path.is_file):
            return None
        return OpenFile.on_disk(_when_allowed(lambda: path.open("rb")))
    except (FileNotFoundError, NotADirectoryError):
        return None


# Uploads under way, below the root of the store: on the same file system as the documents, in almost every
# setup, and outside every document, so that no reader finds them.
_PARTS_FOLDER = ".uploads"
# A part file nobody has written to for this long was left behind by a process that ended. An upload under
# way is written to much more often, as the server ends one that stalls.
_ABANDONED_AFTER_S = 3600


class _PartFile(StagedFile):
    def __init__(self, parts: "_Parts") -> None:
        super().__init__()
        self._parts = parts
        self.path, self._fh = parts.create(lambda path: path.open("xb"))

    def _write(self, data: Union[bytes, bytearray]) -> None:
        self._fh.write(data)

    def _finish(self) -> StagedFile:
        self._fh.close()
        return self

    def _abort(self) -> None:
        try:
            self._fh.close()
        finally:
            self._parts.remove(self.path)


class _Parts:
    """The folder of the part files. It exists only while there is one."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._next_look = 0.0

    def create(self, make: Callable[[Path], _T]) -> tuple[Path, _T]:
        """Call ``make`` with the path of a new part file; returns the path and the result."""
        if time.monotonic() >= self._next_look:
            self._next_look = time.monotonic() + 60
            self.remove_abandoned()
        path = self.folder / f"{uuid.uuid4().hex}.part"
        for attempt in range(20):
            self.folder.mkdir(parents=True, exist_ok=True)
            try:
                return path, make(path)
            except FileNotFoundError:
                if attempt == 19:
                    raise  # else: another upload has just removed the empty folder
            except BaseException:
                self.remove(path)
                raise
        raise AssertionError("unreachable")

    def remove(self, path: Path) -> None:
        with suppress(OSError):
            path.unlink(missing_ok=True)
        with suppress(OSError):
            self.folder.rmdir()  # fails while there are others

    def remove_abandoned(self) -> None:
        try:
            paths = list(self.folder.iterdir())
        except OSError:
            return
        for path in paths:
            with suppress(OSError):
                if path.suffix == ".part" and time.time() - path.stat().st_mtime > _ABANDONED_AFTER_S:
                    self.remove(path)


class LocalDocStore(FileStore):
    """Filesystem-backed doc store. Scope-aware in multi-doc mode."""

    def __init__(self, root: Path, *, db_filename: str = "paradoc.sqlite") -> None:
        self.root = _resolve(Path(root))
        self.db_filename = db_filename
        self._databases = OpenDatabases()
        self._unreadable = UnreadableManifests()
        self._parts = _Parts(self.root / _PARTS_FOLDER)

    # ---------------- doc layout helpers ----------------

    def _is_single_doc(self) -> bool:
        if (self.root / self.db_filename).exists():
            return True
        # A document without tables, plots and 3D figures has no database. The manifest must be a
        # bundle's: a static export writes a manifest.json of another form.
        try:
            read_manifest(self.root)
        except (OSError, ValueError, TypeError):
            return False
        return True

    def _scope_root(self, scope: "Scope") -> Path:
        """Resolve ``<root>/<scope.prefix()>`` for multi-doc mode.

        For single-doc mode, the entire root is the bundle and scope is
        ignored upstream — callers shouldn't ask for a scope_root here.
        """
        prefix_parts = scope.prefix().split("/")
        out = _resolve(self.root.joinpath(*prefix_parts))
        if not out.is_relative_to(self.root):
            _log_refused(out, self.root)
            raise PermissionError(f"scope {scope!r} escapes the doc root")
        return out

    def _bundle_dir(self, doc_id: str, scope: "Scope") -> Path:
        """Resolve to a bundle directory, with traversal protection."""
        if self._is_single_doc():
            # Single-doc deployment: the root IS the bundle. Only shared
            # scope makes sense here; non-shared requests will miss when
            # the docs aren't actually in that scope.
            if scope.kind != "shared":
                raise FileNotFoundError(f"single-doc deployment only serves shared scope; " f"got {scope.kind!r}")
            return self.root

        scope_root = self._scope_root(scope)
        candidate = _resolve(scope_root / doc_id)
        if not candidate.is_relative_to(scope_root):
            _log_refused(candidate, scope_root)
            raise PermissionError(f"doc_id {doc_id!r} escapes the scope root")
        if candidate == scope_root or not _when_allowed(candidate.exists):
            raise FileNotFoundError(f"unknown doc_id: {doc_id!r}")
        return candidate

    def _read_db(self, doc_id: str, scope: "Scope", read: Callable[[DbManager], Optional[_T]]) -> Optional[_T]:
        """What ``read`` finds in the doc's database as it is on disk now; None without a database.

        The file is looked at before and after the read. When it changed in between, the read may
        have seen some of both contents and starts over.
        """
        path = self._bundle_dir(doc_id, scope) / self.db_filename

        def stored() -> Optional[FileVersion]:
            # Refused while the file is being deleted: neither a version nor "no such file" yet.
            return _when_allowed(lambda: FileVersion.of(path))

        for _ in read_attempts():
            version = stored()
            if version is None:
                self._databases.forget(str(path))
                return None
            keep = _KEEP_OPEN and version.is_settled()
            try:
                with self._databases.use(str(path), version, path, keep=keep) as db:
                    result = read(db)
            except Exception:  # a mix of two contents fails in sqlite, or later when it is decoded
                if stored() == version:
                    raise
                continue
            if stored() == version:
                return result
        raise RuntimeError(f"the database of {doc_id!r} was replaced during every attempt to read it")

    def _change_db_file(self, path: Path, change: Callable[[], None]) -> None:
        """Do ``change``, which replaces or removes the database at ``path``.

        Windows refuses that while the file is open. Then the reads under way are waited for, and new
        ones wait for the change. Another process that has the file open gets a moment to close it.
        """
        self._databases.forget(str(path))
        try:
            return change()
        except PermissionError:
            pass
        with self._databases.alone(str(path)):
            _when_allowed(change)

    # ---------------- DocStore interface ----------------

    def list_doc_ids(self, scope: Optional["Scope"] = None) -> list[str]:
        s = scope if scope is not None else _default_shared_scope()
        if self._is_single_doc():
            if s.kind != "shared":
                return []
            try:
                doc_ids, errors = [_when_allowed(lambda: read_manifest(self.root)).doc_id], {}
            except FileNotFoundError:
                doc_ids, errors = [self.root.name], {}
            except Exception as exc:
                doc_ids, errors = [self.root.name], {self.root.name: exc}
            self._unreadable.report(str(self.root), errors, "it is listed under the name of its folder")
            return doc_ids
        scope_root = self._scope_root(s)
        if not scope_root.is_dir():
            return []
        out: list[str] = []
        errors: dict[str, Exception] = {}
        for entry in sorted(scope_root.iterdir()):
            try:
                out.append(_when_allowed(lambda: read_manifest(entry)).doc_id)
            except (FileNotFoundError, NotADirectoryError):
                continue  # no document, or deleted meanwhile
            except Exception as exc:  # broken, or only half written yet
                errors[entry.name] = exc
        self._unreadable.report(str(scope_root), errors)
        return out

    def open_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = self._bundle_dir(doc_id, s)
        except (FileNotFoundError, PermissionError):
            return None
        # Try `files/<rel>` first (source-side assets the markdown
        # referenced literally), then `static/<rel>` (rendered plot
        # images the static-export pipeline drops into
        # ``static/images/...`` — kept in S3 layout sync with this).
        for subdir in ("files", "static"):
            root = _resolve(bundle / subdir)
            candidate = _resolve(root / rel_path)
            if not candidate.is_relative_to(root):
                _log_refused(candidate, root)
                continue
            stored = _open_file(candidate)
            if stored is not None:
                return stored
        return None

    def _upload_dir(self, doc_id: str, scope: "Scope") -> Path:
        """The bundle folder an upload goes to, with traversal protection."""
        check_doc_id(doc_id)
        if "\0" in doc_id:
            raise PermissionError(f"doc_id {doc_id!r} has a NUL character")
        # Single-doc deployments shouldn't be uploaded into via the
        # CLI; the file layout has no per-doc subdirectory.
        if self._is_single_doc():
            raise PermissionError("uploads not supported on single-doc deployments")
        scope_root = self._scope_root(scope)
        bundle_root = _resolve(scope_root / doc_id)
        if bundle_root == scope_root or not bundle_root.is_relative_to(scope_root):
            _log_refused(bundle_root, scope_root)
            raise PermissionError(f"doc_id {doc_id!r} escapes scope root")
        return bundle_root

    @staticmethod
    def _is_claim(bundle: Path, path: Path) -> bool:
        """Whether a resolved path inside the bundle is its claim file, under whatever name."""
        if is_claim_path(path.relative_to(bundle).as_posix()):
            return True
        try:
            return _when_allowed(lambda: path.samefile(bundle / UPLOAD_CLAIM_FILE))
        except PermissionError:
            return True  # nothing says that it is another file
        except OSError:
            return False

    def _upload_target(self, doc_id: str, rel_path: str, scope: "Scope") -> Path:
        return self._target_in(self._upload_dir(doc_id, scope), rel_path)

    def _target_in(self, bundle_root: Path, rel_path: str) -> Path:
        if "\0" in rel_path:
            raise PermissionError(f"rel_path {rel_path!r} has a NUL character")
        target = _resolve(bundle_root / rel_path)
        if not target.is_relative_to(bundle_root):
            _log_refused(target, bundle_root)
            raise PermissionError(f"rel_path {rel_path!r} escapes bundle root")
        if self._is_claim(bundle_root, target):
            raise PermissionError(f"rel_path {rel_path!r} is reserved")
        problem = _when_allowed(lambda: self._why_not_a_file(bundle_root, target))
        if problem is not None:
            raise PermissionError(f"rel_path {rel_path!r} {problem}")
        return target

    @staticmethod
    def _why_not_a_file(bundle: Path, target: Path) -> Optional[str]:
        """Why no file can be stored at this resolved path in the bundle; None when nothing speaks against it."""

        def mode(path: Path) -> int:
            # One look at each path: between two it may be deleted.
            try:
                return path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                return 0

        folders = [target, *target.parents]
        folders = folders[1 : folders.index(bundle) + 1]
        existing = bundle.parent
        while not existing.exists():
            existing = existing.parent
        try:
            # Each name on its own, in a folder that exists: below a missing one a name is not looked at.
            for path in (*(existing / name for name in target.relative_to(bundle.parent).parts), target):
                try:
                    path.lstat()
                except (FileNotFoundError, NotADirectoryError):
                    pass
            if target == bundle or stat.S_ISDIR(mode(target)):
                return "names a folder"
            if any(found and not stat.S_ISDIR(found) for found in map(mode, folders)):
                return "leads through a file"
        except OSError as exc:
            if exc.errno not in (errno.ENAMETOOLONG, errno.EINVAL):
                raise
            return "is no name for a file here"
        return None

    @staticmethod
    def _files_in(bundle: Path) -> Iterator[Path]:
        """The files of the bundle, without those deleted meanwhile. A folder that can't be read is an error."""

        def failed(exc: OSError) -> None:
            if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                raise exc

        for folder, _, names in os.walk(bundle, onerror=failed):
            yield from (path for path in (Path(folder, name) for name in names) if path.is_file())

    def _has_files(self, doc_id: str, scope: "Scope") -> bool:
        bundle = self._upload_dir(doc_id, scope)
        return _when_allowed(lambda: any(True for _ in self._files_in(bundle)))

    def _read_upload_claim(self, doc_id: str, scope: "Scope") -> Optional[bytes]:
        path = self._upload_dir(doc_id, scope) / UPLOAD_CLAIM_FILE
        try:
            data = _when_allowed(path.read_bytes)
            if not data:
                # Opened but not written yet: wait for the request that holds the lock. It stays empty when
                # the process that created it ended before the write.
                with _upload_lock(doc_id):
                    data = _when_allowed(path.read_bytes)
        except (FileNotFoundError, NotADirectoryError):
            return None
        return data

    def _write_upload_claim(self, doc_id: str, data: bytes, scope: "Scope", *, create: bool) -> None:
        path = self._upload_dir(doc_id, scope) / UPLOAD_CLAIM_FILE
        if not create:
            # Without the folder another process has deleted the document, and the claim with it.
            with suppress(FileNotFoundError):
                _when_allowed(lambda: path.write_bytes(data))
            return

        def open_new():
            path.parent.mkdir(parents=True, exist_ok=True)
            return path.open("xb")

        try:
            fh = _when_allowed(open_new)
        except FileExistsError as exc:
            raise DocExistsError(doc_id) from exc
        try:
            with fh:
                fh.write(data)
        except OSError:
            # An empty claim would keep everyone but admins from this id.
            _when_allowed(lambda: path.unlink(missing_ok=True))
            raise

    def _undo_first_upload(self, doc_id: str, rel_path: str, scope: "Scope") -> None:
        bundle_root = self._upload_dir(doc_id, scope)
        own = (_resolve(bundle_root / rel_path), bundle_root / UPLOAD_CLAIM_FILE)
        if _when_allowed(lambda: any(path not in own for path in self._files_in(bundle_root))):
            return
        for path in own:
            _when_allowed(lambda: path.unlink(missing_ok=True))
        # Only empty folders go: another process may store a file meanwhile.
        for folder in (*sorted(bundle_root.rglob("*"), reverse=True), bundle_root):
            _when_allowed(folder.rmdir)

    def stage_file(self, doc_id: str, rel_path: str, *, scope: Optional["Scope"] = None) -> StagedFile:
        self._upload_target(doc_id, rel_path, scope if scope is not None else _default_shared_scope())
        return _PartFile(self._parts)

    def remove_abandoned_uploads(self) -> None:
        self._parts.remove_abandoned()

    def put_bundle_file(
        self,
        doc_id: str,
        rel_path: str,
        data: Union[bytes, StagedFile],
        *,
        scope: Optional["Scope"] = None,
    ) -> None:
        s = scope if scope is not None else _default_shared_scope()
        bundle_root = self._upload_dir(doc_id, s)
        target = self._target_in(bundle_root, rel_path)
        is_database = target == _resolve(bundle_root / self.db_filename)
        if isinstance(data, _PartFile):
            staged = data
            staged.commit(lambda: self._move_in(staged.path, target, is_database))
            return
        part, _ = self._parts.create(lambda path: path.write_bytes(data))
        self._move_in(part, target, is_database)

    def _move_in(self, part: Path, target: Path, is_database: bool) -> None:
        """Give a complete part file its place in the bundle, in one step for every reader; it is gone then."""
        beside = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._replace(part, target, is_database)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # The document is on another file system than the root of the store.
                beside = target.with_name(f".{uuid.uuid4().hex}.part")
                shutil.copyfile(part, beside)
                self._replace(beside, target, is_database)
        finally:
            if beside is not None:
                beside.unlink(missing_ok=True)
            self._parts.remove(part)

    def _replace(self, part: Path, target: Path, is_database: bool) -> None:
        try:
            if is_database:
                self._change_db_file(target, lambda: os.replace(part, target))
            else:
                _when_allowed(lambda: os.replace(part, target))
        except PermissionError as exc:
            # Windows refuses this while the file is open, which a download can keep up for long.
            raise FileBusyError(f"{target.name!r} can't be replaced now, probably because it is being read") from exc

    def delete_doc(self, doc_id: str, *, scope: Optional["Scope"] = None) -> int:
        s = scope if scope is not None else _default_shared_scope()
        if self._is_single_doc():
            raise PermissionError("deletes not supported on single-doc deployments")
        check_doc_id(doc_id)
        scope_root = self._scope_root(s)
        bundle_root = _resolve(scope_root / doc_id)
        if bundle_root == scope_root or not bundle_root.is_relative_to(scope_root):
            _log_refused(bundle_root, scope_root)
            raise PermissionError(f"doc_id {doc_id!r} escapes scope root")
        with _upload_lock(doc_id):
            if not bundle_root.is_dir():
                return 0
            files = [p for p in bundle_root.rglob("*") if p.is_file()]
            database = bundle_root / self.db_filename

            def remove() -> None:
                # The database first: when it can't be removed, the document stays whole.
                database.unlink(missing_ok=True)
                shutil.rmtree(bundle_root)

            self._change_db_file(database, remove)
            return len([p for p in files if p != bundle_root / UPLOAD_CLAIM_FILE] or files)

    def get_bundle_manifest(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional["BundleManifest"]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = self._bundle_dir(doc_id, s)
        except (FileNotFoundError, PermissionError):
            return None
        try:
            return read_manifest(bundle)
        except (FileNotFoundError, Exception):
            return None

    def get_table(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[TableData]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            return self._read_db(doc_id, s, lambda db: db.get_table(key))
        except FileNotFoundError:
            return None

    def get_plot(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[PlotData]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            return self._read_db(doc_id, s, lambda db: db.get_plot(key))
        except FileNotFoundError:
            return None

    def get_three_d_meta(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[ThreeDData]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            return self._read_db(doc_id, s, lambda db: db.get_three_d(key))
        except FileNotFoundError:
            return None

    def list_bundle_files(self, doc_id: str, *, scope: Optional["Scope"] = None) -> list:
        import mimetypes

        from .base import BundleFileEntry

        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = _resolve(self._bundle_dir(doc_id, s))
        except (FileNotFoundError, PermissionError):
            return []
        out: list[BundleFileEntry] = []
        # `os.walk` passes over a folder that is deleted meanwhile; `rglob` of Python 3.10 raises an error.
        for path in sorted(Path(folder, name) for folder, _, names in os.walk(bundle) for name in names):
            rel = path.relative_to(bundle).as_posix()
            if rel == UPLOAD_CLAIM_FILE:
                continue
            try:
                if not path.is_file():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            ctype, _ = mimetypes.guess_type(rel)
            out.append(BundleFileEntry(rel_path=rel, size=size, content_type=ctype or ""))
        return out

    def open_three_d_fea_artefact(
        self, doc_id: str, key: str, filename: str, *, scope: Optional["Scope"] = None
    ) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = _resolve(self._bundle_dir(doc_id, s))
        except (FileNotFoundError, PermissionError):
            return None
        # Reject path traversal: filename must resolve under
        # `<bundle>/assets/3d/<key>/`.
        clean = filename.replace("\\", "/").strip("/")
        if not clean or ".." in clean.split("/") or "/" in key or ".." in key:
            return None
        artefact_root = _resolve(bundle / "assets" / "3d" / key)
        candidate = _resolve(artefact_root / clean)
        if not candidate.is_relative_to(artefact_root):
            _log_refused(candidate, artefact_root)
            return None
        return _open_file(candidate)

    def open_three_d_poster(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        meta = self.get_three_d_meta(doc_id, key, scope=s)
        if meta is None or not isinstance(meta.metadata, dict):
            return None
        image_path = meta.metadata.get("image_path")
        if not image_path:
            return None
        try:
            bundle = self._bundle_dir(doc_id, s)
        except (FileNotFoundError, PermissionError):
            return None
        # `assets/3d/<key>.png` lives outside <bundle>/files/, so we
        # resolve from the bundle root and just gate the result with
        # `is_relative_to(bundle)`.
        candidate = _resolve(bundle / image_path)
        bundle = _resolve(bundle)
        if not candidate.is_relative_to(bundle):
            _log_refused(candidate, bundle)
            return None
        if self._is_claim(bundle, candidate):
            return None
        return _open_file(candidate)

    def open_static_file(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        path = self._static_path(doc_id, rel, scope)
        return None if path is None else _open_file(path)

    def get_static_file_tag(self, doc_id: str, rel: str, *, scope: Optional["Scope"] = None) -> Optional[str]:
        try:
            path = self._static_path(doc_id, rel, scope)
            version = None if path is None else FileVersion.of(path)
        except OSError:
            return None
        return None if version is None else str(version)

    def open_presets(self, doc_id: str, *, scope: Optional["Scope"] = None) -> Optional[StoredFile]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = self._bundle_dir(doc_id, s)
        except FileNotFoundError:
            return None
        path = _resolve(bundle / "assets" / "presets.json")
        if not path.is_relative_to(bundle):
            _log_refused(path, bundle)
            raise PermissionError("presets path escapes bundle")
        return _open_file(path)

    def _static_path(self, doc_id: str, rel: str, scope: Optional["Scope"]) -> Optional[Path]:
        s = scope if scope is not None else _default_shared_scope()
        try:
            bundle = self._bundle_dir(doc_id, s)
        except FileNotFoundError:
            return None
        path = _resolve(bundle / "static" / rel)
        if not path.is_relative_to(_resolve(bundle / "static")):
            _log_refused(path, bundle / "static")
            raise PermissionError(f"static path escapes bundle: {rel!r}")
        return path if _when_allowed(path.is_file) else None

    def open_three_d(self, doc_id: str, key: str, *, scope: Optional["Scope"] = None) -> StoredFile:
        s = scope if scope is not None else _default_shared_scope()
        meta = self.get_three_d_meta(doc_id, key, scope=s)
        if meta is None:
            raise KeyError(f"3D asset not found: doc_id={doc_id!r} key={key!r}")

        bundle = self._bundle_dir(doc_id, s)
        # `glb_path` is bundle-relative — enforce that here too.
        full_path = _resolve(bundle / meta.glb_path)
        if not full_path.is_relative_to(bundle):
            _log_refused(full_path, bundle)
            raise PermissionError(f"3D asset path escapes bundle: {meta.glb_path!r}")
        if self._is_claim(bundle, full_path):
            raise PermissionError(f"3D asset path is not a bundle file: {meta.glb_path!r}")
        stored = _open_file(full_path)
        if stored is None:
            raise FileNotFoundError(f"3D asset file missing on disk: {full_path}")
        return stored
