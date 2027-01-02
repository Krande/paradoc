"""References in a DOCX: the pandoc filters that keep their labels, and those to another file or to a heading.

pandoc-crossref makes a link of every reference, whatever the metadata says, so that the label tells which item is
meant. What the author wrote in or around such a link is marked, as a number can be in it too.

Each markdown file is converted on its own, so pandoc-crossref knows neither the labels of the other files nor
their numbers, and a heading's number starts at 1 in every file. For such references the whole document goes
through pandoc once more, numbered as for the HTML export, and what pandoc-crossref makes of each of
them there is put into the file before its conversion, with a placeholder field for every number. Once the document
is complete, :func:`complete_fields` turns the placeholders into fields that point at bookmarks.

A document without such references goes through pandoc only once.
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any, Iterator
from xml.sax.saxutils import escape

import pypandoc
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.oxml import serialize_part_xml
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn

from paradoc.config import logger
from paradoc.io.images import FILE_COMMENT, join_files
from paradoc.io.img_tags import img_tag_filters
from paradoc.numbering import CROSSREF_FILTERS, crossref_args, label_chapters

from .fields import split_run
from .pandoc_bookmarks import identifiers_in_markdown

_REFERENCE = re.compile(r"(?<![\w@])@\{?([Ff]ig|[Tt]bl|[Ee]q|[Ss]ec):(\w(?:[\w:.#$%&+?<>~/-]*\w)?)")
_FILE_COMMENT = re.compile(FILE_COMMENT)

#: What stands before the number in a caption's bookmark, by the kind of label.
_CAPTION_LABELS = {"fig": "Figure", "tbl": "Table", "eq": "Eq."}

#: What stands for a number in the numbered document: a token such as "1.2" or "A.1", as all of the text or in it.
_TOKEN = re.compile(r"[^\s()\[\]]+")
_NUMBER = re.compile(r"(?<![^\s(\[])(?:[A-Z]{1,3}|\d+)(?:[^\w\s()\[\]]+\d+)*(?![^\s)\]]*\w)")

#: The instruction of a placeholder field. The label, the number and whether to show only the number follow as JSON.
_PLACEHOLDER = "PARADOC_REFERENCE"

#: The same for a heading that references point at: the label follows as JSON.
_HEADING = "PARADOC_HEADING"

#: An instruction that marks a link as the author's own, and one for the end of the author's words before a number.
#: Neither is in a field, and the finished document has none of them.
OWN_LINK = "PARADOC_OWN_LINK"
WORDS_END = "PARADOC_WORDS_END"

#: Inline elements that only format what is in them.
_FORMATTING = {"Emph", "Strong", "Strikeout", "Superscript", "Subscript", "SmallCaps", "Underline"}

#: Elements that are only text.
_PLAIN = {"Str", "Space", "SoftBreak", "LineBreak", "Emph", "Strong", "Superscript", "Subscript"}

# A citation is looked up by its content, a heading by its position in its file: a heading's automatic label can
# differ between the file and the document.
_LUA_KEY = """
local function native(inlines)
  if #inlines == 0 then return '' end
  return pandoc.write(pandoc.Pandoc({pandoc.Plain(inlines)}), 'native')
end

