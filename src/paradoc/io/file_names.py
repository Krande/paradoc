"""Names that mean something else in each markdown file.

The exports join the markdown files into one document, in which pandoc knows one footnote ``[^1]``, one link
definition ``[page]: ...`` and one numbered example ``(@item)`` of a name. Where several files define a name, each
file means its own.

Every file but one gets a name of its own there: a character that occurs nowhere in the document goes into the
name wherever the file's text may hold it, and out of what pandoc read. So it does not matter that this module
can't tell a name from code that looks like one: pandoc alone does, and whatever is not a name gets back its text.

A heading's title or a link's name can hold such a name, as in ``[Using [page]]``. Pandoc compares them as they are
written, so every way they are written now gets a definition that leads to where pandoc leads it without other names.
"""

from __future__ import annotations

import itertools
import json
import re
import unicodedata
from collections import defaultdict
from typing import Any, Callable, Iterable, Iterator, NamedTuple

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
#: Brackets, but for escaped ones and (in the second) those in code, and the ends of paragraphs.
_BRACKETS = (
    re.compile(r"\\.|[\[\]]|\n[\s>]*\n"),
    re.compile(r"\\.|(?<!`)(`+)(?!`)(?:(?!\n\s*\n).)+?(?<!`)\1(?!`)|[\[\]]|\n[\s>]*\n", re.DOTALL),
)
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
    return _one_line(name).lower()


def _one_line(text: str) -> str:
    return " ".join(re.sub(r"\n[\s>]*", " ", text).split())


