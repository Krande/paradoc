"""References to labels that the document gives to nothing.

Which they are shows in what pandoc-crossref made of the whole document, with everything that its tables, plots and
filters put in and without what a condition dropped. Every export builds that for its web bundle.
"""

from __future__ import annotations

import itertools
import json
import re
import unicodedata
import urllib.parse
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any, Iterable, Iterator, NamedTuple

from paradoc.exceptions import BlockError
from paradoc.io.file_names import _LETTERS, read_markdown

if TYPE_CHECKING:
    from paradoc import OneDoc

#: The labels pandoc-crossref resolves. It takes a capital in a reference for the small letter.
_LABEL = r"(?:[Ff]ig|[Tt]bl|[Ee]q|[Ss]ec|[Ll]st):.+"
#: What pandoc-crossref writes, in bold, for a label without a number.
_UNRESOLVED_RE = re.compile(rf"¿({_LABEL})\?", re.DOTALL)
#: The same where the author wrote it out.
_WRITTEN_OUT_RE = re.compile("¿(?=(?:fig|tbl|eq|sec|lst):)", re.IGNORECASE)
_LINK_RE = re.compile(rf"#({_LABEL})", re.DOTALL)
#: A letter for each reference that pandoc is asked about at once, all as wide as a Latin one.
_MARKS = [chr(c) for c in itertools.chain(*_LETTERS[:3]) if unicodedata.category(chr(c)) == "Lo"]
_SIGN_RE = re.compile("[@#]")
#: What raw HTML, LaTeX or maths gives a label to.
_RAW_LABEL_RE = re.compile(r"""(?<![\w-])(?:id|name)\s*=\s*["']?([^\s"'>]+)|\\(?:label|hypertarget)\s*\{([^{}]+)\}""")


def hide_written_out(text: str) -> tuple[str, str]:
    """``text`` with another character for the "¿" of each "¿fig:name?" in it, and that character. What has a "¿"
    after pandoc-crossref is then its own. Without any, the text as it is and "¿"."""
    if not _WRITTEN_OUT_RE.search(text):
        return text, "¿"
    # Punctuation too, as wide, so that pandoc reads the text the same.
    other = next(c for c in map(chr, range(0x2E18, 0x2E50)) if unicodedata.category(c) == "Po" and c not in text)
    return _WRITTEN_OUT_RE.sub(other, text), other


def report_missing_labels(one: OneDoc, ast: dict) -> None:
    """Make a build error of each place that refers to a label which nothing in ``ast`` has, or nothing with a
    number. ``ast`` is the whole document as pandoc-crossref leaves it."""
    given, unresolved, linked = _labels(ast["blocks"])
    missing = [*((label, "@") for label in unresolved), *((label, "#") for label in linked - given)]
    if not missing:
        return
    missing.sort(key=lambda item: (-len(item[0]), item))
    search = _Search(missing)

    found = set()
    errors = []
    for md in [*one.md_files_main, *one.md_files_app]:
        text = md.read_built_file()
        matches = list(search.matches(text))
        places = _references(text, matches)
        if not places:
            continue
        # A reference that a table or a value brings has no line of its own.
        in_source = _by_label(search.matches(one._desugared_md_cache[md.path]))
        source = {}
        for key, built in _by_label(matches).items():
            if len(built) == len(in_source[key]):
                source.update(zip(built, in_source[key]))
        lines = one._source_lines(md, source.values())
        where = Counter()
        for m in places:
            found.add((m.label, m.sign))
            line = f", line {lines[source[m.start]]}" if m.start in source else ""
            where[m.label, f"{one._source_name(md.path)}{line}"] += 1
        for (label, place), count in where.items():
            errors.append(_error(label, f"in {place}" + (f" ({count} times)" if count > 1 else ""), label in given))
    for label, sign in missing:
        # Such as in a footnote that only another file refers to: pandoc leaves it out of its own file.
        if (label, sign) not in found:
            errors.append(_error(label, "in a link" if sign == "#" else "in a reference", label in given))
    one._add_build_errors(errors)


def _by_label(matches: Iterable[_Match]) -> dict[tuple[str, str], list[int]]:
    """Where each label is, by how it is referred to."""
    places = defaultdict(list)
    for m in matches:
        places[m.label, m.sign].append(m.start)
    return places


def _error(label: str, where: str, is_given: bool) -> BlockError:
    if is_given:
        problem = "what has this label gets no number; give it a caption, or a heading its number"
    else:
        problem = "nothing in the document has this label; correct it, or give it to what is meant"
    return BlockError("reference", label, " ".join(f"{where}: {problem}".split()))


