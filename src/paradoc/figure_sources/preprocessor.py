"""Parse and rewrite `<!-- paradoc:figure ... -->` blocks.

Behavior
--------
Each block is matched, its key/value body parsed into a `dict`, validated
into a typed spec, and routed to the matching filter. The filter writes
the assets and returns a `ThreeDView`. The original comment block is
replaced with the markdown rendering of that view (typically an image
reference with `data-3d-key=...`).

Why this is preprocessing-as-comments
-------------------------------------
Pandoc strips HTML comments by default, so any block we miss leaks into
Word/PDF as nothing visible (rather than as garbled text). The
`paradoc:figure` prefix makes the comment's role unambiguous and
disjoint from author comments.
"""

from __future__ import annotations

import re
from typing import Callable

from ..exceptions import error_placeholder
from ..substitution.origins import Origins
from ..substitution.parser import _CODE_FENCE_RE
from .models import FigureSourceSpec, create_figure_source

FIGURE_SOURCE_RE = re.compile(
    r"<!--\s*paradoc:figure\s*\n(?P<body>.*?)\n\s*-->",
    re.DOTALL,
)


def _is_in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    for start, end in ranges:
        if start <= pos < end:
            return True
    return False


def extract_figure_source_blocks(text: str) -> list[tuple[int, int, str]]:
    """Yield ``(start, end, body)`` tuples for every figure block in ``text``.

    Skips matches that fall inside a fenced code block so documentation
    pages can show literal ``<!-- paradoc:figure ... -->`` examples
    without triggering rendering.
    """
    code_ranges = [m.span() for m in _CODE_FENCE_RE.finditer(text)]
    out: list[tuple[int, int, str]] = []
    for m in FIGURE_SOURCE_RE.finditer(text):
        if _is_in_ranges(m.start(), code_ranges):
            continue
        out.append((m.start(), m.end(), m.group("body").strip()))
    return out


def parse_spec_dict(body: str) -> dict:
    """Parse `key: value` pairs (one per line) from a figure-source block."""
    data: dict = {}
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"figure-source line missing ':': {raw!r}")
        key, value = line.split(":", 1)
        data[key.strip()] = value.strip()
    return data


def preprocess_markdown(
    text: str,
    *,
    render_block: Callable[[FigureSourceSpec], str],
    on_error: Callable[[Exception, str], str] | None = None,
    origins: Origins | None = None,
) -> str:
    """Rewrite each figure-source block by calling `render_block(spec)`.

    `render_block` is what wires the preprocessor into the rest of the
    pipeline: paradoc passes a callable that runs the appropriate filter
    and returns the markdown to splice in.

    A block whose body does not parse (or whose ``render_block`` raises) is replaced by a visible
    placeholder. ``on_error(exc, body)`` returns that placeholder, so the caller can also record the
    failure; the default is the plain placeholder. ``origins`` gets where each part of the result was.
    """
    out: list[str] = []
    last = 0
    origins = Origins() if origins is None else origins
    result = 0
    for start, end, body in extract_figure_source_blocks(text):
        origins.add(result, last)
        result += start - last
        origins.add(result, start, copied=False)
        out.append(text[last:start])
        try:
            data = parse_spec_dict(body)
            spec = create_figure_source(data)
            replacement = render_block(spec)
        except Exception as exc:
            if on_error is not None:
                replacement = on_error(exc, body)
            else:
                replacement = error_placeholder("figure-source block", body.splitlines()[0] if body else "", str(exc))
        out.append(replacement)
        result += len(replacement)
        last = end
    origins.add(result, last)
    out.append(text[last:])
    return "".join(out)
