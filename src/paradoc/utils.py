from __future__ import annotations

import filecmp
import hashlib
import os
import pathlib
import posixpath
import re
import shutil
import stat
from typing import TYPE_CHECKING

import pypandoc

from paradoc.config import logger

from .common import MarkDownFile, Table
from .equations import Equation
from .numbering import CROSSREF_FILTERS

if TYPE_CHECKING:
    from paradoc import OneDoc


def leads_outside(folder: pathlib.Path, path: str | pathlib.Path) -> bool:
    """Whether what is written to ``path`` in ``folder`` lands outside it: by ``..``, as an absolute path, or
    through a link."""
    root = os.path.join(folder, "")
    target = os.path.join(root, path)
    if target.startswith(root) and not _may_turn_off(root, target[len(root) :].replace("/", os.sep).split(os.sep)):
        return False  # without resolving both, which takes much longer
    return not pathlib.Path(target).resolve().is_relative_to(pathlib.Path(folder).resolve())


def _may_turn_off(step: str, parts: list[str]) -> bool:
    """Whether one of ``parts``, each in the one before and the first in ``step``, is a link or a ``..``."""
    for part in parts:
        if part in ("", "."):
            continue
        if not part.rstrip(". "):  # Windows leaves out spaces and dots at the end of a name
            return True
        step = os.path.join(step, part)
        try:
            found = os.lstat(step)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0):  # the latter: a Windows junction
            return True
    return False


def path_inside(folder: pathlib.Path, path: str | pathlib.Path) -> pathlib.Path:
    """``path`` in ``folder``, to write to. An error if that leads out of the folder."""
    if leads_outside(folder, path):
        raise OSError(f'"{path}" leads out of the output folder "{folder}", by its path or a link: nothing is written')
    return pathlib.Path(folder) / path


class ImageNames:
    """The names a document's images are published under, all in one folder.

    An image keeps the path the markdown gives it. Markdown files in different folders can use one path
    for different files, though: the first keeps it, and another content gets ``_images/<hash>-<name>``.
    So does a path that leaves the folder (``../``, absolute, or a link in ``folder``, where the images are
    written to).
    """

    def __init__(self, folder: pathlib.Path | None = None) -> None:
        self._folder = folder
        self._content: dict[str, str] = {}

    def leaves(self, path: str) -> bool:
        """Whether an image can't keep ``path``. Any ``..`` counts: one that comes back names the folder itself."""
        parts = path.replace("\\", "/").split("/")
        if ".." in parts or not parts[0] or pathlib.PurePath(path).drive:
            return True
        return self._folder is not None and leads_outside(self._folder, path)

    def name(self, path: str, file: pathlib.Path) -> str:
        """The name to publish ``file`` under, which the markdown calls ``path``."""
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        key = os.path.normcase(posixpath.normpath(path))
        if not self.leaves(path) and self._content.setdefault(key, digest) == digest:
            return path
        return f"_images/{digest[:8]}-{file.name}"


def copy_figures_to_dist(one: OneDoc, dest_dir: pathlib.Path):
    """Copy each rendered figure into `dest_dir`, under its own path or, if that leaves the folder, the name
    that `ImageNames` gives it.

    A figure can come from one of two places:

    * source-side: an `.md`-adjacent image the author committed with the
      doc (sits next to the markdown in `source_dir`).
    * build-side: a DB-backed plot that `_get_plot_markdown_from_db`
      rendered into `build_dir/<md_rel>/images/<key>.png`.

    Probe source first (cheap and the historical default), then fall
    back to the matching build-dir path. One that neither has is skipped:
    the exporter may find it elsewhere, or the document may not show it (a
    dropped condition). It reports what its output lacks.
    """
    source_dir = pathlib.Path(one.source_dir)
    build_dir = pathlib.Path(one.build_dir)
    names = ImageNames(dest_dir)
    for fig in one.figures.values():
        md_path = fig.md_instance.path
        candidates = [md_path.parent / fig.file_path]
        try:
            md_rel = md_path.relative_to(source_dir).parent
            candidates.append(build_dir / md_rel / fig.file_path)
        except ValueError:
            pass

        source_path = next((p for p in candidates if p.exists()), None)
        if source_path is None:
            continue

        leaves = names.leaves(fig.file_path)
        new_fig_path = path_inside(dest_dir, names.name(fig.file_path, source_path) if leaves else fig.file_path)
        if not new_fig_path.parent.exists():
            new_fig_path.parent.mkdir(parents=True)
        if new_fig_path.is_file() and filecmp.cmp(source_path, new_fig_path, shallow=False):
            continue  # the build put it there already, or an earlier one did
        shutil.copy(source_path, new_fig_path)


def func_to_eq(func):
    """
    Converts a function with doc strings containing :eq: and :param: keywords.

    :param func:
    :return:
    """
    params_re = re.compile(r":param (?P<var>.*?):(?P<res>.*?)$", re.MULTILINE | re.DOTALL | re.IGNORECASE)
    equation_re = re.compile(r":eq:(.*?):\/eq:", re.MULTILINE | re.DOTALL | re.IGNORECASE)

    params = {x.groupdict()["var"].strip(): x.groupdict()["res"].strip() for x in params_re.finditer(func.__doc__)}
    equation = [x.group(1).strip() for x in equation_re.finditer(func.__doc__)]
    return equation, params


