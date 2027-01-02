import contextlib
import html
import os
import pathlib
import re
import shutil
import urllib.parse

import pypandoc

from paradoc import OneDoc
from paradoc.citation import FILTER_PATH as SHELF_CITATION_FILTER
from paradoc.io.images import FILE_COMMENT, ImageFinder, join_files_with_own_names
from paradoc.io.img_tags import img_tag_filters
from paradoc.numbering import crossref_args, crossref_filters
from paradoc.utils import ImageNames, copy_figures_to_dist, path_inside

#: A heading's trailing pandoc attributes (`{#sec:label .class}`), which its rendered text does not show.
_HEADING_ATTRS_RE = re.compile(r"\s*\{[^{}]*\}\s*$")

#: What `_place_images` reads in the body: where the next markdown file starts, other comments (skipped),
#: a footnote's reference and its text (pandoc moves the text to the end), and images.
_IMAGE_SCAN_RE = re.compile(
    FILE_COMMENT.replace(" ", r"\ ")
    + r"""
      | <!--.*?-->
      | \sid="fnref(?P<ref>\d+)"
      | <li\ id="fn(?P<note>\d+)"
      | (?P<head><(?:img|embed|video|audio)\b(?:[^>"']|"[^"]*"|'[^']*')*?\ssrc=)(?P<q>["'])(?P<src>.*?)(?P=q)""",
    re.S | re.X,
)


def appendix_start_text(one: OneDoc) -> str:
    """The text of the first appendix's top heading, as the web reader shows it: from the markdown after
    substitution (a heading with a `${ ... }` in it reads as its value), without its pandoc attributes.

    The web reader's navbar letters the appendices from the heading whose text this is; empty when the
    document has no appendix or its first file has no top heading."""
    if not one.md_files_app:
        return ""
    mdf = one.md_files_app[0]
    try:
        text = mdf.read_built_file()
    except FileNotFoundError:
        text = mdf.read_original_file()
    for line in text.splitlines():
        if line.startswith("# "):
            return _HEADING_ATTRS_RE.sub("", line[2:]).strip()
    return ""


@contextlib.contextmanager
def _shelf_citation_env(one: OneDoc):
    """Set the env vars the shelf-citation pandoc filter consumes.

    pypandoc inherits the parent env when it spawns pandoc, which in
    turn inherits when it spawns the `--filter` subprocess. We restore
    the original env on exit so a long-running process (test runner,
    notebook) doesn't accumulate stale state.
    """
    keys = ("PARADOC_BIBLIOGRAPHY", "PARADOC_SHELF_BASE_URL")
    prior = {k: os.environ.get(k) for k in keys}
    if one.bibliography_file is not None:
        os.environ["PARADOC_BIBLIOGRAPHY"] = str(one.bibliography_file)
    else:
        os.environ.pop("PARADOC_BIBLIOGRAPHY", None)
    if one.shelf_base_url:
        os.environ["PARADOC_SHELF_BASE_URL"] = one.shelf_base_url
    else:
        os.environ.pop("PARADOC_SHELF_BASE_URL", None)
    try:
        yield
    finally:
        for k, v in prior.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


THIS_DIR = pathlib.Path(__file__).parent


