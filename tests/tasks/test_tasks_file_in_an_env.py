"""Tasks with `env=` run in a second Python process, which cannot import a document's tasks.py by its name.

The process is a real one. Only `pixi` is replaced, by a program that runs the rest of the command.
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import (
    PixiSubprocessError,
    Runner,
    TaskRegistry,
    discover_tasks,
    reset_default_registry,
)
from paradoc.tasks.cache import TaskCache
from paradoc.tasks.config import build_executor_from_config, load_task_config
from paradoc.tasks.orchestrator import build_document

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for pixi is a shell script")

TOML = '[paradoc]\npixi_toml = "pixi.toml"\n[paradoc.envs]\nother = "other"\n'


@pytest.fixture(autouse=True)
def _second_process(tmp_path: Path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    pixi = folder / "pixi"
    # pixi run --manifest-path <toml> -e <env> python -m ...
    pixi.write_text(f'#!/bin/sh\nshift 6\nexport IN_ENV=yes\nexec "{sys.executable}" "$@"\n')
    pixi.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=os.pathsep)
    monkeypatch.setenv("PYTHONPATH", str(Path(paradoc.__file__).parents[1]))
    monkeypatch.delenv("IN_ENV", raising=False)
    reset_default_registry()
    yield
    reset_default_registry()


def _doc(folder: Path, tasks: str | None, toml: str = TOML) -> Path:
    folder.mkdir()
    (folder / "paradoc.toml").write_text(toml)
    if tasks is not None:
        (folder / "tasks.py").write_text("import os\nfrom paradoc.tasks import task\n" + textwrap.dedent(tasks))
    return folder


def _results(doc: Path) -> dict:
    """Task name -> results."""
    runner, _ = build_document(doc, compile=False, no_cache=True)
    runner.shutdown()
    return {task.name: [runner.result_for(c) for c in runner.cells_for(task)] for task in runner.registry.all_tasks()}


@pytest.mark.parametrize("name", ["doc", "a doc.v2", "dök"])
def test_a_task_of_tasks_py_runs_in_its_env(tmp_path, name):
    doc = _doc(
        tmp_path / name,
        """
        @task
        def here():
            return os.environ.get("IN_ENV")

        @task(env="other")
        def there():
            return os.environ.get("IN_ENV"), __name__, __file__
        """,
    )
    results = _results(doc)
    assert results["here"] == [None]
    assert results["there"] == [("yes", f"_paradoc_tasks_{name}", str(doc / "tasks.py"))]


def test_classes_of_tasks_py_go_there_and_come_back(tmp_path):
    """As the result of the task before it, as an argument, as a result and as an exception."""
    doc = _doc(
        tmp_path / "doc",
        """
        class Length:
            def __init__(self, value):
                self.value = value

        class TooLong(Exception):
            pass

        @task
        def start():
            return Length(1)

        @task(parent=start, env="other", fanout={"more": [Length(2), Length(3)]})
        def total(first, *, more):
            assert type(first) is type(more) is Length
            return Length(first.value + more.value)

        @task(consumes=total)
        def check(totals):
            return [type(each) is Length and each.value for each in totals]
        """,
    )
    assert _results(doc)["check"] == [[3, 4]]

    with (doc / "tasks.py").open("a") as file:
        file.write('\n@task(env="other")\ndef fails():\n    raise TooLong("9 m")\n')
    with pytest.raises(Exception, match="^9 m$") as info:
        _results(doc)
    assert info.type is sys.modules["_paradoc_tasks_doc"].TooLong


def test_a_helper_beside_tasks_py_is_found_there_too(tmp_path, monkeypatch):
    doc = _doc(
        tmp_path / "doc",
        """
        import env_helper

        @task(env="other")
        def number():
            return env_helper.NUMBER, os.environ.get("IN_ENV")
        """,
    )
    (doc / "env_helper.py").write_text("NUMBER = 5\n")
    monkeypatch.syspath_prepend(str(doc))
    monkeypatch.delitem(sys.modules, "env_helper", raising=False)
    assert _results(doc)["number"] == [(5, "yes")]


def test_it_is_loaded_once_and_not_from_a_pyc(tmp_path):
    """A .pyc counts as current for an edit of the same size with the same time."""
    import py_compile

    text = """
        with open(os.path.join(os.path.dirname(__file__), "loads"), "a") as file:
            file.write(os.environ.get("IN_ENV", "no") + ";")

        @task(env="other")
        def number():
            return 111
        """
    doc = _doc(tmp_path / "doc", text)
    file = doc / "tasks.py"
    stat = file.stat()
    py_compile.compile(str(file))
    file.write_text(file.read_text().replace("111", "222"))
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert _results(doc)["number"] == [222]
    assert (doc / "loads").read_text() == "no;yes;"


def test_two_documents_of_one_process(tmp_path):
    """Each process loads the tasks.py of its own document only."""
    runners = []
    for name in ("one", "two"):
        doc = _doc(
            tmp_path / name,
            f"""
            with open(os.path.join(os.path.dirname(__file__), "loads"), "a") as file:
                file.write(os.environ.get("IN_ENV", "no") + ";")

            class Name:
                text = "{name}"

            @task(env="other")
            def make():
                return Name()
            """,
        )
        runners.append(
            Runner(
                discover_tasks(doc_root=doc, registry=TaskRegistry()),
                executor=build_executor_from_config(load_task_config(doc / "paradoc.toml")),
                cache=TaskCache(doc / "cache"),
            )
        )
    for name, runner in zip(("one", "two"), runners):
        ((result,),) = runner.run().values()
        runner.shutdown()
        assert result.text == name
        assert (tmp_path / name / "loads").read_text() == "no;yes;"


def test_a_tasks_py_that_does_not_load_there_says_why(tmp_path):
    doc = _doc(
        tmp_path / "doc",
        """
        if "IN_ENV" in os.environ:
            import no_such_module_there

        @task(env="other")
        def number():
            return 1
        """,
    )
    with pytest.raises(PixiSubprocessError, match="no_such_module_there"):
        _results(doc)


def test_a_task_of_a_listed_module_runs_in_its_env(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "env_listed_tasks.py").write_text(
        "import os\nfrom paradoc.tasks import task\n"
        '@task(env="other")\ndef number():\n    return os.environ.get("IN_ENV")\n'
    )
    monkeypatch.syspath_prepend(str(lib))
    doc = _doc(tmp_path / "doc", None, TOML + '[tasks]\nmodules = ["env_listed_tasks"]\n')
    assert _results(doc) == {"number": ["yes"]}