def convert_markdown(
    source,
    dest,
    dest_format="docx",
    metadata_file=None,
    pdf_engine="xelatex",
    style_doc=None,
):
    """

    :param source:
    :param dest:
    :param dest_format:
    :param metadata_file:
    :param pdf_engine:
    :return:
    """
    from .io.word.utils import convert_markdown_dir_to_docx

    source = pathlib.Path(source)
    dest = pathlib.Path(dest).with_suffix(f".{dest_format}")
    extra_args = ["-M2GB", "+RTS", "-K64m", "-RTS"]
    if metadata_file is not None:
        extra_args += [f"--metadata-file={metadata_file}"]
    if dest_format == "pdf":
        extra_args += [f"--pdf-engine={pdf_engine}"]
    if style_doc is not None:
        extra_args += [f"--reference-doc={style_doc}"]

    extra_args += [f"--resource-path={source.parent}"]
    logger.info(f"Converting {source}")
    if source.is_dir():
        convert_markdown_dir_to_docx(source, dest, dest_format, extra_args, style_doc=style_doc)
    else:
        output = pypandoc.convert_file(
            str(source),
            dest_format,
            format="markdown",
            outputfile=str(dest),
            extra_args=extra_args,
            filters=[*CROSSREF_FILTERS],
            sandbox=False,
        )
        logger.info(output)


def get_list_of_files(dir_path, file_ext=None, strict=False, skip=None):
    """
    Get a list of file and sub directories for a given directory

    :param dir_path: Parent directory in which the recursive search for files will take place
    :param file_ext: File extension
    :param strict: If True the function raiser errors when no files are found.
    :param skip: Called with the path of each file and folder; those it returns True for are left out
    :return: list of all found files
    """
    all_files = []
    list_of_file = sorted(os.listdir(dir_path), key=str.lower)

    # Iterate over all the entries
    for entry in list_of_file:
        # Create full path
        full_path = os.path.join(dir_path, entry).replace(os.sep, "/")
        if skip is not None and skip(full_path):
            continue
        # If entry is a directory then get the list of files in this directory
        if os.path.isdir(full_path):
            all_files += get_list_of_files(full_path, file_ext, strict, skip)
        else:
            all_files.append(full_path)

    if file_ext is not None:
        all_files = [f for f in all_files if f.endswith(file_ext)]

    if len(all_files) == 0:
        msg = f'Files with "{file_ext}"-extension is not found in "{dir_path}" or any sub-folder.'
        if strict:
            raise FileNotFoundError(msg)
        else:
            logger.info(msg)

    return all_files


def basic_equation_compiler(f, print_latex=False, print_formula=False):
    from inspect import getsourcelines

    import pytexit

    lines = getsourcelines(f)
    eq_latex = ""
    matches = ("def", "return", '"')
    dots = 0
    for line in lines[0]:
        if any(x in line for x in matches):
            dots += line.count('"')
            dots += line.count("'")
            continue
        if dots >= 6 or dots == 0:
            eq_latex += pytexit.py2tex(line, print_latex=print_latex, print_formula=print_formula) + "\n"

    return eq_latex


def variable_sub(md_doc_str, variable_dict, md_file: MarkDownFile):
    key_re = re.compile("{{(.*)}}")
    for m in key_re.finditer(md_doc_str):
        res = m.group(1)
        key = res.split("|")[0] if "|" in res else res
        list_of_flags = res.split("|")[1:] if "|" in res else None
        key_clean = key[2:-2]
        variable = variable_dict.get(key_clean, None)
        if variable is None:
            continue
        value_result_str = convert_variable(variable, list_of_flags)
        md_doc_str = md_doc_str.replace(m.group(0), value_result_str)

    return md_doc_str


def make_df(inputs, header, func):
    import pandas as pd

    res_matrix = [header]
    for var in inputs:
        res_matrix.append((*var, func(*var)))
    df = pd.DataFrame(res_matrix)
    df.columns = df.iloc[0]
    df = df.drop(df.index[0])
    return df


def sub_table(tbl: Table, flags) -> str:
    return tbl.to_markdown(False, flags=flags)


def sub_equation(eq: Equation, flags) -> str:
    return eq.to_latex(flags=flags)


def get_md5_hash_for_file(file_path: pathlib.Path):
    """
    Calculate MD5 hash for a file.

    :param file_path: Path to the file
    :return: MD5 hash object
    """
    md5_hash = hashlib.md5(usedforsecurity=False)
    with open(file_path, "rb") as f:
        # Read file in chunks to handle large files efficiently
        for chunk in iter(lambda: f.read(4096), b""):
            md5_hash.update(chunk)
    return md5_hash


def convert_variable(value, flags) -> str:
    if type(value) is Table:
        value_str = sub_table(value, flags)
    elif type(value) is Equation:
        value_str = sub_equation(value, flags)
    else:
        value_str = str(value)
    return value_str
