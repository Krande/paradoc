from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml.text.paragraph import CT_P
from docx.text.paragraph import Paragraph

from paradoc.config import create_logger

from .utils import iter_block_items

logger = create_logger()


def add_indented_normal(doc: Document):
    from docx.shared import Mm, Pt

    styles = doc.styles
    style = styles.add_style("Normal indent", WD_STYLE_TYPE.PARAGRAPH)
    style.base_style = styles["Normal"]

    paragraph_format = style.paragraph_format
    paragraph_format.left_indent = Mm(0.25)
    paragraph_format.space_before = Pt(12)
    paragraph_format.widow_control = True

    return style


def format_paragraphs_and_headings(doc: Document, paragraph_style_map, style_doc=None):
    """Style the paragraphs of ``doc``: ``paragraph_style_map`` is ``{style name: new style name}``.

    ``style_doc``: the document ``doc`` will be merged into. A style only that one has can be used too.
    """
    style_ids = StyleIds(doc, style_doc)
    list_items = []

    for i, block in enumerate(iter_block_items(doc)):
        if not isinstance(block, Paragraph):
            continue

        if block.style.name in ("Image Caption", "Table Caption"):
            continue
        else:
            format_paragraph(block, style_ids, paragraph_style_map, i, list_items)


class StyleIds:
    """The ids of paragraph styles by name. A paragraph (``w:pStyle``) names its style by id, and the id of
    "Normal Indent" is e.g. ``NormalIndent``, or ``Vanliginnrykk`` in a template made with a Norwegian Word."""

    def __init__(self, doc: Document, style_doc: Document = None):
        self._styles = {}
        docs = [doc] if style_doc is None else [doc, style_doc]
        # By name before by id: an id in place of a name works too.
        for key in ("name", "style_id"):
            for d in docs:
                for style in d.styles:
                    value = getattr(style, key)
                    # A style without a name is found by its id only.
                    if style.type == WD_STYLE_TYPE.PARAGRAPH and value is not None:
                        self._styles.setdefault(value, style)
        self._missing = set()

    def set_style(self, pg, new_style_name) -> None:
        """Give the paragraph the style of that name, or the default style (Normal): with a warning if there is
        none of that name, without one for None.

        The default style is set by leaving ``w:pStyle`` out, as python-docx does.
        """
        style = None if new_style_name is None else self._styles.get(new_style_name)
        if style is None and new_style_name is not None and new_style_name not in self._missing:
            self._missing.add(new_style_name)
            logger.warning(
                f'No paragraph style "{new_style_name}" in the document, for "{pg.style.name}" paragraphs: '
                "they get the default style. Style names are case-sensitive."
            )
        pg._p.style = None if style is None or style.element.default else style.style_id


def _compact_indent_level(p):
    """The 0-based list level of a ``Compact`` paragraph, or ``None`` when it carries none of its own."""
    levels = p.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")
    if levels:
        return levels[0]
    # From pandoc 3.13 a continuation paragraph in a tight list has no w:numPr, only w:ind (720 twips per level).
    left = p.xpath("./w:pPr/w:ind/@w:left")
    if left and left[0].isdigit() and int(left[0]) >= 720:
        return str(int(left[0]) // 720 - 1)
    return None


def format_paragraph(pg, style_ids: StyleIds, paragraph_style_map: dict, index, list_items: list):
    """``list_items``: the ``w:p`` elements of the list items formatted so far, which this adds to."""
    from docx.shared import Mm, Pt

    style_name = pg.style.name
    new_style_name = paragraph_style_map.get(style_name, None)
    if "No table of contents entries found." in pg.text:
        logger.info(f'Skipping Table of Contents at index "{index}"')
        return

    logger.debug(style_name)
    if style_name == "Compact":  # Is a bullet point list
        # Find previous and next paragraphs
        prev_pg = pg._p.getprevious()
        next_pg = pg._p.getnext()
        in_list = any(prev_pg is item for item in list_items[-1:])
        next_is_compact = isinstance(next_pg, CT_P) and Paragraph(next_pg, pg._parent).style.name == "Compact"

        # https://github.com/python-openxml/python-docx/issues/217
        # https://stackoverflow.com/questions/77226712/how-to-extract-bullet-points-from-the-docs-using-python
        indent_level = _compact_indent_level(pg._p)

        style_ids.set_style(pg, new_style_name)
        list_items.append(pg._p)
        # After anything but a list item (a table, say, or nothing at all) the list gets its leading space.
        if not in_list:
            pg.paragraph_format.space_before = Pt(12)
        # By name, as for this paragraph: the id of "Compact" can be another one in the template.
        if isinstance(next_pg, CT_P) and not next_is_compact:
            pg.paragraph_format.space_after = Pt(12)

        # Display maths on a line of its own in a tight list item has style Compact without w:numPr:
        # keep it at the indent of the list item it continues.
        if indent_level is None and in_list:
            pg.paragraph_format.left_indent = Paragraph(prev_pg, pg._parent).paragraph_format.left_indent
        else:
            if indent_level is None and next_is_compact:
                indent_level = _compact_indent_level(next_pg)
            if indent_level in (None, "0"):
                pg.paragraph_format.left_indent = Mm(29)
            elif indent_level == "1":
                pg.paragraph_format.left_indent = Mm(34)

    elif style_name == "Source Code":
        pg.paragraph_format.left_indent = Mm(15)
        pg.paragraph_format.space_before = Pt(12)
        pg.paragraph_format.space_after = Pt(12)

    elif style_name == "Body Text":
        style_ids.set_style(pg, new_style_name)
        pg.paragraph_format.space_before = Pt(12)
        pg.paragraph_format.left_indent = Mm(15)

        logger.debug(f'Changed paragraph style "{style_name}" to "{pg.style.name}"')
    elif style_name is not None and new_style_name is not None and pg.text.strip() != "":
        style_ids.set_style(pg, new_style_name)
        pg.paragraph_format.space_before = Pt(2)
        pg.paragraph_format.left_indent = Mm(15)

        logger.debug(f'Changed paragraph style "{style_name}" to "{pg.style.name}"')


def fix_headers_after_compose(doc: Document):
    from copy import deepcopy

    from paradoc import OneDoc
    from paradoc.io.word.utils import delete_paragraph, iter_block_items

    pg_rem = []

    for pg in iter_block_items(doc):
        if isinstance(pg, Paragraph):
            if pg.style.name in ("Image Caption", "Table Caption"):
                continue
            else:
                if pg.style.name in list(OneDoc.default_app_map.values())[1:]:
                    # Clone the entire paragraph element to preserve field codes (REF, SEQ, etc.)
                    # Using pg.text would only copy plain text and lose all field structures
                    new_p_element = deepcopy(pg._element)
                    # Insert the cloned element before the current paragraph
                    pg._element.addprevious(new_p_element)
                    # Mark original for deletion
                    pg_rem.append(pg)

    for pg in pg_rem:
        delete_paragraph(pg)
