import io
import zipfile

import pytest

from agentsearch_connectors import extract

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'


def _zip(parts: dict[str, str]) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in parts.items():
            z.writestr(k, v)
    return b.getvalue()


def pdf_bytes(lines: list[str]) -> bytes:
    """A minimal one-page PDF; empty `lines` gives a page with no text layer."""
    content = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({t}) Tj 0 -16 Td" for t in lines) + " ET" if lines else ""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
             "/Resources << /Font << /F1 5 0 R >> >> >>"),
            f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offs).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def docx_bytes(paras: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    return _zip({"word/document.xml": f'<w:document {W}><w:body>{body}</w:body></w:document>'})


def test_kind_for():
    assert extract.kind_for("application/pdf") == "pdf"
    assert extract.kind_for("application/octet-stream", "Contract.DOCX") == "docx"
    assert extract.kind_for("image/png", "x.png") is None


def test_pdf_text_and_no_text_layer():
    assert "Invoice number 42" in extract.extract("pdf", pdf_bytes(["Invoice number 42", "Total due 100 USD"]))
    with pytest.raises(extract.Skip) as e:
        extract.extract("pdf", pdf_bytes([]))
    assert e.value.reason == "no_text"


def test_damaged_pdf_is_unreadable():
    with pytest.raises(extract.Skip) as e:
        extract.extract("pdf", b"%PDF-1.4 garbage")
    assert e.value.reason in ("unreadable", "no_text")


def test_docx():
    t = extract.extract("docx", docx_bytes(["Master services agreement", "Term: two years from signing"]))
    assert t == "Master services agreement\nTerm: two years from signing"


def test_pptx_slides_in_order_with_notes():
    slide = lambda t: f'<p:sld xmlns:p="x" {A}><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:sld>'
    data = _zip({"ppt/slides/slide2.xml": slide("Second slide body"), "ppt/slides/slide10.xml": slide("Tenth"),
                 "ppt/slides/slide1.xml": slide("Quarterly roadmap review"),
                 "ppt/notesSlides/notesSlide1.xml": slide("speaker note")})
    t = extract.extract("pptx", data)
    assert t.index("Quarterly") < t.index("Second") < t.index("Tenth")
    assert "Notes: speaker note" in t


def test_xlsx_shared_and_inline_strings():
    data = _zip({
        "xl/workbook.xml": f'<workbook {S} {R}><sheets><sheet name="Budget" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/sharedStrings.xml": f"<sst {S}><si><t>Item</t></si><si><t>Cost</t></si><si><t>Laptops</t></si></sst>",
        "xl/worksheets/sheet1.xml": f'<worksheet {S}><sheetData>'
                                    '<row><c t="s"><v>0</v></c><c t="s"><v>1</v></c></row>'
                                    '<row><c t="s"><v>2</v></c><c><v>1200</v></c><c t="inlineStr"><is><t>q3</t></is></c></row>'
                                    '</sheetData></worksheet>'})
    assert extract.extract("xlsx", data) == "## Budget\nItem, Cost\nLaptops, 1200, q3"


def test_not_a_zip_and_too_large():
    with pytest.raises(extract.Skip) as e:
        extract.extract("docx", b"\xd0\xcf\x11\xe0 old binary word file")
    assert e.value.reason == "unreadable"
    with pytest.raises(extract.Skip) as e:
        extract.extract("docx", b"x" * (extract.MAX_BYTES + 1))
    assert e.value.reason == "too_large"


def test_zip_bomb_capped(monkeypatch):
    monkeypatch.setattr(extract, "MAX_XML_BYTES", 10_000)
    with pytest.raises(extract.Skip) as e:
        extract.extract("docx", docx_bytes(["word " * 50] * 100))
    assert e.value.reason == "too_large"


def test_pdf_library_missing(monkeypatch):
    import builtins
    real = builtins.__import__

    def fake(name, *a, **k):
        if name.startswith("pypdf"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake)
    assert extract.pdf_available() is False
    with pytest.raises(extract.Skip) as e:
        extract.extract("pdf", pdf_bytes(["hello there general kenobi"]))
    assert e.value.reason == "unsupported"
