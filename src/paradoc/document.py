from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import posixpath
import re
import shutil
import tempfile
import unicodedata
import urllib.parse
from bisect import bisect_left
from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, Callable, Dict, Iterable, Iterator, Optional

import pandas as pd

from .common import (
    MY_DEFAULT_HTML_CSS,
    MY_DOCX_TMPL,
    MY_DOCX_TMPL_BLANK,
    DocXFormat,
    ExportFormats,
    Figure,
    MarkDownFile,
    Table,
    TableFormat,
    grid_table_markdown,
    isolate_block_figures,
)
from .config import logger
from .db import (
    DbManager,
    apply_table_annotation,
    parse_plot_reference,
    parse_table_reference,
    table_data_to_dataframe,
)
from .db.plot_renderer import PlotRenderer
from .equations import Equation
from .exceptions import BlockError, BuildFailed, error_placeholder
from .io.ast.exporter import ASTExporter
from .io.img_tags import ImgTag, find_tags, mark_tags
from .own_output import PLOT_CACHE, PLOT_PICTURES, OwnOutput, default_work_dir
from .pandoc_helper import ensure_pandoc_path
from .plot_cache import (
    drawn_by,
    is_whole_png,
    loads_from_outside,
    note_use,
    remove_unused,
)
from .plot_drawing import draw
from .substitution.legacy import (
    LegacyReference,
    blank_unprinted,
    find_label,
    find_labels,
    find_legacy_references,
)
from .substitution.origins import Origins
from .substitution.parser import broken_reason, scan_substitutions
from .substitution.unresolved import (
    MARK_RE,
    as_text,
    find_marks,
    is_escaped,
    mark,
    names_something,
)
from .utils import get_list_of_files, leads_outside, path_inside
from .work_dir import WorkDir

# Used to be called from paradoc/__init__.py at import time. Moved here so the
# serve path (which imports paradoc.serve.cli) doesn't trigger it. Importers
# of OneDoc still get pandoc on PYPANDOC_PANDOC the same as before.
ensure_pandoc_path()

if TYPE_CHECKING:
    from .io.pdf.exporter import PdfExporter
    from .io.word.exporter import WordExporter
    from .substitution.maths import Braces


def _md_image_path(path) -> str:
    """An image path as markdown can carry it: forward slashes only.

    A Windows path (``C:\\docs\\beam.png``, or a ``pathlib.Path`` on Windows) put into
    ``![cap](...)`` as-is has its backslashes read as markdown escapes, so pandoc looks for
    ``C:docsbeam.png``, finds nothing, and the DOCX / PDF shows the caption with no image.
    """
    return str(path).replace("\\", "/")


def _same_file(text: str) -> str:
    """``text`` with one spelling for the file names that can mean one file: Windows and macOS ignore case, macOS
    also how an accent is composed, and a reader of the document decodes ``%20``."""
    return unicodedata.normalize("NFC", urllib.parse.unquote(text)).casefold()


def _kwargs_to_table_anno_str(kwargs: dict) -> str:
    """Inverse of `TableAnnotation.from_annotation_string`.

    Converts the parsed-substitution kwargs back into a `{tbl:...}` annotation
    so the legacy `_get_table_markdown_from_db` path can pick them up.
    """
    parts: list[str] = []
    if kwargs.get("show_index") is False:
        parts.append("index:no")
    elif kwargs.get("show_index") is True:
        parts.append("index:yes")
    if "sort_by" in kwargs:
        spec = f"sortby:{kwargs['sort_by']}"
        if kwargs.get("sort_ascending") is False:
            spec += ":desc"
        parts.append(spec)
    if "filter_pattern" in kwargs:
        spec = f"filter:{kwargs['filter_pattern']}"
        if "filter_column" in kwargs:
            spec += f":{kwargs['filter_column']}"
        parts.append(spec)
    if kwargs.get("no_caption") is True:
        parts.append("nocaption")
    if not parts:
        return ""
    return "{tbl:" + ";".join(parts) + "}"


def _kwargs_to_plot_anno_str(kwargs: dict) -> str:
    """Inverse of `PlotAnnotation.from_annotation_string`."""
    parts: list[str] = []
    if "width" in kwargs:
        parts.append(f"width:{kwargs['width']}")
    if "height" in kwargs:
        parts.append(f"height:{kwargs['height']}")
    if kwargs.get("no_caption") is True:
        parts.append("nocaption")
    if "format" in kwargs:
        parts.append(f"format:{kwargs['format']}")
    if not parts:
        return ""
    return "{plt:" + ";".join(parts) + "}"


class _ReferenceText(str):
    """A `{{__key__}}` reference that `${...}` was translated to, as opposed to a value."""


@dataclass
class _Piece:
    """A part of a markdown file: a `${...}` with its text once it has one, or other text (no ``braces``)."""

    start: int
    text: str | None
    braces: Braces | None = None
    is_maths: bool = False  # looks like a `{{name}}`, but starts maths


@dataclass
class _Left:
    """A reference that stays in the text as it is written."""

    raw: str
    pos: int  # in the desugared text
    reason: str | None  # why it is a loss, None if it is none
    fix: str = "correct the name"
    braces: Braces | None = None  # of one that is text, not the name of anything


def _find_matching_brace(text: str, start: int) -> int:
    """Index of the `}` that closes the `{` at `text[start]`, or -1."""
    if start >= len(text) or text[start] != "{":
        return -1
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


#: Stands for the picture of a ThreeDView that has none.
NO_3D_IMAGE = "MISSING_3D_IMAGE.png"


