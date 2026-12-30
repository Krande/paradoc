"""Finds the legacy `{{name}}` references in markdown, which `${...}` is translated to as well."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Iterator

from .migrator import _find_matching_brace
from .parser import _CODE_FENCE_RE, _CODE_SPAN_RE, LEGACY_REFERENCE_RE


@dataclass(frozen=True)
class LegacyReference:
    """`{{name|flag}}` or `{{__key__}}{tbl:...}`, at `text[start:end]`."""

    raw: str  # `{{...}}`, without the annotation
    full: str  # with the annotation of a `__key__`, if it has one
    key: str
    flags: list[str] | None
    start: int

    @property
    def is_db_key(self) -> bool:
        return self.key.startswith("__") and self.key.endswith("__")

    @property
    def name(self) -> str:
        return self.key[2:-2] if self.is_db_key else self.key


def find_legacy_references(text: str, inserted: Iterable[tuple[int, int]] = ()) -> Iterator[LegacyReference]:
    """Yield the references in `text` in order, without those in code spans and fenced code blocks.

    `inserted` are the spans of values already put into `text`, and of maths that looks like a reference
    (`Scan.maths_names`): what they hold is neither a reference nor code markup. A value can still be a part of a reference, such as the pattern of a table filter.
    """
    parts, last = [], 0
    for start, end in inserted:
        parts += [text[last:start], "x" * (end - start)]
        last = end
    scan = "".join([*parts, text[last:]])
    code = [m.span() for regex in (_CODE_FENCE_RE, _CODE_SPAN_RE) for m in regex.finditer(scan)]

    pos = 0
    while (m := LEGACY_REFERENCE_RE.search(scan, pos)) is not None:
        start, end = m.span()
        pos = end
        if any(s <= start and end <= e for s, e in code):
            continue
        raw = text[start:end]
        key, *flags = raw[2:-2].split("|")
        if key.startswith("__") and key.endswith("__") and scan.startswith(("{tbl:", "{plt:"), end):
            pos = max(end, _find_matching_brace(scan, end) + 1)
        yield LegacyReference(raw=raw, full=text[start:pos], key=key, flags=flags or None, start=start)


# Code, and comments: `<!-- ... -->` or a line `[//]: # (...)`. Whichever starts first holds the others.
_NOT_PRINTED_RE = re.compile(
    rf"(?:{_CODE_FENCE_RE.pattern})|<!--.*?-->|^\[//\]: \#[^\n]*|{_CODE_SPAN_RE.pattern}", re.MULTILINE | re.DOTALL
)
# An image without a caption gets no number, so pandoc-crossref does not take its label: matched to be passed over.
_LABEL_PATTERN = r"!\[\]\([^()\n]*\)\{[^{}]*\}|(?<!\\)\{[^{}]*?#(%s)(?=[\s{}]|$)"
_LABEL_RE = re.compile(_LABEL_PATTERN % r"(?:tbl|fig):[^\s{}]+")


def blank_unprinted(text: str) -> str:
    """`text` with spaces in place of its code and comments: every other character keeps its position."""
    return _NOT_PRINTED_RE.sub(lambda m: " " * len(m.group()), text)


def find_labels(text: str) -> set[str]:
    """The labels `tbl:...` and `fig:...` that `text`, without its code and comments, gives to something."""
    return {m.group(1) for m in _LABEL_RE.finditer(text) if m.group(1)}


def find_label(label: str, text: str) -> list[int]:
    """Where `text` gives something the label `label`, of any kind, outside its code and comments."""
    pattern = re.compile(_LABEL_PATTERN % re.escape(label))
    return [m.start(1) for m in pattern.finditer(blank_unprinted(text)) if m.group(1)]
