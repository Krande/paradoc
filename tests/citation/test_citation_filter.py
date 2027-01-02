"""Unit and end-to-end tests for the shelf-citation pandoc filter and exporter wiring."""

from __future__ import annotations

import builtins
import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.citation import FILTER_PATH
from paradoc.citation import filter as citation_filter
from paradoc.io.ast.exporter import ASTExporter
from paradoc.io.html.exporter import HTMLExporter

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_bib(path: pathlib.Path, content: str) -> pathlib.Path:
    path.write_text(content, encoding="utf-8")
    return path


def _make_doc(
    tmp_path: pathlib.Path,
    name: str,
    markdown: str,
    *,
    bibliography_file: pathlib.Path | None = None,
    shelf_base_url: str | None = None,
) -> OneDoc:
    root = tmp_path / name
    (root / "00-main").mkdir(parents=True)
    (root / "00-main" / "doc.md").write_text(markdown, encoding="utf-8")
    work = tmp_path / f"{name}_work"
    one = OneDoc(
        root,
        work_dir=work,
        bibliography_file=bibliography_file,
        shelf_base_url=shelf_base_url,
    )
    one.get_ast()
    return one


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _run_filter_cli(
    ast: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = {k: v for k, v in os.environ.items() if k not in ("PARADOC_BIBLIOGRAPHY", "PARADOC_SHELF_BASE_URL")}
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, str(FILTER_PATH)],
        input=json.dumps(ast),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=run_env,
        check=False,
    )


def _md_to_ast(md: str, extra_args: list[str] | None = None) -> dict[str, Any]:
    return json.loads(pypandoc.convert_text(md, "json", format="markdown", extra_args=extra_args or []))


