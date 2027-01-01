"""The DOCX export on Windows leaves a Word that already runs alone, and quits the one it starts.

pywin32 and Word are stand-ins: ``Dispatch`` and ``EnsureDispatch`` connect to the running Word, as the real ones
do, and ``DispatchEx`` starts a new one.
"""

import importlib
import logging
import multiprocessing as mp
import platform
import shutil
import sys
from multiprocessing.pool import ThreadPool
from types import ModuleType, SimpleNamespace

import pytest

from paradoc import OneDoc
from paradoc.io.word.com_api import com_utils
from paradoc.io.word.exporter import WordExporter

HANDLER = "paradoc.io.word.com_api.com_handler"


class ComError(Exception):
    pass


class Recorder:
    """An object that notes each attribute set and each call in the ``log`` of its Word."""

    def __init__(self, log, **values):
        self.__dict__.update(values, log=log)

    def __setattr__(self, name, value):
        self.log.append(f"{name}={value!r}")
        self.__dict__[name] = value


class Documents(list):
    def __init__(self, word):
        super().__init__()
        self.word = word

    def Open(self, path, ReadOnly=False):
        doc = Document(self.word, path, self.word.world.read_only)
        self.append(doc)
        return doc


class Document(Recorder):
    def __init__(self, word, name, read_only=False):
        super().__init__(word.log, word=word, Name=name, ReadOnly=read_only, TablesOfContents=[])
        self.__dict__["Fields"] = SimpleNamespace(Update=self._update)

    def _update(self):
        self.log.append("Update")
        if self.word.world.update_error:
            raise self.word.world.update_error

    def Save(self):
        self.log.append("Save")

    def Close(self, SaveChanges=-1):
        self.log.append(f"Close {SaveChanges}")
        self.word.Documents.remove(self)


class Word(Recorder):
    def __init__(self, world):
        log = []
        super().__init__(log, world=world, Options=Recorder(log), BackgroundSavingStatus=0, BackgroundPrintingStatus=0)
        self.__dict__["Documents"] = Documents(self)

    @property
    def ActiveDocument(self):
        return self.Documents[-1]

    def Quit(self):
        self.log.append("Quit")


class World:
    def __init__(self):
        self.update_error = None
        self.start_error = None
        self.read_only = False
        self.started = []
        self.running = Word(self)
        self.running.Documents.append(Document(self.running, "Document1"))

    def connect(self, _):
        return self.running

    def start(self, _):
        if self.start_error:
            raise self.start_error
        self.started.append(Word(self))
        return self.started[-1]

    def check(self, started):
        assert self.running.log == []
        assert [doc.Name for doc in self.running.Documents] == ["Document1"]
        assert len(self.started) == started
        for word in self.started:
            assert word.log.count("Quit") == 1 and word.log[-1] == "Quit"
            assert not word.Documents


@pytest.fixture
def world(monkeypatch):
    world = World()
    client = ModuleType("win32com.client")
    client.Dispatch = client.GetActiveObject = world.connect
    client.gencache = SimpleNamespace(EnsureDispatch=world.connect)
    client.DispatchEx = world.start
    win32com = ModuleType("win32com")
    win32com.client = client
    pythoncom = ModuleType("pythoncom")
    pythoncom.CoInitialize = pythoncom.CoUninitialize = lambda: None
    pywintypes = ModuleType("pywintypes")
    pywintypes.com_error = ComError
    for module in (win32com, client, pythoncom, pywintypes):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delitem(sys.modules, HANDLER, raising=False)
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    # The worker runs in a thread, where it finds the stand-ins.
    context = SimpleNamespace(Pool=ThreadPool)
    monkeypatch.setattr(com_utils, "mp", SimpleNamespace(get_context=lambda _: context, TimeoutError=mp.TimeoutError))
    com_utils.is_word_com_available.cache_clear()
    yield world
    com_utils.is_word_com_available.cache_clear()
    sys.modules.pop(HANDLER, None)


