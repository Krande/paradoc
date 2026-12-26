"""The 3D rows of a document built again are those of the figure blocks it has then."""

import pytest

from paradoc import OneDoc
from paradoc.db import DbManager
from paradoc.figure_sources import filters
from paradoc.figure_sources.filters.base import RenderResult
from paradoc.filters import Filter, attr

BLOCK = "<!-- paradoc:figure\nfigure_source: cad_model_file\nfigure_title: Block\nsource_inp: x.stp\n-->"
KEYS = ["cad_model_file_1", "cad_model_file_2"]


class _Block:
    def __init__(self, bundle_root, **kwargs):
        self.assets = bundle_root / "assets" / "3d"

    def render(self, spec, *, key):
        self.assets.mkdir(parents=True, exist_ok=True)
        for suffix in ("glb", "png"):
            (self.assets / f"{key}.{suffix}").write_bytes(b"made up")
        return RenderResult(
            glb_path=f"assets/3d/{key}.glb",
            png_path=f"assets/3d/{key}.png",
            glb_sha256="0",
            glb_size=7,
            camera_pos="iso_3",
            caption=key,
            source_type="cad_model_file",
            metadata={},
        )


class _Store(Filter):
    def __init__(self, one):
        super().__init__("store")
        self.one = one

    @attr
    def value(self) -> int:
        self.one.variables["late"] = "stored"
        return 3


@pytest.mark.parametrize("fmt", ["html", "docx"])
def test_rows_follow_the_figure_blocks_of_each_build(tmp_path, monkeypatch, fmt):
    monkeypatch.setattr(filters, "get_filter_for", lambda name: _Block)
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    first, second = main / "a.md", main / "b.md"
    first.write_text(f"# A\n\n${{ late }}\n\n{BLOCK}\n", encoding="utf-8")
    second.write_text(f"# B\n\n{BLOCK}\n\n${{ store.value }}\n", encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    one.add_filter(_Store(one))

    def rows():
        """In the database the document reads, and in the copy of the web bundle."""
        one.compile("out", export_format=fmt, update_docx_with_com=False)
        assert "stored" in one.md_files_main[0].read_built_file()
        with DbManager(one.build_dir / "paradoc.sqlite") as bundle:
            return sorted(one.db_manager.list_three_d()), sorted(bundle.list_three_d())

    assert rows() == (KEYS, KEYS)
    assert rows() == (KEYS, KEYS)
    second.write_text("# B\n\n${ store.value }\n", encoding="utf-8")
    assert rows() == (KEYS[:1], KEYS[:1])
    first.write_text("# A\n\n${ late }\n", encoding="utf-8")
    assert rows() == ([], [])
