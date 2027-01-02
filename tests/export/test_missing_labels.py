"""A reference to a label that nothing in the document has fails the build, once the output is written."""

import os
import re
import shutil
import time
import urllib.parse

import pandas as pd
import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.io import missing_labels
from paradoc.io.missing_labels import report_missing_labels
from paradoc.io.pdf.chromium import ChromiumPdfExporter
from paradoc.io.pdf.config import PdfExportConfig

FORMATS = ["html", "docx", "odt"]
FIGURE = "![Shown](pic.png){#fig:there}"


def _doc(tmp_path, texts: dict[str, str], **kwargs) -> OneDoc:
    src = tmp_path / "doc"
    for name, text in texts.items():
        path = src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        Image.new("RGB", (8, 8)).save(path.parent / "pic.png")
    return OneDoc(src, work_dir=tmp_path / "work", **kwargs)


def _errors(build) -> list:
    try:
        build()
    except BuildFailed as exc:
        return exc.errors
    return []


def _build(one, tmp_path, fmt="static", **kwargs) -> list:
    if fmt == "static":
        errors = _errors(lambda: one.export_static(tmp_path / "site", include_frontend=False))
        assert (tmp_path / "site" / "manifest.json").is_file()
    else:
        errors = _errors(lambda: one.compile("out", export_format=fmt, update_docx_with_com=False, **kwargs))
        assert (one.dist_dir / f"out.{fmt}").is_file()
    return errors


def _places(errors) -> list[tuple[str, str]]:
    assert all(e.kind == "reference" for e in errors), errors
    return [(e.name, e.message.split(":")[0]) for e in errors]


TWO_FILES = {
    "00-main/a.md": f"# A\n\nSee [@fig:nope] and @fig:there.\n\n{FIGURE}\n\n| a |\n|---|\n| @tbl:nope |\n\n: T {{#tbl:t}}\n",
    "01-app/b.md": "# B\n\nSee [this](#eq:nope), @fig:there.[^1]\n\nAgain @fig:nope.\n\n[^1]: And @fig:nope.\n",
}
EXPECTED = [
    ("fig:nope", "in 00-main/a.md, line 3"),
    ("tbl:nope", "in 00-main/a.md, line 9"),
    ("eq:nope", "in 01-app/b.md, line 3"),
    ("fig:nope", "in 01-app/b.md, line 5"),
    ("fig:nope", "in 01-app/b.md, line 7"),
]


@pytest.mark.parametrize("fmt", [*FORMATS, "static"])
def test_every_place_is_one_error_in_the_order_of_the_text(tmp_path, fmt):
    errors = _build(_doc(tmp_path, TWO_FILES), tmp_path, fmt)
    assert _places(errors) == EXPECTED
    assert "nothing in the document has this label" in errors[0].describe()


def test_the_browser_pdf_fails_too(tmp_path, monkeypatch):
    def export(self, dest_file):  # without the browser that prints it
        self.build_html(tmp_path / "html")
        dest_file.write_bytes(b"%PDF")

    monkeypatch.setattr(ChromiumPdfExporter, "export", export)
    one = _doc(tmp_path, TWO_FILES)
    assert _places(_build(one, tmp_path, "pdf", pdf_config=PdfExportConfig(engine="chromium"))) == EXPECTED


@pytest.mark.skipif(os.name == "nt" or not shutil.which("pandoc"), reason="a shell script stands for the engine")
def test_the_latex_pdf_fails_too(tmp_path, monkeypatch):
    engine = tmp_path / "tectonic"  # pandoc only drives engines it knows by name
    engine.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = --outdir ] && out=$2; shift; done\n'
        'cat > /dev/null\necho "%PDF-1.4 made up" > "$out/texput.pdf"\n'
    )
    engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))
    assert _places(_build(_doc(tmp_path, TWO_FILES), tmp_path, "pdf")) == EXPECTED


