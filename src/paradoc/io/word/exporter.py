from __future__ import annotations

import os
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pypandoc
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.oxml import serialize_part_xml
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from docx.table import Table as DocxTable

from paradoc.common import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK, ExportFormats, TableFormat
from paradoc.config import logger
from paradoc.document import OneDoc
from paradoc.io.images import pandoc_log, report_images_not_fetched
from paradoc.io.img_tags import img_tag_filters
from paradoc.io.word.com_api.com_utils import close_word_docs_by_name, docx_update

from .file_references import FileReferences, complete_fields
from .formatting import fix_headers_after_compose, format_paragraphs_and_headings
from .models import DocXFigureRef, DocXTableRef, apply_table_format
from .pandoc_bookmarks import identifiers_in_markdown, restore_pandoc_bookmark_names
from .reference_helper import ReferenceHelper
from .utils import (
    add_to_composer,
    fix_bookmark_ids,
    get_from_doc_by_index,
    iter_block_items,
    request_field_update_on_open,
)


def _is_figure_layout_table(tbl: DocxTable) -> bool:
    """Pandoc lays out some figures as a one-cell table styled ``FigureTable``; that is not data."""
    tbl_pr = tbl._tbl.tblPr
    style = tbl_pr.find(qn("w:tblStyle")) if tbl_pr is not None else None
    return style is not None and style.get(qn("w:val")) == "FigureTable"


