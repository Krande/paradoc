"""A document built outside a git checkout carries no git provenance.

paradoc must stay usable outside version control: the bundle manifest and
the static manifest leave the git block out instead of failing. pytest's
own temp dir sits inside this repository's checkout, so the build here
goes to a system temp dir instead.
"""

import json
import pathlib
import tempfile

from paradoc import OneDoc
from paradoc.docstore import read_manifest


def test_a_document_built_outside_a_git_checkout_has_no_git_provenance():
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        main_dir = root / "doc" / "00-main"
        main_dir.mkdir(parents=True)
        (main_dir / "main.md").write_text("# Title\n\nSome text.\n", encoding="utf-8")

        one = OneDoc(root / "doc", work_dir=root / "work")
        one.compile("out", auto_open=False, export_format="html")

        assert read_manifest(one.build_dir).git is None
        static_manifest = json.loads((one.build_dir / "static" / "manifest.json").read_text(encoding="utf-8"))
        assert "git" not in static_manifest
