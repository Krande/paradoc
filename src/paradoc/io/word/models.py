"""Data classes for Word document references."""

import random
import re
from dataclasses import dataclass

from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_PARAGRAPH_ALIGNMENT
from docx.shared import Pt
from docx.table import Table as DocxTable
from docx.text.paragraph import Paragraph

from paradoc.common import Figure, Table
from paradoc.config import create_logger

logger = create_logger()

# Pandoc-crossref equation numbers: "1", "1.1", "A.1", "1.2.1", "1-1", "1−1", "I.1", etc.
_PANDOC_EQ_NUMBER_RE = re.compile(r"^(?:(?:[A-Za-z]+|\d+)[.\-\u2212:])*\d+$")
_PANDOC_EQ_RUN_RE = re.compile(r"^\(?\s*(?:(?:[A-Za-z]+|\d+)[.\-\u2212:])*\d+\s*\)?$")


def apply_table_format(tbl: DocxTable, tbl_format) -> None:
    """Style a table's cells: the table style, centred, header row bold, the body at the format's font.

    Shared by captioned tables (via :meth:`DocXTableRef.format_table`) and the plain ones no caption
    ties to a paradoc table, so the two look alike.
    """
    from .reference_helper import _is_numbered_link

    tbl.style = tbl_format.style
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, row in enumerate(tbl.rows):
        for cell in row.cells:
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            for paragraph in cell.paragraphs:
                paragraph.alignment = WD_PARAGRAPH_ALIGNMENT.RIGHT
                # A reference becomes a field, which takes over the font; a link the author wrote keeps its own.
                references = [link for link in paragraph.hyperlinks if _is_numbered_link(link._hyperlink)]
                for run in [*paragraph.runs, *(run for link in references for run in link.runs)]:
                    font = run.font
                    font.name = tbl_format.font_style
                    font.size = Pt(tbl_format.font_size)
                    font.bold = i == 0
    tbl.autofit = True


@dataclass
class DocXTableRef:
    """Reference to a table in a Word document with associated metadata."""

    table_ref: Table = None
    docx_table: DocxTable = None
    docx_caption: Paragraph = None
    docx_following_pg: Paragraph = None
    is_appendix: bool = False
    document_index: int = None
    actual_bookmark_name: str = None  # Store the actual Word-style bookmark name
    keep_caption_runs: bool = False  # The caption paragraph's own runs are the caption, without its number

    def is_complete(self) -> bool:
        """Check if all required document elements are present."""
        docx_attr = [self.docx_caption, self.docx_table, self.docx_following_pg]
        return all([x is not None for x in docx_attr])

    def get_content_cell0_pg(self) -> Paragraph:
        """Get the first paragraph of the first content cell (row 1, col 0)."""
        tbl = self.docx_table
        return tbl.rows[1].cells[0].paragraphs[0]

    def format_table(
        self,
        is_appendix: bool,
        restart_caption_numbering: bool = False,
        reference_helper=None,
        chapter_numbering: bool = True,
    ):
        """Format the table and its caption with proper styling and numbering.

        Args:
            is_appendix: Whether this table is in the appendix
            restart_caption_numbering: Whether to restart caption numbering
            reference_helper: Optional ReferenceHelper instance for managing cross-references
        """
        from .bookmarks import add_bookmark_around_seq_field
        from .captions import rebuild_caption

        tbl = self.docx_table
        tbl_format = self.table_ref.format

        # Format content of table
        logger.info(f'Changed Table style from "{tbl.style}" to "{tbl_format.style}"')
        apply_table_format(tbl, tbl_format)

        # Format table Caption
        self.docx_caption.paragraph_format.alignment = WD_PARAGRAPH_ALIGNMENT.CENTER

        rebuild_caption(
            self.docx_caption,
            "Table",
            None if self.keep_caption_runs else self.table_ref.caption,
            is_appendix,
            restart_caption_numbering,
            chapter_numbering=chapter_numbering,
        )

        # Add bookmark around the caption number for Word cross-references
        if self.table_ref.link_name_override or self.table_ref.name:
            table_id = self.table_ref.link_name_override or self.table_ref.name

            # Use ReferenceHelper if provided
            if reference_helper:
                # Register the table and get Word-style bookmark
                bookmark_name = reference_helper.register_table(table_id, self.docx_caption)
                self.actual_bookmark_name = bookmark_name
                # Apply the bookmark to the caption paragraph
                add_bookmark_around_seq_field(self.docx_caption, bookmark_name)
            else:
                # Fallback to old method
                bookmark_name = f"tbl:{table_id}"
                # Capture the actual bookmark name that was created
                self.actual_bookmark_name = add_bookmark_around_seq_field(self.docx_caption, bookmark_name)

        for run in self.docx_caption.runs:
            run.font.name = tbl_format.font_style

        # Fix formatting before Table
        self.docx_caption.paragraph_format.space_before = Pt(18)

        # Fix formatting after Table
        self.docx_following_pg.paragraph_format.space_before = Pt(22)

    def substitute_back_temp_var(self):
        """Substitute temporary variable back with actual data value."""
        pg_0 = self.get_content_cell0_pg()

        df = self.table_ref.df
        col_name = df.columns[0]
        res = df.iloc[0, df.columns.get_loc(col_name)]
        fmt = self.table_ref.format.float_fmt

        use_decimals = True
        if len(self.docx_table.rows) > 1:
            try:
                row2 = self.docx_table.rows[2].cells[0].paragraphs[0]
            except IndexError as e:
                logger.error(f"Second row not used by table. Using first error: '{e}'")
                row2 = self.docx_table.rows[1].cells[0].paragraphs[0]

            if "." not in row2.text:
                use_decimals = False
        if fmt is None or use_decimals is False:
            pg_0.text = f"{res}"
        else:
            pg_0.text = f"{res:{fmt}}"


