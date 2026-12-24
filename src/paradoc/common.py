from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Union

import pandas as pd

RESOURCE_DIR = pathlib.Path(__file__).resolve().absolute().parent / "resources"
MY_DOCX_TMPL = RESOURCE_DIR / "template.docx"
MY_DOCX_TMPL_BLANK = RESOURCE_DIR / "template_blank.docx"
MY_DEFAULT_HTML_CSS = RESOURCE_DIR / "default_style.css"

#: How a DataFrame is written as a pandoc grid table. Left-aligned, because tabulate
#: right-aligns numbers by padding them with leading spaces, and in a grid-table cell four or
#: more leading spaces make an indented code block: every short number in a wide column
#: arrived as a CodeBlock -- a padded box in the HTML reader, monospace in the DOCX.
GRID_TABLE_PROPS = dict(tablefmt="grid", numalign="left", stralign="left")


def grid_table_markdown(df: pd.DataFrame, index: bool = False, floatfmt=None) -> str:
    """``df`` as a pandoc grid table (:data:`GRID_TABLE_PROPS`), its text cells as they are written.

    tabulate reads a column of text that looks like numbers as numbers, and writes them its own way: "0.30"
    came out "0.3", "1.50" "1.5". A column whose cells are all text keeps them as written (numbers --
    ints, floats -- are formatted as before). And a cell starting with ">" is escaped: in a grid table cell
    pandoc reads it as a block quote, so "> 0.25" lost its sign and printed as an indented quote.
    """
    out = df.copy()
    text_cols = []
    for i, col in enumerate(out.columns):
        values = list(out[col])
        if values and all(isinstance(v, str) for v in values):
            text_cols.append(i + (1 if index else 0))
            out[col] = ["\\" + v if v.lstrip().startswith(">") else v for v in values]
    props = dict(index=index, **GRID_TABLE_PROPS)
    if floatfmt is not None:
        props["floatfmt"] = floatfmt
    if text_cols:
        props["disable_numparse"] = text_cols
    return out.to_markdown(**props)


#: A line holding nothing but a `{#fig:...}`-labelled image. Pandoc only makes an image a
#: Figure when it is alone in its paragraph, so one written directly under a text line
#: became an inline image of that paragraph and dropped out of the DOCX export (#20).
_BLOCK_FIGURE_LINE_RE = re.compile(r" {0,3}!\[[^\n]*\]\([^\n]*\)\{#fig:[^\n]*\}[ \t]*")


def isolate_block_figures(md_str: str) -> str:
    """Surround each line-alone `{#fig:...}` image with blank lines so pandoc parses a Figure."""
    from paradoc.substitution.parser import _CODE_FENCE_RE

    fenced = [m.span() for m in _CODE_FENCE_RE.finditer(md_str)]
    lines = md_str.split("\n")
    out: list[str] = []
    pos = 0
    for i, line in enumerate(lines):
        start = pos
        pos += len(line) + 1
        if not _BLOCK_FIGURE_LINE_RE.fullmatch(line) or any(s <= start < e for s, e in fenced):
            out.append(line)
            continue
        if out and out[-1].strip():
            out.append("")
        out.append(line)
        if i + 1 < len(lines) and lines[i + 1].strip():
            out.append("")
    return "\n".join(out)


@dataclass
class TableFormat:
    style: str = "Grid Table 1 Light"
    font_size: float = 11
    font_style: str = "Arial"
    float_fmt: Union[str, tuple] = None


@dataclass
class FigureFormat:
    font_style: str = "Arial"
    font_size: float = 11


class TableFlags:
    NO_CAPTION = "nocaption"


