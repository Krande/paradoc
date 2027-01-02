"""FastAPI app factory for `paradoc serve`.

Endpoints mirror `paradoc.docstore.DocStore`. Files go in both
directions a piece at a time (`uploads.py`, `files.py`), so the memory of
the server does not grow with their size. The routes for single files
support HTTP Range.

NOTE: `from __future__ import annotations` is intentionally absent —
FastAPI introspects function annotations at create_app() time and would
fail to resolve `Request` (imported inside the function body for the
optional-fastapi-dep contract) against module globals if annotations
were lazy strings, causing every `request: Request` route to 422 with
"missing query param 'request'".
"""

import json
import logging
import os
import sys
import threading
from collections import OrderedDict
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Callable, Mapping, Optional

from paradoc.docstore import DocStore
from paradoc.docstore.base import (
    DamagedClaimError,
    DocExistsError,
    few_at_a_time,
    is_manifest_path,
)
from paradoc.docstore.manifest import MAX_MANIFEST_SIZE, BundleManifest
from paradoc.docstore.static_plots import (
    PLOT_INDEX_FILE,
    index_from_bulk,
    plot_file_name,
)
from paradoc.docstore.transfer import (
    FileBusyError,
    OpenFile,
    StoredFile,
    UploadEndedError,
)
from paradoc.docstore.versions import (
    DocAtVersion,
    PublishError,
    VersionGoneError,
    is_version_id,
)

from .auth import AuthConfig, User
from .headers import DocumentFileHeaders, page_policy
from .scope import Scope, ScopeParseError, can_access, parse_scope, resolve_project_slug

logger = logging.getLogger(__name__)

# Names the version that the answer with a document's manifest is of.
VERSION_HEADER = "X-Paradoc-Version"


def scope_from_path():
    """Build a FastAPI dependency that resolves the ``{scope}`` path
    segment into a :class:`Scope`, slug-resolves it, and enforces
    :func:`can_access`. Routes hang off this dep:

        @app.get("/api/scopes/{scope}/things")
        async def list_things(s: Scope = Depends(scope_from_path())):
            ...

    Lives here in the web layer (not in :mod:`paradoc.serve.scope`)
    because it's the only piece that needs FastAPI's ``Request`` /
    ``Depends``. The pure scope domain logic it calls stays fastapi-free.
    """
    from fastapi import Depends, HTTPException, Request

    from . import auth as auth_module

    async def _dep(
        scope: str,
        request: Request,
        user: User = Depends(auth_module.current_user),
    ) -> Scope:
        try:
            s = parse_scope(scope, user)
        except ScopeParseError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        pool = getattr(request.app.state, "db_pool", None)
        try:
            s = await resolve_project_slug(pool, s)
        except PermissionError:
            raise HTTPException(status_code=403, detail="forbidden")
        if not await can_access(user, s, pool):
            raise HTTPException(status_code=403, detail="forbidden")
        return s

    return _dep


def _pkg_version(name: str) -> Optional[str]:
    """Best-effort package version lookup; returns None if not installed."""
    try:
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as _v

        try:
            return _v(name)
        except PackageNotFoundError:
            return None
    except Exception:
        return None


def _build_info() -> dict[str, Any]:
    """Snapshot the runtime + image identity. Computed once at app build.

    `image_sha` and `image_tag` come from env vars the Docker build bakes
    in (see Dockerfile `PARADOC_BUILD_SHA` / `PARADOC_BUILD_TAG`); fall
    back to "unknown" when running outside the container so local dev
    doesn't crash on missing values.
    """
    import paradoc as _paradoc

    return {
        "paradoc_version": getattr(_paradoc, "__version__", _pkg_version("paradoc")),
        "python_version": sys.version.split()[0],
        "python_full_version": sys.version,
        "platform": sys.platform,
        "fastapi_version": _pkg_version("fastapi"),
        "uvicorn_version": _pkg_version("uvicorn"),
        "obstore_version": _pkg_version("obstore"),
        "image_sha": os.environ.get("PARADOC_BUILD_SHA") or "unknown",
        "image_tag": os.environ.get("PARADOC_BUILD_TAG") or "unknown",
        "build_time": os.environ.get("PARADOC_BUILD_TIME") or "unknown",
    }


