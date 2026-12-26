"""A filter's value is that of the build it is printed in, and is computed once in it."""

from paradoc import OneDoc
from paradoc.filters import Filter, attr

TEXT = "# A\n\nFirst ${ f.value }, again ${ f.value }.\n\n<!-- if f.value -->\nNot zero.\n<!-- endif -->\n"


class _Value(Filter):
    current: int = 1
    calls: int = 0

    @attr
    def value(self) -> int:
        self.calls += 1
        return self.current


def test_a_changed_filter_value_is_printed_by_the_next_build(tmp_path):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(TEXT, encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    f = _Value(name="f")
    one.add_filter(f)

    for n, value in enumerate((1, 2, 0), start=1):
        f.current = value
        one.compile("out", export_format="html")
        text = (one.dist_dir / "out.html").read_text(encoding="utf-8")
        assert f"First {value}, again {value}." in text
        assert ("Not zero." in text) == bool(value)
        assert f.calls == n
