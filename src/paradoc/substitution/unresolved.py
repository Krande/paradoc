"""Which references a built markdown file still shows as they were written.

A ``${ name }`` or ``{{name}}`` that nothing resolves stays in the text. That is a loss only where a reader
sees it, not in code, a comment or raw TeX, and ``{{x}}`` is common LaTeX (``\\frac{{a}}{{b}}``). Whether a
``${...}`` is a reference or maths was decided before (see ``maths``); where the text around it ends up, pandoc
decides, as it does for the export itself. So each reference left is marked, and pandoc's result searched.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any

import pypandoc

from .legacy import LegacyReference

#: What can name something. `{{1, 2}}` and `{{x=1}}` are double braces of their own.
_NAME_RE = re.compile(r"\s*[^\W\d][\w.\- ]*")

_ATTRIBUTES = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""
# The tags of raw HTML. Those that show code have a name; what holds text that only looks like a tag is one match.
_TAG_RE = re.compile(
    r"<!--.*?(?:-->|\Z)|<\?.*?(?:\?>|\Z)|<!.*?(?:>|\Z)|<(script|style|textarea)\b.*?(?:</\1\b|\Z)"
    rf"|<(?P<close>/?)(?P<code>code|pre|kbd|samp|tt)\b{_ATTRIBUTES}|</?[a-z]{_ATTRIBUTES}",
    re.IGNORECASE | re.DOTALL,
)
_VERBATIM_TAG_RE = re.compile(r"<(?:!|\?|script\b|style\b|pre\b|textarea\b)", re.IGNORECASE)

# Characters of private use, which are text to pandoc wherever they are.
MARK_RE = re.compile("\ue000([0-9]+)\ue001")

_PUNCTUATION_RE = re.compile(r"[!-/:-@\[-`{-~]")
# What pandoc reads as more than the character it is, within a `${...}` or because of what follows it.
_MARKUP_RE = re.compile(r"[*_~^\\\"'<>\[\]&`@]|--|\.\.\.")
_DOLLAR_OR_BLANK_RE = re.compile("[$\ue000]|\n[ \t]*\n")


def mark(number: int, length: int) -> str:
    """The mark of a reference, as long as its text where possible: the columns of a table are positions."""
    return f"\ue000{number:0{max(1, length - 2)}d}\ue001"


def names_something(ref: LegacyReference) -> bool:
    """Whether ``ref`` is meant as a reference, not double braces around something else."""
    return ref.is_db_key or _NAME_RE.fullmatch(ref.name) is not None


def is_escaped(text: str, pos: int) -> bool:
    """Whether a backslash that is not escaped itself is before ``pos``."""
    start = pos
    while start and text[start - 1] == "\\":
        start -= 1
    return (pos - start) % 2 == 1


def as_text(raw: str, following: str, pos: int) -> str:
    """``raw``, a ``${...}`` that is printed as written, so that pandoc finds no markup in it.

    ``following`` is the text it is put in, and ``pos`` where it continues. A dollar later in the paragraph
    could make maths of what is between.
    """
    m = _DOLLAR_OR_BLANK_RE.search(following, pos)
    if not _MARKUP_RE.search(raw) and (m is None or m.group()[0] == "\n"):
        return raw
    return _PUNCTUATION_RE.sub(lambda m: f"&#{ord(m.group())};", raw)


def find_marks(markdown: str) -> tuple[set[int], set[int]]:
    """The numbers of the marks that the text of ``markdown`` shows, and of those in its maths."""
    try:
        ast = json.loads(pypandoc.convert_text(markdown, "json", format="markdown"))
    except (RuntimeError, ValueError):
        shown = _numbers(markdown)
        return shown, set()
    return _find_marks_in_ast(ast)


def _numbers(text: str) -> set[int]:
    return {int(m.group(1)) for m in MARK_RE.finditer(text)}


def _find_marks_in_ast(ast: dict) -> tuple[set[int], set[int]]:
    text: list[str] = []
    maths: list[str] = []
    code_depth = 0

    def raw(fmt: str, content: str) -> None:
        nonlocal code_depth
        if not fmt.startswith("html"):
            return
        if not _VERBATIM_TAG_RE.match(content) and not code_depth:
            text.append(content)
        for tag in _TAG_RE.finditer(content):
            if tag["code"]:
                code_depth = max(0, code_depth + (-1 if tag["close"] else 1))

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        kind, content = node.get("t"), node.get("c")
        if kind == "Str":
            if not code_depth:
                text.append(content)
        elif kind == "Math":
            if not code_depth:
                maths.append(content[1])
        elif kind in ("RawInline", "RawBlock"):
            raw(*content)
        elif kind in ("Link", "Image"):
            walk(content[1])
            text.append(urllib.parse.unquote(content[2][0]))
        elif kind is None:  # the document itself, and its metadata
            for value in node.values():
                walk(value)
        elif kind not in ("Code", "CodeBlock"):
            walk(content)

    walk(ast)
    return _numbers("\0".join(text)), _numbers("\0".join(maths))
