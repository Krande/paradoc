"""Making documents: 20 markdown files, each with a table, a formula and a picture."""

import zipfile

import pytest
import reports


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    return reports.make_report(tmp_path_factory.mktemp("report") / "doc", 20)


@pytest.fixture
def fresh(report, tmp_path):
    """A document with an empty work folder, so that nothing comes from an earlier round."""
    from paradoc import OneDoc

    count = iter(range(1000))
    return lambda: OneDoc(report, work_dir=tmp_path / f"w{next(count)}")


@pytest.mark.parametrize("fmt, member", [("docx", "word/document.xml"), ("odt", "content.xml")])
def test_compile(measure, fresh, tmp_path, fmt, member):
    def compile_(one):
        one.compile("rep", export_format=fmt)
        return next(one.work_dir.rglob(f"rep.{fmt}"))

    xml = zipfile.ZipFile(measure(compile_, fresh)).read(member).decode()
    assert "Chapter 19" in xml and "Table 19" in xml


def test_export_static(measure, fresh):
    def export(one):
        assert one.export_static(one.work_dir / "web", include_frontend=False)
        return one.work_dir / "web"

    out = measure(export, fresh)
    assert any("Chapter 19" in p.read_text() for p in out.rglob("*.json"))


def test_open_document(measure, report, tmp_path):
    from paradoc import OneDoc

    one = measure(lambda _: OneDoc(report, work_dir=tmp_path / "w"))
    assert len(one.md_files_main) == 20
