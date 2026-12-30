"""Tells the ``$`` that opens maths from the one of a ``${ name }``: the one place that decides it.

Everything that looks for references goes through :func:`read_dollars`. It reads a text once from left to right,
as pandoc does: code, comments and raw TeX are passed over, and maths ends within its paragraph (or table cell, or
list item). Three things differ from pandoc, which knows no references:

* a ``$`` directly followed by a brace closes no maths, so ``$m=${a}$`` is one formula with a reference in it. A
  ``$$`` does, ``$$m$${#eq:m}``, unless both it and the opening one are prices: ``$${ a } to $${ b }``;
* ``${ a }$`` is a reference, by the space after its brace, and so is ``${a} + b$``, which could be either;
* maths that starts with a brace holds no reference in that brace: ``${a}$``, ``$${a}$$``, ``${{x}}$``. But
  ``${a:.1f}$`` is a reference: only a bare name can be a formula too.

Every search is a lookup in a sorted list of positions, so the time grows with the length of the text only.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable

_TOKEN_RE = re.compile(r"\\begin\{(?P<env>[^{}\n]*)\}|\\[A-Za-z]+\*?|\\.|<!--|\$|(?<=\}\})\{(?=tbl:|plt:)", re.DOTALL)
_END_RE = re.compile(r"\\end\{([^{}\n]*)\}")
_DOLLAR_RE = re.compile(r"\\.|\$", re.DOTALL)
_BRACE_RE = re.compile(r"\\.|[{}]", re.DOTALL)
_GROUP_RE = re.compile(r"(?:[ \t]+(?=\{))?([{\[])")
_TEXT_COMMAND_RE = re.compile(r"\\text[ \t]*(?=\{)")

# Where text ends for pandoc, so that no maths goes on behind it.
_BLANK_RE = re.compile(r"\n(?:[ \t>]*\n)+")
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|li|tr|t[dh]|h[1-6])\b", re.IGNORECASE)
_PIPE_RE = re.compile(r"(?:(?<=\s)|^)\|(?=\s|$)")
_BAR_RE = re.compile(r"\\.|\|")
_TABLE_LINE_RE = re.compile(r"[ \t>]*[|+:-][-|+:= \t]*")
_COLUMNS_LINE_RE = re.compile(r" *-+(?: +-+)* *")
_ITEM_RE = re.compile(r"[ \t>]*(?:[-*+]|\(?(?:\d+|[A-Za-z]|#)[.)]|\(?@[\w-]*\))[ \t]")
_BLOCK_LINE_RE = re.compile(r"[ \t>]*(?:[:~][ \t]|:::|\[[^\]\n]+\]:|Table:)")
_DEFINITION_RE = re.compile(r"[ \t]*\[[^\]\n^][^\]\n]*\]:")
_YAML_KEY_RE = re.compile(r"[ \t]*(?:-[ \t]+)*[\w-]+:(?:[ \t]|$)")


@dataclass(frozen=True)
class Braces:
    """A ``${...}`` that is not the start of maths, at ``text[start:end]``."""

    start: int
    end: int
    parsed: Any  # what `parse` made of the text in the braces, None if it is no reference
    error: Exception | None  # why it is none
    in_maths: bool = False
    #: In a comment or raw TeX, which the text does not show.
    hidden: bool = False
    #: Could as well be the start of a formula: `${a} + b$`, `$5 and ${a}$`. Without a value it is one.
    doubtful: bool = False
    #: Follows a dollar sign of the text: `$${ a }`.
    after_dollar: bool = False
    #: In a table whose columns are positions in the line, so its text must keep its length.
    fixed_width: bool = False


@dataclass(frozen=True)
class Dollars:
    braces: list[Braces]
    #: Positions of the braces that maths starts with, behind its `$` or `$$`.
    maths_starts: list[int]


class Use(Enum):
    """What the text in the braces of a ``${...}`` can be where maths is possible."""

    MATHS = 1  # no reference that works
    EITHER = 2  # a bare name
    REFERENCE = 3  # a name with more to it, which no formula has


class _In(Enum):
    TEXT = 1
    MATHS = 2
    OTHER = 3  # a comment or raw TeX: a reference is one there, and a dollar opens nothing
    OPTIONS = 4  # those of a `{{__name__}}{tbl:...}`: the same, but the text shows them if they are left


def read_dollars(text: str, code: Iterable[tuple[int, int]], parse: Callable[[str, int], tuple[Any, Use]]) -> Dollars:
    """Find each ``${...}`` of ``text`` outside the spans ``code``, and the maths that starts with a brace.

    ``parse(body, position)`` gives what the text in the braces refers to, or raises if it is no reference, and
    whether that can work at all: what can't is maths wherever maths is possible.
    """
    if "$" not in text:
        return Dollars([], [])
    return _Reader(text, code, parse).read()


class _Positions:
    """Sorted positions; ``next(pos)`` is the first one at ``pos`` or behind it, or the end of the text."""

    def __init__(self, positions: Iterable[int], end: int) -> None:
        self._positions = list(positions)
        self._end = end

    def next(self, pos: int) -> int:
        i = bisect_left(self._positions, pos)
        return self._positions[i] if i < len(self._positions) else self._end


class _Spans:
    """Spans of the text, made disjoint; ``end(pos)`` is the end of the one that holds ``pos``, or None."""

    def __init__(self, spans: Iterable[tuple[int, int]]) -> None:
        self.starts: list[int] = []
        self._ends: list[int] = []
        for start, end in sorted(spans):
            if self._ends and start < self._ends[-1]:
                self._ends[-1] = max(end, self._ends[-1])
            else:
                self.starts.append(start)
                self._ends.append(end)

    def find(self, pos: int) -> tuple[int, int] | None:
        i = bisect_right(self.starts, pos) - 1
        return (self.starts[i], self._ends[i]) if i >= 0 and pos < self._ends[i] else None

    def end(self, pos: int) -> int | None:
        span = self.find(pos)
        return span[1] if span else None


class _Reader:
    def __init__(
        self, text: str, code: Iterable[tuple[int, int]], parse: Callable[[str, int], tuple[Any, Use]]
    ) -> None:
        self.text = text
        self.size = size = len(text)
        self.code = _Spans(code)
        self.comments = _Spans(self._find_comments())
        breaks, self.fixed, bars = _find_breaks(text)
        self.bars = _Positions((pos for pos in bars if self.code.end(pos) is None), size)
        breaks += [pos for span in zip(self.code.starts, self.code._ends) for pos in span if "\n" in text[slice(*span)]]
        self.breaks = _Positions(sorted(set(breaks)), size)

        self._matching: dict[int, int] | None = None
        self.text_groups = _Spans(
            (m.end(), self.matching.get(m.end(), m.end()) + 1) for m in _TEXT_COMMAND_RE.finditer(text)
        )
        self.options = _Spans(
            (m.start(), self.matching[m.start()] + 1)
            for m in re.finditer(r"(?<=\}\})\{(?=tbl:|plt:)", text)
            if m.start() in self.matching
        )
        self.brackets = _Positions((m.start() for m in re.finditer(r"\]", text)), size)
        self.env_ends: dict[str, list[int]] = {}
        for m in _END_RE.finditer(text):
            self.env_ends.setdefault(m.group(1), []).append(m.end())

        dollars = [
            m.start()
            for m in _DOLLAR_RE.finditer(text)
            if m.group() == "$" and not any(s.find(m.start()) for s in (self.code, self.comments, self.options))
        ]
        lone = [pos for pos in dollars if not text.startswith("{", pos + 1)]
        self.closers = _Positions(lone, size)
        opened = [m.start() for m in re.finditer(r"\$\{", text)]
        self.opened = _Positions(opened, size)
        closing = _Positions((m.start() for m in re.finditer(r"\}", text)), size)
        self.bodies: dict[int, tuple[int, Any, Use, Exception | None]] = {}
        for pos in opened:
            close = closing.next(pos)
            # Without a brace of its own in this paragraph it is plain text.
            if close >= min(self.breaks.next(pos + 1), self.opened.next(pos + 2)) or self.code.end(pos) is not None:
                continue
            try:
                parsed, use = parse(text[pos + 2 : close], pos)
                self.bodies[pos] = (close + 1, parsed, use, None)
            except (ValueError, RecursionError, MemoryError) as exc:
                self.bodies[pos] = (close + 1, None, Use.MATHS, exc)
        doubles = [pos for pos in lone if text.startswith("$", pos + 1)]
        self.double_closers = _Positions(doubles, size)
        self.double_closers_of_price = _Positions((pos for pos in doubles if not self._is_price(pos)), size)
        # `$5 and ${x+1}$`: the second dollar opens maths, so the first one has none to open.
        self.stops = _Positions(
            (
                pos
                for pos in opened
                if (pos not in self.bodies or self.bodies[pos][2] is Use.MATHS)
                and text[pos - 1 : pos].isspace()
                and not text[pos + 2 : pos + 3].isspace()
            ),
            size,
        )

    def _is_price(self, start: int) -> bool:
        """Whether a reference, if maybe a broken one, directly follows the first dollar of the ``$$`` at ``start``."""
        if start + 1 not in self.bodies:
            return False
        end, _, use, _ = self.bodies[start + 1]
        body = self.text[start + 3 : end - 1]
        # Broken, and yet no `{x+1}` or `{#eq:x}`.
        return use is not Use.MATHS or (body[:1].isspace() and body.lstrip()[:1].isidentifier())

    @property
    def matching(self) -> dict[int, int]:
        """The closing brace of each opening one."""
        if self._matching is None:
            self._matching = {}
            stack: list[int] = []
            for m in _BRACE_RE.finditer(self.text):
                if m.group() == "{":
                    stack.append(m.start())
                elif m.group() == "}" and stack:
                    self._matching[stack.pop()] = m.start()
        return self._matching

    def _find_comments(self) -> list[tuple[int, int]]:
        spans = []
        pos = self.text.find("<!--")
        while pos != -1:
            if (end := self.code.end(pos)) is None:
                end = self.text.find("-->", pos + 4) + 3
                if end == 2:
                    break
                spans.append((pos, end))
            pos = self.text.find("<!--", end)
        return spans

    def _raw_tex_end(self, m: re.Match) -> int | None:
        """The end of the raw TeX that the command ``m`` starts: an environment, or a command with arguments."""
        if m.group("env") is not None:
            ends = self.env_ends.get(m.group("env"), [])
            i = bisect_right(ends, m.end())
            return ends[i] if i < len(ends) else None
        pos, limit = m.end(), self.breaks.next(m.end())
        while (group := _GROUP_RE.match(self.text, pos)) is not None:
            start = group.start(1)
            end = self.matching.get(start, self.size) if group.group(1) == "{" else self.brackets.next(start)
            if end >= limit:
                break
            pos = end + 1
        return pos if pos > m.end() else None

    def _closer(self, start: int, limit: int) -> int | None:
        """The ``$`` that closes the maths which the one at ``start`` opens, if pandoc reads it as maths."""
        limit = min(limit, self.breaks.next(start + 1))
        if self.text[start + 1 : start + 2].isdigit():  # `|$5|`: an amount ends with its table cell
            limit = min(limit, self.bars.next(start + 1))
        pos = self.closers.next(start + 2)
        own = self.text_groups.find(start)
        while pos < limit and (group := self.text_groups.find(pos)) not in (None, own):
            pos = self.closers.next(group[1])
        if pos >= limit or self.stops.next(start + 2) < pos:
            return None
        if self.text[pos - 1].isspace() or self.text[pos + 1 : pos + 2] in tuple("0123456789"):
            return None
        return pos

    def read(self) -> Dollars:
        text = self.text
        braces: list[Braces] = []
        maths_starts: list[int] = []
        # What is still to read: maths and its like put what is behind them here, and are read first.
        todo = [(0, self.size, _In.TEXT, False)]
        while todo:
            pos, limit, where, after_digit = todo.pop()

            def enter(start: int, end: int, behind: int, inside: _In) -> None:
                todo.append((behind, limit, where, after_digit))
                todo.append((start, end, inside, text[start - 1 : start] == "$" and text[start].isdigit()))

            while (m := _TOKEN_RE.search(text, pos, limit)) is not None:
                start, pos = m.span()
                if (end := self.code.end(start)) is not None:
                    pos = end
                elif m.group() == "<!--":
                    end = self.comments.end(start)
                    if where is _In.TEXT and end is not None:
                        enter(pos, end, end, _In.OTHER)
                        break
                elif text[start] == "{":
                    end = self.options.end(start)
                    if where is _In.TEXT and end is not None and end <= limit:
                        enter(pos, end, end, _In.OPTIONS)
                        break
                elif text[start] == "\\":
                    end = self._raw_tex_end(m) if where is _In.TEXT and m.group()[1].isalpha() else None
                    if end is not None:
                        enter(pos, end, end, _In.OTHER)
                        break
                elif where in (_In.OTHER, _In.OPTIONS):
                    if start in self.bodies:
                        end, parsed, use, error = self.bodies[start]
                        if use is Use.MATHS and self._closer(start, limit) is not None:
                            maths_starts.append(start + 1)
                            continue
                        braces.append(Braces(start, end, parsed, error, hidden=where is _In.OTHER))
                        pos = end
                else:
                    after_dollar = False
                    if text.startswith("$$", start) and start + 2 < limit:
                        closers = self.double_closers_of_price if self._is_price(start) else self.double_closers
                        close = closers.next(start + 3)
                        if close < min(limit, self.breaks.next(start + 1)):
                            inside = start + 2
                            if text[inside] == "{":
                                maths_starts.append(inside)
                                inside += 1
                            enter(inside, close, close + 2, _In.MATHS)
                            break
                        if text[start + 2] == "{":
                            start += 1
                            after_dollar = True
                        else:
                            close = self._closer(start, limit)
                            pos = start + 2
                            if close is not None:
                                enter(pos, close, close + 1, _In.MATHS)
                                break
                            continue

                    close = self._closer(start, limit)
                    if after_dollar and close is not None and text.startswith("${", close + 1):
                        close = None  # the next price: `$${ a }/$${ b }`
                    if not text.startswith("{", start + 1):
                        if close is not None and not text[start + 1].isspace():
                            enter(start + 1, close, close + 1, _In.MATHS)
                            break
                        continue

                    end, parsed, use, error = self.bodies.get(start, (start + 2, None, Use.MATHS, None))
                    tight = use is Use.EITHER and not text[start + 2 : start + 3].isspace()
                    if close is not None and (
                        use is Use.MATHS
                        or (tight and not after_dollar and (end == close or text[end : end + 1] in ("^", "_")))
                    ):
                        maths_starts.append(start + 1)
                        enter(start + 2, close, close + 1, _In.MATHS)
                        break
                    pos = end
                    if start not in self.bodies:
                        continue
                    doubtful = tight and close is not None and self.opened.next(end) > close
                    if tight and after_digit and end == limit and text[start - 1].isspace():
                        doubtful = not text.startswith("$$", limit)
                    braces.append(
                        Braces(
                            start,
                            end,
                            parsed,
                            error,
                            in_maths=where is _In.MATHS,
                            doubtful=doubtful,
                            after_dollar=after_dollar,
                            fixed_width=self.fixed.end(start) is not None,
                        )
                    )
        braces.sort(key=lambda b: b.start)
        return Dollars(braces, sorted(maths_starts))


def _find_breaks(text: str) -> tuple[list[int], _Spans, list[int]]:
    """Where a paragraph, a list item, a table cell or the like ends; the tables with fixed columns; the bars of tables.

    Only a bar between spaces surely ends a cell: one in maths, `$|x|$`, does not.
    """
    breaks = [m.start() for m in _BLOCK_TAG_RE.finditer(text)]
    fixed: list[tuple[int, int]] = []
    bars: list[int] = []
    start = 0
    for blank in [*_BLANK_RE.finditer(text), None]:
        end = blank.start() if blank else len(text)
        breaks.append(end)
        if "$" in text[start:end]:
            _find_breaks_in_paragraph(text, start, end, breaks, fixed, bars)
        start = blank.end() if blank else end
    return breaks, _Spans(fixed), bars


def _find_breaks_in_paragraph(text: str, start: int, end: int, breaks: list[int], fixed: list, bars: list[int]) -> None:
    lines = text[start:end].split("\n")
    first = lines[0]
    rules = [line for line in lines if "--" in line or "==" in line or "|" in line]
    grid = any("+" in line and _TABLE_LINE_RE.fullmatch(line) and ("-" in line or "=" in line) for line in rules)
    piped = grid or any("|" in line and "-" in line and _TABLE_LINE_RE.fullmatch(line) for line in rules)
    columns = any(re.search(r"- +-", line) and _COLUMNS_LINE_RE.fullmatch(line) for line in rules)
    if grid or columns:
        fixed.append((start, end))
    each_line = piped or columns or first.startswith("| ")
    in_list = first[:1].isspace() or _ITEM_RE.match(first)
    yaml = first.rstrip() == "---"

    pos = start
    after = False  # whether the line before is a block of its own
    for line in lines:
        underline = line.strip() and not line.strip().strip("-") or line.strip() and not line.strip().strip("=")
        if (
            each_line
            or after
            or underline
            or _BLOCK_LINE_RE.match(line)
            or (in_list and _ITEM_RE.match(line))
            or (yaml and _YAML_KEY_RE.match(line))
        ):
            breaks.append(pos)
        after = bool(underline or line.startswith(":::") or _DEFINITION_RE.match(line)) or (
            pos == start and line.startswith("#")
        )
        if piped:
            breaks.extend(pos + m.start() for m in _PIPE_RE.finditer(line))
            bars.extend(pos + m.start() for m in _BAR_RE.finditer(line) if m.group() == "|")
        elif columns:
            breaks.extend(pos + m.start() for m in re.finditer(r"(?<=\S)  +", line))
        pos += len(line) + 1
