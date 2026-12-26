"""Names that mean something else in each markdown file.

The exports join the markdown files into one document, in which pandoc knows one footnote ``[^1]``, one link
definition ``[page]: ...`` and one numbered example ``(@item)`` of a name. Where several files define a name, each
file means its own.

Every file but one gets a name of its own there: a character that occurs nowhere in the document goes into the
name wherever the file's text may hold it, and out of what pandoc read. So it does not matter that this module
can't tell a name from code that looks like one: pandoc alone does, and whatever is not a name gets back its text.
"""

from __future__ import annotations

import itertools
import json
import re
import unicodedata
from collections import defaultdict
from typing import Any, Callable, Iterator, NamedTuple

import pypandoc

#: Pandoc drops these from a heading's id and counts them as no width, so that the columns of a table stay.
_WIDTHLESS = range(0xE0100, 0xE01F0)
#: Letters of rare scripts, for examples, whose names can hold nothing but letters and digits: first those as
#: wide as a Latin one.
_LETTERS = (range(0x12000, 0x1239A), range(0x13000, 0x1342F), range(0x16800, 0x16A39), range(0x20000, 0x2A6E0))

_LINK_NAME = r"(?:[^\[\]\\\n]|\n(?!\s*\n)|\\.|\[(?:[^\[\]\\\n]|\\.)*\])+"
#: What looks like a definition, by kind. Pandoc tells later whether it is.
_DEFINITIONS = {
    "note": re.compile(r"(?<!\w)\[\^([^\]\s]+)\]:"),
    "link": re.compile(rf"(?<!\w)\[(?!\^)({_LINK_NAME})\]:"),
    "example": re.compile(r"(?<!\w)\(?@((?:[-_]?[^\W_])+)[.)](?!\S)"),
}
#: What may precede a definition in its line (or in its cell or after an HTML tag): marks of quotes and lists.
_BEFORE_DEFINITION = re.compile(r"(?:[^\w\n]|\w+[.)]\s|\[\^[^\]\s]+\]:)*")
#: Not a name: an argument in brackets directly behind a LaTeX command, and the number of a macro's arguments.
_LATEX_ARGUMENTS = (
    r"\\[a-zA-Z]+\*?\[[^\[\]]*\]|\\[a-zA-Z]*(?:command|environment)\*?\s*(?:\{[^{}]*\}|\\[a-zA-Z]+)\s*\[\d\]"
)
#: The letters of a link's name that can take another character behind them: not those of a tag, an entity, a
#: LaTeX command or attributes.
_LINK_LETTERS = re.compile(r"<[^>]*>|&#?\w+;|\\[a-zA-Z]+|\{[^}]*\}|(?P<letter>[^\W_])")
#: What the text of one probe is read as, if its name is defined.
_PROBED = {"note": "Note", "link": "Link", "example": "Str"}


class _Name(NamedTuple):
    kind: str
    name: str


def join_with_own_names(texts: list[str], join: Callable[[list[str]], str]) -> tuple[str, str]:
    """``join(texts)`` as pandoc's input and the name of its format.

    It is that markdown as it is unless several texts define one name. Then it is what pandoc read, as JSON, in
    which the name means in each of these texts its own definition. In the others it means what it does without
    this: the last footnote or link definition, the first example.
    """
    names = _repeated(texts)
    if not names:
        return join(texts), "markdown"
    reader = _Reader(texts, join)
    ast, defined = reader.read(names)
    if defined != names:
        if not any(set(files) - {_shared(name, names[name])} for name, files in defined.items()):
            return join(texts), "markdown"  # no name with a second definition
        # Now with a name of its own in every file, which tells exactly who defines it.
        _, defined = reader.read(names, share=False)
        names = {name: files for name, files in defined.items() if len(files) > 1}
        if not names:
            return join(texts), "markdown"
        ast, _ = reader.read(names)
    return json.dumps(ast, ensure_ascii=False), "json"


def _repeated(texts: list[str]) -> dict[_Name, list[int]]:
    """The names that several texts seem to define, with the indices of these."""
    files: dict[_Name, list[int]] = defaultdict(list)
    for i, text in enumerate(texts):
        found = set()
        for kind, pattern in _DEFINITIONS.items():
            if ("@" if kind == "example" else "]:") not in text:
                continue
            for m in pattern.finditer(text):
                before = re.split("[|>]", text[text.rfind("\n", 0, m.start()) + 1 : m.start()])[-1]
                if _BEFORE_DEFINITION.fullmatch(before):
                    found.add(_Name(kind, _link_key(m[1]) if kind == "link" else m[1]))
        for name in found:
            files[name].append(i)
    return {name: indices for name, indices in files.items() if len(indices) > 1}


def _link_key(name: str) -> str:
    """The name as pandoc compares it. It may go on in the next line of a block quote."""
    return " ".join(re.sub(r"\n[\s>]*", " ", name).lower().split())


def _shared(name: _Name, files: list[int]) -> int:
    """Which of the ``files`` keeps the name as it is, for the files without a definition: the one whose
    definition pandoc takes for all."""
    return files[0] if name.kind == "example" else files[-1]