local function key(cite)
  local parts = {}
  for _, c in ipairs(cite.citations) do
    parts[#parts + 1] = table.concat({c.id, tostring(c.mode), native(c.prefix), native(c.suffix)}, '\\1')
  end
  return table.concat(parts, '\\2')
end

-- Calls a function with each heading outside footnotes and its position, for what the heading becomes.
local function headings(blocks, change)
  local position = 0
  return blocks:walk({
    traverse = 'topdown',
    Note = function(note) return note, false end,
    Header = function(header)
      position = position + 1
      return change(header, position)
    end,
  })
end
"""

# Reads the files, each a code block of the document it runs on. They are read one by one, as for their conversion:
# in one text they would share the identifiers of footnotes and links and the numbers of examples.
#
# With linkReferences on and nameInLink off, pandoc-crossref makes a link of each number, with the label as its
# target. Only the suffix is in the link too, hence the span around it. Links the author wrote are marked.
_LUA_READ = (
    _LUA_KEY
    + """
local mark

local function mark_cite(cite)
  local id = key(cite)
  for _, c in ipairs(cite.citations) do
    c.prefix = pandoc.Inlines(c.prefix):walk(mark)
    if #c.suffix > 0 then
      c.suffix = {pandoc.Span(pandoc.Inlines(c.suffix):walk(mark), {class = 'paradoc-suffix'})}
    end
  end
  return pandoc.Span({cite}, {['paradoc-cite'] = id}), false
end

mark = {
  traverse = 'topdown',
  Cite = mark_cite,
  Link = function(link)
    link.attributes['paradoc-own'] = '1'
    return link
  end,
}

-- The headings' identifiers in the joined text, by file: there, automatic ones are unique in all files.
local function joined_identifiers(text)
  local all, file = {[0] = {}}, 0
  pandoc.read(text, 'markdown').blocks:walk({
    traverse = 'topdown',
    Note = function(note) return note, false end,
    RawBlock = function(raw)
      for index in raw.text:gmatch('<!%-%- paradoc%-file:(%d+) %-%->') do
        file = tonumber(index)
        all[file] = {}
      end
    end,
    Header = function(header) table.insert(all[file], header.identifier) end,
  })
  return all
end

function Pandoc(doc)
  local parts, meta = {}, doc.meta
  local joined, appendix = doc.blocks[1].text, tonumber(doc.blocks[1].identifier)
  for i = 2, #doc.blocks do
    local part = pandoc.read(doc.blocks[i].text, 'markdown')
    for name, value in pairs(part.meta) do meta[name] = value end
    parts[i - 2] = part.blocks
  end

  local identifiers = meta.autoSectionLabels == true and joined_identifiers(joined) or {}
  local blocks = pandoc.Blocks({})
  for file = 0, #doc.blocks - 2 do
    if file == appendix then blocks:insert(pandoc.RawBlock('tex', '\\\\appendix')) end
    blocks:insert(pandoc.RawBlock('html', '<!-- paradoc-file:' .. file .. ' -->'))
    local ids, count = identifiers[file] or {}, 0
    headings(parts[file], function(_, position) count = position end)
    blocks:extend(headings(parts[file], function(header, position)
      if #ids == count then header.identifier = ids[position] end
      header.attributes['paradoc-position'] = tostring(position)
      return header
    end):walk({traverse = 'topdown', Cite = mark_cite}))
  end

  meta.linkReferences = true
  meta.nameInLink = false
  return pandoc.Pandoc(blocks, meta)
end
"""
)

# Runs right before pandoc-crossref. It turns the links on, and marks what the author wrote: a link to an item, and
# the end of the words before a number. Without the metadata's linkReferences a reference to what has no number in
# Word, a listing say, goes into a span, for _LUA_UNLINK.
_LUA_MARK = f"""
local function run(instruction)
  return pandoc.RawInline('openxml', '<w:r><w:instrText>' .. instruction .. '</w:instrText></w:r>')
end

function Pandoc(doc)
  local plain = doc.meta.linkReferences ~= true
  doc.meta.linkReferences = true
  doc.blocks = doc.blocks:walk({{
    Link = function(link)
      if link.target:match('^#fig:') or link.target:match('^#tbl:') or link.target:match('^#eq:') then
        link.content:insert(1, run('{OWN_LINK}'))
        return link
      end
    end,
    Cite = function(cite)
      local unlink = false
      for _, c in ipairs(cite.citations) do
        local kind = c.id:match('^(%a+):')
        kind = kind and kind:lower()
        if #c.prefix > 0 and (kind == 'fig' or kind == 'tbl' or kind == 'eq') then
          c.prefix:insert(run('{WORDS_END}'))
        end
        unlink = unlink or plain and (kind == 'lst' or kind == 'sec')
      end
      return unlink and pandoc.Span({{cite}}, {{class = 'paradoc-unlink'}}) or cite
    end,
  }})
  return doc
end
"""

# Runs after pandoc-crossref, for the files with such references.
_LUA_UNLINK = """
function Span(span)
  if span.classes:includes('paradoc-unlink') then
    return span.content:walk({
      Link = function(link)
        if link.target:match('^#lst:') or link.target:match('^#sec:') then return link.content end
      end,
    })
  end
end
"""
_UNLINKED = re.compile(r"@\{?(?:[Ll]st|[Ss]ec):")

_LUA_REPLACE = (
    _LUA_KEY
    + """
local replacements = {}
for _, div in ipairs(pandoc.read(data, 'json').blocks) do
  replacements[div.attributes.key] = div.content[1].content
end

return {
  {
    Pandoc = function(doc)
      doc.blocks = headings(doc.blocks, function(header, position)
        local mark = marks[position]
        if mark then
          header.content:insert(pandoc.RawInline('openxml', mark))
          return header
        end
      end)
      return doc
    end,
  },
  {
    traverse = 'topdown',
    Cite = function(cite)
      local replacement = replacements[key(cite)]
      if replacement then return replacement, false end
    end,
  },
}
"""
)

# Runs after pandoc-crossref, which copies a caption into its image. There it becomes the alternative text, which
# can't hold a field.
_LUA_IMAGES = """
function Image(image)
  image.caption = image.caption:walk({
    Span = function(span)
      local text = span.attributes['paradoc-text']
      if text then return pandoc.Str(text) end
    end,
  })
  return image
end
"""


def _lua_string(text: str) -> str:
    """A Lua literal for a text without line breaks, in brackets of a level that the text does not hold."""
    level = "="
    while f"]{level}" in text:
        level += "="
    return f"[{level}[{text}]{level}]"


#: Limits for pandoc, as in the other exports.
_MEMORY = ("-M2GB", "+RTS", "-K64m", "-RTS")


def _walk(node: Any) -> Iterator[Any]:
    """Every list and element under a node of pandoc's JSON, itself included, in document order."""
    yield node
    for child in node if isinstance(node, list) else node.values() if isinstance(node, dict) else ():
        if isinstance(child, (list, dict)):
            yield from _walk(child)


def _is_plain_paragraph(block: dict) -> bool:
    """Whether a block is a paragraph with nothing to number or to resolve, which would only take time."""
    return block["t"] == "Para" and all(
        node["t"] in _PLAIN and not (node["t"] == "Str" and "{#" in node["c"])
        for node in _walk(block["c"])
        if isinstance(node, dict)
    )


def _text(inlines: list) -> str:
    return "".join(
        node["c"] if node["t"] == "Str" else " "
        for node in _walk(inlines)
        if isinstance(node, dict) and node.get("t") in ("Str", "Space", "SoftBreak")
    )


def _shown(label: str, number: str, number_only: bool) -> str:
    """The text of a reference's field."""
    return number if number_only else f"{_CAPTION_LABELS[label.split(':')[0]]} {number}"


def placeholder(label: str, number: str, number_only: bool) -> str:
    """The instruction of a field that :func:`complete_fields` points at its bookmark."""
    return f" {_PLACEHOLDER} {json.dumps([label, number, number_only])} "


def _field(label: str, number: str, number_only: bool) -> dict:
    """The placeholder for a reference's field."""

    def char(kind: str) -> str:
        return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'

    instruction = escape(placeholder(label, number, number_only))
    runs = (
        f'{char("begin")}<w:r><w:instrText xml:space="preserve">{instruction}</w:instrText></w:r>'
        f'{char("separate")}<w:r><w:t xml:space="preserve">¿?</w:t></w:r>{char("end")}'
    )
    text = [["paradoc-text", _shown(label, number, number_only)]]
    return {"t": "Span", "c": [["", [], text], [{"t": "RawInline", "c": ["openxml", runs]}]]}


def _is_words(inlines: list) -> bool:
    return all(i["t"] in ("Str", "Space", "SoftBreak") for i in inlines)


def _attribute(node: Any, name: str) -> str | None:
    """The value of an attribute that a Lua filter gave a link, a span or a heading."""
    if not isinstance(node, dict) or node.get("t") not in ("Link", "Span", "Header"):
        return None
    attributes = node["c"][1 if node["t"] == "Header" else 0][2]
    return next((value for key, value in attributes if key == name), None)


def _is_reference(node: Any) -> bool:
    """Whether an element is a number that pandoc-crossref made a link of, not a link of the author's."""
    return (
        isinstance(node, dict)
        and node.get("t") == "Link"
        and node["c"][2][0].startswith(("#fig:", "#tbl:", "#eq:", "#sec:"))
        and _attribute(node, "paradoc-own") is None
    )


def _own(node: Any) -> Any:
    """What the author wrote in a prefix or suffix, without the marks, its own references resolved."""
    if isinstance(node, list):
        return [_own(child) for child in node]
    if not isinstance(node, dict):
        return node
    if _attribute(node, "paradoc-cite") is not None:
        return {"t": "Span", "c": [["", [], []], _resolved(node["c"][1])]}
    copy = {key: _own(value) for key, value in node.items()}
    if _attribute(node, "paradoc-own") is not None:
        copy["c"][0][2] = [pair for pair in copy["c"][0][2] if pair[0] != "paradoc-own"]
    return copy


def _with_field(content: list, label: str) -> list:
    """The content of a number's link, with a field in place of the number. Everything else in it stays."""
    out: list = []
    group: list = []

    def flush() -> None:
        text = _text(group)
        if not group:
            return
        if not _is_words(group):
            if len(group) == 1 and group[0]["t"] in _FORMATTING:
                out.append({"t": group[0]["t"], "c": _with_field(group[0]["c"], label)})
            else:
                out.extend(_own(group))
        elif _TOKEN.fullmatch(text):
            out.append(_field(label, text, True))
        elif numbers := list(_NUMBER.finditer(text)):  # "(1.2)": the brackets are not in Word's number
            number = numbers[-1]
            parts = (text[: number.start()], _field(label, number[0], True), text[number.end() :])
            out.extend({"t": "Str", "c": part} if isinstance(part, str) else part for part in parts if part)
        else:
            out.extend(group)
        group.clear()

    for item in content:
        if item["t"] == "Span" and item["c"][0][1] == ["paradoc-suffix"]:
            flush()
            out.extend(_own(item["c"][1]))
        else:
            group.append(item)
    flush()
    return out


def _resolved(inlines: list) -> list:
    """What pandoc-crossref made of a citation, with a field in place of the number in each link."""
    out: list = []
    single = sum(i["t"] in ("Link", "Strong") and _attribute(i, "paradoc-own") is None for i in inlines) == 1
    for item in inlines:
        if not _is_reference(item):
            out.append(_own(item))
            continue
        label = item["c"][2][0][1:]
        content = _with_field(item["c"][1], label)
        # "Figure 1.2" is what the caption's own bookmark holds, as for a reference within one file.
        kind = label.split(":")[0]
        word = _text(out).strip() if _is_words(out) else None
        number = _attribute(content[0], "paradoc-text") if content else None
        if single and word and number and word in (_CAPTION_LABELS.get(kind), "eq." if kind == "eq" else None):
            out = []
            content[0] = _field(label, number, False)
        out += content
    return out


class FileReferences:
    """The references of a document that pandoc-crossref can't resolve within their own file."""

    def __init__(self, one_doc, work_dir: pathlib.Path):
        """
        Args:
            one_doc: The OneDoc instance containing the markdown files
            work_dir: Where to write the pandoc filters; it must exist until the files are converted
        """
        self._dir = pathlib.Path(work_dir)
        self._one = one_doc
        self._texts = [md.read_built_file() for md in [*one_doc.md_files_main, *one_doc.md_files_app]]
        #: The labels the replaced references point at.
        self.labels: set[str] = set()
        #: The filters of a file before and after those that every file has.
        self._before: dict[int, list[str]] = {}
        self._after: dict[int, list[str]] = {}
        self._mark, self._unlink = self._dir / "mark.lua", self._dir / "unlink.lua"
        self._mark.write_text(_LUA_MARK, encoding="utf-8")
        self._unlink.write_text(_LUA_UNLINK, encoding="utf-8")

        if not self._needed():
            return
        try:
            ast = self._number_document()
        except RuntimeError as e:  # a label two files have, say, which pandoc-crossref refuses
            logger.warning(f"[WordExporter] References between markdown files stay unresolved: {e}")
            return
        self._collect(ast)

    def filters(self, index: int) -> list[str]:
        """The pandoc filters for the file at an index (main files first)."""
        unlink = [str(self._unlink)] if _UNLINKED.search(self._texts[index]) else []
        return [
            *self._before.get(index, []),
            str(self._mark),
            *CROSSREF_FILTERS,
            *unlink,
            *self._after.get(index, []),
        ]

    def _needed(self) -> bool:
        """Whether a file may have a reference that is not to an item of its own."""
        references = [{f"{kind.lower()}:{name}" for kind, name in _REFERENCE.findall(t)} for t in self._texts]
        if not any(references):
            return False
        declared = [identifiers_in_markdown(re.sub("@", " ", text)) for text in self._texts]
        for i, labels in enumerate(references):
            others = set().union(*declared[:i], *declared[i + 1 :])
            if any(label.startswith("sec:") or label not in declared[i] or label in others for label in labels):
                return True
        return False

    def _read(self, texts: list[str], joined: str = "") -> dict:
        """The texts of the files as one document of pandoc's JSON, with the document's metadata.

        ``joined`` is the text of the HTML export, for the automatic labels of the headings.
        """
        script = self._dir / "read.lua"
        script.write_text(_LUA_READ, encoding="utf-8")
        appendix = str(len(self._one.md_files_main))
        # Spaces for tabs, as pandoc does before it reads a file.
        blocks = [("", text.expandtabs(4)) for text in texts]
        document = {
            "pandoc-api-version": [1, 23],
            "meta": {},
            "blocks": [
                {"t": "CodeBlock", "c": [[identifier, [], []], text]}
                for identifier, text in [(appendix, joined.expandtabs(4)), *blocks]
            ],
        }
        return json.loads(
            pypandoc.convert_text(
                json.dumps(document),
                "json",
                format="json",
                extra_args=[*_MEMORY, f"--metadata-file={self._one.metadata_file}"],
                filters=[str(script)],
                verify_format=False,
            )
        )

    def _number_document(self) -> dict:
        """The document as pandoc's JSON, numbered as for the HTML export, without its plain paragraphs."""
        ast = self._read(self._texts, join_files(self._one))
        # Always, as Word letters the headings of the appendix also without chapter numbers in the captions.
        label_chapters(ast)
        ast["blocks"] = [block for block in ast["blocks"] if not _is_plain_paragraph(block)]
        return json.loads(
            pypandoc.convert_text(
                json.dumps(ast),
                "json",
                format="json",
                extra_args=[*_MEMORY, *crossref_args(getattr(self._one, "chapter_numbering", True))],
                filters=[*img_tag_filters(*self._texts), *CROSSREF_FILTERS],
                verify_format=False,
            )
        )

    def _collect(self, ast: dict) -> None:
        """Write a filter for each file with references to replace or headings they point at."""
        declared: dict[str, int] = {}
        headings: dict[str, tuple[int, str]] = {}
        used: dict[int, dict[str, list]] = {}
        current = 0
        for node in _walk(ast["blocks"]):
            if isinstance(node, dict):
                if node.get("t") in ("RawBlock", "RawInline"):
                    for index in _FILE_COMMENT.findall(node["c"][1]):
                        current = int(index)
                elif (position := _attribute(node, "paradoc-position")) is not None:
                    # The last of two headings with one label counts, as for pandoc-crossref.
                    headings[node["c"][1][0]] = (current, position)
                elif (key := _attribute(node, "paradoc-cite")) is not None:
                    used.setdefault(current, {})[key] = node["c"][1]
            elif len(node) == 3 and isinstance(node[0], str) and isinstance(node[1], list):  # attributes
                declared.setdefault(node[0], current)

        replacements: dict[int, list] = {}
        for index, citations in used.items():
            for key, inlines in citations.items():
                labels = {node["c"][2][0][1:] for node in _walk(inlines) if _is_reference(node)}
                if not any(label.startswith("sec:") or declared.get(label) != index for label in labels):
                    continue
                self.labels |= labels
                div = {"t": "Div", "c": [["", [], [["key", key]]], [{"t": "Plain", "c": _resolved(inlines)}]]}
                replacements.setdefault(index, []).append(div)

        marks: dict[int, dict[str, str]] = {}
        for label in self.labels & set(headings):
            index, position = headings[label]
            instruction = f"{_HEADING} {escape(json.dumps(label))}"
            run = f'<w:r><w:instrText xml:space="preserve">{instruction}</w:instrText></w:r>'
            marks.setdefault(index, {})[position] = run

        images = self._dir / "images.lua"
        images.write_text(_LUA_IMAGES, encoding="utf-8")
        for index in replacements.keys() | marks.keys():
            document = {
                "pandoc-api-version": ast["pandoc-api-version"],
                "meta": {},
                "blocks": replacements.get(index, []),
            }
            # In the script itself, as ASCII: on Windows, Lua opens no file whose path has other letters in it.
            table = ", ".join(f"[{position}] = {_lua_string(run)}" for position, run in marks.get(index, {}).items())
            script = self._dir / f"references-{index}.lua"
            script.write_text(
                f"local data = {_lua_string(json.dumps(document))}\nlocal marks = {{{table}}}\n{_LUA_REPLACE}",
                encoding="utf-8",
            )
            self._before[index] = [str(script)]
            if index in replacements:
                self._after[index] = [str(images)]


class _Bookmarks:
    """The bookmarks of the complete document that references point at, made where there is none yet."""

    def __init__(self, document, reference_helper):
        self._helper = reference_helper
        self._starts: dict[str, Any] = {}
        self._made: dict[str, str | None] = {}
        self._paired: set[str] = set()
        self._next_id = 1
        for start in document.element.body.iter(qn("w:bookmarkStart")):
            self._starts.setdefault(start.get(qn("w:name")), start)
            self._next_id = max(self._next_id, int(start.get(qn("w:id"))) + 1)
        for rel in document.part.rels.values():
            if rel.reltype == RT.FOOTNOTES:  # an id counts for the whole file
                for start in parse_xml(rel.target_part.blob).iter(qn("w:bookmarkStart")):
                    self._next_id = max(self._next_id, int(start.get(qn("w:id"))) + 1)
        self._headings: dict[str, Any] = {}
        for instruction in list(document.element.body.iter(qn("w:instrText"))):
            keyword, _, label = (instruction.text or "").strip().partition(" ")
            if keyword == _HEADING:
                run = instruction.getparent()
                self._headings.setdefault(json.loads(label), next(run.iterancestors(qn("w:p"))))
                run.getparent().remove(run)

    def caption(self, label: str) -> str | None:
        """The bookmark around "Figure 1.2" in the caption of a figure, table or equation."""
        kind, name = label.split(":", 1)
        items = {"fig": self._helper.figures, "tbl": self._helper.tables, "eq": self._helper.equations}[kind]
        item = items.get(name)
        start = self._starts.get(item.word_bookmark) if item else None
        if start is None:
            return None
        if item.word_bookmark not in self._paired:
            # Merging the files can leave the id of its end on another bookmark's end too: give the pair its own.
            self._paired.add(item.word_bookmark)
            for element in (start, self._end_of(start)):
                element.set(qn("w:id"), str(self._next_id))
            self._next_id += 1
        return item.word_bookmark

    @staticmethod
    def _end_of(start):
        """The end of a caption's bookmark, which holds no other one when this is called first."""
        return next(start.itersiblings(qn("w:bookmarkEnd")))

    def number(self, label: str) -> str | None:
        """The bookmark around only the number in a caption, or around the text of a heading."""
        if label not in self._made:
            self._made[label] = self._heading(label) if label.startswith("sec:") else self._caption_number(label)
        return self._made[label]

    def _heading(self, label: str) -> str | None:
        paragraph = self._headings.get(label)
        if paragraph is None:
            return None
        start, end, name = self._new()
        if paragraph.pPr is not None:
            paragraph.pPr.addnext(start)
        else:
            paragraph.insert(0, start)
        paragraph.append(end)
        return name

    def _caption_number(self, label: str) -> str | None:
        whole = self.caption(label)
        if whole is None:
            return None
        outer = self._starts[whole]
        word = next(outer.itersiblings(qn("w:r")))  # "Figure ", in one run with the field of the chapter number
        outer_end = self._end_of(outer)
        start, end, name = self._new()
        if word.find(qn("w:fldChar")) is not None:
            split_run(word, len(word.find(qn("w:t")).text))
        word.addnext(start)
        outer_end.addprevious(end)
        return name

    def _new(self) -> tuple[Any, Any, str]:
        name = self._helper._generate_word_bookmark()
        start, end = OxmlElement("w:bookmarkStart"), OxmlElement("w:bookmarkEnd")
        for element in (start, end):
            element.set(qn("w:id"), str(self._next_id))
        start.set(qn("w:name"), name)
        self._next_id += 1
        return start, end, name


def complete_fields(document, reference_helper) -> None:
    """Turn the placeholders in the text and the footnotes of the complete document into REF fields.

    Args:
        document: The merged Word document, its captions and headings in their final form
        reference_helper: The ReferenceHelper that knows the bookmarks of the captions
    """
    bookmarks = _Bookmarks(document, reference_helper)
    _complete(document.element.body, bookmarks)
    for rel in document.part.rels.values():
        if rel.reltype == RT.FOOTNOTES and _PLACEHOLDER.encode() in rel.target_part.blob:
            notes = parse_xml(rel.target_part.blob)
            _complete(notes, bookmarks)
            rel.target_part._blob = serialize_part_xml(notes)


def _complete(root, bookmarks: _Bookmarks) -> None:
    for instruction in list(root.iter(qn("w:instrText"))):
        keyword, _, arguments = (instruction.text or "").strip().partition(" ")
        if keyword != _PLACEHOLDER:
            continue
        label, number, number_only = json.loads(arguments)
        run = instruction.getparent()
        separator = run.getnext()
        result = separator.getnext()
        name = bookmarks.number(label) if number_only else bookmarks.caption(label)
        result.find(qn("w:t")).text = _shown(label, number, number_only)
        if name is None:
            logger.warning(f"[WordExporter] '{label}' has no number in Word - the reference to it is plain text")
            for part in (run.getprevious(), run, separator, result.getnext()):
                part.getparent().remove(part)
            continue
        # A heading's number: \n as its list gives it, \t without the word "Appendix".
        instruction.text = f" REF {name} \\n \\t \\h " if label.startswith("sec:") else f" REF {name} \\h "
