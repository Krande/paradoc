"""A 3D model that the document shows and that is not in the static site fails the export once it is written."""

import pytest

from paradoc import OneDoc
from paradoc.db.models import ThreeDData
from paradoc.exceptions import BuildFailed

SHOWN = "# A\n\n![Model](images/a.png){#fig:m data-3d-key=m}\n"


def _doc(tmp_path, text: str = SHOWN) -> OneDoc:
    images = tmp_path / "doc" / "00-main" / "images"
    images.mkdir(parents=True)
    (images / "a.png").write_bytes(b"picture")
    (images.parent / "main.md").write_text(text, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


def _store(one, key="m", files=("m.glb",), glb_path=None, **row) -> None:
    folder = one.source_dir.parent / "models" / key
    folder.mkdir(parents=True)
    for name in files:
        (folder / name).write_bytes(b"content")
    glb_path = glb_path or f"models/{key}/{key}.glb"
    one.db_manager.add_three_d(
        ThreeDData(**{"key": key, "glb_path": glb_path, "source_type": "x", "sha256": "0", "size": 7, **row})
    )


def _errors(one, tmp_path) -> list[str]:
    errors = []
    try:
        one.export_static(tmp_path / "site")
    except BuildFailed as exc:
        errors = [e.describe() for e in exc.errors]
    assert (tmp_path / "site" / "index.html").is_file()
    assert not any(str(tmp_path) in e for e in errors)
    return errors


@pytest.mark.parametrize("files", [("m.glb",), ("m.glb", "m.png")], ids=["no picture", "picture"])
def test_a_model_that_is_there_is_no_error(tmp_path, files):
    one = _doc(tmp_path)
    _store(one, files=files, metadata={"image_path": "models/none.png"})
    assert _errors(one, tmp_path) == []
    assert (tmp_path / "site" / "assets" / "3d" / "m.glb").is_file()


def test_a_model_without_its_file(tmp_path):
    one = _doc(tmp_path)
    _store(one, files=())
    (error,) = _errors(one, tmp_path)
    assert error.startswith("web bundle 'assets/3d/m.glb': not written: the 3D model 'm' is shown in the document")
    assert "'models/m/m.glb' was not found" in error and "correct the stored path" in error


def test_a_model_that_is_not_stored(tmp_path):
    (error,) = _errors(_doc(tmp_path), tmp_path)
    assert "'m'" in error and "no model is stored under this key" in error


@pytest.mark.parametrize("method", ["list_three_d", "get_three_d"])
def test_stored_models_that_can_not_be_read(tmp_path, monkeypatch, method):
    one = _doc(tmp_path)
    _store(one)

    def fail(*args):
        raise OSError("made up")

    monkeypatch.setattr(one.db_manager, method, fail)
    (error,) = _errors(one, tmp_path)
    assert "'m'" in error and "can't be read: OSError: made up" in error


def test_a_row_without_data(tmp_path, monkeypatch):
    one = _doc(tmp_path)
    _store(one)
    monkeypatch.setattr(one.db_manager, "get_three_d", lambda key: None)
    (error,) = _errors(one, tmp_path)
    assert "its stored data is empty" in error


@pytest.mark.parametrize("name", ["m.glb", "m.png"], ids=["model", "picture"])
def test_a_file_that_can_not_be_copied(tmp_path, name):
    one = _doc(tmp_path)
    _store(one, files={"m.glb", "m.png"} - {name})
    (one.source_dir.parent / "models" / "m" / name).mkdir()
    (error,) = _errors(one, tmp_path)
    assert error.startswith(f"web bundle 'assets/3d/{name}': not written: the 3D model 'm'")
    assert f"'models/m/{name}' can't be copied: " in error


def test_a_results_folder_that_can_not_be_copied(tmp_path):
    one = _doc(tmp_path)
    _store(one, files=("m.glb", "fea.manifest.json"), source_type="fea_artefact_bundle")
    try:
        (one.source_dir.parent / "models" / "m" / "fea.x.bin").symlink_to("none.bin")
    except OSError:
        pytest.skip("no symbolic links here")
    (error,) = _errors(one, tmp_path)
    assert error.startswith("web bundle 'assets/3d/m': not written: the 3D model 'm'")
    assert "'models/m' can't be copied: Error: fea.x.bin" in error


@pytest.mark.parametrize(
    "text",
    [
        "# A\n\nText.\n",
        "# A\n\n`{data-3d-key=m}`\n",
        # The reader shows a model for a figure only, not for an image in a line of text.
        "# A\n\nText ![Model](images/a.png){data-3d-key=m} here.\n",
    ],
)
def test_a_model_that_nothing_shows_is_only_logged(tmp_path, caplog, text):
    one = _doc(tmp_path, text)
    _store(one, files=())
    assert _errors(one, tmp_path) == []
    assert "3d asset 'm'" in caplog.text


def test_a_figure_in_another_block_shows_its_model(tmp_path):
    first, second = (f"![Model {k}](images/a.png){{#fig:{k} data-3d-key={k}}}" for k in "mn")
    one = _doc(tmp_path, f"# A\n\n> {first}\n\n# B\n\n- a\n\n  {second}\n")
    errors = _errors(one, tmp_path)
    assert ["'m'" in e for e in errors] == [True, False] and "'n'" in errors[1]


@pytest.mark.parametrize("files, count", [((), 1), (("base.glb", "fea.manifest.json"), 0)])
def test_a_mode_view_needs_the_results_of_another_model(tmp_path, files, count):
    one = _doc(tmp_path)
    metadata = {"fea_bundle_key": "base", "fea_mode_index": 1}
    _store(one, source_type="fea_artefact_bundle_mode_view", metadata=metadata)
    _store(one, "base", files=files, source_type="fea_artefact_bundle")
    errors = _errors(one, tmp_path)
    assert len(errors) == count
    assert all("'assets/3d/base'" in e and "'m'" in e for e in errors)
