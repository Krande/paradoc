import re
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from docx.opc.constants import CONTENT_TYPE as CT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.oxml import serialize_part_xml
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import parse_xml
from docx.oxml.coreprops import CT_CoreProperties
from lxml.etree import FunctionNamespace, QName
from six import binary_type, text_type

from paradoc.io.word.compose.utils import NS, format_word_date, xpath

CUSTOM_PROPERTY_FMTID = "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}"
CUSTOM_PROPERTY_TYPES = {
    "text": '<vt:lpwstr xmlns:vt="{}"/>'.format(NS["vt"]),
    "int": '<vt:i4 xmlns:vt="{}"/>'.format(NS["vt"]),
    "bool": '<vt:bool xmlns:vt="{}"/>'.format(NS["vt"]),
    "datetime": '<vt:filetime xmlns:vt="{}"/>'.format(NS["vt"]),
    "float": '<vt:r8 xmlns:vt="{}"/>'.format(NS["vt"]),
}
MIN_PID = 2  # Property IDs have to start with 2

# The names Word gives a DOCPROPERTY field of its own accord (ISO/IEC 29500-1, 17.16.5.16), in lower case.
BUILT_IN_PROPERTIES = frozenset(
    (
        "author bytes category characters characterswithspaces comments company createtime hyperlinkbase keywords "
        "lastprinted lastsavedby lastsavedtime lines manager nameofapplication odmadocid pages paragraphs "
        "revisionnumber security subject template title totaleditingtime words"
    ).split()
)


def value2vt(value):
    if isinstance(value, bool):
        el = parse_xml(CUSTOM_PROPERTY_TYPES["bool"])
        el.text = "true" if value else "false"
    elif isinstance(value, int):
        el = parse_xml(CUSTOM_PROPERTY_TYPES["int"])
        el.text = text_type(value)
    elif isinstance(value, float):
        el = parse_xml(CUSTOM_PROPERTY_TYPES["float"])
        el.text = text_type(value)
    elif isinstance(value, datetime):
        el = parse_xml(CUSTOM_PROPERTY_TYPES["datetime"])
        el.text = value.strftime("%Y-%m-%dT%H:%M:%SZ")
    elif isinstance(value, text_type):
        el = parse_xml(CUSTOM_PROPERTY_TYPES["text"])
        el.text = value
    elif isinstance(value, binary_type):
        value = value.decode("utf-8")
        el = parse_xml(CUSTOM_PROPERTY_TYPES["text"])
        el.text = value
    else:
        raise TypeError("Unsupported type {}".format(type(value)))
    return el


def vt2value(element):
    tag = QName(element).localname
    if tag == "bool":
        if element.text.lower() == "true":
            return True
        else:
            return False
    elif tag in ["i1", "i2", "i4", "int", "ui1", "ui2", "ui4", "uint"]:
        return int(element.text)
    elif tag in ["r4", "r8"]:
        return float(element.text)
    elif tag == "filetime":
        return CT_CoreProperties._parse_W3CDTF_to_datetime(element.text)
    elif tag == "lpwstr":
        return element.text if element.text else ""
    else:
        return element.text


def is_text_property(property):
    tag = QName(property).localname
    return tag in ["bstr", "lpstr", "lpwstr"]


ns = FunctionNamespace(None)


# lxml doesn't support XPath 2.0 functions
# Thus we implement lower-case() as an extension function
@ns("lower-case")
def lower_case(context, a):
    return [el.lower() for el in a]


