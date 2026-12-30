"""CADModelFileFilter with the real ada-py: a STEP and an IFC file become a picture of their model.

Runs where ada-py is installed (the `dev` environment); the other test files use a stand-in for it.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

from paradoc.figure_sources.filters.cad_model_file import CADModelFileFilter
from paradoc.figure_sources.models import CADModelFile

# PARADOC_TEST_REQUIRE_ADA is set in CI where ada-py is installed: if it is missing there, these tests
# fail instead of skipping unnoticed. PARADOC_TEST_REQUIRE_IMPORTS (see tests/conftest.py) can't say
# that: it is also set for an environment that has no ada-py.
pytestmark = [
    pytest.mark.skipif(
        importlib.util.find_spec("ada") is None and not os.environ.get("PARADOC_TEST_REQUIRE_ADA"),
        reason="ada-py is not installed",
    ),
    pytest.mark.skipif(sys.platform == "darwin", reason="conda-forge has no ada-cpp with a renderer for osx-64"),
]


@pytest.fixture(autouse=True)
def software_vulkan(monkeypatch):
    """On Linux, draw with the software Vulkan driver of Playwright's Chromium, if there is one.

    A machine without a graphics card often has no Vulkan driver. Without either, the test fails with
    the renderer's own message.
    """
    if not sys.platform.startswith("linux") or os.environ.get("VK_DRIVER_FILES"):
        return
    browsers = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    drivers = sorted(browsers.glob("chromium*/*/vk_swiftshader_icd.json"))
    if drivers:
        monkeypatch.setenv("VK_DRIVER_FILES", str(drivers[-1]))


@pytest.fixture(params=["step", "ifc"])
def model_file(request, tmp_path):
    """A 1 x 2 x 3 m box as a STEP or an IFC file, alone in its folder."""
    import ada

    model = ada.Assembly("model") / (ada.Part("part") / ada.PrimBox("box", (0, 0, 0), (1, 2, 3)))
    path = tmp_path / "source" / f"box.{request.param}"
    path.parent.mkdir()
    if request.param == "step":
        model.to_stp(path)
    else:
        model.to_ifc(path)
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    return path


def _render(model_file, tmp_path, renderer):
    spec = CADModelFile(
        figure_source="cad_model_file",
        figure_title="Box",
        source_inp=str(model_file),
        camera_pos="iso_3",
        renderer=renderer,
    )
    bundle = tmp_path / "bundle"
    CADModelFileFilter(bundle_root=bundle, doc_root=tmp_path).render(spec, key="box")
    return bundle / "assets" / "3d" / "box.png"


def _model_share(png):
    """The share of the picture's middle (half its width and height) that isn't background."""
    from PIL import Image, ImageChops

    image = Image.open(png).convert("RGBA")
    # Over a colour of its own: the background can be transparent.
    image = Image.alpha_composite(Image.new("RGBA", image.size, "magenta"), image).convert("RGB")
    w, h = image.size
    background = Image.new("RGB", image.size, image.getpixel((w - 1, h - 1)))
    middle = ImageChops.difference(image, background).crop((w // 4, h // 4, w * 3 // 4, h * 3 // 4))
    differs = middle.convert("L").point(lambda v: 255 if v > 10 else 0)
    return differs.histogram()[255] / (differs.width * differs.height)


def test_poster_shows_the_model(model_file, tmp_path):
    share = _model_share(_render(model_file, tmp_path, "pygfx"))
    assert 0.4 < share < 0.95


def test_chromium_poster_shows_the_model_or_is_an_error(model_file, tmp_path):
    pytest.importorskip("playwright")
    try:
        png = _render(model_file, tmp_path, "chromium")
    except RuntimeError as exc:  # what this machine's Chromium can draw decides which one it is
        assert "adapter" in str(exc) or "without the model" in str(exc)
        return
    assert 0.4 < _model_share(png) < 0.95
