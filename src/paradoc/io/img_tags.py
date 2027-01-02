"""Pictures written as HTML ``<img>`` tags in the markdown.

To pandoc such a tag is raw HTML, which it leaves out of all formats but HTML. It looks the same there as raw HTML
that the author means for HTML only (``{=html}``). So the preparation finds the tags that stand for a picture and
marks them in the built markdown, and every export reads that with a filter that makes an image of each.
"""

from __future__ import annotations

import json
import pathlib
import re
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser

import pypandoc

#: A marked tag starts with this. Still HTML, and as long as before: the columns of a table are positions.
MARKED = "<imG"

FILTER_PATH = pathlib.Path(__file__).with_suffix(".lua")

_START_RE = re.compile(r"<img(?=[\s/>])", re.IGNORECASE)
_ATTRIBUTES = r"""(?:[^>"']|"[^"]*"|'[^']*')*?>"""
_TAG_RE = re.compile(_START_RE.pattern + _ATTRIBUTES, re.IGNORECASE)
# In a block quote, each line of the tag starts with a ">" too.
_QUOTED_TAG_RE = re.compile(_START_RE.pattern + _ATTRIBUTES.replace("(?:", r"(?:\n(?:[ \t]*>)+|", 1), re.IGNORECASE)
_IN_QUOTE_RE = re.compile(r"[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*>")
_LINE_START_RE = re.compile(r"(\n(?:[ \t]*>)*)")

_NUMBER_RE = re.compile(r"<img m(\d+) ")
_RAW_ATTRIBUTE_RE = re.compile(r"(\{\s*=\s*)html")
# What holds text that only looks like a tag.
_NO_TAGS_RE = re.compile(
    r"<!--.*?(?:-->|\Z)|<(script|style|textarea|template)\b.*?(?:</\1\b|\Z)|<[?!].*?(?:>|\Z)", re.IGNORECASE | re.DOTALL
)

# Reads the text of each code block as markdown, and gives the raw HTML found in it.
_LUA_READ = """
function CodeBlock(block)
  local found = pandoc.List()
  local function add(raw)
    if raw.format == 'html' then found:insert(pandoc.RawBlock('html', raw.text)) end
  end
  local ok, document = pcall(pandoc.read, block.text, 'markdown')
  if ok then document:walk({ RawInline = add, RawBlock = add }) end
  return pandoc.Div(found)
end
"""


@dataclass
class ImgTag:
    """An ``<img>`` tag of a text."""

    text: str
    pos: int
    src: str


@dataclass
class ImgTags:
    """The ``<img>`` tags of a markdown text that a reader of the HTML would see as pictures."""

    marked: str  # the text, with a mark on each tag that an image can be made of
    without_src: list[ImgTag] = field(default_factory=list)
    enclosed: list[ImgTag] = field(default_factory=list)  # in raw HTML that pandoc keeps as one piece (`<pre>`)


def find_tags(text: str) -> list[ImgTag]:
    """Everything in ``text`` that is written like an ``<img>`` tag, also in code."""
    tags = []
    for start in _START_RE.finditer(text):
        line = text.rfind("\n", 0, start.start()) + 1
        regex = _QUOTED_TAG_RE if _IN_QUOTE_RE.match(text, line, start.start()) else _TAG_RE
        if m := regex.match(text, start.start()):
            tags.append(ImgTag(m[0], m.start(), _src(m[0])))
    return tags


def _src(tag: str) -> str:
    found: list[str] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            found.extend(value or "" for name, value in attrs if name == "src")

    parser = Parser()
    parser.feed(tag)
    return found[0].strip() if found else ""


def _numbered(tag: str, number: int) -> str:
    """``tag`` with a number in place of its attributes, of the same length if there is room."""
    lines = _LINE_START_RE.split(tag[4:-1])
    # A "|" can be the border of a table's cell.
    lines[::2] = [re.sub("[!-{}~]", "x", line) for line in lines[::2]]
    mark = f" m{number} "
    return f"<img{mark}{lines[0][len(mark):]}{''.join(lines[1:])}>"


def mark_tags(texts: list[str]) -> list[ImgTags]:
    """The pictures among the ``<img>`` tags of each markdown text, as pandoc reads it."""
    results = [ImgTags(text) for text in texts]
    tags = [find_tags(text) for text in texts]
    blocks = []
    for text, found in zip(texts, tags):
        if found:
            parts, end = [], 0
            for number, tag in enumerate(found):
                parts += [text[end : tag.pos], _numbered(tag.text, number)]
                end = tag.pos + len(tag.text)
            # Raw HTML of the author's own gets another format. Spaces for tabs, as pandoc does before it reads.
            numbered = _RAW_ATTRIBUTE_RE.sub(r"\1htmx", "".join([*parts, text[end:]])).expandtabs(4)
            blocks.append({"t": "CodeBlock", "c": [["", [], []], numbered]})
    if not blocks:
        return results

    # One process for all the texts.
    with tempfile.TemporaryDirectory() as folder:
        script = pathlib.Path(folder) / "read.lua"
        script.write_text(_LUA_READ, encoding="utf-8")
        read = json.loads(
            pypandoc.convert_text(
                json.dumps({"pandoc-api-version": [1, 23], "meta": {}, "blocks": blocks}),
                "json",
                format="json",
                extra_args=["+RTS", "-K64m", "-RTS"],
                filters=[str(script)],
                verify_format=False,
            )
        )
    answers = iter(read["blocks"])
    for result, text, found in zip(results, texts, tags):
        if not found:
            continue
        marked = list(text)
        for raw in next(answers)["c"][1]:
            html = _NO_TAGS_RE.sub("", raw["c"][1])
            numbers = [int(number) for number in _NUMBER_RE.findall(html)]
            alone = len(numbers) == 1 and html.startswith("<img") and html.count("<") == 1
            for tag in (found[number] for number in numbers):
                if not tag.src:
                    result.without_src.append(tag)
                elif alone:
                    marked[tag.pos : tag.pos + len(MARKED)] = MARKED
                else:
                    result.enclosed.append(tag)
        result.marked = "".join(marked)
    return results


def img_tag_filters(*texts: str) -> list[str]:
    """The pandoc filter that makes images of the marked tags, if the built ``texts`` have any."""
    return [str(FILTER_PATH)] if any(MARKED in text for text in texts) else []
