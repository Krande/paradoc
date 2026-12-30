"""Conditional text: `<!-- if ref -->` ... `<!-- else -->` ... `<!-- endif -->`."""

from __future__ import annotations

import json

import pypandoc
import pytest
from docx import Document

from paradoc import OneDoc
from paradoc.filters import Filter, attr
from paradoc.substitution.conditions import ConditionError, apply_conditions

VALUES = {"a.yes": True, "a.no": False, "a.empty": "", "a.items": "* x"}


def _apply(text: str) -> str:
    return apply_conditions(text, VALUES.__getitem__)


def test_a_condition_keeps_the_branch_its_truth_says():
    text = "<!-- if a.yes -->\nkept\n<!-- else -->\ndropped\n<!-- endif -->\n"
    assert _apply(text) == "kept\n"
    assert _apply(text.replace("a.yes", "a.no")) == "dropped\n"
    assert _apply("<!-- if not a.no -->\nkept\n<!-- endif -->\nafter\n") == "kept\nafter\n"
    # a value's truth: an empty text is false, a list of items true
    assert _apply("<!-- if a.empty -->\nx\n<!-- endif -->\n<!-- if a.items -->\ny\n<!-- endif -->\n") == "y\n"


def test_conditions_nest_and_a_dropped_branch_is_not_evaluated():
    text = (
        "<!-- if a.no -->\n<!-- if a.unknown -->\nnever\n<!-- endif -->\n<!-- else -->\n"
        "<!-- if a.yes -->\ninner\n<!-- else -->\nnot inner\n<!-- endif -->\n<!-- endif -->\n"
    )
    assert _apply(text) == "inner\n"


def test_markers_in_a_code_fence_are_text():
    text = "```markdown\n<!-- if a.no -->\nshown\n<!-- endif -->\n```\n"
    assert _apply(text) == text


def test_an_inline_comment_is_not_a_condition():
    assert _apply("text <!-- if a.no --> more\n") == "text <!-- if a.no --> more\n"


@pytest.mark.parametrize(
    "text, match",
    [
        ("<!-- if a.yes -->\nx\n", "without its <!-- endif -->"),
        ("x\n<!-- endif -->\n", "endif --> without"),
        ("<!-- else -->\n", "else --> without"),
        ("<!-- if a.yes -->\n<!-- else -->\n<!-- else -->\n<!-- endif -->\n", "else --> without"),
        ("<!-- if a.unknown -->\nx\n<!-- endif -->\n", "cannot be evaluated"),
    ],
)
def test_markers_that_do_not_pair_up_or_resolve_are_errors(text, match):
    with pytest.raises(ConditionError, match=match):
        _apply(text)


class Member(Filter):
    def __init__(self, name: str, slender: bool):
        super().__init__(name)
        self._slender = slender

    @attr
    def slender(self) -> bool:
        return self._slender

    @attr
    def length(self) -> float:
        return 3.0


def test_a_document_keeps_the_branches_of_its_filters_and_variables(tmp_path, caplog):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "test.md").write_text(
        "# Members\n\n"
        "<!-- if m1.slender -->\nM1 is slender (${ m1.length:.1f } m).\n<!-- else -->\nM1 is stocky.\n<!-- endif -->\n\n"
        "<!-- if not m2.slender -->\nM2 is stocky.\n<!-- endif -->\n"
        # a dropped branch's substitutions are never resolved: no error for the missing attr
        "<!-- if m2.slender -->\n${ m2.missing }\n<!-- endif -->\n" "<!-- if draft -->\nDRAFT\n<!-- endif -->\n",
        encoding="utf-8",
    )
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    one.add_filter(Member("m1", True))
    one.add_filter(Member("m2", False))
    one.variables["draft"] = False
    one.compile("Out", export_format="html")
    built = (tmp_path / "work" / "_build" / "00-main" / "test.md").read_text(encoding="utf-8")
    assert "M1 is slender (3.0 m)." in built and "M2 is stocky." in built
    assert "M1 is stocky" not in built and "DRAFT" not in built and "<!-- if" not in built
    assert "missing" not in built and not any("missing" in r.message for r in caplog.records)


