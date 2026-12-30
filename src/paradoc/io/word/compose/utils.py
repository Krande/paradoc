import re

from docx.oxml.ns import nsmap
from docx.oxml.xmlchemy import BaseOxmlElement

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "asvg": "http://schemas.microsoft.com/office/drawing/2016/SVG/main",
    "cp": "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties",
    "o": "urn:schemas-microsoft-com:office:office",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "v": "urn:schemas-microsoft-com:vml",
    "vt": "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
}
nsmap.update(NS)


def xpath(element, xpath_str):
    """Performs an XPath query on the given element and returns all matching
    elements.
    Works with lxml.etree._Element and with
    docx.oxml.xmlchemy.BaseOxmlElement elements.
    """
    if isinstance(element, BaseOxmlElement):
        return element.xpath(xpath_str)
    else:
        return element.xpath(xpath_str, namespaces=NS)


# English on every machine, unlike calendar.month_name and strftime, which follow the process's locale.
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# The items of a Word date format (the \@ switch). M is the month and m the minute, H counts to 24 and h
# to 12; the other letters mean the same in both cases. A closing quote may be missing.
# https://support.microsoft.com/en-us/office/format-field-results-baa61f5a-5636-4f11-ab4f-6c36ae43508c
_DATE_ITEM = re.compile(r"'([^']*)'?|[aA][mM]/[pP][mM]|[yY]{1,4}|M{1,4}|[dD]{1,4}|H{1,2}|h{1,2}|m{1,2}|[sS]{1,2}")


def format_word_date(value, word_format):
    """The datetime as text in a Word date format, e.g. ``d MMMM yyyy``.

    Names of days and months are English, whatever the language of the machine or the document. (Word
    itself uses the language of the field's text when it updates the field.) What is no item of a date
    format stays as it is.
    """

    def item_text(match):
        item = match.group()
        if match.group(1) is not None:
            return match.group(1)
        if "/" in item:
            return "AM" if value.hour < 12 else "PM"  # upper case for am/pm too, as in Word
        letter, length = item[0], len(item)
        if letter in "yY":
            return f"{value.year:04d}" if length > 2 else f"{value.year % 100:02d}"
        if length > 2:  # only months and days have names
            name = MONTHS[value.month - 1] if letter == "M" else WEEKDAYS[value.weekday()]
            return name if length == 4 else name[:3]
        number = {
            "M": value.month,
            "d": value.day,
            "D": value.day,
            "H": value.hour,
            "h": value.hour % 12 or 12,
            "m": value.minute,
            "s": value.second,
            "S": value.second,
        }[letter]
        return f"{number:0{length}d}"

    return _DATE_ITEM.sub(item_text, word_format)
