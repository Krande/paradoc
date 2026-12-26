"""A footnote, link definition or numbered example means in each markdown file that file's own definition of the name."""

import copy
import json
import re
import zipfile

import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.io.images import read_document

ADDRESS = "https://example.org/"


def _doc(tmp_path, *texts, app=()) -> OneDoc:
    for folder, files in (("00-main", texts), ("01-app", app)):
        for i, text in enumerate(files):
            path = tmp_path / "doc" / folder / f"{i}" / "text.md"
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


def _prepare(one):
    one._prep_compilation()
    one._perform_variable_substitution()
    return one


def _without_sources(node):
    if isinstance(node, dict):
        return {k: _without_sources(v) for k, v in node.items() if k != "_paradoc_source"}
    return [_without_sources(item) for item in node] if isinstance(node, list) else node


def _export(one, file_format):
    one.compile("out", export_format=file_format)
    return json.loads(pypandoc.convert_file(str(one.dist_dir / f"out.{file_format}"), "json", format=file_format))


#: What each route gives, as pandoc's JSON.
ROUTES = {
    "html": lambda one: _export(one, "html"),
    "odt": lambda one: _export(one, "odt"),
    "reader": lambda one: _without_sources(copy.deepcopy(_prepare(one).get_ast().build_ast())),
    "latex": lambda one: json.loads(read_document(_prepare(one))),
}


@pytest.fixture(params=ROUTES)
def shown(request):
    return ROUTES[request.param]


def _elements(node, *kinds):
    if isinstance(node, dict):
        if node.get("t") in kinds:
            yield node
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from _elements(item, *kinds)


def _text(ast):
    """The text as printed, the notes at the end."""
    options = ["--wrap=none", "--eol=lf"]  # by default pandoc ends lines as the system does
    text = pypandoc.convert_text(json.dumps(ast), "plain", format="json", extra_args=options)
    return text.replace("\u00a0", " ")


def _targets(ast):
    """Where the links and images of the document lead, without those between a note and its text."""
    targets = [node["c"][2][0] for node in _elements(ast, "Link", "Image")]
    return [target.removeprefix(ADDRESS) for target in targets if target.startswith(ADDRESS)]


def _strings(ast, kind):
    return [node["c"][1] for node in _elements(ast, kind)]


def _headings(ast):
    return [node["c"][1][0] for node in _elements(ast, "Header")]


NOTES = "# Chapter {n}\n\nText.[^1]\n\n[^1]: Note {n}.\n"
LINKS = f"# Chapter {{n}}\n\n[the page][p], [p][] and [p]\n\n[p]: {ADDRESS}{{n}}\n"
EXAMPLES = "# Chapter {n}\n\n(@g) Item {n}g\n(@h) Item {n}h\n\nAs {n} (@g) and (@h) show.\n"


def _each(text, names="ABC"):
    return [text.replace("{n}", n) for n in names]


def test_footnotes(tmp_path, shown):
    text = _text(shown(_doc(tmp_path, *_each(NOTES, "AB"), app=_each(NOTES, "C"))))
    assert re.findall(r"Note \w", text) == ["Note A", "Note B", "Note C"]


def test_link_definitions(tmp_path, shown):
    ast = shown(_doc(tmp_path, *_each(LINKS, "AB"), app=_each(LINKS, "C")))
    assert _targets(ast) == ["A"] * 3 + ["B"] * 3 + ["C"] * 3


@pytest.mark.parametrize("route", ["html", "reader", "latex"])  # the ODT is made of the same as the latter
def test_images_by_link_definitions(tmp_path, route):
    text = f"# {{n}}\n\n![Picture][p] and ![p]\n\n[p]: {ADDRESS}{{n}}.png\n"
    ast = ROUTES[route](_doc(tmp_path, *_each(text, "AB")))
    assert _targets(ast) == ["A.png"] * 2 + ["B.png"] * 2


@pytest.mark.parametrize("route", ROUTES)
def test_numbered_examples_count_through_the_document(tmp_path, route):
    one = _doc(tmp_path, *_each(EXAMPLES, "AB"), app=_each(EXAMPLES, "C"))
    text = _text(ROUTES[route](one))
    items = re.findall(r"(\d+)[.)]\s+Item (\w+)", text)
    assert [item for _, item in items] == ["Ag", "Ah", "Bg", "Bh", "Cg", "Ch"]
    if route == "odt":  # from the file: not every pandoc reads back the start number it writes
        with zipfile.ZipFile(one.dist_dir / "out.odt") as z:
            starts = re.findall(r'text:start-value="(\d+)"', z.read("content.xml").decode("utf-8"))
        assert [start for start in starts if start != "1"] == ["3", "5"]
    else:
        assert [number for number, _ in items] == ["1", "2", "3", "4", "5", "6"]
    assert re.findall(r"As (\w) \((\d)\) and \((\d)\)", text) == [("A", "1", "2"), ("B", "3", "4"), ("C", "5", "6")]