def _find_nodes(node: Any, node_type: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("t") == node_type:
            found.append(node)
        for v in node.values():
            found.extend(_find_nodes(v, node_type))
    elif isinstance(node, list):
        for item in node:
            found.extend(_find_nodes(item, node_type))
    return found


def _link_info(link: dict[str, Any]) -> tuple[str, str]:
    text = citation_filter._inline_to_text(link["c"][1])
    href = link["c"][2][0]
    return text, href


SAMPLE_BIB = {
    "alpha": {
        "id": "alpha",
        "title": "Alpha Manual",
        "URL": "{shelf_base_url}/items/alpha",
    },
    "beta": {
        "id": "beta",
        "title": "Beta Guide",
        "URL": "{shelf_base_url}/items/beta?ver=2",
    },
    "gamma": {
        "id": "gamma",
        "title": "Gamma Note",
        "URL": "https://docs.example.test/gamma",
    },
    "no_url": {
        "id": "no_url",
        "title": "Entry Without URL",
    },
}

SAMPLE_BIB_YAML = """\
references:
  - id: alpha
    title: Alpha Manual
    URL: "{shelf_base_url}/items/alpha"
  - id: beta
    title: Beta Guide
    URL: "{shelf_base_url}/items/beta?ver=2"
  - id: gamma
    title: Gamma Note
    URL: "https://docs.example.test/gamma"
  - id: no_url
    title: Entry Without URL
"""


# ---------------------------------------------------------------------------
# 1. Single citations and locators
# ---------------------------------------------------------------------------


def test_single_citation_basic_and_locators():
    ast = _md_to_ast(
        "Plain [@alpha]. Page [@alpha, p. 42]. Range [@alpha, pp. 12-15]. "
        "Section [@alpha, sec. 3.2]. Existing query [@beta, p. 7]. "
        "Unknown [@missing]. No URL [@no_url]."
    )
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    links = [_link_info(n) for n in _find_nodes(out, "Link")]

    assert links[0] == ("[Alpha Manual]", "https://shelf.example.test/items/alpha")
    assert links[1][1] == "https://shelf.example.test/items/alpha?page=42"
    assert links[1][0].startswith("[Alpha Manual, p.") and links[1][0].endswith("42]")
    assert links[2][1].startswith("https://shelf.example.test/items/alpha?find=pp.")
    assert "12-15" in links[2][1]
    assert links[3][1].startswith("https://shelf.example.test/items/alpha?find=sec.")
    assert "3.2" in links[3][1]
    assert links[4][1] == "https://shelf.example.test/items/beta?ver=2&page=7"
    assert len(links) == 5

    # Unknown and no-URL citations stay as untouched Cite nodes.
    cites = _find_nodes(out, "Cite")
    cite_ids = [c["c"][0][0]["citationId"] for c in cites]
    assert cite_ids == ["missing", "no_url"]


# ---------------------------------------------------------------------------
# 2. Bug 1: Grouped citations
# ---------------------------------------------------------------------------


def test_grouped_citations_all_resolved():
    ast = _md_to_ast("Compare [@alpha; @beta; @gamma].")
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert links == [
        ("[Alpha Manual]", "https://shelf.example.test/items/alpha"),
        ("[Beta Guide]", "https://shelf.example.test/items/beta?ver=2"),
        ("[Gamma Note]", "https://docs.example.test/gamma"),
    ]
    assert _find_nodes(out, "Cite") == []

    # Verify semicolon + space separators between spliced links.
    para_inlines = out["blocks"][0]["c"]
    link_indices = [i for i, n in enumerate(para_inlines) if n.get("t") == "Link"]
    assert len(link_indices) == 3
    for first_idx, second_idx in zip(link_indices, link_indices[1:]):
        assert para_inlines[first_idx + 1 : second_idx] == [{"t": "Str", "c": ";"}, {"t": "Space"}]


def test_grouped_citations_with_locators():
    ast = _md_to_ast("See [@alpha, p. 4; @beta, sec. 2.1].")
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert len(links) == 2
    assert links[0][1] == "https://shelf.example.test/items/alpha?page=4"
    assert links[1][1].startswith("https://shelf.example.test/items/beta?ver=2&find=sec.")
    assert "2.1" in links[1][1]


def test_grouped_citations_mixed_known_and_unknown_preserves_unresolved():
    ast = _md_to_ast("Mixed [@alpha; @unknown, p. 2] and reversed [cf. @missing, sec. 3; @gamma].")
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")

    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert links == [
        ("[Alpha Manual]", "https://shelf.example.test/items/alpha"),
        ("[Gamma Note]", "https://docs.example.test/gamma"),
    ]

    cites = _find_nodes(out, "Cite")
    assert len(cites) == 2
    # Each unresolved entry is a single-item Cite node with readable fallback text.
    assert len(cites[0]["c"][0]) == 1
    assert cites[0]["c"][0][0]["citationId"] == "unknown"
    assert "@unknown" in citation_filter._inline_to_text(cites[0]["c"][1])
    assert "p." in citation_filter._inline_to_text(cites[0]["c"][1])
    assert "2" in citation_filter._inline_to_text(cites[0]["c"][1])

    assert len(cites[1]["c"][0]) == 1
    assert cites[1]["c"][0][0]["citationId"] == "missing"
    fallback_text = citation_filter._inline_to_text(cites[1]["c"][1])
    assert "cf." in fallback_text and "@missing" in fallback_text and "sec." in fallback_text

    # Rendered HTML keeps both the links and readable fallback text separated by "; ".
    rendered = _norm_ws(pypandoc.convert_text(json.dumps(out), "html", format="json"))
    assert 'href="https://shelf.example.test/items/alpha"' in rendered
    assert "@unknown, p. 2" in rendered
    assert 'href="https://docs.example.test/gamma"' in rendered
    assert "cf. @missing, sec. 3" in rendered


def test_grouped_citations_mixed_known_and_missing_url():
    ast = _md_to_ast("See [@no_url; @gamma].")
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert links == [("[Gamma Note]", "https://docs.example.test/gamma")]
    cites = _find_nodes(out, "Cite")
    assert len(cites) == 1
    assert cites[0]["c"][0][0]["citationId"] == "no_url"


def test_grouped_citations_all_unknown_left_unchanged():
    ast = _md_to_ast("Unresolved [@u1; @u2, p. 5].")
    original_cite = _find_nodes(ast, "Cite")[0]
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    assert _find_nodes(out, "Link") == []
    cites = _find_nodes(out, "Cite")
    assert len(cites) == 1
    assert cites[0] == original_cite


def test_grouped_citations_in_nested_ast_contexts():
    md = """\
# Heading [@alpha; @beta]

Paragraph with *emphasis [@alpha; @gamma]* and **strong [@beta; @gamma]**.

- Bullet item [@alpha; @beta]

1. Ordered item [@beta; @gamma]

> Blockquote [@alpha; @gamma]

| Col A | Col B |
|-------|-------|
| Cell [@alpha; @beta] | Text |

Footnote ref[^1].

[^1]: Footnote body [@alpha; @gamma].
"""
    ast = _md_to_ast(md)
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test")
    links = _find_nodes(out, "Link")
    # 8 grouped citations * 2 items each = 16 links, 0 remaining Cite nodes.
    assert len(links) == 16
    assert _find_nodes(out, "Cite") == []

    # Verify pandoc accepts the transformed AST and emits valid HTML.
    rendered = _norm_ws(pypandoc.convert_text(json.dumps(out), "html", format="json"))
    assert rendered.count("Alpha Manual") == 6
    assert rendered.count("Beta Guide") == 5
    assert rendered.count("Gamma Note") == 5


# ---------------------------------------------------------------------------
# 3. Bug 2: Malformed bibliography YAML and missing PyYAML
# ---------------------------------------------------------------------------


def test_load_bibliography_valid_empty_cases(tmp_path):
    assert citation_filter._load_bibliography(None) == {}
    assert citation_filter._load_bibliography("") == {}
    assert citation_filter._load_bibliography(str(tmp_path / "does_not_exist.yaml")) == {}

    pytest.importorskip("yaml")
    for name, text in [
        ("empty.yaml", ""),
        ("comments.yaml", "# only comments\n\n"),
        ("empty_map.yaml", "{}\n"),
        ("null_refs.yaml", "references: null\n"),
        ("empty_refs.yaml", "references: []\n"),
    ]:
        bib = _write_bib(tmp_path / name, text)
        assert citation_filter._load_bibliography(str(bib)) == {}


@pytest.mark.parametrize(
    ("filename", "content", "expected_fragment"),
    [
        ("bad_syntax.yaml", "references:\n  - id: [unclosed\n", "YAML"),
        ("top_list.yaml", "- id: alpha\n", "mapping"),
        ("top_scalar.yaml", '"just a string"\n', "mapping"),
        ("refs_string.yaml", 'references: "not a list"\n', "references"),
        ("refs_dict.yaml", "references:\n  alpha: {}\n", "references"),
        ("entry_string.yaml", 'references:\n  - "not-a-dict"\n', "references[0]"),
        ("entry_null.yaml", "references:\n  - id: ok\n  - null\n", "references[1]"),
    ],
)
def test_malformed_bibliography_yaml_fails_cleanly(tmp_path, filename, content, expected_fragment):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / filename, content)

    with pytest.raises(Exception) as exc_info:
        citation_filter._load_bibliography(str(bib))
    assert str(bib) in str(exc_info.value)
    assert expected_fragment.lower() in str(exc_info.value).lower()

    ast = _md_to_ast("See [@alpha].")
    proc = _run_filter_cli(ast, env={"PARADOC_BIBLIOGRAPHY": str(bib)})
    assert proc.returncode == 2
    assert str(bib) in proc.stderr
    assert expected_fragment.lower() in proc.stderr.lower()