@dataclass
class DocXFigureRef:
    """Reference to a figure in a Word document with associated metadata."""

    figure_ref: Figure = None
    docx_figure: Paragraph = None
    docx_caption: Paragraph = None
    docx_following_pg: Paragraph = None
    is_appendix: bool = False
    document_index: int = None
    actual_bookmark_name: str = None  # Store the actual Word-style bookmark name
    keep_caption_runs: bool = False  # The caption paragraph's own runs are the caption, without its number

    def format_figure(
        self,
        is_appendix: bool,
        restart_caption_numbering: bool,
        reference_helper=None,
        chapter_numbering: bool = True,
    ):
        """Format the figure caption with proper styling and numbering.

        Args:
            is_appendix: Whether this figure is in the appendix
            restart_caption_numbering: Whether to restart caption numbering
            reference_helper: Optional ReferenceHelper instance for managing cross-references
        """
        from .bookmarks import add_bookmark_around_seq_field
        from .captions import rebuild_caption

        figure_format = self.figure_ref.format
        self.docx_caption.paragraph_format.alignment = WD_PARAGRAPH_ALIGNMENT.CENTER

        # Rebuild caption without bookmark
        rebuild_caption(
            self.docx_caption,
            "Figure",
            None if self.keep_caption_runs else self.figure_ref.caption,
            is_appendix,
            restart_caption_numbering,
            chapter_numbering=chapter_numbering,
        )

        # Add bookmark around the caption number (SEQ field) for Word cross-references
        if self.figure_ref.reference:
            # Use ReferenceHelper if provided
            if reference_helper:
                # Strip the "fig:" prefix from the reference if present
                semantic_id = self.figure_ref.reference
                if semantic_id.startswith("fig:"):
                    semantic_id = semantic_id[4:]

                # Register the figure and get Word-style bookmark
                bookmark_name = reference_helper.register_figure(semantic_id, self.docx_caption)
                self.actual_bookmark_name = bookmark_name
                # Apply the bookmark to the caption paragraph
                add_bookmark_around_seq_field(self.docx_caption, bookmark_name)
            else:
                # Fallback to old method
                bookmark_name = f"fig:{self.figure_ref.reference}"
                # Capture the actual bookmark name that was created
                self.actual_bookmark_name = add_bookmark_around_seq_field(self.docx_caption, bookmark_name)

        for run in self.docx_caption.runs:
            run.font.name = figure_format.font_style


