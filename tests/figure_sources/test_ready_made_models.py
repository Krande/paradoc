"""CADModelFileFilter with a ready-made ``.glb`` beside the source: does it belong to it, and its poster."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from PIL import Image

import paradoc
from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.figure_sources import write_model_record
from paradoc.figure_sources.model_record import record_mismatches

RED, GREEN, BLUE = (200, 0, 0), (0, 200, 0), (0, 0, 200)


@pytest.fixture
def no_ada(monkeypatch):
    monkeypatch.setitem(sys.modules, "ada", None)
    monkeypatch.setitem(sys.modules, "ada.visit.rendering.offscreen", None)  # imported before, where it is installed


@pytest.fixture
def ada(monkeypatch):
    """A stand-in for ada-py: a model is the source's text, and its picture is red ("old") or green."""

    class Model:
        def __init__(self, path):
            self.text = path.read_text()

        def to_gltf(self, path):
            path.write_text(self.text)

    def draw(glb, *, backend="auto", preset=None):
        if control.error:
            raise RuntimeError(control.error)
        control.drawn.append(preset["elevation_deg"])
        return Image.new("RGB", (4, 4), RED if "old" in glb.read_text() else GREEN)

    def screenshot(glb, *, embed_bundle=None, preset=None):
        raise RuntimeError("no browser")

    control = types.SimpleNamespace(error=None, drawn=[])
    modules = {
        "ada": {"from_step": Model, "from_ifc": Model},
        "ada.visit": {},
        "ada.visit.rendering": {},
        "ada.visit.rendering.offscreen": {"glb_to_image": draw},
        "ada.visit.rendering.chromium_offscreen_utils": {"glb_to_image_via_browser": screenshot},
    }
    for name, content in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    return control


@pytest.fixture
def files(tmp_path):
    """The folder of the model files of a document with one figure of ``box.stp``."""
    folder = tmp_path / "doc" / "files"
    folder.mkdir(parents=True)
    _figures(folder, "source_inp: files/box.stp")
    return folder


def _figures(files, *settings):
    main = files.parent / "00-main"
    main.mkdir(exist_ok=True)
    block = "<!-- paradoc:figure\nfigure_source: cad_model_file\nfigure_title: Box\n{}\n-->\n"
    (main / "a.md").write_text("# A\n\n" + "\n".join(block.format(s) for s in settings), encoding="utf-8")


def _write(files, text, *names):
    for name in names:
        if name.endswith(".png"):
            Image.new("RGB", (4, 4), BLUE).save(files / name)
        else:
            (files / name).write_bytes(text.encode())


def _doc(files):
    return OneDoc(files.parent, work_dir=files.parent.parent / "work")


def _error(one):
    with pytest.raises(BuildFailed) as info:
        one.compile("D", export_format="html")
    (error,) = info.value.errors
    return error.message


def _shown(one, n=1):
    """The model and the colour of the poster of the ``n``-th figure."""
    stem = one.build_dir / "assets" / "3d" / f"cad_model_file_{n}"
    with Image.open(stem.with_suffix(".png")) as image:
        return stem.with_suffix(".glb").read_text(), image.convert("RGB").getpixel((0, 0))


def test_a_recorded_model_is_shown_without_ada(files, no_ada, caplog):
    _write(files, "new", "box.stp", "box.glb", "box.png")
    write_model_record(files / "box.stp")
    one = _doc(files)
    with caplog.at_level(logging.INFO, logger="paradoc"):
        one.compile("D", export_format="html")
    assert _shown(one) == ("new", BLUE)
    assert "shows box.glb, recorded as made from box.stp" in caplog.text
    row = one.db_manager.get_three_d("cad_model_file_1")
    assert row.glb_path == "assets/3d/cad_model_file_1.glb"
    assert row.metadata["image_path"] == "assets/3d/cad_model_file_1.png"


MADE_AGAIN = "Make box.glb and box.png from box.stp again and run"
RECORD_FORGOTTEN = "If you made box.glb and box.png from box.stp as it is now, run"
PICTURE_ONLY = "If box.png is a picture of box.glb, run"


