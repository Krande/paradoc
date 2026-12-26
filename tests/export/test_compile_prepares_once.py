"""compile() prepares the document once, and every output of it uses the metadata file it was given."""

import pathlib
import re
import zipfile

import pytest
from PIL import Image

from paradoc import OneDoc

MAIN = "# First\n\n![A picture](images/pic.png){#fig:pic}\n\nSee [@fig:pic].\n"
FORMATS = pytest.mark.parametrize("fmt", ["html", "docx", "odt", "pdf"])


@pytest.fixture
def one(tmp_path) -> OneDoc:
    images = tmp_path / "doc" / "00-main" / "images"
    images.mkdir(parents=True)
    Image.new("RGB", (4, 4), "red").save(images / "pic.png")
    (images.parent / "main.md").write_text(MAIN, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


@pytest.fixture(autouse=True)
def _pdf_as_text(monkeypatch):
    """Let pandoc write what it would hand to the PDF engine, which may not be installed."""
    import pypandoc

    from paradoc.io.pdf import exporter

    convert = pypandoc.convert_text

    def convert_text(source, to, *args, extra_args=(), outputfile=None, **kwargs):
        if to != "pdf":
            return convert(source, to, *args, extra_args=extra_args, outputfile=outputfile, **kwargs)
        extra_args = [a for a in extra_args if not a.startswith("--pdf-engine")]
        text = convert(source, "latex", *args, extra_args=extra_args, **kwargs)
        pathlib.Path(outputfile).write_text(text, encoding="utf-8")

    monkeypatch.setattr(exporter, "resolve_pdf_engine", lambda: "none")
    monkeypatch.setattr(pypandoc, "convert_text", convert_text)


def _metadata(tmp_path, title):
    path = tmp_path / f"{title}.yaml"
    path.write_text(f'figureTitle: "{title}"\nfigPrefix: "{title}"\n', encoding="utf-8")
    return path


def _text(one, fmt) -> str:
    """The text of the exported document."""
    file = one.dist_dir / f"out.{fmt}"
    member = {"docx": "word/document.xml", "odt": "content.xml"}.get(fmt)
    if member is None:
        return file.read_text(encoding="utf-8")
    with zipfile.ZipFile(file) as z:
        return re.sub(r"<[^>]+>", "", z.read(member).decode("utf-8"))


def _web_text(one) -> str:
    sections = sorted((one.build_dir / "static" / "sections").rglob("*.json"))
    return "".join(p.read_text(encoding="utf-8") for p in sections)


def _compile(one, fmt, **kwargs):
    one.compile("out", export_format=fmt, update_docx_with_com=False, **kwargs)


@FORMATS
def test_each_build_uses_the_metadata_file_it_is_given(one, tmp_path, fmt):
    for title, other in (("Bilde", "Kuva"), ("Kuva", "Bilde")):
        _compile(one, fmt, metadata_file=_metadata(tmp_path, title))
        for text in (_text(one, fmt), _web_text(one)):
            assert title in text and other not in text
    _compile(one, fmt)  # and none leaves nothing of the previous one
    for text in (_text(one, fmt), _web_text(one)):
        assert "Figure" in text and "Kuva" not in text


@FORMATS
def test_a_build_prepares_the_document_once(one, monkeypatch, fmt):
    calls = []
    for name in ("_prep_compilation", "_perform_variable_substitution"):
        original = getattr(OneDoc, name)
        monkeypatch.setattr(
            OneDoc, name, lambda self, *a, _name=name, _f=original, **k: (calls.append(_name), _f(self, *a, **k))[1]
        )
    for _ in range(2):
        calls.clear()
        _compile(one, fmt)
        assert calls == ["_prep_compilation", "_perform_variable_substitution"]


def test_a_metadata_file_that_does_not_exist_is_an_error(one, tmp_path):
    missing = tmp_path / "missing.yaml"
    with pytest.raises(FileNotFoundError, match="missing.yaml"):
        _compile(one, "html", metadata_file=missing)
    assert not missing.exists()
    assert not (one.dist_dir / "out.html").exists()


def test_a_relative_metadata_file_is_found_from_the_current_directory(one, tmp_path, monkeypatch):
    _metadata(tmp_path, "Bilde")
    monkeypatch.chdir(tmp_path)
    _compile(one, "html", metadata_file="Bilde.yaml")
    assert "Bilde" in _text(one, "html") and "Bilde" in _web_text(one)


def test_the_source_directory_as_work_directory_does_not_copy_its_own_output(one):
    one = OneDoc(one.source_dir, work_dir=one.source_dir)
    files = []
    for _ in range(2):
        _compile(one, "html")
        files.append(sorted(p.relative_to(one.work_dir).as_posix() for p in one.work_dir.rglob("*") if p.is_file()))
    assert files[0] == files[1]
    assert "_dist/images/pic.png" in files[0] and not [f for f in files[0] if "_build/_" in f or "_dist/_" in f]
