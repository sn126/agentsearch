"""Text extraction for binary document formats (PDF, Word, Excel, PowerPoint), shared by connectors.

Office files (.docx/.xlsx/.pptx) are zip archives of XML and are read with the standard library, streaming, with
a cap on characters and on decompressed bytes (zip bombs). PDF needs `pypdf`; when it is not installed PDFs are
skipped as `unsupported` so the connector keeps working.

Every refusal raises `Skip(reason, detail)`; reasons are stable codes the backend counts and the UI explains:
  unsupported  - no extractor for this type (or the library is missing)
  too_large    - bigger than MAX_BYTES
  no_text      - parsed fine but holds no text (a scanned PDF without a text layer)
  unreadable   - damaged, encrypted or not what its type claims
The connectors add `export_refused` (Google would not export or download the file)."""
import io
import re
import zipfile
from collections.abc import Iterator
from xml.etree import ElementTree as ET

MAX_BYTES = 20 * 1024 * 1024  # download / file size cap
MAX_CHARS = 2_000_000  # text kept per file
MAX_PDF_PAGES = 1000
MAX_XML_BYTES = 200 * 1024 * 1024  # decompressed bytes read from one zip archive
MIN_TEXT = 20  # fewer non-space characters than this counts as "no text"

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
MIMES = {PDF: "pdf", DOCX: "docx", XLSX: "xlsx", PPTX: "pptx"}
EXTS = {".pdf": PDF, ".docx": DOCX, ".xlsx": XLSX, ".pptx": PPTX}

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class Skip(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


def kind_for(mime: str | None, name: str | None = None) -> str | None:
    """'pdf' | 'docx' | 'xlsx' | 'pptx' | None, from the MIME type, else the file extension."""
    if mime in MIMES:
        return MIMES[mime]
    m = re.search(r"\.[A-Za-z0-9]+$", name or "")
    return MIMES.get(EXTS.get(m.group(0).lower(), "")) if m else None


def pdf_available() -> bool:
    try:
        import pypdf  # noqa: F401
    except ImportError:
        return False
    return True


def extract(kind: str, data: bytes) -> str:
    """Text of a document of `kind` (see kind_for). Raises Skip."""
    if len(data) > MAX_BYTES:
        raise Skip("too_large", f"{len(data) // (1024 * 1024)} MB (limit {MAX_BYTES // (1024 * 1024)} MB)")
    fn = {"pdf": _pdf, "docx": _docx, "xlsx": _xlsx, "pptx": _pptx}.get(kind)
    if fn is None:
        raise Skip("unsupported", kind)
    try:
        text = fn(data)
    except Skip:
        raise
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, EOFError) as e:
        raise Skip("unreadable", f"{type(e).__name__}: {e}"[:200]) from None
    except Exception as e:
        raise Skip("unreadable", f"{type(e).__name__}: {e}"[:200]) from None
    text = re.sub(r"[\u2028\u2029\x85\x0b\x0c\x1c-\x1e]", "\n", text.replace("\x00", ""))
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_CHARS]
    if len(re.sub(r"\s", "", text)) < MIN_TEXT:
        raise Skip("no_text", "no text layer (scanned?)" if kind == "pdf" else "empty")
    return text


# ---------------------------------------------------------------- PDF


def _pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise Skip("unsupported", "PDF support is not installed") from None
    import logging

    logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed-but-readable PDFs warn a lot
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Skip("unreadable", "password-protected")
        parts: list[str] = []
        n = 0
        for i, page in enumerate(reader.pages):
            if i >= MAX_PDF_PAGES or n >= MAX_CHARS:
                break
            t = page.extract_text() or ""
            parts.append(t)
            n += len(t)
    except PdfReadError as e:
        raise Skip("unreadable", f"PDF: {e}"[:200]) from None
    return "\n\n".join(parts)


# ---------------------------------------------------------------- Office Open XML


class _Capped(io.RawIOBase):
    """A zip member stream that fails once the archive's decompressed budget is spent."""

    def __init__(self, f, budget: list[int]):
        self.f, self.budget = f, budget

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        chunk = self.f.read(len(b))
        self.budget[0] -= len(chunk)
        if self.budget[0] < 0:
            raise Skip("too_large", "expands to too much data")
        b[: len(chunk)] = chunk
        return len(chunk)


def _iter(z: zipfile.ZipFile, name: str, budget: list[int]) -> Iterator[tuple[str, ET.Element]]:
    with z.open(name) as f:
        yield from ET.iterparse(io.BufferedReader(_Capped(f, budget)), events=("start", "end"))


