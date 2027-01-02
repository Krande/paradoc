"""A picture written as an HTML ``<img>`` tag is shown in every format, or fails the build."""

import io
import json
import re
import urllib.parse
import urllib.request
import zipfile
from unittest.mock import ANY

import pypandoc
import pytest
from docx import Document
from docx.oxml import parse_xml
from PIL import Image

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.io.pdf.chromium import ChromiumPdfExporter, resolve_images
from paradoc.io.pdf.config import PdfExportConfig

RED, GREEN, BLUE = (200, 0, 0), (0, 200, 0), (0, 0, 200)
CM = 360000  # EMU, the unit of sizes in a DOCX


def _doc(tmp_path, texts, images=None) -> OneDoc:
    """``texts`` by file name; ``images`` are colours by path."""
    src = tmp_path / "doc"
    for name, text in texts.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text, encoding="utf-8")
    for name, color in (images or {"00-main/p.png": RED}).items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (96, 48), color).save(src / name)
    return OneDoc(src, work_dir=tmp_path / "work")


def _color(file):
    with Image.open(file) as image:
        return image.convert("RGB").getpixel((0, 0))


def _compile(one, fmt):
    one.compile("out", export_format=fmt, update_docx_with_com=False)
    return one.dist_dir / f"out.{fmt}"


def _docx(one, _):
    document = Document(str(_compile(one, "docx")))
    found = []
    notes = [part for part in document.part.related_parts.values() if part.partname.endswith("/footnotes.xml")]
    for part in [document.part, *notes]:
        for drawing in parse_xml(part.blob).iter("{*}drawing"):
            properties, extent = next(drawing.iter("{*}docPr")), next(drawing.iter("{*}extent"))
            blip = next(drawing.iter("{*}blip"))
            picture = part.rels[next(v for k, v in blip.items() if k.endswith("}embed"))].target_part
            size = tuple(round(int(extent.get(key)) / CM, 1) for key in ("cx", "cy"))
            found.append((_color(io.BytesIO(picture.blob)), properties.get("descr"), size))
    return found


def _odt(one, _):
    """Without the alternative text, which pandoc leaves out of an ODT for every picture."""
    found = []
    with zipfile.ZipFile(_compile(one, "odt")) as archive:
        content = archive.read("content.xml").decode("utf-8")
        for frame in re.findall(r"<draw:frame.*?</draw:frame>", content, re.S):
            with archive.open(re.search(r'<draw:image[^>]*href="([^"]+)"', frame)[1]) as file:
                color = _color(file)
            size = {}
            for side, number, unit in re.findall(r'svg:(width|height)="([\d.]+)(\w+)"', frame):
                size[side] = float(number) * {"cm": 1, "in": 2.54, "pt": 2.54 / 72}[unit]
            found.append((color, ANY, tuple(round(size[side], 1) for side in ("width", "height"))))
    return found


def _on_one_line(text):
    """``text`` with single blanks: where pandoc breaks the lines within options and tags depends on its version."""
    return " ".join(text.split())


def _latex(one, monkeypatch):
    convert, tex = pypandoc.convert_text, one.dist_dir / "out.tex"

    def to_tex(source, to, **kwargs):
        if to == "pdf":
            to, kwargs["outputfile"] = "latex", str(tex)
        return convert(source, to, **kwargs)

    with monkeypatch.context() as m:
        m.setattr("paradoc.io.pdf.exporter.resolve_pdf_engine", lambda: "xelatex")
        m.setattr("paradoc.io.pdf.exporter.pypandoc.convert_text", to_tex)
        one.compile("out", export_format="pdf")
    text = tex.read_text(encoding="utf-8")
    found = []
    for options, path in re.findall(r"\\includegraphics(?:\[(.*?)\])?\{([^{}]+)\}", text, re.S):
        options = _on_one_line(options)
        alt = re.search(r"alt=\{(.*?)\}", options)
        found.append((_color(path), alt and alt[1], options))
    return found


def _file(src, folder):
    """The file that an address of a page in ``folder`` names."""
    if src.startswith("file:"):
        return urllib.request.url2pathname(urllib.parse.urlparse(src).path)
    return folder / urllib.parse.unquote(src)


