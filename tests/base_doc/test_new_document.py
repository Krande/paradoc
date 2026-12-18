from paradoc import OneDoc


def test_a_new_document_gets_its_folders_and_compiles_empty(tmp_path):
    """create_dirs=True makes the main and appendix folders; a document with no content still builds."""
    one = OneDoc(tmp_path / "new_doc", work_dir=tmp_path / "work", create_dirs=True)

    assert one.main_dir.is_dir()
    assert one.app_dir.is_dir()

    one.compile("new_doc", auto_open=False, export_format="docx")
    assert (tmp_path / "work" / "_dist" / "new_doc.docx").exists()
