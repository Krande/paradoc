"""A stored result is reused only when its environment, its imports and its output files are the same.

Every build here is a process of its own, as `paradoc build` is. A stand-in for `pixi` sets one variable and
runs the rest of its command line.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

import pytest

import paradoc
from paradoc.tasks.environments import pixi_environment

PIXI = f"""#!{sys.executable}
import os, sys
arguments = sys.argv[1:]
name = arguments[arguments.index("-e") + 1]
folder = os.path.dirname(arguments[arguments.index("--manifest-path") + 1])
command = arguments[arguments.index("python") + 1:]
paths = [os.environ["PYTHONPATH"], os.path.join(folder, "only_there")]
environment = {{**os.environ, "STAND_IN": name, "PYTHONPATH": os.pathsep.join(paths)}}
os.execve(sys.executable, [sys.executable, *command], environment)
"""

RUN = """
import json, logging, sys
from pathlib import Path
from paradoc.tasks.orchestrator import build_document

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
runner, _ = build_document(Path(sys.argv[1]), profile=sys.argv[2], compile=False)
results = [runner.result_for(cell) for cells in runner._cells_by_task.values() for cell in cells]
print(json.dumps([results, runner.cache_hits, runner.cache_misses], default=str))
"""

PARADOC_TOML = """
[paradoc]
pixi_toml = "pixi.toml"
envs = { solver = "solver-v1", other = "solver-v2" }
[build.default]
[build.new.envs]
solver = "solver-v2"
"""

PIXI_TOML = """
[workspace]
channels = ["example"]
platforms = ["linux-64"]
[tasks]
hello = "echo hello"
[feature.a.dependencies]
numlib = "*"
[feature.b.dependencies]
numlib = "2.*"
[environments]
solver-v1 = ["a"]
solver-v2 = { features = ["b"] }
"""

LOCK = """version: 7
platforms:
- name: linux-64
environments:
  default:
    channels:
    - url: https://example.org/
    packages: {}
  solver-v1:
    channels:
    - url: https://example.org/
    packages:
      linux-64:
      - conda: https://example.org/linux-64/numlib-1.0-h1_0.conda
      - conda: https://example.org/linux-64/py-meshkit-3.1-h1_0.conda
      - pypi: ./
  solver-v2:
    channels:
    - url: https://example.org/
    packages:
      linux-64:
      - conda: https://example.org/linux-64/numlib-2.0-h1_0.conda
packages:
- conda: https://example.org/linux-64/numlib-1.0-h1_0.conda
  sha256: 11
- conda: https://example.org/linux-64/numlib-2.0-h1_0.conda
  sha256: 22
- conda: https://example.org/linux-64/py-meshkit-3.1-h1_0.conda
  sha256: 33
  purls:
  - pkg:pypi/meshkit?source=hash-mapping
- pypi: ./
  name: localkit
  requires_python: '>=3.10'
"""


class Build(NamedTuple):
    results: list
    hits: int
    misses: int
    log: str

    def warnings(self, text: str = "") -> list[str]:
        return [line for line in self.log.splitlines() if line.startswith("WARNING") and text in line]


@pytest.fixture
def document(tmp_path):
    return Document(tmp_path)


class Document:
    def __init__(self, root: Path) -> None:
        self.root = root / "doc"
        profiles = {"p1": [1], "p2": [2], "p123": [1, 2, 3]}
        tables = [f"[build.{name}.fanout]\nt = {{ n = {values} }}\n" for name, values in profiles.items()]
        self.write("paradoc.toml", "[build.default]\n" + "".join(tables))
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "pixi").write_text(PIXI)
        (self.bin / "pixi").chmod(0o755)

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def edit(self, name: str, old: str, new: str) -> None:
        text = (self.root / name).read_text()
        assert text.count(old) == 1
        self.write(name, text.replace(old, new))

    def tasks(self, text: str) -> None:
        """In a module of their own: another process imports it by name to run a cell."""
        self.write("doc_tasks.py", "from paradoc.tasks import task\n" + text)
        self.write("tasks.py", "from doc_tasks import *\n")

    def with_pixi(self) -> None:
        self.write("paradoc.toml", PARADOC_TOML)
        self.write("pixi.toml", PIXI_TOML)
        self.write("pixi.lock", LOCK)

    def build(self, profile: str = "default") -> Build:
        paths = os.pathsep.join((str(Path(paradoc.__file__).parents[1]), str(self.root)))
        env = {**os.environ, "PYTHONPATH": paths, "PYTHONDONTWRITEBYTECODE": "1"}
        env["PATH"] = os.pathsep.join((str(self.bin), env.get("PATH", "")))
        done = subprocess.run(
            [sys.executable, "-c", RUN, str(self.root), profile], capture_output=True, text=True, env=env
        )
        assert done.returncode == 0, done.stderr
        return Build(*json.loads(done.stdout.splitlines()[-1]), done.stderr)


# ---------------- environment ----------------

needs_script = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for pixi is a script")

IN_SOLVER = """
@task(env="solver")
def t():
    import os
    return os.environ["STAND_IN"]