@dataclass
class DocXEquationRef:
    """Reference to an equation in a Word document with associated metadata."""

    semantic_id: str = None  # e.g., "maxwell_equation" from "eq:maxwell_equation"
    docx_equation: Paragraph = None  # The paragraph containing the equation
    docx_caption: Paragraph = None  # The caption paragraph (not used for inline captions)
    is_appendix: bool = False
    document_index: int = None
    actual_bookmark_name: str = None  # Store the actual Word-style bookmark name

    def format_equation(
        self,
        is_appendix: bool,
        restart_caption_numbering: bool = False,
        reference_helper=None,
        chapter_numbering: bool = True,
    ):
        """Format the equation by replacing pandoc-crossref's number with proper SEQ field caption.

        Pandoc-crossref adds a number like "(1)" to equations. This method:
        1. Finds and removes the pandoc-crossref number (e.g., "(1)", "(2)")
        2. Replaces it with proper caption "(Eq. 1.1)" with SEQ fields
        3. Wraps a bookmark around just the caption for cross-referencing

        The result is an equation like:
        E = mc^2                                                (Eq. 1.1)

        Args:
            is_appendix: Whether this equation is in the appendix
            restart_caption_numbering: Whether to restart caption numbering
            reference_helper: Optional ReferenceHelper instance for managing cross-references
        """
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        from .bookmarks import generate_word_bookmark_name
        from .fields import add_seq_reference

        if not self.docx_equation or not self.semantic_id:
            return

        # Get the equation paragraph
        eq_para = self.docx_equation
        p_element = eq_para._p

        # Add vertical spacing above and below the equation
        from docx.enum.text import WD_TAB_ALIGNMENT
        from docx.shared import Inches, Pt

        # Add spacing before and after the equation paragraph (6pt above and below)
        eq_para.paragraph_format.space_before = Pt(6)
        eq_para.paragraph_format.space_after = Pt(6)

        # Set up a right-aligned tab stop for the equation number
        # Standard Word page width with 1" margins on each side means ~6.5" content width
        tab_stops = eq_para.paragraph_format.tab_stops
        tab_stops.add_tab_stop(Inches(6.5), WD_TAB_ALIGNMENT.RIGHT)

        # Find and remove pandoc-crossref's equation number (e.g., "(1)", "(2)")
        # Pandoc-crossref places the number INSIDE the oMath element, typically in m:t elements
        # We need to find and remove those text elements that contain just a number

        logger.debug(f"[Equation] Searching for pandoc number in equation {self.semantic_id}")

        # Look for the number inside oMath elements
        # The structure is typically: oMath > ... > m:r > m:t with text like "(1)", "(1.1)", "(A.1)"
        # Pandoc-crossref places this at the VERY END of the math element
        math_ns = {"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
        math_elements = p_element.findall(".//m:oMath", namespaces=math_ns)

        for math_elem in math_elements:
            # Find all m:r (math runs) within this oMath
            math_runs = math_elem.findall(".//m:r", namespaces=math_ns)

            logger.debug(f"[Equation] Found {len(math_runs)} math runs in oMath element")

            run_texts = [
                "".join(t.text for t in m_run.findall(".//m:t", namespaces=math_ns) if t.text).strip()
                for m_run in math_runs
            ]

            # Pandoc-crossref emits the trailing number as '(' ... ')' across 3 or more runs
            # (e.g. '(', '1.1', ')', or '(', 'A', '.1', ')', or '(', '1', '−', '1', ')'),
            # or potentially in a single '(1.1)' run.
            remove_from = None
            if run_texts and run_texts[-1] == ")":
                for idx in range(len(run_texts) - 2, -1, -1):
                    if run_texts[idx] == "(":
                        if _PANDOC_EQ_NUMBER_RE.match("".join(run_texts[idx + 1 : -1])):
                            remove_from = idx
                        break
                    if run_texts[idx] == ")":
                        break
            elif (
                run_texts
                and run_texts[-1].startswith("(")
                and run_texts[-1].endswith(")")
                and _PANDOC_EQ_NUMBER_RE.match(run_texts[-1][1:-1].strip())
            ):
                remove_from = len(run_texts) - 1

            if remove_from is not None:
                logger.debug(f"[Equation] Found pandoc number pattern at end: {run_texts[remove_from:]} - removing")
                for m_run in math_runs[remove_from:]:
                    m_run.getparent().remove(m_run)
            else:
                logger.debug("[Equation] No pandoc number pattern found at end")

        # Also check for numbers in regular text runs outside oMath (fallback)
        runs = p_element.findall(
            ".//w:r", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        )
        pandoc_number_run = None

        for run in runs:
            # Skip runs that contain math elements (oMath) - we already handled those
            if run.find(".//m:oMath", namespaces=math_ns):
                continue

            t_elements = run.findall(
                ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            )
            for t_elem in t_elements:
                if t_elem.text:
                    text = t_elem.text.strip()
                    # Match patterns like "(1)", "(1.1)", "(A.1)", etc.
                    if _PANDOC_EQ_RUN_RE.match(text):
                        logger.debug(f"[Equation] Found pandoc number in regular run: '{t_elem.text}' in run")
                        pandoc_number_run = run
                        break
            if pandoc_number_run is not None:
                break

        if not pandoc_number_run:
            logger.debug(f"[Equation] No pandoc number found in regular runs for equation {self.semantic_id}")

        # Remove the old eq: bookmark if it exists
        old_bookmark_name = f"eq:{self.semantic_id}"
        bookmark_starts = p_element.findall(
            ".//w:bookmarkStart", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        )
        bookmark_ends = p_element.findall(
            ".//w:bookmarkEnd", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        )

        for bm_start in bookmark_starts:
            if bm_start.get(qn("w:name")) == old_bookmark_name:
                bm_id = bm_start.get(qn("w:id"))
                # Remove this bookmark start
                bm_start.getparent().remove(bm_start)
                # Remove matching bookmark end
                for bm_end in bookmark_ends:
                    if bm_end.get(qn("w:id")) == bm_id:
                        bm_end.getparent().remove(bm_end)
                        break
                break

        # If we found pandoc's number, we'll replace it in place
        # Otherwise, add at the end of the paragraph
        insertion_point = pandoc_number_run if pandoc_number_run else None

        # Build the caption with SEQ fields
        # Format: "(Eq. STYLEREF.SEQ)" but bookmark wraps only "Eq. STYLEREF.SEQ" (without parentheses)
        from .captions import CHAPTER_SEPARATOR, chapter_styleref, seq_instruction

        # Create runs for the caption
        # First, add a tab to push the number to the right
        tab_run_elem = p_element._new_r()
        tab_elem = OxmlElement("w:tab")
        tab_run_elem.append(tab_elem)

        # Opening parenthesis (OUTSIDE bookmark)
        open_paren_run_elem = p_element._new_r()
        t_elem = OxmlElement("w:t")
        t_elem.text = "("
        open_paren_run_elem.append(t_elem)

        # Use ReferenceHelper if provided to get Word-style bookmark
        if reference_helper:
            bookmark_name = reference_helper.register_equation(self.semantic_id, eq_para)
            self.actual_bookmark_name = bookmark_name
        else:
            bookmark_name, bookmark_id_str = generate_word_bookmark_name()
            self.actual_bookmark_name = bookmark_name
            bookmark_id_str = str(random.randint(1, 999999))

        # Bookmark start
        bookmark_start = OxmlElement("w:bookmarkStart")
        bookmark_start.set(
            qn("w:id"), bookmark_id_str if "bookmark_id_str" in locals() else str(random.randint(1, 999999))
        )
        bookmark_start.set(qn("w:name"), bookmark_name)

        # "Eq. " text
        eq_label_run_elem = p_element._new_r()
        t_elem = OxmlElement("w:t")
        t_elem.set(qn("xml:space"), "preserve")
        t_elem.text = "Eq. "
        eq_label_run_elem.append(t_elem)

        # STYLEREF field for chapter number
        styleref_run_elem = p_element._new_r()
        add_seq_reference(
            styleref_run_elem, chapter_styleref(is_appendix), eq_para, placeholder="A" if is_appendix else "1"
        )

        # Chapter separator
        hyphen_run_elem = p_element._new_r()
        t_elem = OxmlElement("w:t")
        t_elem.text = CHAPTER_SEPARATOR
        hyphen_run_elem.append(t_elem)

        # SEQ field for equation number
        seq_run_elem = p_element._new_r()
        add_seq_reference(
            seq_run_elem, seq_instruction("Equation", restart_caption_numbering, chapter_numbering), eq_para
        )
        chapter_runs = [styleref_run_elem, hyphen_run_elem] if chapter_numbering else []

        # Bookmark end (wraps "Eq. 1.1" without parentheses)
        bookmark_end = OxmlElement("w:bookmarkEnd")
        bookmark_end.set(qn("w:id"), bookmark_start.get(qn("w:id")))

        # Closing parenthesis (OUTSIDE bookmark)
        close_paren_run_elem = p_element._new_r()
        t_elem = OxmlElement("w:t")
        t_elem.text = ")"
        close_paren_run_elem.append(t_elem)

        if insertion_point:
            # Replace pandoc's number with our caption
            # Insert all caption elements before the pandoc number run
            insertion_point.addprevious(tab_run_elem)
            insertion_point.addprevious(open_paren_run_elem)
            insertion_point.addprevious(bookmark_start)
            insertion_point.addprevious(eq_label_run_elem)
            for elem in chapter_runs:
                insertion_point.addprevious(elem)
            insertion_point.addprevious(seq_run_elem)
            insertion_point.addprevious(bookmark_end)
            insertion_point.addprevious(close_paren_run_elem)
            # Remove the old pandoc number
            insertion_point.getparent().remove(insertion_point)
        else:
            # No pandoc number found, append to end
            p_element.append(tab_run_elem)
            p_element.append(open_paren_run_elem)
            p_element.append(bookmark_start)
            p_element.append(eq_label_run_elem)
            for elem in chapter_runs:
                p_element.append(elem)
            p_element.append(seq_run_elem)
            p_element.append(bookmark_end)
            p_element.append(close_paren_run_elem)
