"""A `filters.py` that raises when it is loaded fails the build: nothing it defines can be shown."""

import pytest

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed

FILTERS = """
from paradoc.filters import Filter, attr

class Source(Filter):
    @attr
    def value(self) -> int:
        return 1

src = Source(name="src")
"""


def _doc(tmp_path, text: str, filters: str) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(text, encoding="utf-8")
    (main.parent / "filters.py").write_text(filters, encoding="utf-8")
    return OneDoc(main.parent, work_dir=tmp_path / "work")


def _errors(one) -> list:
    with pytest.raises(BuildFailed) as info:
        one.compile("out", export_format="html")
    assert (one.dist_dir / "out.html").is_file()
    return info.value.errors


@pytest.mark.parametrize("text", ["${ src.value } and ${ src.other }", "No reference."])
def test_it_fails_every_build_with_its_cause(tmp_path, text):
    """One error, not one more for each reference it leaves unresolved."""
    one = _doc(tmp_path, f"# A\n\n{text}\n", FILTERS + "\nraise RuntimeError('made\\nup')\n")

    for _ in range(2):
        (error,) = _errors(one)
        assert (error.kind, error.name) == ("filters", "filters.py")
        assert "RuntimeError: made up" in error.message and "\n" not in error.describe()


def test_it_hides_no_other_error(tmp_path):
    one = _doc(tmp_path, "# A\n\n${ src.value } ${ nme }\n", "import no_such_module_here\n")
    assert [e.name for e in _errors(one)] == ["filters.py", "${ nme }"]