"""


@needs_script
def test_profile_that_maps_the_alias_to_another_environment(document):
    document.with_pixi()
    document.tasks(IN_SOLVER)
    assert document.build()[:3] == (["solver-v1"], 0, 1)
    assert document.build("new")[:3] == (["solver-v2"], 0, 1)
    assert document.build()[:3] == (["solver-v1"], 1, 0)
    assert document.build("new")[:3] == (["solver-v2"], 1, 0)


@needs_script
def test_callable_env_is_resolved_for_each_cell(document):
    document.with_pixi()
    document.tasks(
        IN_SOLVER.replace('env="solver"', 'env=lambda kw: kw["at"], fanout={"at": ["solver", "other"]}').replace(
            "t()", "t(at)"
        )
    )
    assert document.build()[:3] == (["solver-v1", "solver-v2"], 0, 2)
    document.edit("pixi.lock", "sha256: 22", "sha256: 23")
    assert document.build()[:3] == (["solver-v1", "solver-v2"], 1, 1)


# (file, old, new, whether the result for solver-v1 is made again)
CHANGES = {
    "own package": ("pixi.lock", "sha256: 11", "sha256: 12", True),
    "package of another environment": ("pixi.lock", "sha256: 22", "sha256: 23", False),
    "own requirement": ("pixi.toml", 'numlib = "*"', 'numlib = ">1"', True),
    "requirement of another environment": ("pixi.toml", 'numlib = "2.*"', 'numlib = ">2"', False),
    "pixi task": ("pixi.toml", "echo hello", "echo there", False),
    "format of the lock file": ("pixi.lock", "version: 7", "version: 99", True),
}


@pytest.mark.parametrize("change", CHANGES)
def test_what_belongs_to_an_environment(tmp_path, change):
    name, old, new, counts = CHANGES[change]
    texts = {"pixi.toml": PIXI_TOML, "pixi.lock": LOCK}
    for file, text in texts.items():
        (tmp_path / file).write_text(text)
    before = pixi_environment(tmp_path / "pixi.toml", "solver-v1").digest
    assert texts[name].count(old) == 1
    (tmp_path / name).write_text(texts[name].replace(old, new))
    assert (pixi_environment(tmp_path / "pixi.toml", "solver-v1").digest != before) == counts


def test_without_a_lock_file_the_manifest_counts(tmp_path):
    manifest = tmp_path / "pixi.toml"
    manifest.write_text(PIXI_TOML)
    before = pixi_environment(manifest, "solver-v1").digest
    assert pixi_environment(manifest, "solver-v1").digest == before
    manifest.write_text(PIXI_TOML.replace("2.*", "3.*"))
    assert pixi_environment(manifest, "solver-v1").digest != before


@needs_script
def test_lock_file_that_changes_while_the_cell_runs(document):
    document.with_pixi()
    document.tasks(
        """
@task(env="solver")
def t():
    from pathlib import Path
    lock = Path(__file__).with_name("pixi.lock")
    lock.write_text(lock.read_text().replace("sha256: 11", "sha256: 12"))
    return 1
"""
    )
    assert document.build().warnings("its environment changed while it ran")
    assert document.build()[:3] == ([1], 0, 1)
    assert document.build()[:3] == ([1], 1, 0)


UNKNOWN_EXECUTOR = """
import logging, sys
from pathlib import Path
from paradoc.tasks import InProcessExecutor, Runner, TaskCache, TaskRegistry
from paradoc.tasks.discovery import discover_tasks

