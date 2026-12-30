"""A web export that lost something does not report success, also to a caller that ignores what it returns."""

import pytest
from typer.testing import CliRunner

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.io.ast.exporter import ASTExporter
from paradoc.tasks.cli import app
from paradoc.tasks.orchestrator import build_document

BROKEN_BLOCK = "<!-- paradoc:figure\nfigure_source: no_such_source\n-->\n"


def _source(tmp_path, text="# A\n\nText.\n"):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    return main.parent


def _one(tmp_path, text="# A\n\nText.\n") -> OneDoc:
    return OneDoc(_source(tmp_path, text), work_dir=tmp_path / "work")


def _break(monkeypatch, method: str) -> None:
    def fail(*args, **kwargs):
        raise OSError("made up")

    monkeypatch.setattr(ASTExporter, method, fail)


def test_export_static_fails_for_a_failed_block_once_the_site_is_written(tmp_path):
    one = _one(tmp_path, f"# A\n\n{BROKEN_BLOCK}\n${{ nme }}\n")

    with pytest.raises(BuildFailed) as info:
        one.export_static(tmp_path / "site", include_frontend=False)

    assert [e.kind for e in info.value.errors] == ["figure-source block", "reference"]
    assert (tmp_path / "site" / "manifest.json").is_file()


def test_export_static_fails_with_the_reason_it_could_not_write(tmp_path, monkeypatch):
    _break(monkeypatch, "slice_sections")
    with pytest.raises(BuildFailed, match="web bundle 'site': not written: OSError: made up"):
        _one(tmp_path).export_static(tmp_path / "site", include_frontend=False)


@pytest.mark.parametrize("bad", ["not = [toml", "[cameras.custom]\nnear = 1\n"])
def test_unreadable_camera_presets_fail_both_exports(tmp_path, bad):
    one = _one(tmp_path)
    (one.source_dir / "paradoc.toml").write_text(bad, encoding="utf-8")

    with pytest.raises(BuildFailed) as static:
        one.export_static(tmp_path / "site")
    with pytest.raises(BuildFailed) as compiled:
        one.compile("out", export_format="html")

    assert [e.name for e in static.value.errors] == ["assets/presets.json"]
    assert compiled.value.errors == static.value.errors
    assert (tmp_path / "site" / "index.html").is_file()
    assert (one.dist_dir / "out.html").is_file()


def test_a_failed_web_bundle_fails_compile_once_the_output_is_written(tmp_path, monkeypatch):
    _break(monkeypatch, "slice_sections")
    one = _one(tmp_path, "# A\n\n${ nme }\n")

    with pytest.raises(BuildFailed) as info:
        one.compile("out", export_format="html")

    assert [(e.kind, e.name) for e in info.value.errors] == [("reference", "${ nme }"), ("web bundle", "static")]
    assert (one.dist_dir / "out.html").is_file()


def _task_doc(tmp_path, outputs: str, text: str):
    src = _source(tmp_path, text)
    (src / "tasks.py").write_text(
        "from paradoc.tasks import task\n\n\n@task\ndef one_task():\n    return 1\n", encoding="utf-8"
    )
    (src / "paradoc.toml").write_text(f"[build.default]\noutputs = {outputs}\n", encoding="utf-8")
    return src


def test_a_build_lists_what_several_outputs_lost_once(tmp_path):
    src = _task_doc(tmp_path, '["static", "html", "docx"]', "# A\n\n${ nme }\n")

    with pytest.raises(BuildFailed) as info:
        build_document(src, work_dir=tmp_path / "work", no_cache=True)

    assert [e.name for e in info.value.errors] == ["${ nme }"]
    assert (src / "static_output" / "index.html").is_file()
    assert {f.name for f in (tmp_path / "work" / "_dist").glob("doc.*")} == {"doc.html", "doc.docx"}


def test_a_caller_can_ask_for_the_result_of_a_failed_static_build(tmp_path):
    src = _task_doc(tmp_path, '["static"]', "# A\n\n${ nme }\n")
    _, one = build_document(src, work_dir=tmp_path / "work", no_cache=True, fail_on_block_errors=False)
    assert [e.name for e in one.build_errors] == ["${ nme }"]


def test_the_command_line_exits_with_1(tmp_path):
    src = _task_doc(tmp_path, '["static"]', "# A\n\nText.\n")
    args = ["build", str(src), "--work-dir", str(tmp_path / "work"), "--no-cache"]
    assert CliRunner().invoke(app, args).exit_code == 0

    (src / "00-main" / "main.md").write_text("# A\n\n${ nme }\n", encoding="utf-8")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1 and "${ nme }" in result.output