def test_unreadable_bibliography_fails_cleanly(tmp_path):
    pytest.importorskip("yaml")
    # Invalid UTF-8 bytes
    bad_utf8 = tmp_path / "bad_utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(Exception) as exc_info:
        citation_filter._load_bibliography(str(bad_utf8))
    assert str(bad_utf8) in str(exc_info.value)

    # Directory path passed where a file is expected (OSError)
    as_dir = tmp_path / "bib_dir"
    as_dir.mkdir()
    with pytest.raises(Exception) as exc_info2:
        citation_filter._load_bibliography(str(as_dir))
    assert str(as_dir) in str(exc_info2.value)

    proc = _run_filter_cli(_md_to_ast("See [@alpha]."), env={"PARADOC_BIBLIOGRAPHY": str(bad_utf8)})
    assert proc.returncode == 2
    assert str(bad_utf8) in proc.stderr


def test_missing_pyyaml_fails_when_bibliography_exists(tmp_path, monkeypatch):
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "yaml":
            raise ImportError("No module named 'yaml'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    # Missing file stays a no-op even without pyyaml.
    assert citation_filter._load_bibliography(str(tmp_path / "absent.yaml")) == {}

    # Existing bibliography file must fail with a clear error naming pyyaml.
    with pytest.raises(Exception) as exc_info:
        citation_filter._load_bibliography(str(bib))
    assert "pyyaml" in str(exc_info.value).lower()


def test_malformed_bibliography_fails_html_and_ast_export(tmp_path):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "broken.yaml", "references: [unclosed\n")
    one = _make_doc(
        tmp_path,
        "doc_broken_bib",
        "# Title\n\nSee [@alpha].\n",
        bibliography_file=bib,
        shelf_base_url="https://shelf.example.test",
    )

    with pytest.raises(RuntimeError) as html_exc:
        HTMLExporter(one).render_body()
    assert str(bib) in str(html_exc.value)

    with pytest.raises(RuntimeError) as ast_exc:
        ASTExporter(one).build_ast()
    assert str(bib) in str(ast_exc.value)


# ---------------------------------------------------------------------------
# 4. Bug 3: Unset shelf_base_url placeholder and trailing slash
# ---------------------------------------------------------------------------


def test_unset_shelf_base_url_fails_for_cited_placeholder_entry(tmp_path):
    ast = _md_to_ast("See [@alpha].")

    with pytest.raises(Exception) as exc_info:
        citation_filter._walk(ast, SAMPLE_BIB, "")
    msg = str(exc_info.value)
    assert "alpha" in msg
    assert "shelf_base_url" in msg

    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    proc = _run_filter_cli(ast, env={"PARADOC_BIBLIOGRAPHY": str(bib)})
    assert proc.returncode == 2
    assert "alpha" in proc.stderr
    assert "shelf_base_url" in proc.stderr
    assert "{shelf_base_url}" not in proc.stdout


def test_unset_shelf_base_url_fails_inside_grouped_citation():
    ast = _md_to_ast("See [@gamma; @beta].")
    with pytest.raises(Exception) as exc_info:
        citation_filter._walk(ast, SAMPLE_BIB, "")
    assert "beta" in str(exc_info.value)
    assert "shelf_base_url" in str(exc_info.value)


