"""ODT and LaTeX PDF exports keep helper scripts out of the output folder and do not copy figures there."""

import os
import re
import shutil
import zipfile

import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.io.odt.exporter import TEXT_WIDTH_IN, OdtExporter
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.io.pdf.exporter import PdfExporter

Image = pytest.importorskip("PIL.Image")

NEEDS_PANDOC = pytest.mark.skipif(
    not (shutil.which("pandoc") and shutil.which("pandoc-crossref")),
    reason="needs pandoc and pandoc-crossref",
)


def _make_doc(tmp_path):
    doc_dir = tmp_path / "doc"
    main_dir = doc_dir / "00-main"
    img_dir = main_dir / "images"
    img_dir.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (640, 100), "white")
    im.paste((255, 0, 0), (100, 20, 540, 80))
    im.save(img_dir / "pic.png")
    (main_dir / "main.md").write_text(
        "# Section\n\n![A picture](images/pic.png){#fig:pic}\n\n| A | B |\n|---|---|\n| 1 | 2 |\n",
        encoding="utf-8",
    )
    return OneDoc(doc_dir, work_dir=tmp_path / "work")


@NEEDS_PANDOC
def test_odt_exporter_leaves_only_odt_and_no_copied_figures(tmp_path):
    one = _make_doc(tmp_path)
    one.get_ast()
    out_dir = tmp_path / "out"

    OdtExporter(one).export(out_dir / "report.odt")

    assert sorted(p.name for p in out_dir.iterdir()) == ["report.odt"]

    with zipfile.ZipFile(out_dir / "report.odt") as z:
        assert any(name.startswith("Pictures/") for name in z.namelist())
        content = z.read("content.xml").decode("utf-8")
    widths = re.findall(r'<draw:frame[^>]*svg:width="([^"]+)"', content)
    assert widths == [f"{TEXT_WIDTH_IN}in"]


@NEEDS_PANDOC
def test_odt_compile_leaves_no_helper_script_and_preserves_user_files(tmp_path):
    one = _make_doc(tmp_path)
    one.dist_dir.mkdir(parents=True, exist_ok=True)
    user_file = one.dist_dir / "keep.txt"
    user_file.write_text("user content", encoding="utf-8")
    same_name = one.dist_dir / "paradoc-odt-images.lua"
    same_name.write_text("-- user script\n", encoding="utf-8")

    one.compile("report", export_format="odt")

    assert (one.dist_dir / "report.odt").is_file()
    assert user_file.read_text(encoding="utf-8") == "user content"
    assert same_name.read_text(encoding="utf-8") == "-- user script\n"


@NEEDS_PANDOC
def test_latex_pdf_exporter_leaves_no_helper_files_or_copied_figures(tmp_path, monkeypatch):
    one = _make_doc(tmp_path)
    one.get_ast()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    user_file = out_dir / "keep.txt"
    user_file.write_text("user content", encoding="utf-8")
    same_name_tex = out_dir / "paradoc-pdf-layout.tex"
    same_name_tex.write_text("% user tex\n", encoding="utf-8")
    same_name_lua = out_dir / "paradoc-pdf-tables.lua"
    same_name_lua.write_text("-- user lua\n", encoding="utf-8")

    tex_out = tmp_path / "rendered.tex"
    real_convert = pypandoc.convert_text

    def to_standalone_tex(source, to, **kwargs):
        if to == "pdf":
            to = "latex"
            kwargs["outputfile"] = str(tex_out)
            kwargs["extra_args"] = ["-s", *kwargs.get("extra_args", [])]
        return real_convert(source, to, **kwargs)

    monkeypatch.setattr("paradoc.io.pdf.exporter.resolve_pdf_engine", lambda: "xelatex")
    monkeypatch.setattr("paradoc.io.pdf.exporter.pypandoc.convert_text", to_standalone_tex)

    PdfExporter(one, config=PdfExportConfig(engine="latex")).export(out_dir / "report.pdf")

    # The crop cache (_pdf_images) stays, and pre-existing user files are untouched.
    # No helper scripts or copied figure folders are placed in out_dir.
    assert sorted(p.name for p in out_dir.iterdir()) == [
        "_pdf_images",
        "keep.txt",
        "paradoc-pdf-layout.tex",
        "paradoc-pdf-tables.lua",
    ]
    assert user_file.read_text(encoding="utf-8") == "user content"
    assert same_name_tex.read_text(encoding="utf-8") == "% user tex\n"
    assert same_name_lua.read_text(encoding="utf-8") == "-- user lua\n"

    # Both the layout header and the table filter actually ran from the temporary directory.
    tex = tex_out.read_text(encoding="utf-8")
    assert "\\floatplacement{figure}{H}" in tex
    assert "\\setlength{\\tabcolsep}" in tex
    assert "_pdf_images/" in tex


@NEEDS_PANDOC
def test_latex_pdf_exporter_without_trimming_leaves_no_extra_files(tmp_path, monkeypatch):
    one = _make_doc(tmp_path)
    one.get_ast()
    out_dir = tmp_path / "out"
    tex_out = tmp_path / "rendered.tex"
    real_convert = pypandoc.convert_text

    def to_standalone_tex(source, to, **kwargs):
        if to == "pdf":
            to = "latex"
            kwargs["outputfile"] = str(tex_out)
            kwargs["extra_args"] = ["-s", *kwargs.get("extra_args", [])]
        return real_convert(source, to, **kwargs)

    monkeypatch.setattr("paradoc.io.pdf.exporter.resolve_pdf_engine", lambda: "xelatex")
    monkeypatch.setattr("paradoc.io.pdf.exporter.pypandoc.convert_text", to_standalone_tex)

    PdfExporter(one, config=PdfExportConfig(engine="latex", figure_trim_whitespace=False)).export(
        out_dir / "report.pdf"
    )

    assert list(out_dir.iterdir()) == []


@NEEDS_PANDOC
def test_latex_pdf_compile_leaves_no_helpers_when_engine_fails(tmp_path, monkeypatch):
    if os.name == "nt":
        engine = tmp_path / "tectonic.cmd"
        engine.write_text("@echo off\necho error: synthetic failure 1>&2\nexit /b 1\n")
    else:
        engine = tmp_path / "tectonic"
        engine.write_text("#!/bin/sh\necho 'error: synthetic failure' >&2\nexit 1\n")
        engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))

    one = _make_doc(tmp_path)
    with pytest.raises(RuntimeError, match="PDF engine tectonic failed"):
        one.compile(
            "report",
            export_format="pdf",
            pdf_config=PdfExportConfig(engine="latex", figure_trim_whitespace=False),
        )

    assert not (one.dist_dir / "paradoc-pdf-layout.tex").exists()
    assert not (one.dist_dir / "paradoc-pdf-tables.lua").exists()