def test_a_file_without_a_definition_uses_the_one_of_another_file(tmp_path, shown):
    uses = f"# Uses\n\nText.[^1] Text.[^only] [p] [q] As U (@g) and (@one).\n\n[^own]: [p]\n[r]: {ADDRESS}r\n"
    a, b = (f"# {n}\n\nText.[^1] [p]\n\n(@g) Item {n}\n\n[^1]: Note {n}\n\n[p]: {ADDRESS}{n}\n" for n in "AB")
    b += f"\n(@one) Item one\n\n[^only]: Note only\n\n[q]: {ADDRESS}q\n"
    ast = shown(_doc(tmp_path, uses, a, b))
    text = _text(ast)
    # As pandoc does it for a name defined twice: the last note and link, the first example.
    assert re.findall(r"Note \w+", text) == ["Note B", "Note only", "Note A", "Note B"]
    assert _targets(ast) == ["B", "q", "A", "B"]
    assert "As U (1) and (3)." in text


LOOK_ALIKES = r"""# Chapter {n}

`[^1] [p] (@g)`, \[p], $x[p]_{[^1]}$, <b title="[p] [^1]">bold</b> and \foo[p].

~~~
[p]: x[p] (@g)
[^1]: y
(@g) z
~~~

    [^1]: indented [p] @g

<!-- [p] [^1] @g -->

[^1]: Note {n}

[p]: https://example.org/{n}

(@g) Item {n}
"""


def test_what_only_looks_like_a_name_stays(tmp_path):
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *_each(LOOK_ALIKES, "AB")))))
    assert _strings(ast, "Code") == ["[^1] [p] (@g)"] * 2
    assert _strings(ast, "CodeBlock") == ["[p]: x[p] (@g)\n[^1]: y\n(@g) z", "[^1]: indented [p] @g"] * 2
    assert _strings(ast, "Math") == ["x[p]_{[^1]}"] * 2
    raw = "".join(_strings(ast, "RawInline") + _strings(ast, "RawBlock"))
    for text in ('<b title="[p] [^1]">', "\\foo[p]", "<!-- [p] [^1] @g -->"):
        assert raw.count(text) == 2
    assert [text for text in re.findall(r"\S*\[p\]\S*", _text(ast)) if text == "[p],"] == ["[p],"] * 2


@pytest.mark.parametrize("route", ["html", "reader"])
def test_definitions_only_in_code_are_none(tmp_path, route):
    code = "# {n}\n\n[^1] [p]\n\n```\n[^1]: code\n[p]: code\n(@g) code\n```\n"
    real = f"# C\n\nText.\n\n[^1]: Note C\n\n[p]: {ADDRESS}C\n"
    ast = ROUTES[route](_doc(tmp_path, *_each(code, "AB"), real))
    assert _targets(ast) == ["C", "C"]
    assert _text(ast).count("Note C") == 2


def test_pandocs_rules_for_names(tmp_path):
    """Case and white space of a link's name, definitions in a quote or list, and a definition's title and
    attributes. The text of a short link stays as written."""
    text = f"""# Chapter {{n}}

[My  *page*], [my
*Page*][] and [text][MY *PAGE*] ![Picture][in list]

> [my *page*]: {ADDRESS}{{n}} "Title {{n}}"

- [In list]: {ADDRESS}{{n}}.png {{width={{n}}cm .kind}}
"""
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *_each(text, "12")))))
    links = list(_elements(ast["blocks"], "Link"))
    assert [link["c"][2] for link in links] == [[f"{ADDRESS}{n}", f"Title {n}"] for n in "111222"]
    shown_text = _text(ast)
    assert shown_text.count("My page, my page") + shown_text.count("My page, my Page") == 2
    assert sum(1 for link in links if list(_elements(link["c"][1], "Emph"))) == 4
    images = [image["c"] for image in _elements(ast["blocks"], "Image")]
    assert [(c[0][1], c[0][2], c[2][0]) for c in images] == [
        (["kind"], [["width", f"{n}cm"]], f"{ADDRESS}{n}.png") for n in "12"
    ]


def test_footnotes_differ_by_case_and_hold_what_their_file_defines(tmp_path):
    text = f"""# Chapter {{n}}

[^a]: Lower {{n}} with [p] and (@g).

    Second {{n}} with [^A].

Text.[^a] Text.[^A]

[^A]: Upper {{n}}

[p]: {ADDRESS}{{n}}

(@g) Item {{n}}
"""
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *_each(text, "BC")))))
    notes = [_text({**ast, "blocks": note["c"]}).split("\n\n") for note in _elements(ast["blocks"], "Note")]
    assert [[part.strip() for part in note] for note in notes] == [
        ["Lower B with p and (1).", "Second B with [^A]."],
        ["Upper B"],
        ["Lower C with p and (2).", "Second C with [^A]."],
        ["Upper C"],
    ]
    assert _targets(ast) == ["B", "C"]