def test_unset_shelf_base_url_allows_absolute_url_and_uncited_placeholder(tmp_path):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    # SAMPLE_BIB_YAML has alpha/beta with {shelf_base_url}, but only gamma (absolute URL) is cited.
    one = _make_doc(
        tmp_path,
        "doc_abs_only",
        "# Title\n\nSee [@gamma].\n",
        bibliography_file=bib,
        shelf_base_url="",
    )
    html_out = HTMLExporter(one).render_body()
    assert 'href="https://docs.example.test/gamma"' in html_out
    assert "{shelf_base_url}" not in html_out


def test_trailing_slash_in_shelf_base_url_no_double_slash():
    ast = _md_to_ast("See [@alpha; @beta, p. 3].")
    out = citation_filter._walk(ast, SAMPLE_BIB, "https://shelf.example.test/")
    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert links == [
        ("[Alpha Manual]", "https://shelf.example.test/items/alpha"),
        (links[1][0], "https://shelf.example.test/items/beta?ver=2&page=3"),
    ]
    assert "//items" not in links[0][1]
    assert "//items" not in links[1][1]


# ---------------------------------------------------------------------------
# 5. Bug 4: Shared -M metadata wiring, no os.environ mutation, no meta leaks
# ---------------------------------------------------------------------------


def test_citation_helpers_contract(tmp_path):
    from paradoc.citation import (
        BIBLIOGRAPHY_META_KEY,
        SHELF_BASE_URL_META_KEY,
        citation_args,
        citation_filters,
    )

    assert citation_filters(None) == []
    assert citation_args(None, "https://shelf.example.test") == []

    bib = tmp_path / "refs.yaml"
    assert citation_filters(bib) == [str(FILTER_PATH)]
    assert citation_args(bib, "https://shelf.example.test") == [
        "-M",
        f"{BIBLIOGRAPHY_META_KEY}={bib}",
        "-M",
        f"{SHELF_BASE_URL_META_KEY}=https://shelf.example.test",
    ]
    # Even with empty shelf_base_url, both keys are emitted so ambient env cannot leak.
    assert citation_args(bib, "") == [
        "-M",
        f"{BIBLIOGRAPHY_META_KEY}={bib}",
        "-M",
        f"{SHELF_BASE_URL_META_KEY}=",
    ]