class HTMLExporter:
    def __init__(self, one_doc: OneDoc):
        self.one_doc = one_doc

    def render_body(self, extra_pandoc_args: tuple[str, ...] = (), dest_dir: pathlib.Path | None = None) -> str:
        """The document body as HTML: every markdown file (appendices after ``\\appendix``)
        through pandoc with cross-references resolved. ``extra_pandoc_args`` are appended to
        pandoc's arguments (the PDF export passes pandoc's MathML option). The images it shows are
        copied to ``dest_dir`` (default: the dist directory), which their paths are relative to."""
        one = self.one_doc

        combined_str, text_format = join_files_with_own_names(one)

        extra_args = [
            "-M2GB",
            "+RTS",
            "-K64m",
            "-RTS",
            f"--metadata-file={one.metadata_file}",
            *crossref_args(one.chapter_numbering),
            *extra_pandoc_args,
        ]
        # Shelf citation filter is appended after pandoc-crossref so
        # cross-references are already resolved by the time we walk
        # Cite nodes. The filter no-ops when its env vars are unset.
        filters = [
            *img_tag_filters(combined_str),
            *crossref_filters(one.chapter_numbering),
            str(SHELF_CITATION_FILTER),
        ]
        with _shelf_citation_env(one):
            html_str = pypandoc.convert_text(
                combined_str,
                one.FORMATS.HTML,
                format=text_format,
                extra_args=extra_args,
                filters=filters,
            )
        return self._place_images(html_str, pathlib.Path(dest_dir or one.dist_dir))

    def _place_images(self, body: str, dest_dir: pathlib.Path) -> str:
        """Copy every local image of ``body`` to ``dest_dir``, looked up beside the markdown file it comes
        from, and rewrite the reference only where :class:`ImageNames` gives the image another name."""
        finder = ImageFinder(self.one_doc)
        names = ImageNames(dest_dir)
        notes: dict[str, int] = {}
        current = 0

        def replace(m: re.Match) -> str:
            nonlocal current
            if m["file"]:
                current = int(m["file"])
                return ""
            if m["ref"]:
                notes[m["ref"]] = current
            elif m["note"]:
                current = notes.get(m["note"], current)
            if not m["src"]:
                return m[0]
            src = html.unescape(m["src"])
            path = urllib.parse.unquote(re.split("[?#]", src)[0])
            if re.match(r"[a-z][a-z0-9+.-]+:|//", src, re.IGNORECASE) or not path:
                return m[0]
            if re.match(r"[a-z]:|/", path, re.IGNORECASE):  # a file's absolute path, or a path on the web server
                file = pathlib.Path(path)
                file = file if file.is_absolute() and file.is_file() else None
            else:
                file = finder.find(current, path)
            if file is None:
                return m[0]
            name = names.name(path, file)
            dest = path_inside(dest_dir, name)
            if file.resolve() != dest.resolve():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(file, dest)
            return m[0] if name == path else f"{m['head']}{m['q']}{urllib.parse.quote(name)}{m['q']}"

        return _IMAGE_SCAN_RE.sub(replace, body)

    def _build_styled_html(self, include_navbar: bool = True, dest_dir: pathlib.Path | None = None) -> str:
        one = self.one_doc
        html_str = self.render_body(dest_dir=dest_dir)

        js_script = ""
        if include_navbar:
            js_script = "<script>\n" + open(THIS_DIR / "js/navbar.js", "r").read() + "\n</script>"

        app_head_text = html.escape(appendix_start_text(one), quote=True)

        styled_html = f"""<html>
        <head>
        <meta charset=\"utf-8\">
        <meta name=\"data-appendix-start\" content=\"{app_head_text}\">
        <link rel=\"stylesheet\" type=\"text/css\" href=\"style.css\">
        <script type=\"text/javascript\" async
            src=\"https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/es5/tex-mml-chtml.js\">
        </script>
        {js_script}
        </head>
        <body>
        <div class=\"content\">
        {html_str}
        </div>
        </body>
        </html>"""
        return styled_html

    def export(self, dest_file, include_navbar=True):
        one = self.one_doc

        # Ensure figures are copied
        copy_figures_to_dist(one, dest_file.parent)

        styled_html = self._build_styled_html(include_navbar=include_navbar, dest_dir=dest_file.parent)

        with open(dest_file, "w", encoding="utf-8") as f:
            f.write(styled_html)

        style_css_file = one.build_dir / "style.css"
        if not style_css_file.exists() and one.use_default_html_style:
            from paradoc.common import MY_DEFAULT_HTML_CSS

            style_css_file = MY_DEFAULT_HTML_CSS
        if style_css_file.exists() and not one._left_out(dest_file.parent, "style.css"):
            shutil.copy(style_css_file, dest_file.parent / "style.css")

        print(f'Successfully exported HTML to "{dest_file}"')