def _in_brackets(text: str) -> list[tuple[str, bool]]:
    """What stands in brackets, in one line, and whether a colon follows, as after a definition's name."""
    found = set()
    for pattern in _BRACKETS:
        starts: list[int] = []
        for m in pattern.finditer(text):
            if m[0] == "[":
                starts.append(m.end())
            elif m[0] == "]" and starts:
                found.add((starts.pop(), m.start()))
            elif m[0][0] == "\n":
                starts.clear()
    return [(_one_line(text[start:end]), text.startswith(":", end + 1)) for start, end in sorted(found)]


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
        #: What the target of a definition of ours begins with.
        self._target = "#" + next(self._letters)
        #: The last answer of :meth:`_read_plain`, with what it was asked.
        self._plain: tuple[list[str], tuple] | None = None

    def read(self, names: dict[_Name, list[int]], share: bool = True) -> tuple[dict, dict[_Name, list[int]]]:
        """Pandoc's JSON, and who of ``names`` really defines each. With ``share`` one file keeps the name."""
        own: dict[int, list[_Name]] = defaultdict(list)
        for name, files in names.items():
            for i in files:
                if not (share and i == _shared(name, files)):
                    own[i].append(name)
        texts = [self._rename(text, i, own[i]) if i in own else text for i, text in enumerate(self._texts)]
        probes = []
        for name, files in names.items():
            text = {"note": f"[^{name.name}]", "link": f"[{name.name}]", "example": f"@{name.name}"}[name.kind]
            held = _held(text, names)
            probes += [(name, i, self._rename(text, i, [n for n in own.get(i, ()) if n in held])) for i in files]
        ends = [probe[-1] for probe in probes]

        # Who defines a name shows without these.
        uses = self._uses(names, own) if share else {}
        plain = self._read_plain(uses) if any(uses.values()) else None
        ast = self._parse(texts, uses, plain, ends)
        if share and self._has_letter_in_id(ast):
            # Pandoc numbers equal ids, and with a letter of ours they are not equal.
            plain = plain or self._read_plain(uses)
            ids, targets = plain
            changed = {f"#{new}" for old, new in zip(_headers(ast), ids) if old["c"][1][0] != new}
            moved = [use for use, link in targets.items() if link[2][0] in changed and not uses[use]]
            if moved:  # titles that lead to one of these headings
                uses.update((use, {use}) for use in moved)
                ast = self._parse(texts, uses, plain, ends)
            # A target with a letter of ours is a title's; one without may be what the author wrote.
            leads = {}
            for header, plain_id in zip(_headers(ast), ids):
                if not self._letters_used().isdisjoint(header["c"][1][0]):
                    leads["#" + header["c"][1][0]] = f"#{plain_id}"
                header["c"][1][0] = plain_id
            for node in _elements(ast, "Link", "Image"):
                node["c"][2][0] = leads.get(node["c"][2][0], node["c"][2][0])
        ast = self._without_characters(ast)

        answers = _take_last(ast, len(probes))
        if len(answers) < len(probes) or any(block["t"] != "Para" for block in answers):
            return ast, {}
        defined: dict[_Name, list[int]] = defaultdict(list)
        for (name, i, _), answer in zip(probes, answers):
            if [item["t"] for item in answer["c"]] != [_PROBED[name.kind]]:
                continue
            # A heading's title is a link's name too, but never with a character of ours.
            if name.kind == "link" and name not in own.get(i, ()) and answer["c"][0]["c"][2][0].startswith("#"):
                continue
            defined[name].append(i)
        return ast, dict(defined)

    def _uses(self, names: dict[_Name, list[int]], own: dict[int, list[_Name]]) -> dict[str, set[str]]:
        """What stands in brackets and may be a heading's title or a link's name, with the ways the files that do not
        define it themselves write it now, if it holds one of ``names``."""
        files: dict[str, set[int]] = defaultdict(set)
        in_brackets: dict[str, int] = defaultdict(int)
        definitions = set()
        # An example's name changes the ids of headings, which any title can lead to.
        every = any(name.kind == "example" for name in names)
        for i, text in enumerate(self._texts):
            for use, is_definition in _in_brackets(text):
                if use and use[0] != "^" and (every or "[" in use or "@" in use):
                    files[use].add(i)
                    in_brackets[use.lower()] += 1
                    if is_definition:
                        definitions.add(use.lower())
        if not files:
            return {}
        text = _link_key("\n\n".join(self._texts))
        uses = {}
        for use, indices in files.items():
            key = use.lower()
            if key not in definitions and text.count(key) <= in_brackets[key]:
                continue  # it stands nowhere else, so it leads nowhere
            uses[use] = set()
            text_of_link = f"[{use}]"
            held = _held(text_of_link, names) - {_Name("link", key)}
            if self._rename(text_of_link, 0, list(held)) == text_of_link:
                continue  # written the same in every file, or a name of its own in those that define it
            defining = names.get(_Name("link", key), ())
            held.add(_Name("link", key))
            written = {
                i: self._rename(text_of_link, i, [name for name in own.get(i, ()) if name in held])[1:-1]
                for i in indices.union(defining)
            }
            uses[use] = {written[i] for i in indices.difference(defining)} - {written[i] for i in defining}
        return uses

    def _read_plain(self, uses: dict[str, set[str]]) -> tuple[list[str], dict[str, list]]:
        """Without other names, the ids of the headings, and the link that each of ``uses`` gives, if it does."""
        if self._plain and self._plain[0] == list(uses):
            return self._plain[1]
        probes = [f"[x][{use}]" for use in uses]
        # Quiet, as the names defined twice are none to warn of.
        ast = json.loads(read_markdown("\n\n".join([self._join(self._texts), *probes]) + "\n", "--quiet"))
        answers = _take_last(ast, len(probes))
        targets = {}
        if len(answers) == len(probes):
            for use, answer in zip(uses, answers):
                if answer["t"] == "Para" and [item["t"] for item in answer["c"]] == ["Link"]:
                    targets[use] = answer["c"][0]["c"]
        self._plain = list(uses), ([header["c"][1][0] for header in _headers(ast)], targets)
        return self._plain[1]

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

        if by_kind["link"]:
            words = [r"\s+(?:>\s*)*".join(map(re.escape, name.split())) for name in by_kind["link"]]
            pattern = rf"{_LATEX_ARGUMENTS}|\[\s*(?P<name>{'|'.join(words)})\s*\]"
            # A name that holds brackets gets a mark that no name in these gets, nor a heading's title with them.
            longer = mark + self._widthless[0]
            text = re.sub(
                pattern,
                lambda m: _with_mark(m, longer if m["name"] and "[" in m["name"] else mark),
                text,
                flags=re.IGNORECASE,
            )
        if by_kind["note"]:
            text = re.sub(rf"\[\^(?:{_any_of(by_kind['note'])})(?=\])", lambda m: m[0] + mark, text)
        if by_kind["example"]:
            # Not the start of a longer key of a citation.
            pattern = rf"@(?:{_any_of(by_kind['example'])})(?!\w|[-:.#$%&+?<>~/]\w)"
            text = re.sub(pattern, lambda m: m[0][:-1] + self._letter(index, m[0][-1]), text)
        return text

    def _letter(self, index: int, letter: str) -> str:
        if (index, letter) not in self._letter_for:
            self._letter_for[index, letter] = next(self._letters)
        return self._letter_for[index, letter]

    def _parse(self, texts: list[str], uses: dict[str, set[str]], plain: tuple | None, ends: list[str]) -> dict:
        """What pandoc reads of the ``texts`` and the paragraphs at the ``ends``, with definitions that lead ``uses``
        where they lead in the ``plain`` text."""
        links = list(plain[1].items()) if plain else []
        # Pandoc reads the name of a definition as that of a link, so none of these stays as text.
        definitions = [f"[{name}]: {self._target}{i}" for i, (use, _) in enumerate(links) for name in sorted(uses[use])]
        ast = json.loads(read_markdown("\n\n".join([self._join(texts), *definitions, *ends]) + "\n"))
        if definitions:
            for node in _elements(ast, "Link", "Image"):
                if node["c"][2][0].startswith(self._target):
                    _, (attributes, _, target) = links[int(node["c"][2][0][len(self._target) :])]
                    node["c"][0], node["c"][2] = attributes, target
        return ast

    def _has_letter_in_id(self, ast: dict) -> bool:
        letters = self._letters_used()
        return bool(letters) and any(not letters.isdisjoint(header["c"][1][0]) for header in _headers(ast))

    def _letters_used(self) -> set[str]:
        return set(self._letter_for.values())

    def _without_characters(self, ast: dict) -> dict:
        """``ast`` with the names as they were."""
        read = json.dumps(ast, ensure_ascii=False, separators=(",", ":"))
        letters = {new: old for (_, old), new in self._letter_for.items()}
        only_mark = rf'\{{"t":"Str","c":"[{"".join(self._widthless)}]+"\}}'
        read = re.sub(f"{only_mark},|,?{only_mark}", "", read)
        return json.loads(read.translate(str.maketrans({**letters, **dict.fromkeys(self._widthless)})))


