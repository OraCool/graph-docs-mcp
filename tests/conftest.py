"""Builds minimal .docx files in memory for the docx engine tests."""

import io
import zipfile
from xml.sax.saxutils import escape

import pytest

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_DECL = f'xmlns:w="{W_NS}" xmlns:r="{R_NS}"'

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/header1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
    '<Override PartName="/word/footer1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
    "</Types>"
)
ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/></Relationships>'
)
DOC_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rIdH" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" '
    'Target="header1.xml"/>'
    '<Relationship Id="rIdF" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" '
    'Target="footer1.xml"/>'
    '<Relationship Id="rIdL" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
    'Target="https://example.com/" TargetMode="External"/>'
    "</Relationships>"
)


def para(text: str) -> str:
    return f'<w:p><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'


def body_xml(inner: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<w:document {NS_DECL}><w:body>{inner}<w:sectPr/></w:body></w:document>"
    ).encode("utf-8")


def part_xml(tag: str, inner: str) -> bytes:
    return (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:{tag} {NS_DECL}>{inner}</w:{tag}>'
    ).encode("utf-8")


def build_docx(document_inner: str, header_inner: str | None = None, footer_inner: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", ROOT_RELS)
        z.writestr("word/document.xml", body_xml(document_inner))
        z.writestr("word/_rels/document.xml.rels", DOC_RELS)
        if header_inner is not None:
            z.writestr("word/header1.xml", part_xml("hdr", header_inner))
        if footer_inner is not None:
            z.writestr("word/footer1.xml", part_xml("ftr", footer_inner))
        z.writestr("word/styles.xml", part_xml("styles", ""), compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()


@pytest.fixture(name="build_docx")
def build_docx_fixture():
    return build_docx


@pytest.fixture
def docx_with():
    """Factory: one paragraph per string, plus optional header/footer paragraphs."""

    def make(paragraphs: list[str], header: list[str] | None = None, footer: list[str] | None = None) -> bytes:
        return build_docx(
            "".join(para(p) for p in paragraphs),
            None if header is None else "".join(para(p) for p in header),
            None if footer is None else "".join(para(p) for p in footer),
        )

    return make


@pytest.fixture
def docx_split() -> bytes:
    """Token "{{ИМЯ_RU}}" split by Word into runs with proofErr, bookmark and lang changes between them."""
    inner = (
        "<w:p>"
        '<w:r><w:t xml:space="preserve">Имя: {{ИМЯ_</w:t></w:r>'
        '<w:proofErr w:type="spellStart"/>'
        '<w:bookmarkStart w:id="0" w:name="b0"/>'
        '<w:r><w:rPr><w:lang w:val="en-US"/></w:rPr><w:t>R</w:t></w:r>'
        '<w:bookmarkEnd w:id="0"/>'
        '<w:r><w:rPr><w:lang w:val="ru-RU"/></w:rPr><w:t>U}</w:t></w:r>'
        '<w:proofErr w:type="spellEnd"/>'
        '<w:r><w:t xml:space="preserve">} конец</w:t></w:r>'
        "</w:p>"
    )
    return build_docx(inner)


@pytest.fixture
def docx_with_header(docx_with) -> bytes:
    return docx_with(["Тело {{A}}"], header=["Шапка {{H}}"], footer=["Подвал {{F}}"])


@pytest.fixture
def docx_hyperlink() -> bytes:
    inner = (
        "<w:p><w:r><w:t xml:space=\"preserve\">См. </w:t></w:r>"
        '<w:hyperlink r:id="rIdL"><w:r><w:t>{{LI</w:t></w:r><w:r><w:t>NK}}</w:t></w:r></w:hyperlink>'
        '<w:smartTag w:uri="u" w:element="e"><w:r><w:t>{{TAG}}</w:t></w:r></w:smartTag>'
        "<w:sdt><w:sdtContent><w:r><w:t>{{SDT}}</w:t></w:r></w:sdtContent></w:sdt>"
        '<w:fldSimple w:instr="MERGEFIELD x"><w:r><w:t>{{FLD}}</w:t></w:r></w:fldSimple>'
        "</w:p>"
    )
    return build_docx(inner)


@pytest.fixture
def docx_textbox() -> bytes:
    """A text box (with its VML fallback) inside a body paragraph; each has its own w:p."""
    box = '<w:txbxContent><w:p><w:r><w:t>{{BOX}}</w:t></w:r></w:p></w:txbxContent>'
    inner = (
        '<w:p><w:r><w:t xml:space="preserve">До {{OUT}} </w:t></w:r>'
        '<w:r><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f"<mc:Choice Requires=\"wps\"><w:drawing>{box}</w:drawing></mc:Choice>"
        f"<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback>"
        "</mc:AlternateContent></w:r>"
        '<w:r><w:t xml:space="preserve"> после</w:t></w:r></w:p>'
    )
    return build_docx(inner)


@pytest.fixture
def docx_table() -> bytes:
    inner = (
        para("Перед таблицей")
        + "<w:tbl><w:tr>"
        + "<w:tc>" + para("Ячейка {{C1}}") + "</w:tc>"
        + "<w:tc>" + para("Ячейка 2") + "</w:tc>"
        + "</w:tr></w:tbl>"
        + para("После таблицы")
    )
    return build_docx(inner)


@pytest.fixture
def docx_tab_in_token() -> bytes:
    inner = '<w:p><w:r><w:t>{{A</w:t><w:tab/><w:t>B}}</w:t></w:r></w:p>'
    return build_docx(inner)