class _Reader:
    """Reads the joined texts with other names in some of them."""

    def __init__(self, texts: list[str], join: Callable[[list[str]], str]) -> None:
        self._texts = texts
        self._join = join
        used = set().union(*texts)
        self._widthless = [chr(c) for c in _WIDTHLESS if chr(c) not in used]
        self._letters = (
            chr(c) for c in itertools.chain(*_LETTERS) if chr(c) not in used and unicodedata.category(chr(c)) == "Lo"
        )
        #: The letter for the last one of an example's name, by the text's index and that one.
        self._letter_for: dict[tuple[int, str], str] = {}

    def read(self, names: dict[_Name, list[int]], share: bool = True) -> tuple[dict, dict[_Name, list[int]]]:
        """Pandoc's JSON, and who of ``names`` really defines each. With ``share`` one file keeps the name."""
        own: dict[int, list[_Name]] = defaultdict(list)
        probes = []
        for name, files in names.items():
            for i in files:
                renamed = not (share and i == _shared(name, files))
                if renamed:
                    own[i].append(name)
                text = {"note": f"[^{name.name}]", "link": f"[{name.name}]", "example": f"@{name.name}"}[name.kind]
                probes.append((name, i, renamed, self._rename(text, i, [name]) if renamed else text))
        texts = [self._rename(text, i, own[i]) if i in own else text for i, text in enumerate(self._texts)]
        ast = self._parse("\n\n".join([self._join(texts), *(probe[-1] for probe in probes)]) + "\n")

        blocks = ast["blocks"]
        while blocks and blocks[-1]["t"] == "Div":  # one that the document does not close
            blocks = blocks[-1]["c"][1]
        answers = blocks[-len(probes) :]
        if len(answers) < len(probes) or any(block["t"] != "Para" for block in answers):
            return ast, {}
        del blocks[-len(probes) :]
        defined: dict[_Name, list[int]] = defaultdict(list)
        for (name, i, renamed, _), answer in zip(probes, answers):
            if [item["t"] for item in answer["c"]] != [_PROBED[name.kind]]:
                continue
            # A heading's title is a link's name too, but never with a character of ours.
            if name.kind == "link" and not renamed and answer["c"][0]["c"][2][0].startswith("#"):
                continue
            defined[name].append(i)
        return ast, dict(defined)

    def _rename(self, text: str, index: int, names: list[_Name]) -> str:
        """``text`` with other ``names``, wherever it may hold them."""
        by_kind: dict[str, list[str]] = defaultdict(list)
        for name in names:
            by_kind[name.kind].append(name.name)
        mark = ""
        number = index
        while not mark or number:
            number, digit = divmod(number, len(self._widthless))
            mark += self._widthless[digit]

        if by_kind["note"]:
            text = re.sub(rf"\[\^(?:{_any_of(by_kind['note'])})(?=\])", lambda m: m[0] + mark, text)
        if by_kind["link"]:
            words = [r"\s+(?:>\s*)*".join(map(re.escape, name.split())) for name in by_kind["link"]]
            pattern = rf"{_LATEX_ARGUMENTS}|\[\s*(?P<name>{'|'.join(words)})\s*\]"
            text = re.sub(pattern, lambda m: _with_mark(m, mark), text, flags=re.IGNORECASE)
        if by_kind["example"]:
            # Not the start of a longer key of a citation.
            pattern = rf"@(?:{_any_of(by_kind['example'])})(?!\w|[-:.#$%&+?<>~/]\w)"
            text = re.sub(pattern, lambda m: m[0][:-1] + self._letter(index, m[0][-1]), text)
        return text

    def _letter(self, index: int, letter: str) -> str:
        if (index, letter) not in self._letter_for:
            self._letter_for[index, letter] = next(self._letters)
        return self._letter_for[index, letter]

    def _parse(self, text: str) -> dict:
        """Pandoc's JSON of the text, without the characters of the names."""
        read = read_markdown(text)
        letters = {new: old for (_, old), new in self._letter_for.items()}
        if letters:
            ast = json.loads(read)
            if any(not letters.keys().isdisjoint(header["c"][1][0]) for header in _elements(ast["blocks"], "Header")):
                self._restore_ids(ast)
                read = json.dumps(ast, ensure_ascii=False, separators=(",", ":"))
        only_mark = rf'\{{"t":"Str","c":"[{"".join(self._widthless)}]+"\}}'
        read = re.sub(f"{only_mark},|,?{only_mark}", "", read)
        return json.loads(read.translate(str.maketrans({**letters, **dict.fromkeys(self._widthless)})))

    def _restore_ids(self, ast: dict) -> None:
        """Give the headings the ids they have without other names: pandoc numbers equal ones, and with a letter
        of ours they are not equal."""
        plain = json.loads(read_markdown(self._join(self._texts)))
        ids = {}
        for header, plain_header in zip(_elements(ast["blocks"], "Header"), _elements(plain["blocks"], "Header")):
            ids["#" + header["c"][1][0]] = "#" + plain_header["c"][1][0]
            header["c"][1][0] = plain_header["c"][1][0]
        for link in _elements(ast["blocks"], "Link"):
            link["c"][2][0] = ids.get(link["c"][2][0], link["c"][2][0])


def _any_of(names: list[str]) -> str:
    return "|".join(map(re.escape, names))


def _with_mark(m: re.Match, mark: str) -> str:
    """The match of a link's name in brackets with ``mark`` behind the name's last letter."""
    if m["name"] is None:
        return m[0]
    ends = [letter.end("letter") for letter in _LINK_LETTERS.finditer(m["name"]) if letter["letter"]]
    at = m.start("name") - m.start() + (ends[-1] if ends else len(m["name"]))
    return m[0][:at] + mark + m[0][at:]


def read_markdown(text: str) -> str:
    """Pandoc's JSON of a markdown text."""
    # Without verify_format, which starts pandoc once more only to list its formats.
    return pypandoc.convert_text(
        text, "json", format="markdown", extra_args=["+RTS", "-K64m", "-RTS"], verify_format=False
    )


def _elements(node: Any, kind: str) -> Iterator[dict]:
    """The elements of a ``kind`` under ``node`` of pandoc's JSON, in document order."""
    if isinstance(node, dict):
        if node.get("t") == kind:
            yield node
        yield from _elements(node.get("c"), kind)
    elif isinstance(node, list):
        for item in node:
            yield from _elements(item, kind)