def _held(text: str, names: Iterable[_Name]) -> set[_Name]:
    """Those of ``names`` that ``text`` may hold."""
    lower = text.lower()
    return {name for name in names if name.name.lower() in lower}


def _any_of(names: list[str]) -> str:
    return "|".join(map(re.escape, names))


def _with_mark(m: re.Match, mark: str) -> str:
    """The match of a link's name in brackets with ``mark`` behind the name's last letter."""
    if m["name"] is None:
        return m[0]
    ends = [letter.end("letter") for letter in _LINK_LETTERS.finditer(m["name"]) if letter["letter"]]
    at = m.start("name") - m.start() + (ends[-1] if ends else len(m["name"]))
    return m[0][:at] + mark + m[0][at:]


def read_markdown(text: str, *options: str) -> str:
    """Pandoc's JSON of a markdown text."""
    # Without verify_format, which starts pandoc once more only to list its formats.
    return pypandoc.convert_text(
        text, "json", format="markdown", extra_args=["+RTS", "-K64m", "-RTS", *options], verify_format=False
    )


def _take_last(ast: dict, count: int) -> list[dict]:
    """Take the last ``count`` blocks out of the document."""
    blocks = ast["blocks"]
    while blocks and blocks[-1]["t"] == "Div":  # one that the document does not close
        blocks = blocks[-1]["c"][1]
    start = max(len(blocks) - count, 0)
    taken = blocks[start:]
    del blocks[start:]
    return taken


def _headers(ast: dict) -> Iterator[dict]:
    """The headings, without those in footnotes, which need not be the same with other names."""
    return _elements(ast["blocks"], "Header", without="Note")


def _elements(node: Any, *kinds: str, without: str = "") -> Iterator[dict]:
    """The elements of these ``kinds`` under ``node`` of pandoc's JSON, in document order."""
    if isinstance(node, dict):
        if node.get("t") in kinds:
            yield node
        node = [] if without and node.get("t") == without else list(node.values())
    if isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                yield from _elements(item, *kinds, without=without)