def _tags(body, folder):
    found = []
    for tag in map(_on_one_line, re.findall(r"<img\b[^>]*>", body)):
        src = re.search(r"""\ssrc=(["'])(.*?)\1""", tag)[2]
        alt = re.search(r"""\s(?:alt|ALT)=(["']?)(.*?)(?:\1)(?=[\s/>])""", tag)
        found.append((_color(_file(src, folder)), alt and alt[2], tag))
    return found


def _html(one, _):
    return _tags(_compile(one, "html").read_text(encoding="utf-8"), one.dist_dir)


def _chromium(one, _):
    one._prep_compilation()
    one._perform_variable_substitution()
    config = PdfExportConfig(engine="chromium", figure_trim_whitespace=False)
    body, _ = ChromiumPdfExporter(one, config).build_html(one.dist_dir)
    return _tags(body, one.dist_dir)


def _web(one, _):
    folder = one.work_dir / "site"
    one.export_static(folder, include_frontend=False)
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("t") == "Image":
                (_, _, attributes), alt, (src, _) = node["c"]
                text = " ".join(item["c"] for item in alt if item["t"] == "Str")
                found.append((_color(folder / src.split("?")[0]), text, dict(attributes)))
            walk(list(node.values()))
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for section in sorted(folder.glob("sections/*.json")):
        walk(json.loads(section.read_text(encoding="utf-8")))
    return found


ROUTES = {"docx": _docx, "odt": _odt, "latex": _latex, "html": _html, "chromium": _chromium, "web": _web}


@pytest.fixture(params=ROUTES)
def shown(request, monkeypatch):
    """The pictures that a format shows: their colour, alternative text and size."""
    run = lambda one: ROUTES[request.param](one, monkeypatch)  # noqa: E731
    run.route = request.param
    return run


def _errors(one, fmt):
    with pytest.raises(BuildFailed) as failed:
        _compile(one, fmt)
    assert (one.dist_dir / f"out.{fmt}").is_file()
    return failed.value.errors


TAGS = {
    "plain": '<img src="{0}" alt="One two" width="192">',
    "other order, slash": '<img width="192" alt="One two" src="{0}" />',
    "single quotes": "<img alt='One two' width='192' src='{0}'/>",
    "no quotes": '<img src={0} width=192 alt="One two">',
    "upper case": '<IMG WIDTH="192" SRC="{0}" ALT="One two">',
    "upper case, no quotes": "<IMG ALT='One two' SRC={0} WIDTH=192>",
    "lines": '<img\n  src="{0}"\n  alt="One two"\n  width="192"\n>',
    "style": '<img src="{0}" alt="One two" style="border: 0; max-width: 9cm; width: 192px">',
}


def _one_each(tmp_path, texts) -> tuple[OneDoc, dict]:
    """A document with each of the ``texts`` in a chapter and a picture of its own; and their names by colour."""
    names = {(20 * i, 250 - 20 * i, 100): name for i, name in enumerate(texts)}
    images = {f"00-main/p{i}.png": color for i, color in enumerate(names)}
    chapters = [f"# C{i}\n\n{text.format(f'p{i}.png')}\n" for i, text in enumerate(texts.values())]
    return _doc(tmp_path, {"00-main/a.md": "\n".join(chapters)}, images), names


def test_a_tag_is_a_picture_however_it_is_written(tmp_path, shown):
    one, names = _one_each(tmp_path, TAGS)

    found = shown(one)

    assert [names[color] for color, _, _ in found] == list(TAGS)
    for color, alt, size in found:
        assert alt == "One two", names[color]
        if shown.route in ("docx", "odt"):
            assert size == (5.1, 2.5), names[color]  # 192 px at 96 dpi; the height follows
        elif shown.route == "latex":
            assert "width=2" in size and "in" in size, names[color]
        elif shown.route == "web":
            assert size["width"] in ("192", "192px"), names[color]
        else:
            assert "192" in size, names[color]


