"""`paradoc publish` — compile a doc, PUT every bundle file to a running
paradoc-serve, and make them live with one request at the end.

Mirrors the ergonomics of `ada-build run` + `ada-build upload`: one
command, one HTTPS round-trip per file, bearer-token auth via
``PARADOC_VIEWER_URL`` + ``PARADOC_VIEWER_TOKEN`` env vars. A server that
has no versions of a document gets the files one by one, each live at once.

Token shape is the same opaque ``paradoc_<base64url>`` string the
``POST /api/me/tokens`` route hands out; the server's verifier looks
it up in ``api_tokens`` and resolves to the issuing user.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import typer

MB = 1024 * 1024

# The limit of servers that don't tell theirs.
MAX_FILE_SIZE_UNTOLD = 8 * MB
# How long the server may take no data, or give no answer: an upload waits there while others are under way.
TIMEOUT_S = 600
# How long it may take to tell its limit.
INFO_TIMEOUT_S = 60
# Files sent at once; the server takes as many.
UPLOADS_AT_ONCE = 8

app = typer.Typer(add_completion=False, help="Compile and publish a paradoc bundle.")


def _env_required(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        sys.stderr.write(f"missing env var: {name}\n")
        raise typer.Exit(2)
    return val


def _fail(message: str) -> typer.Exit:
    sys.stderr.write(f"{message}\n")
    return typer.Exit(1)


def _server_info(base: str) -> dict[str, Any]:
    """What the server tells of itself; nothing for one that doesn't."""
    try:
        with urllib.request.urlopen(f"{base}/api/info", timeout=INFO_TIMEOUT_S) as res:
            answer = res.read()
    except urllib.error.HTTPError:
        return {}
    except (OSError, ValueError, http.client.HTTPException) as exc:  # the last two: no usable address
        raise _fail(f"the server at {base} can't be reached: {getattr(exc, 'reason', exc)}")
    try:
        info = json.loads(answer)
    except ValueError:
        return {}
    return info if isinstance(info, dict) else {}


def _max_file_size(info: dict[str, Any]) -> int:
    """The largest file that the server takes, in bytes."""
    limit = info.get("max_upload_bytes")
    return limit if isinstance(limit, int) else MAX_FILE_SIZE_UNTOLD


def _check_sizes(files: dict[str, Path], limit: int) -> None:
    """End the command when a file is over the limit, naming every such file."""
    sizes = {rel: path.stat().st_size for rel, path in files.items()}
    too_large = [f"  {rel}: {size / MB:.1f} MB" for rel, size in sizes.items() if size > limit]
    if too_large:
        raise _fail(
            f"nothing was sent: the server takes files of at most {limit / MB:g} MB, and these are larger:\n"
            + "\n".join(too_large)
        )


