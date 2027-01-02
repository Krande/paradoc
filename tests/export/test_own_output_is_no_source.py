"""A build leaves out what it writes itself, wherever that lies in the source directory."""

import asyncio
import os
import pathlib
import shutil
import zipfile
from collections import Counter

import pandas as pd
import pytest
from typer.testing import CliRunner

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data
from paradoc.own_output import OwnOutput

TEXT = "A sentence that is printed once."


@pytest.fixture(autouse=True)
def limited_copies(monkeypatch):
    """A build that copies its own copies would fill the disk: every file it copies goes through here."""
    copy, count = shutil.copyfile, Counter()

    def limited(source, target, **kwargs):
        count["copies"] += 1
        if count["copies"] > 150 or pathlib.Path(target).parts.count("_build") > 3:
            pytest.fail(f"the build copies its own output: {target}")
        return copy(source, target, **kwargs)

    monkeypatch.setattr(shutil, "copyfile", limited)


def write_document(folder: pathlib.Path) -> pathlib.Path:
    main, images = folder / "00-main", folder / "00-main" / "images"
    images.mkdir(parents=True)
    (main / "text.md").write_text(f"# Heading\n\n{TEXT}\n", encoding="utf-8")
    (images / "note.txt").write_text("a file of the document")
    return folder


@pytest.fixture
def doc(tmp_path, monkeypatch):
    folder = write_document(tmp_path / "doc")
    monkeypatch.chdir(folder)
    return folder


def files(folder: pathlib.Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())


def times_printed(path: pathlib.Path) -> int:
    if path.suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            return archive.read("word/document.xml").decode("utf-8").count(TEXT)
    return path.read_text(encoding="utf-8").count(TEXT)


@pytest.fixture(scope="module")
def outside(tmp_path_factory):
    """The files of a build beside the source directory, by format."""
    built = {}

    def build(fmt: str) -> tuple[list[str], list[str]]:
        if fmt not in built:
            folder = tmp_path_factory.mktemp("outside")
            one = OneDoc(write_document(folder / "doc"), work_dir=folder / "work")
            one.compile("report", export_format=fmt)
            built[fmt] = files(one.build_dir), files(one.dist_dir)
        return built[fmt]

    return build


def assert_as_outside(one, outside, fmt="html"):
    assert (files(one.build_dir), files(one.dist_dir)) == outside(fmt)
    assert times_printed(one.dist_dir / f"report.{fmt}") == 1


@pytest.mark.parametrize(
    "source, work_dir, fmt",
    [
        ("../doc", "work", "html"),
        ("../doc", "work", "docx"),
        (".", None, "html"),
        (".", None, "docx"),
        (None, None, "html"),
        ("..", None, "html"),
        ("absolute", "out/work", "html"),
        ("link", "work", "html"),
        (".", "00-main/work", "html"),
        (".", "00-main/work", "docx"),
        (".", "00-main", "html"),
        (".", ".", "html"),
    ],
)
def test_work_directory_inside_the_source(doc, tmp_path, monkeypatch, outside, source, work_dir, fmt):
    if source == "absolute":
        source = doc
    elif source == "link":
        source = tmp_path / "link"
        try:
            source.symlink_to(doc, target_is_directory=True)
        except OSError:
            pytest.skip("no links can be made here")
    elif source == "..":
        monkeypatch.chdir(doc / "00-main")
    after = []
    for _ in range(2):
        one = OneDoc(source, work_dir=work_dir)
        one.compile("report", export_format=fmt)
        one.db_manager.close()
        assert_as_outside(one, outside, fmt)
        after.append(files(doc))
    assert after[0] == after[1]
    if work_dir is None:
        assert one.work_dir == (pathlib.Path("temp") / "doc").resolve()


