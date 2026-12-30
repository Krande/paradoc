"""A DOCPROPERTY field with a date format (the \\@ switch) shows a date property in that format."""

import calendar
from datetime import datetime

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from paradoc import MY_DOCX_TMPL, MY_DOCX_TMPL_BLANK, OneDoc
from paradoc.io.word.compose.properties import SimpleField

MORNING = datetime(2026, 5, 1, 9, 5, 7)  # a Friday
AFTERNOON = datetime(2026, 12, 24, 15, 4, 30)  # a Thursday
MIDNIGHT = datetime(2026, 5, 1, 0, 0)
NOON = datetime(2026, 5, 1, 12, 0)


def _simple(instr: str) -> str:
    instr = instr.replace('"', "&quot;")
    return f'<w:p {nsdecls("w")}><w:fldSimple w:instr="{instr}"><w:r><w:t>old</w:t></w:r></w:fldSimple></w:p>'


def _complex(instr: str) -> str:
    return (
        f"<w:p {nsdecls('w')}>"
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve">{instr}</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:t>old</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        "</w:p>"
    )


def _shown(value: datetime, date_format: str) -> str:
    paragraph = parse_xml(_simple(f' DOCPROPERTY  Issued \\@ "{date_format}"  \\* MERGEFORMAT '))
    SimpleField(paragraph[0]).update(value)
    return "".join(t.text for t in paragraph.iter(qn("w:t")))


@pytest.mark.parametrize(
    "value, date_format, expected",
    [
        (MORNING, "yyyy-MM-dd", "2026-05-01"),
        (MORNING, "d MMMM yyyy", "1 May 2026"),
        (MORNING, "y yy yyyy", "26 26 2026"),
        (MORNING, "YY YYYY", "26 2026"),
        (datetime(2005, 5, 1), "yy", "05"),
        (MORNING, "M MM MMM MMMM", "5 05 May May"),
        (AFTERNOON, "M MM MMM MMMM", "12 12 Dec December"),
        (MORNING, "d dd ddd dddd", "1 01 Fri Friday"),
        (AFTERNOON, "D DD DDD DDDD", "24 24 Thu Thursday"),
        (MORNING, "h hh H HH", "9 09 9 09"),
        (AFTERNOON, "h hh H HH", "3 03 15 15"),
        (MORNING, "m mm s ss", "5 05 7 07"),
        (AFTERNOON, "m mm s ss", "4 04 30 30"),
        (MORNING, "h:mm am/pm", "9:05 AM"),
        (AFTERNOON, "h:mm AM/PM", "3:04 PM"),
        (MIDNIGHT, "h:mm am/pm, HH:mm", "12:00 AM, 00:00"),
        (NOON, "hh:mm AM/PM, H:mm", "12:00 PM, 12:00"),
        (MORNING, "ddMMyyyyHHmm", "010520260905"),
        (MORNING, "'day' d 'of' MMMM", "day 1 of May"),
        (MORNING, "yyyy-MM-dd'T'HH:mm:ss", "2026-05-01T09:05:07"),
        (MORNING, "d. MMM, yyyy (100%)", "1. May, 2026 (100%)"),
        (MORNING, "%Y/M", "%26/5"),
    ],
)
def test_a_date_is_shown_in_the_fields_format(value, date_format, expected):
    assert _shown(value, date_format) == expected


def test_every_month_and_weekday_has_its_english_name():
    # The calendar module's names follow the locale; no test sets one, so they are English here.
    for month in range(1, 13):
        assert _shown(datetime(2026, month, 1), "MMMM MMM") == (
            f"{calendar.month_name[month]} {calendar.month_abbr[month]}"
        )
    for day in range(1, 8):
        weekday = datetime(2026, 5, day).weekday()
        assert _shown(datetime(2026, 5, day), "dddd ddd") == (
            f"{calendar.day_name[weekday]} {calendar.day_abbr[weekday]}"
        )


@pytest.mark.parametrize("field", [_simple, _complex])
def test_an_export_shows_the_date_in_header_footer_and_body(tmp_path, field):
    formats = {
        ' \\@ "yyyy-MM-dd"': "2026-05-01",
        ' \\@ "d MMMM yyyy h:mm am/pm"': "1 May 2026 9:05 AM",
        "": "05/01/2026",
    }
    template = Document(str(MY_DOCX_TMPL))
    section = template.sections[0]
    for part in (section.header, section.footer):
        part.is_linked_to_previous = False
    for switch in formats:
        instr = f" DOCPROPERTY  Issued{switch}  \\* MERGEFORMAT "
        section.header._element.append(parse_xml(field(instr)))
        section.footer._element.append(parse_xml(field(instr)))
    for position, switch in enumerate(formats):
        instr = f" DOCPROPERTY  Issued{switch}  \\* MERGEFORMAT "
        template.element.body.insert(position, parse_xml(field(instr)))
    template.save(str(tmp_path / "template.docx"))

    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    (src / "00-main" / "01-intro.md").write_text("# Introduction\n\nText.\n", encoding="utf-8")
    one = OneDoc(src, work_dir=tmp_path / "work")
    one.compile(
        "report",
        export_format="docx",
        update_docx_with_com=False,
        main_tmpl=tmp_path / "template.docx",
        app_tmpl=MY_DOCX_TMPL_BLANK,
        document_properties={"Issued": MORNING},
    )

    out = Document(str(one.dist_dir / "report.docx"))
    section = out.sections[0]
    for element in (section.header._element, section.footer._element, out.element.body):
        shown = []
        for paragraph in element.iter(qn("w:p")):
            instr = [node.text for node in paragraph.iter(qn("w:instrText"))]
            instr += [node.get(qn("w:instr")) for node in paragraph.iter(qn("w:fldSimple"))]
            if "DOCPROPERTY  Issued" in "".join(instr):
                shown.append("".join(t.text or "" for t in paragraph.iter(qn("w:t"))))
        assert shown == list(formats.values())