@pytest.mark.parametrize(
    "attributes, size",
    [
        ('width="3cm" height="1cm"', (3.0, 1.0)),
        ('style="width:3cm;height:1cm"', (3.0, 1.0)),
        ('width="96" style="width: 3cm !important"', (3.0, 1.5)),
        ('height="96" style="width: 3cm; height: auto"', (3.0, 1.5)),
        ('width="96" style="width: 10vw"', (2.5, 1.3)),
    ],
)
@pytest.mark.parametrize("route", ["docx", "odt"])
def test_the_size_is_that_of_the_attributes_or_the_style(tmp_path, route, attributes, size):
    one = _doc(tmp_path, {"00-main/a.md": f'# A\n\n<img src="p.png" {attributes}>\n'})
    assert [picture[2] for picture in ROUTES[route](one, None)] == [size]


@pytest.mark.parametrize("value", ['width="50%"', 'style="width: 50%"'])
def test_a_width_in_percent_is_that_of_the_text(tmp_path, monkeypatch, value):
    one = _doc(tmp_path, {"00-main/a.md": f'# A\n\n<img src="p.png" {value}>\n'})
    assert "width=0.5\\linewidth" in _latex(one, monkeypatch)[0][2]


def _written(one) -> str:
    """Everything the build wrote, also inside of a DOCX or an ODT."""
    found = []
    for path in one.work_dir.rglob("*"):
        if path.suffix in (".docx", ".odt"):
            with zipfile.ZipFile(path) as archive:
                found += [archive.read(name) for name in archive.namelist()]
        elif path.is_file():
            found.append(path.read_bytes())
    return b"\n".join(found).decode("utf-8", "replace")


#: What is written; the size in cm; and how LaTeX, HTML and the web bundle give it.
GROUP_SIZES = {
    "px": ('width="60px"', (1.6, 0.8), "width=0.625in", 'width="60"', {"width": "60px"}),
    "no unit": ('width="60"', (1.6, 0.8), "width=0.625in", 'width="60"', {"width": "60"}),
    "cm by style": ('style="width:2cm"', (2.0, 1.0), "width=2cm", 'style="width:2cm"', {"width": "2cm"}),
    "both": ('width="60" height="60"', (1.6, 1.6), "height=0.625in", 'width="60"', {"width": "60", "height": "60"}),
    "height only": ('height="60"', (3.2, 1.6), "height=0.625in", 'height="60"', {"height": "60"}),
    # LaTeX gives the share of the text to the box around the picture.
    "percent": ('width="20%"', ANY, "keepaspectratio,alt={First}", 'style="width:20.0%"', {"width": "20%"}),
}


def _assert_sizes(found, route, expected) -> None:
    """The first picture has the ``expected`` size, and the second one, of 48 px, its own."""
    _, cm, latex, html, web = expected
    second = {"docx": (1.3, 0.6), "odt": (1.3, 0.6), "latex": "width=0.5in", "web": {"width": "48"}}
    first = {"docx": cm, "odt": cm, "latex": latex, "web": web}
    assert [color for color, _, _ in found] == [RED, GREEN]
    for (_, _, size), wanted in zip(found, [first.get(route, html), second.get(route, 'width="48"')]):
        if route == "docx" and wanted == cm and expected is GROUP_SIZES["height only"]:
            # In DOCX, pandoc 3.13 gives a picture of a group that has no width the full width of the text.
            assert size in (wanted, (14.8, 7.4))
        elif route in ("docx", "odt"):
            assert size == wanted
        elif route == "web":
            assert {key: value for key, value in size.items() if key != "style"} == wanted
        else:
            assert wanted in size


@pytest.mark.parametrize("expected", GROUP_SIZES.values(), ids=GROUP_SIZES)
def test_pictures_in_one_paragraph_of_a_group_keep_their_sizes(tmp_path, shown, expected):
    """pandoc-crossref takes nothing but a percentage for the width of such a picture, as 48 px is not."""
    text = (
        f'# A\n\n<div id="fig:g">\n<img src="p.png" id="fig:a" alt="First" {expected[0]}>\n'
        '<img src="q.png" id="fig:b" alt="Second" width="48">\n\nBoth\n</div>\n\nSee @fig:a and @fig:b.\n'
    )
    one = _doc(tmp_path, {"00-main/a.md": text}, {"00-main/p.png": RED, "00-main/q.png": GREEN})

    found = shown(one)

    _assert_sizes(found, shown.route, expected)
    # The letters of the pictures, in LaTeX given by the class of the document.
    assert [alt for _, alt, _ in found] == (["First", "Second"] if shown.route == "latex" else ["a", "b"])
    written = _written(one)
    assert "paradoc-width" not in written and "¿fig" not in written