class CustomProperties(object):
    """Custom doc properties stored in ``/docProps/custom.xml``.
    Allows updating of doc properties in a document.
    """

    def __init__(self, doc):
        self.doc = doc
        self.part = None
        self._element = None
        self.language = self.get_doc_language()

        try:
            part = doc.part.package.part_related_by(RT.CUSTOM_PROPERTIES)
        except KeyError:
            self._element = parse_xml(self._part_template())
        else:
            self.part = part
            self._element = parse_xml(part.blob)

    def _part_template(self):
        template_path = Path(__file__).parent / "templates" / "custom.xml"
        return template_path.read_bytes()

    def _update_part(self):
        if self.part is None:
            # Create a new part for custom properties
            partname = PackURI("/docProps/custom.xml")
            self.part = Part(
                partname, CT.OFC_CUSTOM_PROPERTIES, serialize_part_xml(self._element), self.doc.part.package
            )
            self.doc.part.package.relate_to(self.part, RT.CUSTOM_PROPERTIES)
            self._element = parse_xml(self.part.blob)
        else:
            self.part._blob = serialize_part_xml(self._element)

    def __getitem__(self, key):
        """Get the value of a property."""
        props = xpath(self._element, './/cp:property[lower-case(@name)="{}"]'.format(key.lower()))

        if not props:
            raise KeyError(key)

        return vt2value(props[0][0])

    def __setitem__(self, key, value):
        """Set the value of a property."""
        props = xpath(self._element, './/cp:property[lower-case(@name)="{}"]'.format(key.lower()))
        if not props:
            self.add(key, value)
            return

        value_el = props[0][0]
        new_value_el = value2vt(value)
        value_el.getparent().replace(value_el, new_value_el)

        self._update_part()

    def __delitem__(self, key):
        """Delete a property."""
        props = xpath(self._element, './/cp:property[lower-case(@name)="{}"]'.format(key.lower()))

        if not props:
            raise KeyError(key)

        props[0].getparent().remove(props[0])
        # Renumber pids
        pid = MIN_PID
        for prop in self._element:
            prop.set("pid", text_type(pid))
            pid += 1

        self._update_part()

    def get_doc_language(self):
        """We actually should determine the correct language for each field.
        Instead we simply determine the language from the first w:lang tag in
        the document, and if None are found, from the w:lang tag in the default
        style.
        """
        lang_tags = xpath(self.doc.element, ".//w:lang")
        lang_tags.extend(xpath(self.doc.styles.element, ".//w:lang"))
        # keep the first tag containing a setting for Latin languages
        latin_lang_key = "{{{}}}val".format(NS["w"])
        lang_tags = [tag for tag in lang_tags if latin_lang_key in tag.keys()]
        if lang_tags:
            language = lang_tags[0].attrib[latin_lang_key]
            # babel does not support dashes in combined language codes
            return language.replace("-", "_")
        return None

    def nullify(self, key):
        """Delete key for non text-properties, set key to empty string for
        text.
        """

        props = xpath(self._element, './/cp:property[lower-case(@name)="{}"]'.format(key.lower()))

        if not props:
            raise KeyError(key)

        if is_text_property(props[0][0]):
            self[key] = ""
        else:
            del self[key]

    def __contains__(self, item):
        props = xpath(self._element, './/cp:property[lower-case(@name)="{}"]'.format(item.lower()))
        if props:
            return True
        else:
            return False

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def add(self, name, value):
        """Add a property."""
        pids = [int(pid) for pid in xpath(self._element, ".//cp:property/@pid")]
        if pids:
            pid = max(pids) + 1
        else:
            pid = MIN_PID
        prop = parse_xml('<cp:property xmlns:cp="{}"/>'.format(NS["cp"]))
        prop.set("fmtid", CUSTOM_PROPERTY_FMTID)
        prop.set("name", name)
        prop.set("pid", text_type(pid))
        value_el = value2vt(value)
        prop.append(value_el)
        self._element.append(prop)

        self._update_part()

    def keys(self):
        if self._element is None:
            return []

        props = xpath(self._element, ".//cp:property")
        return [prop.get("name") for prop in props]

    def values(self):
        if self._element is None:
            return []

        props = xpath(self._element, ".//cp:property")
        return [vt2value(prop[0]) for prop in props]

    def items(self):
        if self._element is None:
            return []

        props = xpath(self._element, ".//cp:property")
        return [(prop.get("name"), vt2value(prop[0])) for prop in props]

    def set_properties(self, properties):
        for name, value in properties.items():
            self[name] = value

    def find_docprops_in_document(self, name=None):
        """This method searches for all doc-properties in the document and
        in section headers and footers.
        """
        return [docprop for _, element in self._stories() for docprop in self._find_docprops_in(element, name=name)]

    def _stories(self):
        """``(place, element)`` for each header and footer of the document, and for its body."""
        for section in self.doc.sections:
            all_header_footers = [
                ("header", section.first_page_header),
                ("header", section.header),
                ("header", section.even_page_header),
                ("footer", section.first_page_footer),
                ("footer", section.footer),
                ("footer", section.even_page_footer),
            ]
            # word seems to keep "hidden" header and footer definitions, so
            # even though some may have been deactivated via the
            # "different first page" or "different odd & even pages" checkboxes
            # the definitions will be accessible and also reactivated when the
            # checkboxes are re-enabled.
            # we deliberately bypass the `different_first_page_header_footer`
            # accessor method and check via the underlying `_has_definition`
            # method if the header/footer has a definition in xml.
            for place, container in all_header_footers:
                if container._has_definition and not container.is_linked_to_previous:
                    yield place, container.part.element

        yield "body", self.doc.element.body

    def _find_docprops_in(self, element, name=None):
        # First we search for the simple fields:
        docprops = [SimpleField(sfield_node) for sfield_node in xpath(element, ".//w:fldSimple")]

        # Now for the complex fields
        docprops.extend(ComplexField(parts.instr[0], parts) for parts in _complex_fields(element) if parts.instr)

        # A field of another kind has no name. Word compares the names without regard to case.
        docprops = [docprop for docprop in docprops if docprop.name is not None]
        if name is not None:
            docprops = [docprop for docprop in docprops if docprop.name.lower() == name.lower()]
        return docprops

    def fill_fields(self, properties, dry_run=False):
        """Show the given properties in the document's fields. ``dry_run``: change nothing.

        Returns ``(name, reason, place)`` for each field that keeps its text although it shows a custom property.
        """
        values = {name.lower(): value for name, value in properties.items()}
        left_alone = []
        for place, element in self._stories():
            for docprop in self._find_docprops_in(element):
                key = docprop.name.lower()
                if docprop.name and key not in values:
                    if key not in BUILT_IN_PROPERTIES:
                        left_alone.append((docprop.name, "no property of this name was given", place))
                elif docprop.problem:
                    left_alone.append((docprop.name, docprop.problem, place))
                elif not dry_run:
                    docprop.update(values[key], language=self.language)
        return left_alone

    def update_all(self):
        """Update all the document's doc-properties."""
        self.fill_fields({name: value for name, value in self.items() if value is not None})

    def update(self, name, value):
        """Update all instances of a given doc-property in the document."""
        self.fill_fields({name: value})

    def dissolve_fields(self, name):
        """Remove the property fields but keep their value.

        Only fields written as Word's dialog writes them are removed: the name, a date format if any, and
        MERGEFORMAT. The others stay fields.
        """
        for docprop in self.find_docprops_in_document(name):
            if docprop.can_be_dissolved():
                docprop.replace_field_with_value()


