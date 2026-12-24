"""What the web reader gets of a document's text: the section bundles and the outline."""

import json

import pytest

from paradoc import OneDoc


def _export(tmp_path, main, app=None):
    """The manifest and the section bundles, as the static export writes them."""
    for folder, text in (("00-main", main), ("01-app", app)):
        if text is not None:
            path = tmp_path / "doc" / folder / "text.md"
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8")
    out = tmp_path / "site"
    assert OneDoc(tmp_path / "doc", work_dir=tmp_path / "work").export_static(out)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    n = len(list((out / "sections").glob("*.json")))
    return manifest["sections"], [
        json.loads((out / "sections" / f"{i}.json").read_text(encoding="utf-8")) for i in range(n)
    ]


def _words(node):
    if isinstance(node, dict):
        return [node["c"]] if node.get("t") == "Str" else _words(node.get("c"))
    return [word for item in node for word in _words(item)] if isinstance(node, list) else []


def _types(bundle):
    return [block["t"] for block in bundle["doc"]["blocks"]]


def test_text_before_the_first_heading_opens_the_first_section(tmp_path):
    outline, bundles = _export(tmp_path, "Opening words.\n\n- item\n\n# One\n\nBody.\n\n# Two\n\nMore.\n")
    # The reader numbers the outline's entries and fetches one bundle per level 1 entry.
    assert [(s["id"], s["title"], s["level"], s["index"]) for s in outline] == [
        ("one", "One", 1, 0),
        ("two", "Two", 1, 1),
    ]
    assert [(b["section"]["id"], b["section"]["index"]) for b in bundles] == [("one", 0), ("two", 1)]
    assert _types(bundles[0]) == ["Para", "BulletList", "Header", "Para"]
    assert _words(bundles[0]["doc"]["blocks"]) == ["Opening", "words.", "item", "One", "Body."]
    assert _words(bundles[1]["doc"]["blocks"]) == ["Two", "More."]


def test_a_lower_heading_before_the_first_top_heading_keeps_its_text(tmp_path):
    outline, bundles = _export(tmp_path, "## Early\n\nEarly words.\n\n# One\n\nBody.\n")
    assert [s["id"] for s in outline] == ["early", "one"]
    assert [b["section"]["id"] for b in bundles] == ["one"]
    assert _words(bundles[0]["doc"]["blocks"]) == ["Early", "Early", "words.", "One", "Body."]


def test_main_text_without_a_heading_comes_before_the_appendix(tmp_path):
    outline, bundles = _export(tmp_path, "Only words.\n", "# Extra\n\nBody.\n")
    assert [(s["id"], s["isAppendix"]) for s in outline] == [("extra", True)]
    assert _words(bundles[0]["doc"]["blocks"]) == ["Only", "words.", "Extra", "Body."]


@pytest.mark.parametrize("main", ["", "\\newpage\n", "```{=openxml}\n<w:p><w:t>x</w:t></w:p>\n```\n"])
def test_raw_markup_of_other_formats_does_not_open_the_first_section(tmp_path, main):
    _, bundles = _export(tmp_path, main, "# Extra\n\nBody.\n")
    assert _types(bundles[0]) == ["Header", "Para"]


@pytest.mark.parametrize(
    "heading, title",
    [
        ("First `code` and *slanted* title", "First code and slanted title"),
        ("**Bold *both*** and ~~struck~~", "Bold both and struck"),
        ("A [link *text*](https://example.org) here", "A link text here"),
        ("The \"quoted\" and 'single' word", "The “quoted” and ‘single’ word"),
        ("Area m^2^ of H~2~O", "Area m2 of H2O"),
        ("Value $x_1$ [small]{.smallcaps} [span]{.x}", "Value x_1 small span"),
        ("Sign ![mark](https://example.org/x.png) end", "Sign mark end"),
        ("Word^[A note.]", "Word"),
        ("Plain words", "Plain words"),
    ],
)
def test_the_outline_has_all_words_of_a_heading(tmp_path, heading, title):
    outline, bundles = _export(tmp_path, f"# {heading}\n")
    assert [s["title"] for s in outline] == [title]
    assert bundles[0]["section"]["title"] == title


def test_a_definition_list_is_sent_as_blocks_the_reader_shows(tmp_path):
    text = "# One\n\nTerm *a*\n\n:   First.\n\n:   Second.\n\n- x\n\n    Inner\n\n    :   Third.\n"
    _, bundles = _export(tmp_path, text)
    assert "DefinitionList" not in json.dumps(bundles)
    assert _words(bundles[0]["doc"]["blocks"]) == ["One", "Term", "a", "First.", "Second.", "x", "Inner", "Third."]
