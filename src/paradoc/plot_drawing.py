"""Draw plots with kaleido without its browser keeping a finished program from ending.

kaleido starts the browser through choreographer, whose pipe for the browser's stderr comes from
``logistro.getPipeLogger``. A thread reads that pipe until every process has closed the other end, and Python
waits for the thread before it ends, however long that takes: a process the browser leaves behind, or a browser
that failed to start and was never closed, keeps the program running.

Python doesn't wait for daemon threads, and a thread inherits that from the one that starts it. So the plots are
drawn from a daemon thread, which makes the reader one too. Nothing in the libraries is replaced.

Tried with logistro 2.0.1 and both kaleido 1.3.0 with choreographer 1.3.0 and kaleido 1.5.2 with choreographer
1.4.0. All that is assumed about them is in this module.
"""

from __future__ import annotations

import atexit
import functools
import logging
import os
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

_BROWSER_LOGGER = "browser_proc"  # the name choreographer gives getPipeLogger; the thread is "<name>Thread"
_EXIT_WAIT = 2.0  # seconds the browsers' last lines get at the end of the program, all browsers together

_readers: set[threading.Thread] = set()
_interrupted: set[threading.Thread] = set()


def draw(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """``func(*args, **kwargs)``, for a function that draws with kaleido: same result, same exceptions."""
    if not _reader_is_as_expected():
        return func(*args, **kwargs)

    before = _browser_readers()
    try:
        return _in_daemon_thread(func, *args, **kwargs)
    finally:
        new = _browser_readers() - before
        _readers.intersection_update(threading.enumerate())
        _readers.update(t for t in new if t.daemon)
        if any(not t.daemon for t in new):
            _warn_different("the thread that reads the browser's error output is no daemon")


def _browser_readers() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == f"{_BROWSER_LOGGER}Thread"}


def _in_daemon_thread(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    results: list[Any] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(func(*args, **kwargs))
        except BaseException as e:  # raised again below, in the caller's thread
            errors.append(e)

    worker = threading.Thread(target=run, name="paradoc-draw", daemon=True)
    worker.start()
    try:
        worker.join()
    except BaseException:  # Ctrl+C: the drawing goes on, and is waited for at the end as without this module
        _interrupted.add(worker)
        raise
    if errors:
        try:
            raise errors[0]
        finally:
            errors.clear()  # no reference cycle through the traceback
    return results[0]


@functools.lru_cache(maxsize=None)
def _reader_is_as_expected() -> bool:
    """Whether getPipeLogger starts a thread that inherits being a daemon. Tried once, on a pipe of its own."""
    try:
        import logistro
    except ImportError:  # kaleido before 1.0 has no such thread
        return False

    name = f"{__name__}.probe"

    def probe() -> list[bool]:
        pipe, _ = logistro.getPipeLogger(name)
        try:
            return [t.daemon for t in threading.enumerate() if t.name == f"{name}Thread"]
        finally:
            os.close(pipe)

    try:
        found = _in_daemon_thread(probe)
    except Exception as e:
        _warn_different(f"logistro.getPipeLogger: {type(e).__name__}: {e}")
        return False
    if found != [True]:
        _warn_different("logistro.getPipeLogger starts no thread that inherits being a daemon")
        return False
    return True


@functools.lru_cache(maxsize=None)
def _warn_different(what: str) -> None:
    logger.warning(
        f"The libraries that draw the plots differ from the versions paradoc knows ({what}). "
        "The plots are drawn all the same, but a leftover browser process may keep the program from ending."
    )


@atexit.register
def _finish_readers() -> None:
    """Give the browsers' last lines time to be logged, but don't wait for processes that are left over."""
    for worker in _interrupted:
        worker.join()

    deadline = time.monotonic() + _EXIT_WAIT
    for reader in _readers:
        reader.join(max(0.0, deadline - time.monotonic()))

    # A daemon thread must not be writing to stderr while Python shuts down: that can abort the process.
    left = {t.ident for t in _readers if t.is_alive()}
    if left:
        logging.getLogger(_BROWSER_LOGGER).addFilter(lambda record: record.thread not in left)
