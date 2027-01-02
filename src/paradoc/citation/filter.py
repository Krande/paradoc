#!/usr/bin/env python3
"""Pandoc JSON-AST filter that wraps citations in ``<a href>`` links to shelf.

Invoked by pandoc as ``--filter`` with the contract: read JSON AST from
stdin, write transformed JSON AST to stdout. We walk every ``Cite`` node
and, for citations whose key matches an entry in the configured
bibliography, replace the node with ``Link`` AST nodes whose href points
at the shelf attachment URL.

Configuration contract
~~~~~~~~~~~~~~~~~~~~~~

Exporters pass configuration through pandoc metadata (``-M``):

* ``paradoc-bibliography`` — path to a YAML file with a top-level
  ``references:`` list of CSL-style entries (``id``, ``title``, ``URL``).
* ``paradoc-shelf-base-url`` — value to substitute for the literal
  ``{shelf_base_url}`` placeholder in each entry's ``URL``.

Both metadata keys are stripped from ``ast["meta"]`` before emitting the
transformed AST. For standalone CLI ``--filter`` usage, when a metadata key
is absent from ``ast["meta"]`` the filter falls back to the corresponding
environment variable (``PARADOC_BIBLIOGRAPHY``, ``PARADOC_SHELF_BASE_URL``).

If no bibliography path is configured or the file does not exist, the filter
is a no-op (every ``Cite`` passes through unchanged). When the file exists
but is malformed or unreadable, or when a cited entry requires
``{shelf_base_url}`` without a base URL configured, the filter writes a
diagnostic to stderr and exits non-zero (code 2).

Locator parsing
~~~~~~~~~~~~~~~

Pandoc's citation suffix carries the locator (``p. 42``, ``sec. 3.2``,
``eq. (2.5)``, ``table 3.1``) as inline AST nodes. We flatten the
suffix to a plain string and parse with a small regex:

  * page (``p.`` / ``pp.``)            → ``?page=N``
  * everything else (sec/table/eq/fig) → ``?find=<urlencoded>``

Self-contained on purpose: pandoc runs it as a separate process, so it
imports only from the standard library (plus lazy ``yaml``).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from typing import Any, Optional
from urllib.parse import quote

BIBLIOGRAPHY_META_KEY = "paradoc-bibliography"
SHELF_BASE_URL_META_KEY = "paradoc-shelf-base-url"

_PAGE_RE = re.compile(r"^pp?\.\s*([0-9][0-9\-, ]*)$", re.IGNORECASE)


class CitationFilterError(Exception):
    """Raised when citation configuration or bibliography data is invalid."""


def _load_bibliography(path: Optional[str]) -> dict[str, dict[str, Any]]:
    """Load a YAML bibliography into a dict keyed by ``id``.

    Returns ``{}`` when ``path`` is empty/None, does not exist, or is a valid
    empty YAML mapping / empty ``references`` list. Raises
    :class:`CitationFilterError` when the file exists but cannot be read,
    ``pyyaml`` is unavailable, or the YAML structure is malformed.
    """
    if not path:
        return {}
    p = pathlib.Path(path)
    try:
        exists = p.exists()
    except OSError as exc:
        raise CitationFilterError(f"bibliography {path}: could not access file: {exc}") from exc
    if not exists:
        return {}
    try:
        import yaml  # type: ignore
    except ImportError as exc:
        raise CitationFilterError(
            f"bibliography {path}: pyyaml is required to load bibliography files; install PyYAML"
        ) from exc
    try:
        raw_text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CitationFilterError(f"bibliography {path}: could not read file: {exc}") from exc
    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise CitationFilterError(f"bibliography {path}: invalid YAML syntax: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise CitationFilterError(f"bibliography {path}: expected top-level YAML mapping, got {type(data).__name__}")
    entries = data.get("references")
    if entries is None:
        return {}
    if not isinstance(entries, list):
        raise CitationFilterError(f"bibliography {path}: 'references' must be a list, got {type(entries).__name__}")
    out: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise CitationFilterError(
                f"bibliography {path}: references[{idx}] must be a mapping, got {type(entry).__name__}"
            )
        eid = entry.get("id")
        if isinstance(eid, str) and eid:
            out[eid] = entry
    return out


def _inline_to_text(inlines: list[dict[str, Any]]) -> str:
    """Flatten a list of inline AST nodes to plain text."""
    parts: list[str] = []
    for node in inlines:
        t = node.get("t")
        if t == "Str":
            parts.append(node.get("c", ""))
        elif t == "Space" or t == "SoftBreak":
            parts.append(" ")
        elif t == "LineBreak":
            parts.append("\n")
        elif t in ("Emph", "Strong", "Strikeout", "Subscript", "Superscript", "SmallCaps", "Span", "Quoted"):
            child = node.get("c")
            inner = (
                child[1] if (t == "Span" or t == "Quoted") and isinstance(child, list) and len(child) >= 2 else child
            )
            if isinstance(inner, list):
                parts.append(_inline_to_text(inner))
        elif t == "Code":
            c = node.get("c")
            if isinstance(c, list) and len(c) >= 2:
                parts.append(str(c[1]))
    return "".join(parts).strip()


def _meta_to_str(value: Any) -> str:
    """Extract a string value from a pandoc MetaValue (MetaString, MetaInlines, MetaBool)."""
    if not isinstance(value, dict):
        return ""
    t = value.get("t")
    c = value.get("c")
    if t == "MetaString":
        return str(c) if c is not None else ""
    if t == "MetaInlines":
        return _inline_to_text(c) if isinstance(c, list) else ""
    if t == "MetaBool":
        return ""
    return ""


def _pop_config(ast: Any) -> tuple[Optional[str], str]:
    """Read bibliography path and shelf base URL from AST metadata, falling back to env vars.

    Internal metadata keys are popped from ``ast["meta"]`` so they never leak into output.
    Environment variables are consulted only when the corresponding metadata key is absent.
    """
    meta = ast.get("meta") if isinstance(ast, dict) else None
    has_bib_meta = isinstance(meta, dict) and BIBLIOGRAPHY_META_KEY in meta
    has_url_meta = isinstance(meta, dict) and SHELF_BASE_URL_META_KEY in meta

    if has_bib_meta:
        raw_bib = _meta_to_str(meta.pop(BIBLIOGRAPHY_META_KEY))
    else:
        raw_bib = os.environ.get("PARADOC_BIBLIOGRAPHY", "")

    if has_url_meta:
        raw_url = _meta_to_str(meta.pop(SHELF_BASE_URL_META_KEY))
    else:
        raw_url = os.environ.get("PARADOC_SHELF_BASE_URL", "")

    bibliography_path = raw_bib.strip() or None
    shelf_base_url = raw_url.strip()
    return bibliography_path, shelf_base_url


def _parse_locator(suffix_text: str) -> tuple[Optional[int], Optional[str]]:
    """Return ``(page, raw_locator)`` from a flattened citation suffix.

    ``page`` is an int when the locator is a single page like
    ``p. 42``. Everything else (ranges, sections, tables, equations)
    becomes ``raw_locator`` so the caller can stuff it into ``?find=``.
    """
    if not suffix_text:
        return None, None
    # Strip a leading comma the suffix carries in pandoc's representation.
    s = suffix_text.lstrip(", ").strip()
    if not s:
        return None, None
    m = _PAGE_RE.match(s)
    if m:
        digits = m.group(1).strip()
        if digits.isdigit():
            return int(digits), s
        return None, s
    return None, s


def _resolve_url(url_template: str, shelf_base_url: str, cite_id: str) -> str:
    """Substitute ``{shelf_base_url}`` in ``url_template`` without double slashes."""
    if "{shelf_base_url}" not in url_template:
        return url_template
    if not shelf_base_url:
        raise CitationFilterError(
            f"citation '@{cite_id}' uses '{{shelf_base_url}}' in URL {url_template!r}, "
            "but shelf_base_url / PARADOC_SHELF_BASE_URL is not set"
        )
    return url_template.replace("{shelf_base_url}/", f"{shelf_base_url.rstrip('/')}/").replace(
        "{shelf_base_url}", shelf_base_url
    )


def _build_url(base_url: str, locator_text: Optional[str], page: Optional[int]) -> str:
    """Append URL params for the locator. Page beats free-text find."""
    url = base_url
    if page is not None:
        return _append_query(url, "page", str(page))
    if locator_text:
        return _append_query(url, "find", locator_text)
    return url


def _append_query(url: str, key: str, value: str) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{key}={quote(value, safe='')}"


def _make_link(href: str, title: str, locator_text: Optional[str]) -> dict[str, Any]:
    """Build a pandoc Link AST node wrapping ``[title, locator]`` text."""
    text = f"[{title}, {locator_text}]" if locator_text else f"[{title}]"
    return {
        "t": "Link",
        "c": [
            ["", [], []],
            [{"t": "Str", "c": text}],
            [href, ""],
        ],
    }


_NO_LEADING_SPACE_PUNCT = (",", ";", ".", ":", ")", "]")


def _trim_spaces(inlines: list[Any]) -> list[Any]:
    """Strip leading and trailing Space/SoftBreak inline AST nodes."""
    start = 0
    end = len(inlines)
    while start < end and isinstance(inlines[start], dict) and inlines[start].get("t") in ("Space", "SoftBreak"):
        start += 1
    while end > start and isinstance(inlines[end - 1], dict) and inlines[end - 1].get("t") in ("Space", "SoftBreak"):
        end -= 1
    return list(inlines[start:end])


def _starts_with_space_or_punct(inlines: list[Any]) -> bool:
    if not inlines:
        return True
    first = inlines[0]
    if not isinstance(first, dict):
        return False
    t = first.get("t")
    if t in ("Space", "SoftBreak"):
        return True
    if t == "Str":
        c = first.get("c")
        return isinstance(c, str) and bool(c) and c[0] in _NO_LEADING_SPACE_PUNCT
    return False


def _make_fallback_cite(citation: Any) -> dict[str, Any]:
    """Build a single-item Cite node preserving original prefix and suffix inline AST nodes."""
    if not isinstance(citation, dict):
        return {"t": "Cite", "c": [[citation], [{"t": "Str", "c": "[@]"}]]}
    cite_id = citation.get("citationId", "")
    mode = citation.get("citationMode")
    mode_t = mode.get("t") if isinstance(mode, dict) else None
    key = f"-@{cite_id}" if mode_t == "SuppressAuthor" else f"@{cite_id}"
    raw_prefix = citation.get("citationPrefix")
    raw_suffix = citation.get("citationSuffix")
    prefix_inlines = _trim_spaces(raw_prefix) if isinstance(raw_prefix, list) else []
    suffix_inlines = list(raw_suffix) if isinstance(raw_suffix, list) else []
    while (
        suffix_inlines
        and isinstance(suffix_inlines[-1], dict)
        and suffix_inlines[-1].get("t") in ("Space", "SoftBreak")
    ):
        suffix_inlines.pop()

    inlines: list[dict[str, Any]] = [{"t": "Str", "c": "["}]
    if prefix_inlines:
        inlines.extend(prefix_inlines)
        inlines.append({"t": "Space"})
    inlines.append({"t": "Str", "c": key})
    if suffix_inlines:
        if not _starts_with_space_or_punct(suffix_inlines):
            inlines.append({"t": "Space"})
        inlines.extend(suffix_inlines)
    inlines.append({"t": "Str", "c": "]"})
    return {
        "t": "Cite",
        "c": [[citation], inlines],
    }


def _transform_single_citation(
    citation: Any,
    bibliography: dict[str, dict[str, Any]],
    shelf_base_url: str,
) -> Optional[list[dict[str, Any]]]:
    """Return replacement inlines for a single citation entry, or None if unresolved."""
    if not isinstance(citation, dict):
        return None
    cite_id = citation.get("citationId")
    if not isinstance(cite_id, str):
        return None
    entry = bibliography.get(cite_id)
    if not entry:
        return None
    url_template = entry.get("URL")
    if not isinstance(url_template, str) or not url_template:
        return None
    url = _resolve_url(url_template, shelf_base_url, cite_id)
    suffix_inlines = citation.get("citationSuffix") or []
    suffix_text = _inline_to_text(suffix_inlines) if isinstance(suffix_inlines, list) else ""
    page, locator_text = _parse_locator(suffix_text)
    href = _build_url(url, locator_text, page)
    title = entry.get("title") or cite_id
    if isinstance(title, list):
        title = _inline_to_text(title)
    link = _make_link(href, str(title), locator_text)
    raw_prefix = citation.get("citationPrefix")
    prefix_inlines = _trim_spaces(raw_prefix) if isinstance(raw_prefix, list) else []
    if prefix_inlines:
        return [*prefix_inlines, {"t": "Space"}, link]
    return [link]


def _transform_cite(
    cite_node: dict[str, Any],
    bibliography: dict[str, dict[str, Any]],
    shelf_base_url: str,
) -> Optional[list[dict[str, Any]]]:
    """Return replacement inlines for a Cite node, or None to leave it as-is."""
    c = cite_node.get("c")
    if not isinstance(c, list) or len(c) < 2:
        return None
    citations = c[0]
    if not isinstance(citations, list) or not citations:
        return None
    if len(citations) == 1:
        return _transform_single_citation(citations[0], bibliography, shelf_base_url)

    groups: list[list[dict[str, Any]]] = []
    any_resolved = False
    for citation in citations:
        resolved = _transform_single_citation(citation, bibliography, shelf_base_url)
        if resolved is not None:
            any_resolved = True
            groups.append(resolved)
        else:
            groups.append([_make_fallback_cite(citation)])
    if not any_resolved:
        return None

    out: list[dict[str, Any]] = []
    for idx, group in enumerate(groups):
        if idx > 0:
            out.append({"t": "Str", "c": ";"})
            out.append({"t": "Space"})
        out.extend(group)
    return out


def _walk(node: Any, bibliography: dict[str, dict[str, Any]], shelf_base_url: str) -> Any:
    """Recursively walk the AST, replacing Cite nodes in place."""
    if isinstance(node, list):
        out: list[Any] = []
        for item in node:
            if isinstance(item, dict) and item.get("t") == "Cite":
                replacement = _transform_cite(item, bibliography, shelf_base_url)
                if replacement is not None:
                    out.extend(replacement)
                else:
                    out.append(item)
                continue
            out.append(_walk(item, bibliography, shelf_base_url))
        return out
    if isinstance(node, dict):
        if node.get("t") == "Cite":
            replacement = _transform_cite(node, bibliography, shelf_base_url)
            if replacement is not None:
                return replacement[0] if len(replacement) == 1 else {"t": "Span", "c": [["", [], []], replacement]}
            return node
        return {k: _walk(v, bibliography, shelf_base_url) for k, v in node.items()}
    return node


def _read_ast() -> Any:
    # pandoc pipes UTF-8 JSON; text-mode stdio would decode it with the locale codec (cp1252 on Windows).
    return json.loads(sys.stdin.buffer.read().decode("utf-8"))


def _write_ast(ast: Any) -> None:
    sys.stdout.buffer.write(json.dumps(ast, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> int:
    try:
        ast = _read_ast()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        sys.stderr.write(f"[shelf-citation] bad input AST: {exc}\n")
        return 2

    bibliography_path, shelf_base_url = _pop_config(ast)

    try:
        bibliography = _load_bibliography(bibliography_path)
        if not bibliography:
            # No-op: pass the AST through (with internal metadata keys stripped).
            _write_ast(ast)
            return 0

        transformed = _walk(ast, bibliography, shelf_base_url)
    except CitationFilterError as exc:
        sys.stderr.write(f"[shelf-citation] {exc}\n")
        return 2

    _write_ast(transformed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
