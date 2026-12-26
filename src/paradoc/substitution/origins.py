"""Where the text of a rewritten document was before."""

from __future__ import annotations

from bisect import bisect_right


class Origins:
    """Maps the positions of a text to those of the text it was made from, part by part."""

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._parts: list[tuple[int, bool]] = []

    def add(self, start: int, source: int, copied: bool = True) -> None:
        """From ``start`` on, the text is a copy of what was at ``source``, or stands for what was there.

        The parts are added in the order of the text.
        """
        self._starts.append(start)
        self._parts.append((source, copied))

    def source(self, pos: int) -> int:
        """Where the character at ``pos`` was. A text without parts was not rewritten."""
        i = bisect_right(self._starts, pos) - 1
        if i < 0:
            return pos
        source, copied = self._parts[i]
        return source + (pos - self._starts[i] if copied else 0)
