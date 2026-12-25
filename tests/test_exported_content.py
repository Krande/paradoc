"""The comparisons of ``exported_content`` let nothing past and say briefly what differs."""

import pytest
from exported_content import assert_printed, assert_same

BLOCKS = [
    ("heading", 1, "1", "Offices"),
    ("text", "The first figure is flat, a list of items follows."),
    ("figure", "Figure 1.1: Briefly", "digest"),
    ("footnote", "A final note"),
]
TEXT = "1OfficesThefirstfigureisflat,alistofitemsfollows.Figure1.1:Briefly1Afinalnote2"


def _changed(old: str, new: str) -> str:
    assert TEXT.count(old) == 1
    return TEXT.replace(old, new)


@pytest.mark.parametrize(
    "text",
    [
        TEXT,
        _changed("firstfigure", "firstβigure"),
        _changed("flat", "βlat"),
        _changed("Offices", "Oβfices"),
        _changed("Offices", "Oββices"),
        _changed("Briefly", "BrieƟly"),
        _changed("final", "βinal"),
        TEXT.replace("fi", "βi"),
    ],
)
def test_unmapped_glyph_of_an_f_before_f_i_or_l(text):
    # "ofitems" is two words, which no font joins.
    assert_printed(text.replace("oβitems", "ofitems"), BLOCKS)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_changed("firstfigure", "firstigure"), id="f missing"),
        pytest.param(_changed("firstfigure", "firstbigure"), id="another ASCII letter for the f"),
        pytest.param(_changed("firstfigure", "firstββigure"), id="two characters for one f"),
        pytest.param(_changed("firstfigure", "firstβgure"), id="i missing after the glyph"),
        pytest.param(_changed("firstfigure", "firstfβgure"), id="glyph for the i"),
        pytest.param(_changed("ofitems", "oβitems"), id="f at the end of a word"),
        pytest.param(_changed("follows", "βollows"), id="f before another letter"),
        pytest.param(_changed("list", "βist"), id="another letter"),
        pytest.param(_changed("Figure", "βigure"), id="capital F"),
        pytest.param(_changed("follows.", "follows"), id="full stop missing"),
        pytest.param(_changed("follows.", "follows.β"), id="glyph too many"),
        pytest.param(_changed("Afinalnote", ""), id="footnote missing"),
        pytest.param("Figure1.1:Briefly1OfficesThefirstfigureisflat,alistofitemsfollows.1Afinalnote2", id="order"),
    ],
)
def test_other_changes_of_a_pdf_text_fail(text):
    with pytest.raises(AssertionError):
        assert_printed(text, BLOCKS)


def test_message_for_a_pdf(request):
    with pytest.raises(AssertionError) as error:
        assert_printed(_changed("flat", "fat") + "x" * 1000, BLOCKS)
    assert str(error.value).splitlines() == [
        f"piece 2 is not printed, in {request.node.nodeid}",
        "  got:      Thefirstfigureisfat,alistofitemsfollows.Figure1.1:Briefly12" + "x" * 38 + "...",
        "  expected: Thefirstfigureisflat,alistofitemsfollows.",
    ]


def test_message_for_blocks(request):
    expected = [("text", f"Paragraph {n}") for n in range(100)]
    with pytest.raises(AssertionError) as error:
        assert_same([*expected[:41], ("text", "Paragraph β"), *expected[42:]], expected)
    assert str(error.value).splitlines() == [
        f"entry 41 differs (100 entries, 100 expected), in {request.node.nodeid}",
        r"  got:      ('text', 'Paragraph \u03b2')",
        "  expected: ('text', 'Paragraph 41')",
    ]


@pytest.mark.parametrize("got", [[], [1], [1, 2, 3], [2, 1], [1, None]])
def test_lists_that_differ(got):
    with pytest.raises(AssertionError, match="differs"):
        assert_same(got, [1, 2])


def test_equal_lists():
    assert_same([1, 2], [1, 2])
