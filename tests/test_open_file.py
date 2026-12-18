import warnings

import pytest

from paradoc import open_file as of


@pytest.mark.parametrize(
    "system,expected",
    [
        ("Linux", ["xdg-open", "x.pdf"]),
        ("Darwin", ["open", "x.pdf"]),
        ("Windows", None),
        ("FreeBSD", ["xdg-open", "x.pdf"]),
    ],
)
def test_open_command_per_platform(system, expected):
    assert of.open_command("x.pdf", system) == expected


def test_open_file_launches_the_platform_opener(monkeypatch, tmp_path):
    launched = []
    monkeypatch.setattr(of.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(of.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd))
    assert of.open_file(tmp_path / "a.docx", "Darwin") is True
    assert launched == [["open", str(tmp_path / "a.docx")]]


def test_open_file_windows_uses_startfile(monkeypatch, tmp_path):
    started = []
    monkeypatch.setattr(of.os, "startfile", started.append, raising=False)
    assert of.open_file(tmp_path / "a.docx", "Windows") is True
    assert started == [tmp_path / "a.docx"]


def test_html_falls_back_to_webbrowser_without_an_opener(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(of.shutil, "which", lambda name: None)
    monkeypatch.setattr(of.webbrowser, "open", lambda url: opened.append(url) or True)
    assert of.open_file(tmp_path / "a.html", "Linux") is True
    assert opened and opened[0].startswith("file://")


def test_no_opener_is_a_warning_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(of.shutil, "which", lambda name: None)
    assert of.open_file(tmp_path / "a.pdf", "Linux") is False


def test_compile_send_to_frontend_is_deprecated(tmp_path):
    from paradoc import OneDoc

    d = tmp_path / "doc"
    (d / "00-main").mkdir(parents=True)
    (d / "00-main" / "t.md").write_text("# T\n")
    one = OneDoc(d, work_dir=tmp_path / "work")
    with pytest.warns(DeprecationWarning, match="send_to_frontend"):
        one.compile("D", export_format="html", send_to_frontend=True)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        one.compile("D", export_format="html")


def test_compile_auto_open_uses_open_file(tmp_path, monkeypatch):
    from paradoc import OneDoc

    d = tmp_path / "doc"
    (d / "00-main").mkdir(parents=True)
    (d / "00-main" / "t.md").write_text("# T\n")
    seen = []
    monkeypatch.setattr(of, "open_file", lambda p, system=None: seen.append(p) or True)
    OneDoc(d, work_dir=tmp_path / "work").compile("D", export_format="html", auto_open=True)
    assert [p.name for p in seen] == ["D.html"]
