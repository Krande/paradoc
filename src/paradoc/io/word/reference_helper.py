"""Reference management system for Word cross-references.

This module provides a centralized ReferenceHelper class that manages all cross-references
(figures, tables, equations) throughout the Word document compilation process.

Key Features:
- Maintains a registry of all cross-referenceable items
- Generates Word-compatible bookmark names
- Tracks both semantic names (e.g., "fig:test_figure") and Word-style names (e.g., "_Ref306075071")
- Provides methods to create REF fields that correctly point to bookmarks
- Ensures proper linking between references and their targets
"""

import random
import re
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Dict, List, Optional

import pandas as pd
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from paradoc.common import Figure, Table
from paradoc.config import logger

from .captions import strip_caption_number
from .fields import create_ref_field_runs, create_text_run, split_run
from .utils import iter_block_items


def _label_of(reference: Optional[str]) -> str:
    """The bare label in a reference as OneDoc stores it: "a" for "a", "fig:a" and "a width=50%"."""
    return ((reference or "").removeprefix("fig:").split() or [""])[0]


#: The number in a link that pandoc-crossref made, with the label before it: "Figure\xa01", or only "1".
_LINK_NUMBER = re.compile(r"(?:^\D*\xa0)?(?<![\w.])\d+(?:[.\-]\d+)*(?!\w)")


def _is_top_level(p_element) -> bool:
    """Whether a paragraph stands in the body itself, not in a table cell, a text box or a footnote."""
    return p_element.getparent().tag == qn("w:body")


def _link_text(link) -> str:
    return "".join(t.text or "" for t in link.iter(qn("w:t")))


def _is_numbered_link(link) -> bool:
    """Whether a link shows the number of a figure, table or equation, rather than words of the author's."""
    is_reference = (link.get(qn("w:anchor")) or "").startswith(("fig:", "tbl:", "eq:"))
    return is_reference and _LINK_NUMBER.search(_link_text(link)) is not None


def _free_words(link) -> None:
    """Move the words around the number, as in "[see @fig:a, left]", out of a link that a field replaces."""
    match = _LINK_NUMBER.search(_link_text(link))
    position = 0
    for run in list(link.iterchildren(qn("w:r"))):
        text = Run(run, None).text
        if position < match.start() < position + len(text):
            run, position, text = (
                split_run(run, match.start() - position),
                match.start(),
                text[match.start() - position :],
            )
        if position < match.end() < position + len(text):
            split_run(run, match.end() - position)
        position += len(text)

    position, after = 0, link
    for child in list(link):
        length = len(Run(child, None).text) if child.tag == qn("w:r") else 0
        if position < match.start():
            link.addprevious(child)
        elif position >= match.end():
            after.addnext(child)
            after = child
        else:
            position += length
            continue
        position += length
        _drop_link_style(child)


def _drop_link_style(element) -> None:
    for style in list(element.iter(qn("w:rStyle"))):
        if style.get(qn("w:val")) == "Hyperlink":
            style.getparent().remove(style)


def _format_runs(runs, properties) -> None:
    """Give a field's runs the formatting of the text it replaces, apart from the look of a link."""
    if properties is None:
        return
    properties = deepcopy(properties)
    _drop_link_style(properties)
    if len(properties):
        for run in runs:
            run.insert(0, deepcopy(properties))


class ReferenceType(Enum):
    """Types of cross-referenceable items."""

    FIGURE = "Figure"
    TABLE = "Table"
    EQUATION = "Eq"


@dataclass
class ReferenceItem:
    """Represents a single cross-referenceable item (figure, table, or equation).

    Attributes:
        ref_type: The type of reference (FIGURE, TABLE, or EQUATION)
        semantic_id: The semantic identifier (e.g., "test_figure" from "fig:test_figure")
        word_bookmark: The Word-style bookmark name (e.g., "_Ref306075071")
        display_number: The display number (e.g., "1.1", "2.3", "A.1")
        caption_paragraph: The actual Word paragraph containing the caption
        document_order: Sequential order in the document (0, 1, 2, ...)
    """

    ref_type: ReferenceType
    semantic_id: str
    word_bookmark: str
    display_number: Optional[str] = None
    caption_paragraph: Optional[Paragraph] = None
    document_order: int = 0


@dataclass
class HyperlinkReference:
    """Represents a hyperlink-based cross-reference that needs to be converted.

    This dataclass holds all necessary information to replace a hyperlink with
    a proper native Word cross-reference using REF and SEQ fields.

    Attributes:
        paragraph: The Word paragraph containing the hyperlink
        hyperlink_element: The XML element of the hyperlink
        anchor: The hyperlink anchor (e.g., "fig:test_figure")
        hyperlink_text: The text inside the hyperlink (e.g., "1")
        ref_type: The type of reference (FIGURE, TABLE, or EQUATION)
        semantic_id: The semantic identifier (e.g., "test_figure")
        word_bookmark: The Word-style bookmark name to reference (e.g., "_Ref306075071")
        label: The label for the REF field (e.g., "Figure", "Table", "Eq")
        prefix_text: The text before the hyperlink that should be removed (e.g., "fig.")
        prefix_run_element: The XML run element containing the prefix text (if any)
        element_index: Index of the hyperlink in the paragraph's children
    """

    paragraph: Paragraph
    hyperlink_element: Any  # XML element
    anchor: str
    hyperlink_text: str
    ref_type: ReferenceType
    semantic_id: str
    word_bookmark: str
    label: str
    prefix_text: Optional[str] = None
    prefix_run_element: Optional[Any] = None
    element_index: int = 0

    def __repr__(self) -> str:
        """Succinct, descriptive representation used for debugging/logging.

        Format example:
            HyperLink(refType=Table, refNum=1, anchor="tbl:'current_metrics'", pg="...two words before... Table 1 ...two words after...")

        Notes:
        - "pg" shows 2 words before and 2 words after the cross-reference location in the paragraph.
        - The cross-reference in the middle is normalized to "{label} {refNum}" regardless of how it is abbreviated in the paragraph.
        """
        try:
            # Normalize number
            ref_num = (self.hyperlink_text or "").strip().rstrip(".")
            label = self.ref_type.value if getattr(self, "ref_type", None) else (self.label or "")

            # Attempt to extract two words before and after around our hyperlink element
            before_words: List[str] = []
            after_words: List[str] = []

            p_element = getattr(self.paragraph, "_p", None)
            target_elem = self.hyperlink_element

            def _text_from_element(elem: Any) -> str:
                # Gather all w:t text under element
                parts: List[str] = []
                for t in elem.findall(
                    ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                ):
                    if t.text:
                        parts.append(t.text)
                    else:
                        parts.append("")
                return "".join(parts)

            def _tokenize_words(s: str) -> List[str]:
                # Keep only word-like tokens; ignore punctuation for context windows
                return [tok for tok in re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)?", s)]

            if p_element is not None and target_elem is not None:
                children = list(p_element)

                # Resolve index of our hyperlink in current paragraph children
                idx = None
                # Prefer stored element_index if it still matches the same element
                if 0 <= self.element_index < len(children) and children[self.element_index] is target_elem:
                    idx = self.element_index
                else:
                    # Fallback: locate by identity
                    for i, ch in enumerate(children):
                        if ch is target_elem:
                            idx = i
                            break

                if idx is not None:
                    # Build text before and after by concatenating siblings' text
                    before_text = "".join(_text_from_element(e) for e in children[:idx])
                    after_text = "".join(_text_from_element(e) for e in children[idx + 1 :])

                    # Remove known prefix abbreviation from the boundary of before_text
                    if self.prefix_text:
                        before_text = re.sub(re.escape(self.prefix_text) + r"\s*$", " ", before_text)

                    before_tokens = _tokenize_words(before_text)
                    after_tokens = _tokenize_words(after_text)

                    before_words = before_tokens[-2:] if len(before_tokens) >= 2 else before_tokens
                    after_words = after_tokens[:2] if len(after_tokens) >= 2 else after_tokens

            # Compose page context string
            parts = []
            if before_words:
                parts.append(" ".join(before_words))
            # The cross-reference itself, normalized to "Label N"
            center = f"{label} {ref_num}".strip()
            if center:
                parts.append(center)
            if after_words:
                parts.append(" ".join(after_words))

            pg = " ".join(p for p in parts if p)
            # Collapse multiple spaces
            pg = re.sub(r"\s+", " ", pg).strip()

            # Anchor formatted as in example: anchor="tbl:'semantic'"
            anchor_repr = self.anchor
            # Ensure quotes around semantic id part if present
            if ":" in anchor_repr:
                kind, sem = anchor_repr.split(":", 1)
                anchor_repr = f"{kind}:'{sem}'"

            return f'HyperLink(refType={label}, refNum={ref_num}, anchor="{anchor_repr}", pg="{pg}")'
        except Exception:
            # Fallback simple representation
            return f"HyperLink(refType={getattr(self.ref_type, 'value', self.label)}, refNum={self.hyperlink_text}, anchor=\"{self.anchor}\")"