class Elsewhere:
    def submit(self, *args):
        return InProcessExecutor().submit(*args)
    def shutdown(self):
        pass

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
root = Path(sys.argv[1])
for _ in range(2):
    runner = Runner(discover_tasks(doc_root=root, registry=TaskRegistry()), Elsewhere(), TaskCache(root / "cache"))
    runner.run()
    print(runner.cache_hits)
"""


def test_executor_that_does_not_tell_its_environment(document):
    document.tasks(
        '@task(env="solver", fanout={"i": [1, 2]})\ndef t(i):\n    return i\n@task\ndef plain():\n    return 0\n'
    )
    paths = os.pathsep.join((str(Path(paradoc.__file__).parents[1]), str(document.root)))
    done = subprocess.run(
        [sys.executable, "-c", UNKNOWN_EXECUTOR, str(document.root)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": paths},
    )
    assert done.stdout.split() == ["0", "1"], done.stderr
    assert done.stderr.count("does not tell what it is") == 2  # once in each run


# ---------------- imports inside functions ----------------

# How the body gets the value, and the file it is in.
IMPORTS = {
    "from": ("from helper import value\n    return value()", "helper.py"),
    "as": ("from helper import value as v\n    return v()", "helper.py"),
    "module": ("import helper\n    return helper.value()", "helper.py"),
    "dotted": ("import kit.deep.helper\n    return kit.deep.helper.value()", "kit/deep/helper.py"),
    "dotted as": ("import kit.deep.helper as h\n    return h.value()", "kit/deep/helper.py"),
    "submodule": ("from kit.deep import helper\n    return helper.value()", "kit/deep/helper.py"),
    "package": ("from kit import value\n    return value()", "kit/__init__.py"),
    "if": ("if True:\n        from helper import value\n    return value()", "helper.py"),
    "try": (
        "try:\n        import not_there as h\n    except ImportError:\n        import helper as h\n    return h.value()",
        "helper.py",
    ),
    "nested": (
        "def inner():\n        from helper import value\n        return value()\n    return inner()",
        "helper.py",
    ),
}


@pytest.mark.parametrize("form", IMPORTS)
def test_edited_module_that_the_body_imports(document, form):
    body, file = IMPORTS[form]
    document.tasks(f"@task\ndef t():\n    {body}\n")
    document.write(file, "def value():\n    return 111\n")
    assert document.build()[:3] == ([111], 0, 1)
    assert document.build()[:3] == ([111], 1, 0)
    document.write(file, "# a comment\ndef value():\n    return 111\n")
    assert document.build()[:3] == ([111], 1, 0)
    document.write(file, "def value():\n    return 222\n")
    assert document.build()[:3] == ([222], 0, 1)


# Files of a document whose task gives what SOURCE.py returns.
CHAINS = {
    "in a function the task calls": {
        "doc_tasks.py": "from paradoc.tasks import task\nimport calls\n@task\ndef t():\n    return calls.f()\n",
        "calls.py": "def f():\n    from source import value\n    return value()\n",
        "source.py": "def value():\n    return 111\n",
    },
    "import in the imported module": {
        "doc_tasks.py": "from paradoc.tasks import task\n@task\ndef t():\n    import middle\n    return middle.f()\n",
        "middle.py": "import source\ndef f():\n    return source.value()\n",
        "source.py": "def value():\n    return 111\n",
    },
    "relative": {
        "doc_tasks.py": "from paradoc.tasks import task\nfrom kit import calls\n@task\ndef t():\n    return calls.f()\n",
        "kit/__init__.py": "",
        "kit/calls.py": "def f():\n    from . import source\n    return source.value()\n",
        "kit/source.py": "def value():\n    return 111\n",
    },
    "loaded package of a module that is not loaded": {
        "doc_tasks.py": (
            "from paradoc.tasks import task\nimport source\n"
            "@task\ndef t():\n    import source.inner\n    return source.VALUE\n"
        ),
        "source/__init__.py": "VALUE = 111\n",
        "source/inner.py": "",
    },
    "all names of a loaded module": {
        "doc_tasks.py": (
            "from paradoc.tasks import task\nimport source\n"
            "@task\ndef t():\n    import middle\n    return middle.VALUE\n"
        ),
        "middle.py": "from source import *\n",
        "source.py": "VALUE = 111\n",
    },
    "constant of a loaded module": {
        "doc_tasks.py": "from paradoc.tasks import task\nimport source\n@task\ndef t():\n    from source import VALUE as v\n    return v\n",
        "source.py": "VALUE = 111\n",
    },
}


@pytest.mark.parametrize("chain", CHAINS)
def test_edited_module_behind_others(document, chain):
    document.write("tasks.py", "from doc_tasks import *\n")
    for name, text in CHAINS[chain].items():
        document.write(name, text)
    assert document.build()[:3] == ([111], 0, 1)
    assert document.build()[:3] == ([111], 1, 0)
    [source] = [name for name, text in CHAINS[chain].items() if "111" in text]
    document.edit(source, "111", "222")
    assert document.build()[:3] == ([222], 0, 1)


@needs_script
@pytest.mark.parametrize("env", [None, "solver"], ids=["in process", "in an env"])
@pytest.mark.parametrize("place", ["top", "body"])
@pytest.mark.parametrize("file", ["tasks.py", "listed.py"])
def test_edited_module_behind_a_task_file(document, file, place, env):
    """The tasks in the document's own tasks.py, which no process can import by name, or in a listed module."""
    document.with_pixi()
    if file == "listed.py":
        document.write("paradoc.toml", PARADOC_TOML + '[tasks]\nmodules = ["listed"]\n')
    top, body = ("import near", "") if place == "top" else ("", "import near")
    document.write(
        file,
        f"import os\nfrom paradoc.tasks import task\n{top}\n"
        f"@task(env={env!r})\ndef t():\n    {body or 'pass'}\n    return near.value(), os.environ.get('STAND_IN')\n",
    )
    document.write("near.py", "import far\ndef value():\n    return far.VALUE + 10\n")
    document.write("far.py", "VALUE = 1\n")
    ran_in = env and "solver-v1"

    assert document.build()[:3] == ([[11, ran_in]], 0, 1)
    assert document.build()[:3] == ([[11, ran_in]], 1, 0)
    document.edit("near.py", "10", "20")
    assert document.build()[:3] == ([[21, ran_in]], 0, 1)
    document.edit("far.py", "1", "2")
    assert document.build()[:3] == ([[22, ran_in]], 0, 1)
    again = document.build()
    assert again[:3] == ([[22, ran_in]], 1, 0) and not again.warnings()


