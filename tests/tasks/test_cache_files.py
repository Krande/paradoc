"""The files of the task cache: written by several processes at once, unreadable, or not writable."""

from __future__ import annotations

import itertools
import json
import logging
import math
import os
import pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

import paradoc
from paradoc.tasks import (
    CacheKey,
    PickleSerializer,
    Runner,
    TaskCache,
    TaskRegistry,
    reset_default_registry,
    task,
)

KEY = CacheKey(qualname="my.task", digest=b"\xaa" * 32)


@pytest.fixture(autouse=True)
def _isolate():
    reset_default_registry()
    yield
    reset_default_registry()


@pytest.fixture
def run(tmp_path):
    """Build one task with two cells against the cache in `tmp_path`."""

    @task(fanout={"n": [1, 2]})
    def read(*, n):
        return {"n": n}

    registry = TaskRegistry()
    registry.register(read)

    def build() -> Runner:
        runner = Runner(registry, cache=TaskCache(tmp_path))
        assert list(runner.run().values()) == [[{"n": 1}, {"n": 2}]]
        return runner

    return build


def _files(folder: Path) -> list[str]:
    return sorted(p.suffix for p in folder.rglob("*") if p.is_file())


# ---------------- several writers ----------------

WRITE = """
import sys, time
from pathlib import Path
from paradoc.tasks import CacheKey, TaskCache

cache = TaskCache(Path(sys.argv[1]))
key = CacheKey(qualname="my.task", digest=b"\\xaa" * 32)
result = [sys.argv[2]] * 1000
print("ready", flush=True)
sys.stdin.readline()
written = 0
for _ in range(300):
    try:
        cache.put(key, result, kwargs={"n": 1})
        written += 1
        assert len(cache.get(key)) == 1000
    except PermissionError:
        # Windows, when the others keep the file busy: put() says so, and a build runs the cell again.
        if sys.platform != "win32":
            raise
assert written
"""


def test_processes_that_write_one_key_at_the_same_time(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(paradoc.__file__).parents[1])}
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    writers = [
        subprocess.Popen([sys.executable, "-c", WRITE, str(tmp_path), name], env=env, text=True, **pipes)
        for name in ("a", "b", "c")
    ]
    for writer in writers:
        assert writer.stdout.readline() == "ready\n"
    for writer in writers:
        writer.stdin.write("go\n")
        writer.stdin.flush()
    for writer in writers:
        _, errors = writer.communicate(timeout=120)
        assert writer.returncode == 0, errors
    assert _files(tmp_path) == [".meta", ".pkl"]
    result = TaskCache(tmp_path).get(KEY)
    assert len(result) == 1000 and result[0] in ("a", "b", "c") and set(result) == {result[0]}
    [meta] = tmp_path.rglob("*.meta")
    assert json.loads(meta.read_bytes())["kwargs"] == {"n": 1}


def _refuse_to_replace(monkeypatch, times: float) -> None:
    """os.replace fails that many times, as on Windows while another process has the file open."""
    replace, calls = os.replace, itertools.count(1)

    def refuse(source, target):
        if next(calls) <= times:
            raise PermissionError(13, "Access is denied", str(target))
        replace(source, target)

    monkeypatch.setattr(os, "replace", refuse)


def test_replacement_that_works_at_the_third_try(tmp_path, monkeypatch):
    _refuse_to_replace(monkeypatch, times=2)
    cache = TaskCache(tmp_path)
    cache.put(KEY, "result")
    assert cache.get(KEY) == "result"
    assert _files(tmp_path) == [".meta", ".pkl"]


def test_replacement_that_never_works(tmp_path, monkeypatch):
    _refuse_to_replace(monkeypatch, times=math.inf)
    start = time.monotonic()
    with pytest.raises(PermissionError):
        TaskCache(tmp_path).put(KEY, "result")
    assert 0.9 < time.monotonic() - start < 5  # a second, and what a busy machine adds
    assert _files(tmp_path) == []


def test_write_that_fails_leaves_the_stored_result(tmp_path):
    cache = TaskCache(tmp_path)
    cache.put(KEY, "old")
    with pytest.raises((pickle.PicklingError, TypeError, AttributeError)):
        cache.put(KEY, ["x" * 100_000, lambda: None])
    assert cache.get(KEY) == "old"
    assert _files(tmp_path) == [".meta", ".pkl"]


def test_file_that_cannot_be_replaced(tmp_path, run, monkeypatch, caplog):
    """As on Windows while another process reads the file: the build has its result and goes on."""

    with monkeypatch.context() as patched:
        _refuse_to_replace(patched, times=math.inf)
        with caplog.at_level(logging.WARNING, logger="paradoc"):
            run()
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2 and all("read" in m and "Access is denied" in m for m in messages)
    assert _files(tmp_path) == []
    assert run().cache_hits == 0
    assert run().cache_hits == 2


# ---------------- unreadable results ----------------


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_bytes(path.read_bytes()[:-5]),
        lambda path: path.write_bytes(b""),
        lambda path: path.write_bytes(b"\x80\x05cno_such_module\nNoSuchClass\n."),
        lambda path: path.write_bytes(b"\x80\x05cparadoc.tasks\nNoSuchClass\n."),
    ],
    ids=["cut", "empty", "module_gone", "class_renamed"],
)
def test_unreadable_result_is_a_miss_and_is_replaced(tmp_path, run, damage, caplog):
    runner = run()
    damage(next(tmp_path.rglob("*.pkl")))
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        runner = run()
    assert (runner.cache_hits, runner.cache_misses) == (1, 1)
    [record] = caplog.records
    assert '.read {"n":' in record.getMessage() and "cannot be read" in record.getMessage()
    assert run().cache_hits == 2


def test_serializer_that_cannot_read_its_file(tmp_path, caplog):
    class Text(PickleSerializer):
        extension = "txt"

        def load(self, path):
            raise KeyError("version")

    @task(serializer=Text())
    def read():
        return 1

    registry = TaskRegistry()
    registry.register(read)
    for _ in range(2):
        assert list(Runner(registry, cache=TaskCache(tmp_path)).run().values()) == [[1]]
    assert "cannot be read" in caplog.text