@pytest.mark.parametrize("output_dir", ["out", "00-main/out", "."])
def test_only_the_finished_documents_in_the_output_directory_are_left_out(doc, tmp_path, output_dir):
    (doc / output_dir).mkdir(exist_ok=True)
    (doc / output_dir / "form.docx").write_text("a file of the document")
    before = files(doc)
    for _ in range(2):
        one = OneDoc(doc, work_dir=tmp_path / "work", output_dir=output_dir)
        for name, fmt in (("report", "html"), ("other", "docx")):
            one.compile(name, export_format=fmt)
            assert set(before) == {name for name in files(one.build_dir) if name in files(doc)}
        one.db_manager.close()
    assert len(files(doc)) == len(before) + 2


def write_tasks(doc: pathlib.Path, toml: str) -> None:
    (doc / "tasks.py").write_text("from paradoc.tasks import task\n\n\n@task()\ndef number():\n    return 1\n")
    (doc / "paradoc.toml").write_text(toml)


STATIC = '[build.default]\noutputs = ["html", "static"]\n[build.default.static]\ninclude_frontend = false\n'


def test_static_target_and_task_cache_of_a_task_build(doc, tmp_path):
    from paradoc.tasks.orchestrator import build_document

    write_tasks(doc, STATIC + '[build.page]\noutputs = ["html"]\n')
    after = []
    for profile in ("default", "default", "page"):  # the last one doesn't write the target
        _, one = build_document(doc, profile=profile, work_dir=tmp_path / "work", cache_dir=doc / "cache")
        one.db_manager.close()
        copied = files(one.build_dir) + files(one.dist_dir)
        assert not [name for name in copied if name.startswith(("static_output/", "cache/", "sections/"))]
        after.append(files(doc))
    assert (doc / "static_output" / "manifest.json").is_file()
    assert after[0] == after[1] == after[2]


def test_static_export_of_another_document_is_a_source(doc, tmp_path):
    other = OneDoc(write_document(tmp_path / "other"), work_dir=tmp_path / "other_work")
    other.export_static(doc / "linked", include_frontend=False)
    for _ in range(2):
        one = OneDoc(doc, work_dir=tmp_path / "work")
        one.compile("report", export_format="html")
        one.export_static(doc / "site", include_frontend=False)
        one.db_manager.close()
        assert (one.build_dir / "linked" / "manifest.json").is_file()
        assert not (one.build_dir / "site").exists()


@pytest.mark.parametrize("command", ["compile", "publish", "build"])
def test_commands_in_the_folder_of_the_document(doc, monkeypatch, receiver, outside, command):
    if command == "compile":
        from paradoc.cli.compile import app

        args, work = [".", "report", "--export-format", "html"], doc / "temp"
    elif command == "publish":
        from paradoc.cli.publish import app

        receiver.info = b'{"max_upload_bytes": 1000000}'
        monkeypatch.setenv("PARADOC_VIEWER_URL", receiver.url)
        monkeypatch.setenv("PARADOC_VIEWER_TOKEN", "paradoc_x")
        args, work = ["."], doc / "temp"
    else:
        from paradoc.tasks.cli import app

        write_tasks(doc, STATIC)
        args, work = ["build", "."], doc / "temp" / "doc"
    after = []
    for _ in range(2):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        after.append(files(doc))
        if command == "publish":
            assert sorted(receiver.got) == outside("docx")[0]
            assert receiver.got == {name: (work / "_build" / name).stat().st_size for name in receiver.got}
            receiver.got.clear()
        built = [name for name in files(work / "_build") if name.endswith((".md", ".txt"))]
        assert built == ["00-main/images/note.txt", "00-main/text.md"]
    assert after[0] == after[1]


def test_a_document_that_lost_content_is_not_published(doc, monkeypatch, receiver):
    from paradoc.cli.publish import app

    (doc / "00-main" / "lost.md").write_text("<!-- paradoc:figure\nfigure_source: no_such_source\n-->\n")
    monkeypatch.setenv("PARADOC_VIEWER_URL", receiver.url)
    monkeypatch.setenv("PARADOC_VIEWER_TOKEN", "paradoc_x")
    result = CliRunner().invoke(app, ["."])
    assert result.exit_code == 1
    assert (doc / "temp" / "_build" / "manifest.json").is_file()  # there was something to send
    assert receiver.got == {}


