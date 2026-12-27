"""A footnote, link definition or numbered example means in each markdown file that file's own definition of the name."""

import copy
import json
import re
import zipfile

import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.io.images import join_files, read_document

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


def _links(ast):
    """Where every link and image leads, in document order."""
    return [node["c"][2][0] for node in _elements(ast["blocks"], "Link", "Image")]


API = f"[API]: {ADDRESS}{{n}}"
TITLES = {
    "atx": "## Using [API]",
    "closed": "## Using [API] ##",
    "underlined": "Using [API]\n-----------",
    "attributes": "## Using [API] {.kind}",
    "quote": "> ## Using [API]",
    "underlined-quote": "> Using [API]\n> -----------",
}


@pytest.mark.parametrize("title", TITLES.values(), ids=TITLES)
@pytest.mark.parametrize("where", ["A", "B", "AB"])
def test_a_title_with_a_link_leads_to_its_heading_from_every_file(tmp_path, where, title):
    use = "See [Using [API]], [there][using  [api]] and [Using\n[API]][]."
    texts = [f"{title if n in where else 'Text.'}\n\n{use}\n\n{API}\n".replace("{n}", n) for n in "AB"]
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *texts, use))))
    assert _headings(ast) == ["using-api", "using-api-1"][: len(where)]
    expected = {n: ([ADDRESS + n] if n in where else []) + ["#using-api"] * 3 for n in "AB"}
    assert _links(ast) == expected["A"] + expected["B"] + ["#using-api"] * 3


@pytest.mark.parametrize("where", ["A", "B", "AB"])
def test_a_title_with_a_footnote_leads_to_its_heading_from_every_file(tmp_path, shown, where):
    texts = [f"{'## T[^1]' if n in where else 'Text.'}\n\n[T[^1]]\n\n[^1]: Note {n}\n" for n in "AB"]
    ast = shown(_doc(tmp_path, *texts, "[there][T[^1]]"))
    links = [target for target in _links(ast) if target.startswith("#t1")]
    assert links == ["#t1"] * 3


def test_a_link_to_an_id_leads_where_it_is_written_to(tmp_path):
    """The example's name in the first title gives it another id while pandoc reads it."""
    b = "(@g) b\n\n## Item @g"
    c = "## Item g\n\n[x](#item-g) [y](#item-g-1) [Item g]"
    ast = json.loads(read_document(_prepare(_doc(tmp_path, "(@g) a", b, c))))
    assert _headings(ast) == ["item-g", "item-g-1"]
    # The title without a name in it is the first with its spelling, and the second with its id.
    assert _links(ast) == ["#item-g", "#item-g-1", "#item-g-1"]


def test_a_heading_in_a_footnote_moves_no_other_id(tmp_path):
    a = "(@g) a[^1]\n\n[^1]:\n    Note\n\n    # Inside"
    ast = json.loads(read_document(_prepare(_doc(tmp_path, a, "(@g) b[^1]\n\n[^1]: Note\n\n# Item @g", "# Last"))))
    assert _headings(ast)[-2:] == ["item-g", "last"]


@pytest.mark.parametrize("definer", "ABC")
def test_a_defined_name_that_holds_a_name_of_several_files(tmp_path, definer):
    use = "See [Using [API]] and ![there][Using [API]]."
    long = f'[Using [API]]: {ADDRESS}long.png "A \\"title\\"" {{.kind width=3cm}}'
    texts = {"A": f"{use}\n\n{API}", "B": f"{API}\n\n{use}", "C": use}
    texts = [f"{text}\n\n{long if n == definer else ''}\n".replace("{n}", n) for n, text in texts.items()]
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *texts))))
    nodes = list(_elements(ast["blocks"], "Link", "Image"))
    assert [node["c"][2] for node in nodes] == [[f"{ADDRESS}long.png", 'A "title"']] * 6
    assert [node["c"][0] for node in nodes] == [["", ["kind"], [["width", "3cm"]]]] * 6


@pytest.mark.parametrize("name", ["Using [API]", "T[^1]"])
def test_a_name_that_holds_another_has_several_definitions_too(tmp_path, name):
    ends = "\n\n[API]: https://example.org/api{n}\n\n[^1]: Note\n"
    texts = [f"[{name}]\n\n[{name}]: {ADDRESS}{n}{ends}" for n in "AB"]
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *texts, f"[{name}]", f"[{name}]{ends}"))))
    assert _links(ast) == [ADDRESS + n for n in "ABBB"]


def test_a_title_in_code_that_looks_like_a_definition(tmp_path):
    code = f"## Using [API]\n\n[Using [API]]\n\n```\n[Using [API]]: code\n```\n\n{API}\n"
    ast = json.loads(read_document(_prepare(_doc(tmp_path, *_each(code, "AB")))))
    assert _links(ast) == [f"{ADDRESS}A", "#using-api", f"{ADDRESS}B", "#using-api"]


def test_titles_in_the_exported_html_and_docx(tmp_path):
    text = f"## Using [API]{{n}}\n\n[Using [API]{{n}}] and [API]\n\n{API}\n"
    html = _export(_doc(tmp_path / "html", *_each(text, "AB"), "[Using [API]A]"), "html")
    links = [link for link in _links(html) if "using" in link or ADDRESS in link]
    expected = [link for n in "AB" for link in (f"{ADDRESS}{n}", f"#using-api{n.lower()}", f"{ADDRESS}{n}")]
    assert links == [*expected, "#using-apia"]
    docx = _export(_doc(tmp_path / "docx", *_each(text, "AB")), "docx")
    assert [link for link in _links(docx) if ADDRESS in link] == [f"{ADDRESS}{n}" for n in "AABB"]
    assert "[Using" not in _text(html) + _text(docx)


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


def test_join_files_gives_the_plain_text(tmp_path, pandoc_inputs):
    """Also of files that define the same names, and without pandoc."""
    a, b, c = _each(NOTES + "\n" + LINKS + "\n" + EXAMPLES)
    one = _prepare(_doc(tmp_path, a, b, app=[c]))
    pandoc_inputs.clear()
    joined = f"{a}\n\n<!-- paradoc-file:1 -->\n\n{b}\n\n\\appendix\n\n<!-- paradoc-file:2 -->\n\n{c}"
    assert join_files(one) == joined
    assert pandoc_inputs == []


def test_pandoc_does_not_start_for_each_file(tmp_path, pandoc_inputs):
    one = _prepare(_doc(tmp_path, *_each(NOTES + "\n" + LINKS + "\n" + EXAMPLES, "ABCDEFGH")))
    pandoc_inputs.clear()
    read_document(one)
    assert len(pandoc_inputs) == 1


def test_pandoc_reads_the_plain_text_only_for_a_title_that_holds_a_repeated_name(tmp_path, pandoc_inputs):
    """Not for brackets that lead nowhere, nor for a title that only has the letters of a name."""
    text = f"# About API\n\n[About API] [see [API] there]\n\n{API}\n"
    one = _prepare(_doc(tmp_path / "a", *_each(text, "AB")))
    pandoc_inputs.clear()
    read_document(one)
    assert len(pandoc_inputs) == 1

    one = _prepare(_doc(tmp_path / "b", *_each(f"# On [API]\n\n[On [API]]\n\n{API}\n", "ABCDEFGH")))
    pandoc_inputs.clear()
    read_document(one)
    assert len(pandoc_inputs) == 2
