"""The viewer's bundle carries the licence notices of the packages in it, which their licences ask of every copy."""

import re
import zipfile
from pathlib import Path

import pytest

import paradoc.frontend

BUNDLE = Path(paradoc.frontend.__file__).parent / "resources" / "frontend.zip"


@pytest.fixture(scope="module")
def comments() -> list[str]:
    """The comments that name a licence, each on one line and without its asterisks."""
    with zipfile.ZipFile(BUNDLE) as bundle:
        page = bundle.read("index.html").decode("utf-8")
    found = re.findall(r"/\*(?:(?!\*/).){1,2000}\*/", page, re.DOTALL)
    return [" ".join(re.sub(r"[*\s]+", " ", text).split()) for text in found if "licen" in text.lower()]


@pytest.mark.parametrize(
    "notice",
    [
        r"@license React react\.production\.js Copyright \(c\) Meta",
        r"@license React react-dom-client\.production\.js Copyright \(c\) Meta",
        r"react-router v[\d.]+ Copyright \(c\) Remix Software",
        r"@license DOMPurify [\d.]+ \| \(c\) Cure53",
        r"tailwindcss v[\d.]+ \| MIT License",
        r"regenerator-runtime -- Copyright \(c\) 2014-present, Facebook, Inc\. -- license \(MIT\)",
    ],
    ids=["react", "react-dom", "react-router", "dompurify", "tailwindcss", "regenerator-runtime"],
)
def test_bundle_keeps_the_notice(comments, notice):
    assert any(re.search(notice, comment) for comment in comments), "the build dropped it: see `legalComments`"