def test_a_document_with_an_unknown_condition_does_not_build(tmp_path):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "test.md").write_text("<!-- if nobody.home -->\nx\n<!-- endif -->\n", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    with pytest.raises(ConditionError, match="no filter registered as 'nobody'"):
        one.compile("Out", export_format="html")


CONDITION = "<!-- if a.yes -->\nBranch A\n<!-- else -->\nBranch B\n<!-- endif -->\n"

NO_CODE_BLOCK_IS_OPEN_BEHIND = [
    "```code``` is a span.",
    "```code```",
    "````code```` is a span.",
    "- item\n\n  ```code``` is a span.",
    "~~~word~~~ is text.",  # behind tildes there is one word at most
    "```",  # no line closes it
    "~~~ python",
    "- ```python\n  x\n  ```",
    "1. ~~~ {.python}\n   x\n   ~~~",
]

# The condition stands at the @.
CODE_BLOCKS = [
    "```python\n@```",
    "``` python\n@```",
    "```{.python}\n@```",
    '``` {.python title="a`b"}\n@```',
    "~~~\n@~~~",
    "~~~ python\n@~~~",
    '~~~ {.python title="```"}\n@~~~',
    "~~~python~\n@~~~",
    "````\n```\n@````",
    "```\n~~~\n@```",
    "```\n``` x\n@`````",
    "```\n    ```\n@```",
    "- item\n\n  ```python\n@  ```",
    "- ```python\n@  ```",
]


@pytest.mark.parametrize("line", NO_CODE_BLOCK_IS_OPEN_BEHIND)
def test_conditions_behind_a_line_that_leaves_no_code_block_open(line):
    text = f"{line}\n\n{CONDITION}"
    assert _apply(text) == f"{line}\n\nBranch A\n"
    assert _apply(text.replace("a.yes", "a.no")) == f"{line}\n\nBranch B\n"


@pytest.mark.parametrize("block", CODE_BLOCKS)
def test_only_the_conditions_in_a_code_block_are_text(block):
    code = block.replace("@", CONDITION) + "\n\n"
    assert _apply(code + CONDITION) == code + "Branch A\n"


def test_pandoc_sees_the_same_code_blocks():
    def blocks_with_word(text):
        ast = json.loads(pypandoc.convert_text(text, "json", format="markdown"))
        found = []

        def walk(node):
            if isinstance(node, dict) and node.get("t") == "CodeBlock":
                found.append("word" in node["c"][1])
            elif isinstance(node, (dict, list)):
                for child in node.values() if isinstance(node, dict) else node:
                    walk(child)

        walk(ast["blocks"])
        return sum(found)

    assert {b: blocks_with_word(b.replace("@", "word\n") + "\n\nword\n") for b in CODE_BLOCKS} == dict.fromkeys(
        CODE_BLOCKS, 1
    )
    lines = NO_CODE_BLOCK_IS_OPEN_BEHIND
    assert {line: blocks_with_word(f"{line}\n\nword\n") for line in lines} == dict.fromkeys(lines, 0)


@pytest.mark.parametrize("export_format", ["html", "docx"])
@pytest.mark.parametrize("flag, kept, dropped", [(True, "Branch A", "Branch B"), (False, "Branch B", "Branch A")])
def test_an_export_has_one_branch_behind_a_line_that_starts_with_a_code_span(
    tmp_path, export_format, flag, kept, dropped
):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    condition = CONDITION.replace("a.yes", "flag")
    (main / "test.md").write_text(
        f"# Title\n\n```code``` is a span.\n\n{condition}\n```python\nshown = 1\n{condition}```\n\nEnd.\n",
        encoding="utf-8",
    )
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    one.variables["flag"] = flag
    one.compile("Out", export_format=export_format)
    (out,) = (tmp_path / "work" / "_dist").rglob(f"Out.{export_format}")
    if export_format == "docx":
        text = "\n".join(p.text for p in Document(str(out)).paragraphs)
    else:
        text = out.read_text(encoding="utf-8")
    # The code block shows both.
    assert (text.count(kept), text.count(dropped)) == (2, 1)
