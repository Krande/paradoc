import functools

import pytest
from exported_content import BULLET, READERS, assert_same, export, undefined_docx_styles

from paradoc import OneDoc

CONTENT = [
    ("heading", 1, "1", "Testing Bullet Points"),
    ("text", "Bullet point list un-numbered (bold):"),
    ("text", "A small intro text (non-bold) followed by a bullet point list:"),
    ("item", 1, BULLET, "A bullet point"),
    ("item", 1, BULLET, "Another bullet point"),
    ("item", 1, BULLET, "A third bullet point"),
    ("item", 2, BULLET, "A sub bullet point"),
    ("item", 2, BULLET, "Another sub bullet point"),
    ("text", "Bullet point list numbered:"),
    ("item", 1, "1.", "A bullet point"),
    ("item", 1, "2.", "Another bullet point"),
    ("item", 1, "3.", "A third bullet point"),
    ("item", 2, "1.", "A sub bullet point"),
    ("item", 2, "2.", "Another sub bullet point"),
    ("item", 2, "3.", "A third sub bullet point"),
    ("text", "Then a standalone paragraph."),
    (
        "text",
        "Then a second paragraph with some air between itself and the previous text. "
        "It is closely followed by another sentence.",
    ),
]


@pytest.fixture(scope="module")
def exported_file(files_dir, tmp_path_factory):
    @functools.cache
    def file(export_format):
        one = OneDoc(files_dir / "doc_bullet_points", work_dir=tmp_path_factory.mktemp(f"bullets-{export_format}"))
        return export(one, "bullet_points", export_format)

    return file


@pytest.mark.parametrize("export_format", ["docx", "odt", "html"])
def test_lists_keep_their_levels_and_numbers(exported_file, export_format):
    assert_same(READERS[export_format](exported_file(export_format)), CONTENT)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="paragraphs get the style's name ('Bulleted list', 'Normal Indent') where DOCX wants its id "
    "('Bulletedlist', 'NormalIndent'), so Word shows them in the default style",
)
def test_docx_paragraph_styles_exist(exported_file):
    assert undefined_docx_styles(exported_file("docx")) == set()
