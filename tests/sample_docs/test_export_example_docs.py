import os

import pytest

from paradoc import OneDoc
from paradoc.exceptions import LatexNotInstalled

auto_open = os.getenv("AUTO_OPEN", False)


@pytest.mark.parametrize("export_format", ["html", "docx", "pdf", "odt"])
@pytest.mark.parametrize("doc_name", ["doc1", "doc2"])
def test_example_doc_exports(files_dir, tmp_path, doc_name, export_format):
    source = files_dir / doc_name
    dest = tmp_path / f"{source.name}/{source.name}.{export_format}"

    try:
        one = OneDoc(source, work_dir=dest.parent)
        one.compile(source.name, auto_open=auto_open, export_format=export_format)
    except LatexNotInstalled as e:
        print(e)