def test_module_is_not_run_to_make_the_key(document):
    document.tasks("@task\ndef t(n=1):\n    if n == 2:\n        import noisy\n    return n\n")
    document.write("noisy.py", "raise SystemExit('was run')\n")
    assert document.build()[:3] == ([1], 0, 1)


def test_tasks_that_import_the_same_module_hit_whichever_ran_first(document):
    document.tasks(
        "@task\ndef a():\n    import helper\n    return helper.N\n@task\ndef b():\n    from helper import N\n    return N\n"
    )
    document.write("helper.py", "N = 1\n")
    assert document.build()[:3] == ([1, 1], 0, 2)
    document.edit("doc_tasks.py", "return helper.N", "return helper.N + 1")
    assert document.build()[:3] == ([2, 1], 1, 1)
    assert document.build()[:3] == ([2, 1], 2, 0)


def test_installed_package_counts_with_its_version(document):
    site = document.root / "site-packages"
    document.write("site-packages/gadget.py", "def value():\n    return 111\n")
    document.write("site-packages/gadget_kit-1.0.dist-info/RECORD", "gadget.py,,\n")
    document.tasks("@task\ndef t():\n    import gadget\n    return gadget.value()\n")
    document.write("sitecustomize.py", f"import sys\nsys.path.append({str(site)!r})\n")
    assert document.build()[:3] == ([111], 0, 1)
    assert document.build()[:3] == ([111], 1, 0)
    (site / "gadget_kit-1.0.dist-info").rename(site / "gadget_kit-1.1.dist-info")
    document.write("site-packages/gadget.py", "def value():\n    return 222\n")
    assert document.build()[:3] == ([222], 0, 1)


