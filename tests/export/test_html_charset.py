"""Exported HTML pages declare UTF-8 first in <head> so servers omitting charset do not corrupt text."""

from __future__ import annotations

from html.parser import HTMLParser

from paradoc import OneDoc


class _HeadFirstTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_head = False
        self.first_head_tag: tuple[str, dict[str, str | None]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "head":
            self._in_head = True
            return
        if self._in_head and self.first_head_tag is None:
            self.first_head_tag = (tag_lower, {k.lower(): v for k, v in attrs})

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "head":
            self._in_head = False


def test_html_export_declares_utf8_charset_first_in_head(tmp_path):
    root = tmp_path / "doc"
    (root / "00-main").mkdir(parents=True)
    (root / "00-main" / "main.md").write_text(
        "# Main\n\nStress \u03c3 with \u201cquoted\u201d text and non-breaking\u00a0space.\n",
        encoding="utf-8",
    )

    one = OneDoc(root, work_dir=tmp_path / "work")
    one.compile("Out", export_format="html")

    raw = next((tmp_path / "work").rglob("Out.html")).read_bytes()
    text = raw.decode("utf-8")

    # HTML prescan requires <meta charset="utf-8"> within the first 1024 bytes.
    assert b'<meta charset="utf-8">' in raw[:1024]

    parser = _HeadFirstTagParser()
    parser.feed(text)
    assert parser.first_head_tag == ("meta", {"charset": "utf-8"})

    assert "\u03c3" in text
    assert "\u201cquoted\u201d" in text
    assert "non-breaking\u00a0space" in text