def create_app(
    *,
    doc_store: DocStore,
    static_dir: Optional[Path] = None,
    database_url: Optional[str] = None,
):
    """Build the FastAPI app. Imports FastAPI lazily so this module is
    importable without the `serve` extra installed.

    ``database_url`` (or env ``PARADOC_DATABASE_URL``) drives the
    optional Postgres control plane (users, projects, memberships).
    When empty, paradoc-serve runs in shared-only mode and the pool
    on ``app.state.db_pool`` stays ``None``.

    Auth is driven by env vars (``PARADOC_AUTH_ENABLED``,
    ``PARADOC_OIDC_PROVIDERS_JSON``, ``PARADOC_AUTH_ADMIN_GROUP``); see
    :mod:`paradoc.serve.auth`. When disabled, every request gets a
    synthetic local-dev admin user so dev paths stay untouched.

    The largest file of an upload comes from the env var
    ``PARADOC_MAX_UPLOAD_MB``; a wrong value raises ``ValueError``.
    """
    try:
        from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
        from fastapi.responses import JSONResponse, Response
        from starlette.concurrency import run_in_threadpool
        from starlette.requests import ClientDisconnect
    except ImportError as exc:
        raise RuntimeError(
            "FastAPI is required for `paradoc serve`. Install the `serve` extra " "(pip install paradoc[serve])."
        ) from exc

    db_url = database_url or os.environ.get("PARADOC_DATABASE_URL", "")

    @asynccontextmanager
    async def lifespan(app):
        from . import auth as auth_module
        from . import db as db_module

        try:
            app.state.db_pool = await db_module.init_pool(db_url)
        except Exception:
            logger.exception("db: pool init failed; running shared-only")
            app.state.db_pool = None
        try:
            await run_in_threadpool(doc_store.remove_abandoned_uploads)
        except Exception:
            logger.exception("could not remove abandoned uploads")
        yield
        try:
            # The requests are over, or cancelled: a cancelled one may not get to end its upload itself.
            await run_in_threadpool(uploads.abort_all)
        except Exception:
            logger.exception("could not end the uploads under way")
        try:
            await auth_module.aclose(app)
        except Exception:
            logger.exception("auth close failed")
        try:
            await db_module.close_pool(app.state.db_pool)
        except Exception:
            logger.exception("db close failed")

    app = FastAPI(
        title="paradoc",
        description="Read-only HTTP API over a compiled paradoc bundle.",
        version="1",
        lifespan=lifespan,
    )
    # Install OIDC verifier + config on app.state. Reads
    # PARADOC_AUTH_ENABLED / PARADOC_OIDC_PROVIDERS_JSON /
    # PARADOC_AUTH_ADMIN_GROUP from env. When disabled, current_user()
    # returns the synthetic local-dev principal so dev paths stay
    # untouched.
    from . import auth as auth_module
    from .body import (
        MAX_FILE_LIST_SIZE,
        MAX_JSON_SIZE,
        MB,
        Body,
        BodyTooLargeError,
        StalledError,
        max_upload_mb,
        read_body,
        stalled,
    )
    from .files import etag_of, is_unchanged, send_conditionally, send_file
    from .uploads import StorageFullError, Uploads

    max_file_mb = max_upload_mb()
    uploads = Uploads()

    auth_module.install(app)
    app.add_middleware(DocumentFileHeaders)

    # Compute build info once at app create. Env vars don't change after
    # process start, so caching at the closure level is safe and saves a
    # few µs per /api/info call.
    # `max_upload_bytes`: `paradoc publish` checks its files against it before it sends the first.
    # `publishes_versions`: whether it can send them as a version of their own, and then make that live.
    _info_snapshot = {
        **_build_info(),
        "max_upload_bytes": max_file_mb * MB,
        "publishes_versions": doc_store.keeps_versions,
    }

    # ── Public discovery endpoints (no auth) ─────────────────────────

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        # Liveness/readiness must be trivial: prove the process + event loop
        # are alive, nothing more. It previously returned doc_store.list_doc_ids(),
        # a SYNCHRONOUS S3 list — run on every 15s probe inside this async handler
        # it blocked the whole event loop, and when Garage/the node was slow it
        # exceeded the probe timeout and got the pod killed (crashloop) while also
        # stalling every concurrent request. Never touch external I/O here.
        return {"status": "ok"}

    @app.get("/api/info")
    async def info() -> dict[str, Any]:
        return _info_snapshot

    # Runtime config injected at the SPA's <script src="/config.js">. Same-host
    # serving (paradoc.<host>/ and /api/*), so apiBase is empty. When auth is
    # enabled, also emits the first trusted IdP's issuer + client_id so the
    # SPA can initiate the OIDC PKCE code flow without hard-coding values
    # into the bundle. Multi-provider UI is a later iteration; the SPA picks
    # the first entry for v0.
    @app.get("/config.js")
    async def config_js():
        cfg: AuthConfig = app.state.auth_config
        payload: dict[str, Any] = {"transport": "rest", "apiBase": ""}
        if cfg.enabled and cfg.providers:
            p = cfg.providers[0]
            payload["authEnabled"] = True
            payload["authIssuer"] = p.issuer
            payload["authClientId"] = p.client_id
            payload["authAudience"] = p.audience or p.client_id
        else:
            payload["authEnabled"] = False
        body = "window.__PARADOC_CONFIG__ = " + json.dumps(payload) + ";\n"
        return Response(content=body, media_type="application/javascript")

    async def _read_json(request: Request) -> Any:
        too_large = f"the request body is too large: at most {MAX_JSON_SIZE // 1024} kB"
        return json.loads(await read_body(request, MAX_JSON_SIZE, too_large))

    # ── Authenticated endpoints ──────────────────────────────────────

    @app.get("/api/me")
    async def me(user: User = Depends(auth_module.current_user)) -> dict[str, Any]:
        return {
            "id": user.id,
            "iss": user.iss,
            "subject": user.subject,
            "email": user.email,
            "display_name": user.display_name,
            "groups": sorted(user.groups),
            "is_admin": user.is_admin,
        }

    # ── API tokens (paradoc publish CLI) ─────────────────────────────
    #
    # Long-lived bearer credentials owned by each user. The plaintext
    # token is shown exactly once on create; subsequent GETs only
    # return metadata. Hash is sha256 of plaintext, no salt — the
    # plaintext is 32 bytes of secrets.token_bytes (256 bits), so
    # brute-forcing the hash is not a realistic attack.

    @app.get("/api/me/tokens")
    async def list_my_tokens(request: Request, user: User = Depends(auth_module.current_user)) -> dict[str, Any]:
        pool = getattr(request.app.state, "db_pool", None)
        if pool is None:
            raise HTTPException(
                status_code=503,
                detail="api-token feature requires a Postgres-backed deployment",
            )
        from . import db as _db

        return {"tokens": await _db.list_api_tokens(pool, user.id)}

    @app.post("/api/me/tokens")
    async def create_my_token(
        request: Request,
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        import hashlib
        import secrets

        pool = getattr(request.app.state, "db_pool", None)
        if pool is None:
            raise HTTPException(
                status_code=503,
                detail="api-token feature requires a Postgres-backed deployment",
            )
        # Local-dev synthetic user is in the DB (auto-upserted) but we
        # don't issue tokens for it — it's already a no-auth shortcut.
        if user.id.startswith("00000000"):
            raise HTTPException(
                status_code=403,
                detail="cannot issue tokens for the local-dev user",
            )
        body = await _read_json(request)
        name = str(body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="name required")
        if len(name) > 200:
            raise HTTPException(status_code=400, detail="name too long")

        # Plaintext shape: `paradoc_` + base64url(32 bytes). The prefix
        # makes the token recognisable in logs / vault dumps and gates
        # the API-token path inside the verifier.
        raw = secrets.token_urlsafe(32)
        plaintext = f"paradoc_{raw}"
        digest = hashlib.sha256(plaintext.encode("utf-8")).digest()

        from . import db as _db

        row = await _db.create_api_token(pool, user_id=user.id, name=name, token_hash=digest)
        # Plaintext returned exactly once. The client is expected to
        # stash it immediately; subsequent GETs only see the metadata.
        return {**row, "token": plaintext}

    @app.delete("/api/me/tokens/{token_id}")
    async def revoke_my_token(
        token_id: str,
        request: Request,
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        pool = getattr(request.app.state, "db_pool", None)
        if pool is None:
            raise HTTPException(
                status_code=503,
                detail="api-token feature requires a Postgres-backed deployment",
            )
        import uuid as _uuid

        try:
            _uuid.UUID(token_id)
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(status_code=400, detail="invalid token id")
        from . import db as _db

        ok = await _db.revoke_api_token(pool, token_id=token_id, user_id=user.id)
        if not ok:
            raise HTTPException(status_code=404, detail="token not found")
        return {"status": "revoked"}

    # ── Doc-content endpoints ────────────────────────────────────────
    #
    # Each operation has two URL forms:
    #   * Legacy:       /api/docs/{doc_id}/...
    #                   Implicitly scope=shared. Used by the existing
    #                   single-page frontend.
    #   * Scope-aware:  /api/scopes/{scope}/docs/{doc_id}/...
    #                   Explicit scope, gated by scope_from_path() which
    #                   verifies membership. Used by the (future) admin
    #                   UI and project-scoped views.
    #
    # Both URL forms call the same helper. The helper takes a Scope and
    # the doc identifier; route handlers wire either Scope.shared() or
    # the Depends(scope_from_path()) dep result.
    #
    # Every one of them takes `?version=<id>`, the id that the manifest's
    # answer has in VERSION_HEADER: the answer is of that version then, or a
    # 410 when it is gone. Without it, it is of the version that is live. The
    # helpers settle which one that is with `at_version`, once a request.

    def _version_id(text: str) -> str:
        if not is_version_id(text):
            raise HTTPException(status_code=400, detail="a version id has 32 digits, 0-9 and a-f")
        return text

    async def _read_doc(doc_id: str, version: Optional[str] = None) -> str:
        return doc_id if version is None else DocAtVersion(doc_id, _version_id(version), asked=True)

    _ReadDoc = Annotated[str, Depends(_read_doc)]

    @app.exception_handler(VersionGoneError)
    async def _version_gone(request: Request, exc: VersionGoneError) -> JSONResponse:
        return JSONResponse(status_code=410, content={"detail": f"{exc}: open the document again"})

    def _missing(doc_id: str, scope: Scope, detail: str) -> HTTPException:
        """The 404 for something the document doesn't have; raises the error for a version that is gone."""
        doc_store.check_version(doc_id, scope=scope)
        return HTTPException(status_code=404, detail=detail)

    def _nothing(doc_id: str, scope: Scope) -> JSONResponse:
        """The answer for a file that a bundle has only when there is something to put in it."""
        doc_store.check_version(doc_id, scope=scope)
        return JSONResponse(content={})

    def _cache_headers(without_sign_in: str) -> dict[str, str]:
        """The Cache-Control of a file, poster, FEA file or 3D blob, in any scope."""
        # A request is authenticated by its Authorization header alone (no cookie). A shared cache may not
        # store the answer to such a request unless the answer says "public" -- and must not here, as
        # `user:me` is one address for every user. `no-cache` lets the browser keep its copy but makes it
        # ask each time, so the access check runs again (another user, a removed member) and unchanged
        # content costs a 304. Shared documents too: "shared" is every signed-in user, not everyone.
        if app.state.auth_config.enabled:
            return {"Cache-Control": "private, no-cache"}
        return {"Cache-Control": without_sign_in}

    def _file_response(open_file: Callable[[], Optional[StoredFile]], media_type: str, request: Request):
        """The answer with a file of a document, or None when there is no such file."""
        headers = _cache_headers("public, max-age=3600")
        return send_conditionally(open_file, request, media_type, lambda stored: (etag_of(stored), headers))

    def _static_json(doc_id: str, rel: str, scope: Scope, headers: Optional[Mapping[str, str]] = None):
        """The answer with a JSON file of the static export, or None when there is no such file."""
        stored = doc_store.open_static_file(doc_id, rel, scope=scope)
        return None if stored is None else send_file(stored, "application/json", headers)

    def _list_docs(scope: Scope) -> dict[str, Any]:
        groups = doc_store.list_doc_groups()
        return {
            "docs": doc_store.list_doc_ids(scope),
            "groups": [{"key": g.key, "label": g.label, "docs": list(g.doc_ids)} for g in groups],
        }

    def _get_manifest(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        version = doc_id.version if isinstance(doc_id, DocAtVersion) else ""
        # The second one lets a page from another origin read the first.
        headers = {VERSION_HEADER: version, "Access-Control-Expose-Headers": VERSION_HEADER} if version else None
        response = _static_json(doc_id, "manifest.json", scope, headers)
        if response is None:
            raise _missing(doc_id, scope, "manifest not found")
        return response

    def _get_section(doc_id: str, idx: int, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        response = _static_json(doc_id, f"sections/{idx}.json", scope) if idx >= 0 else None
        if response is None:
            raise _missing(doc_id, scope, f"section {idx} not found")
        return response

    def _get_all_plots(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        return _static_json(doc_id, "plots.json", scope) or _nothing(doc_id, scope)

    # Lazy plot loading. The reader fetches the small plot index at load and one plot's figure
    # when it goes interactive, instead of the whole `plots.json`. Bundles published before the
    # per-plot split have only `plots.json`: parse it once and serve the index and the single
    # figures out of that, cached so a reader opening several plots does not refetch and reparse a
    # multi-megabyte file for each. An entry counts only while the stored file has the tag it had
    # before it was read. So an upload or a delete, from any process and also during a read, never
    # leaves old plots behind. A large file is not parsed: that takes several times its size in memory.
    # Without an index the reader loads the whole file itself, as it did before the split.
    _bulk_plot_cache: "OrderedDict[tuple[str, str, str], tuple[str, dict]]" = OrderedDict()
    _bulk_plot_lock = threading.Lock()
    _BULK_PLOT_MAX = 4
    _BULK_PLOT_SIZE = 8 * MB

    def _bulk_plots(doc_id: str, scope: Scope) -> Optional[dict]:
        ck = (scope.prefix(), str(doc_id), doc_id.version if isinstance(doc_id, DocAtVersion) else "")
        tag = doc_store.get_static_file_tag(doc_id, "plots.json", scope=scope)
        with _bulk_plot_lock:
            hit = _bulk_plot_cache.get(ck)
            if hit is not None:
                if hit[0] == tag:
                    _bulk_plot_cache.move_to_end(ck)
                    return hit[1]
                del _bulk_plot_cache[ck]
        stored = doc_store.open_static_file(doc_id, "plots.json", scope=scope)
        if stored is None:
            return None
        if stored.size > _BULK_PLOT_SIZE:
            stored.close()
            raise HTTPException(
                status_code=404,
                detail=f"the plots of {doc_id!r} are in one file of more than {_BULK_PLOT_SIZE // MB} MB, which the "
                "server doesn't take apart: fetch them all at once, or publish the document again with a paradoc "
                "that writes a file for each plot",
            )
        try:
            plots = json.loads(stored.read_all())
        except ValueError:
            return None
        if not isinstance(plots, dict):
            return None
        if tag is None:
            return plots
        with _bulk_plot_lock:
            _bulk_plot_cache[ck] = (tag, plots)
            _bulk_plot_cache.move_to_end(ck)
            while len(_bulk_plot_cache) > _BULK_PLOT_MAX:
                _bulk_plot_cache.popitem(last=False)
        return plots

    def _get_plot_index(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        response = _static_json(doc_id, PLOT_INDEX_FILE, scope)
        if response is not None:
            return response
        plots = _bulk_plots(doc_id, scope)
        return JSONResponse(content=index_from_bulk(plots)) if plots else _nothing(doc_id, scope)

    def _get_plot_figure(doc_id: str, key: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        response = _static_json(doc_id, plot_file_name(key), scope)
        if response is not None:
            return response
        plots = _bulk_plots(doc_id, scope)
        if not plots or key not in plots:
            raise _missing(doc_id, scope, f"plot {key!r} not found")
        return JSONResponse(content=plots[key])

    def _get_all_tables(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        return _static_json(doc_id, "tables.json", scope) or _nothing(doc_id, scope)

    def _get_all_images(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        return _static_json(doc_id, "images.json", scope) or _nothing(doc_id, scope)

    def _get_table(doc_id: str, key: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        table = doc_store.get_table(doc_id, key, scope=scope)
        if table is None:
            raise _missing(doc_id, scope, f"table {key!r} not found")
        return JSONResponse(content=json.loads(table.model_dump_json()))

    def _get_plot(doc_id: str, key: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        plot = doc_store.get_plot(doc_id, key, scope=scope)
        if plot is None:
            raise _missing(doc_id, scope, f"plot {key!r} not found")
        return JSONResponse(content=json.loads(plot.model_dump_json()))

    def _get_presets(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        stored = doc_store.open_presets(doc_id, scope=scope)
        return _nothing(doc_id, scope) if stored is None else send_file(stored, "application/json")

    def _get_3d_meta(doc_id: str, key: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        meta = doc_store.get_three_d_meta(doc_id, key, scope=scope)
        if meta is None:
            raise _missing(doc_id, scope, f"3D asset {key!r} not found")
        body = json.loads(meta.model_dump_json())
        # Promote `metadata.image_path` (set by the figure-source
        # filters when a poster PNG sibling was baked) to a top-level
        # field so the REST transport in the frontend can detect that
        # a poster is available and fetch it via /3d/{key}/poster.
        # Mirrors what the static-export pass writes into three_d.json.
        md = meta.metadata if isinstance(meta.metadata, dict) else {}
        if md.get("image_path"):
            body["image_path"] = md["image_path"]
        # FEA artefact bundle hints: when adapy's bake landed under
        # `assets/3d/<key>/`, surface the bundle directory + manifest
        # path so the frontend knows to dispatch to the artefact-aware
        # mount (load_fea_streaming-style) instead of plain mountViewer.
        if md.get("fea_bundle_dir"):
            body["fea_bundle_dir"] = md["fea_bundle_dir"]
        if md.get("fea_manifest_path"):
            body["fea_manifest_path"] = md["fea_manifest_path"]
        # Mode-view rows (`fea_artefact_bundle_mode_view`) share the
        # canonical bundle's files but ask the embed to render a
        # specific mode. `fea_bundle_key` is the key the bundle was
        # copied under (`<bundle>/assets/3d/<bundle_key>/...`), which
        # the frontend uses to build the manifest URL — distinct from
        # `key`, which is the mode-view row's own identifier (e.g.
        # `<case>_mode_3`).
        if md.get("fea_bundle_key"):
            body["fea_bundle_key"] = md["fea_bundle_key"]
        if isinstance(md.get("fea_mode_index"), int):
            body["fea_mode_index"] = md["fea_mode_index"]
        # How the document wants the viewer to start out drawing beam elements.
        if isinstance(md.get("fea_beam_solids"), bool):
            body["fea_beam_solids"] = md["fea_beam_solids"]
        return JSONResponse(content=body)

    def _list_bundle_files(doc_id: str, scope: Scope):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        entries = doc_store.list_bundle_files(doc_id, scope=scope)
        if not entries:
            doc_store.check_version(doc_id, scope=scope)
        return {
            "doc_id": doc_id,
            "files": [
                {
                    "rel_path": e.rel_path,
                    "size": e.size,
                    "content_type": e.content_type,
                }
                for e in entries
            ],
        }

    def _get_3d_fea_artefact(doc_id: str, key: str, filename: str, scope: Scope, request: Request):
        import mimetypes

        media_type, _ = mimetypes.guess_type(filename)
        if media_type is None:
            # `.bin` field blobs aren't mime-typed by default; fall
            # back to octet-stream so browsers don't try to decode
            # them as text.
            media_type = "application/octet-stream"
        doc_id = doc_store.at_version(doc_id, scope=scope)
        open_file = partial(doc_store.open_three_d_fea_artefact, doc_id, key, filename, scope=scope)
        response = _file_response(open_file, media_type, request)
        if response is None:
            raise _missing(doc_id, scope, f"FEA artefact {filename!r} not found for 3D key {key!r}")
        return response

    def _get_3d_poster(doc_id: str, key: str, scope: Scope, request: Request):
        doc_id = doc_store.at_version(doc_id, scope=scope)
        open_file = partial(doc_store.open_three_d_poster, doc_id, key, scope=scope)
        response = _file_response(open_file, "image/png", request)
        if response is None:
            raise _missing(doc_id, scope, f"3D asset {key!r} has no poster (no metadata.image_path or file missing)")
        return response

    def _get_file(doc_id: str, rel_path: str, scope: Scope, request: Request):
        # An image's `?v=<hash>` in the section JSON arrives percent-encoded, as part of the path.
        rel_path = rel_path.partition("?v=")[0]
        import mimetypes

        media_type, _ = mimetypes.guess_type(rel_path)
        # Default to octet-stream; the browser still treats <img>-loaded
        # PNG bytes correctly because mimetypes guesses image/png from
        # the extension, but anything new (e.g. .glb) needs an explicit
        # add or it falls back here and downloads instead of inlines.
        if media_type is None:
            media_type = "application/octet-stream"
        doc_id = doc_store.at_version(doc_id, scope=scope)
        response = _file_response(partial(doc_store.open_file, doc_id, rel_path, scope=scope), media_type, request)
        if response is None:
            raise _missing(doc_id, scope, f"file not found: {rel_path!r}")
        return response

    def _get_3d_blob(doc_id: str, key: str, scope: Scope, request: Request):
        # The hash comes from the database and the content from a file: both of one version.
        doc_id = doc_store.at_version(doc_id, scope=scope)
        try:
            meta = doc_store.get_three_d_meta(doc_id, key, scope=scope)
        except FileNotFoundError:
            meta = None
        if meta is None:
            raise _missing(doc_id, scope, f"3D asset {key!r} not found")

        # Honor If-None-Match for strong-etag short-circuit (sha256 is the etag).
        cache_headers = _cache_headers("public, max-age=31536000, immutable")
        if is_unchanged(request, meta.sha256):
            return Response(status_code=304, headers={"ETag": f'"{meta.sha256}"', **cache_headers})

        def describe(stored: StoredFile) -> tuple[Optional[str], Mapping[str, str]]:
            headers = {"X-Paradoc-Sha256": meta.sha256, "X-Paradoc-Camera-Pos": meta.camera_pos}
            if stored.size == meta.size:
                return meta.sha256, {**cache_headers, **headers}
            # In the middle of an upload the file and the database are of two versions: nobody may keep this.
            del headers["X-Paradoc-Sha256"]
            return etag_of(stored), {"Cache-Control": "no-store", **headers}

        # Opened before the answer starts: a missing file is a 404, not a 200 that breaks off.
        open_file = partial(doc_store.open_three_d, doc_id, key, scope=scope)
        try:
            return send_conditionally(open_file, request, "model/gltf-binary", describe)
        except (KeyError, FileNotFoundError, PermissionError):
            raise _missing(doc_id, scope, f"3D asset {key!r} not found")

    # ── Legacy /api/docs/... routes (always shared scope) ────────────

    _shared = Scope.shared()
    _scope_dep = scope_from_path()

    # NOTE: these delegating handlers are plain ``def`` (not ``async def``) on
    # purpose. Their bodies call the synchronous doc_store helpers, which do
    # blocking S3 I/O. FastAPI runs ``def`` route handlers in a threadpool, so
    # the S3 call no longer blocks the single event loop (which starved
    # /api/health and every concurrent request). The async ``current_user``
    # dependency still resolves on the loop before the handler runs. Only
    # handlers that genuinely ``await`` (e.g. streaming, DB) stay ``async def``.
    @app.get("/api/docs")
    def list_docs(
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        return _list_docs(_shared)

    @app.get("/api/docs/{doc_id}/manifest")
    def get_manifest(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_manifest(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/sections/{idx}")
    def get_section(doc_id: _ReadDoc, idx: int, user: User = Depends(auth_module.current_user)):
        return _get_section(doc_id, idx, _shared)

    @app.get("/api/docs/{doc_id}/plots")
    def get_all_plots(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_all_plots(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/plots-index")
    def get_plot_index(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_plot_index(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/plots/{key}/figure")
    def get_plot_figure(doc_id: _ReadDoc, key: str, user: User = Depends(auth_module.current_user)):
        return _get_plot_figure(doc_id, key, _shared)

    @app.get("/api/docs/{doc_id}/tables")
    def get_all_tables(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_all_tables(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/images")
    def get_all_images(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_all_images(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/tables/{key}")
    def get_table(doc_id: _ReadDoc, key: str, user: User = Depends(auth_module.current_user)):
        return _get_table(doc_id, key, _shared)

    @app.get("/api/docs/{doc_id}/plots/{key}")
    def get_plot(doc_id: _ReadDoc, key: str, user: User = Depends(auth_module.current_user)):
        return _get_plot(doc_id, key, _shared)

    @app.get("/api/docs/{doc_id}/presets")
    def get_presets(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _get_presets(doc_id, _shared)

    @app.get("/api/docs/{doc_id}/3d/{key}/meta")
    def get_3d_meta(doc_id: _ReadDoc, key: str, user: User = Depends(auth_module.current_user)):
        return _get_3d_meta(doc_id, key, _shared)

    @app.get("/api/docs/{doc_id}/3d/{key}/blob")
    def get_3d_blob(
        doc_id: _ReadDoc,
        key: str,
        request: Request,
        user: User = Depends(auth_module.current_user),
    ):
        return _get_3d_blob(doc_id, key, _shared, request)

    @app.get("/api/docs/{doc_id}/3d/{key}/poster")
    def get_3d_poster(doc_id: _ReadDoc, key: str, request: Request, user: User = Depends(auth_module.current_user)):
        return _get_3d_poster(doc_id, key, _shared, request)

    @app.get("/api/docs/{doc_id}/3d/{key}/fea/{filename:path}")
    def get_3d_fea_artefact(
        doc_id: _ReadDoc,
        key: str,
        filename: str,
        request: Request,
        user: User = Depends(auth_module.current_user),
    ):
        return _get_3d_fea_artefact(doc_id, key, filename, _shared, request)

    @app.get("/api/docs/{doc_id}/files/{rel_path:path}")
    def get_doc_file(
        doc_id: _ReadDoc,
        rel_path: str,
        request: Request,
        user: User = Depends(auth_module.current_user),
    ):
        return _get_file(doc_id, rel_path, _shared, request)

    @app.get("/api/docs/{doc_id}/manifest/files")
    def list_doc_files(doc_id: _ReadDoc, user: User = Depends(auth_module.current_user)):
        return _list_bundle_files(doc_id, _shared)

    # ── Scope-aware /api/scopes/{scope}/docs/... routes ──────────────

    # Same rationale as the legacy block above: ``def`` (threadpool) for the
    # sync-helper handlers, ``async def`` only where the body awaits.
    @app.get("/api/scopes/{scope}/docs")
    def s_list_docs(scope_obj: Scope = Depends(_scope_dep)) -> dict[str, Any]:
        return _list_docs(scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/manifest")
    def s_get_manifest(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_manifest(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/sections/{idx}")
    def s_get_section(doc_id: _ReadDoc, idx: int, scope_obj: Scope = Depends(_scope_dep)):
        return _get_section(doc_id, idx, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/plots")
    def s_get_all_plots(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_all_plots(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/plots-index")
    def s_get_plot_index(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_plot_index(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/plots/{key}/figure")
    def s_get_plot_figure(doc_id: _ReadDoc, key: str, scope_obj: Scope = Depends(_scope_dep)):
        return _get_plot_figure(doc_id, key, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/tables")
    def s_get_all_tables(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_all_tables(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/images")
    def s_get_all_images(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_all_images(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/tables/{key}")
    def s_get_table(doc_id: _ReadDoc, key: str, scope_obj: Scope = Depends(_scope_dep)):
        return _get_table(doc_id, key, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/plots/{key}")
    def s_get_plot(doc_id: _ReadDoc, key: str, scope_obj: Scope = Depends(_scope_dep)):
        return _get_plot(doc_id, key, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/presets")
    def s_get_presets(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _get_presets(doc_id, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/3d/{key}/meta")
    def s_get_3d_meta(doc_id: _ReadDoc, key: str, scope_obj: Scope = Depends(_scope_dep)):
        return _get_3d_meta(doc_id, key, scope_obj)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/3d/{key}/blob")
    def s_get_3d_blob(
        doc_id: _ReadDoc,
        key: str,
        request: Request,
        scope_obj: Scope = Depends(_scope_dep),
    ):
        return _get_3d_blob(doc_id, key, scope_obj, request)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/3d/{key}/poster")
    def s_get_3d_poster(doc_id: _ReadDoc, key: str, request: Request, scope_obj: Scope = Depends(_scope_dep)):
        return _get_3d_poster(doc_id, key, scope_obj, request)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/3d/{key}/fea/{filename:path}")
    def s_get_3d_fea_artefact(
        doc_id: _ReadDoc,
        key: str,
        filename: str,
        request: Request,
        scope_obj: Scope = Depends(_scope_dep),
    ):
        return _get_3d_fea_artefact(doc_id, key, filename, scope_obj, request)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/files/{rel_path:path}")
    def s_get_doc_file(
        doc_id: _ReadDoc,
        rel_path: str,
        request: Request,
        scope_obj: Scope = Depends(_scope_dep),
    ):
        return _get_file(doc_id, rel_path, scope_obj, request)

    @app.get("/api/scopes/{scope}/docs/{doc_id}/manifest/files")
    def s_list_doc_files(doc_id: _ReadDoc, scope_obj: Scope = Depends(_scope_dep)):
        return _list_bundle_files(doc_id, scope_obj)

    # ── Bundle upload (paradoc publish CLI) ───────────────────────────
    #
    # One PUT per bundle file. The CLI walks the compiled bundle and
    # pushes each file under its bundle-relative path. The scope dep
    # gates access: shared = anyone with a valid bearer, user:me = the
    # token owner, project:<id> = a project member. Overwriting a shared
    # doc can't be undone, so there a non-admin can only add a new one,
    # and repeat or change that upload for an hour after it began, unless
    # an admin has written to the doc since.
    #
    # Such a file is live at once. With `?upload=<id>` it goes into a version
    # that nobody reads yet, under an id the client makes, and the POST below
    # makes that version live when all its files are there. Both need the same
    # right, which is looked at again when the version goes live.

    def _upload_refused(doc_id: str, exc: DocExistsError) -> HTTPException:
        if isinstance(exc, DamagedClaimError):
            detail = (
                f"the record of who is uploading shared document {doc_id!r} is damaged, probably by an "
                "interrupted upload. An admin can repair this by deleting the document or uploading it. "
                "Ask an admin, or use another document id."
            )
        else:
            detail = (
                f"shared document {doc_id!r} already exists. Only its uploader can change it, within an "
                "hour of starting the upload and until an admin changes it; after that only admins can. "
                "Use another document id, or ask an admin."
            )
        return HTTPException(status_code=403, detail=detail)

    @app.put("/api/scopes/{scope}/docs/{doc_id}/bundle/{rel_path:path}")
    async def s_put_doc_bundle_file(
        doc_id: str,
        rel_path: str,
        request: Request,
        upload: Optional[str] = None,
        scope_obj: Scope = Depends(_scope_dep),
        user: User = Depends(auth_module.current_user),
    ):
        shared = scope_obj.kind == "shared"
        own_only = shared and not user.is_admin
        if upload is not None:
            if not doc_store.keeps_versions:
                raise HTTPException(status_code=501, detail="this docstore does not support versions")
            doc_id = DocAtVersion(doc_id, _version_id(upload))

        limit = max_file_mb * MB
        too_large = (
            f"{rel_path!r} is too large: a file may have at most {max_file_mb} MB on this server. "
            "Make the file smaller and publish again."
        )
        if is_manifest_path(rel_path) and limit > MAX_MANIFEST_SIZE:
            limit = MAX_MANIFEST_SIZE
            too_large = (
                f"{rel_path!r} is too large: the manifest of a document may have at most {MAX_MANIFEST_SIZE // MB} MB, "
                "as the server reads it whole each time it lists the documents."
            )

        body = Body(request)
        try:
            if own_only:
                claim = await run_in_threadpool(doc_store.check_upload, doc_id, rel_path, user.id, scope=scope_obj)
            if upload is not None:
                await run_in_threadpool(doc_store.check_upload_version, doc_id, scope=scope_obj)
            stage = partial(doc_store.stage_file, doc_id, rel_path, scope=scope_obj)
            async with uploads.receive(body, limit, stage) as data:
                # Storing blocks, for as long as the storage takes, so it runs in a worker thread.
                if own_only:
                    await run_in_threadpool(
                        doc_store.put_own_file, doc_id, rel_path, data, user.id, scope=scope_obj, claim=claim
                    )
                elif shared and upload is None:
                    await run_in_threadpool(doc_store.put_file_ending_claim, doc_id, rel_path, data, scope=scope_obj)
                else:
                    await run_in_threadpool(doc_store.put_bundle_file, doc_id, rel_path, data, scope=scope_obj)
            return {"status": "ok", "size": body.received, **({} if upload is None else {"upload": upload})}
        except ClientDisconnect:
            # Nobody gets this answer.
            raise HTTPException(status_code=400, detail="the upload broke off")
        except StalledError:
            raise stalled()
        except DocExistsError as exc:
            refusal = _upload_refused(doc_id, exc)
        except PublishError as exc:
            refusal = HTTPException(status_code=409, detail=str(exc))
        except PermissionError as exc:
            refusal = HTTPException(status_code=400, detail=str(exc))
        except BodyTooLargeError:
            refusal = HTTPException(status_code=413, detail=too_large)
        except StorageFullError:
            refusal = HTTPException(status_code=507, detail=f"the server has no space left for {rel_path!r}")
        except FileBusyError as exc:
            refusal = HTTPException(status_code=503, detail=f"{exc}; publish again in a moment")
        except UploadEndedError as exc:
            refusal = HTTPException(status_code=503, detail=str(exc))
        except NotImplementedError:
            refusal = HTTPException(status_code=501, detail="this docstore does not support uploads")
        await body.drop()
        raise refusal

    async def _announced(request: Request) -> tuple[str, dict[str, int]]:
        """The upload id and the size of each of its files by path, from the JSON of a publish request."""
        too_large = f"the list of files is too large: at most {MAX_FILE_LIST_SIZE // MB} MB"
        try:
            body = json.loads(await read_body(request, MAX_FILE_LIST_SIZE, too_large))
            upload, files = body["upload"], body["files"]
            valid = "manifest.json" in files and all(type(size) is int for size in files.values())
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            valid = False
        if not valid:
            raise HTTPException(
                status_code=400,
                detail='expected {"upload": <id>, "files": {<path>: <size>, ...}} with a manifest.json among the files',
            )
        return _version_id(upload), files

    @app.post("/api/scopes/{scope}/docs/{doc_id}/publish")
    def s_publish_doc(
        doc_id: str,
        scope_obj: Scope = Depends(_scope_dep),
        user: User = Depends(auth_module.current_user),
        announced: tuple = Depends(_announced),
    ) -> dict[str, Any]:
        upload, files = announced
        owner = user.id if scope_obj.kind == "shared" and not user.is_admin else None
        try:
            doc_store.publish_version(doc_id, upload, files, scope=scope_obj, owner=owner)
        except DocExistsError as exc:
            raise _upload_refused(doc_id, exc)
        except PublishError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileBusyError as exc:
            raise HTTPException(status_code=503, detail=f"{exc}; publish again in a moment")
        except NotImplementedError:
            raise HTTPException(status_code=501, detail="this docstore does not support versions")
        return {"status": "published", "version": upload, "files": len(files)}

    @app.delete("/api/scopes/{scope}/docs/{doc_id}")
    def s_delete_doc(
        doc_id: str,
        scope_obj: Scope = Depends(_scope_dep),
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        # Scope access is the same as for uploads (owner for user:me, members for a project).
        # Any signed-in user can add a shared doc, but deleting one is irreversible, so that is
        # reserved for admins, its uploader's hour or not.
        if scope_obj.kind == "shared" and not user.is_admin:
            raise HTTPException(status_code=403, detail="only admins can delete shared documents")
        try:
            removed = doc_store.delete_doc(doc_id, scope=scope_obj)
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except NotImplementedError:
            raise HTTPException(status_code=501, detail="this docstore does not support deletes")
        except FileBusyError as exc:
            raise HTTPException(status_code=503, detail=f"{exc}; try again in a moment")
        if removed == 0:
            raise HTTPException(status_code=404, detail=f"document not found: {doc_id!r}")
        return {"status": "deleted", "doc_id": doc_id, "files": removed}

    # ── Landing aggregator ───────────────────────────────────────────
    #
    # One round-trip backing the landing-page UI. Bundles the
    # shared / personal / per-project doc lists so the SPA doesn't
    # have to fan out N requests to draw the first screen. Each entry
    # is intentionally minimal (`id` + `scope`) — the SPA still calls
    # /api/docs/{id}/manifest for full metadata when the user opens
    # one. `recent` stays empty until we surface per-doc updated_at;
    # the frontend hides the section when it's empty.

    def _doc_entry(doc_id: str, bm: Optional[BundleManifest], scope_label: str, scope_ref: str) -> dict[str, Any]:
        """Build a landing-card entry — id + scope + provenance.

        ``scope_label`` is the coarse card chip (shared/personal/project);
        ``scope_ref`` is the URL-form scope (``shared``, ``user:me``,
        ``project:<slug>``) the SPA routes the doc's REST calls through
        (``/api/scopes/{scope_ref}/docs/{id}/...``) — non-shared docs are
        unreachable via the unscoped ``/api/docs/{id}/...`` routes.

        ``bm`` is the doc's bundle manifest, so the SPA can show
        published_at + git info on the card. Missing manifest (pre-v2
        bundle, S3 fetch failed, etc.) gracefully degrades to id-only.
        """
        entry: dict[str, Any] = {"id": doc_id, "scope": scope_label, "scope_ref": scope_ref}
        if bm is not None:
            entry["published_at"] = bm.published_at or bm.created_at
            entry["paradoc_version"] = bm.paradoc_version
            if bm.git is not None:
                entry["git"] = {
                    "short_commit": bm.git.short_commit,
                    "branch": bm.git.branch,
                    "is_dirty": bm.git.is_dirty,
                    "remote_url": bm.git.remote_url,
                }
        return entry

    def _build_scope_docs(scope: Scope, label: str, scope_ref: str, with_sizes: bool = False) -> list[dict[str, Any]]:
        # A listing + a manifest per doc (+ a bundle listing per doc with sizes) --
        # all synchronous S3. Called via run_in_threadpool from the async handlers so this fan-out
        # of blocking calls never sits on the event loop; the per-doc reads run a few at a time.
        def entry(doc: tuple[str, Optional[BundleManifest]]) -> dict[str, Any]:
            doc_id, manifest = doc
            e = _doc_entry(doc_id, manifest, label, scope_ref)
            if with_sizes:
                try:
                    files = doc_store.list_bundle_files(doc_id, scope=scope)
                except Exception:
                    files = []
                if files:
                    e["size"] = sum(f.size for f in files)
                    e["file_count"] = len(files)
            return e

        docs = doc_store.list_manifests(scope)
        return few_at_a_time(entry, docs) if with_sizes else [entry(d) for d in docs]

    def _has_personal_scope(user: User) -> bool:
        # Synthetic local-dev users keep the zero UUID; their bundles
        # never live under users/<id>/, so skip the listing.
        return bool(user.id) and not user.id.startswith("00000000")

    async def _accessible_scopes(request: Request, user: User) -> list[dict[str, Any]]:
        """Every scope ``user`` may read, in display order: personal, shared, then projects.

        Each item: ``kind`` (personal/shared/project), ``ref`` (URL-form scope), ``name``,
        ``scope`` (the docstore Scope) and ``slug`` for projects. Project scopes come only from the
        user's memberships, so nobody sees another user's personal docs or a project they are not in.
        """
        out: list[dict[str, Any]] = []
        if _has_personal_scope(user):
            out.append({"kind": "personal", "ref": "user:me", "name": "Personal", "scope": Scope.user(user.id)})
        out.append({"kind": "shared", "ref": "shared", "name": "Shared", "scope": Scope.shared()})
        pool = getattr(request.app.state, "db_pool", None)
        if pool is not None and _has_personal_scope(user):
            from . import db as _db

            for p in await _db.list_user_projects(pool, user.id):
                out.append(
                    {
                        "kind": "project",
                        "ref": f"project:{p.slug}",
                        "name": p.name,
                        "slug": p.slug,
                        "scope": Scope.project(p.id),
                    }
                )
        return out

    async def _scope_docs(sc: dict[str, Any], with_sizes: bool = False) -> list[dict[str, Any]]:
        try:
            return await run_in_threadpool(_build_scope_docs, sc["scope"], sc["kind"], sc["ref"], with_sizes)
        except Exception:
            if sc["kind"] == "shared":
                raise
            return []

    @app.get("/api/landing")
    async def get_landing(
        request: Request,
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        shared: list[dict[str, Any]] = []
        personal: list[dict[str, Any]] = []
        projects_out: list[dict[str, Any]] = []
        for sc in await _accessible_scopes(request, user):
            docs = await _scope_docs(sc)
            if sc["kind"] == "shared":
                shared = docs
            elif sc["kind"] == "personal":
                personal = docs
            else:
                projects_out.append({"slug": sc["slug"], "name": sc["name"], "docs": docs})

        # Recent strip = all accessible docs sorted by published_at desc,
        # capped. We dedupe by (scope, id) so the same doc doesn't appear
        # twice if it's pushed to both shared + a project.
        all_entries = shared + personal + [d for g in projects_out for d in g["docs"]]
        with_ts = [e for e in all_entries if e.get("published_at")]
        with_ts.sort(key=lambda e: e["published_at"], reverse=True)
        recent = with_ts[:8]

        return {
            "recent": recent,
            "personal": personal,
            "shared": shared,
            "projects": projects_out,
        }

    # ── Library listing ──────────────────────────────────────────────
    #
    # Flat list of every doc the user can read, across scopes, for the SPA's
    # landing search and Library view. Same access rules as /api/landing
    # (personal = the caller's own scope, projects = the caller's
    # memberships, shared = everyone). `can_delete` per scope mirrors the
    # DELETE route's rule so the UI only offers what the server allows.
    # `?sizes=1` adds each bundle's total size + file count -- one bundle
    # listing per doc, so the landing page leaves it off.

    @app.get("/api/library")
    async def get_library(
        request: Request,
        sizes: bool = False,
        user: User = Depends(auth_module.current_user),
    ) -> dict[str, Any]:
        scopes_out: list[dict[str, Any]] = []
        docs_out: list[dict[str, Any]] = []
        for sc in await _accessible_scopes(request, user):
            can_delete = user.is_admin if sc["kind"] == "shared" else True
            scopes_out.append({"ref": sc["ref"], "kind": sc["kind"], "name": sc["name"], "can_delete": can_delete})
            for d in await _scope_docs(sc, with_sizes=sizes):
                d["scope_name"] = sc["name"]
                docs_out.append(d)
        return {"is_admin": user.is_admin, "scopes": scopes_out, "docs": docs_out}

    # ── Admin API ────────────────────────────────────────────────────
    #
    # Project CRUD + member management + shelf_base_url config. All
    # routes are admin-gated via require_admin (composes with
    # current_user). Without a DB pool every endpoint 503s — there's
    # no in-memory fallback for project membership by design.

    admin = APIRouter(
        prefix="/api/admin",
        dependencies=[Depends(auth_module.require_admin)],
    )

    def _require_pool(request: Request):
        pool = getattr(request.app.state, "db_pool", None)
        if pool is None:
            raise HTTPException(
                status_code=503,
                detail="admin endpoints require a Postgres-backed deployment " "(set PARADOC_DATABASE_URL)",
            )
        return pool

    def _validate_uuid(value: str, what: str = "id") -> str:
        import uuid as _uuid

        try:
            return str(_uuid.UUID(value))
        except (ValueError, AttributeError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid {what}") from exc

    from . import db as db_module

    @admin.get("/users")
    async def admin_users_list(request: Request) -> JSONResponse:
        """Known users. Powers the admin UI's add-member picker."""
        pool = _require_pool(request)
        return JSONResponse({"users": await db_module.list_users(pool)})

    @admin.get("/projects")
    async def admin_projects_list(request: Request) -> JSONResponse:
        pool = _require_pool(request)
        return JSONResponse({"projects": await db_module.list_all_projects(pool)})

    @admin.post("/projects")
    async def admin_projects_create(
        request: Request,
        user: User = Depends(auth_module.current_user),
    ) -> JSONResponse:
        pool = _require_pool(request)
        body = await _read_json(request)
        slug = (body.get("slug") or "").strip()
        name = (body.get("name") or "").strip()
        if not slug or not name:
            raise HTTPException(status_code=400, detail="slug and name required")
        import re

        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", slug):
            raise HTTPException(
                status_code=400,
                detail="slug must be lowercase alnum/hyphens (max 63)",
            )
        try:
            project = await db_module.create_project(pool, slug, name)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Auto-add the creator as owner so the new project is immediately
        # navigable from their session; otherwise it's orphaned until an
        # admin adds someone manually.
        await db_module.add_project_member(pool, project["id"], user.id, role="owner")
        project["member_count"] = 1
        return JSONResponse(project, status_code=201)

    @admin.patch("/projects/{project_id}")
    async def admin_projects_update(
        project_id: str,
        request: Request,
    ) -> JSONResponse:
        """Partial update of name and/or shelf_base_url.

        Body keys:
          * ``name`` — new display name.
          * ``shelf_base_url`` — paste-only string (no shelf reachability
            check). Pass ``null`` to clear.
        """
        pool = _require_pool(request)
        pid = _validate_uuid(project_id, "project_id")
        body = await _read_json(request)
        name = body.get("name")
        if name is not None:
            name = str(name).strip()
            if not name:
                raise HTTPException(status_code=400, detail="name cannot be empty")
        clear = "shelf_base_url" in body and body["shelf_base_url"] is None
        shelf_url = None
        if not clear and "shelf_base_url" in body:
            shelf_url = str(body["shelf_base_url"]).strip()
            if not shelf_url:
                clear = True
                shelf_url = None
        updated = await db_module.update_project(
            pool,
            pid,
            name=name,
            shelf_base_url=shelf_url,
            clear_shelf_base_url=clear,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="project not found")
        return JSONResponse(updated)

    @admin.delete("/projects/{project_id}")
    async def admin_projects_archive(
        project_id: str,
        request: Request,
    ) -> Response:
        pool = _require_pool(request)
        pid = _validate_uuid(project_id, "project_id")
        ok = await db_module.archive_project(pool, pid)
        if not ok:
            raise HTTPException(status_code=404, detail="project not found")
        return Response(status_code=204)

    @admin.get("/projects/{project_id}/members")
    async def admin_project_members_list(
        project_id: str,
        request: Request,
    ) -> JSONResponse:
        pool = _require_pool(request)
        pid = _validate_uuid(project_id, "project_id")
        if not await db_module.project_exists(pool, pid):
            raise HTTPException(status_code=404, detail="project not found")
        return JSONResponse({"members": await db_module.list_project_members(pool, pid)})

    @admin.post("/projects/{project_id}/members")
    async def admin_project_members_add(
        project_id: str,
        request: Request,
    ) -> JSONResponse:
        """Add a member by ``user_id`` (UUID).

        The user must already exist (have authenticated at least once);
        paradoc isn't an invite system. The admin UI's user picker pulls
        from ``GET /api/admin/users``.
        """
        pool = _require_pool(request)
        pid = _validate_uuid(project_id, "project_id")
        body = await _read_json(request)
        user_id = (body.get("user_id") or "").strip()
        role = (body.get("role") or "member").strip() or "member"
        if not user_id:
            raise HTTPException(status_code=400, detail="user_id required")
        uid = _validate_uuid(user_id, "user_id")
        if not await db_module.project_exists(pool, pid):
            raise HTTPException(status_code=404, detail="project not found")
        if not await db_module.user_exists(pool, uid):
            raise HTTPException(status_code=404, detail="user not found")
        added = await db_module.add_project_member(pool, pid, uid, role)
        return JSONResponse(
            {"user_id": uid, "role": role, "added": added},
            status_code=201 if added else 200,
        )

    @admin.delete("/projects/{project_id}/members/{user_id}")
    async def admin_project_members_remove(
        project_id: str,
        user_id: str,
        request: Request,
    ) -> Response:
        pool = _require_pool(request)
        pid = _validate_uuid(project_id, "project_id")
        uid = _validate_uuid(user_id, "user_id")
        ok = await db_module.remove_project_member(pool, pid, uid)
        if not ok:
            raise HTTPException(status_code=404, detail="not a member")
        return Response(status_code=204)

    app.include_router(admin)

    # SPA-fallback + static mount. Routes registered above (every
    # /api/*, /config.js) keep precedence over this mount. The fallback
    # is needed because the SPA uses react-router-dom client-side
    # routing: a direct GET to /admin (or any other client-side route)
    # must return index.html so the SPA can boot and resolve the route
    # itself. Without the fallback, StaticFiles would 404 because no
    # /admin file exists on disk.
    if static_dir is not None and static_dir.is_dir():

        _index_path = (static_dir / "index.html").resolve()
        _static_dir = Path(static_dir).resolve()

        # The policy of a page has the hashes of its scripts, so the page is read whole for it: once a version, as
        # the reader's page is large.
        _policies: dict[Path, tuple[str, str]] = {}
        _policy_lock = threading.Lock()

        def _send_page(path: Path):
            stored = OpenFile.on_disk(path.open("rb"))
            try:
                with _policy_lock:
                    tag, policy = _policies.get(path, ("", ""))
                    if tag != stored.tag:
                        policy = page_policy(stored.read_all())
                        _policies[path] = (stored.tag, policy)
                        stored = OpenFile.on_disk(path.open("rb"))
                        if stored.tag != _policies[path][0]:
                            raise HTTPException(status_code=503, detail="the page is being replaced; try again")
            except BaseException:
                stored.close()
                raise
            return send_file(stored, "text/html; charset=utf-8", {"Content-Security-Policy": policy})

        @app.get("/{full_path:path}")
        def spa_fallback(full_path: str):
            # Try the literal file first (e.g. assets/foo.js); fall back
            # to index.html for any unknown path so client-side routes
            # resolve. The API routes above the mount win their paths
            # via FastAPI's route-resolution order.
            candidate = (static_dir / full_path).resolve()
            if candidate.is_relative_to(_static_dir) and candidate.is_file():
                media_type = _guess_media_type(candidate.name)
                if media_type == "text/html":
                    return _send_page(candidate)
                return send_file(OpenFile.on_disk(candidate.open("rb")), media_type)
            if _index_path.is_file():
                return _send_page(_index_path)
            raise HTTPException(status_code=404, detail="not found")

        # The catch-all above handles `/` too via empty `full_path`, so
        # the StaticFiles mount would shadow it. Skip the mount; rely on
        # the catch-all entirely.

    return app


def _guess_media_type(name: str) -> str:
    """Cheap content-type sniffer for the SPA fallback. Covers the
    Vite-emitted file types; everything else falls through to
    application/octet-stream."""
    import mimetypes

    guess, _ = mimetypes.guess_type(name)
    return guess or "application/octet-stream"