def test_every_kind_and_way_to_write_a_reference(tmp_path):
    lines = [
        "@fig:x1, -@tbl:x2, [see @eq:x3 p. 3] and @{sec:x4}.",
        "[@Lst:x5; @fig:there; @fig:x6], [text](#sec:x7), [text][r] and [text](#fig:x\\_8).",
        "![Caption @fig:x9](pic.png){#fig:b}",
        "## Heading @fig:x10",
        "[r]: #tbl:x11",
        "Twice @fig:x12 and @fig:x12.",
    ]
    text = "# A\n\n" + "\n\n".join(lines) + f"\n\n{FIGURE}\n"
    found = _places(_build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path))
    names = [*(f"{kind}:x{i}" for i, kind in enumerate(["fig", "tbl", "eq", "sec", "lst", "fig", "sec"], 1))]
    assert [name for name, _ in found] == [*names, "fig:x_8", "fig:x9", "fig:x10", "tbl:x11", "fig:x12"]
    line = [3, 3, 3, 3, 5, 5, 5, 5, 7, 9, 11]
    assert [where for _, where in found] == [
        *(f"in 00-main/a.md, line {n}" for n in line),
        "in 00-main/a.md, line 13 (2 times)",
    ]


def test_what_only_looks_like_a_reference_is_not_counted(tmp_path):
    """Beside one that is missing, so that the places are looked for."""
    text = (
        "# A\n\nSee `@fig:nope`, \\@fig:nope, a@fig:nope, @fig:nope2x and @fig:nope.\n\n"
        "```\n@fig:nope\n```\n\n    @fig:nope\n\n<!-- @fig:nope -->\n\n**¿fig:bold?**\n\n"
        "![Shown](pic.png){#fig:nope2x}\n"
    )
    found = _places(_build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path))
    assert found == [("fig:nope", "in 00-main/a.md, line 3")]


@pytest.mark.parametrize("fmt", [*FORMATS, "static"])
def test_what_does_not_fail(tmp_path, fmt):
    one = """# A {#sec:a}

See @smith2020, [@smith2020, p. 3], name@example.com, a@fig:mail, `@fig:code`, \\@fig:escaped, **¿fig:bold?**,
@foo:bar, [text](#a-heading), [page](https://example.com/#fig:there), @sec:a, @sec:b, @fig:b, [text](#fig:b).[^1]

```
@fig:block
```

<div id="fig:group">
![Left](pic.png){#fig:left}

![Right](pic.png){#fig:right}

Both
</div>

$$a = b$$ {#eq:e}

```{#lst:code .python caption="Code"}
a = 1
```

<a id="fig:raw"></a>

[^1]: See @fig:b and @fig:group.
"""
    two = """# B {#sec:b}

![Shown](pic.png){#fig:b}

| a                          |
|----------------------------|
| @fig:left and [@fig:right] |

: T {#tbl:t}

See [x](#eq:e), [x](#tbl:t), [x](#lst:code), [x](#fig:right), [x](#fig:group), [x](#sec:a), [x](#fig:raw), @lst:code,
[@eq:e; @tbl:t].
"""
    assert _build(_doc(tmp_path, {"00-main/a.md": one, "00-main/b.md": two}), tmp_path, fmt) == []


def test_a_reference_that_only_the_whole_document_shows(tmp_path):
    """The footnote belongs to a mark in the other file."""
    texts = {"00-main/a.md": "# A\n\nText.[^1]\n", "00-main/b.md": "# B\n\n[^1]: See @fig:nope.\n"}
    assert _places(_build(_doc(tmp_path, texts), tmp_path, "html")) == [("fig:nope", "in a reference")]


def test_text_like_an_unresolved_reference_beside_a_valid_one(tmp_path):
    text = f"# A\n\n**¿fig:there?** and @fig:there, `¿fig:there?`, **¿fig:nope?** and @fig:nope.\n\n{FIGURE}\n"
    one = _doc(tmp_path, {"00-main/a.md": text})
    assert _places(_build(one, tmp_path)) == [("fig:nope", "in 00-main/a.md, line 3")]
    (section,) = (tmp_path / "site" / "sections").glob("*.json")
    assert section.read_text(encoding="utf-8").count("¿") == 4


