"""HTML export preserves inline markup inside headings when navbar.js adds heading numbers."""

from __future__ import annotations

import base64

import pytest

from paradoc import OneDoc

# Minimal 1x1 PNG for an inline image inside a heading.
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        from paradoc.io.pdf.chromium import launch_browser

        with sync_playwright() as p:
            launch_browser(p).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_available(), reason="needs Playwright and a Chromium build")
def test_html_headings_keep_inline_markup_after_navbar_numbering(tmp_path):
    from playwright.sync_api import sync_playwright

    from paradoc.io.pdf.chromium import launch_browser

    root = tmp_path / "doc"
    main_dir = root / "00-main"
    main_dir.mkdir(parents=True)
    (main_dir / "dot.png").write_bytes(_PNG_1X1)
    (main_dir / "01.md").write_text(
        "# One `code` H~2~O $x^2$ [site](https://example.com) ![dot](dot.png) n[^1]\n\n"
        "## Sub *em* heading\n\n"
        "Body text.\n\n"
        "[^1]: Footnote body.\n",
        encoding="utf-8",
    )

    one = OneDoc(root, work_dir=tmp_path / "work")
    one.compile("Out", export_format="html")
    html_file = one.dist_dir / "Out.html"
    assert html_file.is_file()

    with sync_playwright() as p:
        browser = launch_browser(p)
        try:
            page = browser.new_page()
            # Block external CDN requests (e.g. MathJax) so offline runs do not stall.
            page.route("http://**", lambda route: route.abort())
            page.route("https://**", lambda route: route.abort())
            page.goto(html_file.as_uri(), wait_until="domcontentloaded")
            page.wait_for_selector(".navbar a")

            h1 = page.locator("h1").first
            assert h1.evaluate("el => el.firstChild.nodeType === Node.TEXT_NODE && el.firstChild.nodeValue === '1 '")
            assert h1.locator("code").count() == 1
            assert h1.locator("code").text_content() == "code"
            assert h1.locator("sub").count() == 1
            assert h1.locator("sub").text_content() == "2"
            assert h1.locator("span.math.inline").count() == 1
            assert h1.locator('a[href="https://example.com"]').count() == 1
            assert h1.locator('a[href="https://example.com"]').text_content() == "site"
            assert h1.locator('img[alt="dot"]').count() == 1

            fn_ref = h1.locator("a.footnote-ref")
            assert fn_ref.count() == 1
            fn_ref_id = fn_ref.get_attribute("id")
            assert fn_ref_id

            back_link = page.locator("a.footnote-back").first
            assert back_link.get_attribute("href") == f"#{fn_ref_id}"
            assert page.evaluate("(id) => document.getElementById(id) !== null", fn_ref_id)

            h2 = page.locator("h2").first
            assert h2.evaluate("el => el.firstChild.nodeType === Node.TEXT_NODE && el.firstChild.nodeValue === '1.1 '")
            assert h2.locator("em").count() == 1
            assert h2.locator("em").text_content() == "em"

            nav_texts = [" ".join(t.split()) for t in page.locator(".navbar a").all_text_contents()]
            assert nav_texts[0].startswith("1 One code")
            assert nav_texts[1] == "1.1 Sub em heading"
        finally:
            browser.close()
