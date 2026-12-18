"""The README's CLI section describes commands and options that exist."""

import pathlib
import re

import pytest
from typer.testing import CliRunner

from paradoc.cli_app import app

README_PATH = pathlib.Path(__file__).resolve().parents[1] / "README.md"


def _readme() -> str:
    if not README_PATH.is_file():
        pytest.skip("needs the source checkout: README.md")
    return README_PATH.read_text(encoding="utf-8")


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_BOX = re.compile("[\u2500-\u257f]")


def _help(*args):
    """The plain text of ``paradoc <args> --help``: no colours, no box drawing, one line of words.

    Rich colours the help (even inside option names) on CI and wraps it to the terminal width, so the
    output is rendered wide and without colour, and anything left over is stripped.
    """
    env = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}
    result = CliRunner().invoke(app, [*args, "--help"], env=env)
    assert result.exit_code == 0, result.output
    return " ".join(_BOX.sub(" ", _ANSI.sub("", result.output)).split())


def test_readme_commands_exist():
    readme = _readme()
    section = readme[readme.index("### Cli usage") : readme.index("### Usage as a python module")]
    for line in re.findall(r"^(paradoc [^\n]+)$", section, flags=re.M):
        words = line.split()
        # Positional arguments and options start after the command path.
        path = []
        for w in words[1:]:
            if w.startswith("-") or w in (".", "my-doc"):
                break
            path.append(w)
        help_text = _help(*path)
        for opt in re.findall(r"--[a-z-]+", line):
            assert opt in help_text, f"`{line}`: {opt} is not an option of `paradoc {' '.join(path)}`"


def test_bind_filters_help_says_when_it_applies():
    text = _help("build")
    assert "--bind-filters" in text and "With --no-compile" in text