# A field's instruction: its kind, the property's name and the switches. A value is quoted or reaches to the
# next switch; blanks before it are optional, a closing quote may be missing, and a backslash in it is doubled.
_VALUE = r'\s*(?:["“”]((?:\\.|[^"“”\\])*)["“”]?|((?:\\\\|[^\\])*))'
_DOCPROPERTY = re.compile(r'\s*DOCPROPERTY(?![^\s"“”\\])' + _VALUE, flags=re.IGNORECASE | re.DOTALL)
_SWITCH = re.compile(r"\\(\S)" + _VALUE, flags=re.DOTALL)


def _value(quoted, unquoted):
    """The text of a ``_VALUE``."""
    text = unquoted.strip().strip('"“”') if quoted is None else quoted
    return re.sub(r"\\(.)", r"\1", text, flags=re.DOTALL).strip()


def _upper(text):
    # Letter by letter, as Word does it: a letter whose capital is two letters (ß) stays.
    return "".join(char.upper() if len(char.upper()) == 1 else char for char in text)


# What a \* switch does to the text. An apostrophe inside a word doesn't start a new one, a hyphen does.
_TEXT_FORMATS = {
    "mergeformat": lambda text: text,  # these two choose the look only
    "charformat": lambda text: text,
    "upper": _upper,
    "lower": lambda text: text.lower(),
    "firstcap": lambda text: re.sub(r"\A[\W_]*[^\W\d_]", lambda match: _upper(match.group()), text),
    "caps": lambda text: re.sub(r"(?<![^\W_])(?<![^\W_]['’])[^\W\d_]", lambda match: _upper(match.group()), text),
}


