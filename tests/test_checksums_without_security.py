"""Names and checksums made with MD5 or SHA-1 work where Python allows those only outside security (FIPS mode)."""

import hashlib

import pytest

from paradoc.docstore.static_plots import plot_file_name
from paradoc.io.word.pandoc_bookmarks import pandoc_bookmark_name
from paradoc.utils import get_md5_hash_for_file


@pytest.fixture
def fips_mode(monkeypatch):
    for name in ("md5", "sha1"):

        def refuse_for_security(data=b"", *, usedforsecurity=True, _original=getattr(hashlib, name)):
            if usedforsecurity:
                raise ValueError("disabled for FIPS")
            return _original(data, usedforsecurity=False)

        monkeypatch.setattr(hashlib, name, refuse_for_security)


def test_names_and_checksums_are_the_same_in_fips_mode(fips_mode, tmp_path):
    with pytest.raises(ValueError):
        hashlib.md5(b"abc")

    (tmp_path / "file.txt").write_bytes(b"abc")
    assert get_md5_hash_for_file(tmp_path / "file.txt").hexdigest() == "900150983cd24fb0d6963f7d28e17f72"
    assert plot_file_name("a b") == "_plots/7dbde93504122a707f849f2c12bdd9de71b41929.json"
    assert pandoc_bookmark_name("fig:a") == "_da29148b81ed9197ce8333fc723e94aec83a313"
