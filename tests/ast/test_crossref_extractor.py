"""Test the CrossRefExtractor on the doc_lorum example document."""

from paradoc.io.ast.crossref_extractor import CrossRefExtractor


def test_crossref_extractor_doc_lorum(doc_lorum_ast):
    """Test CrossRefExtractor on doc_lorum document.

    This test verifies that the extractor correctly identifies all figures, tables,
    equations and their cross-references in the doc_lorum example document.
    """
    extractor = CrossRefExtractor(doc_lorum_ast)
    data = extractor.extract()

    # Validate the extracted data
    stats = data.validate()

    # doc_lorum has 15 figures (from populate_database.py)
    # Figures: historical_trends, data_framework, statistical_workflow, primary_results,
    # comparative_analysis, error_analysis, theory_comparison, system_architecture,
    # performance_benchmarks, time_series, computational_results, correlation_matrix,
    # distributions, surface_plot, box_plots
    # Plus one additional figure defined directly in markdown: qc-workflow
    assert stats["figures"] == 16, f"Expected 16 figures, found {stats['figures']}"

    # doc_lorum has 10 tables (from populate_database.py)
    # Tables: current_metrics, measurement_specs, validation_results, quantitative_metrics,
    # comparison_data, implementation_guide, component_specs, raw_data_set1, raw_data_set2,
    # algorithm_performance
    # Plus one additional table defined directly in markdown: validation-criteria
    assert stats["tables"] == 11, f"Expected 11 tables, found {stats['tables']}"

    # Note: Equations (eq:energy, eq:diffusion) are cited in the document but not currently
    # extracted as targets by the CrossRefExtractor. This is a known limitation.
    # The extractor may need updates to handle display math blocks with {#eq:id} syntax.
    # For now, we just verify that the equation citations exist.

    # Cross-reference citations:
    # From grep search: 17 figure refs, 10 table refs, 2 equation refs
    # Note: some figures are referenced multiple times
    # Figure refs: historical_trends (1), data_framework (1), statistical_workflow (1),
    # primary_results (2), comparative_analysis (1), error_analysis (1), theory_comparison (1),
    # system_architecture (1), performance_benchmarks (1), time_series (1), computational_results (1),
    # correlation_matrix (1), distributions (1), surface_plot (1), box_plots (1), qc-workflow (1)
    # Total figure citations: 17

    # Table refs: current_metrics (1), measurement_specs (1), validation_results (1),
    # quantitative_metrics (1), comparison_data (1), implementation_guide (1),
    # component_specs (1), raw_data_set1 (1), raw_data_set2 (1), algorithm_performance (1)
    # Total table citations: 10

    # Equation refs: energy (1), diffusion (1) - now properly extracted as Span targets
    # Total equation citations: 2

    total_expected_citations = 17 + 10 + 2  # 29 total
    assert (
        stats["total_citations"] == total_expected_citations
    ), f"Expected {total_expected_citations} citations, found {stats['total_citations']}"

    # All citations should now have corresponding targets
    assert (
        stats["dangling_citations"] == 0
    ), f"Expected 0 dangling citations, found {stats['dangling_citations']}: {data.dangling_citations}"

    # Verify specific figures exist
    assert "historical_trends" in data.figures, "Expected 'historical_trends' figure"
    assert "primary_results" in data.figures, "Expected 'primary_results' figure"
    assert "qc-workflow" in data.figures, "Expected 'qc-workflow' figure (from markdown)"

    # Verify specific tables exist
    assert "current_metrics" in data.tables, "Expected 'current_metrics' table"
    assert "validation-criteria" in data.tables, "Expected 'validation-criteria' table (from markdown)"

    # Verify specific equations exist (now properly extracted from Span elements)
    assert "energy" in data.equations, "Expected 'energy' equation"
    assert "diffusion" in data.equations, "Expected 'diffusion' equation"

    # Verify equation content was extracted
    energy_eq = data.equations.get("energy")
    if energy_eq:
        assert energy_eq.caption_text is not None, "Expected energy equation to have LaTeX content"
        assert (
            "mc^2" in energy_eq.caption_text or "E" in energy_eq.caption_text
        ), f"Expected energy equation LaTeX, got: {energy_eq.caption_text}"

    # Verify that primary_results is referenced twice
    primary_results_citations = data.get_citations_for_target("fig:primary_results")
    assert (
        len(primary_results_citations) == 2
    ), f"Expected 2 citations for 'fig:primary_results', found {len(primary_results_citations)}"

    # Targets cited together in one line are each counted once.
    citation_counts = stats["citation_counts"]
    assert citation_counts.get("fig:primary_results", 0) == 2
    for target in ("tbl:raw_data_set1", "tbl:raw_data_set2", "eq:energy", "eq:diffusion"):
        assert citation_counts.get(target, 0) == 1, f"Expected 1 citation for {target}"
    assert isinstance(stats["unreferenced_targets"], list)

    print("\n[OK] CrossRefExtractor test passed!")
    print(f"  Figures: {stats['figures']}")
    print(f"  Tables: {stats['tables']}")
    print(f"  Equations: {stats['equations']}")
    print(f"  Total citations: {stats['total_citations']}")
    print(f"  Dangling citations: {stats['dangling_citations']}")
