"""A reference to what a filter called further down the document stores is resolved in the same build."""

import logging

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.exceptions import BuildFailed
from paradoc.filters import Filter, attr


class _Store(Filter):
    """Stores a table and a variable in the document when its value is asked for."""

    def __init__(self, name, one):
        super().__init__(name)
        self.one = one
        self.calls = 0

    @attr
    def count(self) -> int:
        self.calls += 1
        df = pd.DataFrame({"a": ["stored cell"]})
        self.one.db_manager.add_table(dataframe_to_table_data(key="late_table", df=df, caption="Late"))
        self.one.variables["late_value"] = 1.25
        return 3

    @attr
    def needs_value(self) -> float:
        return self.one.variables["late_value"] * 2


def _document(tmp_path, *texts) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    for i, text in enumerate(texts):
        (main / f"{i:02d}.md").write_text(text, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.store = _Store("store", one)
    one.add_filter(one.store)
    return one


def _build(one) -> str:
    """Compile, and return the markdown the document was made from."""
    one.compile("out", export_format="html")
    return "\n".join(mdf.read_built_file() for mdf in one.md_files_main)


def _messages(caplog, text) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and text in r.getMessage()]


@pytest.fixture(autouse=True)
def _log(caplog, monkeypatch):
    from paradoc.config import logger

    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.WARNING)


@pytest.mark.parametrize("files", [1, 2], ids=["same-file", "earlier-file"])
@pytest.mark.parametrize(
    "reference, expected",
    [
        ("${ late_table }", "stored cell"),
        ("${ late_value:.2f }", "1.25"),
        ("${ store.needs_value }", "2.5"),
    ],
    ids=["table", "variable", "filter"],
)
def test_a_reference_before_the_filter_that_stores_it(tmp_path, caplog, files, reference, expected):
    texts = [f"# A\n\nBefore {reference}\n", "# B\n\nCount ${ store.count }.\n"]
    if reference == "${ late_table }":
        texts[0] = f"# A\n\n{reference}\n"
    one = _document(tmp_path, *(texts if files == 2 else ["\n".join(texts)]))
    built = _build(one)
    assert expected in built and "Count 3." in built and "${" not in built
    assert one.store.calls == 1
    assert not _messages(caplog, "${")


@pytest.mark.parametrize("reference", ["${ nothing }", "${ store.no_such }", "${ number:d }"])
def test_a_reference_that_never_resolves_stays_and_is_warned_of_once(tmp_path, caplog, reference):
    one = _document(tmp_path, f"# A\n\nValue {reference}.\n\nCount ${{ store.count }}.\n")
    one.variables["number"] = 1.5
    with pytest.raises(BuildFailed) as info:
        _build(one)
    assert [(e.kind, e.name) for e in info.value.errors] == [("reference", reference)]
    assert f"Value {reference}." in one.md_files_main[0].read_built_file()
    messages = _messages(caplog, reference.split(":")[0].rstrip(" }"))
    assert len([m for m in messages if m.startswith("Unresolved substitution")]) == 1
    assert len(messages) == len(set(messages))


def test_only_references_of_the_document_are_resolved_later(tmp_path):
    """Not the text a substitution gave, nor code, though both look like a reference."""
    text = "# A\n\n${ quoted } and `${ late_value }` and ${ late_value }.\n\nCount ${ store.count }.\n"
    one = _document(tmp_path, text)
    one.variables["quoted"] = "${ late_value }"
    assert "${ late_value } and `${ late_value }` and 1.25." in _build(one)


def test_conditions_and_figure_blocks_are_not_run_again(tmp_path, monkeypatch):
    one = _document(tmp_path, "# A\n\n${ late_value }\n\nCount ${ store.count }.\n")
    calls = []
    for name in ("_apply_conditions", "_preprocess_figure_sources"):
        original = getattr(one, name)
        monkeypatch.setattr(one, name, lambda *a, _n=name, _f=original: (calls.append(_n), _f(*a))[1])
    assert "1.25" in _build(one)
    assert calls == ["_apply_conditions", "_preprocess_figure_sources"]
