"""CADModelFileFilter: camera_pos frames the poster; an unknown preset is an error."""

from __future__ import annotations

import sys
import types

import pytest
from PIL import Image, ImageDraw

from paradoc.camera import BUILTIN_PRESETS
from paradoc.figure_sources.filters.cad_model_file import CADModelFileFilter
from paradoc.figure_sources.models import CADModelFile


class _FakeAssembly:
    def to_gltf(self, path):
        path.write_bytes(b"glb")


@pytest.fixture
def fake_ada(monkeypatch):
    """A stand-in for ada-py that records the preset the poster is rendered with."""
    calls = []

    def glb_to_image(glb, *, backend="auto", preset=None, **kwargs):
        calls.append({"backend": backend, "preset": preset})
        return Image.new("RGB", (4, 4))

    ada = types.ModuleType("ada")
    ada.from_step = lambda p: _FakeAssembly()
    offscreen = types.ModuleType("ada.visit.rendering.offscreen")
    offscreen.glb_to_image = glb_to_image
    for name, mod in {
        "ada": ada,
        "ada.visit": types.ModuleType("ada.visit"),
        "ada.visit.rendering": types.ModuleType("ada.visit.rendering"),
        "ada.visit.rendering.offscreen": offscreen,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return calls


def _spec(tmp_path, camera_pos, renderer="pygfx"):
    step = tmp_path / "part.step"
    step.write_text("ISO-10303-21;")
    return CADModelFile(
        figure_source="cad_model_file",
        figure_title="Part",
        source_inp=str(step),
        camera_pos=camera_pos,
        renderer=renderer,
    )


def test_camera_pos_frames_the_poster(tmp_path, fake_ada):
    flt = CADModelFileFilter(bundle_root=tmp_path / "bundle", doc_root=tmp_path)
    flt.render(_spec(tmp_path, "top"), key="k")
    (call,) = fake_ada
    assert call["preset"] == BUILTIN_PRESETS["top"].model_dump(exclude={"name"})
    assert call["preset"]["elevation_deg"] == pytest.approx(89.9)
    assert (tmp_path / "bundle" / "assets" / "3d" / "k.png").is_file()


def test_custom_preset_from_paradoc_toml(tmp_path, fake_ada):
    (tmp_path / "paradoc.toml").write_text("[cameras.custom.detail]\nazimuth_deg = 10\nelevation_deg = 5\n")
    flt = CADModelFileFilter(bundle_root=tmp_path / "bundle", doc_root=tmp_path)
    flt.render(_spec(tmp_path, "detail"), key="k")
    assert fake_ada[0]["preset"]["azimuth_deg"] == 10


def test_unknown_preset_is_an_error_naming_the_valid_ones(tmp_path, fake_ada):
    flt = CADModelFileFilter(bundle_root=tmp_path / "bundle", doc_root=tmp_path)
    with pytest.raises(ValueError) as info:
        flt.render(_spec(tmp_path, "isometric"), key="k")
    msg = str(info.value)
    assert "isometric" in msg
    assert all(name in msg for name in BUILTIN_PRESETS)
    assert fake_ada == []  # nothing was rendered


def _viewer_picture(*, background, model):
    """A screenshot of the viewer: its buttons in the top left corner, with or without a model."""
    image = Image.new("RGBA", (640, 480), background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((6, 6, 38, 38), fill="blue")
    draw.rectangle((44, 6, 76, 38), fill="blue")
    if model:  # an open frame: nothing in the very middle of the picture
        draw.rectangle((150, 90, 490, 390), outline="grey", width=3)
    return image


@pytest.fixture
def chromium_picture(monkeypatch, fake_ada):
    """Sets the picture that the stand-in's chromium renderer returns."""
    module = types.ModuleType("ada.visit.rendering.chromium_offscreen_utils")
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def use(image):
        module.glb_to_image_via_browser = lambda glb, *, embed_bundle=None, preset=None: image

    return use


@pytest.mark.parametrize("background", ["white", "black"])
def test_chromium_picture_without_the_model_is_an_error(tmp_path, chromium_picture, background):
    chromium_picture(_viewer_picture(background=background, model=False))
    flt = CADModelFileFilter(bundle_root=tmp_path / "bundle", doc_root=tmp_path)
    with pytest.raises(RuntimeError, match="without the model"):
        flt.render(_spec(tmp_path, "iso_3", "chromium"), key="k")
    assert not (tmp_path / "bundle" / "assets" / "3d" / "k.png").exists()


def test_chromium_picture_with_a_model_is_the_poster(tmp_path, chromium_picture):
    chromium_picture(_viewer_picture(background="white", model=True))
    flt = CADModelFileFilter(bundle_root=tmp_path / "bundle", doc_root=tmp_path)
    flt.render(_spec(tmp_path, "iso_3", "chromium"), key="k")
    assert (tmp_path / "bundle" / "assets" / "3d" / "k.png").is_file()