@pytest.mark.parametrize(
    "changed, advice, other_way",
    [
        (["box.stp"], MADE_AGAIN, "delete box.glb to have box.stp converted"),
        (["box.glb"], RECORD_FORGOTTEN, "delete box.glb to have box.stp converted"),
        (["box.stp", "box.glb"], RECORD_FORGOTTEN, "delete box.glb to have box.stp converted"),
        (["box.png"], PICTURE_ONLY, "delete it to have ada-py draw one"),
    ],
)
def test_a_model_that_no_longer_matches_its_record_is_an_error(files, ada, changed, advice, other_way):
    _write(files, "old", "box.stp", "box.glb", "box.png")
    write_model_record(files / "box.stp")
    for name in changed:
        (files / name).write_bytes(b"new")
    message = _error(_doc(files))
    assert f"box.glb.sha256: {', '.join(f'{name} has changed' for name in changed)}. {advice}" in message
    assert "`paradoc record-glb files/box.stp` in the document's folder" in message
    assert other_way in message


@pytest.mark.parametrize("deleted", ["box.glb", "box.png"])
def test_deleting_the_file_is_a_way_out(files, ada, deleted):
    _write(files, "old", "box.stp", "box.glb", "box.png")
    write_model_record(files / "box.stp")
    _write(files, "new", "box.stp")
    if deleted == "box.png":
        _write(files, "new", "box.glb")
        write_model_record(files / "box.stp")
        (files / "box.png").write_bytes(b"another")
    one = _doc(files)
    _error(one)
    (files / deleted).unlink()
    one.compile("D", export_format="html")
    assert _shown(one) == ("new", GREEN)


def test_a_model_recorded_for_another_source_of_the_same_name_is_an_error(files, ada):
    _figures(files, "source_inp: files/box.ifc")
    _write(files, "old", "box.stp", "box.glb")
    write_model_record(files / "box.stp")
    _write(files, "new", "box.ifc")
    assert "box.ifc is not in it" in _error(_doc(files))


def test_line_ends_of_the_source_do_not_matter(files, no_ada):
    text = "a\nb\n" * 300_000  # more than one read
    _write(files, text, "box.stp", "box.glb", "box.png")
    write_model_record(files / "box.stp")
    _write(files, text.replace("\n", "\r\n"), "box.stp")
    _doc(files).compile("D", export_format="html")


def test_line_ends_of_the_record_do_not_matter(files, no_ada, caplog):
    _write(files, "new", "box.stp", "box.glb", "box.png")
    record = write_model_record(files / "box.stp")
    assert b"\r" not in record.read_bytes()
    record.write_bytes(record.read_bytes().replace(b"\n", b"\r\n"))
    with caplog.at_level(logging.INFO, logger="paradoc"):
        _doc(files).compile("D", export_format="html")
    assert "recorded as made from box.stp" in caplog.text


@pytest.mark.parametrize("recorded, named", [("my b\u00f8x.stp", "my b\u00f8x.stp"), ("Box.stp", "box.STP")])
def test_names_with_spaces_letters_and_another_case(tmp_path, recorded, named):
    stem = recorded.removesuffix(".stp")
    _write(tmp_path, "new", recorded, f"{stem}.glb", f"{stem}.png")
    record = write_model_record(tmp_path / recorded)
    # As on a file system that takes both spellings for one file.
    source = tmp_path / named
    for ending in (".glb", ".png", ".glb.sha256"):
        target = source.with_suffix(ending)
        if not target.exists():
            shutil.copyfile(tmp_path / f"{stem}{ending}", target)
    source.write_bytes(b"new")
    assert record.read_text(encoding="utf-8").splitlines()[0].endswith(f"  {recorded}")
    assert record_mismatches(source) == {}
    source.write_bytes(b"changed")
    assert record_mismatches(source) == {source: "has changed"}


def test_the_command_in_the_message_can_be_copied(files, no_ada):
    _figures(files, "source_inp: files/my b\u00f8x.stp")
    _write(files, "old", "my b\u00f8x.stp", "my b\u00f8x.glb")
    write_model_record(files / "my b\u00f8x.stp")
    _write(files, "new", "my b\u00f8x.stp")
    assert '`paradoc record-glb "files/my b\u00f8x.stp"`' in _error(_doc(files))


def test_read_only_files_can_be_built_again(files, no_ada):
    _write(files, "old", "box.stp", "box.glb", "box.png")
    for path in files.iterdir():
        path.chmod(0o444)
    one = _doc(files)
    one.compile("D", export_format="html")
    one.compile("D", export_format="html")
    for path in files.iterdir():
        path.chmod(0o644)
        path.unlink()
    assert "not found" in _error(one)