def test_markdown_pictures_in_one_line_of_a_group_keep_their_sizes(tmp_path, shown):
    pictures = "![First](p.png){#fig:a width=60px} ![Second](q.png){#fig:b width=48px}"
    text = f'# A\n\n<div id="fig:g">\n{pictures}\n\nBoth\n</div>\n'
    one = _doc(tmp_path, {"00-main/a.md": text}, {"00-main/p.png": RED, "00-main/q.png": GREEN})

    found = shown(one)

    if shown.route == "web":
        assert [size for _, _, size in found] == [{"width": "60px"}, {"width": "48px"}]
    else:
        _assert_sizes(found, shown.route, GROUP_SIZES["px"])
    assert "paradoc-width" not in _written(one)


@pytest.mark.parametrize("grid", [True, False], ids=["grid", "no grid"])
@pytest.mark.parametrize("kind", ["tag", "markdown"])
def test_pictures_in_paragraphs_of_their_own_in_a_group(tmp_path, shown, kind, grid):
    if kind == "tag":
        pictures = [f'<img src="{n}.png" id="fig:{n}" alt="{n}" width="60px">' for n in "pq"]
    else:
        pictures = [f"![{n}]({n}.png){{#fig:{n} width=60px}}" for n in "pq"]
    text = '# A\n\n<div id="fig:g">\n' + "\n\n".join(pictures) + "\n\nBoth\n</div>\n"
    texts = {"00-main/a.md": text, "metadata.yaml": f"subfigGrid: {str(grid).lower()}\n"}

    found = shown(_doc(tmp_path, texts, {"00-main/p.png": RED, "00-main/q.png": GREEN}))

    assert [color for color, _, _ in found] == [RED, GREEN]
    for _, _, size in found:
        if shown.route == "docx" and not grid:
            assert size == (0.8, 0.4)  # pandoc halves every size there
        elif shown.route in ("docx", "odt"):
            assert size == (1.6, 0.8)
        elif shown.route == "web":
            assert size["width"] == "60px"
        else:
            assert ("width=0.625in" if shown.route == "latex" else 'width="60"') in size


PLACES = {
    "text": 'Text <img src="{0}" alt="x"> text.',
    "p": '<p align="center"><img src="{0}" alt="x"></p>',
    "div": '<div>\n<img src="{0}" alt="x">\n</div>',
    "a": '<a href="https://example.com"><img src="{0}" alt="x"></a>',
    "figure": '<figure>\n  <img src="{0}" alt="x">\n  <figcaption>Words</figcaption>\n</figure>',
    "html table": '<table><tr><td><img src="{0}" alt="x"></td><td>Words</td></tr></table>',
    "pipe table": '| a |\n|---|\n| <img src="{0}" alt="x"> |',
    "grid table": "+-------------------------+---+\n| <img src={0} alt=x>  | b |\n+-------------------------+---+",
    "quote": '> <img src="{0}"\n> alt="x">',
    "list": '- Item\n\n  <img src="{0}" alt="x">',
    "note": 'Text.[^1]\n\n[^1]: Note <img src="{0}" alt="x">.',
}


def test_a_tag_is_a_picture_wherever_it_stands(tmp_path, shown):
    one, names = _one_each(tmp_path, PLACES)
    found = shown(one)
    assert sorted(names[color] for color, _, _ in found) == sorted(PLACES)
    assert all(alt == "x" for _, alt, _ in found)


def test_files_with_one_name_in_two_folders(tmp_path, shown):
    texts = {f"00-main/{name}/a.md": f'# {name}\n\n<img src="p.png" alt="{name}">\n' for name in ("one", "two")}
    texts["01-app/three/a.md"] = '# three\n\n<img src="p.png" alt="three">\n'
    images = {"00-main/one/p.png": RED, "00-main/two/p.png": GREEN, "01-app/three/p.png": BLUE}

    found = shown(_doc(tmp_path, texts, images))

    assert [picture[:2] for picture in found] == [(RED, "one"), (GREEN, "two"), (BLUE, "three")]


