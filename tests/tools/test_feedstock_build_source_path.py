"""Where scripts/feedstock_build.sh tells the recipe to find the checkout.

rattler-build runs in a container, on the recipe folder's own mount, and takes a relative
`source: path:` from there. Where conda-smithy mounts the folders has changed before.
"""

from __future__ import annotations

import pathlib
import posixpath
import re

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "feedstock_build.sh"

# A packaged test run does not ship scripts/.
if not _SCRIPT.is_file():
    pytest.skip("tests the repository's scripts/, which a packaged test run does not ship", allow_module_level=True)


@pytest.mark.parametrize("mounted_under", ["/home/conda", "/opt/conda-bld", "/somewhere/else"])
def test_the_checkout_is_found_from_the_recipe_mount(mounted_under):
    checkout = re.search(r"--checkout (\S+)", _SCRIPT.read_text(encoding="utf-8")).group(1)

    found = posixpath.normpath(posixpath.join(mounted_under, "recipe_root", checkout))

    assert found == f"{mounted_under}/feedstock_root/paradoc-src"
