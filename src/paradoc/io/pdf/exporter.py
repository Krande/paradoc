import hashlib
import os
import pathlib
import re
import shutil
import sys
import tempfile

import pypandoc

from paradoc import OneDoc
from paradoc.exceptions import LatexNotInstalled
from paradoc.io.images import read_document
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.numbering import CROSSREF_FILTERS, crossref_args, latex_numbering_header
from paradoc.utils import path_inside

#: PDF engines pandoc can drive, in the order they are tried. xelatex first because it is what
#: paradoc has always used; tectonic next because it is one self-contained binary on conda-forge for
#: every platform (TeX Live is not packaged for win-64) that fetches the TeX packages it needs.
PDF_ENGINES = ("xelatex", "tectonic", "lualatex", "pdflatex")


def resolve_pdf_engine() -> str:
    """The PDF engine to hand pandoc: ``PARADOC_PDF_ENGINE`` if set, else the first found on PATH.

    ``PARADOC_PDF_ENGINE`` takes a name on PATH or a path to the executable.
    """
    override = os.environ.get("PARADOC_PDF_ENGINE", "").strip()
    if override:
        found = shutil.which(override)
        if found is None:
            raise LatexNotInstalled(f'PARADOC_PDF_ENGINE is "{override}", which is not an executable found here.')
        return found
    for name in PDF_ENGINES:
        found = shutil.which(name)
        if found is not None:
            return found
    raise LatexNotInstalled(
        f"No PDF engine found (looked for {', '.join(PDF_ENGINES)}). Install one -- e.g. "
        '"conda install -c conda-forge tectonic" -- or point PARADOC_PDF_ENGINE at one.'
    )


def describe_engine_failure(engine: str, output: str) -> str:
    """The message for a failed PDF engine: its name and actual error first, then all of ``output``.

    pandoc's own message starts with whatever was written to stderr first, usually a warning, and
    test summaries, CI annotations and logs often show only the first line.
    """
    text = re.sub(r'\APandoc died with exitcode "\d+" during conversion: ', "", output)
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    def first(pattern: str) -> int | None:
        return next((i for i, line in enumerate(lines) if re.search(pattern, line)), None)

    if (i := first(r"^!(pdfTeX error:| )")) is not None:  # LaTeX: the error, then where it is
        found = [lines[i]]
        for line in lines[i + 1 :]:
            if line.startswith("! "):
                break
            if re.match(r"l\.\d+", line):
                found.append(line)
                break
    elif (i := first(r"^thread .* panicked at ")) is not None:  # Rust: the message follows
        found = []
        for line in lines[i + 1 :]:
            if re.match(r"note:|stack backtrace|Error producing PDF", line):
                break
            found.append(line)
        found = ["panic: " + " ".join(found)] if found else [lines[i]]
    elif (i := first(r"^error:")) is not None:  # tectonic
        found = [lines[i]]
        if i + 1 < len(lines) and lines[i + 1].startswith("caused by:"):
            found.append(lines[i + 1])
    elif (  # MiKTeX: a package or file it cannot install or find
        i := first(
            r"(?i)^(?!.*warning).*("
            r"(package|file)\b.*(not found|(could not|cannot|can't|couldn't) (be )?(found|installed))"
            r"|(could not|cannot|can't|couldn't) (find|install)\b.*\b(package|file))"
        )
    ) is not None:
        found = [lines[i]]
    else:
        noise = r"(?i)^(\[WARNING\]|warning\b|note:|Error producing PDF)|\bwarning:"
        found = [line for line in lines if not re.search(noise, line)][-2:] or lines[-1:] or ["no output"]

    name = pathlib.Path(engine).stem
    return f"PDF engine {name} failed: {' '.join(found)}\n\n{output}"


