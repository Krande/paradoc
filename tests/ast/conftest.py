"""One build of the doc_lorum example, shared by the AST tests that only read it."""

import copy
import pathlib

import pytest

from paradoc import OneDoc

_DOC_LORUM = pathlib.Path(__file__).resolve().parents[2] / "files" / "doc_lorum"


@pytest.fixture(scope="session")
def _doc_lorum_build(tmp_path_factory):
    one = OneDoc(_DOC_LORUM, work_dir=tmp_path_factory.mktemp("doc_lorum"))
    structure = one.get_document_structure()
    exporter = one.get_ast()
    ast = exporter.build_ast()
    return exporter, ast, structure


@pytest.fixture
def doc_lorum_exporter(_doc_lorum_build):
    return _doc_lorum_build[0]


@pytest.fixture
def doc_lorum_ast(_doc_lorum_build):
    """A fresh copy per test, so no test sees another's changes."""
    return copy.deepcopy(_doc_lorum_build[1])


@pytest.fixture
def doc_lorum_structure(_doc_lorum_build):
    return _doc_lorum_build[2]