@pytest.mark.parametrize("raw", ['<!-- <div id="fig:old"></div> -->', '<svg data-id="fig:old"></svg>'])
def test_raw_html_that_gives_no_label(tmp_path, raw):
    text = f"# A\n\nSee [it](#fig:old) and @fig:old.\n\n```{{=html}}\n{raw}\n```\n"
    (error,) = _build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path)
    assert _places([error]) == [("fig:old", "in 00-main/a.md, line 3 (2 times)")]
    assert "nothing in the document has this label" in error.message


@pytest.mark.parametrize("target", ["fig:a(1)", "fig:a_", "fig:a%2D1", "fig:%c3%b8"])
def test_the_place_of_a_link_however_its_target_is_written(tmp_path, target):
    text = f"# A\n\n`[x](#{target})`\n\nSee [the chart](#{target}).\n"
    found = _places(_build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path))
    assert found == [(urllib.parse.unquote(target), "in 00-main/a.md, line 5")]


def test_one_label_written_in_two_ways(tmp_path):
    text = "# A\n\nSee [one](#tbl:ø).\n\nSee [two](#tbl:%c3%b8).\n"
    found = _places(_build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path))
    assert found == [("tbl:ø", "in 00-main/a.md, line 3"), ("tbl:ø", "in 00-main/a.md, line 5")]


def test_lines_beside_a_reference_that_a_table_brings(tmp_path):
    text = "# A\n\nSee @fig:one.\n\n{{memory}}\n\nSee @fig:two and @fig:three.\n"
    one = _doc(tmp_path, {"00-main/a.md": text})
    one.add_table("memory", pd.DataFrame({"a": ["@fig:three"]}), "In memory")
    assert _places(_build(one, tmp_path)) == [
        ("fig:one", "in 00-main/a.md, line 3"),
        ("fig:three", "in 00-main/a.md (2 times)"),
        ("fig:two", "in 00-main/a.md, line 7"),
    ]


@pytest.mark.parametrize("fmt", [*FORMATS, "static"])
def test_labels_of_pictures_written_as_html_tags(tmp_path, fmt):
    """In a group they are subfigures with a letter. Elsewhere they have no number, but a link can lead to them."""
    tag = '<img src="pic.png" alt="Shown" id="fig:{}">'
    text = (
        f'# A\n\n<div id="fig:group">\n{tag.format("left")}\n\n{tag.format("right")}\n\nBoth\n</div>\n\n'
        f"Text {tag.format('alone')}\n\nSee @fig:right, [x](#fig:left) and [x](#fig:alone).\n\nSee @fig:alone.\n"
    )
    one = _doc(tmp_path, {"00-main/a.md": text})
    (error,) = _build(one, tmp_path, fmt)
    assert _places([error]) == [("fig:alone", "in 00-main/a.md, line 15")]
    assert "gets no number" in error.message
    if fmt == "html":
        body = (one.dist_dir / "out.html").read_text(encoding="utf-8")
        assert re.findall("¿(.*?)[?]", body) == ["fig:alone"]
        assert re.search(r'<a href="#fig:right">Figure\s1\.1\s\(b\)</a>', body)


def test_labels_that_the_build_makes_or_drops(tmp_path):
    text = (
        "# A\n\n<!-- if shown -->\nDropped @fig:other.\n\n![Dropped](pic.png){#fig:dropped}\n<!-- endif -->\n\n"
        "${ text }\n\n{{__stored__}}\n\n{{memory}}\n\n{{formula}}\n\n"
        "See @tbl:stored, @tbl:memory, @eq:formula, @fig:value and\n@fig:dropped.\n"
    )
    one = _doc(tmp_path, {"00-main/a.md": text})
    one.variables.update(shown=False, text="A value\nof two lines.\n\n![Value](pic.png){#fig:value}")
    table = pd.DataFrame({"a": [1]})
    one.add_table("memory", table, "In memory")
    one.add_equation("formula", _formula)
    from paradoc.db import dataframe_to_table_data

    one.db_manager.add_table(dataframe_to_table_data("stored", table, "Stored"))
    assert _places(_build(one, tmp_path)) == [("fig:dropped", "in 00-main/a.md, line 18")]


def _formula(a, b):
    c = a + b
    return c


