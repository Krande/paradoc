"""A web export prepares the document once, and publishes what preparing it twice did."""

import hashlib
import json
import shutil
from typing import Literal

import pandas as pd
import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.db import dataframe_to_plot_data, dataframe_to_table_data
from paradoc.figure_sources.filters.base import (
    _REGISTRY,
    FigureSourceFilter,
    RenderResult,
)
from paradoc.figure_sources.models import (
    _SPEC_REGISTRY,
    BaseFigureSource,
    register_spec,
)

SOURCE = "test_only_prepare_once"

MAIN = """# First {#sec:first}

See [@tbl:load], [@tbl:load_1], [@fig:wave], [@fig:wave_1], [@fig:test_only_prepare_once_1], [@eq:sum] and [@sec:second].

${ load }

${ load(sort_by="b") }

${ wave }

${ wave(width=300, height=200) }

The factor is ${ factor:.2f }.

$$ a = b + c $$ {#eq:sum}

# Second {#sec:second}

<!-- paradoc:figure
figure_source: test_only_prepare_once
figure_title: A solid
-->

![A picture](images/pic.png){#fig:pic}
"""

APP = "# Extra {#sec:extra}\n\n${ load }\n\nBack to [@fig:pic] and [@tbl:load_2].\n"


class _Spec(BaseFigureSource):
    figure_source: Literal["test_only_prepare_once"] = SOURCE
    figure_title: str
    camera_pos: str = "iso_3"


class _Filter(FigureSourceFilter):
    figure_source = SOURCE

    def render(self, spec, *, key):
        out = self.bundle_root / "assets" / "3d"
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{key}.glb").write_bytes(b"made-up glb")
        Image.new("RGB", (4, 4), "green").save(out / f"{key}.png")
        return RenderResult(
            png_path=f"assets/3d/{key}.png",
            glb_path=f"assets/3d/{key}.glb",
            glb_sha256=hashlib.sha256(b"made-up glb").hexdigest(),
            glb_size=11,
            caption=spec.figure_title,
            camera_pos=spec.camera_pos,
            source_type=SOURCE,
            metadata={},
        )


@pytest.fixture(autouse=True)
def _made_up_renderers(monkeypatch):
    def write_images(fig, file, format, width, height):  # no browser needed
        for path, w, h in zip(file, width, height):
            Image.new("RGB", (w, h), "blue").save(path)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    register_spec(SOURCE, _Spec)
    _REGISTRY[SOURCE] = _Filter
    yield
    _SPEC_REGISTRY.pop(SOURCE, None)
    _REGISTRY.pop(SOURCE, None)


def _source(tmp_path):
    src = tmp_path / "doc"
    (src / "00-main" / "images").mkdir(parents=True)
    (src / "01-app").mkdir()
    Image.new("RGB", (4, 4), "red").save(src / "00-main" / "images" / "pic.png")
    (src / "00-main" / "main.md").write_text(MAIN, encoding="utf-8")
    (src / "01-app" / "app.md").write_text(APP, encoding="utf-8")
    return src


def _one(src, work_dir) -> OneDoc:
    one = OneDoc(src, work_dir=work_dir)
    df = pd.DataFrame({"a": [1, 2, 3], "b": [30, 10, 20]})
    one.db_manager.add_table(dataframe_to_table_data(key="load", df=df, caption="Load"))
    one.db_manager.add_plot(dataframe_to_plot_data(key="wave", df=df, plot_type="line", caption="Wave"))
    one.variables["factor"] = 1.5
    return one


def _prepare(one):
    one._prep_compilation()
    one._perform_variable_substitution()


def _bundle(root) -> dict:
    """Every file's content by path, without the time of the export."""
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    manifest = json.loads(files["manifest.json"])
    del manifest["published_at"]
    files["manifest.json"] = manifest
    listing = json.loads(files["manifest_files.json"])
    for entry in listing["files"]:
        if entry["rel_path"] == "manifest.json":
            del entry["size"]
    files["manifest_files.json"] = listing
    return files


def test_static_export_prepares_once(tmp_path, monkeypatch):
    calls = []
    for name in ("_prep_compilation", "_perform_variable_substitution"):
        original = getattr(OneDoc, name)
        monkeypatch.setattr(
            OneDoc, name, lambda self, *a, _name=name, _f=original, **k: (calls.append(_name), _f(self, *a, **k))[1]
        )
    assert _one(_source(tmp_path), tmp_path / "work").export_static(tmp_path / "site")
    assert calls == ["_prep_compilation", "_perform_variable_substitution"]


def test_static_export_equals_that_of_a_document_prepared_twice(tmp_path):
    src = _source(tmp_path)
    # In one work directory, one after the other: the sections name it.
    once = _one(src, tmp_path / "work")
    assert once.export_static(tmp_path / "site_once")
    once.db_manager.close()
    shutil.rmtree(tmp_path / "work")
    twice = _one(src, tmp_path / "work")
    _prepare(twice)
    assert twice.export_static(tmp_path / "site_twice")
    assert not twice.build_errors

    got, expected = _bundle(tmp_path / "site_once"), _bundle(tmp_path / "site_twice")
    assert sorted(got) == sorted(expected)
    assert [name for name in got if got[name] != expected[name]] == []

    text = "".join(v.decode("utf-8") for k, v in got.items() if k.startswith("sections/"))
    for label in ("tbl:load", "tbl:load_1", "tbl:load_2", "fig:wave_1", f"fig:{SOURCE}_1"):
        assert f'"{label}"' in text
    assert "??" not in text and "${" not in text
