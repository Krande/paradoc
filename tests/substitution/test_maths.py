"""What the scan of a text takes for a reference, for maths and for broken; and how long it takes."""

import time

import pytest

from paradoc.substitution import find_broken_substitutions, find_substitutions
from paradoc.substitution.parser import scan_substitutions


def _found(text: str) -> list[str]:
    return [s.raw for s in find_substitutions(text)]


@pytest.mark.parametrize(
    "text, references",
    [
        ("${}^{14}C$ ${ a }", ["${ a }"]),
        ("${{x}}$ ${ a }", ["${ a }"]),
        ("$${{x}} = ${ a }$$", ["${ a }"]),
        ("${a}$ ${a}^2$ ${a}_1$", []),
        ("${a}^2 costs", ["${a}"]),
        ("${a}$5", ["${a}"]),  # a digit behind it: no closing dollar
        ("${a}\n\n$", ["${a}"]),  # nor one in another paragraph
        ("${a} $", ["${a}"]),
        (r"\${ a } \\${ a }", ["${ a }"]),
        ("${ a( } ${ b }", ["${ b }"]),
        ("${ today ${ b }", ["${ b }"]),
        ("${ a\n}", ["${ a\n}"]),
        ("$${ a }/$${ b }", ["${ a }", "${ b }"]),
        ("<!-- ${a}$ $ --> ${b}$", ["${a}"]),
        (r"\textbf{${a}$} ${b}$", ["${a}"]),
        ("\\begin{x}\n\n${a}$\n\n\\end{x}", ["${a}"]),
        (r"$$ \text{if ${a}$ and $c=${b}$} $$", ["${b}"]),
        (r"$c \text{ if $d$} ${ a }$", ["${ a }"]),
        ("# H ${a}^2\nb$", ["${a}"]),
        ("---\ntitle: ${a}^2\ndate: 3$\n---", ["${a}"]),
        ("$$c = 1$${#eq:1} ${ a }", ["${ a }"]),
        ("$${a} = 1$${#eq:1} ${ a }", ["${ a }"]),
        ("$$c = 1$${b}", []),
        ("$${ a }, $${ b } and $${ c }", ["${ a }", "${ b }", "${ c }"]),
        ("$${a} to $${b}", ["${a}", "${b}"]),
        ("|$5| ${a}$|\n|--|--|", []),
        ("|$5|${a}$|\n|--|--|", []),
        ("|$5|${ a }|\n|--|--|", ["${ a }"]),
        ("|$5 \\| ${ a }$|${b}$|\n|--|--|", ["${ a }"]),
        ("|$5 `|` ${ a }$|${b}$|\n|--|--|", ["${ a }"]),
        ("|$|x| = ${ a }$|z|\n|--|--|", ["${ a }"]),
        ("|$|x|=${a}$|z|\n|--|--|", ["${a}"]),
        ("|$x \\| ${ a }$|${a}$|\n|--|--|", ["${ a }"]),
        ("a   b\n--- ---\n$5  ${a}$\n", []),
    ],
)
def test_references(text, references):
    assert _found(text) == references


def test_broken_ones_are_listed_apart():
    text = "${ a( } ${} ${ } ${ b } `${ c( }` ${ d e }"
    assert _found(text) == ["${ b }"]
    broken = list(find_broken_substitutions(text))
    assert [b.raw for b in broken] == ["${ a( }", "${ d e }"]
    assert [text[slice(*b.span)] for b in broken] == [b.raw for b in broken]
    assert broken[0].reason == "unclosed args list in ' a('"


@pytest.mark.parametrize(
    "unit",
    [
        "$",
        "${",
        "${a}",
        "$$ {",
        "${a}$",
        "${x+1} ",
        "$5 ${}",
        "- ${a}\n",
        "\\text{$}",
        "\\a[$",
        "\\begin{a}$",
        "<!--$",
        "$$x$${",
        "$${ a } to ",
        "|$5",
        "|$5|${a}$|\n|--|--|\n",
    ],
)
def test_the_time_grows_with_the_length_of_the_text_only(unit):
    text = unit * (200_000 // len(unit))
    start = time.process_time()
    scan_substitutions(text)
    assert time.process_time() - start < 2