#: Fonts the operating system itself provides that cover Greek and super/subscripts. pandoc's
#: LaTeX default, Latin Modern, has neither: a report writing "ρ = 7850 kg/m³" or "L⁴" loses
#: those characters. Other TeX fonts are no answer -- MiKTeX and tectonic fetch the ones they do
#: not have from the network -- whereas xelatex and tectonic both load system fonts, and these
#: are present on a stock install of each platform.
_SYSTEM_FONTS = {
    "win32": ("Cambria", "Consolas"),
    "darwin": ("Times New Roman", "Menlo"),
}
_SYSTEM_FONTS_OTHER = ("DejaVu Serif", "DejaVu Sans Mono")


def _metadata_keys(metadata_file) -> set[str]:
    """Top-level keys the document's metadata file sets. (Read as ``key:`` lines rather than
    parsed: pyyaml is not a paradoc dependency.)"""
    if not metadata_file or not pathlib.Path(metadata_file).is_file():
        return set()
    text = pathlib.Path(metadata_file).read_text(encoding="utf-8")
    return set(re.findall(r"^([A-Za-z][\w-]*)\s*:", text, re.MULTILINE))


def pandoc_args(
    cfg: PdfExportConfig, metadata_file, out_dir: pathlib.Path, chapter_numbering: bool = True
) -> list[str]:
    """pandoc arguments for the page, fonts, figures, headings and numbering ``cfg`` describes.

    A key the document's metadata file sets itself (``fontsize``, ``mainfont``,
    ``numbersections``, ...) is not passed, so the document's value stands.
    """
    doc_keys = _metadata_keys(metadata_file)
    main, mono = _SYSTEM_FONTS.get(sys.platform, _SYSTEM_FONTS_OTHER)
    variables = {
        "papersize": cfg.papersize,
        "fontsize": cfg.fontsize,
        "geometry": cfg.geometry,
        "mainfont": cfg.mainfont or main,
        "monofont": cfg.monofont or mono,
    }
    args = [f"--variable={k}={v}" for k, v in variables.items() if v and k not in doc_keys]
    # `####` headings are LaTeX \paragraph, a run-in heading typeset with the next line of body
    # text. Under a heading followed only by figures there is none, so the heading surfaced after
    # its figures -- beside the next group, reading as that group's title.
    if cfg.block_headings and "block-headings" not in doc_keys:
        args.append("--variable=block-headings")
    # Numbered headings, as the web reader and the Word template number them: 1, 1.1, 1.1.1, and
    # A, A.1, A.1.1 after the \appendix the exporter puts before the appendices.
    if "numbersections" not in doc_keys:
        args.append("--number-sections")

    # Figures: where they go, and how large they may be. pandoc's template has no variables for
    # either, so a header file does it (added to, not replacing, the document's header-includes).
    # \maxwidth / \maxheight are the macros pandoc's template feeds \includegraphics; defined
    # again here, after the template's, they cap figures at a fraction of the text block.
    placement = cfg.figure_placement
    header = out_dir / "paradoc-pdf-layout.tex"
    header.write_text(
        "\\usepackage{float}\n"
        f"\\floatplacement{{figure}}{{{placement}}}\n"
        "\\makeatletter\n"
        f"\\def\\maxwidth{{\\ifdim\\Gin@nat@width>{cfg.figure_max_width}\\linewidth "
        f"{cfg.figure_max_width}\\linewidth\\else\\Gin@nat@width\\fi}}\n"
        f"\\def\\maxheight{{\\ifdim\\Gin@nat@height>{cfg.figure_max_height}\\textheight "
        f"{cfg.figure_max_height}\\textheight\\else\\Gin@nat@height\\fi}}\n"
        "\\makeatother\n"
        # Figure / table / equation numbers per top-level heading ("Figure 3.2", "Table A.1"), and
        # "Appendix A" on a top-level appendix heading, as in the other formats.
        + latex_numbering_header(chapter_numbering),
        encoding="utf-8",
    )
    args.append(f"--include-in-header={header}")
    return args