def test_filter_reads_meta_variants_and_strips_internal_keys(tmp_path):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)

    # MetaString
    ast_str = _md_to_ast(
        "See [@alpha].",
        extra_args=[
            "-M",
            f"paradoc-bibliography={bib}",
            "-M",
            "paradoc-shelf-base-url=https://meta-str.example.test/",
        ],
    )
    proc = _run_filter_cli(
        ast_str,
        env={
            "PARADOC_BIBLIOGRAPHY": str(tmp_path / "ignored.yaml"),
            "PARADOC_SHELF_BASE_URL": "https://ambient.example.test",
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert "paradoc-bibliography" not in out["meta"]
    assert "paradoc-shelf-base-url" not in out["meta"]
    assert _link_info(_find_nodes(out, "Link")[0])[1] == "https://meta-str.example.test/items/alpha"

    # MetaInlines
    ast_inlines = _md_to_ast("See [@alpha].")
    ast_inlines["meta"] = {
        "paradoc-bibliography": {"t": "MetaInlines", "c": [{"t": "Str", "c": str(bib)}]},
        "paradoc-shelf-base-url": {
            "t": "MetaInlines",
            "c": [{"t": "Str", "c": "https://meta-inlines.example.test"}],
        },
        "title": {"t": "MetaString", "c": "Keep Me"},
    }
    proc2 = _run_filter_cli(ast_inlines)
    assert proc2.returncode == 0, proc2.stderr
    out2 = json.loads(proc2.stdout)
    assert "paradoc-bibliography" not in out2["meta"]
    assert "paradoc-shelf-base-url" not in out2["meta"]
    assert out2["meta"]["title"] == {"t": "MetaString", "c": "Keep Me"}
    assert _link_info(_find_nodes(out2, "Link")[0])[1] == "https://meta-inlines.example.test/items/alpha"

    # MetaBool (e.g. -M paradoc-shelf-base-url=false overrides ambient env var as unset)
    ast_bool = _md_to_ast("See [@alpha].")
    ast_bool["meta"] = {
        "paradoc-bibliography": {"t": "MetaString", "c": str(bib)},
        "paradoc-shelf-base-url": {"t": "MetaBool", "c": False},
    }
    proc3 = _run_filter_cli(ast_bool, env={"PARADOC_SHELF_BASE_URL": "https://ambient.example.test"})
    assert proc3.returncode == 2
    assert "alpha" in proc3.stderr


def test_standalone_cli_env_var_fallback(tmp_path):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    ast = _md_to_ast("See [@alpha; @beta, p. 9].")
    proc = _run_filter_cli(
        ast,
        env={
            "PARADOC_BIBLIOGRAPHY": str(bib),
            "PARADOC_SHELF_BASE_URL": "https://cli-env.example.test",
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    links = [_link_info(n) for n in _find_nodes(out, "Link")]
    assert links == [
        ("[Alpha Manual]", "https://cli-env.example.test/items/alpha"),
        (links[1][0], "https://cli-env.example.test/items/beta?ver=2&page=9"),
    ]


def test_exporters_do_not_mutate_env_or_leak_meta_or_ambient_vars(tmp_path, monkeypatch):
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    ambient_bib = _write_bib(
        tmp_path / "ambient.yaml",
        'references:\n  - id: alpha\n    title: Ambient Title\n    URL: "https://ambient.example.test/a"\n',
    )
    monkeypatch.setenv("PARADOC_BIBLIOGRAPHY", str(ambient_bib))
    monkeypatch.setenv("PARADOC_SHELF_BASE_URL", "https://ambient.example.test")

    # 1. Export without bibliography_file must NOT pick up ambient PARADOC_BIBLIOGRAPHY
    #    and must leave os.environ completely untouched.
    one_no_bib = _make_doc(tmp_path, "doc_no_bib", "# Title\n\nSee [@alpha].\n")
    html_no_bib = HTMLExporter(one_no_bib).render_body()
    assert "Ambient Title" not in html_no_bib
    assert "https://ambient.example.test" not in html_no_bib

    ast_no_bib = ASTExporter(one_no_bib).build_ast()
    assert _find_nodes(ast_no_bib, "Link") == []
    assert "paradoc-bibliography" not in ast_no_bib.get("meta", {})
    assert "paradoc-shelf-base-url" not in ast_no_bib.get("meta", {})

    # 2. Export with explicit bibliography_file and empty shelf_base_url="" must NOT
    #    pick up ambient PARADOC_SHELF_BASE_URL (must fail for placeholder citation).
    pytest.importorskip("yaml")
    one_empty_url = _make_doc(
        tmp_path,
        "doc_empty_url",
        "# Title\n\nSee [@alpha].\n",
        bibliography_file=bib,
        shelf_base_url="",
    )
    with pytest.raises(RuntimeError) as exc_info:
        HTMLExporter(one_empty_url).render_body()
    assert "alpha" in str(exc_info.value)

    # 3. Export with explicit bibliography_file and shelf_base_url resolves grouped citations,
    #    leaves os.environ untouched, and strips internal meta keys from AST and HTML.
    one_with_bib = _make_doc(
        tmp_path,
        "doc_with_bib",
        "# Title\n\nSee [@alpha; @beta, p. 5; @unknown].\n",
        bibliography_file=bib,
        shelf_base_url="https://explicit.example.test/",
    )
    html_with_bib = HTMLExporter(one_with_bib).render_body()
    assert 'href="https://explicit.example.test/items/alpha"' in html_with_bib
    assert 'href="https://explicit.example.test/items/beta?ver=2&amp;page=5"' in html_with_bib
    assert "@unknown" in html_with_bib
    assert "paradoc-bibliography" not in html_with_bib
    assert "paradoc-shelf-base-url" not in html_with_bib

    ast_with_bib = ASTExporter(one_with_bib).build_ast()
    links = [_link_info(n) for n in _find_nodes(ast_with_bib, "Link")]
    assert [href for _, href in links] == [
        "https://explicit.example.test/items/alpha",
        "https://explicit.example.test/items/beta?ver=2&page=5",
    ]
    assert "paradoc-bibliography" not in ast_with_bib.get("meta", {})
    assert "paradoc-shelf-base-url" not in ast_with_bib.get("meta", {})

    # Ambient env vars remain untouched throughout.
    assert os.environ["PARADOC_BIBLIOGRAPHY"] == str(ambient_bib)
    assert os.environ["PARADOC_SHELF_BASE_URL"] == "https://ambient.example.test"


def test_exporters_do_not_mutate_os_environ_during_pandoc_call(tmp_path, monkeypatch):
    """Verify exporters never write to os.environ, even transiently during pandoc execution."""
    import paradoc.io.ast.exporter as ast_mod
    import paradoc.io.html.exporter as html_mod

    assert not hasattr(html_mod, "_shelf_citation_env")
    assert not hasattr(ast_mod, "_shelf_citation_env")

    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    monkeypatch.setenv("PARADOC_BIBLIOGRAPHY", "sentinel-bib")
    monkeypatch.setenv("PARADOC_SHELF_BASE_URL", "sentinel-url")

    seen_during_pandoc: list[tuple[str | None, str | None]] = []
    real_convert = pypandoc.convert_text

    def spy_convert(*args, **kwargs):
        seen_during_pandoc.append((os.environ.get("PARADOC_BIBLIOGRAPHY"), os.environ.get("PARADOC_SHELF_BASE_URL")))
        return real_convert(*args, **kwargs)

    monkeypatch.setattr(pypandoc, "convert_text", spy_convert)

    one = _make_doc(
        tmp_path,
        "doc_env_spy",
        "# Title\n\nSee [@alpha; @beta].\n",
        bibliography_file=bib,
        shelf_base_url="https://explicit.example.test",
    )
    HTMLExporter(one).render_body()
    ASTExporter(one).build_ast()

    assert len(seen_during_pandoc) >= 2
    assert all(pair == ("sentinel-bib", "sentinel-url") for pair in seen_during_pandoc)


def test_standalone_pandoc_html_does_not_leak_internal_meta_keys(tmp_path):
    pytest.importorskip("yaml")
    from paradoc.citation import citation_args, citation_filters

    for name, content in [("full.yaml", SAMPLE_BIB_YAML), ("empty.yaml", "references: []\n")]:
        bib = _write_bib(tmp_path / name, content)
        html_out = pypandoc.convert_text(
            "# Heading\n\nSee [@alpha].\n",
            "html",
            format="markdown",
            extra_args=["--standalone", *citation_args(bib, "https://shelf.example.test")],
            filters=citation_filters(bib),
        )
        assert "paradoc-bibliography" not in html_out
        assert "paradoc-shelf-base-url" not in html_out


def test_onedoc_compile_html_end_to_end(tmp_path):
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    root = tmp_path / "compile_ok"
    (root / "00-main").mkdir(parents=True)
    (root / "00-main" / "doc.md").write_text("# Section\n\nSee [@alpha, p. 3; @beta, sec. 1.2].\n", encoding="utf-8")

    one = OneDoc(
        root,
        work_dir=tmp_path / "compile_ok_work",
        bibliography_file=bib,
        shelf_base_url="https://shelf.example.test/",
    )
    one.compile("Out", export_format="html")
    out_html = _norm_ws(next((tmp_path / "compile_ok_work").rglob("Out.html")).read_text(encoding="utf-8"))
    assert 'href="https://shelf.example.test/items/alpha?page=3"' in out_html
    assert 'href="https://shelf.example.test/items/beta?ver=2&amp;find=sec.' in out_html
    assert "paradoc-bibliography" not in out_html
    assert "paradoc-shelf-base-url" not in out_html

    # Malformed bibliography fails OneDoc.compile cleanly.
    bad_bib = _write_bib(tmp_path / "bad.yaml", "references:\n  - [unclosed\n")
    root_bad = tmp_path / "compile_bad"
    (root_bad / "00-main").mkdir(parents=True)
    (root_bad / "00-main" / "doc.md").write_text("# Section\n\nSee [@alpha].\n", encoding="utf-8")
    one_bad = OneDoc(
        root_bad,
        work_dir=tmp_path / "compile_bad_work",
        bibliography_file=bad_bib,
        shelf_base_url="https://shelf.example.test",
    )
    with pytest.raises(RuntimeError):
        one_bad.compile("Out", export_format="html")

    # Unset shelf_base_url fails OneDoc.compile cleanly when placeholder is cited.
    root_unset = tmp_path / "compile_unset"
    (root_unset / "00-main").mkdir(parents=True)
    (root_unset / "00-main" / "doc.md").write_text("# Section\n\nSee [@alpha].\n", encoding="utf-8")
    one_unset = OneDoc(
        root_unset,
        work_dir=tmp_path / "compile_unset_work",
        bibliography_file=bib,
        shelf_base_url="",
    )
    with pytest.raises(RuntimeError):
        one_unset.compile("Out", export_format="html")


def test_concurrent_exports_are_isolated(tmp_path):
    pytest.importorskip("yaml")
    bib_a = _write_bib(
        tmp_path / "bib_a.yaml",
        'references:\n  - id: item\n    title: Doc A\n    URL: "{shelf_base_url}/a"\n',
    )
    bib_b = _write_bib(
        tmp_path / "bib_b.yaml",
        'references:\n  - id: item\n    title: Doc B\n    URL: "{shelf_base_url}/b"\n',
    )

    docs = [
        _make_doc(
            tmp_path,
            f"concurrent_a_{i}",
            "# Title\n\nSee [@item].\n",
            bibliography_file=bib_a,
            shelf_base_url="https://host-a.example.test",
        )
        for i in range(3)
    ] + [
        _make_doc(
            tmp_path,
            f"concurrent_b_{i}",
            "# Title\n\nSee [@item].\n",
            bibliography_file=bib_b,
            shelf_base_url="https://host-b.example.test",
        )
        for i in range(3)
    ]

    def render(idx: int) -> tuple[int, str]:
        return idx, HTMLExporter(docs[idx]).render_body()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(render, range(len(docs))))

    for i in range(3):
        assert 'href="https://host-a.example.test/a"' in results[i]
        assert "Doc A" in results[i]
        assert "host-b" not in results[i]
    for i in range(3, 6):
        assert 'href="https://host-b.example.test/b"' in results[i]
        assert "Doc B" in results[i]
        assert "host-a" not in results[i]


# ---------------------------------------------------------------------------
# 6. Additional edge cases: empty bibliography path, citation prefixes,
#    rich fallback inlines, and inaccessible bibliography directories
# ---------------------------------------------------------------------------


def test_empty_bibliography_path_disables_filter_and_opts_out_of_default(tmp_path):
    from paradoc.citation import citation_args, citation_filters

    for disabled in (None, "", "   ", ".", pathlib.Path("")):
        assert citation_filters(disabled) == []
        assert citation_args(disabled, "https://shelf.example.test") == []

    # A real subdirectory path is NOT treated as disabled; it still fails cleanly.
    real_dir = tmp_path / "bib_dir"
    real_dir.mkdir()
    assert citation_filters(real_dir) == [str(FILTER_PATH)]
    assert citation_args(real_dir, "")[1].endswith(str(real_dir))

    # OneDoc(..., bibliography_file="") stores Path("") == Path(".") and must opt out
    # cleanly even when <source_dir>/references.yaml exists.
    root = tmp_path / "doc_opt_out"
    (root / "00-main").mkdir(parents=True)
    (root / "00-main" / "doc.md").write_text("# Heading\n\nSee [@alpha].\n", encoding="utf-8")
    _write_bib(root / "references.yaml", SAMPLE_BIB_YAML)

    one = OneDoc(
        root,
        work_dir=tmp_path / "doc_opt_out_work",
        bibliography_file="",
        shelf_base_url="https://shelf.example.test",
    )
    one.get_ast()
    html_out = HTMLExporter(one).render_body()
    assert "Alpha Manual" not in html_out
    assert "@alpha" in html_out

    ast_out = ASTExporter(one).build_ast()
    assert _find_nodes(ast_out, "Link") == []

    one_compile = OneDoc(
        root,
        work_dir=tmp_path / "doc_opt_out_compile",
        bibliography_file="",
        shelf_base_url="https://shelf.example.test",
    )
    one_compile.compile("Out", export_format="html")
    compiled_html = next((tmp_path / "doc_opt_out_compile").rglob("Out.html")).read_text(encoding="utf-8")
    assert "Alpha Manual" not in compiled_html
    assert "@alpha" in compiled_html


def test_resolved_citations_preserve_prefixes_unit_and_exporters(tmp_path):
    # Single citation with formatted prefix and locator.
    ast_single = _md_to_ast("Result [see *also* @alpha, p. 4].")
    out_single = citation_filter._walk(ast_single, SAMPLE_BIB, "https://shelf.example.test")
    para_single = out_single["blocks"][0]["c"]
    assert _find_nodes(out_single, "Emph") == [{"t": "Emph", "c": [{"t": "Str", "c": "also"}]}]
    links_single = [_link_info(n) for n in _find_nodes(out_single, "Link")]
    assert len(links_single) == 1
    assert links_single[0][1] == "https://shelf.example.test/items/alpha?page=4"
    html_single = _norm_ws(pypandoc.convert_text(json.dumps(out_single), "html", format="json"))
    assert 'see <em>also</em> <a href="https://shelf.example.test/items/alpha?page=4">[Alpha Manual, p. 4]</a>' in (
        html_single
    )
    # Prefix nodes sit before Link (never nested inside Link).
    link_idx = next(i for i, n in enumerate(para_single) if n.get("t") == "Link")
    assert para_single[link_idx - 1] == {"t": "Space"}
    assert para_single[link_idx - 2] == {"t": "Emph", "c": [{"t": "Str", "c": "also"}]}

    # Grouped resolved citations with prefixes, plus mixed resolved + unresolved with prefixes.
    ast_group = _md_to_ast("Choice [not @alpha; rather @beta] and [see @alpha; cf. @unknown].")
    out_group = citation_filter._walk(ast_group, SAMPLE_BIB, "https://shelf.example.test")
    html_group = _norm_ws(pypandoc.convert_text(json.dumps(out_group), "html", format="json"))
    assert (
        'not <a href="https://shelf.example.test/items/alpha">[Alpha Manual]</a>; '
        'rather <a href="https://shelf.example.test/items/beta?ver=2">[Beta Guide]</a>'
    ) in html_group
    assert (
        'see <a href="https://shelf.example.test/items/alpha">[Alpha Manual]</a>; '
        '<span class="citation" data-cites="unknown">[cf. @unknown]</span>'
    ) in html_group

    # Leading/trailing Space/SoftBreak on citationPrefix is stripped cleanly.
    synthetic_cite = {
        "t": "Cite",
        "c": [
            [
                {
                    "citationId": "alpha",
                    "citationPrefix": [
                        {"t": "Space"},
                        {"t": "Str", "c": "compare"},
                        {"t": "SoftBreak"},
                    ],
                    "citationSuffix": [],
                    "citationMode": {"t": "NormalCitation"},
                    "citationNoteNum": 1,
                    "citationHash": 0,
                }
            ],
            [{"t": "Str", "c": "[compare @alpha]"}],
        ],
    }
    replaced = citation_filter._transform_cite(synthetic_cite, SAMPLE_BIB, "https://shelf.example.test")
    assert replaced is not None
    assert replaced[:2] == [{"t": "Str", "c": "compare"}, {"t": "Space"}]
    assert replaced[2]["t"] == "Link"

    # End-to-end HTMLExporter and ASTExporter.
    pytest.importorskip("yaml")
    bib = _write_bib(tmp_path / "refs.yaml", SAMPLE_BIB_YAML)
    one = _make_doc(
        tmp_path,
        "doc_prefixes",
        "# Title\n\nUse [not @alpha; rather @beta] and [see *also* @alpha, p. 4].\n",
        bibliography_file=bib,
        shelf_base_url="https://shelf.example.test",
    )
    rendered_html = _norm_ws(HTMLExporter(one).render_body())
    assert 'not <a href="https://shelf.example.test/items/alpha">[Alpha Manual]</a>' in rendered_html
    assert 'rather <a href="https://shelf.example.test/items/beta?ver=2">[Beta Guide]</a>' in rendered_html
    assert 'see <em>also</em> <a href="https://shelf.example.test/items/alpha?page=4">' in rendered_html

    built_ast = ASTExporter(one).build_ast()
    assert _find_nodes(built_ast, "Emph") == [{"t": "Emph", "c": [{"t": "Str", "c": "also"}]}]
    assert len(_find_nodes(built_ast, "Link")) == 3


def test_mixed_group_fallback_preserves_rich_inline_ast_nodes():
    # Math in suffix
    ast_math = _md_to_ast("Compare [@alpha; @unknown, eq. $E=mc^2$].")
    out_math = citation_filter._walk(ast_math, SAMPLE_BIB, "https://shelf.example.test")
    cites_math = _find_nodes(out_math, "Cite")
    assert len(cites_math) == 1
    assert _find_nodes(cites_math[0]["c"][1], "Math") == [{"t": "Math", "c": [{"t": "InlineMath"}, "E=mc^2"]}]
    html_math = _norm_ws(pypandoc.convert_text(json.dumps(out_math), "html", format="json"))
    assert 'class="math inline"' in html_math or ("<math " in html_math and 'display="inline"' in html_math)
    assert "$E=mc^2$" not in html_math
    assert 'href="https://shelf.example.test/items/alpha"' in html_math

    # Link in suffix
    ast_link = _md_to_ast("Compare [@alpha; @unknown, see [Appendix A](#app)].")
    out_link = citation_filter._walk(ast_link, SAMPLE_BIB, "https://shelf.example.test")
    cites_link = _find_nodes(out_link, "Cite")
    assert len(cites_link) == 1
    inner_links = _find_nodes(cites_link[0]["c"][1], "Link")
    assert len(inner_links) == 1
    assert _link_info(inner_links[0]) == ("Appendix A", "#app")
    html_link = _norm_ws(pypandoc.convert_text(json.dumps(out_link), "html", format="json"))
    assert '<a href="#app">Appendix A</a>' in html_link

    # Emph and Quoted in prefix, plus suffix locator
    ast_rich = _md_to_ast('Compare [@alpha; see *also* "quoted" @unknown, p. 2].')
    out_rich = citation_filter._walk(ast_rich, SAMPLE_BIB, "https://shelf.example.test")
    cites_rich = _find_nodes(out_rich, "Cite")
    assert len(cites_rich) == 1
    assert _find_nodes(cites_rich[0]["c"][1], "Emph") == [{"t": "Emph", "c": [{"t": "Str", "c": "also"}]}]
    assert _find_nodes(cites_rich[0]["c"][1], "Quoted") == [
        {"t": "Quoted", "c": [{"t": "DoubleQuote"}, [{"t": "Str", "c": "quoted"}]]}
    ]
    html_rich = _norm_ws(pypandoc.convert_text(json.dumps(out_rich), "html", format="json"))
    assert "<em>also</em>" in html_rich
    assert "quoted" in html_rich
    assert "@unknown, p. 2" in html_rich

    # Suffix starting with Space does not get a duplicate Space.
    ast_space_suffix = _md_to_ast("Compare [@alpha; @unknown (2024)].")
    out_space_suffix = citation_filter._walk(ast_space_suffix, SAMPLE_BIB, "https://shelf.example.test")
    fallback_inlines = _find_nodes(out_space_suffix, "Cite")[0]["c"][1]
    for prev_node, cur_node in zip(fallback_inlines, fallback_inlines[1:]):
        assert not (prev_node.get("t") == "Space" and cur_node.get("t") == "Space")


def test_load_bibliography_permission_error_on_exists_unit(tmp_path, monkeypatch):
    target = tmp_path / "locked" / "refs.yaml"

    def deny_exists(self):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(pathlib.Path, "exists", deny_exists)

    with pytest.raises(citation_filter.CitationFilterError) as exc_info:
        citation_filter._load_bibliography(str(target))
    assert str(target) in str(exc_info.value)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root directory permission check",
)
def test_filter_cli_permission_denied_parent_dir_exits_2(tmp_path):
    locked_dir = tmp_path / "locked_parent"
    locked_dir.mkdir()
    bib = _write_bib(locked_dir / "refs.yaml", SAMPLE_BIB_YAML)
    locked_dir.chmod(0o000)
    try:
        proc = _run_filter_cli(_md_to_ast("See [@alpha]."), env={"PARADOC_BIBLIOGRAPHY": str(bib)})
    finally:
        locked_dir.chmod(0o700)

    assert proc.returncode == 2
    assert "[shelf-citation]" in proc.stderr
    assert str(bib) in proc.stderr