@pytest.fixture
def one(tmp_path):
    source = tmp_path / "doc" / "00-main" / "1.md"
    source.parent.mkdir(parents=True)
    source.write_text("# One\n\nText.\n", encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


@pytest.fixture
def warnings_logged(caplog, monkeypatch):
    monkeypatch.setattr(com_utils.logger, "propagate", True)
    caplog.set_level(logging.WARNING, logger=com_utils.logger.name)
    return lambda: "\n".join(record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("error", [None, ComError("no fields today")])
def test_default_export(world, one, warnings_logged, error):
    world.update_error = error
    one.compile("out")
    world.check(started=1)
    assert ("Save" in world.started[0].log) == (error is None)
    assert ("no fields today" in warnings_logged()) == (error is not None)


@pytest.mark.parametrize("error", [None, ComError("no fields today")])
def test_export_with_auto_open_and_automation(world, one, monkeypatch, error):
    world.update_error = error
    opened = []
    monkeypatch.setattr("paradoc.open_file.open_file", opened.append)
    save = WordExporter._save_document

    def save_on_windows(self, *args):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "win32")
            save(self, *args)

    monkeypatch.setattr(WordExporter, "_save_document", save_on_windows)
    one.compile("out", auto_open=True, enable_word_com_automation=True)
    world.check(started=2)
    assert opened == [one.dist_dir.resolve() / "out.docx"]


def test_availability_probe(world):
    assert com_utils.is_word_com_available()
    world.check(started=1)


def test_session_quits_its_word_when_the_block_raises(world):
    handler = importlib.import_module(HANDLER)
    with pytest.raises(ValueError):
        with handler.WordSession() as session:
            session.app.Documents.Open("a.docx")
            raise ValueError
    world.check(started=1)


def test_no_fallback_to_the_running_word(world, tmp_path, warnings_logged):
    world.start_error = ComError("cannot start")
    assert not com_utils.docx_update(tmp_path / "a.docx")
    assert not com_utils.is_word_com_available()
    with pytest.raises(ComError):
        importlib.import_module(HANDLER).WordSession()
    world.check(started=0)
    assert "cannot start" in warnings_logged()


def test_update_of_a_file_in_use_says_so(world, tmp_path, warnings_logged):
    world.read_only = True
    assert not com_utils.docx_update(tmp_path / "a.docx")
    world.check(started=1)
    assert "Save" not in world.started[0].log
    assert "a.docx" in warnings_logged() and "open in another program" in warnings_logged()


def test_timeout_says_that_a_word_may_be_left(world, tmp_path, monkeypatch, warnings_logged):
    class Pool(ThreadPool):
        def apply_async(self, *args):
            def get(timeout):
                raise mp.TimeoutError

            return SimpleNamespace(get=get)

    monkeypatch.setattr(com_utils.mp, "get_context", lambda _: SimpleNamespace(Pool=Pool))
    assert not com_utils.docx_update(tmp_path / "a.docx")
    assert "may still run" in warnings_logged()


def test_closing_by_name_does_nothing(world, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.warns(DeprecationWarning, match="does nothing"):
        com_utils.close_word_docs_by_name(["Document1"])
    world.check(started=0)


@pytest.mark.parametrize("denied_save", [1, 2], ids=["save", "field update"])
def test_file_open_in_another_program(one, monkeypatch, denied_save):
    """The export saves the file once, and again with the request to update the fields when Word failed to."""
    from docx.document import Document as DocxDocument

    monkeypatch.setattr("paradoc.io.word.exporter.docx_update", lambda path: False)

    save, saves = DocxDocument.save, []

    def save_or_deny(self, path):
        if str(path).endswith("out.docx"):
            saves.append(path)
            if len(saves) == denied_save:
                raise PermissionError(13, "Permission denied", str(path))
        save(self, path)

    monkeypatch.setattr(DocxDocument, "save", save_or_deny)
    with pytest.raises(PermissionError, match="open in another program") as raised:
        one.compile("out", update_docx_with_com=False, enable_word_com_automation=denied_save == 2)
    assert len(saves) == denied_save
    assert raised.value.filename == str(one.dist_dir.resolve() / "out.docx")


@pytest.mark.parametrize("export_format", ["docx", "html"])
@pytest.mark.parametrize("folder", [True, False], ids=["folder", "file"])
def test_copy_in_output_dir_open_in_another_program(one, tmp_path, monkeypatch, folder, export_format):
    output = tmp_path / "output"
    if folder:
        output.mkdir()
    target = output / f"out.{export_format}" if folder else output
    one = OneDoc(one.source_dir, work_dir=tmp_path / "work", output_dir=output)
    copy = shutil.copy

    def copy_or_deny(source, destination, **kwargs):
        if str(destination) == str(output):
            raise PermissionError(13, "Permission denied", str(target))
        return copy(source, destination, **kwargs)

    monkeypatch.setattr(shutil, "copy", copy_or_deny)
    with pytest.raises(PermissionError, match="open in another program") as raised:
        one.compile("out", export_format=export_format, update_docx_with_com=False)
    assert raised.value.filename == str(target)