_TABLE_FILTER = """-- Generated by paradoc for this PDF export: how tables are set.
local MODE, SHORT, SIZE, SEP = "{mode}", {short}, "{size}", "{sep}"

-- The longest cell text in the table, in characters.
local function longest_cell(t)
  local longest = 0
  local function scan(rows)
    for _, row in ipairs(rows) do
      for _, cell in ipairs(row.cells) do
        local n = utf8.len(pandoc.utils.stringify(cell.contents)) or 0
        if n > longest then longest = n end
      end
    end
  end
  scan(t.head.rows)
  for _, body in ipairs(t.bodies) do scan(body.head); scan(body.body) end
  scan(t.foot.rows)
  return longest
end

function Table(t)
  -- Relative widths make each column a fixed-width paragraph column; a number wider than its
  -- share overruns into the next column. A default width sizes the column to its content.
  if MODE == "auto" or (MODE == "content" and longest_cell(t) <= SHORT) then
    for i, spec in ipairs(t.colspecs) do t.colspecs[i] = {{spec[1]}} end
  end
  local blocks = {{
    pandoc.RawBlock("latex", "\\\\begingroup\\\\" .. SIZE .. "\\\\setlength{{\\\\tabcolsep}}{{" .. SEP .. "}}"),
    t,
    pandoc.RawBlock("latex", "\\\\endgroup"),
  }}
  -- Whether an uncaptioned longtable steps the table counter depends on the pandoc and longtable
  -- versions (pandoc < 3.12 writes `\\LTcaptype{{}}`, which current longtable does not honour;
  -- later pandoc writes `{{none}}`, which it does). Put the counter back to what it was before the
  -- table either way, or every captioned table after it is numbered one off from the other
  -- formats, which count captioned tables only.
  if #t.caption.long == 0 then
    table.insert(blocks, 1, pandoc.RawBlock("latex", "\\\\xdef\\\\ParadocTableCount{{\\\\the\\\\value{{table}}}}"))
    table.insert(blocks, pandoc.RawBlock("latex", "\\\\setcounter{{table}}{{\\\\ParadocTableCount}}"))
  end
  return blocks
end
"""


def table_filter(cfg: PdfExportConfig, out_dir: pathlib.Path) -> pathlib.Path:
    """Write the Lua filter that sets tables per ``cfg`` and return its path."""
    path = out_dir / "paradoc-pdf-tables.lua"
    path.write_text(
        _TABLE_FILTER.format(
            mode=cfg.table_col_widths,
            short=cfg.table_short_cell_chars,
            size=cfg.table_font_size,
            sep=cfg.table_col_sep,
        ),
        encoding="utf-8",
    )
    return path


_TRIMMABLE = {".png", ".jpg", ".jpeg"}

#: How ``trim_whitespace`` crops; part of a crop's name. Change it whenever the same picture and padding give
#: another crop than before, so that those of an earlier version are not used again.
_CROP_METHOD = "on-white"


def _png_bit_depth(path: pathlib.Path) -> int:
    with open(path, "rb") as file:
        return file.read(25)[24]


def trim_whitespace(src: pathlib.Path, dest: pathlib.Path, padding: float) -> bool:
    """Write ``src`` cropped to its content (plus ``padding``) to ``dest``; False if it can't be.

    The background is the top-left pixel's colour; content is anything that differs from it. Both are looked
    for in the picture as a white page shows it: the colour stored under a transparent pixel is often black,
    the colour of titles and axes, and counts for nothing. 16-bit greyscale is compared in its own values, as
    Pillow's conversion makes every grey above 255 white.
    """
    try:
        import numpy as np
        from PIL import Image, ImageChops
    except ImportError:
        return False
    with Image.open(src) as im:
        key = im.info.get("transparency")
        if im.mode == "RGB" and key is not None and _png_bit_depth(src) == 16:
            return False  # Pillow reduces the pixels to 8 bits but not the transparent colour: it hits others
        if im.mode.startswith("I"):  # 16-bit greyscale: "I;16", or "I" before Pillow 10.3
            shown = np.array(im, dtype="int64")
            if key is not None:
                shown[shown == key] = 0xFFFF
            bbox = Image.fromarray((shown != shown[0, 0]).astype("uint8")).getbbox()
        else:
            if im.mode in ("RGBA", "LA", "PA") or key is not None:
                rgba = im.convert("RGBA")
                rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB")
            else:
                rgb = im.convert("RGB")
            bg = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
            bbox = ImageChops.difference(rgb, bg).getbbox()
        if bbox is None:
            return False
        pad = int(padding * max(bbox[2] - bbox[0], bbox[3] - bbox[1]))
        w, h = im.size
        box = (max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(w, bbox[2] + pad), min(h, bbox[3] + pad))
        if box == (0, 0, w, h):
            return False
        im.crop(box).save(dest)
    return True


