"""The README's CLI section describes commands and options that exist."""

import pathlib
import re

from typer.testing import CliRunner

from paradoc.cli_app import app

README = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def _help(*args):
    result = CliRunner().invoke(app, [*args, "--help"])
    assert result.exit_code == 0, result.output
    return result.output


def test_readme_commands_exist():
    section = README[README.index("### Cli usage") : README.index("### Usage as a python module")]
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
            assert opt in help_text.replace(
                "\u2502", " "
            ), f"`{line}`: {opt} is not an option of `paradoc {' '.join(path)}`"


def test_bind_filters_help_says_when_it_applies():
    text = " ".join(_help("build").split())
    assert "--bind-filters" in text and "With --no-compile" in text.replace("│", "")
