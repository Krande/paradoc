import faulthandler
import importlib
import json
import os
import pathlib
import sys
import time

import pytest
from upload_receiver import Receiver

if os.environ.get("PARADOC_TEST_REQUIRE_IMPORTS"):
    # Set in CI where the environment has every optional dependency: a missing one then fails the
    # tests that need it with its ImportError, instead of skipping them unnoticed.
    pytest.importorskip = lambda modname, *args, **kwargs: importlib.import_module(modname)

#: Set by scripts/run_test_parts.py. Taken out of the environment: a pytest that a test starts is no part.
_PART = os.environ.pop("PARADOC_TEST_PART", None)


class HangReport:
    """Prints where every thread stands when a part of the test run is about to be ended for its time.

    The timer of faulthandler is a thread in C, so it also fires while Python joins the last threads,
    after pytest and its plugins are gone. pytest's own plugin leaves that timer alone unless
    `faulthandler_timeout` is set, but stops it at each failed test.
    """

    def __init__(self, ended: str, while_testing: float, after_tests: float):
        self.ended = pathlib.Path(ended)
        self.after_tests = after_tests
        # pytest points descriptor 2 elsewhere while a test runs. The copy stays open to the very end.
        self.log = os.dup(sys.__stderr__.fileno())
        self.start(while_testing)

    def start(self, seconds: float):
        self.due = time.monotonic() + seconds
        self.resume()

    def resume(self):
        faulthandler.dump_traceback_later(max(1, self.due - time.monotonic()), file=self.log)

    @pytest.hookimpl(trylast=True)
    def pytest_exception_interact(self):
        self.resume()

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        yield  # to the other plugins, which end with pytest's last line
        sys.stdout.flush()
        self.start(self.after_tests)
        self.ended.write_text(str(int(session.exitstatus)))


def pytest_configure(config):
    if _PART:
        config.pluginmanager.register(HangReport(**json.loads(_PART)))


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