def _labels(blocks: list) -> tuple[set[str], set[str], set[str]]:
    """The labels that something has, those pandoc-crossref did not resolve, and those that links lead to."""
    given: set[str] = set()
    unresolved: set[str] = set()
    linked: set[str] = set()
    for node in _nodes(blocks):
        if isinstance(node, list):
            if len(node) == 3 and isinstance(node[0], str) and isinstance(node[1], list):  # attributes
                given.add(node[0])
            continue
        kind, content = node.get("t"), node.get("c")
        if kind == "Strong":
            if len(content) == 1 and content[0]["t"] == "Str" and (m := _UNRESOLVED_RE.fullmatch(content[0]["c"])):
                unresolved.add(m[1])
        elif kind == "Link":
            if m := _LINK_RE.fullmatch(urllib.parse.unquote(content[2][0])):
                linked.add(m[1])
        elif kind in ("RawBlock", "RawInline", "Math"):
            raw = re.sub(r"<!--.*?(?:-->|\Z)", "", content[1], flags=re.DOTALL)
            given.update(a or b for a, b in _RAW_LABEL_RE.findall(raw))
    return given, unresolved, linked


def _nodes(node: Any) -> Iterator[Any]:
    """Every list and element under ``node``, in no particular order."""
    stack = [node]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(n for n in (node.values() if isinstance(node, dict) else node) if isinstance(n, (dict, list)))


class _Match(NamedTuple):
    start: int
    end: int
    label: str
    letter: tuple[int, int]  # where its last letter or digit is, as it is written
    sign: str


class _Search:
    """Finds where a text writes one of many labels, as a citation (``@``) or as the target of a link (``#``).

    The labels are kept as trees of their letters, so that the time does not grow with their number.
    """

    #: What may not follow a label in a citation, and what must follow one in a link.
    _GOES_ON = re.compile(r"\w|[-:.#$%&+?<>~/]\w")
    _LINK_ENDS = re.compile(r"[\s)>\]]|\Z")
    _QUOTED = re.compile(r"(?:%[0-9A-Fa-f]{2}){1,4}")

    def __init__(self, labels: list[tuple[str, str]]) -> None:
        self._trees: dict[str, dict] = {"@": {}, "#": {}}
        for label, sign in labels:
            # pandoc-crossref takes a capital in a citation for the small letter.
            for first in {label[0], label[0].upper()} if sign == "@" else label[0]:
                node = self._trees[sign]
                for letter in first + label[1:]:
                    node = node.setdefault(letter, {})
                node.setdefault("", label)

    def matches(self, text: str) -> Iterator[_Match]:
        """The places in order, none within another; of several labels that fit, the longest."""
        pos = 0
        while m := _SIGN_RE.search(text, pos):
            sign, pos = m[0], m.end()
            ends = self._in_link(text, pos) if sign == "#" else self._in_citation(text, pos)
            if best := max(ends, key=lambda item: len(item[1]), default=None):
                yield _Match(m.start(), *best, sign)
                pos = best[0]

    def _in_citation(self, text: str, pos: int) -> Iterator[tuple[int, str, tuple[int, int]]]:
        in_braces = text.startswith("{", pos)
        pos += in_braces
        node, last = self._trees["@"], (pos, pos)
        while node := node.get(text[pos : pos + 1]):
            last = (pos, pos + 1) if text[pos].isalnum() else last
            pos += 1
            if "" in node and (text.startswith("}", pos) if in_braces else not self._GOES_ON.match(text, pos)):
                yield pos, node[""], last
            if pos == len(text):
                return

    def _in_link(self, text: str, pos: int) -> Iterator[tuple[int, str, tuple[int, int]]]:
        """Each letter as it is, behind a backslash or percent-encoded."""
        ways = [(pos, self._trees["#"], (pos, pos))]
        while ways:
            pos, node, last = ways.pop()
            if "" in node and self._LINK_ENDS.match(text, pos):
                yield pos, node[""], last
            if pos == len(text):
                continue
            steps = [(pos + 1, text[pos])]
            if text[pos] == "\\" and pos + 1 < len(text):
                steps.append((pos + 2, text[pos + 1]))
            elif quoted := self._QUOTED.match(text, pos):
                steps += ((end, urllib.parse.unquote(text[pos:end])) for end in range(pos + 3, quoted.end() + 1, 3))
            for end, letter in steps:
                if letter in node:
                    ways.append((end, node[letter], (pos, end) if letter.isalnum() else last))


def _references(text: str, matches: list[_Match]) -> list[_Match]:
    """Those of the ``matches`` in ``text`` that are references, not code or an e-mail address.

    Only pandoc can tell: it reads the text with another letter in each, as wide as a Latin one.
    """
    if not matches:
        return []
    marked = dict(zip(_MARKS, matches))
    parts, last = [], 0
    for letter, m in marked.items():
        parts += [text[last : m.letter[0]], letter]
        last = m.letter[1]
    parts.append(text[last:])
    read = set()
    for node in _nodes(json.loads(read_markdown("".join(parts), "--quiet"))["blocks"]):
        if isinstance(node, dict):
            if node.get("t") == "Cite":
                read.update(*(citation["citationId"] for citation in node["c"][0]))
            elif node.get("t") == "Link":
                read.update(urllib.parse.unquote(node["c"][2][0]))
    found = [m for letter, m in marked.items() if letter in read]
    return found + _references(text, matches[len(marked) :])  # in turns when there are more than letters
