"""Properties of the repository's locked pixi environments that the solver does not guarantee."""

import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _first_output(exe: str) -> str:
    return subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def test_pandoc_crossref_was_built_with_the_pandoc_it_runs_with():
    # Only pixi.lock is ours to keep consistent. Elsewhere (a package build, a user's own
    # environment) the versions are whatever got resolved there. "Locked" means: the running
    # interpreter is one of this checkout's pixi environments, and both tools come from it.
    env = pathlib.Path(sys.prefix).resolve()
    if env.parent != ROOT / ".pixi" / "envs":
        pytest.skip("not running in one of this checkout's pixi environments")
    tools = [shutil.which(name) for name in ("pandoc", "pandoc-crossref")]
    if not all(tool and pathlib.Path(tool).resolve().is_relative_to(env) for tool in tools):
        pytest.skip("pandoc and pandoc-crossref on PATH are not this environment's (is it activated?)")

    pandoc, crossref = (_first_output(tool) for tool in tools)
    runs_with = pandoc.split()[1]
    built_with = re.search(r"built with Pandoc v([\d.]+\d)", crossref).group(1)
    assert built_with == runs_with, "pin pandoc in pixi.toml to the version pandoc-crossref was built with"