class _ComplexFieldParts(object):
    """The nodes of one complex field: its w:fldChar, w:instrText and w:t elements, without a nested field's."""

    def __init__(self, begin):
        self.begin = begin
        self.separate = None
        self.end = None
        self.instr = []
        self.texts = []
        self.nested = False


def _complex_fields(root):
    """The parts of each complete complex field in the element. The nodes of one can be spread over several
    runs, or stand in a single one."""
    w = "{{{}}}".format(NS["w"])
    fields, open_fields = [], []
    for node in root.iter(w + "fldChar", w + "instrText", w + "t", w + "fldSimple"):
        tag = QName(node).localname
        kind = node.get(w + "fldCharType") if tag == "fldChar" else None
        if kind == "begin":
            if open_fields:
                open_fields[-1].nested = True
            open_fields.append(_ComplexFieldParts(node))
        elif not open_fields:
            continue
        elif kind == "separate":
            open_fields[-1].separate = node
        elif kind == "end":
            field = open_fields.pop()
            field.end = node
            fields.append(field)
        elif tag == "fldSimple":
            open_fields[-1].nested = True
        elif tag == "instrText" and open_fields[-1].separate is None:
            open_fields[-1].instr.append(node)
        elif tag == "t" and open_fields[-1].separate is not None:
            open_fields[-1].texts.append(node)
    return fields


def _show_text(texts, value):
    """Write the value into the first w:t and drop the others, which hold the rest of the old text."""
    first_run = texts[0].getparent()
    texts[0].text = value
    for text in texts[1:]:
        run = text.getparent()
        if run is first_run or xpath(run, "w:fldChar"):
            run.remove(text)
        elif run.getparent() is not None:
            run.getparent().remove(run)


class FieldBase(object):
    """Class used to represent a docproperty field in the document.xml."""

    fieldname_and_format_search_expr = re.compile(
        r'DOCPROPERTY +"{0,1}([^\\]*?)"{0,1} +(?:\\\@ +"{0,1}([^\\]*?)"{0,1} +){0,1}\\\* MERGEFORMAT', flags=re.UNICODE
    )

    def __init__(self, field_node):
        self.node = field_node
        self.text_formats = []
        self.problem = None  # why the field can't be filled in
        self.name, self.date_format = self._parse_fieldname_and_format()
        if not self.date_format:
            self.date_format = "short"

    def _format_value(self, value, language=None):
        text = self._value_as_text(value)
        for text_format in self.text_formats:
            text = _TEXT_FORMATS[text_format](text)
        return text

    def _value_as_text(self, value):
        if isinstance(value, bool):
            return "Y" if value else "N"
        elif isinstance(value, datetime):
            if self.date_format == "short":
                # Default short format
                return value.strftime("%m/%d/%Y")
            return format_word_date(value, self.date_format)
        else:
            return text_type(value)

    def update(self, value, language=None):
        """Sets the value of the docproperty in the document"""
        raise NotImplementedError()

    def replace_field_with_value(self):
        """Removes the field from the document, replacing it with
        its value.
        """
        raise NotImplementedError()

    def _get_fieldname_string(self):
        raise NotImplementedError()

    def _parse_fieldname_and_format(self):
        instruction = self._get_fieldname_string()
        match = _DOCPROPERTY.match(instruction)
        if match is None:
            return None, None
        name, date_format, unknown = _value(*match.groups()), None, []
        for switch in _SWITCH.finditer(instruction, match.end()):
            value = _value(*switch.groups()[1:])
            if switch.group(1) == "@":
                date_format = value
            elif switch.group(1) == "*" and value.lower() in _TEXT_FORMATS:
                self.text_formats.append(value.lower())
            else:
                unknown.append(switch.group().strip())
        if self._holds_a_field():
            self.problem = "there is another field inside it"
        elif not name:
            self.problem = "it names no property"
        elif unknown:
            self.problem = "paradoc doesn't know its switch {}".format(" ".join(unknown))
        elif self._spans_paragraphs():
            self.problem = "it spans several paragraphs"
        return name, date_format

    def _holds_a_field(self):
        raise NotImplementedError()

    def _spans_paragraphs(self):
        raise NotImplementedError()

    def can_be_dissolved(self):
        """Whether :meth:`CustomProperties.dissolve_fields` removes the field."""
        return self.fieldname_and_format_search_expr.search(self._get_fieldname_string()) is not None


