"""Unit tests for the `${...}` parser."""

import pytest

from paradoc.substitution import (
    SubstitutionError,
    find_substitutions,
    parse_substitution_body,
)


class TestParseBody:
    def test_bare_name(self):
        sub = parse_substitution_body("my_table")
        assert sub.name == "my_table"
        assert sub.attr is None
        assert sub.kwargs == {}
        assert sub.fmtspec is None

    def test_name_with_attr(self):
        sub = parse_substitution_body("eig_main.first_freq")
        assert sub.name == "eig_main"
        assert sub.attr == "first_freq"

    def test_kwargs_only(self):
        sub = parse_substitution_body('my_table(sort_by="col_a", show_index=False)')
        assert sub.name == "my_table"
        assert sub.kwargs == {"sort_by": "col_a", "show_index": False}

    def test_kwargs_with_attr(self):
        sub = parse_substitution_body("eig_main.mode_shape(mode=3)")
        assert sub.name == "eig_main"
        assert sub.attr == "mode_shape"
        assert sub.kwargs == {"mode": 3}

    def test_fmtspec(self):
        sub = parse_substitution_body("eig_main.first_freq:.2f")
        assert sub.fmtspec == ".2f"

    def test_fmtspec_with_kwargs(self):
        sub = parse_substitution_body("x.y(k=1):.3e")
        assert sub.kwargs == {"k": 1}
        assert sub.fmtspec == ".3e"

    def test_whitespace_tolerant(self):
        sub = parse_substitution_body("  my_table  ")
        assert sub.name == "my_table"

    @pytest.mark.parametrize(
        "literal,expected",
        [
            ("k=1", 1),
            ("k=1.5", 1.5),
            ("k=True", True),
            ("k=False", False),
            ("k=None", None),
            ('k="hello"', "hello"),
            ("k='single'", "single"),
        ],
    )
    def test_literal_types(self, literal, expected):
        sub = parse_substitution_body(f"x({literal})")
        assert sub.kwargs == {"k": expected}


class TestParseRejects:
    @pytest.mark.parametrize(
        "body, match",
        [
            pytest.param("x(1, 2)", "positional", id="positional_args"),
            pytest.param("x(k=1+2)", "literal", id="expression_value"),
            pytest.param("x(k=other_var)", "literal", id="name_lookup_value"),
            pytest.param("x(k=foo())", "literal", id="call_value"),
            pytest.param("x(*[1])", None, id="starargs"),
            pytest.param("x(**d)", r"\*\*kwargs", id="kwargs_double_splat"),
            pytest.param("x(k=1", "unclosed", id="unclosed_args"),
            pytest.param("x(k=1, k=2)", "duplicate", id="duplicate_kwarg"),
            pytest.param("x:", "empty format", id="empty_fmtspec"),
            pytest.param("x.y(k=1) garbage", "trailing", id="garbage_trailing"),
            pytest.param("123_starts_with_digit", None, id="unparseable"),
        ],
    )
    def test_rejected(self, body, match):
        with pytest.raises(SubstitutionError, match=match):
            parse_substitution_body(body)


class TestFindSubstitutions:
    def test_finds_inline(self):
        text = "Mean is ${mean.value:.2f} units"
        subs = list(find_substitutions(text))
        assert len(subs) == 1
        assert subs[0].name == "mean"
        assert subs[0].attr == "value"
        assert subs[0].fmtspec == ".2f"

    def test_finds_multiple(self):
        text = "${a} and ${b.c} and ${d(k=1)}"
        subs = list(find_substitutions(text))
        assert [s.name for s in subs] == ["a", "b", "d"]

    def test_ignores_inline_math(self):
        text = "The formula $x^2 + y^2 = z^2$ but ${a} matches"
        subs = list(find_substitutions(text))
        assert [s.name for s in subs] == ["a"]

    def test_span_is_exact(self):
        text = "before ${x.y} after"
        sub = next(find_substitutions(text))
        assert text[sub.span[0] : sub.span[1]] == "${x.y}"


@pytest.mark.parametrize(
    "code",
    [
        "- item\n\n  ```bash\n  ${X:-y}\n  ```",
        "1. item\n\n    ~~~\n    ${ a }\n    ~~~",
        "```\n${ a }\n`````",
        "```\n    ```\n${ a }\n```",
        '``` {title="`"}\n${ a }\n```',
        '~~~ {title="`"}\n${ a }\n~~~',
        "```\n```~\n${ a }\n```",
        "- ```python\n  ${ a }\n  ```",
        ":   ~~~ python\n    ${ a }\n    ~~~",
    ],
)
def test_fenced_code_is_not_parsed(code):
    """Also when the block is indented, or its last line is longer than its first."""
    assert [s.name for s in find_substitutions(f"{code}\n\n${{ b }}\n")] == ["b"]


@pytest.mark.parametrize(
    "line", ["```code``` is a span.", "~~~word~~~ is text.", "~~~ two words", "~~~~", "- ```py\n  x\n"]
)
def test_text_behind_a_line_that_opens_no_code_block_is_parsed(line):
    last = "~~~" if "~" in line else "```"
    assert [s.name for s in find_substitutions(f"{line}\n\n${{ a }}\n\n{last}\n")] == ["a"]


def test_text_after_an_empty_fenced_block_is_parsed():
    assert [s.name for s in find_substitutions("```\n```\n\n${ a }\n\n```\n${ b }\n```\n")] == ["a"]