class OneDoc:
    """

    Work dir should be structured with 2 directories '00-main' and '01-app' representing the Main and Appendix part
    of your report.


    :param source_dir: The folder of the document; the current directory by default
    :param work_dir: Where the document is built, ``temp/<name of the source folder>`` by default. Inside the source
        directory it is no part of the document, whatever is in it.
    :param generated_dirs: Other folders the build writes, left out of the document in the same way
    :param export_format:
    :param clean_build_dir:
    :param create_dirs: If not exists create default main and app dirs.
    :param variable_map:
    :param table_format: Optional override table format
    :param paragraph_style_map: Optional override of the DOCX paragraph styles, ``{style name: new style name}``
    :param appendix_heading_map: The same for the appendix, which gets ``paragraph_style_map`` after it
    """

    default_paragraph_map = {
        "Normal": "Normal Indent",
        "First Paragraph": "Normal Indent",
        "Body Text": "Normal",
        "Compact": "Normal",  # the items of a list
    }

    default_app_map = {
        **default_paragraph_map,
        "Heading 1": "Appendix",
        "Heading 2": "Appendix X.1",
        "Heading 3": "Appendix X.2",
        "Heading 4": "Appendix X.3",
    }

    FORMATS = ExportFormats

    def __init__(
        self,
        source_dir=None,
        main_prefix="00-main",
        app_prefix="01-app",
        clean_build_dir=True,
        create_dirs=False,
        output_dir=None,
        work_dir=None,
        use_default_html_style=True,
        bibliography_file=None,
        shelf_base_url=None,
        runner=None,
        doc_root=None,
        chapter_numbering=True,
        generated_dirs=(),
        **kwargs,
    ):
        # `runner` is an optional `paradoc.tasks.Runner` whose DAG has
        # already executed. When set, `_discover_filters_once()` also
        # binds every Filter's TaskHandle to it, so `${ eig.cells(...) }`
        # resolves through the runner's expanded cells. Left None for
        # backward compat — existing OneDoc users (the legacy compile
        # path, manual driver scripts) keep working unchanged.
        self.runner = runner
        self.source_dir = pathlib.Path().resolve().absolute() if source_dir is None else pathlib.Path(source_dir)
        # `doc_root` is the dir containing paradoc.toml / tasks.py /
        # filters.py / _assets/ — equals source_dir for flat layouts and
        # source_dir.parent when paradoc.toml's source_dir points at a
        # subdir (e.g. `verification/` doc_root with markdown under
        # `verification/report/`). Figure-source filters that need to
        # read pre-baked artefacts from the source tree resolve them
        # against this path. Falls back to source_dir for backward
        # compat with callers that don't pass a value.
        self.doc_root = pathlib.Path(doc_root).resolve() if doc_root is not None else self.source_dir
        if work_dir is None:
            work_dir = default_work_dir(self.source_dir)
        self.work_dir = pathlib.Path(work_dir).resolve().absolute()
        # Whatever reads the files of the source directory asks this which of them the build wrote itself.
        self.own_output = OwnOutput(self.source_dir, self.work_dir, generated_dirs, parts=(main_prefix, app_prefix))

        self._main_prefix = main_prefix
        self._app_prefix = app_prefix
        self._output_dir = output_dir
        self.variables = dict()
        self.tables: Dict[str, Table] = dict()
        self.equations: Dict[str, Equation] = dict()
        self.figures: Dict[str, Figure] = dict()
        self.doc_format = DocXFormat()

        # Style info: https://python-docx.readthedocs.io/en/latest/user/styles-using.html
        self.paragraph_style_map = kwargs.get("paragraph_style_map", OneDoc.default_paragraph_map)
        self.appendix_heading_map = kwargs.get("appendix_heading_map", OneDoc.default_app_map)
        self.md_files_main = []
        self.md_files_app = []
        self.metadata_file = None
        self.use_default_html_style = use_default_html_style
        # Chapter-scoped figure/table/equation numbers ("Figure 6.3", "Table A.1" in appendices)
        # instead of one running count. See paradoc.numbering.
        self.chapter_numbering = bool(chapter_numbering)

        # Shelf citation deep-link config. ``bibliography_file`` points
        # to a YAML file with CSL-style `references:` entries; the
        # citation filter (paradoc.citation.filter) loads it via env at
        # compile time. Defaults to ``<source_dir>/references.yaml``
        # when that file exists. ``shelf_base_url`` is substituted into
        # the ``{shelf_base_url}`` placeholder in each entry's ``URL``;
        # falls back to env ``PARADOC_SHELF_BASE_URL`` then empty.
        if bibliography_file is not None:
            self.bibliography_file = pathlib.Path(bibliography_file)
        else:
            default_bib = self.source_dir / "references.yaml"
            self.bibliography_file = default_bib if default_bib.is_file() else None
        if shelf_base_url is not None:
            self.shelf_base_url = str(shelf_base_url)
        else:
            self.shelf_base_url = os.environ.get("PARADOC_SHELF_BASE_URL", "").strip()

        # The database lives in the work directory so compiling never modifies the source tree. A
        # `data.db` in the source directory is an input (e.g. built by a populate script): it is copied
        # to the work directory whenever its content has changed.
        self._work = WorkDir(self.work_dir, self.source_dir)
        self._work.prepare()
        self.db_manager = DbManager(self._work.db, on_create=self._work.mark_created)

        # Initialize plot renderer with caching
        cache_dir = self.work_dir / ".paradoc_cache"
        self.plot_renderer = PlotRenderer(cache_dir=cache_dir)

        # Filter registry — discovers the document's filters lazily during compile.
        from paradoc.filters import FilterRegistry

        self._filter_registry = FilterRegistry()
        self._filters_discovered = False
        self._filters_error: str | None = None  # why they could not be loaded
        self._filters_from = "filters.py"

        # Track table key usage to ensure unique keys when tables are reused with different filters/sorts
        self._table_key_usage_count: Dict[str, int] = {}
        self._plot_key_usage_count: Dict[str, int] = {}
        # The labels a repeated table or plot can't have, and the references in comments. See _collect_labels.
        self._printed_labels: set[str] = set()
        self._commented_references: set[tuple[pathlib.Path, int]] = set()

        # The plot each picture name in the build belongs to, and the text that may show images of the source
        # folder. See _picture_name.
        self._picture_owners: Dict[str, str] = {}
        self._shown_text = ""

        # The pictures the current build has rendered or found valid, by _plot_id. See _plot_png.
        self._build_plots: Dict[str, pathlib.Path] = {}
        self._plots_drawn_by: Optional[tuple[Optional[str]]] = None  # (plot_cache.drawn_by(),), once per build

        # The source files the current preparation has copied, with their time and size. See _copy_source_files.
        self._copied_files: Dict[pathlib.Path, tuple[int, int]] = {}
        # The output files it has left out with a warning. See _left_out.
        self._files_left_out: set[pathlib.Path] = set()

        # What the current preparation entered in `tables` and `figures` for database tables and plots:
        # (registry, key, entry, the entry it replaced or None). See _forget_generated.
        self._generated: list[tuple[dict, str, Table | Figure, Table | Figure | None]] = []

        # What failed in the current build; compile() raises BuildFailed at the end if any. Always this
        # list: callers keep it.
        self.build_errors: list[BlockError] = []
        # Of the current preparation, for each markdown file: the `${...}` it leaves as written, and where the
        # text was before each step that rewrote it, down to the source file.
        self._left: Dict[pathlib.Path, list[_Left]] = {}
        # The pictures in raw HTML that only the HTML shows, each with the error for a format without it.
        self._html_only_pictures: list[tuple[str, str]] = []
        self._origins: Dict[pathlib.Path, list[Origins]] = {}
        # Where the desugared text has a `${...}` without a value, also where no reader sees it.
        self._without_value: Dict[pathlib.Path, list[int]] = {}

        self._setup(create_dirs, clean_build_dir)

    def _iter_md_files(self) -> Iterable[pathlib.Path]:
        skip = self.own_output.covers
        content_iters = [get_list_of_files(self.main_dir, ".md", skip=skip)]
        if self.app_dir.exists():
            content_iters.append(get_list_of_files(self.app_dir, ".md", skip=skip))

        # chain to single iterable
        md_file_iter = chain(*content_iters)
        for md_file_path in md_file_iter:
            yield pathlib.Path(md_file_path)

    def _setup(self, create_dirs, clean_build_dir):
        if create_dirs is True:
            os.makedirs(self.main_dir, exist_ok=True)
            os.makedirs(self.app_dir, exist_ok=True)

        for md_file_path in self._iter_md_files():
            logger.info(f'Adding markdown file "{md_file_path}"')
            is_appendix = self.app_dir in md_file_path.parents
            md_file_path = pathlib.Path(md_file_path)
            rel_path = md_file_path.relative_to(self.source_dir)

            new_file = self.build_dir / rel_path.with_suffix(".docx")
            build_file = self.build_dir / rel_path

            md_file = MarkDownFile(
                path=md_file_path,
                is_appendix=is_appendix,
                new_file=new_file,
                build_file=build_file,
            )
            if is_appendix:
                self.md_files_app.append(md_file)
            else:
                self.md_files_main.append(md_file)

            for fig in md_file.get_figures():
                d = fig.groupdict()

                # Check if the figure is commented out
                # Get first newline right before regex search found start and till the end (capture entire line)
                start = fig.string[: fig.start()].rfind("\n") + 1
                end = fig.string[fig.start() :].find("\n") + fig.start()
                line = fig.string[start:end]
                if line.startswith("[//]: #"):
                    continue
                ref = d.get("reference", None)
                caption = str(d["caption"])
                file_path = d["file_path"]
                if ' "' in file_path:
                    file_path = file_path.split(' "')[0]
                name = ref if ref is not None else caption
                if caption in self.figures.keys():
                    raise ValueError(
                        f'Failed uniqueness check for Caption "{caption}". '
                        f"Uniqueness is required for OneDoc to index the figures"
                    )
                self.figures[caption] = Figure(name, caption, ref, file_path, md_instance=md_file)

            for re_table in md_file.get_tables():
                table = Table.from_markdown_str(re_table.group(1))
                self.tables[table.name] = table

        if clean_build_dir is True:
            shutil.rmtree(self.build_dir, ignore_errors=True)

    def get_ast(self, metadata_file=None) -> ASTExporter:
        self._prep_compilation(metadata_file=metadata_file)
        self._perform_variable_substitution()
        return ASTExporter(self)

    def get_document_structure(self, metadata_file=None):
        """Get the complete document structure with section hierarchy.

        This method extracts a comprehensive hierarchical structure of the document,
        including sections, paragraphs, figures, tables, equations, and cross-references.

        Args:
            metadata_file: Optional metadata file path

        Returns:
            DocumentStructure object containing the complete document hierarchy

        Example:
            >>> one = OneDoc(source_dir)
            >>> structure = one.get_document_structure()
            >>> stats = structure.validate()
            >>> print(f"Document has {stats['total_sections']} sections")
            >>>
            >>> # Navigate sections
            >>> for root_section in structure.root_sections:
            >>>     print(f"{root_section.number}: {root_section.title}")
            >>>     for child in root_section.children:
            >>>         print(f"  {child.number}: {child.title}")
        """
        from paradoc.io.ast.document_structure import DocumentStructureExtractor

        # Build the AST
        exporter = self.get_ast(metadata_file=metadata_file)
        ast = exporter.build_ast()

        # Extract document structure
        extractor = DocumentStructureExtractor(ast)
        structure = extractor.extract()

        return structure

    def get_docx(
        self,
        main_tmpl=MY_DOCX_TMPL,
        app_tmpl=MY_DOCX_TMPL_BLANK,
        use_hyperlink_references=True,
        enable_word_com_automation=False,
        use_custom_docx_compile=True,
        document_properties=None,
    ):
        """The DOCX exporter. ``main_tmpl`` / ``app_tmpl``: the templates the main part and the
        appendix are composed into. ``use_hyperlink_references`` has no effect: references are always
        known by their labels, never searched for in the text. ``document_properties``: ``{name: value}`` set as the document's
        custom properties, and shown by every DOCPROPERTY field of the document -- e.g. a template's
        page header or title page: ``{ DOCPROPERTY DocumentNumber \\* MERGEFORMAT }``. A datetime is
        shown in the field's date format, ``{ DOCPROPERTY Issued \\@ "d MMMM yyyy" \\* MERGEFORMAT }``,
        with English names of days and months (Word uses the text's language when it updates the
        field), and as ``MM/dd/yyyy`` when the field has none. The text switches Upper, Lower, FirstCap
        and Caps are followed too. A field with another switch, or on a name that isn't given, keeps its
        text, and a warning names it."""
        from paradoc.io.word.exporter import WordExporter

        return WordExporter(
            self,
            main_tmpl=main_tmpl,
            app_tmpl=app_tmpl,
            use_hyperlink_references=use_hyperlink_references,
            enable_word_com_automation=enable_word_com_automation,
            use_custom_docx_compile=use_custom_docx_compile,
            document_properties=document_properties,
        )

    def send_to_frontend(self, metadata_file=None, embed_images=True, use_static_html=False, frontend_id=None):
        """
        Send document to Paradoc frontend reader via WebSocket.

        Args:
            metadata_file: Optional metadata file path
            embed_images: If True, embed images as base64 in WebSocket messages
            use_static_html: If True, extract frontend.zip and open in browser
            frontend_id: Optional frontend ID to target specific frontend instance. If None, sends to all connected frontends.
        """
        shutil.rmtree(self.dist_dir, ignore_errors=True)

        html = self.get_ast(metadata_file=metadata_file)
        html.send_to_frontend(embed_images=embed_images, use_static_html=use_static_html, frontend_id=frontend_id)

    def export_static(
        self,
        output_dir: pathlib.Path | str,
        metadata_file=None,
        embed_images: bool = True,
        include_frontend: bool = True,
        header_links: Optional[Iterable[dict]] = None,
    ) -> bool:
        """
        Export document to static files for web hosting without a WebSocket server.

        This method generates all the data files (JSON) needed to render the document
        in a static web environment. The output can be served by any static file server.

        Args:
            output_dir: Directory to write the static files to
            metadata_file: Optional metadata file path
            embed_images: If True, embed images as base64 in the data files
            include_frontend: If True, copy the frontend HTML/JS files to output_dir
            header_links: Optional iterable of link dicts (``{"label": str, "href": str,
                "target": str?, "rel": str?}``) rendered into the Topbar. Hosts that embed
                or link to the bundle (Sphinx, MkDocs, ...) can use this for a
                "Back to docs" affordance without rebuilding the frontend.

        Returns:
            True. Raises :class:`~paradoc.exceptions.BuildFailed`, once everything that can be is written,
            when a part of the document or of the export failed.

        Example:
            >>> one = OneDoc("my_report")
            >>> one.add_table("results", df, "Results Table")
            >>> one.export_static("./static_output")
            # Output: ./static_output/index.html, manifest.json, sections/, etc.
        """
        output_dir = pathlib.Path(output_dir)
        self.own_output.add_folder(output_dir)

        # get_ast prepares the build directory and substitutes the variables.
        ast_exporter = self.get_ast(metadata_file=metadata_file)
        done = ast_exporter.export_to_static_files(
            output_dir=output_dir,
            embed_images=embed_images,
            include_frontend=include_frontend,
            header_links=list(header_links) if header_links is not None else None,
        )
        if self.build_errors:
            raise BuildFailed(self.build_errors)
        return done

    def _reclaim_work_dir(self) -> None:
        """Take the work directory back when another document has been opened on it since this one was."""
        if not self._work.taken_over():
            return
        connection = self.db_manager.connection
        if connection is not None and connection.total_changes:
            raise RuntimeError(
                f'Work directory "{self.work_dir}" has been taken over by another document, and the tables and '
                f'plots added to the database for "{self.source_dir}" are gone. Pass each document its own '
                "work_dir, or compile one before opening the next."
            )
        self.db_manager.close()
        self._work.prepare()

    def _prep_compilation(self, metadata_file=None):
        self.build_errors.clear()
        self._reclaim_work_dir()
        self.build_dir.mkdir(exist_ok=True, parents=True)
        self.dist_dir.mkdir(exist_ok=True, parents=True)
        before = set(self._copied_files)
        self._copied_files.clear()
        self._files_left_out.clear()
        self._copy_source_files()
        # A file deleted since this object's last build must not stay beside its former neighbours.
        for gone in before - set(self._copied_files):
            (self.build_dir / gone.relative_to(self.source_dir)).unlink(missing_ok=True)
        self._set_metadata_file(metadata_file)

    def _left_out(self, folder: pathlib.Path, path: str | pathlib.Path) -> bool:
        """Whether ``path`` can't be written in the output ``folder``, as a link there leads out of it. Warns once
        for each file in a build."""
        if not leads_outside(folder, path):
            return False
        file = folder.resolve() / path
        if file not in self._files_left_out:
            self._files_left_out.add(file)
            logger.warning(f'"{path}" is not copied to "{folder}": a link there leads out of it')
        return True

    def _copy_source_files(self) -> None:
        """Copy the source files this preparation has not copied yet, or that changed since it did."""
        # Move/copy all non-markdown assets into build and dist so Pandoc and the HTTP server can resolve them
        # The list is complete before the first copy is made: the copies can lie in the source directory too.
        for fp in self.own_output.source_files():
            # Skip metadata.yaml files for both build and dist directories
            if fp.suffix.lower() in (".yaml", ".py", ".db"):
                continue

            # Python bytecode caches: ``__pycache__/*.pyc`` and stray
            # ``.pyo`` files from local ``populate_*.py`` runs. ``.py``
            # is filtered above; ``.pyc`` slipped through because the
            # suffix doesn't match. Same idea for OS-level junk
            # (``.DS_Store`` on macOS, ``Thumbs.db`` on Windows) and
            # any dotfile. None of these belong in the published bundle.
            rel = fp.relative_to(self.source_dir)
            if any(part == "__pycache__" or part.startswith(".") for part in rel.parts):
                continue
            if fp.suffix.lower() in (".pyc", ".pyo"):
                continue
            if fp.name in ("Thumbs.db",):
                continue

            stat = fp.stat()
            state = (stat.st_mtime_ns, stat.st_size)
            if self._copied_files.get(fp) == state:
                continue
            self._copied_files[fp] = state

            rel_path = fp.relative_to(self.source_dir)
            # Preserve relative structure; if there is only one segment, keep it
            rel_without_first = pathlib.Path(*rel_path.parts[1:]) if len(rel_path.parts) > 1 else rel_path
            build_file = path_inside(self.build_dir, rel_path)
            os.makedirs(build_file.parent, exist_ok=True)
            shutil.copyfile(fp, build_file)  # without a read-only mode, which would stop the next build

            if fp.suffix.lower() in (".md",):
                continue

            if self._left_out(self.dist_dir, rel_without_first):
                continue  # the exporters give an image that the document shows another name
            dist_file = self.dist_dir / rel_without_first
            os.makedirs(dist_file.parent, exist_ok=True)
            shutil.copyfile(fp, dist_file)

    def _set_metadata_file(self, metadata_file) -> None:
        # A metadata file of the document's own is used as is; otherwise a default one is generated in the
        # build directory (never in the source tree).
        if metadata_file is not None:
            self.metadata_file = pathlib.Path(metadata_file)
            if not self.metadata_file.is_file():
                raise FileNotFoundError(f'The metadata file "{self.metadata_file.absolute()}" does not exist')
        elif (self.source_dir / "metadata.yaml").exists():
            self.metadata_file = self.source_dir / "metadata.yaml"
        else:
            self.metadata_file = self.build_dir / "metadata.yaml"

        if not self.metadata_file.exists():
            with open(self.metadata_file, "w") as f:
                # Use correct pandoc-crossref metadata format
                # figureTitle and tableTitle are the proper settings for pandoc-crossref
                f.write("linkReferences: true\n")
                f.write("nameInLink: true\n")
                f.write('figureTitle: "Figure"\n')
                f.write('tableTitle: "Table"\n')
                f.write('figPrefix: "Figure"\n')  # Keep for backwards compatibility
                f.write('tblPrefix: "Table"\n')  # Keep for backwards compatibility
                if self.use_default_html_style is True:
                    f.write("stylesheet: style.css\n")
            # A style.css of the document's own was copied into the build directory above.
            css_style = self.build_dir / "style.css"
            if css_style.exists() is False:
                shutil.copy(MY_DEFAULT_HTML_CSS, css_style)

    def compile(
        self,
        output_name,
        auto_open=False,
        metadata_file=None,
        export_format: ExportFormats | str = ExportFormats.DOCX,
        send_to_frontend=None,
        update_docx_with_com=True,
        **kwargs,
    ) -> WordExporter | PdfExporter | None:
        """
        Compiles a report into the specified format and handles the resultant exported
        file accordingly. Depending on the export format, different specialized exporters
        are used, and variable substitutions are performed where necessary. The resulting
        file can then be optionally opened, sent to a frontend, or copied to a specific
        output directory.

        :param output_name: Name of the output file without the file extension.
        :type output_name: str
        :param auto_open: Whether to automatically open the compiled document after export.
        :type auto_open: bool, optional
        :param metadata_file: Path to an optional metadata file to be used for compilation, instead of the
            document's own. Relative to the current directory; it must exist.
        :type metadata_file: str, optional
        :param export_format: The format in which to export the report.
        :type export_format: ExportFormats | str
        :param send_to_frontend: Deprecated and ignored (it never had an effect). Call
            :meth:`OneDoc.send_to_frontend` to send the document to a frontend.
        :type send_to_frontend: bool, optional
        :param update_docx_with_com: Specifies whether to perform certain DOCX updates using COM.
            Applicable only for DOCX export.
        :type update_docx_with_com: bool, optional
        :param kwargs: Additional keyword arguments used specifically by certain exporters
            or configurations such as custom DOCX compilation or navbar inclusion in HTML.
        :type kwargs: dict, optional
        :return: None
        :rtype: NoneType
        """

        if send_to_frontend is not None:
            import warnings

            warnings.warn(
                "OneDoc.compile(send_to_frontend=...) has no effect and will be removed; "
                "call OneDoc.send_to_frontend() instead.",
                DeprecationWarning,
                stacklevel=2,
            )

        if isinstance(export_format, str):
            export_format = ExportFormats(export_format)

        dest_file = (self.dist_dir / output_name).with_suffix(f".{export_format.value}").resolve().absolute()

        logger.info(f'Compiling OneDoc report to "{dest_file}"')
        if self.output_dir is not None:
            output_dir = pathlib.Path(self.output_dir)
            self.own_output.add_document(output_dir / dest_file.name if output_dir.is_dir() else output_dir)
        self._prep_compilation(metadata_file=metadata_file)
        self._perform_variable_substitution()
        self._write_bundle_artifacts(doc_id=output_name)
        converter = None
        if export_format == ExportFormats.DOCX:
            import platform

            # No longer need to inject table names into cells - using bookmark-based identification
            wordx = self.get_docx(**kwargs)
            wordx.export(output_name, dest_file, check_open_docs=auto_open)

            if update_docx_with_com and platform.system() == "Windows":
                from paradoc.io.word.com_api.com_utils import docx_update
                from paradoc.io.word.utils import request_field_update_on_open

                if docx_update(dest_file):
                    # Word has evaluated the fields; don't have it offer to again on every open.
                    request_field_update_on_open(dest_file, request=False)
            converter = wordx
        elif export_format == ExportFormats.PDF:
            # `pdf_config`: a PdfExportConfig -- from `[build.<profile>.pdf]` when built through
            # paradoc.tasks, or passed by a caller directly; None means the defaults.
            pdf_config = kwargs.get("pdf_config")
            if pdf_config is not None and pdf_config.engine == "chromium":
                from paradoc.io.pdf.chromium import ChromiumPdfExporter

                pdf = ChromiumPdfExporter(self, config=pdf_config)
            else:
                from paradoc.io.pdf.exporter import PdfExporter, resolve_pdf_engine

                resolve_pdf_engine()  # fail before the (long) conversion when no engine is installed
                pdf = PdfExporter(self, config=pdf_config)
            pdf.export(dest_file)
            converter = pdf
        elif export_format == ExportFormats.ODT:
            from paradoc.io.odt.exporter import OdtExporter

            odt = OdtExporter(self)
            odt.export(dest_file)
            converter = odt
        elif export_format == ExportFormats.HTML:
            from paradoc.io.html.exporter import HTMLExporter

            html = HTMLExporter(self)
            html.export(dest_file, include_navbar=kwargs.get("include_navbar", True))
        else:
            raise NotImplementedError(f'Export format "{export_format}" is not yet supported')

        if self.output_dir is not None:
            logger.info(f'Copying outputted document from "{dest_file}" to "{self.output_dir}"')
            from paradoc.io.word.utils import explain_file_in_use

            target = pathlib.Path(self.output_dir)
            with explain_file_in_use(target / dest_file.name if target.is_dir() else target):
                shutil.copy(dest_file, self.output_dir)

        if auto_open is True:
            from .open_file import open_file

            open_file(dest_file)

        if self.build_errors:
            raise BuildFailed(self.build_errors)

        return converter

    def add_table(self, name, df: pd.DataFrame, caption: str, tbl_format: TableFormat = TableFormat(), **kwargs):
        if '"' in caption:
            raise ValueError('Using characters such as " currently breaks the caption search in the docs compiler')
        self._uniqueness_check(name)
        self.tables[name] = Table(name, df, caption, tbl_format, **kwargs)

    def add_equation(self, name, func: Callable, custom_eq_str_compiler=None, **kwargs):
        self._uniqueness_check(name)
        self.equations[name] = Equation(name, func, custom_eq_str_compiler=custom_eq_str_compiler, **kwargs)

    def add_filter(self, instance) -> None:
        """Register a ``Filter`` instance made at run time, so the markdown's ``${ <name>.<attr> }`` (and
        ``<!-- if <name>.<attr> -->``) resolve against it -- as an instance in the doc root's ``filters.py`` does.

        For values computed by the script that builds the document (one filter per analysed object, say),
        rather than by a module of its own. The name must be unique: a ``filters.py`` instance of the same name
        is an error when the document compiles."""
        from paradoc.filters import Filter

        if not isinstance(instance, Filter):
            raise TypeError(f"add_filter takes a paradoc.filters.Filter instance, got {type(instance).__name__}")
        self._filter_registry.register(instance)

    def _get_table_markdown_from_db(self, full_reference: str, key_clean: str, commented: bool = False):
        """
        Generate markdown table from database using annotations.

        Args:
            full_reference: Full markdown reference including annotations (e.g., {{__my_table__}}{tbl:index:no})
            key_clean: Clean table key (without __ markers)
            commented: Whether the reference is in a comment, where its label is not printed

        Returns:
            Markdown table string or None if not found in database
        """
        # Check if table exists in database
        table_data = self.db_manager.get_table(key_clean)
        if table_data is None:
            return None

        # Parse annotation from full reference if present
        annotation = None
        try:
            _, annotation = parse_table_reference(full_reference)
        except (ValueError, AttributeError):
            pass

        # Convert to DataFrame
        df = table_data_to_dataframe(table_data)

        # Apply annotation transformations (sorting, filtering)
        show_index = table_data.show_index_default
        if annotation:
            df, show_index = apply_table_annotation(df, annotation, table_data.show_index_default)

        # Generate unique key for this table instance
        # Track usage count and append numeric suffix for reused tables
        captioned = not (annotation and annotation.no_caption)
        unique_key = self._unique_key(self._table_key_usage_count, "tbl", key_clean, captioned and not commented)

        # NOTE: We no longer need to inject the table name into the first cell
        # Table identification now uses the bookmark/hyperlink anchor system from pandoc-crossref
        # This eliminates data corruption and makes the system more robust

        # Convert to markdown
        tbl_str = grid_table_markdown(df, index=show_index)

        # Add caption unless nocaption flag is set
        # NOTE: Do NOT include the annotation in the caption - it's only for transformation
        if not (annotation and annotation.no_caption):
            tbl_str += f"\n\nTable: {table_data.caption}"
            tbl_str += f" {{#tbl:{unique_key}}}"

        # Create and store Table object for DOCX export compatibility
        # Store with unique_key (including usage count suffix) to handle multiple instances
        table_obj = Table(name=unique_key, df=df, caption=table_data.caption, link_name_override=unique_key)
        self._register_generated(self.tables, unique_key, table_obj)

        return tbl_str

    def _unique_key(self, usage: Dict[str, int], kind: str, key: str, labelled: bool) -> str:
        """The key of this use of a stored table or plot: `key`, then `key_1`, `key_2`, ... for its repeats.

        A repeat with a label (``labelled``) leaves out each number whose label the document prints elsewhere.
        """
        if key not in usage:
            usage[key] = 0
            return key
        usage[key] += 1
        while labelled and f"{kind}:{key}_{usage[key]}" in self._printed_labels:
            usage[key] += 1
        return f"{key}_{usage[key]}"

    def _collect_labels(self) -> None:
        """Find the labels the document prints, except those of repeated tables and plots.

        These are the labels in the desugared text (written by hand, or from a value, a figure block or a
        filter), those a `{{name}}` brings, and the first use of each stored table and plot. pandoc-crossref
        stops at a label that is there twice. It numbers nothing without a caption, or in code or a comment.

        Finds what _picture_name has to know in advance as well.
        """
        self._printed_labels.clear()
        self._picture_owners.clear()
        shown = []
        self._commented_references.clear()
        stored_tables, stored_plots = set(self.db_manager.list_tables()), set(self.db_manager.list_plots())
        used = set()
        for mdf in self.md_files_main + self.md_files_app:
            md_str = self._desugared_md_cache[mdf.path]
            shown.append(md_str)
            printed = blank_unprinted(md_str)
            self._printed_labels |= find_labels(printed)
            for ref in self._find_references(md_str, mdf):
                name = ref.name
                commented = printed[ref.start] == " "
                if commented:
                    self._commented_references.add((mdf.path, ref.start))
                if ref.is_db_key and (name in stored_tables or name in stored_plots):
                    kind, parse = (
                        ("tbl", parse_table_reference) if name in stored_tables else ("fig", parse_plot_reference)
                    )
                    label = f"{kind}:{name}"
                    if label in used:
                        continue
                    used.add(label)
                    if kind == "fig":
                        self._picture_owners.setdefault(_same_file(f"{name}.png"), name)
                    try:
                        annotation = parse(ref.full)[1]
                    except (ValueError, AttributeError):
                        annotation = None
                    if commented or (annotation and annotation.no_caption):
                        continue
                    if kind == "tbl" or self.db_manager.get_plot(name).caption:
                        self._printed_labels.add(label)
                elif commented:
                    continue
                elif name in self.tables:
                    shown.append(self.tables[name].to_markdown(flags=ref.flags))
                    self._printed_labels |= find_labels(shown[-1])
                elif name not in self.equations and name in self.variables:
                    shown.append(str(self.variables[name]))
                    self._printed_labels |= find_labels(blank_unprinted(shown[-1]))
        self._shown_text = _same_file("\n".join(shown))

    def _picture_name(self, key: str, unique_key: str, png: pathlib.Path, source_dir: pathlib.Path) -> str:
        """The file name in the build for the picture ``png`` of this use of the plot ``key``.

        ``<unique_key>.png``, unless that is the picture of another plot (the first use of each plot comes before
        the repeats of others) or of an image in ``source_dir`` that the document shows too.
        """
        name = f"{unique_key}.png"
        same = _same_file(name)
        taken = self._picture_owners.setdefault(same, key) != key
        if not taken and _same_file(f"images/{name}") in self._shown_text:
            own = [f for f in source_dir.glob("images/*") if _same_file(f.name) == same and f.is_file()]
            taken = any(f.read_bytes() != png.read_bytes() for f in own)
        if not taken:
            return name
        return f"{hashlib.sha256(json.dumps([key, unique_key]).encode('utf-8')).hexdigest()[:8]}-{name}"

    @property
    def _plot_cache_dir(self) -> pathlib.Path:
        return self.work_dir / PLOT_CACHE / PLOT_PICTURES

    @property
    def _last_plots_file(self) -> pathlib.Path:
        """The names of the pictures the last build used. Cleared when the source database changes."""
        return self.work_dir / PLOT_CACHE / "last_plots.json"

    @staticmethod
    def _plot_id(plot_data, width: int, height: int) -> str:
        """What tells one plot picture from another within a build: the stored plot and the size."""
        # Not sort_keys: the order of the columns decides which one is x.
        spec = [plot_data.key, plot_data.plot_type, plot_data.custom_function_name, plot_data.data, width, height]
        return hashlib.sha256(json.dumps(spec).encode("utf-8")).hexdigest()

    def _plot_png(self, plot_data, width: int, height: int):
        """The cache file of a plot's picture, and the figure to render into it: None when the file is valid.

        The file is named by a hash of the finished figure, so by everything that decides the picture (data,
        template, how the figure is made), and of what draws it: the versions of plotly, its export defaults,
        kaleido and the browser, and the fonts. Where that doesn't tell all, only a picture the last build used is
        reused. A custom function's picture is reused only within the build that rendered it.
        """
        import plotly

        plot_id = self._plot_id(plot_data, width, height)
        cached = self._build_plots.get(plot_id)
        if cached is not None and cached.is_file():
            return cached, None

        if self._plots_drawn_by is None:
            self._plots_drawn_by = (drawn_by(),)
        (drawer,) = self._plots_drawn_by

        # Of a copy: making a figure changes the data it is made from, and so the plot's _plot_id.
        own = plot_data.model_copy(update={"data": copy.deepcopy(plot_data.data)})
        fig = self.plot_renderer._create_figure(own)
        fig.update_layout(width=width, height=height)
        text = fig.to_json()
        decides = [text, plotly.__version__, repr(vars(plotly.io.defaults)), drawer or ""]
        digest = hashlib.sha256("\n".join(decides).encode("utf-8")).hexdigest()[:16]
        png = path_inside(self._plot_cache_dir, f"{plot_data.key}_{width}x{height}_{digest}.png")
        if plot_data.plot_type == "custom" or not png.is_file():
            return png, fig
        if (drawer is None or loads_from_outside(fig, text)) and png.name not in self._last_plots():
            return png, fig
        note_use(png)  # before it is read: from here on no other build deletes it
        if not is_whole_png(png):
            return png, fig
        self._build_plots[plot_id] = png
        return png, None

    def _last_plots(self) -> list:
        try:
            names = json.loads(self._last_plots_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return names if isinstance(names, list) else []

    def _render_plots(self, plots: list[tuple], batch: bool = True) -> None:
        """Render ``(plot_data, width, height, png, fig)`` entries into their cache files.

        Rendered in a temporary directory and moved when complete: an interrupted render leaves no cache file.
        The finished pictures are kept when others fail, which raises.
        """
        import plotly.io as pio

        with tempfile.TemporaryDirectory(dir=self._plot_cache_dir) as tmp:
            files = [str(pathlib.Path(tmp) / f"{i}.png") for i in range(len(plots))]
            entries = list(zip(plots, files))

            # kaleido 1.x ignores the layout size on export: pass it explicitly as well.
            def draw_batch(batch_entries: list[tuple]) -> None:
                batch_plots, batch_files = map(list, zip(*batch_entries))
                _, widths, heights, _, figs = map(list, zip(*batch_plots))
                draw(pio.write_images, fig=figs, file=batch_files, format="png", width=widths, height=heights)

            error = None
            try:
                if batch:
                    try:
                        draw_batch(entries)
                    except Exception:
                        # Fallback to ensure chrome is installed
                        from plotly.io._kaleido import get_chrome

                        get_chrome()
                        if left := [entry for entry in entries if not is_whole_png(entry[1])]:
                            draw_batch(left)
                else:
                    for (_, width, height, _, fig), file in entries:
                        draw(fig.write_image, file, format="png", width=width, height=height)
            except Exception as e:
                error = e

            missing = []
            for (plot_data, width, height, png, _), file in entries:
                if not is_whole_png(file):
                    missing.append(plot_data.key)
                    continue
                os.replace(file, png)
                self._build_plots[self._plot_id(plot_data, width, height)] = png
                logger.info(f'Rendered and cached plot "{plot_data.key}" ({width}x{height})')
            if error is not None:
                raise error
            if missing:  # kaleido leaves out what it can't draw in a batch, without an error
                raise RuntimeError(f"no picture was made of: {', '.join(missing)}")

    def _remove_unused_plots(self) -> None:
        """Note the pictures this build uses, and delete others that are too old or too many."""
        used = set(self._build_plots.values())
        self._last_plots_file.write_text(json.dumps(sorted(png.name for png in used)), encoding="utf-8")
        remove_unused(self._plot_cache_dir, used)

    def _get_plot_markdown_from_db(self, full_reference: str, key_clean: str, mdf, commented: bool = False) -> str:
        """
        Generate markdown image from database plot using annotations.
        An unchanged plot is not rendered again: see _plot_png.

        Args:
            full_reference: Full markdown reference including annotations (e.g., {{__my_plot__}}{plt:width:800})
            key_clean: Clean plot key (without __ markers)
            mdf: MarkDownFile instance for path context
            commented: Whether the reference is in a comment, where its label is not printed

        Returns:
            Markdown image string or empty string if not found in database
        """

        plot_data = self.db_manager.get_plot(key_clean)
        if plot_data is None:
            return ""

        # Parse annotation from full reference if present
        annotation = None
        try:
            _, annotation = parse_plot_reference(full_reference)
            if annotation:
                logger.debug(
                    f"Parsed plot annotation for {key_clean}: width={annotation.width}, height={annotation.height}"
                )
        except (ValueError, AttributeError) as e:
            logger.warning(f"Failed to parse plot annotation: {e}")

        # Generate unique key for this plot instance
        captioned = bool(plot_data.caption) and not (annotation and annotation.no_caption)
        unique_key = self._unique_key(self._plot_key_usage_count, "fig", key_clean, captioned and not commented)

        # Determine size
        width = annotation.width if annotation and annotation.width else plot_data.width or 800
        height = annotation.height if annotation and annotation.height else plot_data.height or 600

        # Usually rendered already, by _collect_and_render_plots_parallel
        try:
            cache_png, fig = self._plot_png(plot_data, width, height)
            if fig is not None:
                self._render_plots([(plot_data, width, height, cache_png, fig)], batch=False)
        except Exception as e:
            logger.error(f'Failed to render plot "{key_clean}": {e}')
            return self._record_block_error("plot", key_clean, e)

        # Now copy cached PNG to output locations
        plot_filename = self._picture_name(key_clean, unique_key, cache_png, mdf.path.parent)

        # Get the relative path from markdown file to images subdirectory
        md_rel_path = mdf.build_file.relative_to(self.build_dir)
        md_parent_dir = self.build_dir / md_rel_path.parent

        # Create images directory next to the markdown file
        images_dir_build = md_parent_dir / "images"
        plot_path = path_inside(self.build_dir, images_dir_build / plot_filename)
        images_dir_build.mkdir(parents=True, exist_ok=True)

        # Also save to dist dir for final output
        dist_md_parent = self.dist_dir / md_rel_path.parent
        images_dir_dist = dist_md_parent / "images"
        dist_plot_path = images_dir_dist / plot_filename

        # Copy from cache to output directories
        shutil.copy(cache_png, plot_path)
        if not leads_outside(self.dist_dir, dist_plot_path):  # else the exporters place it under another name
            images_dir_dist.mkdir(parents=True, exist_ok=True)
            shutil.copy(cache_png, dist_plot_path)

        # Build markdown reference with proper pandoc-crossref syntax
        caption = "" if (annotation and annotation.no_caption) else plot_data.caption
        fig_id = f"fig:{unique_key}"

        if caption and not (annotation and annotation.no_caption):
            own_key = ""
            if unique_key != key_clean and self.db_manager.get_plot(unique_key) is not None:
                # The reader finds the plot by the label, which is another plot's key here.
                quoted = key_clean.replace("\\", "\\\\").replace('"', '\\"')
                own_key = f' data-plot-key="{quoted}"'
            img_markdown = f"![{caption}](images/{plot_filename}){{#{fig_id}{own_key}}}"
        else:
            img_markdown = f"![](images/{plot_filename}){{#{fig_id}}}"

        # Add plot-based figure to figures dictionary for DOCX export
        # This ensures format_figures() can find database-generated plots
        if caption:
            from paradoc.common import Figure

            file_path_str = f"images/{plot_filename}"
            figure = Figure(
                name=unique_key, caption=caption, reference=fig_id, file_path=file_path_str, md_instance=mdf
            )
            self._register_generated(self.figures, caption, figure)

        return img_markdown

    def _collect_and_render_plots_parallel(self, max_workers: Optional[int] = None):
        """
        Collect all plots that need rendering and render them using batch write_images.

        This pre-renders plots before variable substitution using plotly.io.write_images
        which batches the processing and is much faster than rendering one at a time.

        Args:
            max_workers: Unused parameter kept for API compatibility
        """
        logger.info("Collecting plots for batch rendering")

        plots_to_render = {}  # _plot_id -> (plot_data, width, height, png, figure)

        # Scan all markdown files to find plot references -- in the desugared text, as the
        # substitution pass does. Scanning the original file (`mdf.get_variables()`) missed every
        # `${...}` plot reference, which only becomes `{{__key__}}` once desugared: none were
        # batched, and each was then rendered on its own by `_get_plot_markdown_from_db`, a fresh
        # headless Chrome per plot (~4 s each). It also took match offsets from the original text
        # and applied them to the desugared one.
        cache = getattr(self, "_desugared_md_cache", {})
        for mdf in self.md_files_main + self.md_files_app:
            md_str = cache.get(mdf.path) or mdf.read_original_file()

            for ref in self._find_references(md_str, mdf):
                # Only process database plot keys (keys with __ markers)
                if not ref.is_db_key:
                    continue
                key_clean, full_reference = ref.name, ref.full

                # Try to get plot data
                plot_data = self.db_manager.get_plot(key_clean)
                if plot_data is None:
                    continue

                # Parse annotation
                annotation = None
                try:
                    _, annotation = parse_plot_reference(full_reference)
                except (ValueError, AttributeError):
                    pass

                # Determine size
                width = annotation.width if annotation and annotation.width else plot_data.width or 800
                height = annotation.height if annotation and annotation.height else plot_data.height or 600

                plot_id = self._plot_id(plot_data, width, height)
                if plot_id in plots_to_render:
                    continue
                try:
                    png, fig = self._plot_png(plot_data, width, height)
                except Exception as e:
                    logger.error(f'Failed to create figure for plot "{key_clean}": {e}')
                    continue
                if fig is not None:
                    plots_to_render[plot_id] = (plot_data, width, height, png, fig)

        if not plots_to_render:
            logger.info("No plots need rendering (all cached)")
            return

        logger.info(f"Rendering {len(plots_to_render)} plots using batch write_images")

        try:
            self._render_plots(list(plots_to_render.values()))
        except Exception as e:
            logger.error(f"Batch rendering failed: {e}")
            logger.info("Falling back to individual plot rendering")
            for plot_id, plot in plots_to_render.items():
                if plot_id in self._build_plots:
                    continue  # drawn in the batch
                try:
                    self._render_plots([plot], batch=False)
                except Exception as e_individual:
                    logger.error(f'Failed to render plot "{plot[0].key}": {e_individual}')

    def _perform_variable_substitution(self):
        """Perform variable substitution in markdown files.

        Runs in two passes:
          1) Desugar `${...}` references to the legacy `{{__key__}}{plt|tbl:...}`
             form (or substitute scalars directly). The result is cached per
             markdown file so the plot-prerender scan and the main substitution
             loop see the same desugared content.
          2) Run the legacy `{{...}}` parser (table/plot/equation/variable),
             emitting a deprecation warning whenever a legacy `{{__key__}}`
             match is encountered.
        """
        logger.info("Performing variable substitution")
        self._build_plots.clear()
        self._plots_drawn_by = None
        self._filter_registry.clear_cache()
        self._plot_cache_dir.mkdir(parents=True, exist_ok=True)

        # Reset table and plot key usage counters for each compilation
        self._table_key_usage_count.clear()
        self._plot_key_usage_count.clear()
        self._left.clear()
        self._origins.clear()
        self._without_value.clear()
        self._forget_generated()

        # Discover the filter instances, once for all builds.
        self._discover_filters_once()
        if self._filters_error is not None:
            self._add_build_error(
                "filters",
                self._filters_from,
                f"could not be loaded, so no reference to its filters is resolved: {self._filters_error}; "
                "correct the file",
            )

        # Reset per-build figure-source key counters.
        self._fig_source_key_counter: Dict[str, int] = {}

        # Phase 1: desugar ${...} → legacy form (in-memory, never written to disk).
        # Keep the original (pre-desugar, pre-figure-source) text per file too;
        # the legacy `{{__key__}}` deprecation warning checks against the
        # original so paradoc's own desugar output doesn't trigger false
        # positives.
        self._desugared_md_cache = {}
        self._pre_desugar_md_cache = {}
        self._inserted_values: Dict[pathlib.Path, list[tuple[int, int]]] = {}
        desugared = []
        for mdf in self.md_files_main + self.md_files_app:
            original = mdf.read_original_file()
            self._pre_desugar_md_cache[mdf.path] = original
            # Conditional text first: a dropped branch's substitutions and figure blocks are never resolved.
            conditioned = self._apply_conditions(original, mdf)
            after_figsrc = self._preprocess_figure_sources(conditioned, mdf)
            desugared.append((mdf, after_figsrc, self._desugar_new_syntax(after_figsrc, mdf)))

        # A filter called further down the document may have stored what an earlier reference names.
        for mdf, md_str, pieces in desugared:
            self._desugared_md_cache[mdf.path] = self._desugar_late_references(md_str, pieces, mdf)

        # After every file's figure blocks and filters have run: what they registered stays.
        self.db_manager.drop_unregistered("figure block", self._work.source_db)

        # filters.py, a filter or a figure source may have written pictures beside the markdown by now.
        self._copy_source_files()

        self._collect_labels()

        # Pre-render all plots in parallel before substitution
        self._collect_and_render_plots_parallel()

        built: list[str] = []
        for mdf in self.md_files_main + self.md_files_app:
            md_file = mdf.path
            os.makedirs(mdf.new_file.parent, exist_ok=True)
            md_str = self._desugared_md_cache[mdf.path]
            parts: list[str] = []
            last = 0
            marked: list[_Left] = []  # what is left as written, by the number of its mark
            left = iter([*self._left[mdf.path], _Left("", len(md_str), None)])
            next_left = next(left)

            def copy(start: int, end: int) -> None:
                """Copy the text of the file, with a mark for each `${...}` that is left in it."""
                nonlocal next_left
                while next_left.pos < end:
                    if next_left.pos >= start:
                        parts.extend((md_str[start : next_left.pos], mark(len(marked), len(next_left.raw))))
                        marked.append(next_left)
                        start = next_left.pos + len(next_left.raw)
                    next_left = next(left)
                parts.append(md_str[start:end])

            for ref in self._find_references(md_str, mdf):
                key_clean, full_reference = ref.name, ref.full
                copy(last, ref.start)
                last = ref.start + len(ref.raw)

                # Check database first for table/plot keys (keys with __ markers)
                if ref.is_db_key:
                    commented = (mdf.path, ref.start) in self._commented_references
                    # Skip the deprecation warning when the legacy match was
                    # produced by our own ${...} → {{__key__}} desugar pass
                    # rather than the user's source. We test by substring
                    # against the pre-desugar text.
                    pre = self._pre_desugar_md_cache.get(mdf.path, "")
                    if ref.raw in pre:
                        self._warn_legacy_syntax(ref.raw, md_str, mdf)

                    # Try table substitution first
                    db_table_markdown = self._get_table_markdown_from_db(full_reference, key_clean, commented)
                    if db_table_markdown is not None:
                        logger.info(f'Substituting table "{key_clean}" from database')
                        # Replace both the variable and annotation if present
                        parts.append(db_table_markdown)
                        last = ref.start + len(full_reference)
                        continue

                    # Try plot substitution
                    db_plot_markdown = self._get_plot_markdown_from_db(full_reference, key_clean, mdf, commented)
                    if db_plot_markdown != "":
                        logger.info(f'Substituting plot "{key_clean}" from database')
                        # Replace both the variable and annotation if present
                        parts.append(db_plot_markdown)
                        last = ref.start + len(full_reference)
                        continue

                # Fall back to in-memory dictionaries
                tbl = self.tables.get(key_clean, None)
                eq = self.equations.get(key_clean, None)
                variables = self.variables.get(key_clean, None)

                if tbl is not None:
                    tbl.md_instances.append(mdf)
                    # No longer need to pass use_table_var_substitution - using bookmark-based identification
                    new_str = tbl.to_markdown(include_name_in_cell=False, flags=ref.flags)
                elif eq is not None:
                    eq.md_instances.append(mdf)
                    new_str = eq.to_latex()
                elif variables is not None:
                    new_str = str(variables)
                else:
                    logger.error(f'key "{key_clean}" located in {md_file} has not been substituted')
                    new_str = ref.raw
                    if names_something(ref) and not is_escaped(md_str, ref.start):
                        # In double braces as before: raw TeX can take them for its own.
                        new_str = f"{{{{{mark(len(marked), len(ref.raw) - 4)}}}}}"
                        fix = f"correct the name or write it as ${{ {ref.raw.strip('{} ').split('|')[0].strip('_ ')} }}"
                        marked.append(_Left(ref.raw, ref.start, "nothing is found under this name", fix))

                parts.append(new_str)

            copy(last, len(md_str))
            md_str = isolate_block_figures("".join(parts))
            if marked:
                md_str = self._replace_marks(md_str, marked, mdf)
            built.append(md_str)

        for mdf, md_str in zip(self.md_files_main + self.md_files_app, self._mark_img_tags(built)):
            with open(mdf.build_file, "w", encoding="utf-8") as f:
                f.write(md_str)

        self._remove_unused_plots()

    def _find_references(self, md_str: str, mdf: MarkDownFile) -> Iterator[LegacyReference]:
        """The `{{...}}` references of a desugared markdown file, not those in the values it got from `${...}`.

        One with a `${...}` in it that has no value, `{{__name__}}{tbl:filter:${ lost }}`, is none either: its
        options are not what was meant, so all of it stays as written.
        """
        without_value = self._without_value.get(mdf.path, [])
        for ref in find_legacy_references(md_str, self._inserted_values.get(mdf.path, ())):
            i = bisect_left(without_value, ref.start)
            if i == len(without_value) or without_value[i] >= ref.start + len(ref.full):
                yield ref

    def _register_generated(self, registry: dict, key: str, entry: Table | Figure) -> None:
        """Enter a database table or plot in ``registry`` (`tables` or `figures`) for this preparation."""
        self._generated.append((registry, key, entry, registry.get(key)))
        registry[key] = entry

    def _forget_generated(self) -> None:
        """Take out what the previous preparation entered, and put back what it replaced.

        Runs at the start of a preparation: the exporters read the entries after it. Left in place, they
        made the output depend on earlier builds. A database table `load` used twice is entered as `load`
        and `load_1`, and the next preparation found that `load_1` ahead of a variable of the same name. An
        entry that is no longer the one the preparation made has been set by the caller since, and stays.
        """
        for registry, key, entry, replaced in reversed(self._generated):
            if registry.get(key) is not entry:
                continue
            if replaced is None:
                del registry[key]
            else:
                registry[key] = replaced
        self._generated.clear()

    def _apply_conditions(self, md_str: str, mdf: MarkDownFile) -> str:
        """Keep the branch of each `<!-- if ref -->` ... `<!-- endif -->` its reference's truth says
        (`paradoc.substitution.conditions`): `name.attr` a filter attribute, `name` a document variable."""
        from paradoc.substitution.conditions import (
            ConditionError,
            apply_conditions,
            has_conditions,
        )

        if not has_conditions(md_str):
            return md_str
        self._discover_filters_once()

        def evaluate(ref: str):
            if "." in ref:
                name, attr_name = ref.split(".", 1)
                if self._filter_registry.get(name) is None:
                    raise ConditionError(f"no filter registered as {name!r}")
                return self._filter_registry.call_attr(name, attr_name, {})
            if ref in self.variables:
                return self.variables[ref]
            raise ConditionError(f"{ref!r} is neither a filter attribute (name.attr) nor a document variable")

        return apply_conditions(md_str, evaluate, where=str(mdf.path), origins=self._new_origins(mdf))

    def _desugar_new_syntax(self, md_str: str, mdf: MarkDownFile) -> list[_Piece]:
        """Translate `${...}` substitutions to legacy `{{...}}` form.

        Probes db tables, db plots, in-memory tables, equations, and variables
        in that order. Scalar variables with a `:fmt` spec are substituted
        directly (with format applied). Returns the text in pieces. A
        substitution that resolves to nothing yet has no text, and
        `_desugar_late_references` tries it again.

        This is a Phase 1 bridge: Phase 2 replaces it with a filter-aware
        resolver that handles `name.attr(args)` natively.
        """
        scan = scan_substitutions(md_str)
        pieces: list[_Piece] = []
        last = 0
        # What is maths here stays maths: the next pass does not look at it again.
        found = [(b.start, b.end, b) for b in scan.braces] + [(*span, None) for span in scan.maths_names]
        for start, end, braces in sorted(found, key=lambda f: f[0]):
            pieces.append(_Piece(last, md_str[last:start]))
            if braces is None:
                pieces.append(_Piece(start, md_str[start:end], is_maths=True))
            else:
                text = None
                if braces.parsed is not None:
                    # Not an error yet: it is tried again.
                    text = self._desugar_one_substitution(braces.parsed, mdf, log=logger.debug)
                pieces.append(_Piece(start, text, braces))
            last = end
        pieces.append(_Piece(last, md_str[last:]))
        return pieces

    def _desugar_late_references(self, md_str: str, pieces: list[_Piece], mdf: MarkDownFile) -> str:
        """The text of `_desugar_new_syntax`'s pieces, with the unresolved substitutions tried once more.

        Only those: text that came out of a substitution is not searched for further ones. What names nothing
        now either is left as written, which fails the build at its end (_replace_marks), and so is what can't
        be read as a reference. ``md_str`` is the text the pieces are of.
        """
        out: list[str] = []
        length = 0
        inserted: list[tuple[int, int]] = []  # where the values are, see _find_references
        left = self._left[mdf.path] = []
        without_value = self._without_value[mdf.path] = []
        origins = Origins()
        for piece in pieces:
            text, braces = piece.text, piece.braces
            if braces is None:
                if piece.is_maths:
                    inserted.append((length, length + len(text)))
            else:
                raw = md_str[braces.start : braces.end]
                if text is None and braces.parsed is not None:
                    text, reason = self._try_again(braces, mdf)
                    if reason is not None and not braces.hidden:
                        left.append(_Left(raw, length, reason))
                elif text is None:
                    reason = broken_reason(raw, braces.error) if raw[2:-1].strip() else None
                    if not braces.hidden:
                        left.append(_Left(raw, length, reason, "correct it", braces))
                    inserted.append((length, length + len(raw)))
                if text is not None:
                    if braces.doubtful:
                        self._warn_doubtful(raw, braces, mdf)
                    if not isinstance(text, _ReferenceText):
                        inserted.append((length, length + len(text)))
            origins.add(length, piece.start, copied=braces is None)
            if text is None:
                text = raw
                if raw[2:-1].strip():
                    without_value.append(length)
            out.append(text)
            length += len(text)
        self._inserted_values[mdf.path] = inserted
        self._origins.setdefault(mdf.path, []).append(origins)
        return "".join(out)

    def _try_again(self, braces: Braces, mdf: MarkDownFile) -> tuple[str | None, str | None]:
        """The text of a substitution that had none, or None and why. No reason: it is no error of its own."""
        sub = braces.parsed
        reasons: list[str] = []

        def log(reason: str) -> None:
            logger.error(f"${{ {sub.reference} }} in {mdf.path}: {reason}")
            reasons.append(reason)

        text = self._desugar_one_substitution(sub, mdf, log=log)
        if text is not None or (braces.doubtful and not reasons):
            return text, None
        logger.warning(f"Unresolved substitution ${{ {sub.reference} }} in {mdf.path}")
        no_filter = sub.attr is not None and self._filter_registry.get(sub.name) is None
        if no_filter and self._filters_error:
            # A filters.py that did not load is one error, not one for each of its references.
            return None, None
        unknown = (
            f"no filter is named {sub.name!r}" if no_filter else "no table, plot, equation or variable has this name"
        )
        return None, reasons[0] if reasons else unknown

    def _warn_doubtful(self, raw: str, braces: Braces, mdf: MarkDownFile) -> None:
        body = raw[2:-1]
        logger.warning(
            f"{raw} in {self._source_name(mdf.path)}, line {self._source_line(mdf, braces.start)}, is replaced by its "
            f"value, but could be the start of a formula. Write ${{ {body.strip()} }}, with a space after the brace, "
            f"for the value, or ${{{{{body}}}}} for the formula."
        )

    def _desugar_one_substitution(self, sub, mdf: MarkDownFile, log: Callable) -> Optional[str]:
        from paradoc.substitution import SubstitutionError, apply_fmtspec

        # Filter-attribute call: ${ name.attr(args) }
        if sub.attr is not None:
            return self._resolve_filter_call(sub, mdf, log)

        name = sub.name

        if self.db_manager.get_table(name) is not None:
            anno = _kwargs_to_table_anno_str(sub.kwargs)
            return _ReferenceText(f"{{{{__{name}__}}}}{anno}")

        if self.db_manager.get_plot(name) is not None:
            anno = _kwargs_to_plot_anno_str(sub.kwargs)
            return _ReferenceText(f"{{{{__{name}__}}}}{anno}")

        if name in self.tables:
            return _ReferenceText(f"{{{{__{name}__}}}}")

        if name in self.equations:
            return _ReferenceText(f"{{{{__{name}__}}}}")

        if name in self.variables:
            value = self.variables[name]
            try:
                return apply_fmtspec(value, sub.fmtspec)
            except SubstitutionError as exc:
                log(str(exc))
                return None

        return None

    def _preprocess_figure_sources(self, md_text: str, mdf: MarkDownFile) -> str:
        """Replace `<!-- paradoc:figure ... -->` blocks with image references.

        Each block runs its registered filter, which writes a glb + PNG to
        the bundle and returns the metadata. We register a `ThreeDData` row
        and rewrite the block as `![title](png){#fig:KEY data-3d-key=KEY}`.
        """
        from paradoc.db.models import ThreeDData
        from paradoc.figure_sources.filters import get_filter_for
        from paradoc.figure_sources.filters.base import MarkdownChunk, RenderResult
        from paradoc.figure_sources.preprocessor import preprocess_markdown

        bundle_root = self.build_dir
        md_dir = mdf.build_file.parent

        def _render_block(spec) -> str:
            key = self._allocate_figure_source_key(spec.figure_source)
            try:
                filter_cls = get_filter_for(spec.figure_source)
                filter_inst = filter_cls(
                    bundle_root=bundle_root,
                    doc_root=self.doc_root,
                )
                raw = filter_inst.render(spec, key=key)
            except Exception as exc:
                logger.error(f"figure-source filter failed for key {key!r}: {exc}")
                return self._record_block_error("figure-source block", key, exc)

            # Filters return either a single entry, or a list of entries.
            # Entries are RenderResult (one figure) or MarkdownChunk (raw
            # text spliced as-is — used by per-case grouping filters to
            # interleave headings between figures). Normalise to a list.
            if isinstance(raw, (RenderResult, MarkdownChunk)):
                entries = [raw]
            else:
                entries = list(raw)
            if not entries:
                logger.warning(f"figure-source filter for key {key!r} returned no entries")
                return f"<!-- paradoc:figure {key} produced no results -->"

            markdown_parts: list[str] = []
            result_idx = 0
            for entry in entries:
                if isinstance(entry, MarkdownChunk):
                    # Splice raw text. Filter owns its own whitespace —
                    # the outer "\n\n".join still applies between entries,
                    # so a chunk that ends with "\n" sits one blank line
                    # before the next entry, which is what pandoc
                    # expects between block-level constructs.
                    markdown_parts.append(entry.text)
                    continue

                # RenderResult: register a ThreeDData row + emit an image
                # tag. Sub-key index advances only across RenderResults so
                # interleaved chunks don't bump it (a `<key>` / `<key>_2`
                # / `<key>_3` sequence stays gap-free).
                result = entry
                sub_key = key if result_idx == 0 else f"{key}_{result_idx + 1}"
                result_idx += 1
                with self.db_manager.registering("figure block"):
                    self.db_manager.add_three_d(
                        ThreeDData(
                            key=sub_key,
                            glb_path=result.glb_path,
                            format="glb",
                            camera_pos=result.camera_pos,
                            caption=result.caption,
                            sha256=result.glb_sha256,
                            size=result.glb_size,
                            source_type=result.source_type,
                            metadata=result.metadata,
                        )
                    )

                # Compute the relative path from the markdown file to
                # the PNG so pandoc resolves it correctly for both
                # Word/PDF and HTML.
                png_full = bundle_root / result.png_path
                try:
                    rel_png = os.path.relpath(png_full, md_dir)
                except ValueError:
                    rel_png = result.png_path
                # Forward slashes for portability (pandoc + S3).
                rel_png = rel_png.replace(os.sep, "/")
                fig_id = f"fig:{sub_key}"
                markdown_parts.append(f"![{result.caption}]({rel_png})" f"{{#{fig_id} data-3d-key={sub_key}}}")

            return "\n\n".join(markdown_parts)

        def _on_error(exc: Exception, body: str) -> str:
            name = body.splitlines()[0] if body else "<empty>"
            logger.error(f"figure-source block {name!r} could not be parsed: {exc}")
            return self._record_block_error("figure-source block", name, exc)

        return preprocess_markdown(
            md_text, render_block=_render_block, on_error=_on_error, origins=self._new_origins(mdf)
        )

    def _record_block_error(self, kind: str, name: str, exc) -> str:
        """Collect a failed block and return the visible placeholder markdown for it."""
        message = str(exc) or type(exc).__name__
        self._add_build_error(kind, name, message)
        return error_placeholder(kind, name, message)

    def _add_build_error(self, kind: str, name: str, message: str) -> None:
        """Collect an error of the current build, once however many passes find it."""
        self._add_build_errors([BlockError(kind, name, " ".join(message.split()))])

    def _add_build_errors(self, errors: Iterable[BlockError]) -> None:
        self.build_errors[:] = dict.fromkeys([*self.build_errors, *errors])

    def _add_web_error(self, name: str, exc) -> None:
        if duplicate := re.search(r"pandoc-crossref: Duplicate label: (\S+)", str(exc)):
            reason = self._describe_duplicate(duplicate[1])
        else:
            reason = f"{type(exc).__name__}: {exc}" if isinstance(exc, Exception) else str(exc)
            reason += "; the log has the details"
        self._add_build_error("web bundle", name, f"not written: {reason}")

    def _describe_duplicate(self, label: str) -> str:
        """What is wrong with a label that is there more than once, and where it is if every place is known."""
        places: list[str] = []
        count = in_output = 0
        for mdf in [*self.md_files_main, *self.md_files_app]:
            in_output += len(find_label(label, mdf.read_built_file()))
            if found := find_label(label, self._desugared_md_cache[mdf.path]):
                count += len(found)
                places.append(f"{self._source_name(mdf.path)}, {self._name_lines(mdf, found)}")
        # A stored table or plot brings its label only when it is put in, and that of a code block is not found.
        if count < 2 or count != in_output:
            how = "more than once"
        else:
            how = ("twice" if count == 2 else f"{count} times") + f", in {', and '.join(places)}"
        return f"the label {label} is given {how}; give one of them another name"

    def _add_missing_image(self, path: str, md_path: str | pathlib.Path) -> None:
        """Make a build error of an image of the markdown file ``md_path`` that an output does not show.

        ``path`` is a file's, not percent-encoded. One that names no file (``https:``, ``data:``, ``//host``) is
        not looked up, so it is not missing.
        """
        if not path or re.match(r"[a-z][a-z0-9+.-]+:|//", path, re.IGNORECASE):  # `C:` is a drive
            return
        if any(e.kind == "reference" and e.name in path for e in self.build_errors):
            return
        path = posixpath.normpath(path)  # the outputs differ in whether they keep a leading "./"
        where = self._source_name(md_path)
        if path == NO_3D_IMAGE:
            problem = f"a filter returned a ThreeDView without a picture, shown in {where}; set its image_path"
        else:
            problem = (
                f"shown in {where}, but not found; put the file there, relative to this markdown file, or correct "
                "the path"
            )
        self._add_build_error("image", path, problem)

    def _mark_img_tags(self, texts: list[str]) -> list[str]:
        """The built texts with a mark on each ``<img>`` tag that the exports make an image of, and a build error
        of each that has no picture."""
        self._html_only_pictures.clear()
        built = []
        for mdf, text, tags in zip([*self.md_files_main, *self.md_files_app], texts, mark_tags(texts)):
            for tag in tags.without_src:
                self._add_build_error(
                    "image",
                    tag.text,
                    f"in {self._img_tag_place(mdf, text, tag)}: the tag has no src, so there is no picture to show; "
                    "give it one, or mark it as raw HTML with {=html} if only the HTML needs it",
                )
            for tag in tags.enclosed:
                problem = (
                    f"in {self._img_tag_place(mdf, text, tag)}: the picture is inside raw HTML that only the HTML "
                    "shows; put it outside of that"
                )
                self._html_only_pictures.append((tag.src, problem))
            built.append(tags.marked)
        return built

    def _img_tag_place(self, mdf: MarkDownFile, text: str, tag: ImgTag) -> str:
        """The source file of a tag in the built ``text``, and its line unless the build wrote or dropped some."""
        name, source = self._source_name(mdf.path), self._pre_desugar_md_cache[mdf.path]
        in_text, in_source = find_tags(text), find_tags(source)
        if len(in_text) != len(in_source):
            in_text, in_source = ([t for t in tags if t.text == tag.text] for tags in (in_text, in_source))
            if len(in_text) != len(in_source):
                return name
        pos = in_source[[t.pos for t in in_text].index(tag.pos)].pos
        return f"{name}, line {source.count(chr(10), 0, pos) + 1}"

    def _add_html_only_pictures(self, remote: bool = True) -> None:
        """Make a build error of each picture that only the HTML shows, for an output that lacks it. Without
        ``remote``, only of those that are files."""
        for src, problem in self._html_only_pictures:
            if remote or not re.match(r"[a-z][a-z0-9+.-]+:|//", src, re.IGNORECASE):
                self._add_build_error("image", src, problem)

    def _source_name(self, md_path: str | pathlib.Path) -> str:
        return pathlib.Path(md_path).relative_to(self.source_dir).as_posix()

    def _new_origins(self, mdf: MarkDownFile) -> Origins:
        """For the next step that rewrites the text of ``mdf``."""
        origins = Origins()
        self._origins.setdefault(mdf.path, []).append(origins)
        return origins

    def _source_line(self, mdf: MarkDownFile, pos: int) -> int:
        """The line of the source file that ``pos`` of the text rewritten so far comes from."""
        return self._pre_desugar_md_cache[mdf.path].count("\n", 0, self._source_position(mdf, pos)) + 1

    def _source_lines(self, mdf: MarkDownFile, positions: Iterable[int]) -> Dict[int, int]:
        """:meth:`_source_line` of many positions, in one pass over the file."""
        ends = [m.start() for m in re.finditer("\n", self._pre_desugar_md_cache[mdf.path])]
        return {pos: bisect_left(ends, self._source_position(mdf, pos)) + 1 for pos in positions}

    def _source_position(self, mdf: MarkDownFile, pos: int) -> int:
        for origins in reversed(self._origins.get(mdf.path, [])):
            pos = origins.source(pos)
        return pos

    def _name_lines(self, mdf: MarkDownFile, positions: Iterable[int]) -> str:
        lines = sorted({self._source_line(mdf, pos) for pos in positions})
        return f"line {lines[0]}" if len(lines) == 1 else f"lines {', '.join(map(str, lines))}"

    def _replace_marks(self, md_str: str, marked: list[_Left], mdf: MarkDownFile) -> str:
        """``md_str`` with what each mark stands for, and a build error of each reference the reader still sees."""
        in_text, in_maths = find_marks(md_str)
        lost: Dict[str, list[_Left]] = {}
        for number in sorted(in_text | in_maths):
            left = marked[number]
            # `{{x}}` in maths is LaTeX. A `${...}` that starts maths is not marked.
            if left.reason is not None and (number in in_text or left.raw.startswith("$")):
                lost.setdefault(left.raw, []).append(left)
        for raw, places in lost.items():
            where = self._name_lines(mdf, (left.pos for left in places))
            self._add_build_error(
                "reference",
                raw,
                f"left as written in {self._source_name(mdf.path)}, {where}: {places[0].reason}; "
                f"{places[0].fix}, or put it in backticks if it is no reference",
            )

        def written(m: re.Match) -> str:
            before, number = m.group(1), int(m.group(2))
            left = marked[number]
            if left.raw.startswith("{{"):
                return before + left.raw[2:-2]
            if left.braces is None or left.braces.fixed_width or number not in in_text:
                return before + left.raw
            if left.braces.after_dollar:
                return as_text(before + left.raw, md_str, m.end())
            return before + as_text(left.raw, md_str, m.end())

        return re.sub(rf"(\$?){MARK_RE.pattern}", written, md_str)

    def _allocate_figure_source_key(self, source_type: str) -> str:
        """Assign a unique key per (source_type, occurrence) within a build."""
        idx = self._fig_source_key_counter.get(source_type, 0) + 1
        self._fig_source_key_counter[source_type] = idx
        return f"{source_type}_{idx}"

    def _write_bundle_artifacts(self, *, doc_id: str) -> None:
        """Write `manifest.json`, `presets.json`, and `paradoc.sqlite` into the bundle.

        Together with the figure-source assets already written under
        `assets/3d/`, this leaves `<build_dir>/` as a portable, S3-uploadable
        directory tree that the future REST DocStore can serve as-is.

        Also populates `<build_dir>/static/` with the REST-servable
        JSON form (manifest, sections, plots, tables, images). Without
        this, `paradoc-serve`'s `LocalDocStore._read_static` 404s every
        section request because it reads from `<bundle>/static/` —
        the same layout `S3DocStore` expects in object storage.

        The document must be prepared: this exports it as `compile()` prepared it.
        A part that cannot be written is a build error.
        """
        from paradoc.camera.presets import export_presets_json, load_camera_presets
        from paradoc.docstore import write_manifest

        bundle_root = self.build_dir
        bundle_root.mkdir(parents=True, exist_ok=True)

        try:
            # source_dir is the project repo's source root — git provenance
            # extracted from there reflects the project that produced the
            # doc, not paradoc itself.
            write_manifest(bundle_root, doc_id=doc_id, repo_root=self.source_dir)
        except Exception as exc:
            logger.error(f"failed to write manifest.json: {exc}")
            self._add_web_error("manifest.json", exc)

        try:
            paradoc_toml = self.source_dir / "paradoc.toml"
            presets = load_camera_presets(paradoc_toml if paradoc_toml.exists() else None)
            export_presets_json(presets, bundle_root / "assets" / "presets.json")
        except Exception as exc:
            logger.error(f"failed to write presets.json: {exc}")
            self._add_web_error("assets/presets.json", exc)

        try:
            db_src = self.db_manager.db_path
            db_dst = bundle_root / "paradoc.sqlite"
            if db_src.exists():
                shutil.copy(db_src, db_dst)
        except Exception as exc:
            logger.error(f"failed to copy paradoc.sqlite into bundle: {exc}")
            self._add_web_error("paradoc.sqlite", exc)

        # REST-servable JSON layout. `include_frontend=False` because
        # the SPA shell is served by the host (paradoc-serve's
        # StaticFiles, nginx, ...), not from `<bundle>/static/`.
        try:
            ast_exporter = ASTExporter(self)
            ast_exporter.export_to_static_files(
                bundle_root / "static",
                include_frontend=False,
            )
        except Exception as exc:
            logger.error(f"failed to populate <bundle>/static/: {exc}")
            self._add_web_error("static", exc)

        # Drop the static export's binary mirror of ``assets/`` —
        # ``_export_three_d_assets_for_static`` copies every GLB +
        # poster + FEA artefact under ``<output>/assets/3d/`` because
        # standalone static bundles (no server) need them right there.
        # In the REST layout the binaries already live at
        # ``<bundle>/assets/3d/`` and the REST docstore resolves them
        # from there (``DbManager.glb_path`` is bundle-relative).
        # Keeping the mirror would 2x the S3 footprint and clutter
        # ``/api/docs/{id}/manifest/files`` with phantom duplicates.
        # The JSON manifests under ``static/`` (sections / plots /
        # tables / images / manifest.json) are kept — those ARE what
        # the REST server reads.
        try:
            static_assets = bundle_root / "static" / "assets"
            if static_assets.exists():
                shutil.rmtree(static_assets)
        except Exception as exc:
            logger.warning(f"failed to scrub <bundle>/static/assets/: {exc}")

    def _discover_filters(self) -> None:
        """Register the filters of `[filters] modules`, or else of the filters.py in the doc root and of the one
        beside the markdown, which wins where both have a filter of one name."""
        from paradoc.filters import FilterRegistry, discover_filters
        from paradoc.tasks.config import load_filter_modules, tomllib

        separate = self.source_dir.resolve() != self.doc_root.resolve()
        self._filters_from = "[filters] modules"
        try:
            modules = load_filter_modules(self.doc_root / "paradoc.toml")
        except tomllib.TOMLDecodeError:
            if separate:
                raise
            modules = []  # the web bundle reads the same file for its camera presets, and reports it
        if modules:
            discover_filters(doc_root=self.doc_root, registry=self._filter_registry, explicit_modules=modules)
            return
        self._filters_from = "filters.py"
        folders = [self.doc_root]
        if separate:
            folders.append(self.source_dir)
        found = {}
        for folder in folders:
            registry = FilterRegistry()
            discover_filters(doc_root=folder, registry=registry)
            found.update({name: registry.get(name) for name in registry.known_names()})
        for instance in found.values():
            self._filter_registry.register(instance)

    def _discover_filters_once(self) -> None:
        if self._filters_discovered:
            return
        try:
            self._discover_filters()
        except Exception as exc:  # the build goes on, and fails at its end
            logger.error(f"filter discovery failed: {exc}")
            self._filters_error = f"{type(exc).__name__}: {exc}"
        if self.runner is not None:
            try:
                from paradoc.tasks import bind_filter_handles

                bind_filter_handles(self._filter_registry, self.runner)
            except Exception as exc:
                # A bad TaskHandle reference is a build error, not a
                # warning — surface it after the existing discovery
                # error path so users see the right cause.
                logger.error(f"task-handle binding failed: {exc}")
                raise
        self._filters_discovered = True

    def _resolve_filter_call(self, sub, mdf: MarkDownFile, log: Callable) -> Optional[str]:
        """Run a `${ name.attr(args) }` reference through the filter registry."""
        instance = self._filter_registry.get(sub.name)
        if instance is None:
            return None  # unresolved → linter

        try:
            result = self._filter_registry.call_attr(sub.name, sub.attr, sub.kwargs)
        except (KeyError, TypeError) as exc:
            log(str(exc))
            return None

        return self._render_view(result, sub, mdf, log)

    def _render_view(self, result, sub, mdf: MarkDownFile, log: Callable) -> Optional[str]:
        """Translate a filter `@attr` return value into markdown.

        TableView / FigureView / ThreeDView desugar to legacy markdown forms;
        scalars are formatted with the substitution's fmtspec.
        """
        from paradoc.filters import FigureView, ScalarValue, TableView, ThreeDView
        from paradoc.substitution import SubstitutionError, apply_fmtspec

        if isinstance(result, TableView):
            anno = _kwargs_to_table_anno_str(result.display_kwargs)
            return _ReferenceText(f"{{{{__{result.table_key}__}}}}{anno}")

        if isinstance(result, FigureView):
            if result.plot_key is not None:
                anno = _kwargs_to_plot_anno_str(result.display_kwargs)
                return _ReferenceText(f"{{{{__{result.plot_key}__}}}}{anno}")
            if result.image_path is not None:
                fig_id = result.figure_id or f"fig:{sub.name}_{sub.attr}"
                cap = result.caption
                return f"![{cap}]({_md_image_path(result.image_path)}){{#{fig_id}}}"
            log("its FigureView has neither plot_key nor image_path")
            return None

        if isinstance(result, ThreeDView):
            # Phase 4 wires the 3D pipeline; for Phase 2 we emit a static-figure
            # markdown line with a `data-3d-key` attribute that the frontend
            # will pick up once Phase 6 lands.
            fig_id = result.figure_id or f"fig:{sub.name}_{sub.attr}"
            cap = result.caption
            img_path = _md_image_path(result.image_path) if result.image_path else NO_3D_IMAGE
            return f"![{cap}]({img_path}){{#{fig_id} data-3d-key={result.glb_key}}}"

        if isinstance(result, ScalarValue):
            try:
                return apply_fmtspec(result.value, sub.fmtspec)
            except SubstitutionError as exc:
                log(str(exc))
                return None

        # Plain scalar return
        try:
            return apply_fmtspec(result, sub.fmtspec)
        except SubstitutionError as exc:
            log(str(exc))
            return None

    def _warn_legacy_syntax(self, raw_match: str, full_md: str, mdf: MarkDownFile) -> None:
        """Emit a deprecation warning for legacy `{{__key__}}` references.

        We only warn once per unique legacy match per file, to keep the build
        log readable on docs with hundreds of references.
        """
        if not hasattr(self, "_warned_legacy"):
            self._warned_legacy = set()
        warn_key = (mdf.path, raw_match)
        if warn_key in self._warned_legacy:
            return
        self._warned_legacy.add(warn_key)

        # Determine if there's a trailing annotation so we can suggest a precise replacement
        idx = full_md.find(raw_match)
        suggestion = raw_match
        if idx >= 0:
            after = full_md[idx + len(raw_match) :]
            if after.startswith("{tbl:") or after.startswith("{plt:"):
                close = _find_matching_brace(after, 0)
                if close != -1:
                    suggestion = raw_match + after[: close + 1]

        from paradoc.substitution.migrator import migrate_text

        new_form, _, _ = migrate_text(suggestion)
        logger.warning(
            f"Deprecated legacy substitution {suggestion!r} in {mdf.path}; "
            f"replace with {new_form!r}. Run `paradoc-migrate-syntax` to "
            f"rewrite all legacy syntax in this doc tree."
        )

    def _uniqueness_check(self, name):
        error_msg = 'Table name "{name}" must be unique. This name is already used by {cont_type}="{container}"'

        tbl = self.tables.get(name, None)
        if tbl is not None:
            raise ValueError(error_msg.format(name=name, cont_type="Table", container=tbl))
        eq = self.equations.get(name, None)
        if eq is not None:
            raise ValueError(error_msg.format(name=name, cont_type="Equation", container=eq))
        v = self.variables.get(name, None)
        if v is not None:
            raise ValueError(error_msg.format(name=name, cont_type="Variable", container=v))

    @property
    def main_dir(self):
        return self.source_dir / self._main_prefix

    @property
    def app_dir(self):
        return self.source_dir / self._app_prefix

    @property
    def build_dir(self):
        return self.work_dir / "_build"

    @property
    def dist_dir(self):
        return self.work_dir / "_dist"

    @property
    def output_dir(self):
        return self._output_dir