class SimpleField(FieldBase):
    """Represents a simple field, i.e. <w:fldSimple> node in the
    document.xml, its body containing the value of the field.
    self.node here is the <w:fldSimple> node.
    """

    attr_name = "{{{}}}instr".format(NS["w"])

    def _get_fieldname_string(self):
        return self.node.get(self.attr_name, "")

    def _holds_a_field(self):
        return bool(xpath(self.node, ".//w:fldSimple | .//w:fldChar"))

    def _spans_paragraphs(self):
        return bool(xpath(self.node, ".//w:p"))

    def update(self, value, language=None):
        texts = xpath(self.node, ".//w:t")
        if not texts:
            run = parse_xml('<w:r xmlns:w="{}"><w:t/></w:r>'.format(NS["w"]))
            self.node.append(run)
            texts = [run[0]]
        _show_text(texts, self._format_value(value, language=language))

    def replace_field_with_value(self):
        parent = self.node.getparent()
        index = list(parent).index(self.node)
        w_r = deepcopy(self.node[0])
        parent.remove(self.node)
        parent.insert(index, w_r)


class InvalidComplexField(Exception):
    """This exception is raised when a complex field cannot
    be handled correctly."""


class ComplexField(FieldBase):
    """Represents a complex field, i.e. a several <w:r> nodes delimited by runs
    containing <w:fldChar w:fldCharType="begin"/> and <w:fldChar w:fldCharType="end"/>.
    In these fields, the actual value is stored in <w:r> nodes that come after a
    <w:r><w:fldChar w:fldCharType="separate"/></w:r> node.
    """

    XPATH_PRECEDING_BEGINS = './preceding-sibling::w:r/w:fldChar[@w:fldCharType="begin"]/..'
    XPATH_FOLLOWING_ENDS = './following-sibling::w:r/w:fldChar[@w:fldCharType="end"]/..'
    XPATH_FOLLOWING_SEPARATES = './following-sibling::w:r/w:fldChar[@w:fldCharType="separate"]/..'
    XPATH_TEXTS = "w:instrText"

    def __init__(self, field_node, parts=None):
        # run and paragraph containing the field
        self.w_r = field_node.getparent()
        self.w_p = self.w_r.getparent()
        if parts is None:
            fields = _complex_fields(field_node.getroottree().getroot())
            parts = next((field for field in fields if any(node is field_node for node in field.instr)), None)
        if parts is None:
            raise InvalidComplexField("Complex field without begin or end node is not supported")
        self.parts = parts
        super(ComplexField, self).__init__(field_node)

    def _get_fieldname_string(self):
        """The instruction can be split up in several instrText nodes, at any place."""
        return "".join(node.text or "" for node in self.parts.instr)

    def _holds_a_field(self):
        return self.parts.nested

    def _spans_paragraphs(self):
        nodes = [self.parts.begin, self.parts.end, *self.parts.texts]
        return len({next(node.iterancestors("{{{}}}p".format(NS["w"])), None) for node in nodes}) > 1

    def can_be_dissolved(self):
        # Only when the parts are runs of their own beside each other.
        parts = self.parts
        nodes = [parts.begin, parts.instr[0], parts.end] + ([] if parts.separate is None else [parts.separate])
        runs = {node.getparent() for node in nodes}
        return (
            super(ComplexField, self).can_be_dissolved()
            and not parts.nested
            and len(runs) == len(nodes)
            and all(run.getparent() is self.w_p for run in runs)
        )

    @property
    def begin_run(self):
        begins = xpath(self.w_r, self.XPATH_PRECEDING_BEGINS)
        if not begins:
            msg = "Complex field without begin node is not supported"
            raise InvalidComplexField(msg)
        return begins[-1]

    @property
    def end_run(self):
        if not hasattr(self, "_end_run"):
            ends = xpath(self.w_r, self.XPATH_FOLLOWING_ENDS)
            if not ends:
                msg = "Complex field without end node is not supported"
                raise InvalidComplexField(msg)
            self._end_run = ends[0]
        return self._end_run

    def get_separate_run(self):
        """The ooxml format standard says that the separate node is optional,
        so we check whether we find one in our complex field, otherwise
        we return None."""
        separates = xpath(self.w_r, self.XPATH_FOLLOWING_SEPARATES)
        if not separates:
            return None

        separate = separates[0]
        if not self.w_p.index(separate) < self.w_p.index(self.end_run):
            return None

        return separate

    @property
    def _runs(self):
        return xpath(self.begin_run, "./following-sibling::w:r")

    def get_runs_for_update(self):
        """
        Get run fields after <w:r><w:fldChar w:fldCharType="separate"/></w:r>
        """
        end_index = self.w_p.index(self.end_run)
        separate_run = self.get_separate_run()

        # if there is no separate, we have no value to update
        if separate_run is None:
            return []

        separate_index = self.w_p.index(separate_run)
        return [run for run in self._runs if self.w_p.index(run) > separate_index and self.w_p.index(run) < end_index]

    def get_runs_to_replace_field_with_value(self):
        """
        Get all <w:r> nodes between <w:fldChar w:fldCharType="begin"/>
        and <w:fldChar w:fldCharType="separate"/> including boundaries,
        plus the <w:fldChar w:fldCharType="end"/> node
        """
        separate_run = self.get_separate_run()

        # If there is no separate, then the field has no value
        # meaning we can remove the whole field.
        if separate_run is None:
            end_index = self.w_p.index(self.end_run)
            runs = [run for run in self._runs if self.w_p.index(run) < end_index]
        else:
            separate_index = self.w_p.index(separate_run)
            runs = [run for run in self._runs if self.w_p.index(run) <= separate_index]
        runs.insert(0, self.begin_run)
        runs.append(self.end_run)
        return runs

    def update(self, value, language=None):
        value = self._format_value(value, language=language)
        if self.parts.texts:
            _show_text(self.parts.texts, value)
            return

        # There is no text yet: add a run with the value, and the
        # <w:fldChar w:fldCharType="separate"/> before it if that is missing too.
        # The run with the "begin" node is the template of both, for its
        # formatting (w:rPr).
        def new_run(node):
            run = deepcopy(self.parts.begin.getparent())
            for child in list(run):
                if QName(child).localname != "rPr":
                    run.remove(child)
            run.append(node)
            return run

        text = parse_xml('<w:t xmlns:w="{}"></w:t>'.format(NS["w"]))
        text.text = value
        separate, end = self.parts.separate, self.parts.end
        new_nodes = [text]
        if separate is None:
            separate = deepcopy(self.parts.begin)
            separate.set("{{{}}}fldCharType".format(NS["w"]), "separate")
            new_nodes.insert(0, separate)

        end_run = end.getparent()
        if len(xpath(end_run, "w:fldChar | w:instrText")) > 1:
            # The end shares its run with other parts of the field, so the new nodes go into that run.
            for node in new_nodes:
                end.addprevious(node)
        else:
            for node in new_nodes:
                end_run.addprevious(new_run(node))
        self.parts.separate = separate
        self.parts.texts = [text]

    def replace_field_with_value(self):
        # Get list of <w:r> nodes for removal
        runs_to_remove = self.get_runs_to_replace_field_with_value()
        for run in runs_to_remove:
            self.w_p.remove(run)