def test_a_reference_in_a_stored_table_is_named_without_a_line(tmp_path):
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n{{memory}}\n"})
    one.add_table("memory", pd.DataFrame({"a": ["@fig:nope"]}), "In memory")
    assert _places(_build(one, tmp_path)) == [("fig:nope", "in 00-main/a.md")]


def test_something_without_a_number_cannot_be_referred_to(tmp_path):
    text = "# A\n\nSee @sec:b, [this](#sec:b) and @fig:c.\n\n# B {#sec:b .unnumbered}\n\n![](pic.png){#fig:c}\n"
    errors = _build(_doc(tmp_path, {"00-main/a.md": text}), tmp_path)
    assert _places(errors) == [(name, "in 00-main/a.md, line 3") for name in ("sec:b", "fig:c")]
    assert all("gets no number" in e.message for e in errors)


def test_without_chapter_numbers_and_with_links(tmp_path):
    texts = {**TWO_FILES, "metadata.yaml": "linkReferences: true\nnameInLink: true\n"}
    assert _places(_build(_doc(tmp_path, texts, chapter_numbering=False), tmp_path)) == EXPECTED


def _prepared(tmp_path, text: str) -> OneDoc:
    one = _doc(tmp_path, {"00-main/a.md": text})
    one._prep_compilation()
    one._perform_variable_substitution()
    return one


def _unresolved(labels) -> dict:
    """What pandoc-crossref leaves of references to these labels."""
    return {"blocks": [{"t": "Para", "c": [{"t": "Strong", "c": [{"t": "Str", "c": f"¿{x}?"}]}]} for x in labels]}


def test_the_time_grows_with_the_number_of_missing_labels_not_faster(tmp_path):
    """CPU time of this process, compared with itself: 4 times as many labels may take 12 times as long."""
    times = []
    for count in (250, 1000):
        labels = [f"fig:n{i}" for i in range(count)]
        one = _prepared(tmp_path / str(count), "# A\n\n" + "".join(f"See @{label}.\n\n" for label in labels))
        runs = []
        for _ in range(3):
            one.build_errors.clear()
            start = time.process_time()
            report_missing_labels(one, _unresolved(labels))
            runs.append(time.process_time() - start)
        expected = [(label, f"in 00-main/a.md, line {2 * i + 3}") for i, label in enumerate(labels)]
        assert _places(one.build_errors) == expected
        times.append(min(runs))
    assert times[1] < 12 * times[0], times


def test_more_references_than_pandoc_is_asked_about_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(missing_labels, "_MARKS", missing_labels._MARKS[:2])
    labels = [f"fig:n{i}" for i in range(5)]
    one = _prepared(tmp_path, "# A\n\n`@fig:n0`\n\n" + "".join(f"See @{label}.\n\n" for label in labels))
    report_missing_labels(one, _unresolved(labels))
    assert _places(one.build_errors) == [(x, f"in 00-main/a.md, line {2 * i + 5}") for i, x in enumerate(labels)]


@pytest.mark.parametrize(
    "text, label",
    [
        ("@fig:ab.", "fig:ab"),
        ("@fig:ab.c", "fig:ab.c"),
        ("@fig:abc", None),
        ("@fig:ab-c", None),
        ("@Fig:ab", "fig:ab"),
        ("@{fig:ab}", "fig:ab"),
        ("@{fig:ab", None),
        ("@fig:ø", "fig:ø"),
        ("[x](#tbl:a\\_b)", "tbl:a_b"),
        ("[x](#tbl:%C3%B8)", "tbl:ø"),
        ("[x](#tbl:%c3%b8)", "tbl:ø"),
        ("[x](#tbl:a%5fb)", "tbl:a_b"),
        ('[x](#tbl:ø "Title")', "tbl:ø"),
        ("[x](#tbl:øb)", None),
        ("[x](#Tbl:ø)", None),
    ],
)
def test_where_a_label_ends_and_how_it_can_be_written(text, label):
    labels = [(name, "@") for name in ("fig:ab", "fig:ab.c", "fig:a", "fig:ø")] + [("tbl:a_b", "#"), ("tbl:ø", "#")]
    found = [(m.label, m.start) for m in missing_labels._Search(labels).matches(text)]
    assert found == ([(label, text.index("@" if "@" in text else "#"))] if label else [])