def _zip(data: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Skip("unreadable", "not an Office Open XML file (old format or password-protected)") from None


def _paragraphs(z: zipfile.ZipFile, name: str, budget: list[int], ns: str) -> Iterator[str]:
    """Text of each paragraph (`<ns:p>`) of one part; tabs and breaks kept."""
    buf: list[str] = []
    for ev, el in _iter(z, name, budget):
        if ev != "end":
            continue
        tag = el.tag
        if tag == f"{ns}t" and el.text:
            buf.append(el.text)
        elif tag in (f"{ns}tab",):
            buf.append("\t")
        elif tag in (f"{ns}br", f"{ns}cr"):
            buf.append("\n")
        elif tag == f"{ns}p":
            yield "".join(buf)
            buf = []
            el.clear()
    if buf:
        yield "".join(buf)


def _collect(parts: Iterator[str]) -> str:
    out: list[str] = []
    n = 0
    for p in parts:
        out.append(p)
        n += len(p) + 1
        if n >= MAX_CHARS:
            break
    return "\n".join(out)


def _docx(data: bytes) -> str:
    z, budget = _zip(data), [MAX_XML_BYTES]
    if "word/document.xml" not in z.namelist():
        raise Skip("unreadable", "no word/document.xml")
    return _collect(_paragraphs(z, "word/document.xml", budget, W))


def _num(name: str) -> int:
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _pptx(data: bytes) -> str:
    z, budget = _zip(data), [MAX_XML_BYTES]
    names = z.namelist()
    slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=_num)
    if not slides:
        raise Skip("unreadable", "no slides")

    def gen() -> Iterator[str]:
        for s in slides:
            k = _num(s)
            yield f"Slide {k}"
            yield from (p for p in _paragraphs(z, s, budget, A) if p.strip())
            note = f"ppt/notesSlides/notesSlide{k}.xml"
            if note in names:
                notes = [p for p in _paragraphs(z, note, budget, A) if p.strip() and not p.strip().isdigit()]
                if notes:
                    yield "Notes: " + " ".join(notes)
            yield ""

    return _collect(gen())


def _xlsx(data: bytes) -> str:
    z, budget = _zip(data), [MAX_XML_BYTES]
    names = set(z.namelist())
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        buf: list[str] = []
        for ev, el in _iter(z, "xl/sharedStrings.xml", budget):
            if ev != "end":
                continue
            if el.tag == f"{S}t" and el.text:
                buf.append(el.text)
            elif el.tag == f"{S}si":
                shared.append("".join(buf))
                buf = []
                el.clear()
    sheets = _sheet_order(z, names, budget)

    def gen() -> Iterator[str]:
        for title, part in sheets:
            yield f"## {title}"
            row: list[str] = []
            ctype, val, inline = None, None, []
            for ev, el in _iter(z, part, budget):
                tag = el.tag
                if ev == "start":
                    if tag == f"{S}c":
                        ctype, val, inline = el.get("t"), None, []
                    continue
                if tag == f"{S}v":
                    val = el.text
                elif tag == f"{S}t" and el.text:
                    inline.append(el.text)
                elif tag == f"{S}c":
                    if ctype == "s" and val is not None and val.isdigit() and int(val) < len(shared):
                        cell = shared[int(val)]
                    elif ctype == "inlineStr":
                        cell = "".join(inline)
                    else:
                        cell = val or ""
                    row.append(cell.replace("\n", " ").strip())
                elif tag == f"{S}row":
                    while row and not row[-1]:
                        row.pop()
                    if row:
                        yield ", ".join(row)
                    row = []
                    el.clear()
            yield ""

    return _collect(gen())


def _sheet_order(z: zipfile.ZipFile, names: set[str], budget: list[int]) -> list[tuple[str, str]]:
    """(sheet name, part path) in workbook order; falls back to the worksheet files by number."""
    try:
        rels = {}
        for _, el in _iter(z, "xl/_rels/workbook.xml.rels", budget):
            if el.tag.endswith("Relationship") and el.get("Id"):
                t = el.get("Target", "").lstrip("/")
                rels[el.get("Id")] = t if t.startswith("xl/") else f"xl/{t}"
        out = []
        for _, el in _iter(z, "xl/workbook.xml", budget):
            if el.tag == f"{S}sheet" and rels.get(el.get(R_ID) or "") in names:
                out.append((el.get("name") or "Sheet", rels[el.get(R_ID)]))
        if out:
            return list(dict.fromkeys(out))
    except KeyError:
        pass
    parts = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)), key=_num)
    return [(f"Sheet{_num(p)}", p) for p in parts]
