"""A failed PDF engine is reported with its real error on the first line."""

import os
import shutil

import pytest

from paradoc import OneDoc
from paradoc.io.pdf.exporter import describe_engine_failure

PREFIX = 'Pandoc died with exitcode "43" during conversion: '


@pytest.mark.parametrize(
    "engine, output, summary",
    [
        pytest.param(
            "/env/bin/xelatex",
            "[WARNING] Something minor\nError producing PDF.\n! Undefined control sequence.\n"
            "<argument> \\nosuchmacro\nl.53 \\nosuchmacro\n\n! Emergency stop.\nl.99 x\n",
            "! Undefined control sequence. l.53 \\nosuchmacro",
            id="latex",
        ),
        pytest.param(
            "/env/bin/tectonic",
            "warning: a box is overfull\nerror: texput.tex:5: something broke\n"
            "error: halted on potentially-recoverable error as specified\n",
            "error: texput.tex:5: something broke",
            id="tectonic-error",
        ),
        pytest.param(
            "/env/bin/tectonic",
            "error: could not open the bundle\ncaused by: connection refused\n",
            "error: could not open the bundle caused by: connection refused",
            id="tectonic-cause",
        ),
        pytest.param(
            "/env/bin/tectonic",
            "warning: something minor\nthread 'main' (12) panicked at src/made_up.rs:1:2:\n"
            "called `Result::unwrap()` on an `Err` value: no bundle\n"
            "note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace\nError producing PDF.\n",
            "panic: called `Result::unwrap()` on an `Err` value: no bundle",
            id="rust-panic",
        ),
        pytest.param(
            "xelatex",
            "xelatex: a made-up notice\nSorry, but the required package madeup could not be installed.\n"
            "Error producing PDF.\n",
            "Sorry, but the required package madeup could not be installed.",
            id="miktex-install",
        ),
        pytest.param(
            "xelatex",
            "starting\nxelatex: I can't find the format file `madeup.fmt'!\nstopping\n",
            "xelatex: I can't find the format file `madeup.fmt'!",
            id="miktex-find",
        ),
        pytest.param(
            "lualatex",
            "[WARNING] file x not found\nfirst line\nsecond line\nlast line\n\n"
            "WARNING: made-up warning\nError producing PDF.\n",
            "second line last line",
            id="unrecognised",
        ),
        pytest.param("pdflatex", "", "no output", id="silent"),
    ],
)
def test_first_line_names_the_engine_and_the_error(engine, output, summary):
    name = engine.rsplit("/", 1)[-1]
    message = describe_engine_failure(engine, PREFIX + output)
    assert message.splitlines()[0] == f"PDF engine {name} failed: {summary}"
    assert message.endswith("\n\n" + PREFIX + output)  # nothing is hidden


@pytest.mark.skipif(not (shutil.which("pandoc") and shutil.which("pandoc-crossref")), reason="needs pandoc")
def test_export_reports_the_error_of_a_failing_engine(tmp_path, monkeypatch):
    # pandoc only drives engines it knows by name, so the fake one is called tectonic.
    if os.name == "nt":
        engine = tmp_path / "tectonic.cmd"
        engine.write_text("@echo off\necho warning: minor 1>&2\necho error: made-up failure 1>&2\nexit /b 1\n")
    else:
        engine = tmp_path / "tectonic"
        engine.write_text("#!/bin/sh\necho 'warning: minor' >&2\necho 'error: made-up failure' >&2\nexit 1\n")
        engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))

    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work", create_dirs=True)
    (one.source_dir / "00-main" / "main.md").write_text("# A heading\n\nSome text.\n", encoding="utf-8")

    with pytest.raises(RuntimeError) as info:
        one.compile("report", export_format="pdf")

    assert str(info.value).splitlines()[0] == "PDF engine tectonic failed: error: made-up failure"
    assert "warning: minor" in str(info.value)
    assert str(info.value.__cause__).startswith(PREFIX)
