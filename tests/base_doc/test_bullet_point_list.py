from paradoc import OneDoc


def test_bullet_point_list(files_dir, tmp_path):
    source_dir = files_dir / "doc_bullet_points"
    dest = tmp_path / "bullet_points/bullet_points.docx"

    one = OneDoc(source_dir, work_dir=dest.parent)
    one.compile(dest.stem)