class ReferenceHelper:
    """Central manager for all cross-references in a Word document.

    This class maintains a registry of all figures, tables, and equations,
    generates consistent bookmark names, and provides utilities for converting
    text references to REF fields.

    Usage:
        helper = ReferenceHelper()

        # Register a figure when formatting it
        bookmark = helper.register_figure("test_figure", caption_para)

        # Later, convert all text references to REF fields
        helper.convert_all_references(document)
    """

    def __init__(self):
        """Initialize the reference helper with empty registries."""
        self._figures: Dict[str, ReferenceItem] = {}
        self._tables: Dict[str, ReferenceItem] = {}
        self._equations: Dict[str, ReferenceItem] = {}
        self._all_items: List[ReferenceItem] = []  # All items in document order
        self._bookmark_counter = 0

    def _generate_word_bookmark(self) -> str:
        """Generate a unique Word-style bookmark name.

        Returns:
            A bookmark name like "_Ref306075071"
        """
        # Generate random 9-digit number for Word-style bookmark
        random_id = random.randint(100000000, 999999999)
        return f"_Ref{random_id}"

    def register_figure(self, semantic_id: str, caption_para: Optional[Paragraph] = None) -> str:
        """Register a figure and get its Word bookmark name.

        Args:
            semantic_id: The semantic identifier (e.g., "test_figure")
            caption_para: Optional caption paragraph for this figure

        Returns:
            The Word-style bookmark name to use
        """
        if semantic_id in self._figures:
            # Already registered, return existing bookmark
            return self._figures[semantic_id].word_bookmark

        bookmark = self._generate_word_bookmark()
        item = ReferenceItem(
            ref_type=ReferenceType.FIGURE,
            semantic_id=semantic_id,
            word_bookmark=bookmark,
            caption_paragraph=caption_para,
            document_order=len(self._all_items),
        )
        self._figures[semantic_id] = item
        self._all_items.append(item)
        return bookmark

    def register_table(self, semantic_id: str, caption_para: Optional[Paragraph] = None) -> str:
        """Register a table and get its Word bookmark name.

        Args:
            semantic_id: The semantic identifier (e.g., "results_table")
            caption_para: Optional caption paragraph for this table

        Returns:
            The Word-style bookmark name to use
        """
        if semantic_id in self._tables:
            # Already registered, return existing bookmark
            return self._tables[semantic_id].word_bookmark

        bookmark = self._generate_word_bookmark()
        item = ReferenceItem(
            ref_type=ReferenceType.TABLE,
            semantic_id=semantic_id,
            word_bookmark=bookmark,
            caption_paragraph=caption_para,
            document_order=len(self._all_items),
        )
        self._tables[semantic_id] = item
        self._all_items.append(item)
        return bookmark

    def register_equation(self, semantic_id: str, caption_para: Optional[Paragraph] = None) -> str:
        """Register an equation and get its Word bookmark name.

        Args:
            semantic_id: The semantic identifier (e.g., "maxwell_equation")
            caption_para: Optional caption paragraph for this equation

        Returns:
            The Word-style bookmark name to use
        """
        if semantic_id in self._equations:
            # Already registered, return existing bookmark
            return self._equations[semantic_id].word_bookmark

        bookmark = self._generate_word_bookmark()
        item = ReferenceItem(
            ref_type=ReferenceType.EQUATION,
            semantic_id=semantic_id,
            word_bookmark=bookmark,
            caption_paragraph=caption_para,
            document_order=len(self._all_items),
        )
        self._equations[semantic_id] = item
        self._all_items.append(item)
        return bookmark

    def get_figure_bookmark(self, semantic_id: str) -> Optional[str]:
        """Get the Word bookmark for a registered figure.

        Args:
            semantic_id: The semantic identifier

        Returns:
            The Word bookmark name, or None if not found
        """
        item = self._figures.get(semantic_id)
        return item.word_bookmark if item else None

    def get_table_bookmark(self, semantic_id: str) -> Optional[str]:
        """Get the Word bookmark for a registered table.

        Args:
            semantic_id: The semantic identifier

        Returns:
            The Word bookmark name, or None if not found
        """
        item = self._tables.get(semantic_id)
        return item.word_bookmark if item else None

    def get_equation_bookmark(self, semantic_id: str) -> Optional[str]:
        """Get the Word bookmark for a registered equation.

        Args:
            semantic_id: The semantic identifier

        Returns:
            The Word bookmark name, or None if not found
        """
        item = self._equations.get(semantic_id)
        return item.word_bookmark if item else None

    def extract_hyperlink_references(self, document, footnotes=None) -> List[HyperlinkReference]:
        """Extract all hyperlink-based cross-references from the document.

        This method scans the document for hyperlinks created by pandoc-crossref
        (with linkReferences: true) and returns structured information about each
        reference that needs to be converted to a native Word REF field.

        Uses the ReferenceHelper registry to map pandoc-crossref anchors (like "fig:trends")
        to the Word-style bookmarks (like "_Ref123456789") that were created when formatting captions.

        Every paragraph counts: in the text, in tables and tables within them, in text boxes and in footnotes.
        Outside the text a link stays if it shows words of the author's or if its target has no number in Word.

        Args:
            document: The Word document to scan
            footnotes: The root element of its footnotes, if they are to be scanned too

        Returns:
            List of HyperlinkReference objects containing all information needed
            for conversion to REF fields
        """
        logger.info("[ReferenceHelper] Extracting hyperlink-based cross-references")

        # Build mapping from pandoc-crossref anchors to Word bookmarks using the registry
        # This is more reliable than scanning the document
        anchor_to_bookmark = {}  # Maps anchor (e.g., "fig:test_figure") to Word bookmark name
        anchor_to_info = {}  # Maps anchor to metadata (type, label, etc.)

        logger.debug("[ReferenceHelper] Building anchor-to-bookmark mapping from registry...")

        # Map figures
        for semantic_id, item in self._figures.items():
            anchor = f"fig:{semantic_id}"
            anchor_to_bookmark[anchor] = item.word_bookmark
            anchor_to_info[anchor] = {
                "ref_type": item.ref_type,
                "semantic_id": semantic_id,
                "label": "Figure",
                "word_bookmark": item.word_bookmark,
            }
            logger.debug(f"[ReferenceHelper]   Registered figure: {anchor} -> {item.word_bookmark}")

        # Map tables
        for semantic_id, item in self._tables.items():
            anchor = f"tbl:{semantic_id}"
            anchor_to_bookmark[anchor] = item.word_bookmark
            anchor_to_info[anchor] = {
                "ref_type": item.ref_type,
                "semantic_id": semantic_id,
                "label": "Table",
                "word_bookmark": item.word_bookmark,
            }
            logger.debug(f"[ReferenceHelper]   Registered table: {anchor} -> {item.word_bookmark}")

        # Map equations
        for semantic_id, item in self._equations.items():
            anchor = f"eq:{semantic_id}"
            anchor_to_bookmark[anchor] = item.word_bookmark
            anchor_to_info[anchor] = {
                "ref_type": item.ref_type,
                "semantic_id": semantic_id,
                "label": "Eq",
                "word_bookmark": item.word_bookmark,
            }
            logger.debug(f"[ReferenceHelper]   Registered equation: {anchor} -> {item.word_bookmark}")

        logger.info(f"[ReferenceHelper] Built mapping for {len(anchor_to_bookmark)} registered items")

        # Scan document for hyperlink references
        hyperlink_refs = []

        logger.debug("[ReferenceHelper] Scanning for hyperlink references...")

        links_by_paragraph = {}
        for root in (document.element.body, footnotes):
            for link in root.iter(qn("w:hyperlink")) if root is not None else ():
                links_by_paragraph.setdefault(next(link.iterancestors(qn("w:p"))), []).append(link)

        for p_element, hyperlinks in links_by_paragraph.items():
            block = Paragraph(p_element, document)
            top_level = _is_top_level(p_element)

            # Convert to list for proper indexing (to find position in parent)
            children = list(p_element)

            # Scan all hyperlink elements found
            for hyperlink_elem in hyperlinks:
                # Find the index of this hyperlink in the paragraph's children
                elem_index = -1
                try:
                    elem_index = children.index(hyperlink_elem)
                except ValueError:
                    # Hyperlink is not a direct child, find its ancestor that is
                    for idx, child in enumerate(children):
                        if hyperlink_elem in child.iter():
                            elem_index = idx
                            break

                if hyperlink_elem.tag != qn("w:hyperlink"):
                    continue

                anchor = hyperlink_elem.get(qn("w:anchor"))
                if not anchor:
                    continue

                # Check if this looks like a pandoc-crossref anchor
                if not (anchor.startswith("fig:") or anchor.startswith("tbl:") or anchor.startswith("eq:")):
                    continue

                hyperlink_text = _link_text(hyperlink_elem)

                # Try to find the target bookmark for this anchor
                info = anchor_to_info.get(anchor)

                if not top_level and not _is_numbered_link(hyperlink_elem):
                    continue

                if not info and not top_level:
                    logger.warning(
                        f"[ReferenceHelper]   Hyperlink {anchor} has no caption bookmark - left as pandoc wrote it"
                    )
                    continue

                if not info:
                    # This hyperlink references something that doesn't have a caption/bookmark yet
                    # Infer the type and label from the anchor prefix, and create a bookmark
                    logger.warning(
                        f"[ReferenceHelper]   Hyperlink {anchor} has no caption bookmark - will auto-register"
                    )

                    if anchor.startswith("fig:"):
                        ref_type = ReferenceType.FIGURE
                        semantic_id = anchor[4:]
                        label = "Figure"
                        word_bookmark = self.register_figure(semantic_id)
                    elif anchor.startswith("tbl:"):
                        ref_type = ReferenceType.TABLE
                        semantic_id = anchor[4:]
                        label = "Table"
                        word_bookmark = self.register_table(semantic_id)
                    elif anchor.startswith("eq:"):
                        ref_type = ReferenceType.EQUATION
                        semantic_id = anchor[3:]
                        label = "Eq"
                        word_bookmark = self.register_equation(semantic_id)
                    else:
                        continue
                else:
                    # Use info from the caption we found
                    ref_type = info["ref_type"]
                    semantic_id = info["semantic_id"]
                    word_bookmark = info["word_bookmark"]
                    label = info["label"]

                # Look for prefix text in the previous run
                prefix_text = None
                prefix_run_element = None

                if elem_index > 0:
                    prev_child = children[elem_index - 1]
                    if prev_child.tag == qn("w:r"):
                        # Extract text from the run
                        prev_text = ""
                        for text_elem in prev_child.findall(
                            ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                        ):
                            prev_text += text_elem.text or ""

                        # Check if it ends with a prefix pattern (with optional trailing whitespace)
                        prefix_pattern = r"(fig\.|tbl\.|eq\.)\s*$"
                        match = re.search(prefix_pattern, prev_text, re.IGNORECASE)
                        if match:
                            prefix_text = match.group()
                            prefix_run_element = prev_child

                # Create HyperlinkReference object
                hyperlink_ref = HyperlinkReference(
                    paragraph=block,
                    hyperlink_element=hyperlink_elem,
                    anchor=anchor,
                    hyperlink_text=hyperlink_text,
                    ref_type=ref_type,
                    semantic_id=semantic_id,
                    word_bookmark=word_bookmark,
                    label=label,
                    prefix_text=prefix_text,
                    prefix_run_element=prefix_run_element,
                    element_index=elem_index,
                )

                hyperlink_refs.append(hyperlink_ref)
                logger.debug(
                    f"[ReferenceHelper]   Found: {anchor} -> {word_bookmark} "
                    f"(label={label}, prefix='{prefix_text}')"
                )

        logger.info(f"[ReferenceHelper] Extracted {len(hyperlink_refs)} hyperlink references")

        return hyperlink_refs

    def get_all_figure_bookmarks_in_order(self) -> List[str]:
        """Get all figure bookmarks in document order.

        Returns:
            List of Word bookmark names for figures
        """
        figure_items = [item for item in self._all_items if item.ref_type == ReferenceType.FIGURE]
        return [item.word_bookmark for item in figure_items]

    def get_all_table_bookmarks_in_order(self) -> List[str]:
        """Get all table bookmarks in document order.

        Returns:
            List of Word bookmark names for tables
        """
        table_items = [item for item in self._all_items if item.ref_type == ReferenceType.TABLE]
        return [item.word_bookmark for item in table_items]

    def get_all_equation_bookmarks_in_order(self) -> List[str]:
        """Get all equation bookmarks in document order.

        Returns:
            List of Word bookmark names for equations
        """
        equation_items = [item for item in self._all_items if item.ref_type == ReferenceType.EQUATION]
        return [item.word_bookmark for item in equation_items]

    def update_display_numbers(self):
        """Update display numbers by scanning caption paragraphs.

        This should be called after all captions have been formatted and before
        converting references to REF fields.
        """
        for item in self._all_items:
            if item.caption_paragraph:
                # Extract the number from the caption text
                # Caption format: "Figure 2.1: Caption text", "Table A.1: Caption text", or without
                # chapter numbering "Figure 7: Caption text". (Older documents: "Figure 2-1".)
                text = item.caption_paragraph.text
                number_match = re.match(r"\s*\S+\s+((?:[A-Z]{1,3}|\d+)[-.]\d+|\d+)\b", text)
                if number_match:
                    item.display_number = number_match.group(1)

    def convert_all_references(self, document, footnotes=None):
        """Convert all text references to REF fields in the document.

        This method scans the entire document for text references (e.g., "Figure 1-1",
        "Table 2-3") and replaces them with proper Word REF fields that point to the
        registered bookmarks.

        In captions, tables, text boxes and footnotes only a number after a no-break space counts, as
        pandoc-crossref writes it: a "Table 1" with a plain space is the caption's own number or content there.

        Args:
            document: The Word document to process
            footnotes: The root element of its footnotes, if they are to be searched too
        """
        logger.info("[ReferenceHelper] Converting all references to REF fields")

        # Build mapping dictionaries and patterns for all reference types
        ref_configs = []

        # Configure figures
        figure_bookmarks = self.get_all_figure_bookmarks_in_order()
        if figure_bookmarks:
            logger.info(f"[ReferenceHelper] Preparing {len(figure_bookmarks)} figure references")
            fig_items = [item for item in self._all_items if item.ref_type == ReferenceType.FIGURE]
            fig_display_to_idx = {}
            fig_sequential_to_idx = {}
            for idx, item in enumerate(fig_items):
                fig_sequential_to_idx[str(idx + 1)] = idx
                if item.display_number:
                    fig_display_to_idx[item.display_number] = idx
                    logger.debug(f"[ReferenceHelper]   Figure #{idx}: {item.display_number} -> {item.word_bookmark}")
                else:
                    logger.debug(f"[ReferenceHelper]   Figure #{idx}: (no display number) -> {item.word_bookmark}")

            ref_configs.append(
                {
                    "label": "Figure",
                    "pattern": re.compile(r"\b(?:Figure|fig\.)[\s\xa0]*(\d+(?:[.\-]\d+)*)", re.IGNORECASE),
                    "bookmarks": figure_bookmarks,
                    "display_to_idx": fig_display_to_idx,
                    "sequential_to_idx": fig_sequential_to_idx,
                    "num_group": 1,
                }
            )

        # Configure tables
        table_bookmarks = self.get_all_table_bookmarks_in_order()
        if table_bookmarks:
            logger.info(f"[ReferenceHelper] Preparing {len(table_bookmarks)} table references")
            tbl_items = [item for item in self._all_items if item.ref_type == ReferenceType.TABLE]
            tbl_display_to_idx = {}
            tbl_sequential_to_idx = {}
            for idx, item in enumerate(tbl_items):
                tbl_sequential_to_idx[str(idx + 1)] = idx
                if item.display_number:
                    tbl_display_to_idx[item.display_number] = idx
                    logger.debug(f"[ReferenceHelper]   Table #{idx}: {item.display_number} -> {item.word_bookmark}")
                else:
                    logger.debug(f"[ReferenceHelper]   Table #{idx}: (no display number) -> {item.word_bookmark}")

            ref_configs.append(
                {
                    "label": "Table",
                    "pattern": re.compile(r"\b(?:Table|tbl\.)[\s\xa0]*(\d+(?:[.\-]\d+)*)", re.IGNORECASE),
                    "bookmarks": table_bookmarks,
                    "display_to_idx": tbl_display_to_idx,
                    "sequential_to_idx": tbl_sequential_to_idx,
                    "num_group": 1,
                }
            )

        # Configure equations
        equation_bookmarks = self.get_all_equation_bookmarks_in_order()
        if equation_bookmarks:
            logger.info(f"[ReferenceHelper] Preparing {len(equation_bookmarks)} equation references")
            eq_items = [item for item in self._all_items if item.ref_type == ReferenceType.EQUATION]
            eq_display_to_idx = {}
            eq_sequential_to_idx = {}
            for idx, item in enumerate(eq_items):
                eq_sequential_to_idx[str(idx + 1)] = idx
                if item.display_number:
                    eq_display_to_idx[item.display_number] = idx
                    logger.debug(f"[ReferenceHelper]   Eq #{idx}: {item.display_number} -> {item.word_bookmark}")
                else:
                    logger.debug(f"[ReferenceHelper]   Eq #{idx}: (no display number) -> {item.word_bookmark}")

            ref_configs.append(
                {
                    "label": "Eq",
                    "pattern": re.compile(r"\b((?:Eq(?:uation)?|eq\.)\s+(\d+(?:[.\-]\d+)*))\b", re.IGNORECASE),
                    "bookmarks": equation_bookmarks,
                    "display_to_idx": eq_display_to_idx,
                    "sequential_to_idx": eq_sequential_to_idx,
                    "num_group": 2,
                }
            )

        caption_styles = {"Image Caption", "Table Caption", "Captioned Figure"}

        # Process all paragraphs ONCE, handling all reference types
        processed_count = 0
        for p_element in [
            p for root in (document.element.body, footnotes) if root is not None for p in root.iter(qn("w:p"))
        ]:
            has_fixed_space = any("\xa0" in (t.text or "") for t in p_element.iter(qn("w:t")))
            if not has_fixed_space and not _is_top_level(p_element):
                continue
            block = Paragraph(p_element, document)
            in_text = _is_top_level(p_element) and block.style.name not in caption_styles
            if not has_fixed_space and not in_text:
                continue

            # Check if paragraph contains any references
            paragraph_text = block.text
            has_refs = any(re.search(cfg["pattern"], paragraph_text) for cfg in ref_configs)
            if not has_refs:
                continue

            # Process this paragraph for ALL reference types at once
            logger.debug(f"[ReferenceHelper] Processing paragraph: {paragraph_text[:80]}")
            self._process_paragraph_all_refs(block, ref_configs, in_text)
            processed_count += 1

        logger.info(f"[ReferenceHelper] Conversion complete: {processed_count} paragraphs processed")

    def _process_paragraph_all_refs(self, paragraph: Paragraph, ref_configs: List[Dict], in_text: bool = True):
        """Process a paragraph to replace ALL reference types with REF fields in one pass.

        Only the text of a reference that resolves to a registered item is replaced. Everything else in
        the paragraph -- runs, links, formulas -- stays as it is, and so does a reference inside a link
        that leads elsewhere.

        Args:
            paragraph: The paragraph to process
            ref_configs: List of reference configurations, each containing:
                - label: The label for REF fields (e.g., "Figure", "Table")
                - pattern: Regex pattern to match references
                - bookmarks: List of bookmark names in order
                - display_to_idx: Mapping of display numbers to indices
                - sequential_to_idx: Mapping of sequential numbers to indices
                - num_group: The regex group containing the number
            in_text: False for a caption, a table cell or a footnote: only what pandoc-crossref wrote is
                replaced, and the field keeps the formatting
        """
        original_text = paragraph.text

        # Find ALL matches from ALL patterns, with their positions
        all_matches = []
        for config in ref_configs:
            for match in config["pattern"].finditer(original_text):
                if not in_text and "\xa0" not in match.group():
                    continue
                all_matches.append({"start": match.start(), "end": match.end(), "match": match, "config": config})

        if not all_matches:
            return

        # Sort matches by position
        all_matches.sort(key=lambda x: x["start"])

        # Check for overlapping matches and keep only the first one for each position
        non_overlapping = []
        last_end = 0
        for m in all_matches:
            if m["start"] >= last_end:
                non_overlapping.append(m)
                last_end = m["end"]

        logger.debug(f"[ReferenceHelper]   Found {len(non_overlapping)} reference(s)")

        ref_fields_added = 0
        # Last one first, so that the positions of the others stay valid
        for match_info in reversed(non_overlapping):
            match = match_info["match"]
            config = match_info["config"]
            label = config["label"]
            num_str = match.group(config["num_group"])

            # The running count goes first: until Word updates the fields every caption shows the same
            # placeholder as its display number ("1", or "1.1" with chapter numbering).
            bookmark_idx = config["sequential_to_idx"].get(num_str, config["display_to_idx"].get(num_str))
            if bookmark_idx is None:
                logger.warning(f"[ReferenceHelper]     WARNING: No mapping for {label} '{num_str}', skipping")
                continue

            if self._replace_text_with_ref_field(
                paragraph, match.start(), match.end(), config["bookmarks"][bookmark_idx], label, not in_text
            ):
                ref_fields_added += 1

        logger.debug(f"[ReferenceHelper]   Completed: {ref_fields_added} REF field(s) added")

    @staticmethod
    def _replace_text_with_ref_field(
        paragraph: Paragraph, start: int, end: int, bookmark: str, label: str, keep_format: bool = False
    ) -> bool:
        """Put a REF field in place of ``paragraph.text[start:end]``, splitting the runs at both ends.

        Returns:
            False, with the paragraph unchanged, if the text is part of a link that leads elsewhere, or is
            the number of an item itself, such as the one behind an equation
        """
        runs = []  # (run, position of its text in the paragraph)
        position = 0
        for item in paragraph.iter_inner_content():
            for run in [item] if isinstance(item, Run) else item.runs:
                if position < end and position + len(run.text) > start:
                    parent = run._r.getparent()
                    if parent is not paragraph._p and not re.match("(fig|tbl|eq):", parent.get(qn("w:anchor")) or ""):
                        return False
                    runs.append((run._r, position))
                position += len(run.text)

        edge = next(runs[0][0].itersiblings(qn("w:bookmarkStart"), qn("w:bookmarkEnd"), preceding=True), None)
        if edge is not None and (edge.get(qn("w:name")) or "").startswith("_Ref"):
            return False

        # A link to the item itself is replaced by the field, which is one.
        for link in {r.getparent() for r, _ in runs} - {paragraph._p}:
            for child in list(link):
                link.addprevious(child)
            paragraph._p.remove(link)

        last_run, last_position = runs[-1]
        split_run(last_run, end - last_position)
        first_run, first_position = runs[0]
        matched = [split_run(first_run, start - first_position), *(r for r, _ in runs[1:])]

        field = OxmlElement("w:p")
        create_ref_field_runs(field, bookmark, label=label)
        if keep_format:
            _format_runs(field, matched[0].rPr)
        for r in list(field):
            matched[0].addprevious(r)
        for r in matched:
            paragraph._p.remove(r)
        return True

    def get_statistics(self) -> Dict[str, int]:
        """Get statistics about registered references.

        Returns:
            Dictionary with counts of each reference type
        """
        return {
            "figures": len(self._figures),
            "tables": len(self._tables),
            "equations": len(self._equations),
            "total": len(self._all_items),
        }

    def convert_all_references_by_hyperlinks(self, document):
        """Convert hyperlink-based references to REF fields in the document.

        This method uses the hyperlinks created by pandoc-crossref (when linkReferences: true)
        instead of regex pattern matching. It's more robust because it directly identifies
        cross-references by their hyperlink anchors pointing to bookmarks.

        Args:
            document: The Word document to process
        """
        logger.info("[ReferenceHelper] Converting hyperlink-based references to REF fields")

        # Build mapping from semantic IDs (e.g., "fig:test_figure") to Word bookmarks
        semantic_to_word_bookmark = {}
        semantic_to_label = {}

        for item in self._all_items:
            # Pandoc-crossref uses "fig:id", "tbl:id", "eq:id" format
            if item.ref_type == ReferenceType.FIGURE:
                semantic_key = f"fig:{item.semantic_id}"
                label = "Figure"
            elif item.ref_type == ReferenceType.TABLE:
                semantic_key = f"tbl:{item.semantic_id}"
                label = "Table"
            elif item.ref_type == ReferenceType.EQUATION:
                semantic_key = f"eq:{item.semantic_id}"
                label = "Eq"
            else:
                continue

            semantic_to_word_bookmark[semantic_key] = item.word_bookmark
            semantic_to_label[semantic_key] = label
            logger.debug(f"[ReferenceHelper]   Mapped '{semantic_key}' -> '{item.word_bookmark}' ({label})")

        # Skip caption paragraphs
        caption_styles = {"Image Caption", "Table Caption", "Captioned Figure"}

        # Process all paragraphs looking for hyperlinks
        processed_count = 0
        hyperlink_count = 0

        for block in iter_block_items(document):
            if not isinstance(block, Paragraph):
                continue

            # Skip caption paragraphs
            if block.style.name in caption_styles:
                continue

            p_element = block._p

            # Look for hyperlink elements with anchors
            hyperlinks = p_element.findall(
                ".//w:hyperlink", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            )

            if not hyperlinks:
                continue

            # Check if any hyperlinks point to our registered references
            has_matching_refs = False
            for hyperlink in hyperlinks:
                anchor = hyperlink.get(qn("w:anchor"))
                if anchor and anchor in semantic_to_word_bookmark:
                    has_matching_refs = True
                    break

            if not has_matching_refs:
                continue

            # Process this paragraph to replace hyperlinks with REF fields
            logger.debug(f"[ReferenceHelper] Processing paragraph: {block.text[:80]}")
            refs_converted = self._process_paragraph_hyperlinks(block, semantic_to_word_bookmark, semantic_to_label)
            if refs_converted > 0:
                processed_count += 1
                hyperlink_count += refs_converted

        logger.info(
            f"[ReferenceHelper] Conversion complete: {processed_count} paragraphs processed, {hyperlink_count} hyperlinks converted"
        )

    def _process_paragraph_hyperlinks(
        self, paragraph: Paragraph, semantic_to_word_bookmark: Dict[str, str], semantic_to_label: Dict[str, str]
    ) -> int:
        """Process a paragraph to replace hyperlinks with REF fields.

        Args:
            paragraph: The paragraph to process
            semantic_to_word_bookmark: Mapping from semantic IDs to Word bookmarks
            semantic_to_label: Mapping from semantic IDs to labels (Figure, Table, Eq)

        Returns:
            Number of hyperlinks converted
        """
        p_element = paragraph._p

        # Build a list of all child elements in order, tracking which are hyperlinks
        # and what their positions are
        elements_info = []

        for child in p_element:
            if child.tag == qn("w:hyperlink"):
                anchor = child.get(qn("w:anchor"))
                if anchor and anchor in semantic_to_word_bookmark:
                    # This is a reference hyperlink we need to convert
                    # Extract the text from the hyperlink
                    hyperlink_text = ""
                    for text_elem in child.findall(
                        ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                    ):
                        hyperlink_text += text_elem.text or ""

                    elements_info.append(
                        {"type": "ref_hyperlink", "element": child, "anchor": anchor, "text": hyperlink_text}
                    )
                else:
                    # Regular hyperlink, keep as-is
                    elements_info.append({"type": "hyperlink", "element": child})
            elif child.tag == qn("w:r"):
                # Regular run with text
                text_content = ""
                for text_elem in child.findall(
                    ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                ):
                    text_content += text_elem.text or ""

                elements_info.append({"type": "run", "element": child, "text": text_content})
            else:
                # Other element (bookmarkStart, bookmarkEnd, etc.), keep as-is
                elements_info.append({"type": "other", "element": child})

        # Check if there are any ref_hyperlinks to convert
        has_refs = any(elem["type"] == "ref_hyperlink" for elem in elements_info)
        if not has_refs:
            return 0

        # Clear the paragraph
        for child in list(p_element):
            p_element.remove(child)

        # Rebuild the paragraph, converting ref_hyperlinks to REF fields
        # and removing the prefix text before each hyperlink
        refs_converted = 0

        # Pre-process to mark runs that need prefix removal
        for i, elem_info in enumerate(elements_info):
            if elem_info["type"] == "ref_hyperlink":
                # Check if the previous element is a run with prefix text
                # Pandoc-crossref creates text like "fig." or "tbl." or "eq." before the hyperlink
                if i > 0 and elements_info[i - 1]["type"] == "run":
                    prev_text = elements_info[i - 1].get("text", "")
                    # Remove prefix patterns like "fig.", "tbl.", "eq." at the end of the previous run
                    # Note: pandoc-crossref uses lowercase abbreviations
                    prefix_pattern = r"(fig\.|tbl\.|eq\.)$"
                    match = re.search(prefix_pattern, prev_text, re.IGNORECASE)
                    if match:
                        # Mark this run as having its suffix removed
                        new_text = re.sub(prefix_pattern, "", prev_text, flags=re.IGNORECASE)
                        elements_info[i - 1]["text"] = new_text
                        elements_info[i - 1]["prefix_removed"] = True

        # Now rebuild the paragraph
        for i, elem_info in enumerate(elements_info):
            if elem_info["type"] == "ref_hyperlink":
                # Convert to REF field
                anchor = elem_info["anchor"]
                word_bookmark = semantic_to_word_bookmark[anchor]
                label = semantic_to_label[anchor]

                create_ref_field_runs(p_element, word_bookmark, label=label)
                refs_converted += 1
                logger.debug(
                    f"[ReferenceHelper]     Converted hyperlink '{anchor}' -> REF field '{word_bookmark}' ({label})"
                )

            elif elem_info["type"] == "hyperlink":
                # Keep regular hyperlink as-is
                p_element.append(elem_info["element"])

            elif elem_info["type"] == "run":
                # Check if we modified the text
                if elem_info.get("prefix_removed"):
                    # Create a new run with the modified text
                    new_text = elem_info["text"]
                    if new_text:  # Only add if there's still text left
                        create_text_run(p_element, new_text)
                else:
                    # Keep run as-is
                    p_element.append(elem_info["element"])

            else:
                # Keep other elements as-is
                p_element.append(elem_info["element"])

        return refs_converted

    def convert_hyperlink_references(self, hyperlink_refs: List[HyperlinkReference]):
        """Convert a list of hyperlink references to REF fields.

        This method is a slot-in replacement for convert_all_references that operates
        on a pre-extracted list of HyperlinkReference objects. This provides more control
        and efficiency when you already have the references extracted.

        Args:
            hyperlink_refs: List of HyperlinkReference objects to convert
        """
        logger.info(f"[ReferenceHelper] Converting {len(hyperlink_refs)} hyperlink references to REF fields")

        # Group references by paragraph to process them efficiently
        from collections import defaultdict

        refs_by_paragraph = defaultdict(list)

        for ref in hyperlink_refs:
            refs_by_paragraph[id(ref.paragraph)].append(ref)

        processed_count = 0
        total_converted = 0

        for para_id, para_refs in refs_by_paragraph.items():
            # Sort by element_index in reverse order so we can process from end to start
            # This prevents index shifting issues when removing elements
            para_refs.sort(key=lambda r: r.element_index, reverse=True)

            # Get the paragraph element
            paragraph = para_refs[0].paragraph
            p_element = paragraph._p

            logger.debug(
                f"[ReferenceHelper] Processing paragraph with {len(para_refs)} reference(s): {paragraph.text[:80]}"
            )

            formats = {}
            if not _is_top_level(p_element):
                for ref in para_refs:
                    _free_words(ref.hyperlink_element)
                    formats[id(ref)] = next(ref.hyperlink_element.iter(qn("w:rPr")), None)

            # Build a list of all child elements
            children = list(p_element)

            # Create a reconstruction plan
            reconstruction_plan = []
            elements_to_remove = set()

            for ref in para_refs:
                # Mark hyperlink element for removal
                elements_to_remove.add(id(ref.hyperlink_element))

                # Mark prefix run for removal if it exists
                if ref.prefix_run_element is not None:
                    elements_to_remove.add(id(ref.prefix_run_element))

            # Build reconstruction plan by scanning all children
            for idx, child in enumerate(children):
                child_id = id(child)

                # Check if this is a hyperlink we're converting
                # The hyperlink might be the child itself, or nested within it
                ref_for_this = None
                for ref in para_refs:
                    if id(ref.hyperlink_element) == child_id:
                        # Direct match - this child IS the hyperlink
                        ref_for_this = ref
                        break
                    elif ref.hyperlink_element in child.iter():
                        # Nested match - this child CONTAINS the hyperlink
                        ref_for_this = ref
                        break

                if ref_for_this:
                    # This hyperlink needs to be converted to a REF field
                    reconstruction_plan.append(
                        {
                            "type": "ref_field",
                            "word_bookmark": ref_for_this.word_bookmark,
                            "label": ref_for_this.label,
                            "format": formats.get(id(ref_for_this)),
                        }
                    )
                elif child_id in elements_to_remove:
                    # This is a prefix run that should be removed
                    # But we need to check if there's any text after the prefix
                    if child.tag == qn("w:r"):
                        # Extract text from the run
                        run_text = ""
                        for text_elem in child.findall(
                            ".//w:t", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                        ):
                            run_text += text_elem.text or ""

                        # Remove the prefix pattern
                        for ref in para_refs:
                            if ref.prefix_run_element is not None and id(ref.prefix_run_element) == child_id:
                                if ref.prefix_text:
                                    # Remove the prefix text from the run
                                    remaining_text = run_text[: -len(ref.prefix_text)]
                                    if remaining_text:
                                        reconstruction_plan.append({"type": "text", "text": remaining_text})
                                break
                else:
                    # Keep this element as-is
                    reconstruction_plan.append({"type": "element", "element": child})

            # Clear the paragraph
            for child in list(p_element):
                p_element.remove(child)

            # Rebuild the paragraph according to the plan
            refs_converted = 0
            for item in reconstruction_plan:
                if item["type"] == "ref_field":
                    first = len(p_element)
                    create_ref_field_runs(p_element, item["word_bookmark"], label=item["label"])
                    _format_runs(p_element[first:], item["format"])
                    refs_converted += 1
                    logger.debug(
                        f"[ReferenceHelper]     Added REF field: {item['label']} -> bookmark '{item['word_bookmark']}'"
                    )
                elif item["type"] == "text":
                    create_text_run(p_element, item["text"])
                elif item["type"] == "element":
                    p_element.append(item["element"])

            processed_count += 1
            total_converted += refs_converted

        logger.info(
            f"[ReferenceHelper] Conversion complete: {processed_count} paragraphs processed, {total_converted} references converted"
        )

    def print_registry(self):
        """Print the complete registry for debugging."""
        print("\n[ReferenceHelper] Complete Registry:")
        print(f"  Total items: {len(self._all_items)}")
        print(f"  Figures: {len(self._figures)}")
        print(f"  Tables: {len(self._tables)}")
        print(f"  Equations: {len(self._equations)}")
        print("\n  Items in document order:")
        for item in self._all_items:
            print(
                f"    [{item.document_order}] {item.ref_type.value} '{item.semantic_id}' -> {item.word_bookmark} (display: {item.display_number})"
            )

    def _extract_caption_text_from_caption(self, caption_para: Paragraph) -> Optional[str]:
        """Extract the caption text from a table caption paragraph.

        Pandoc-crossref creates captions like:
        "Table 1: A basic table" or "Table 1-1: A basic table"

        Args:
            caption_para: The caption paragraph

        Returns:
            The caption text after the colon (e.g., "A basic table"), or None if not found
        """
        # The block before a table is its caption only when it is a paragraph. Two tables back to
        # back put a Table there, which has no `.text` -- that table simply has no caption above it.
        if not isinstance(caption_para, Paragraph):
            return None

        caption_text = caption_para.text
        # Caption format: "Table X: Caption text" or "Table X-Y: Caption text"
        # Extract the text after the colon
        if ":" in caption_text:
            return caption_text.split(":", 1)[1].strip()

        return None

    @staticmethod
    def _pandoc_label(block, prefix: str) -> Optional[str]:
        """The label of the item starting at ``block``, from the bookmark pandoc opens right before it.

        Args:
            block: The caption paragraph of a table, or the paragraph holding a figure's image
            prefix: The kind of label: "tbl:" or "fig:"

        Returns:
            The label without its prefix, or None if the item has none
        """
        if not isinstance(block, Paragraph):
            return None
        element = block._p.getprevious()
        while element is not None and element.tag in (qn("w:bookmarkStart"), qn("w:bookmarkEnd")):
            name = element.get(qn("w:name")) or ""
            if name.startswith(prefix):
                return name[len(prefix) :]
            element = element.getprevious()
        return None

    @staticmethod
    def _warn_about_unused_labels(document, prefix: str, used: List[str]) -> None:
        """Name every label of a kind that is in the document but belongs to no extracted item."""
        for bookmark in document.element.body.iter(qn("w:bookmarkStart")):
            name = bookmark.get(qn("w:name")) or ""
            if name.startswith(prefix) and name[len(prefix) :] not in used:
                logger.warning(f"[ReferenceHelper]   '{name}' has no caption to number here - left as pandoc wrote it")

    def extract_all_tables(self, document, one_doc, is_appendix: bool):
        """Extract all tables from the document and create DocXTableRef objects.

        This method scans the document for tables and their captions, creates
        DocXTableRef instances, and registers them with the ReferenceHelper.

        A table is identified by its label: pandoc opens a ``tbl:<label>`` bookmark before the
        caption. A label OneDoc has no table for (a grid table, say) is numbered all the same.

        Args:
            document: The Word document to scan
            one_doc: The OneDoc instance containing table metadata
            is_appendix: Whether this is the appendix document

        Returns:
            List of DocXTableRef objects
        """
        from docx.table import Table as DocxTable

        from .models import DocXTableRef
        from .utils import get_from_doc_by_index, iter_block_items

        logger.info(f"[ReferenceHelper] Extracting tables from {'appendix' if is_appendix else 'main'} document")

        tables = []
        for i, block in enumerate(iter_block_items(document)):
            if type(block) is DocxTable:
                current_table = DocXTableRef()
                current_table.docx_table = block
                current_table.docx_caption = get_from_doc_by_index(i - 1, document)
                current_table.docx_following_pg = get_from_doc_by_index(i + 1, document)
                current_table.document_index = i
                current_table.is_appendix = is_appendix

                label = self._pandoc_label(current_table.docx_caption, "tbl:")
                if label is None:
                    # pandoc-crossref numbers labelled tables only, so this one takes no number.
                    logger.info(f"[ReferenceHelper]   Table at index {i} has no label - not numbered")
                    continue

                tbl = next(
                    (t for k, t in one_doc.tables.items() if _label_of(t.link_name_override or k) == label), None
                )
                if tbl is None:
                    logger.info(f"[ReferenceHelper]   Table 'tbl:{label}' is not in OneDoc.tables - default format")
                    tbl = Table(name=label, df=pd.DataFrame(), caption=current_table.docx_caption.text)

                # The label pandoc read: OneDoc's may have the attributes after it ("a width=50%").
                current_table.table_ref = replace(tbl, link_name_override=label)
                strip_caption_number(current_table.docx_caption)
                current_table.keep_caption_runs = True
                tables.append(current_table)

                logger.debug(f"[ReferenceHelper]   Found table: {label}")

        self._warn_about_unused_labels(document, "tbl:", [t.table_ref.link_name_override for t in tables])
        logger.info(
            f"[ReferenceHelper] Extracted {len(tables)} tables from {'appendix' if is_appendix else 'main'} document"
        )
        return tables

    def extract_all_figures(self, document, one_doc, is_appendix: bool):
        """Extract all figures from the document and create DocXFigureRef objects.

        This method scans the document for figures and their captions, creates
        DocXFigureRef instances, and registers them with the ReferenceHelper.

        A figure is identified by its label: pandoc opens a ``fig:<label>`` bookmark before it.

        Args:
            document: The Word document to scan
            one_doc: The OneDoc instance containing figure metadata
            is_appendix: Whether this is the appendix document

        Returns:
            List of DocXFigureRef objects
        """
        from .models import DocXFigureRef
        from .utils import get_from_doc_by_index, iter_block_items

        logger.info(f"[ReferenceHelper] Extracting figures from {'appendix' if is_appendix else 'main'} document")

        figures = []
        for i, block in enumerate(iter_block_items(document)):
            if not isinstance(block, Paragraph):
                continue

            if block.style.name == "Captioned Figure":
                caption = get_from_doc_by_index(i + 1, document)
                label = self._pandoc_label(block, "fig:")
                if label is None:
                    figure = one_doc.figures.get(caption.text.strip())
                    figure = None if figure is None or figure.reference else figure
                else:
                    figure = next((f for f in one_doc.figures.values() if _label_of(f.reference) == label), None)
                    strip_caption_number(caption)

                if figure is None:
                    # A figure OneDoc did not index from the sources -- made at build time by a
                    # filter or a figure source -- or one without a label. Its caption still gets the
                    # chapter-scoped SEQ numbering ("Figure 3.2", "Figure A.1") every other figure has.
                    # Without a label there is no bookmark for a cross-reference to point at.
                    name = f"'fig:{label}'" if label else f"without a label at index {i}"
                    logger.info(f"[ReferenceHelper]   Figure {name} is not in OneDoc.figures - default format")
                    figure = Figure(name=label or caption.text, caption=caption.text, reference=None, file_path="")

                # The label pandoc read: OneDoc's may have the attributes after it ("a width=50%").
                figure = replace(figure, reference=label)

                current_fig = DocXFigureRef(figure, document)
                current_fig.docx_figure = block
                current_fig.docx_caption = caption
                current_fig.docx_following_pg = get_from_doc_by_index(i + 2, document)
                current_fig.document_index = i
                current_fig.is_appendix = is_appendix
                current_fig.keep_caption_runs = True
                figures.append(current_fig)

                logger.debug(f"[ReferenceHelper]   Found figure: {label}")

        self._warn_about_unused_labels(document, "fig:", [f.figure_ref.reference for f in figures])
        logger.info(
            f"[ReferenceHelper] Extracted {len(figures)} figures from {'appendix' if is_appendix else 'main'} document"
        )
        return figures

    def extract_all_equations(self, document, is_appendix: bool):
        """Extract all equations from the document and create DocXEquationRef objects.

        This method scans the document for equation bookmarks and creates
        DocXEquationRef instances. Equations in Word are math objects (oMath elements)
        with eq: bookmarks.

        Args:
            document: The Word document to scan
            is_appendix: Whether this is the appendix document

        Returns:
            List of DocXEquationRef objects
        """
        from .models import DocXEquationRef

        logger.info(f"[ReferenceHelper] Extracting equations from {'appendix' if is_appendix else 'main'} document")

        equations = []

        # Scan for equation bookmarks (eq:* bookmarks on paragraphs containing oMath elements)
        for i, block in enumerate(iter_block_items(document)):
            if not isinstance(block, Paragraph):
                continue

            p_element = block._p

            # Look for bookmarkStart elements in the paragraph
            bookmark_starts = p_element.findall(
                ".//w:bookmarkStart", namespaces={"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            )

            for bm_start in bookmark_starts:
                bm_name = bm_start.get(qn("w:name"))
                if not bm_name or not bm_name.startswith("eq:"):
                    continue

                # This is an equation bookmark - extract the semantic ID
                semantic_id = bm_name[3:]  # Remove "eq:" prefix

                # Check if this paragraph contains math (oMath element)
                # Math elements use namespace http://schemas.openxmlformats.org/officeDocument/2006/math
                math_elements = p_element.findall(
                    ".//m:oMath", namespaces={"m": "http://schemas.openxmlformats.org/officeDocument/2006/math"}
                )

                if math_elements:
                    # This is an equation paragraph
                    current_eq = DocXEquationRef()
                    current_eq.semantic_id = semantic_id
                    current_eq.docx_equation = block  # The paragraph containing the math
                    current_eq.docx_caption = None  # No caption yet - we'll create one
                    current_eq.document_index = i
                    current_eq.is_appendix = is_appendix
                    current_eq.actual_bookmark_name = bm_name
                    equations.append(current_eq)

                    logger.debug(f"[ReferenceHelper]   Found equation: {semantic_id} (bookmark: {bm_name}) at para {i}")
                    break  # Only one equation per paragraph

        self._warn_about_unused_labels(document, "eq:", [e.semantic_id for e in equations])
        logger.info(
            f"[ReferenceHelper] Extracted {len(equations)} equations from {'appendix' if is_appendix else 'main'} document"
        )
        return equations

    @property
    def figures(self):
        """Return a list of all figures."""
        return self._figures

    @property
    def tables(self):
        """Return a list of all tables."""
        return self._tables

    @property
    def equations(self):
        """Return a list of all equations."""
        return self._equations
