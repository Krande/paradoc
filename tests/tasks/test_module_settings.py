"""`[tasks] modules` and `[filters] modules` of paradoc.toml, and the folders filters.py is looked for in."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.tasks import reset_default_registry
from paradoc.tasks.cli import app
from paradoc.tasks.config import load_task_config
from paradoc.tasks.dev import _build
from paradoc.tasks.orchestrator import build_document

FILTERS = """
from paradoc.filters import Filter, attr

class Word(Filter):
    @attr
    def shown(self):
        return "{text}"

{name} = Word(name="{name}")
"""


@pytest.fixture(autouse=True)
def _isolate():
    reset_default_registry()
    yield
    reset_default_registry()


@pytest.fixture
def doc(tmp_path: Path, monkeypatch) -> Path:
    """Tasks and filters in modules beside the document, and a tasks.py and filters.py that must not load."""
    lib, doc = tmp_path / "lib" / "listed_pkg", tmp_path / "doc"
    lib.mkdir(parents=True)
    (doc / "report" / "00-main").mkdir(parents=True)
    (lib / "__init__.py").write_text("")
    (lib / "first.py").write_text("from paradoc.tasks import task\n@task\ndef one():\n    return 1\n")
    (lib / "second.py").write_text(
        "from paradoc.tasks import task\n@task(parent='one')\ndef two(n):\n    return n + 1\n"
    )
    (lib / "words.py").write_text(FILTERS.format(name="word", text="from-the-module"))
    monkeypatch.syspath_prepend(str(lib.parent))
    (doc / "report" / "00-main" / "main.md").write_text("# Title\n\nIt is ${ word.shown }.\n")
    (doc / "tasks.py").write_text("raise RuntimeError('tasks.py was loaded')\n")
    (doc / "filters.py").write_text("raise RuntimeError('filters.py was loaded')\n")
    (doc / "paradoc.toml").write_text(
        '[paradoc]\nsource_dir = "report"\n[build.default]\noutputs = ["html"]\n'
        '[tasks]\nmodules = ["listed_pkg.first", "listed_pkg.second"]\n'
        '[filters]\nmodules = ["listed_pkg.words"]\n'
    )
    return doc


def _html(work: Path) -> str:
    (file,) = (work / "_dist").glob("*.html")
    return file.read_text(encoding="utf-8")


def test_build_document_uses_them(doc, tmp_path):
    runner, _ = build_document(doc, work_dir=tmp_path / "work")
    assert [t.qualname for t in runner.registry.all_tasks()] == ["listed_pkg.first.one", "listed_pkg.second.two"]
    assert "from-the-module" in _html(tmp_path / "work")


@pytest.mark.parametrize("options", [[], ["--no-compile", "--bind-filters"]])
def test_paradoc_build_uses_them(doc, tmp_path, options):
    result = CliRunner().invoke(app, ["build", str(doc), "--work-dir", str(tmp_path / "work"), *options])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "listed_pkg.second.two" in result.output
    if options:
        assert "bound 0 TaskHandles" in result.output
    else:
        assert "from-the-module" in _html(tmp_path / "work")


def test_a_build_of_paradoc_dev_uses_them_and_watches_them(doc, tmp_path):
    page = tmp_path / "page"
    built = asyncio.run(_build(doc, profile="default", work_dir=tmp_path / "work", preview_dir=page))
    assert built.folder == page and built.problem == ""
    assert "from-the-module" in (page / "sections" / "0.json").read_text(encoding="utf-8")
    assert {"first.py", "second.py", "words.py"} <= {file.name for file in built.files}


def test_onedoc_uses_the_listed_filters(doc, tmp_path):
    OneDoc(doc / "report", doc_root=doc, work_dir=tmp_path / "work").compile("out", export_format="html")
    assert "from-the-module" in _html(tmp_path / "work")


def test_onedoc_names_a_setting_that_cannot_be_used(doc, tmp_path):
    (doc / "paradoc.toml").write_text('[filters]\nmodules = ["no_such_module"]\n')
    with pytest.raises(BuildFailed) as info:
        OneDoc(doc / "report", doc_root=doc, work_dir=tmp_path / "work").compile("out", export_format="html")
    (error,) = info.value.errors
    assert error.name == "[filters] modules" and "no_such_module" in error.message


def test_onedoc_names_an_unreadable_paradoc_toml_of_the_doc_root(doc, tmp_path):
    (doc / "paradoc.toml").write_text("not = [toml")
    with pytest.raises(BuildFailed) as info:
        OneDoc(doc / "report", doc_root=doc, work_dir=tmp_path / "work").compile("out", export_format="html")
    assert "[filters] modules" in [error.name for error in info.value.errors]


def test_an_unreadable_paradoc_toml_does_not_keep_filters_py_from_loading(tmp_path):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text("# A\n\nIt is ${ a.shown }.\n")
    (main.parent / "filters.py").write_text(FILTERS.format(name="a", text="still-here"))
    (main.parent / "paradoc.toml").write_text("not = [toml")
    with pytest.raises(BuildFailed) as info:
        OneDoc(main.parent, work_dir=tmp_path / "work").compile("out", export_format="html")
    assert [error.name for error in info.value.errors] == ["assets/presets.json"]
    assert "still-here" in _html(tmp_path / "work")


@pytest.mark.parametrize("section", ["tasks", "filters"])
def test_a_misspelt_setting_is_an_error(tmp_path, section):
    (tmp_path / "paradoc.toml").write_text(f'[{section}]\nmodule = ["a"]\n')
    with pytest.raises(ValidationError, match="module"):
        load_task_config(tmp_path / "paradoc.toml")


@pytest.mark.parametrize(
    "root, beside, shown",
    [
        ({"a": "root"}, {}, {"a": "root"}),
        ({}, {"a": "beside"}, {"a": "beside"}),
        ({"a": "root", "b": "root"}, {"b": "beside", "c": "beside"}, {"a": "root", "b": "beside", "c": "beside"}),
    ],
)
def test_onedoc_finds_filters_in_the_doc_root_and_beside_the_markdown(tmp_path, root, beside, shown):
    main = tmp_path / "doc" / "report" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text("# A\n\n" + "".join(f"{name}-is-${{ {name}.shown }}\n\n" for name in shown))
    for folder, filters in ((tmp_path / "doc", root), (main.parent, beside)):
        if filters:
            text = "".join(FILTERS.format(name=name, text=text) for name, text in filters.items())
            (folder / "filters.py").write_text(text)

    OneDoc(main.parent, doc_root=tmp_path / "doc", work_dir=tmp_path / "work").compile("out", export_format="html")
    html = _html(tmp_path / "work")
    for name, text in shown.items():
        assert f"{name}-is-{text}" in html