def test_two_definitions_in_one_file(tmp_path, shown):
    text = f"# {{n}}\n\nText.[^1] [p]\n\n[^1]: Note {{n}}1\n\n[^1]: Note {{n}}2\n\n[p]: {ADDRESS}{{n}}1\n[p]: {ADDRESS}{{n}}2\n"
    ast = shown(_doc(tmp_path, *_each(text, "AB")))
    assert re.findall(r"Note \w+", _text(ast)) == ["Note A2", "Note B2"]
    assert _targets(ast) == ["A2", "B2"]


HEADINGS = f"""# About [p] and @g

[About [p] and @g], [@key] and @fig:x

## Same title

[^1]: Note {{n}}

[p]: {ADDRESS}{{n}}

(@g) Item {{n}}
"""


def test_headings_keep_their_ids(tmp_path):
    one = _prepare(_doc(tmp_path, *_each(HEADINGS, "AB")))
    ids = _headings(json.loads(read_document(one)))
    plain = pypandoc.convert_text("\n\n".join(_each(HEADINGS, "AB")), "json", format="markdown")
    assert ids == _headings(json.loads(plain))
    assert len(set(ids)) == 4


def test_a_table_keeps_its_columns(tmp_path):
    table = "+--------+-----+\n| a[^1]  | [p] |\n+--------+-----+\n| (@g)   | b   |\n+--------+-----+\n\n"
    texts = [table + LINKS.replace("{n}", n) + f"\n[^1]: Note {n}\n\n(@g) Item\n" for n in "AB"]
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *texts))))
    tables = list(_elements(ast["blocks"], "Table"))
    assert len(tables) == 2
    assert [len(table["c"][2]) for table in tables] == [2, 2]


def test_an_image_in_a_note_is_of_the_file_of_the_note(tmp_path):
    one = _doc(tmp_path, *_each("# {n}\n\nText.[^1]\n\n[^1]: Note ![i][p]\n\n[p]: p.png\n", "AB"))
    for i in range(2):
        (tmp_path / "doc" / "00-main" / f"{i}" / "p.png").write_bytes(b"\x89PNG" + bytes([i]))
    images = [node["c"][2][0] for node in _elements(json.loads(read_document(_prepare(one))), "Image")]
    assert [open(image, "rb").read()[-1] for image in images] == [0, 1]


@pytest.fixture
def pandoc_inputs(monkeypatch):
    """What pandoc is given, one entry for each time it starts."""
    inputs, convert = [], pypandoc.convert_text

    def record(source, *args, **kwargs):
        inputs.append(source)
        return convert(source, *args, **kwargs)

    monkeypatch.setattr(pypandoc, "convert_text", record)
    return inputs


def test_without_a_repeated_name_pandoc_gets_the_files_as_they_are(tmp_path, pandoc_inputs):
    """And no more often. A use in another file, or in code, is no definition."""
    a = f"---\ntitle: T\n---\n\n# A\n\nText.[^a] [p] (@g)\n\n[^a]: Note\n\n[p]: {ADDRESS}\n\n(@g) Item\n"
    b = "# B\n\nText.[^a] [p], as (@g) shows.\n\n    x[i]: y\n"
    c = "# C\n\nText[^a]: see [p]: (@g).\n"
    one = _prepare(_doc(tmp_path, a, b, app=[c]))
    pandoc_inputs.clear()

    read_document(one)
    joined = f"{a}\n\n<!-- paradoc-file:1 -->\n\n{b}\n\n\\appendix\n\n<!-- paradoc-file:2 -->\n\n{c}"
    assert pandoc_inputs == [joined]
    pandoc_inputs.clear()

    one.get_ast().build_ast()
    markers = [f"<!-- PARADOC_SOURCE_FILE: {md.path} -->" for md in [*one.md_files_main, *one.md_files_app]]
    joined = "\n\n".join([markers[0], a, markers[1], b, "\n\n\\appendix\n\n", markers[2], c])
    assert pandoc_inputs == [joined]


def test_pandoc_does_not_start_for_each_file(tmp_path, pandoc_inputs):
    one = _prepare(_doc(tmp_path, *_each(NOTES + "\n" + LINKS + "\n" + EXAMPLES, "ABCDEFGH")))
    pandoc_inputs.clear()
    read_document(one)
    assert len(pandoc_inputs) == 1
