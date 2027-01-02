"""Which file an image of the document shows.

The exports join the markdown files into one document, in which a relative path no longer tells whose it is:
two files can use one path for two images. A comment before each file keeps track of that through pandoc, which
alone decides what is an image, and each is looked up beside the markdown file it stands in.
"""

from __future__ import annotations

import json
import pathlib
import re
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable, Iterable

import pypandoc

from paradoc.io.ast.exporter import ASTExporter
from paradoc.io.file_names import join_with_own_names, read_markdown
from paradoc.io.img_tags import img_tag_filters
from paradoc.numbering import label_chapters, number_headings

if TYPE_CHECKING:
    from paradoc import OneDoc
    from paradoc.common import MarkDownFile

#: The comment before each markdown file but the first, with the file's index.
FILE_COMMENT = r"<!-- paradoc-file:(?P<file>\d+) -->\n?"

_FILE_COMMENT_RE = re.compile(FILE_COMMENT)
#: A URL. One letter before the colon is a Windows drive.
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]+:", re.IGNORECASE)


def join_files(one: OneDoc) -> str:
    """The built markdown of all files as one text, a comment before each file but the first (a title
    block must stay first) and ``\\appendix`` before the appendices.

    This is the plain text only. It does not tell apart the footnotes, link definitions and numbered examples that
    several files give one name: pandoc then takes one file's definition for all of them. For a document to print
    use :func:`join_files_with_own_names`."""
    return _join(one, _built_texts(one))


def join_files_with_own_names(one: OneDoc) -> tuple[str, str]:
    """The files joined as by :func:`join_files`, but each with its own definitions of the names that several define;
    and the format pandoc reads it as (see :func:`~paradoc.io.file_names.join_with_own_names`)."""
    return join_with_own_names(_built_texts(one), lambda texts: _join(one, texts))


def _built_texts(one: OneDoc) -> list[str]:
    return [md.read_built_file() for md in [*one.md_files_main, *one.md_files_app]]


def _join(one: OneDoc, texts: list[str]) -> str:
    texts = [f"<!-- paradoc-file:{i} -->\n\n{text}" if i else text for i, text in enumerate(texts)]
    n_main = len(one.md_files_main)
    return "\n\n".join(texts[:n_main]) + "\n\n\\appendix\n\n" + "\n\n".join(texts[n_main:])


class ImageFinder:
    """Finds the file of an image by its path and the index of the markdown file it stands in."""

    def __init__(self, one: OneDoc) -> None:
        self._one = one
        self._files = [*one.md_files_main, *one.md_files_app]
        self._resolver = ASTExporter(one)

    def find(self, index: int, *paths: str) -> pathlib.Path | None:
        """The file that the first of ``paths`` to exist names, or None: a build error, with a warning."""
        md = self._files[index]
        origin = {"build_dir": str(md.build_file.parent), "source_dir": str(md.path.parent)}
        file = self._resolver._resolve_image(origin, paths)
        if file is None:
            self._one._add_missing_image(paths[-1], md.path)
        return file


def read_document(
    one: OneDoc,
    prepare_image: Callable[[pathlib.Path], pathlib.Path] = lambda file: file,
    heading_numbers: bool = False,
) -> str:
    """The document as pandoc's JSON, every local image an absolute path to what ``prepare_image`` makes of its
    file.

    Its chapters are labelled (and with ``heading_numbers`` its headings numbered) as by the first of
    :func:`~paradoc.numbering.crossref_filters`, so only pandoc-crossref has to follow, without a process for the
    other.
    """
    text, text_format = join_files_with_own_names(one)
    filters = img_tag_filters(text)
    if text_format == "json":
        ast = json.loads(_filter_json(text, filters) if filters else text)
    else:
        ast = json.loads(read_markdown(text, *(f"--lua-filter={path}" for path in filters)))
    one._add_html_only_pictures()
    finder = ImageFinder(one)
    current = 0

    def is_file_comment(node: dict) -> bool:
        """Whether the raw ``node`` is only the comment before a file, which is then the current one."""
        nonlocal current
        kind, text = node["c"]
        found = _FILE_COMMENT_RE.findall(text) if kind == "html" else None
        if not found:
            return False
        current = int(found[-1])
        node["c"][1] = _FILE_COMMENT_RE.sub("", text)
        return not node["c"][1].strip()

    def walk(items: Iterable[Any]) -> None:
        comments = []
        for item in items:
            if isinstance(item, dict):
                kind, content = item.get("t"), item.get("c")
                if kind in ("RawBlock", "RawInline"):
                    if is_file_comment(item):
                        comments.append(item)
                elif isinstance(content, (list, dict)):
                    walk(content if isinstance(content, list) else content.values())
                    if kind == "Image":
                        place(content[2])
            elif isinstance(item, list):
                walk(item)
        for comment in comments:
            items.remove(comment)

    def place(target: list[str]) -> None:
        # Percent-encoded, as pandoc does it for a space. A name may hold a "?" or "#" too.
        src = target[0]
        paths = [urllib.parse.unquote(path) for path in (src, re.split("[?#]", src)[0]) if path]
        file = finder.find(current, *paths) if paths and not _URL_RE.match(src) else None
        if file is not None:
            target[0] = urllib.parse.quote(prepare_image(file.resolve()).as_posix(), safe="/:")

    walk(ast["meta"].values())
    walk(ast["blocks"])
    if one.chapter_numbering or heading_numbers:
        label_chapters(ast)
    if heading_numbers:
        number_headings(ast)
    return json.dumps(ast, ensure_ascii=False)


def _filter_json(ast: str, filters: list[str]) -> str:
    return pypandoc.convert_text(
        ast, "json", format="json", extra_args=["+RTS", "-K64m", "-RTS"], filters=filters, verify_format=False
    )


def pandoc_log(md: MarkDownFile) -> pathlib.Path:
    """Where pandoc logs the conversion of ``md`` to its own DOCX (``--log``)."""
    return md.new_file.with_suffix(".pandoc.json")


def report_images_not_fetched(one: OneDoc) -> None:
    """Make a build error of each image that pandoc did not find while it converted the files one by one: it
    writes the caption instead, and succeeds. Also of the pictures in raw HTML, which it leaves out. Deletes the
    logs."""
    one._add_html_only_pictures()
    for md in [*one.md_files_main, *one.md_files_app]:
        log = pandoc_log(md)
        for entry in json.loads(log.read_text(encoding="utf-8")):
            if entry["type"] == "CouldNotFetchResource":
                whole, path = (urllib.parse.unquote(p) for p in (entry["path"], re.split("[?#]", entry["path"])[0]))
                # Pandoc takes a "?" for a part of the file's name: with the file there, that is what is wrong.
                one._add_missing_image(whole if (md.build_file.parent / path).is_file() else path, md.path)
        log.unlink()
