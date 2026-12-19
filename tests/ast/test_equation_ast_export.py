"""Test that equations are properly exported in the AST JSON format for frontend rendering."""


def test_equation_ast_structure(doc_lorum_ast):
    """Test that equations are exported as Math elements in the AST with proper structure."""
    ast = doc_lorum_ast

    blocks = ast.get("blocks", [])
    assert len(blocks) > 0, "AST should contain blocks"

    # Find all Math elements in the AST
    math_elements = []

    def find_math_in_inlines(inlines):
        """Recursively find Math elements in inline content."""
        if not isinstance(inlines, list):
            return

        for inline in inlines:
            if isinstance(inline, dict):
                if inline.get("t") == "Math":
                    math_elements.append(inline)
                # Recursively check nested structures
                if "c" in inline and isinstance(inline["c"], list):
                    for item in inline["c"]:
                        if isinstance(item, list):
                            find_math_in_inlines(item)

    def find_math_in_blocks(blks):
        """Recursively find Math elements in blocks."""
        for block in blks:
            if isinstance(block, dict):
                block_type = block.get("t")

                # Check Para and Plain blocks for inline math
                if block_type in ["Para", "Plain"]:
                    content = block.get("c", [])
                    if isinstance(content, list):
                        find_math_in_inlines(content)

                # Check Div blocks recursively
                elif block_type == "Div":
                    content = block.get("c", [])
                    if len(content) >= 2 and isinstance(content[1], list):
                        find_math_in_blocks(content[1])

                # Check other block types that might contain blocks
                elif block_type in ["BlockQuote", "BulletList", "OrderedList"]:
                    content = block.get("c", [])
                    if isinstance(content, list):
                        find_math_in_blocks(content)

    find_math_in_blocks(blocks)

    # doc_lorum has equations like E=mc^2 and diffusion equation
    assert len(math_elements) > 0, "Expected to find Math elements in doc_lorum"

    # Verify structure of Math elements
    for math_elem in math_elements:
        assert math_elem.get("t") == "Math", f"Expected type 'Math', got {math_elem.get('t')}"

        content = math_elem.get("c")
        assert content is not None, "Math element should have content"
        assert isinstance(content, list), "Math content should be a list"
        assert len(content) == 2, f"Math content should have 2 elements [type, latex], got {len(content)}"

        math_type = content[0]
        latex_str = content[1]

        # Math type should be a dict with 't' key
        assert isinstance(math_type, dict), f"Math type should be dict, got {type(math_type)}"
        assert "t" in math_type, "Math type should have 't' key"
        assert math_type["t"] in [
            "InlineMath",
            "DisplayMath",
        ], f"Math type should be InlineMath or DisplayMath, got {math_type['t']}"

        # LaTeX string should be a string
        assert isinstance(latex_str, str), f"LaTeX should be string, got {type(latex_str)}"
        assert len(latex_str) > 0, "LaTeX string should not be empty"

    # Display math ($$ ... $$) stays distinguishable from inline math.
    assert any(m["c"][0]["t"] == "DisplayMath" for m in math_elements), "Expected display math ($$) in doc_lorum"

    print(f"\n✓ Found {len(math_elements)} Math elements in AST")
    for i, math_elem in enumerate(math_elements[:5]):  # Print first 5
        math_type = math_elem["c"][0]["t"]
        latex = math_elem["c"][1][:50]  # First 50 chars
        print(f"  Math {i+1}: {math_type} - {latex}")