@dataclass
class Table:
    name: str
    df: pd.DataFrame
    caption: str
    format: TableFormat = field(default_factory=TableFormat)
    add_link: bool = True
    md_instances: List[MarkDownFile] = field(default_factory=list)
    docx_instances: List[object] = field(default_factory=list)
    link_name_override: str = None

    def __post_init__(self):
        if self.df is None:
            raise ValueError('Passed in dataframe "df" cannot be None')

    def to_markdown(self, include_name_in_cell=False, flags=None):
        """Convert table to markdown format.

        Args:
            include_name_in_cell: DEPRECATED - no longer used. Table identification now uses
                                bookmark/hyperlink anchors instead of injecting name into first cell.
            flags: Optional flags to control caption generation

        Returns:
            Markdown string representation of the table
        """
        df = self.df.copy()

        # NOTE: include_name_in_cell parameter is deprecated but kept for API compatibility
        # Table identification now uses bookmark/hyperlink anchor system from pandoc-crossref
        # This eliminates the need to corrupt the first cell with a temporary identifier

        tbl_str = grid_table_markdown(df, index=False, floatfmt=self.format.float_fmt)
        if flags is not None and TableFlags.NO_CAPTION in flags:
            return tbl_str
        tbl_str += f"\n\nTable: {self.caption}"
        if self.add_link:
            if self.link_name_override is None:
                link_name = self.name
            else:
                link_name = self.link_name_override

            tbl_str += f" {{#tbl:{link_name}}}"
        return tbl_str

    @staticmethod
    def from_markdown_str(table_str: str) -> Table:
        """Parse a markdown table string and return a Table instance.
        Supports both Pandoc "Table:" caption syntax and colon-prefixed ": Caption" syntax.
        """
        lines = table_str.splitlines()
        header = [x.strip() for x in lines[0].split("|")[1:-1]]
        data = []
        table_caption_str = None
        # Start from line index 2 to skip header separator row
        for line in lines[2:]:
            if line.strip() == "":
                # allow a blank line between the table and the caption
                continue
            stripped = line.strip()
            if stripped.startswith("Table:") or stripped.startswith(":"):
                table_caption_str = stripped
                break
            # data row
            data.append([x.strip() for x in line.split("|")[1:-1]])

        # Extract caption text before optional {#tbl:...}
        if table_caption_str is None:
            raise ValueError("Could not find caption line for table. Expected 'Table:' or ': ' caption line.")
        if table_caption_str.startswith("Table:"):
            caption_text = table_caption_str.split("Table:", 1)[1].strip()
        else:
            # Remove any leading ':' characters and following whitespace
            caption_text = table_caption_str.lstrip(":").strip()
        caption = caption_text.split("{")[0].strip()

        # Create a pandas DataFrame using the extracted header and data rows
        df = pd.DataFrame(data, columns=header)
        # Use the first data cell as the table name (this is how WordExporter maps back)
        name = str(df.values[0][0]) if not df.empty else ""
        tbl_ref = re.search(r"{#tbl:(.*?)}", table_str)
        link_override = None
        if tbl_ref is not None:
            link_override = tbl_ref.group(1)
        return Table(name=name, df=df, caption=caption, link_name_override=link_override)


@dataclass
class Figure:
    name: str
    caption: str
    reference: str
    file_path: str
    format: FigureFormat = field(default_factory=FigureFormat)
    md_instance: MarkDownFile = field(default_factory=list)
    docx_instances: List[object] = field(default_factory=list)


@dataclass
class DocXFormat:
    pg_font: str = "Arial"
    pg_size: int = 11


@dataclass
class MarkDownFile:
    path: pathlib.Path
    is_appendix: bool
    new_file: pathlib.Path
    build_file: pathlib.Path

    def read_original_file(self):
        with open(self.path, "r", encoding="utf-8") as f:
            return f.read()

    def read_built_file(self):
        """Read the Markdown file after performed variable substitution"""
        if not self.build_file.exists():
            raise FileNotFoundError(f"Built file not found: {self.build_file}")
        with open(self.build_file, "r", encoding="utf-8") as f:
            return f.read()

    def get_variables(self):
        from paradoc.substitution.legacy import LEGACY_REFERENCE_RE

        return LEGACY_REFERENCE_RE.finditer(self.read_original_file())

    def get_figures(self):
        regx = re.compile(r"(?:!\[(?P<caption>.*?)\]\((?P<file_path>.*?)\)(?:{#fig:(?P<reference>.*?)}|))")
        yield from regx.finditer(self.read_original_file())

        # scan for html image refs also <img src="fig_path" alt="Subtitle" width="300"/>
        regx = re.compile(r'<img src="(?P<file_path>.*?)" alt="(?P<caption>.*?)"\s*(?:width="(?P<width>.*?)"|)\/>')
        yield from regx.finditer(self.read_original_file())

    def get_tables(self):
        # Match a pipe table followed by a caption line either in Pandoc style "Table:" or colon-prefixed ":"
        # Examples:
        # | H1 | H2 |
        # |----|----|
        # | a  | b  |
        #
        # Table: Caption {#tbl:id}
        #
        # or
        # : Caption {#tbl:id}
        # Allow optional blank line(s) between the table and the caption line
        regx = re.compile(r"(\|[\s\S]*?\n(?:\s*\n)*\s*(?:(?:Table:)|(?::+\s*)).*$)", re.MULTILINE)
        yield from regx.finditer(self.read_original_file())


class ExportFormats(str, Enum):
    DOCX = "docx"
    PDF = "pdf"
    ODT = "odt"
    HTML = "html"