class WordExporter:
    def __init__(
        self,
        one_doc: OneDoc,
        main_tmpl=MY_DOCX_TMPL,
        app_tmpl=MY_DOCX_TMPL_BLANK,
        use_hyperlink_references=True,
        enable_word_com_automation=False,
        use_custom_docx_compile=True,
        document_properties=None,
    ):
        self.one_doc = one_doc
        self.document_properties = dict(document_properties or {})
        self.main_tmpl = main_tmpl
        self.app_tmpl = app_tmpl
        self.use_custom_docx_compile = use_custom_docx_compile
        self.enable_word_com_automation = enable_word_com_automation
        self.use_hyperlink_references = use_hyperlink_references
        self.ref_helper = ReferenceHelper()

    def export(self, output_name, dest_file, check_open_docs=False):
        if self.use_custom_docx_compile:
            self._compile_individual_md_files_to_docx(output_name, dest_file, check_open_docs)
        else:
            self._compile_docx_from_str(dest_file)

    def _compile_individual_md_files_to_docx(self, output_name, dest_file, check_open_docs=False):
        one = self.one_doc

        # Initialize the reference helper to manage all cross-references

        logger.info("[WordExporter] Initialized ReferenceHelper for cross-reference management")

        # Step 1: Convert individual markdown files to DOCX
        file_references = self._convert_markdown_files_to_docx(one)

        # Step 2: Compose main and appendix documents
        composer_main = add_to_composer(self.main_tmpl, one.md_files_main, self.document_properties)
        composer_app = add_to_composer(self.app_tmpl, one.md_files_app, self.document_properties)

        # Step 3: Extract and format all caption elements (tables, figures, equations)
        # This replaces the previous approach of calling format_tables/format_figures twice
        self._extract_and_format_captions(composer_main.doc, composer_app.doc)

        # Step 4: Format appendix headings
        format_paragraphs_and_headings(composer_app.doc, one.appendix_heading_map, style_doc=composer_main.doc)

        # Step 5: Merge documents
        # The merge turns fields on properties of the appendix template alone into plain text: look first. They
        # are filled in at the end, as the formatting treats a paragraph with text unlike an empty one.
        fields_left_alone = self._fill_property_fields(composer_app.doc, dry_run=True)
        fields_left_alone = [field for field in fields_left_alone if field[-1] == "body"]  # the rest isn't merged
        composer_main.doc.add_page_break()
        composer_main.append(composer_app.doc, keep_fields=self.document_properties)
        logger.info("[WordExporter] Merged main document and appendix")

        # Step 6: Update display numbers and convert cross-references
        self._update_and_convert_references(composer_main.doc, file_references)

        report_images_not_fetched(one)

        # Step 7: Format all paragraphs
        format_paragraphs_and_headings(composer_main.doc, one.paragraph_style_map)

        # Step 8: Apply final fixes
        fix_headers_after_compose(composer_main.doc)
        fix_bookmark_ids(composer_main.doc)
        complete_fields(composer_main.doc, self.ref_helper)

        # Step 9: Show the document properties: the fields' text, before Word updates them
        fields_left_alone += self._fill_property_fields(composer_main.doc)
        self._report_fields_left_alone(fields_left_alone)

        # Step 10: Save and optionally update with COM automation
        self._save_document(composer_main, output_name, dest_file, check_open_docs)

    def _convert_markdown_files_to_docx(self, one_doc):
        """Convert all markdown files to individual DOCX files using pandoc.

        Args:
            one_doc: The OneDoc instance containing markdown files

        Returns:
            The references between the files, which are placeholders in the converted files
        """
        logger.info("[WordExporter] Converting markdown files to DOCX")

        files = one_doc.md_files_main + one_doc.md_files_app

        def convert(mdf, filters, labels) -> None:
            # Use build_file parent as resource path since images are stored relative to build location
            resource_paths = f"--resource-path={mdf.build_file.parent.absolute()}"
            pypandoc.convert_file(
                str(mdf.build_file),
                ExportFormats.DOCX,
                outputfile=str(mdf.new_file),
                format="markdown",
                extra_args=[
                    "-M2GB",
                    "+RTS",
                    "-K64m",
                    "-RTS",
                    f"--log={pandoc_log(mdf)}",
                    resource_paths,
                    f"--metadata-file={one_doc.metadata_file}",
                ],
                filters=[*img_tag_filters(mdf.read_built_file()), *filters],
                sandbox=False,
            )
            # pandoc >= 3.12 hashes ids like "eq:basic" into bookmark names; the steps below
            # find equations and cross-references by those ids.
            restore_pandoc_bookmark_names(mdf.new_file, identifiers_in_markdown(mdf.read_built_file()) | labels)

        # One pandoc process per file, each with files of its own: run some side by side.
        with tempfile.TemporaryDirectory() as filter_dir:
            references = FileReferences(one_doc, filter_dir)
            chains = [references.filters(i) for i in range(len(files))]
            with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
                list(pool.map(convert, files, chains, [references.labels] * len(files)))

        logger.info(f"[WordExporter] Converted {len(files)} markdown files")
        return references

    def _extract_and_format_captions(self, main_doc, app_doc):
        """Extract and format all caption elements (tables, figures, equations) from both documents.

        This method replaces the previous approach of calling format_tables and format_figures
        separately for main and appendix. It extracts all caption elements using the
        ReferenceHelper and formats them in a single pass.

        Args:
            main_doc: The main document
            app_doc: The appendix document
            ref_helper: The ReferenceHelper instance
        """
        logger.info("[WordExporter] Extracting and formatting caption elements")

        ref_helper = self.ref_helper

        # Chapter numbering: "Figure 6.3" / "Figure A.2", each counter restarting per top-level
        # heading (SEQ \s 1). Without it: one running count, so the appendix continues the main
        # body's count instead of restarting it.
        chapters = getattr(self.one_doc, "chapter_numbering", True)

        def restart_app(i: int) -> bool:
            return i == 0 and chapters

        # Extract all tables, figures, and equations from both documents
        main_tables = ref_helper.extract_all_tables(main_doc, self.one_doc, is_appendix=False)
        app_tables = ref_helper.extract_all_tables(app_doc, self.one_doc, is_appendix=True)

        main_figures = ref_helper.extract_all_figures(main_doc, self.one_doc, is_appendix=False)
        app_figures = ref_helper.extract_all_figures(app_doc, self.one_doc, is_appendix=True)

        main_equations = ref_helper.extract_all_equations(main_doc, is_appendix=False)
        app_equations = ref_helper.extract_all_equations(app_doc, is_appendix=True)

        # Format tables
        logger.info("[WordExporter] Formatting tables")
        for i, docx_tbl in enumerate(main_tables):
            # No longer need substitute_back_temp_var() - using bookmark-based identification
            restart_caption_num = i == 0  # Restart numbering for first table
            docx_tbl.format_table(
                False,
                restart_caption_numbering=restart_caption_num,
                reference_helper=ref_helper,
                chapter_numbering=chapters,
            )

        for i, docx_tbl in enumerate(app_tables):
            # No longer need substitute_back_temp_var() - using bookmark-based identification
            restart_caption_num = restart_app(i)
            docx_tbl.format_table(
                True,
                restart_caption_numbering=restart_caption_num,
                reference_helper=ref_helper,
                chapter_numbering=chapters,
            )

        # Plain markdown tables -- no caption, so no paradoc Table to match -- would otherwise keep
        # the template's body-text style (large and bold in the default template), unlike every
        # captioned table beside them.
        formatted = {id(t.docx_table._tbl) for t in main_tables + app_tables}
        # The templates' own tables (a title page's, say) come first and are the template's to style.
        # Keyed by id but holding the elements: lxml hands out a new proxy (and so a new id) for a
        # node once no proxy of it is referenced, so ids alone could match nothing, or a stranger.
        own = {
            id(t._tbl): t._tbl
            for doc, tmpl in ((main_doc, self.main_tmpl), (app_doc, self.app_tmpl))
            for t in doc.tables[: len(Document(str(tmpl)).tables)]
        }
        n_plain = 0
        for doc in (main_doc, app_doc):
            for tbl in doc.tables:
                if id(tbl._tbl) in formatted or id(tbl._tbl) in own or _is_figure_layout_table(tbl):
                    continue
                apply_table_format(tbl, TableFormat())
                n_plain += 1
        logger.info(f"[WordExporter] Formatted {n_plain} uncaptioned table(s)")

        # Format figures
        logger.info("[WordExporter] Formatting figures")
        for i, docx_fig in enumerate(main_figures):
            restart_caption_num = i == 0  # Restart numbering for first figure
            docx_fig.format_figure(False, restart_caption_num, reference_helper=ref_helper, chapter_numbering=chapters)

        for i, docx_fig in enumerate(app_figures):
            restart_caption_num = restart_app(i)
            docx_fig.format_figure(True, restart_caption_num, reference_helper=ref_helper, chapter_numbering=chapters)

        # Format equations
        logger.info("[WordExporter] Formatting equations")
        for i, docx_eq in enumerate(main_equations):
            restart_caption_num = i == 0  # Restart numbering for first equation
            docx_eq.format_equation(
                False,
                restart_caption_numbering=restart_caption_num,
                reference_helper=ref_helper,
                chapter_numbering=chapters,
            )

        for i, docx_eq in enumerate(app_equations):
            restart_caption_num = restart_app(i)
            docx_eq.format_equation(
                True,
                restart_caption_numbering=restart_caption_num,
                reference_helper=ref_helper,
                chapter_numbering=chapters,
            )

        logger.info(
            f"[WordExporter] Formatted {len(main_tables) + len(app_tables)} tables, "
            f"{len(main_figures) + len(app_figures)} figures, "
            f"{len(main_equations) + len(app_equations)} equations"
        )

    def _update_and_convert_references(self, document, file_references: FileReferences):
        """Update display numbers and convert cross-references to REF fields.

        Args:
            document: The merged Word document
            file_references: The references between the files, whose placeholders stay as they are
        """
        logger.info("[WordExporter] Updating display numbers in ReferenceHelper")

        ref_helper = self.ref_helper

        ref_helper.update_display_numbers()

        footnote_part = next((r.target_part for r in document.part.rels.values() if r.reltype == RT.FOOTNOTES), None)
        footnotes = None if footnote_part is None else parse_xml(footnote_part.blob)

        # Convert references using the configured method
        if self.use_hyperlink_references:
            # New method: Extract hyperlink references and convert them
            logger.info("[WordExporter] Converting hyperlink-based cross-references to REF fields")
            hyperlink_refs = ref_helper.extract_hyperlink_references(document, footnotes)
            logger.info(f"[WordExporter] Found {len(hyperlink_refs)} hyperlink references")

            if len(hyperlink_refs) == 0 and file_references.placed and file_references.links:
                # Every reference became a placeholder: "Figure 1" in the text is the author's own.
                logger.info("[WordExporter] All references are fields already")
            elif len(hyperlink_refs) == 0:
                # Fallback: No hyperlinks found (pandoc-crossref may have already evaluated references)
                # Use pattern-based conversion instead
                logger.warning("[WordExporter] No hyperlinks found - falling back to pattern-based conversion")
                logger.info("[WordExporter] Converting text references to REF fields using pattern matching")
                ref_helper.convert_all_references(document, footnotes)
            else:
                ref_helper.convert_hyperlink_references(hyperlink_refs)
        else:
            # Old method: Use pattern-based conversion
            logger.info("[WordExporter] Converting text references to REF fields using pattern matching")
            ref_helper.convert_all_references(document, footnotes)

        if footnotes is not None and next(footnotes.iter(qn("w:instrText")), None) is not None:
            footnote_part._blob = serialize_part_xml(footnotes)

        # Print registry for debugging
        ref_helper.print_registry()

    def _fill_property_fields(self, doc, dry_run=False):
        """Show the document properties in the document's fields, and return the fields that were left alone."""
        if not self.document_properties:
            return []
        from paradoc.io.word.compose.properties import CustomProperties

        return CustomProperties(doc).fill_fields(self.document_properties, dry_run)

    @staticmethod
    def _report_fields_left_alone(fields):
        """One warning for each name and reason, with the places. ``fields``: ``(name, reason, place)`` each."""
        found = {}
        for name, reason, place in fields:
            _, places = found.setdefault((name.lower(), reason), (name, set()))
            places.add(place)
        for (_, reason), (name, places) in found.items():
            where = ", ".join(place for place in ("header", "footer", "body") if place in places)
            logger.warning(f"[WordExporter] DOCPROPERTY field '{name}' ({where}) keeps its text: {reason}")

    def _save_document(self, composer, output_name, dest_file, check_open_docs):
        """Save the document and optionally update with COM automation.

        Args:
            composer: The Composer instance with the final document
            output_name: Name of the output file
            dest_file: Destination file path
            check_open_docs: Whether to check and close open Word documents
        """
        logger.info("Close Existing Word documents")
        if check_open_docs and self.enable_word_com_automation:
            close_word_docs_by_name([output_name, f"{output_name}.docx"])

        if self.document_properties:
            from paradoc.io.word.compose.properties import CustomProperties

            CustomProperties(composer.doc).set_properties(self.document_properties)
        print(f'Saving Composed Document to "{dest_file}"')
        composer.save(dest_file)

        # Only attempt Word COM automation if explicitly enabled
        # This is disabled by default to avoid fatal COM errors in test/CI environments
        updated = False
        if self.enable_word_com_automation:
            updated = docx_update(str(dest_file))
        if not updated:
            # Nothing has evaluated the SEQ / REF / TOC fields, so every caption still reads its
            # placeholder ("Table 1.1") and the TOC is empty. Ask Word to update them on open.
            request_field_update_on_open(dest_file)

    def format_tables(self, composer_doc: Document, is_appendix, reference_helper=None):
        """DEPRECATED: Use _extract_and_format_captions instead.

        Format tables and register them with the reference helper.
        This method is kept for backward compatibility but should not be used in new code.
        """
        tables = []
        for i, docx_tbl in enumerate(self.get_all_tables(composer_doc)):
            # Note: This deprecated method doesn't have access to one_doc.tables mapping
            # It relies on the table_ref being set elsewhere
            # For new code, use extract_all_tables from ReferenceHelper instead

            # No longer need substitute_back_temp_var() - using bookmark-based identification
            # Restart numbering for:
            # 1. The very first table in the main document (i == 0 and not is_appendix)
            # 2. The first table in the appendix (i == 0 and is_appendix)
            # This initializes the SEQ field with \r 1 \s 1
            if i == 0:
                restart_caption_num = True
            else:
                restart_caption_num = False
            docx_tbl.format_table(
                is_appendix, restart_caption_numbering=restart_caption_num, reference_helper=reference_helper
            )
            tables.append(docx_tbl)
        return tables

    def format_figures(self, composer_doc: Document, is_appendix, reference_helper=None):
        figures = self.get_all_figures(composer_doc)
        for i, docx_fig in enumerate(figures):
            # Restart numbering for:
            # 1. The very first figure in the main document (i == 0 and not is_appendix)
            # 2. The first figure in the appendix (i == 0 and is_appendix)
            # This initializes the SEQ field with \r 1 \s 1
            if i == 0:
                restart_caption_num = True
            else:
                restart_caption_num = False
            docx_fig.format_figure(is_appendix, restart_caption_num, reference_helper=reference_helper)
        return figures

    def get_all_tables(self, doc: Document):
        tables = []

        for i, block in enumerate(iter_block_items(doc)):
            if type(block) is DocxTable:
                current_table = DocXTableRef()
                current_table.docx_table = block
                current_table.docx_caption = get_from_doc_by_index(i - 1, doc)
                current_table.docx_following_pg = get_from_doc_by_index(i + 1, doc)
                current_table.document_index = i
                tables.append(current_table)

        return tables

    def get_all_figures(self, doc: Document):
        figures = []
        for i, block in enumerate(iter_block_items(doc)):
            if block.style.name == "Captioned Figure":
                caption = get_from_doc_by_index(i + 1, doc)
                caption_str = caption.text.split(":")[-1].strip().replace("“", '"').replace("”", '"')
                figure = self.one_doc.figures.get(caption_str, None)
                if figure is None:
                    raise ValueError(f'Figure with caption "{caption_str}" not retrieved')
                current_fig = DocXFigureRef(figure, doc)
                current_fig.docx_figure = block
                current_fig.docx_caption = caption
                current_fig.docx_following_pg = get_from_doc_by_index(i + 2, doc)
                current_fig.document_index = i
                figures.append(current_fig)

        return figures

    def _compile_docx_from_str(self, dest_file):
        one = self.one_doc
        md_main_str = "\n".join([md.read_built_file() for md in one.md_files_main])

        app_str = """\n\n\\appendix\n\n"""

        md_app_str = "\n".join([md.read_built_file() for md in one.md_files_app])
        combined_str = md_main_str + app_str + md_app_str
        pypandoc.convert_text(
            combined_str,
            one.FORMATS.DOCX,
            outputfile=str(dest_file),
            format="markdown",
            extra_args=[
                "-M2GB",
                "+RTS",
                "-K64m",
                "-RTS",
                f"--metadata-file={one.metadata_file}",
                # f"--reference-doc={MY_DOCX_TMPL}",
            ],
            filters=[*img_tag_filters(combined_str), "pandoc-crossref"],
        )
