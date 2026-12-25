"""DOCX export of a bullet list that directly follows a table."""

from exported_content import BULLET, assert_same, export, read_docx

from paradoc import OneDoc

MD = """# Section

| Item | Value |
|------|-------|
| a    | 1     |
| b    | 2     |

- first point
- second point
"""


def test_bullet_list_after_table_exports(tmp_path):
    src = tmp_path / "doc"
    main = src / "00-main"
    main.mkdir(parents=True)
    (main / "content.md").write_text(MD, encoding="utf-8")

    one = OneDoc(src, work_dir=tmp_path / "work")

    expected = [
        ("heading", 1, "1", "Section"),
        ("table", "", (("Item", "Value"), ("a", "1"), ("b", "2"))),
        ("item", 1, BULLET, "first point"),
        ("item", 1, BULLET, "second point"),
    ]
    assert_same(read_docx(export(one, "list_after_table", "docx")), expected)