def test_a_model_without_a_record_is_shown_with_a_warning(files, no_ada, caplog):
    _write(files, "new", "box.stp", "box.glb", "box.png")
    one = _doc(files)
    one.compile("D", export_format="html")
    assert _shown(one) == ("new", BLUE)
    assert "shows box.glb for box.stp without knowing" in caplog.text


def test_a_model_deleted_since_the_last_build_is_converted(files, ada):
    _write(files, "old", "box.stp", "box.glb", "box.png")
    one = _doc(files)
    one.compile("D", export_format="html")
    _write(files, "new", "box.stp")
    (files / "box.glb").unlink()
    (files / "box.png").unlink()
    one.compile("D", export_format="html")
    assert _shown(one) == ("new", GREEN)


def test_a_missing_picture_is_drawn_with_the_camera_of_the_figure(files, ada):
    _write(files, "new", "box.stp", "box.glb")
    _figures(files, "source_inp: files/box.stp\ncamera_pos: top", "source_inp: files/box.stp\ncamera_pos: left")
    one = _doc(files)
    one.compile("D", export_format="html")
    assert _shown(one, 1) == _shown(one, 2) == ("new", GREEN)
    assert ada.drawn == pytest.approx([89.9, 0])


def test_a_poster_of_the_last_build_does_not_replace_one_that_can_not_be_drawn(files, ada):
    _write(files, "old", "box.stp")
    one = _doc(files)
    one.compile("D", export_format="html")
    assert _shown(one) == ("old", RED)
    _write(files, "new", "box.stp", "box.glb")
    ada.error = "no graphics driver"
    message = _error(one)
    assert "there is no box.png beside it" in message and "no graphics driver" in message
    assert not list((one.build_dir / "assets").rglob("*.png"))


def test_no_picture_and_no_ada_is_an_error(files, no_ada):
    _write(files, "new", "box.stp", "box.glb")
    message = _error(_doc(files))
    assert "there is no box.png beside it" in message and "ada-py is not installed" in message


def test_without_chromium_the_figure_gets_the_default_poster(files, ada, caplog):
    _write(files, "new", "box.stp", "box.glb")
    _figures(files, "source_inp: files/box.stp\nrenderer: chromium")
    one = _doc(files)
    one.compile("D", export_format="html")
    assert _shown(one) == ("new", GREEN)
    assert "no browser" in caplog.text


def test_a_ready_made_picture_with_another_camera_is_a_warning(files, no_ada, caplog):
    _write(files, "new", "box.stp", "box.glb", "box.png")
    _figures(files, "source_inp: files/box.stp", "source_inp: files/box.stp\ncamera_pos: top")
    _doc(files).compile("D", export_format="html")
    assert "cad_model_file_2: box.png is used as it is, not drawn from 'top'" in caplog.text
    assert "cad_model_file_1: box.png is used" not in caplog.text


def _record_glb(*paths, **env):
    command = [sys.executable, "-m", "paradoc.cli_app", "record-glb", *map(str, paths)]
    env = {**os.environ, "PYTHONPATH": str(Path(paradoc.__file__).parents[1]), **env}
    return subprocess.run(command, capture_output=True, env=env)


def test_the_command_writes_the_record(files):
    names = ["my b\u00f8x \u0142.stp", "my b\u00f8x \u0142.glb"]
    _write(files, "new", *names)
    result = _record_glb(files / names[0], PYTHONIOENCODING="cp1252")  # has no \u0142
    assert result.returncode == 0, result.stderr
    lines = (files / "my b\u00f8x \u0142.glb.sha256").read_text(encoding="utf-8").splitlines()
    assert [line.split("  ", 1)[1] for line in lines] == names


@pytest.mark.parametrize("given, reason", [("box.stp", b"box.glb"), ("box.glb", b"give the STEP or IFC file")])
def test_the_command_says_why_it_writes_no_record(files, given, reason):
    _write(files, "new", given)
    result = _record_glb(files / given)
    assert result.returncode == 1 and reason in result.stderr
    assert b"Traceback" not in result.stderr
    assert [path.name for path in files.iterdir()] == [given]


def test_the_model_of_the_sample_document_belongs_to_its_source(files_dir):
    source = files_dir / "doc_figure_sources" / "files" / "cad.stp"
    if not source.is_file():
        pytest.skip("needs the source checkout: files/")
    assert record_mismatches(source) == {}
