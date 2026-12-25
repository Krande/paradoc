from docx import Document
from exported_content import assert_same, read_docx

from paradoc import MY_DOCX_TMPL


def test_basic_document_from_template(tmp_path):
    """The shipped DOCX template carries the heading and appendix styles the exporter uses, and
    they number the headings."""
    document = Document(MY_DOCX_TMPL)
    document.add_paragraph("My Main Report", style="Heading 1")
    document.add_paragraph("A subheading", style="Heading 2")
    document.add_paragraph("A subheading of a Subheading", style="Heading 3")
    document.add_page_break()
    document.add_paragraph("My Appendix", style="Appendix")
    document.add_paragraph("A subheading of my app", style="Appendix X.1")
    document.add_paragraph("A subheading of a subheading in my app", style="Appendix X.2")

    document.save(tmp_path / "my_demo.docx")

    expected = [
        ("heading", 1, "1", "My Main Report"),
        ("heading", 2, "1.1", "A subheading"),
        ("heading", 3, "1.1.1", "A subheading of a Subheading"),
        ("heading", 1, "Appendix A", "My Appendix"),
        ("heading", 2, "A.1", "A subheading of my app"),
        ("heading", 3, "A.1.1", "A subheading of a subheading in my app"),
    ]
    assert_same(read_docx(tmp_path / "my_demo.docx"), expected)