def test_module_found_only_after_the_body_changed_the_path(document):
    document.tasks(
        "@task\ndef t():\n    import sys\n    from pathlib import Path\n"
        "    sys.path.append(str(Path(__file__).parent / 'only_there'))\n    import hidden\n    return hidden.N\n"
    )
    document.write("only_there/hidden.py", "N = 1\n")
    build = document.build()
    assert build[:3] == ([1], 0, 1)
    assert len(build.warnings("module hidden")) == 1
    document.write("only_there/hidden.py", "N = 2\n")
    assert document.build()[:3] == ([2], 0, 1)


ONLY_THERE = """
@task(env="solver"{more})
def t():
    import {name}
    return {name}.N
@task(env="solver"{more})
def u():
    from {name} import N
    return N
"""


@needs_script
def test_module_only_the_environment_has(document):
    document.with_pixi()
    document.tasks(ONLY_THERE.format(name="localkit", more=""))
    document.write("only_there/localkit.py", "N = 1\n")
    build = document.build()
    assert build[:3] == ([1, 1], 0, 2)
    [warning] = build.warnings()
    assert "module localkit" in warning and "version_probe" in warning and "depends_on" in warning
    document.write("only_there/localkit.py", "N = 2\n")
    assert document.build()[:3] == ([2, 2], 0, 2)


@needs_script
@pytest.mark.parametrize(
    "name, more", [("numlib", ""), ("meshkit", ""), ("localkit", ", version_probe=lambda kw: '1.0'")]
)
def test_module_only_the_environment_has_with_a_known_version(document, name, more):
    document.with_pixi()
    document.tasks(ONLY_THERE.format(name=name, more=more))
    document.write(f"only_there/{name}.py", "N = 1\n")
    build = document.build()
    assert build[:3] == ([1, 1], 0, 2) and not build.warnings()
    assert document.build()[:3] == ([1, 1], 2, 0)


def test_name_of_a_module_is_looked_up_in_the_installed_environment(tmp_path):
    (tmp_path / "pixi.toml").write_text(PIXI_TOML)
    (tmp_path / "pixi.lock").write_text(LOCK)
    site = tmp_path / ".pixi/envs/solver-v1/lib/python3.12/site-packages"
    for package, module in (("numlib-1.0", "numbers_of/__init__.py"), ("localkit-0.1", "local_tools.py")):
        (site / f"{package}.dist-info").mkdir(parents=True)
        (site / f"{package}.dist-info" / "RECORD").write_text(f"{module},,\n")
    environment = pixi_environment(tmp_path / "pixi.toml", "solver-v1")
    assert environment.has_locked("numbers_of.inner")
    assert not environment.has_locked("local_tools")  # the lock file has no hash of a package in a folder
    assert not environment.has_locked("something_else")


# ---------------- output files ----------------

WRITES = """
from pathlib import Path
HERE = Path(__file__).parent

@task(fanout={"n": [1, 2]}, outputs=OUTPUTS)
def t(n):
    WRITE
    return n
"""


def _writes(document, outputs: str, write: str, more: str = "") -> None:
    text = WRITES.replace("OUTPUTS", outputs + more).replace("WRITE", write)
    document.tasks(text)


def _pic(document) -> str:
    return (document.root / "pic.txt").read_text()


def test_output_that_another_profile_overwrote(document):
    _writes(document, '["pic.txt"]', '(HERE / "pic.txt").write_text(str(n))')
    assert document.build("p1")[:3] == ([1], 0, 1)
    assert document.build("p2")[:3] == ([2], 0, 1)
    build = document.build("p1")
    assert build[:3] == ([1], 0, 1) and _pic(document) == "1"
    assert "pic.txt is not as the cell left it" in build.log
    assert document.build("p1")[:3] == ([1], 1, 0)


