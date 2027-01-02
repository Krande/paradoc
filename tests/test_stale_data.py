"""A build prints only data of its own source directory that something still produces."""

import os
import pathlib
import shutil

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import DbManager, dataframe_to_table_data
from paradoc.db.models import ThreeDData
from paradoc.exceptions import BuildFailed
from paradoc.tasks import build_document


def _table(key, value, **kwargs):
    return dataframe_to_table_data(key, pd.DataFrame({"col": [value]}), f"Caption {key}", show_index=False, **kwargs)


def _source(root, text="{{__tbl__}}"):
    (root / "00-main").mkdir(parents=True)
    (root / "00-main" / "t.md").write_text(f"# T\n\n{text}\n")
    return root


def _write_db(path, *tables):
    path.unlink(missing_ok=True)
    with DbManager(path) as db:
        for table in tables:
            db.add_table(table)


def _html(one):
    one.compile("D", export_format="html")
    return (one.dist_dir / "D.html").read_text(encoding="utf-8")


def _text(one):
    """The markdown with its data filled in, which every export is made from."""
    one.get_ast()
    return (one.build_dir / "00-main" / "t.md").read_text(encoding="utf-8")


# ---------------- one work directory, two sources ----------------


def test_sources_with_the_same_folder_name_do_not_share_data(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a, b = _source(tmp_path / "a" / "report"), _source(tmp_path / "b" / "report")
    one = OneDoc(a)
    one.db_manager.add_table(_table("tbl", "from_a"))
    assert "from_a" in _html(one)

    other = OneDoc(b)

    assert other.work_dir == one.work_dir == tmp_path / "temp" / "report"
    with pytest.raises(BuildFailed, match="{{__tbl__}}"):
        _html(other)
    assert "from_a" not in (other.dist_dir / "D.html").read_text(encoding="utf-8")


def test_only_paradocs_own_entries_are_cleared_for_another_source(tmp_path):
    work = tmp_path / "work"
    one = OneDoc(_source(tmp_path / "a"), work_dir=work)
    one.db_manager.add_table(_table("tbl", "from_a"))
    _text(one)
    (one.build_dir / "left.txt").write_text("a")
    (one.dist_dir / "left.txt").write_text("a")
    (work / ".paradoc_cache" / "left.txt").write_text("a")
    (work / "own.txt").write_text("keep")
    (work / "own").mkdir()
    (work / "own" / "data.db").write_text("keep")
    one.db_manager.close()  # Windows does not delete an open file

    OneDoc(_source(tmp_path / "b"), work_dir=work, clean_build_dir=False)

    assert not list(work.glob("_*/left.txt")) and not (work / ".paradoc_cache" / "left.txt").exists()
    assert not (work / "data.db").exists()
    assert (work / "own.txt").read_text() == (work / "own" / "data.db").read_text() == "keep"


def test_documents_opened_together_on_one_work_directory(tmp_path):
    for name in "ab":
        _write_db(_source(tmp_path / name) / "data.db", _table("tbl", f"from_{name}"))
    one = OneDoc(tmp_path / "a", work_dir=tmp_path / "work")
    other = OneDoc(tmp_path / "b", work_dir=tmp_path / "work")

    assert "from_a" in _text(one)
    assert "from_b" in _text(other)


def test_rows_lost_to_another_document_are_an_error(tmp_path):
    one = OneDoc(_source(tmp_path / "a"), work_dir=tmp_path / "work")
    one.db_manager.add_table(_table("tbl", "from_a"))
    OneDoc(_source(tmp_path / "b"), work_dir=tmp_path / "work")

    with pytest.raises(RuntimeError, match="work_dir"):
        one.compile("D", export_format="html")


def test_a_database_open_elsewhere_is_emptied_when_it_cannot_be_deleted(tmp_path, monkeypatch):
    """Windows refuses to delete a file that is open."""
    import pathlib

    one = OneDoc(_source(tmp_path / "a"), work_dir=tmp_path / "work")
    one.db_manager.add_table(_table("tbl", "from_a"))
    unlink = pathlib.Path.unlink

    def refuse(self, *args, **kwargs):
        if self.name == "data.db":
            raise PermissionError(self)
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", refuse)

    assert "from_a" not in _text(OneDoc(_source(tmp_path / "b"), work_dir=tmp_path / "work"))


def test_a_moved_source_directory_starts_clean(tmp_path):
    src = _source(tmp_path / "a")
    OneDoc(src, work_dir=tmp_path / "work").db_manager.add_table(_table("tbl", "before_move"))
    src.rename(tmp_path / "b")

    assert "before_move" not in _text(OneDoc(tmp_path / "b", work_dir=tmp_path / "work"))


def test_a_symlink_is_the_directory_it_points_to(tmp_path):
    a, b, link = _source(tmp_path / "a"), _source(tmp_path / "b"), tmp_path / "link"
    try:
        link.symlink_to(a, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    OneDoc(link, work_dir=tmp_path / "work").db_manager.add_table(_table("tbl", "from_a"))
    assert "from_a" in _text(OneDoc(a, work_dir=tmp_path / "work"))

    link.unlink()
    link.symlink_to(b, target_is_directory=True)
    assert "from_a" not in _text(OneDoc(link, work_dir=tmp_path / "work"))


def test_letter_case_does_not_make_another_source_where_paths_ignore_it(tmp_path, monkeypatch):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    OneDoc(src, work_dir=work).db_manager.add_table(_table("tbl", "added"))
    (marker,) = work.glob(".paradoc-work.json")
    marker.write_text(marker.read_text().replace(tmp_path.name, tmp_path.name.upper()))
    monkeypatch.setattr(os.path, "normcase", lambda path: str(path).lower())

    assert "added" in _text(OneDoc(src, work_dir=work))


def test_the_source_directory_as_work_directory_keeps_its_database(tmp_path):
    src = _source(tmp_path / "a")
    _write_db(src / "data.db", _table("tbl", "own_row"))
    OneDoc(src, work_dir=src)
    src.rename(tmp_path / "b")

    assert OneDoc(tmp_path / "b", work_dir=tmp_path / "b").db_manager.list_tables() == ["tbl"]


# ---------------- a work directory without a marker ----------------


def test_a_database_placed_in_a_new_work_directory_is_used(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _write_db(work / "data.db", _table("tbl", "placed"))
    assert "placed" in _text(OneDoc(_source(tmp_path / "a"), work_dir=work))

    # Another document does not read it, and does not delete it either.
    assert "placed" not in _text(OneDoc(_source(tmp_path / "b"), work_dir=work))
    with DbManager(work / "data.db.old") as db:
        assert db.list_tables() == ["tbl"]


def test_a_database_of_unknown_origin_is_set_aside(tmp_path):
    work = tmp_path / "work"
    (work / "_build").mkdir(parents=True)
    _write_db(work / "data.db", _table("tbl", "unknown"))

    assert "unknown" not in _text(OneDoc(_source(tmp_path / "a"), work_dir=work))
    with DbManager(work / "data.db.old") as db:
        assert db.list_tables() == ["tbl"]


def _set_aside(work):
    """The value of `tbl` in each database that was set aside, by file name."""
    values = {}
    for path in work.glob("data.db.old*"):
        with DbManager(path) as db:
            values[path.name] = db.get_table("tbl").cells[0].value
    return values


def test_a_database_that_was_set_aside_and_put_back_is_kept_again(tmp_path):
    a, b, work = _source(tmp_path / "a"), _source(tmp_path / "b"), tmp_path / "work"
    work.mkdir()
    _write_db(work / "data.db", _table("tbl", "placed"))
    OneDoc(a, work_dir=work)
    OneDoc(b, work_dir=work)
    (work / "data.db.old").rename(work / "data.db")
    OneDoc(a, work_dir=work)  # the directory is still the other source's: not used, and not lost
    assert _set_aside(work) == {"data.db.old": "placed"}
    (work / "data.db.old").rename(work / "data.db")
    assert "placed" in _text(OneDoc(a, work_dir=work))

    OneDoc(b, work_dir=work)

    assert _set_aside(work) == {"data.db.old": "placed"}


@pytest.mark.parametrize("change", ["other source", "source database"])
def test_a_database_placed_in_a_used_work_directory_is_kept(tmp_path, change):
    a, work = _source(tmp_path / "a"), tmp_path / "work"
    one = OneDoc(a, work_dir=work)
    one.db_manager.add_table(_table("tbl", "added"))
    one.db_manager.close()  # Windows does not replace an open file
    _write_db(work / "data.db", _table("tbl", "placed"))
    for _ in range(2):
        assert "placed" in _text(OneDoc(a, work_dir=work))

    if change == "source database":
        _write_db(a / "data.db", _table("tbl", "sourced"))
        assert "sourced" in _text(OneDoc(a, work_dir=work))
    else:
        assert "placed" not in _text(OneDoc(_source(tmp_path / "b"), work_dir=work))

    assert _set_aside(work) == {"data.db.old": "placed"}


def test_a_second_database_set_aside_does_not_replace_the_first(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    sources = [_source(tmp_path / name) for name in "ab"]
    for i in range(3):
        _write_db(work / "data.db", _table("tbl", f"placed_{i}"))
        OneDoc(sources[0], work_dir=work)
        OneDoc(sources[1], work_dir=work)

    assert _set_aside(work) == {
        "data.db.old": "placed_0",
        "data.db.old.1": "placed_1",
        "data.db.old.2": "placed_2",
    }


def test_a_file_that_is_no_database_is_kept(tmp_path):
    work = tmp_path / "work"
    OneDoc(_source(tmp_path / "a"), work_dir=work)
    (work / "data.db").write_text("something else")

    OneDoc(_source(tmp_path / "b"), work_dir=work)

    assert (work / "data.db.old").read_text() == "something else"


def _cache_files(work: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """A plot's picture and another file in the cache of the work directory."""
    picture, other = work / ".paradoc_cache" / "rendered_plots" / "plt.png", work / ".paradoc_cache" / "other.json"
    picture.parent.mkdir(parents=True, exist_ok=True)
    for path in (picture, other):
        path.write_bytes(b"old")
    return picture, other


def test_a_placed_database_clears_the_cache_except_the_plot_pictures(tmp_path):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    OneDoc(src, work_dir=work)
    picture, other = _cache_files(work)
    _write_db(work / "data.db", _table("tbl", "placed"))

    OneDoc(src, work_dir=work)

    assert picture.exists() and not other.exists()


def test_another_document_clears_the_whole_cache(tmp_path):
    work = tmp_path / "work"
    OneDoc(_source(tmp_path / "a"), work_dir=work)
    picture, other = _cache_files(work)

    OneDoc(_source(tmp_path / "b"), work_dir=work)

    assert not picture.exists() and not other.exists()


def test_paradocs_own_databases_are_not_set_aside(tmp_path):
    work = tmp_path / "work"
    a, b = _source(tmp_path / "a"), _source(tmp_path / "b")
    _write_db(b / "data.db", _table("tbl", "sourced"))
    for _ in range(2):
        for src in (a, b):
            one = OneDoc(src, work_dir=work)
            OneDoc(src, work_dir=work)  # opened again before the first one writes
            one.db_manager.add_table(_table("scripted", "added"))
            OneDoc(src, work_dir=work).db_manager.add_table(_table("more", "added"))

    assert not list(work.glob("data.db.old*"))


# ---------------- the source database ----------------


def test_a_source_database_with_an_older_file_time_is_read(tmp_path):
    src = _source(tmp_path / "a")
    _write_db(src / "data.db", _table("tbl", "first"))
    assert "first" in _html(OneDoc(src, work_dir=tmp_path / "work"))

    _write_db(src / "data.db", _table("tbl", "second"))
    os.utime(src / "data.db", (1_000_000_000, 1_000_000_000))

    html = _html(OneDoc(src, work_dir=tmp_path / "work"))
    assert "second" in html and "first" not in html


def test_a_changed_source_database_clears_the_cache_except_the_plot_pictures(tmp_path):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    _write_db(src / "data.db", _table("tbl", "first"))
    OneDoc(src, work_dir=work)
    picture, other = _cache_files(work)

    _write_db(src / "data.db", _table("tbl", "second"))
    OneDoc(src, work_dir=work)

    assert picture.exists() and not other.exists()


def test_a_removed_source_database_leaves_no_rows(tmp_path):
    src = _source(tmp_path / "a")
    _write_db(src / "data.db", _table("tbl", "removed"))
    assert "removed" in _text(OneDoc(src, work_dir=tmp_path / "work"))
    (src / "data.db").unlink()

    assert "removed" not in _text(OneDoc(src, work_dir=tmp_path / "work"))


def test_rows_of_a_script_and_an_unchanged_source_database_stay(tmp_path):
    src = _source(tmp_path / "a", "{{__tbl__}}\n\n{{__scripted__}}")
    _write_db(src / "data.db", _table("tbl", "sourced"))
    OneDoc(src, work_dir=tmp_path / "work").db_manager.add_table(_table("scripted", "added"))

    for _ in range(2):
        html = _text(OneDoc(src, work_dir=tmp_path / "work"))
        assert "sourced" in html and "added" in html


# ---------------- rows nothing registers any more ----------------


def _build(src, work, *tables, outputs=("html",)):
    """Build with one task that returns a TableOutcome per (key, value)."""
    (src / "paradoc.toml").write_text(f"[build.default]\noutputs = {list(outputs)}\n")
    outcomes = ", ".join(f"TableOutcome({k!r}, df=pd.DataFrame({{'col': [{v!r}]}}), caption={k!r})" for k, v in tables)
    (src / "tasks.py").write_text(
        "import pandas as pd\n"
        "from paradoc.tasks import TableOutcome, task\n\n\n"
        f"@task\ndef emit():\n    return [{outcomes}]\n"
    )
    _, one = build_document(src, work_dir=work, output_name="D", no_cache=True)
    return (one.dist_dir / "D.html").read_text(encoding="utf-8")


def test_a_table_a_task_no_longer_returns_is_gone(tmp_path):
    src, work = _source(tmp_path / "a", "{{__tbl__}}\n\n{{__kept__}}"), tmp_path / "work"
    html = _build(src, work, ("tbl", "dropped"), ("kept", "still"))
    assert "dropped" in html and "still" in html

    with pytest.raises(BuildFailed, match="{{__tbl__}}"):
        _build(src, work, ("kept", "still"), outputs=("odt", "html"))
    html = (work / "_dist" / "D.html").read_text(encoding="utf-8")
    assert "dropped" not in html and "still" in html


def test_a_source_row_a_task_had_replaced_comes_back(tmp_path):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    _write_db(src / "data.db", _table("tbl", "sourced"))
    assert "from_task" in _build(src, work, ("tbl", "from_task"))

    html = _build(src, work)
    assert "sourced" in html and "from_task" not in html


def test_a_row_a_script_wrote_over_a_tasks_row_stays(tmp_path):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    _build(src, work, ("tbl", "from_task"))
    OneDoc(src, work_dir=work).db_manager.add_table(_table("tbl", "scripted"))

    assert "scripted" in _build(src, work)


def test_task_rows_copied_into_the_source_database_belong_to_it(tmp_path):
    src, work = _source(tmp_path / "a"), tmp_path / "work"
    _build(src, work, ("tbl", "from_task"))
    shutil.copy(work / "data.db", src / "data.db")

    assert "from_task" in _build(src, work)


def test_a_figure_block_that_is_removed_leaves_no_3d_row(tmp_path, monkeypatch):
    from paradoc.figure_sources import filters
    from paradoc.figure_sources.filters.base import RenderResult

    class Block:
        def __init__(self, **kwargs):
            pass

        def render(self, spec, *, key):
            return RenderResult(
                glb_path=f"{key}.glb",
                png_path=f"{key}.png",
                glb_sha256="0",
                glb_size=1,
                camera_pos="iso",
                caption="Block",
                source_type="cad_model_file",
                metadata={},
            )

    monkeypatch.setattr(filters, "get_filter_for", lambda name: Block)
    block = "<!-- paradoc:figure\nfigure_source: cad_model_file\nfigure_title: Block\nsource_inp: x.stp\n-->"
    src = _source(tmp_path / "a", block)
    one = OneDoc(src, work_dir=tmp_path / "work")
    one.db_manager.add_three_d(
        ThreeDData(key="scripted", glb_path="s.glb", camera_pos="iso", sha256="0", size=1, source_type="x")
    )
    one.get_ast()
    one.get_ast()
    keys = one.db_manager.list_three_d()
    assert len(keys) == 2 and "scripted" in keys

    (src / "00-main" / "t.md").write_text("# T\n")
    one = OneDoc(src, work_dir=tmp_path / "work")
    one.get_ast()
    assert one.db_manager.list_three_d() == ["scripted"]


def test_a_table_added_again_without_a_sort_order_loses_the_old_one(tmp_path):
    with DbManager(tmp_path / "data.db") as db:
        db.add_table(_table("tbl", "x", default_sort=("col", False)))
        db.add_table(_table("tbl", "x"))
        assert db.get_table("tbl").default_sort is None
