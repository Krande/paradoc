"""Pytest configuration for frontend tests."""

import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

from .servers import stop_server


@pytest.fixture(scope="session", autouse=True)
def ensure_playwright_installed():
    """Install Playwright's Chromium if it cannot be launched.

    If the install fails, every frontend test errors with the installer's own output (e.g. an OS
    the installed Playwright does not support), not just the launch error that follows.
    """
    try:
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return
    except Exception as e:
        launch_error = e

    print("\nChromium could not be launched. Installing Playwright's Chromium...")
    cmd = [sys.executable, "-m", "playwright", "install", "chromium"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        pytest.fail(
            f"`{' '.join(cmd[1:])}` exited with {result.returncode}.\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
            f"--- launch error before the install ---\n{launch_error}",
            pytrace=False,
        )
    print("Playwright Chromium installed successfully.")


@pytest.fixture(scope="session")
def browser(request):
    """Launch browser for the test session."""
    pw_watch = request.config.getoption("--pw-watch")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not pw_watch,
            slow_mo=500 if pw_watch else 0,  # Slow down actions by 500ms when watching
            # WebGPU for the 3D figures where the machine has it; without it the ada-viewer embed shows
            # its fallback, which the tests accept as mounted too.
            args=["--enable-unsafe-webgpu", "--enable-features=Vulkan", "--ignore-gpu-blocklist"],
        )
        yield browser
        browser.close()


@pytest.fixture
def context(browser: Browser):
    """Create a new browser context for each test."""
    context = browser.new_context()
    yield context
    context.close()


@pytest.fixture
def page(context: BrowserContext, request):
    """Create a new page for each test."""
    page = context.new_page()
    yield page

    # If in watch mode, pause before closing the page so user can see results
    pw_watch = request.config.getoption("--pw-watch")
    if pw_watch:
        duration = float(request.config.getoption("--pw-duration"))
        print(f"\n[Playwright Watch Mode] Keeping browser open for {duration} seconds...")
        time.sleep(duration)

    page.close()


@pytest.fixture
def frontend_url(tmp_path):
    """
    Returns a function that can generate a frontend URL for a given document.
    The actual URL is determined after send_to_frontend() extracts the HTML.
    """

    def _get_url(one_doc):
        """Get the URL for the frontend HTML."""
        from paradoc.io.ast.exporter import ASTExporter

        # Find the extracted index.html
        exporter = ASTExporter(one_doc)
        resources_dir = Path(exporter.__class__.__module__.replace(".", "/")).parent / "io" / "ast" / "resources"
        resources_dir = Path(__file__).parent.parent.parent / "src" / "paradoc" / "frontend" / "resources"
        index_html = resources_dir / "index.html"

        if index_html.exists():
            return f"file:///{index_html.as_posix()}"
        else:
            raise FileNotFoundError(f"Frontend HTML not found at {index_html}")

    return _get_url


@pytest.fixture
def wait_for_frontend():
    """Wait for frontend to load and initialize."""

    def _wait(page: Page, timeout: int = 10000):
        """
        Wait for the frontend to be ready.

        Args:
            page: Playwright page object
            timeout: Maximum time to wait in milliseconds
        """
        # Wait for the main app container to be visible
        page.wait_for_selector('[data-testid="app"], .app, #root', timeout=timeout)

        # Give React time to hydrate and render
        page.wait_for_timeout(1000)

    return _wait


@pytest.fixture
def wait_for_images():
    """Wait until every image in the rendered part of the document has loaded.

    An image has no height before that: when it loads, what comes after it moves away from under the mouse,
    and the buttons that show only while a figure is hovered go. For documents whose images all exist.
    """

    def _wait(page: Page):
        page.wait_for_function(
            "() => [...document.querySelectorAll('[data-search-root] img')]"
            ".every(i => i.complete && i.naturalWidth > 0)"
        )

    return _wait


@pytest.fixture
def open_interactive_viewer():
    """Switch a 3D figure from its static poster to the live viewer."""

    def _open(page: Page):
        """
        The figure's `Static | Interactive` toggle only shows while the figure is hovered. Click
        `Interactive`, then wait for the viewer to mount (GLB download + load): a canvas, or the
        ada-viewer embed's fallback where the browser has no WebGPU.
        """
        wrapper = page.locator("div.group.relative").first
        wrapper.wait_for(timeout=10000)
        wrapper.hover()
        interactive_btn = wrapper.locator('button:has-text("Interactive")').first
        interactive_btn.wait_for(state="visible", timeout=10000)
        interactive_btn.click()
        page.wait_for_selector("canvas, .ada-viewer-fallback", timeout=15000)

    return _open


@pytest.fixture(scope="session")
def ws_server():
    """
    Start WebSocket server in a background thread for the test session.
    This approach is more reliable in CI environments than subprocess spawning.
    """
    import logging
    import threading

    from paradoc.frontend import ws_server as ws
    from paradoc.frontend.ws_server import ping_ws_server, run_server

    logger = logging.getLogger("paradoc.ws_server")
    host = "localhost"
    port = 13579

    # First check if a server is already running
    if ping_ws_server(host=host, port=port, timeout=1.0):
        logger.info(f"Test fixture: WebSocket server already running on {host}:{port}")
        yield {"host": host, "port": port}
        return

    # Start the server in a background daemon thread
    logger.info(f"Test fixture: Starting WebSocket server in background thread on {host}:{port}")

    server_thread = threading.Thread(
        target=run_server,
        args=(host, port),
        daemon=True,
        name="WebSocketServerThread",
    )
    server_thread.start()

    try:
        # Wait for the server to become responsive
        max_wait = 10.0  # seconds
        start_time = time.time()
        server_ready = False

        while time.time() - start_time < max_wait:
            if ping_ws_server(host=host, port=port, timeout=1.0):
                server_ready = True
                logger.info(f"Test fixture: WebSocket server is ready on {host}:{port}")
                break
            time.sleep(0.2)

        if not server_ready:
            pytest.fail(f"Failed to start WebSocket server on {host}:{port} after {max_wait}s")

        yield {"host": host, "port": port}
    finally:
        # What a "shutdown" message sets too, without needing a connection.
        stop_server(server_thread, lambda: setattr(ws, "SHUTDOWN_REQUESTED", True), "The WebSocket server")
        ws.SHUTDOWN_REQUESTED = False
