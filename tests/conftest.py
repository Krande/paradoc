import importlib
import os
import pathlib

import pytest
from upload_receiver import Receiver

if os.environ.get("PARADOC_TEST_REQUIRE_IMPORTS"):
    # Set in CI where the environment has every optional dependency: a missing one then fails the
    # tests that need it with its ImportError, instead of skipping them unnoticed.
    pytest.importorskip = lambda modname, *args, **kwargs: importlib.import_module(modname)


def pytest_addoption(parser):
    """Register custom command line options used by frontend tests.

    Declaring them here (root tests conftest) ensures pytest recognizes the
    options before parsing, even if frontend tests are not collected.
    """
    parser.addoption(
        "--pw-watch",
        action="store_true",
        default=False,
        help="Run Playwright tests with visual feedback (non-headless mode)",
    )
    parser.addoption(
        "--pw-duration",
        action="store",
        default="2",
        help="Duration in seconds to keep browser visible after each test (default: 2)",
    )


def pytest_collection_modifyitems(items):
    """Run the browser tests last, and keep the order otherwise.

    Playwright's sync API keeps an event loop running in the main thread from the first browser test
    to the end of the session (session fixtures of tests/frontend/conftest.py). `asyncio.run()` raises
    a RuntimeError in every test that comes after it in the same process.
    """
    browser_tests = pathlib.Path(__file__).resolve().parent / "frontend"
    items.sort(key=lambda item: browser_tests in item.path.resolve().parents)


@pytest.fixture(scope="session")
def top_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().absolute().parent


@pytest.fixture(scope="session")
def files_dir(top_dir):
    return (top_dir / ".." / "files").resolve().absolute()


@pytest.fixture
def receiver():
    """A server that ``paradoc publish`` can send to; ``receiver.got`` has what it was sent."""
    receiver = Receiver()
    yield receiver
    receiver.close()