def _detail(exc: urllib.error.HTTPError) -> str:
    """The server's own words in an error answer; empty for an answer that is not the server's."""
    try:
        return str(json.loads(exc.read())["detail"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _put(url: str, token: str, path: Path, rel: str) -> bytes:
    """PUT the file with the bearer token attached, read from disk while it is sent; returns the answer.

    Uses stdlib urllib so the CLI doesn't pull a runtime requests/httpx
    dependency just for publishing. On 4xx/5xx the server's message is
    printed and the command ends with exit code 1.
    """
    with path.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        req = urllib.request.Request(
            url,
            data=fh,
            method="PUT",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S) as res:
                return res.read()
        except urllib.error.HTTPError as exc:
            message = _detail(exc)
            if not message:
                message = exc.reason
                if exc.code == 413:
                    message += (
                        f". This is not the server's own limit: a proxy in front of it refuses {size / MB:.1f} MB"
                    )
            raise _fail(f"upload of {rel} failed: HTTP {exc.code}: {message}")
        except OSError as exc:
            raise _fail(
                f"upload of {rel} ({size / MB:.1f} MB) failed: {getattr(exc, 'reason', exc)}. "
                "A proxy in front of the server may have a lower limit for the size or time of an upload."
            )


def _put_as_version(doc_url: str, token: str, files: dict[str, Path], urls: dict[str, str]) -> None:
    """Upload the files where nobody reads them yet, then make them live together with one request."""
    upload = uuid.uuid4().hex
    first, *others = files
    answer = _put(f"{urls[first]}?upload={upload}", token, files[first], first)
    typer.echo(f"  PUT {first}")
    try:
        taken = json.loads(answer).get("upload") == upload
    except (ValueError, AttributeError):
        taken = False
    if not taken:
        # A server ignores what it doesn't know, and stores the file as a live one.
        raise _fail(f"the server took {first} but no upload id: another, older server answers at this address too")

    pool = ThreadPoolExecutor(UPLOADS_AT_ONCE)
    try:
        sent = {pool.submit(_put, f"{urls[rel]}?upload={upload}", token, files[rel], rel): rel for rel in others}
        for done in as_completed(sent):
            done.result()
            typer.echo(f"  PUT {sent[done]}")
    except BaseException:
        sys.stderr.write("not published: what was live before is unchanged\n")
        raise
    finally:
        pool.shutdown(cancel_futures=True)

    sizes = {rel: path.stat().st_size for rel, path in files.items()}
    req = urllib.request.Request(
        f"{doc_url}/publish",
        data=json.dumps({"upload": upload, "files": sizes}).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S):
            pass
    except urllib.error.HTTPError as exc:
        raise _fail(f"not published: HTTP {exc.code}: {_detail(exc) or exc.reason}")
    except (OSError, http.client.HTTPException) as exc:
        raise _fail(
            f"the files are uploaded, but the server gave no answer to making them live: {getattr(exc, 'reason', exc)}. "
            "Look at the document, or publish again."
        )


@app.command()
def publish(
    source_dir: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Doc source directory passed to OneDoc().compile().",
    ),
    doc_id: str = typer.Option(
        None,
        "--doc-id",
        help="Doc id to publish under. Defaults to the source dir name.",
    ),
    scope: str = typer.Option(
        "user:me",
        "--scope",
        help="Target scope: 'user:me' (default), 'shared', or 'project:<slug>'.",
    ),
    work_dir: Path = typer.Option(
        Path("temp"),
        "--work-dir",
        help="Local compile scratch dir.",
    ),
) -> None:
    """Compile ``source_dir`` and upload the resulting bundle.

    Required env: ``PARADOC_VIEWER_URL`` (e.g. ``https://paradoc.example.com``)
    and ``PARADOC_VIEWER_TOKEN`` (a token from ``POST /api/me/tokens``).
    """
    base = _env_required("PARADOC_VIEWER_URL").rstrip("/")
    token = _env_required("PARADOC_VIEWER_TOKEN")
    if not token.startswith("paradoc_"):
        sys.stderr.write(
            "PARADOC_VIEWER_TOKEN should start with 'paradoc_' — "
            "use a token from POST /api/me/tokens, not the OIDC bearer.\n"
        )
        raise typer.Exit(2)
    # Asked before the build, which can take long: a wrong address shows at once.
    info = _server_info(base)

    # Local import keeps `paradoc publish --help` snappy and avoids
    # pulling pandoc/pypandoc into the CLI module-load path.
    from paradoc import OneDoc

    resolved_doc_id = doc_id or source_dir.name
    typer.echo(f"compiling {source_dir} -> doc_id={resolved_doc_id}")
    one = OneDoc(str(source_dir), work_dir=str(work_dir))
    from paradoc.exceptions import BuildFailed

    try:
        one.compile(resolved_doc_id, auto_open=False)
    except BuildFailed as exc:
        typer.secho(f"not published: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    # OneDoc writes the bundle to build_dir; we pick that up and walk
    # every file. The export_static layout already mirrors what
    # paradoc-serve expects under each scope/<doc_id>/.
    bundle_root = Path(one.build_dir)
    if not (bundle_root / "manifest.json").is_file():
        sys.stderr.write(f"compiled bundle missing manifest.json at {bundle_root}\n")
        raise typer.Exit(2)

    scope_segment = urllib.parse.quote(scope, safe=":")
    # manifest.json first: every bundle has one, so an upload the server refuses because the
    # document exists is refused before any other file is stored.
    paths = sorted(bundle_root.rglob("*"), key=lambda p: (p != bundle_root / "manifest.json", p))
    files = {fp.relative_to(bundle_root).as_posix(): fp for fp in paths if fp.is_file()}
    _check_sizes(files, _max_file_size(info))
    doc_url = f"{base}/api/scopes/{scope_segment}/docs/{urllib.parse.quote(resolved_doc_id)}"
    urls = {rel: f"{doc_url}/bundle/{urllib.parse.quote(rel)}" for rel in files}
    if info.get("publishes_versions") is True:
        _put_as_version(doc_url, token, files, urls)
    else:
        typer.echo("this server is older and makes each file live as it arrives")
        for rel, fp in files.items():
            _put(urls[rel], token, fp, rel)
            typer.echo(f"  PUT {rel}")
    typer.echo(f"published {len(files)} file(s) to {scope}/{resolved_doc_id}")


if __name__ == "__main__":
    app()