@pytest.mark.parametrize("change", ["edited", "deleted", "no hash"])
def test_output_that_is_not_what_was_stored(document, change):
    _writes(document, '["pic.txt"]', '(HERE / "pic.txt").write_text(str(n))')
    document.build("p1")
    pic = document.root / "pic.txt"
    if change == "edited":
        stat = pic.stat()
        pic.write_text("7")
        os.utime(pic, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "deleted":
        pic.unlink()
    else:
        [meta] = (document.root / ".paradoc-cache").rglob("*.meta")
        entry = json.loads(meta.read_text())
        entry.pop("outputs", None)
        meta.write_text(json.dumps(entry))
    build = document.build("p1")
    assert build[:3] == ([1], 0, 1) and _pic(document) == "1"
    assert "pic.txt" in build.log
    assert document.build("p1")[:3] == ([1], 1, 0)


SIDE_BY_SIDE = ', concurrency={"default": 2}'


@pytest.mark.parametrize("more", ["", SIDE_BY_SIDE], ids=["in turn", "side by side"])
def test_folder_that_cells_share(document, more):
    write = '(HERE / "out").mkdir(exist_ok=True); (HERE / "out" / f"{n}.txt").write_text(str(n))'
    _writes(document, '["out"]', write, more)
    assert document.build()[:3] == ([1, 2], 0, 2)
    assert document.build()[:3] == ([1, 2], 2, 0)
    assert document.build("p123")[:3] == ([1, 2, 3], 2, 1)
    assert document.build("p123")[:3] == ([1, 2, 3], 3, 0)
    document.write("out/1.txt", "other")
    assert document.build("p123").hits == 0
    assert (document.root / "out" / "1.txt").read_text() == "1"


@pytest.mark.parametrize("more", ["", SIDE_BY_SIDE], ids=["in turn", "side by side"])
def test_file_that_cells_of_one_build_share(document, more):
    _writes(document, '["pic.txt"]', 'import time; time.sleep(n / 5); (HERE / "pic.txt").write_text(str(n))', more)
    document.build()
    assert document.build()[:3] == ([1, 2], 2, 0) and _pic(document) == "2"
    assert document.build("p1")[:3] == ([1], 0, 1) and _pic(document) == "1"
    # The file is as cell 1 needs it, but cell 2 runs and overwrites it: both run again, in their order.
    assert document.build()[:3] == ([1, 2], 0, 2) and _pic(document) == "2"
    assert document.build()[:3] == ([1, 2], 2, 0)


@needs_script
def test_older_result_does_not_vouch_for_newer_files(document):
    """The cells run again, but the lock file changes on the way, so that their results are not stored."""
    document.with_pixi()
    _writes(document, '["pic.txt"], env="solver"', "WORK")
    work = """(HERE / "pic.txt").write_text(str(n) + (HERE / "extra").read_text())
    if (HERE / "extra").read_text():
        (HERE / "pixi.lock").write_text((HERE / "pixi.lock").read_text().replace("sha256: 11", "sha256: 12"))
    n = str(n) + (HERE / "extra").read_text()"""
    document.edit("doc_tasks.py", "WORK", work)
    document.write("extra", "")
    assert document.build()[:3] == (["1", "2"], 0, 2)
    document.write("pic.txt", "edited")
    document.write("extra", "new")
    assert document.build()[:3] == (["1new", "2new"], 0, 2)
    document.write("pixi.lock", LOCK)
    assert document.build().hits == 0


def test_folder_that_several_tasks_fill(document):
    document.tasks(
        """
from pathlib import Path
OUT = Path(__file__).parent / "out"

@task(outputs=["out"])
def a():
    OUT.mkdir(exist_ok=True)
    (OUT / "a.txt").write_text("a")

@task(parent=a, outputs=["out/b.txt"])
def b():
    (OUT / "b.txt").write_text("b")
"""
    )
    assert document.build().misses == 2
    assert document.build().hits == 2


def test_cells_that_finished_before_a_failure_are_kept(document):
    write = """(HERE / "out").mkdir(exist_ok=True)
    if n == 2 and (HERE / "fail").exists():
        raise ValueError("fails")
    (HERE / "out" / f"{n}.txt").write_text(str(n))"""
    _writes(document, '["out"]', write)
    document.write("fail", "")
    with pytest.raises(AssertionError, match="ValueError: fails"):
        document.build()
    (document.root / "fail").unlink()
    assert document.build()[:3] == ([1, 2], 1, 1)
    assert document.build()[:3] == ([1, 2], 2, 0)