def cropped_image(src: pathlib.Path, crop_dir: pathlib.Path, padding: float) -> pathlib.Path:
    """The copy of ``src`` in ``crop_dir`` cropped to its content, or ``src`` itself if there is nothing to crop.

    Named by the image's content, the padding and the way of cropping, so a copy that exists is the right one.
    Written under another name first: an interrupted crop leaves no copy to reuse.
    """
    crop_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{_CROP_METHOD}|{padding}|".encode() + src.read_bytes()).hexdigest()[:16]
    cropped = crop_dir / f"{digest}{src.suffix.lower()}"
    if not cropped.is_file():
        partial = crop_dir / f"partial-{cropped.name}"
        if not trim_whitespace(src, partial, padding):
            return src
        os.replace(partial, cropped)
    return cropped


def remove_unused_crops(crop_dir: pathlib.Path, text: str) -> None:
    """Delete the files in ``crop_dir`` whose name is not in ``text``, the document about to be printed."""
    for file in crop_dir.glob("*"):
        if file.name not in text:
            try:
                file.unlink(missing_ok=True)
            except OSError:  # e.g. open in a viewer on Windows; never used again either way
                pass


def prepare_images(one: OneDoc, out_dir: pathlib.Path, cfg: PdfExportConfig) -> str:
    """The document as pandoc's JSON, with every local image at an absolute path, cropped of empty margins if
    ``cfg`` says so.

    A crop goes to ``out_dir/_pdf_images`` and leaves the original alone.
    """

    def crop(path: pathlib.Path) -> pathlib.Path:
        if cfg.figure_trim_whitespace and path.suffix.lower() in _TRIMMABLE:
            return cropped_image(path, path_inside(out_dir, "_pdf_images"), cfg.figure_trim_padding)
        return path

    return read_document(one, crop)


class PdfExporter:
    def __init__(self, one_doc: OneDoc, config: PdfExportConfig | None = None):
        self.one_doc = one_doc
        self.config = config or PdfExportConfig()

    def export(self, dest_file: pathlib.Path):
        one = self.one_doc
        cfg = self.config
        out_dir = dest_file.parent
        out_dir.mkdir(parents=True, exist_ok=True)

        document = prepare_images(one, out_dir, cfg)
        remove_unused_crops(path_inside(out_dir, "_pdf_images"), document)

        engine = resolve_pdf_engine()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            try:
                pypandoc.convert_text(
                    document,
                    one.FORMATS.PDF,
                    outputfile=str(dest_file),
                    format="json",
                    verify_format=False,
                    extra_args=[
                        "-M2GB",
                        "+RTS",
                        "-K64m",
                        "-RTS",
                        f"--pdf-engine={engine}",
                        f"--resource-path={out_dir}",
                        f"--metadata-file={one.metadata_file}",
                        *crossref_args(one.chapter_numbering),
                        *pandoc_args(cfg, one.metadata_file, tmp_dir, one.chapter_numbering),
                    ],
                    # The same pandoc-crossref pass as the HTML and the web reader (chapter labels first).
                    # The table filter runs after pandoc-crossref, which numbers the table captions.
                    filters=[*CROSSREF_FILTERS, str(table_filter(cfg, tmp_dir))],
                )
            except RuntimeError as e:
                # 43 is pandoc's exit code for a failed PDF engine; anything else is not the engine's.
                if not str(e).startswith('Pandoc died with exitcode "43"'):
                    raise
                raise RuntimeError(describe_engine_failure(engine, str(e))) from e
        print(f'Successfully exported PDF to "{dest_file}"')
