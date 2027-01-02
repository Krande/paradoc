from __future__ import annotations

import functools
import multiprocessing as mp
import pathlib
import platform
import warnings
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterable

from paradoc.io.word.utils import logger

if TYPE_CHECKING:
    from .com_handler import WordSession


@functools.lru_cache(maxsize=1)
def is_word_com_available() -> bool:
    """Return True if the Word COM server appears to be registered and usable.

    1) Fast path: check ProgID is registered (no process launch).
    2) Fallback: start a Word instance of its own if the registry probe fails, and quit it at once.
       A Word that already runs is not touched.

    Note: This function initializes COM if needed but does NOT uninitialize it.
    COM will be cleaned up automatically when the process exits. This avoids issues
    in worker processes where COM might already be initialized.
    """
    if platform.system() != "Windows":
        return False

    try:
        import pythoncom

        # Fast, non‑intrusive: consult registry
        # Note: CLSIDFromProgID might not exist in all pythoncom versions
        if hasattr(pythoncom, "CLSIDFromProgID"):
            pythoncom.CLSIDFromProgID("Word.Application")
            return True
    except Exception:
        pass

    # Fallback: start an instance of its own to confirm availability.
    try:
        import pythoncom

        from .com_handler import start_own_word

        # Initialize COM if not already initialized
        # We don't uninitialize because:
        # 1. pythoncom doesn't reliably report if COM was already initialized
        # 2. Uninitializing can break other code that expects COM to be initialized
        # 3. COM will be cleaned up automatically when the process exits
        pythoncom.CoInitialize()

        app = start_own_word()
        try:
            # If we got here, COM server is available
            return True
        finally:
            # Clean up the Word instance we created
            try:
                app.Quit()
            except Exception:
                pass
    except Exception:
        return False
    except Exception as e:
        print(f"DEBUG is_word_com_available: Exception in fallback: {e}", flush=True)
        return False


def docx_update_isolated(docx_file: pathlib.Path, timeout_s: float = 120.0) -> bool:
    """
    Run the Word COM update in an isolated process. Returns True/False for success.
    """
    from .com_handler import _update_docx_worker

    ctx = mp.get_context("spawn")  # Windows default, explicit for clarity
    with ctx.Pool(processes=1) as pool:
        async_res = pool.apply_async(_update_docx_worker, (str(docx_file),))
        try:
            ok, msg = async_res.get(timeout=timeout_s)
        except mp.TimeoutError:
            # `mp.TimeoutError`, not the builtin: `AsyncResult.get` raises multiprocessing's own,
            # which the builtin does not catch -- and then the "non-critical" update kills the build.
            pool.terminate()
            # Its Word can't be ended surely: Word tells its process id only through a document's window, and
            # there is none while opening hangs. Ending processes by name would hit the user's Word.
            logger.warning(
                f"Word COM update timed out after {timeout_s:.0f} s. The hidden Word started for it may still run"
            )
            return False
        except Exception as e:  # the worker's own exception, re-raised by `get`
            logger.warning(f"Word COM update failed in the worker: {e}")
            return False
        if not ok:
            logger.warning(f'Word COM update of "{docx_file}" failed: {msg}')
        return bool(ok)


@contextmanager
def word_session_context() -> Iterable[WordSession | None]:
    """
    Context manager for Word COM automation that properly manages WordSession lifecycle.

    Yields a WordSession with a Word instance of its own if available, None otherwise. Its ``app`` is
    the Word Application COM object. A Word that already runs is not touched.
    Ensures proper cleanup of COM handles on exit.

    Usage:
        with word_session_context() as word:
            if word is not None:
                doc = word.app.Documents.Open(path)
                # ... work with document ...
    """
    import sys

    if sys.platform != "win32":
        yield None
        return

    session = None
    try:
        from .com_handler import WordSession

        session = WordSession(visible=False)
        yield session
    except (ModuleNotFoundError, ImportError):
        logger.warning(
            "win32com not available - Word COM automation will be skipped. "
            'Install with "conda install -c conda-forge pywin32" if needed.'
        )
        yield None
    except Exception as e:
        logger.warning(f"Unable to start Word COM automation - will be skipped. Error: {e}")
        yield None
    finally:
        if session is not None:
            try:
                session.close_all()
                session.quit()
            except Exception as e:
                logger.warning(f"Failed to cleanup Word session: {e}")


def docx_update(docx_file) -> bool:
    """
    Update fields and table of contents in a .docx file using Word COM automation.
    This is optional - if it fails, the document will still be saved correctly,
    just without automatically updated field numbers. Returns whether it succeeded.
    """
    p = pathlib.Path(docx_file)
    success = docx_update_isolated(p)
    if not success:
        # Keep it non-fatal for your pipeline, but you can log if you want
        logger.warning("Word COM update failed (non-critical)")
    return success


def close_word_docs_by_name(names: list) -> None:
    """Deprecated: does nothing. The documents open in the user's Word are not paradoc's to close."""
    warnings.warn(
        "close_word_docs_by_name does nothing any more and will be removed: paradoc doesn't close documents "
        "in a Word that it hasn't started.",
        DeprecationWarning,
        stacklevel=2,
    )