def test_files_that_define_one_name_twice(tmp_path, shown):
    """Those are joined another way for the formats that need one document."""
    text = '# {0}\n\n<img src="{0}.png" alt="{0}"> and[^1]\n\n[^1]: Note {0}.\n'
    texts = {f"00-main/{name}.md": text.format(name) for name in ("one", "two")}
    found = shown(_doc(tmp_path, texts, {"00-main/one.png": RED, "00-main/two.png": GREEN}))
    assert [picture[:2] for picture in found] == [(RED, "one"), (GREEN, "two")]


@pytest.mark.parametrize("fmt", ["docx", "odt", "html"])
def test_what_is_no_picture_of_the_document_is_left_alone(tmp_path, fmt):
    texts = [
        "`<img src='no.png'> <img>`",
        "```html\n<img src='no.png'>\n<img>\n```",
        "    <img src='no.png'> <img>",
        "<!-- <img src='no.png'> <img> -->",
        '<script>\nconst tag = "<img>"\n</script>',
        "\\<img>",
        "`<img id='own'>`{=html}",
        "```{=html}\n<img id='own'>\n```",
        '<img src="https://localhost:9/no.png">',
    ]
    _compile(_doc(tmp_path, {"00-main/a.md": "# A\n\n" + "\n\nText.\n\n".join(texts) + "\n"}), fmt)


def test_raw_html_of_the_author_stays_out_of_the_other_formats(tmp_path):
    """Also where the same tag is a picture beside it."""
    tag = '<img src="p.png" alt="x">'
    one = _doc(tmp_path, {"00-main/a.md": f"# A\n\n`{tag}`{{=html}}\n\n{tag}\n"})
    assert len(_docx(one, None)) == 1
    assert len(_odt(one, None)) == 1
    assert _compile(one, "html").read_text(encoding="utf-8").count(tag) == 2


@pytest.mark.parametrize("fmt", ["docx", "odt", "html"])
def test_a_tag_without_a_picture_fails_the_build(tmp_path, fmt):
    text = "---\ntitle: T\n---\n\n# A\n\n`<img id='x'>`\n\nText <img id='x'> text.\n"
    [error] = _errors(_doc(tmp_path, {"00-main/a.md": text}), fmt)
    assert (error.kind, error.name) == ("image", "<img id='x'>")
    assert "00-main/a.md, line 9:" in error.message


@pytest.mark.parametrize("fmt", ["docx", "odt"])
def test_a_picture_that_is_not_found_fails_the_build(tmp_path, fmt):
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n<img src='/no/such.png'>\n"})
    assert [error.name for error in _errors(one, fmt)] == ["/no/such.png"]


@pytest.mark.parametrize("fmt", ["docx", "odt"])
def test_a_picture_in_html_that_is_kept_whole_fails_the_build(tmp_path, fmt):
    text = '# A\n\n<pre>\nText <img src="https://localhost:9/p.png">\n</pre>\n'
    one = _doc(tmp_path, {"00-main/a.md": text})
    [error] = _errors(one, fmt)
    assert error.name == "https://localhost:9/p.png" and "00-main/a.md, line 4:" in error.message
    _compile(one, "html")  # shows it


@pytest.mark.parametrize("quote", ["'", '"'])
def test_the_browser_pdf_finds_and_crops_a_source_in_either_quotes(tmp_path, quote):
    image = Image.new("RGB", (90, 90), "white")
    image.paste(RED, (40, 40, 50, 50))
    image.save(tmp_path / "its.png")
    tag = f"<img alt={quote}a > b{quote} src={quote}its.png{quote}>"

    body, missing = resolve_images(f"<!-- {tag} -->{tag}", [tmp_path], tmp_path / "crops")

    [crop] = (tmp_path / "crops").iterdir()
    assert missing == []
    assert body == f"<!-- {tag} -->" + tag.replace("its.png", crop.as_uri())