def test_folders_of_the_user_with_such_names_are_copied(doc, tmp_path):
    names = [f"00-main/{folder}/deeper/data.csv" for folder in ("temp", "_build", "_dist", "out", "static_output")]
    for name in names:
        (doc / name).parent.mkdir(parents=True)
        (doc / name).write_text("1")
    for work_dir in (tmp_path / "work", doc / "temp"):
        one = OneDoc(doc, work_dir=work_dir)
        one.compile("report", export_format="html")
        one.db_manager.close()
        assert set(names) <= set(files(one.build_dir))


def test_the_work_directory_of_an_earlier_build_is_left_out(doc, tmp_path, outside):
    from paradoc.substitution.migrator import migrate_tree

    first = OneDoc(doc, work_dir=doc / "00-main" / "work")
    first.compile("report", export_format="html")
    first.db_manager.close()
    assert [result.path for result in migrate_tree(doc)] == [doc / "00-main" / "text.md"]

    one = OneDoc(doc, work_dir=tmp_path / "work")
    one.compile("report", export_format="html")
    assert_as_outside(one, outside)


def test_an_image_is_not_searched_for_in_the_own_output(doc, tmp_path):
    (doc / "00-main" / "text.md").write_text("# Heading\n\n![A picture](gone.png)\n")
    (doc / "static").mkdir()
    (doc / "static" / "gone.png").write_bytes(b"of an earlier build")
    one = OneDoc(doc, work_dir=tmp_path / "work", generated_dirs=[doc / "static"])
    exporter = one.get_ast()
    image = {"build_dir": str(one.build_dir / "00-main"), "source_dir": str(doc / "00-main")}
    assert exporter._resolve_image(image, ["gone.png"]) is None


@pytest.mark.parametrize("work_dir", ["work", "."])
def test_the_dev_loop_does_not_rebuild_for_what_the_build_writes(doc, monkeypatch, caplog, work_dir):
    """Real file events; the build is one in this process."""
    pytest.importorskip("websockets")
    pytest.importorskip("watchdog")
    from paradoc.tasks import dev

    caplog.set_level("INFO")
    write_tasks(doc, STATIC.replace("[build.default.static]\n", '[build.default.static]\ntarget = "site"\n'))
    builds = []

    async def build(doc_root, *, preview_dir, **kwargs):
        _, one = dev.build_document(doc_root, **kwargs)
        table = dataframe_to_table_data("numbers", pd.DataFrame({"a": [len(builds)]}), "Numbers")
        one.db_manager.add_table(table)
        one.db_manager.close()
        builds.append(1)
        return dev._Built(one.work_dir, set(), "")

    monkeypatch.setattr(dev, "_build", build)

    async def scenario():
        loop = asyncio.create_task(
            dev.serve_and_watch(doc, port=dev._free_port(), work_dir=pathlib.Path(work_dir), debounce_ms=50)
        )
        try:
            while "serving http" not in caplog.text:
                assert not loop.done(), loop.exception()
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
            assert len(builds) == 1
            (doc / "00-main" / "text.md").write_text(f"# Heading\n\nEdited. {TEXT}\n")
            for _ in range(500):
                if len(builds) > 1:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.8)
            assert len(builds) == 2
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    asyncio.run(scenario())
    assert os.path.isfile(doc / "site" / "manifest.json")


def test_a_path_that_refuses_every_look_is_judged_by_its_place(tmp_path, monkeypatch):
    """As one on Windows does that is just being deleted, but still open somewhere."""
    source = write_document(tmp_path / "doc")
    own_output = OwnOutput(source, source / "work")
    stat = pathlib.Path.stat

    def refused(self, **options):
        if "gone" in self.parts:
            raise PermissionError(13, "Access is denied", str(self))
        return stat(self, **options)

    monkeypatch.setattr(pathlib.Path, "stat", refused)
    assert not own_output.covers(source / "gone")
    assert not own_output.covers(source / "gone" / "_build" / "text.md")
    assert own_output.covers(source / "work" / "gone")
