"""PDF editing (pypdf + reportlab + pdfium) and Word/PDF conversion."""
import base64
import difflib
import html
import io
import subprocess
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pdfplumber
import pypdfium2 as pdfium
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.colors import HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .core import sanitize

MAX_PAGES = 500


class UserError(ValueError):
    pass


def open_pdf(data: bytes) -> PdfReader:
    if not data.startswith(b"%PDF-"):
        raise UserError("That file is not a PDF.")
    try:
        r = PdfReader(io.BytesIO(data))
        if r.is_encrypted:
            raise UserError("This PDF is password protected. Remove the password and upload it again.")
        count = len(r.pages)
    except UserError:
        raise
    except Exception:
        raise UserError("This PDF is damaged and cannot be read.")
    if not 1 <= count <= MAX_PAGES:
        raise UserError(f"PDFs must have between 1 and {MAX_PAGES} pages.")
    return r


def check_docx(data: bytes):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if "word/document.xml" not in z.namelist():
                raise UserError("That file is not a Word (.docx) document.")
            if sum(i.file_size for i in z.infolist()) > 100 * 1024 * 1024:
                raise UserError("This Word file expands to more than 100 MB.")
    except zipfile.BadZipFile:
        raise UserError("That file is not a Word (.docx) document.")


# ---------- PDF editing ----------
def _geometry(page):
    box = page.cropbox
    x0, y0, x1, y1 = (float(v) for v in (box.left, box.bottom, box.right, box.top))
    rot = (page.rotation or 0) % 360
    w, h = x1 - x0, y1 - y0
    dw, dh = (h, w) if rot in (90, 270) else (w, h)
    matrix = {0: (1, 0, 0, 1, x0, y0), 90: (0, 1, -1, 0, x1, y0),
              180: (-1, 0, 0, -1, x1, y1), 270: (0, -1, 1, 0, x0, y1)}[rot]
    return dw, dh, matrix


def _clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, float(v)))


def _draw(c, a, W, H):
    """Annotation coordinates are fractions of the displayed page, origin top-left."""
    kind = a.get("type")
    x, y = _clamp(a.get("x", 0)) * W, _clamp(a.get("y", 0)) * H
    w, h = _clamp(a.get("w", 0)) * W, _clamp(a.get("h", 0)) * H
    colour = HexColor(a.get("color") or "#111111")
    c.saveState()
    if kind == "highlight":
        c.setFillColor(HexColor("#ffe34d"))
        c.setFillAlpha(0.4)
        c.rect(x, H - y - h, w, h, stroke=0, fill=1)
    elif kind in ("redact", "whiteout"):
        c.setFillColor(HexColor("#000000" if kind == "redact" else "#ffffff"))
        c.rect(x, H - y - h, w, h, stroke=0, fill=1)
    elif kind == "text":
        size = _clamp(a.get("size", 12), 6, 72)
        c.setFillColor(colour)
        c.setFont("Helvetica", size)
        for i, line in enumerate(str(a.get("text", ""))[:5000].split("\n")):
            c.drawString(x, H - y - size * (1 + 1.2 * i), line)
    elif kind == "draw":
        pts = [(_clamp(p[0]) * W, H - _clamp(p[1]) * H) for p in a.get("points", [])[:4000]]
        if len(pts) > 1:
            c.setStrokeColor(colour)
            c.setLineWidth(1.6)
            c.setLineCap(1)
            path = c.beginPath()
            path.moveTo(*pts[0])
            for p in pts[1:]:
                path.lineTo(*p)
            c.drawPath(path)
    elif kind == "image":
        head, _, payload = str(a.get("data", "")).partition(",")
        if head not in ("data:image/png;base64", "data:image/jpeg;base64") or len(payload) > 4_000_000:
            raise UserError("Images must be PNG or JPEG and under 3 MB.")
        img = ImageReader(io.BytesIO(base64.b64decode(payload)))
        c.drawImage(img, x, H - y - h, w, h, mask="auto", preserveAspectRatio=True, anchor="nw")
    c.restoreState()


def _overlay(page, annots, watermark, stamp):
    W, H, matrix = _geometry(page)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    for a in annots:
        _draw(c, a, W, H)
    if watermark:
        c.saveState()
        c.translate(W / 2, H / 2)
        c.rotate(45)
        c.setFillColor(HexColor("#b00020"))
        c.setFillAlpha(0.14)
        c.setFont("Helvetica-Bold", min(80, W * 1.1 / max(len(watermark), 6) * 1.4))
        c.drawCentredString(0, 0, watermark)
        c.restoreState()
    if stamp:
        c.setFont("Helvetica-Bold", 10)
        c.drawRightString(W - 28, 20, stamp)
    c.showPage()
    c.save()
    page.merge_transformed_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0], Transformation(matrix))


def _rasterise(data: bytes, index: int, width: float, height: float):
    """Turn a page into a flat image so redacted text is gone, not just covered."""
    pdf = pdfium.PdfDocument(data)
    try:
        image = pdf[index].render(scale=200 / 72).to_pil().convert("RGB")
    finally:
        pdf.close()
    jpg = io.BytesIO()
    image.save(jpg, "JPEG", quality=88)
    jpg.seek(0)
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width, height))
    c.drawImage(ImageReader(jpg), 0, 0, width, height)
    c.showPage()
    c.save()
    return PdfReader(io.BytesIO(buf.getvalue())).pages[0]


def edit_pdf(data: bytes, ops: dict, extra: list) -> bytes:
    """ops: pages=[{src, rotate}], annots={src: [...]}, watermark, bates{prefix,start}.
    extra: further PDFs (bytes) to append."""
    reader = open_pdf(data)
    order = ops.get("pages") or [{"src": i} for i in range(len(reader.pages))]
    if len(order) > MAX_PAGES:
        raise UserError("Too many pages.")
    annots = ops.get("annots") or {}
    stage = PdfWriter()
    redacted = []
    for item in order:
        src = int(item["src"])
        if not 0 <= src < len(reader.pages):
            raise UserError("Page does not exist.")
        page = stage.add_page(reader.pages[src])
        marks = annots.get(str(src), [])
        if marks:
            _overlay(page, marks, "", "")
        # Rotate after drawing, so marks turn with the page.
        turn = int(item.get("rotate", 0)) % 360
        if turn:
            page.rotate(turn - turn % 90)
        redacted.append(any(a.get("type") == "redact" for a in marks))
    for other in extra:
        for p in open_pdf(other).pages:
            stage.add_page(p)
            redacted.append(False)
    if len(stage.pages) > MAX_PAGES:
        raise UserError(f"The result would exceed {MAX_PAGES} pages.")
    buf = io.BytesIO()
    stage.write(buf)
    staged = buf.getvalue()

    # A fresh writer drops metadata, bookmarks and attachments from the original.
    source = PdfReader(io.BytesIO(staged))
    out = PdfWriter()
    watermark = str(ops.get("watermark") or "")[:40]
    bates = ops.get("bates") or None
    for i, page in enumerate(source.pages):
        if any(redacted):
            page.pop("/Annots", None)  # links and notes can carry redacted text
        if redacted[i]:
            W, H, _ = _geometry(page)
            page = _rasterise(staged, i, W, H)
        page = out.add_page(page)
        stamp = ""
        if bates:
            stamp = f"{str(bates.get('prefix', ''))[:20]}{int(bates.get('start', 1)) + i:06d}"
        if watermark or stamp:
            _overlay(page, [], watermark, stamp)
    for page in out.pages:
        page.compress_content_streams()
    out.compress_identical_objects()
    result = io.BytesIO()
    out.write(result)
    return result.getvalue()


def extract_pages(data: bytes, spec: str) -> bytes:
    reader = open_pdf(data)
    wanted = []
    try:
        for part in spec.replace(" ", "").split(","):
            a, _, b = part.partition("-")
            first, last = int(a), int(b or a)
            if not 1 <= first <= last <= len(reader.pages):
                raise ValueError
            wanted.extend(range(first - 1, last))
    except ValueError:
        raise UserError(f"Enter pages like 1-3,5 (this file has {len(reader.pages)} pages).")
    if len(wanted) > MAX_PAGES:
        raise UserError("Too many pages.")
    out = PdfWriter()
    for i in wanted:
        out.add_page(reader.pages[i])
    buf = io.BytesIO()
    out.write(buf)
    return buf.getvalue()


def pdf_text(data: bytes) -> str:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n\n".join(p.extract_text() or "" for p in pdf.pages)


def pdf_to_html(data: bytes) -> str:
    open_pdf(data)
    out = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            para, bottom = [], None
            for line in page.extract_text_lines():
                gap = bottom is not None and line["top"] - bottom > (line["bottom"] - line["top"]) * 0.8
                if gap and para:
                    out.append(f"<p>{html.escape(' '.join(para))}</p>")
                    para = []
                para.append(line["text"])
                bottom = line["bottom"]
            if para:
                out.append(f"<p>{html.escape(' '.join(para))}</p>")
    if not out:
        raise UserError("No text found. This looks like a scanned PDF, which needs OCR (not included).")
    return "".join(out)


# ---------- Word <-> HTML ----------
def _runs(p: Paragraph) -> str:
    out = []
    for r in p._p.iter(qn("w:r")):  # includes hyperlinks and tracked insertions
        text = ""
        for child in r:
            if child.tag == qn("w:t"):
                text += html.escape(child.text or "")
            elif child.tag == qn("w:tab"):
                text += " "
            elif child.tag == qn("w:br"):
                text += "<br>"
        if not text:
            continue
        props = r.find(qn("w:rPr"))
        for tag, name in (("strong", "w:b"), ("em", "w:i"), ("u", "w:u")):
            el = props.find(qn(name)) if props is not None else None
            if el is not None and el.get(qn("w:val")) not in ("0", "false", "none"):
                text = f"<{tag}>{text}</{tag}>"
        out.append(text)
    return "".join(out)


def docx_to_html(data: bytes) -> str:
    check_docx(data)
    doc = Document(io.BytesIO(data))
    out, open_list = [], None
    for child in doc.element.body.iterchildren():
        list_tag = None
        if child.tag == qn("w:p"):
            p = Paragraph(child, doc)
            style = (p.style.name if p.style is not None else "") or ""
            numbered = child.pPr is not None and child.pPr.numPr is not None
            body = _runs(p)
            if not body:
                continue
            if style.startswith("Heading") or style == "Title":
                level = 1 if style == "Title" else min(3, int(style.split()[-1]) if style[-1].isdigit() else 2)
                piece = f"<h{level}>{body}</h{level}>"
            elif numbered or style.startswith("List"):
                list_tag = "ul" if "Bullet" in style else "ol"
                piece = f"<li>{body}</li>"
            else:
                align = {WD_ALIGN_PARAGRAPH.CENTER: "center", WD_ALIGN_PARAGRAPH.RIGHT: "right",
                         WD_ALIGN_PARAGRAPH.JUSTIFY: "justify"}.get(p.alignment)
                attr = f' style="text-align:{align}"' if align else ""
                piece = f"<p{attr}>{body}</p>"
        elif child.tag == qn("w:tbl"):
            rows = "".join(
                "<tr>" + "".join(f"<td>{'<br>'.join(_runs(p) for p in cell.paragraphs)}</td>"
                                 for cell in row.cells) + "</tr>"
                for row in Table(child, doc).rows)
            piece = f"<table><tbody>{rows}</tbody></table>"
        else:
            continue
        if open_list and open_list != list_tag:
            out.append(f"</{open_list}>")
        if list_tag and open_list != list_tag:
            out.append(f"<{list_tag}>")
        open_list = list_tag
        out.append(piece)
    if open_list:
        out.append(f"</{open_list}>")
    return sanitize("".join(out))


class _Node:
    def __init__(self, tag, attrs=None):
        self.tag, self.attrs, self.kids = tag, attrs or {}, []


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self.stack[-1].kids.append(node)
        if tag != "br":
            self.stack.append(node)

    def handle_endtag(self, tag):
        if len(self.stack) > 1 and self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_data(self, data):
        self.stack[-1].kids.append(data)


BLOCKS = {"h1", "h2", "h3", "p", "ul", "ol", "table", "blockquote"}
INLINE = {"strong": "bold", "b": "bold", "em": "italic", "i": "italic", "u": "underline",
          "s": "strike", "sup": "superscript", "sub": "subscript"}


def _inline(par, node, fmt=()):
    for kid in node.kids:
        if isinstance(kid, str):
            run = par.add_run(kid.replace("\n", " "))
            for f in fmt:
                if f in ("strike", "superscript", "subscript"):
                    setattr(run.font, f, True)
                else:
                    setattr(run, f, True)
        elif kid.tag == "br":
            par.add_run().add_break()
        elif kid.tag not in ("ul", "ol"):
            _inline(par, kid, fmt + ((INLINE[kid.tag],) if kid.tag in INLINE else ()))


def _block(doc, node, numbering):
    if node.tag in ("ul", "ol"):
        base = "List Bullet" if node.tag == "ul" else "List Number"
        depth = numbering.get("depth", 0)
        style = base if not depth else f"{base} {min(depth + 1, 3)}"
        num_id = None
        if node.tag == "ol":  # restart numbering for each separate list
            numpr = doc.styles[style].element.pPr.numPr
            abstract = doc.part.numbering_part.element.num_having_numId(numpr.numId.val).abstractNumId.val
            num = doc.part.numbering_part.element.add_num(abstract)
            num.add_lvlOverride(ilvl=0).add_startOverride(1)
            num_id = num.numId
        for li in node.kids:
            if isinstance(li, str):
                continue
            par = doc.add_paragraph(style=style)
            if num_id is not None:
                par._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = num_id
            _inline(par, li)
            for sub in li.kids:
                if not isinstance(sub, str) and sub.tag in ("ul", "ol"):
                    _block(doc, sub, {"depth": depth + 1})
    elif node.tag == "table":
        rows = []

        def find(n):
            for k in n.kids:
                if not isinstance(k, str):
                    rows.append(k) if k.tag == "tr" else find(k)
        find(node)
        cells = [[c for c in r.kids if not isinstance(c, str)] for r in rows]
        if cells and max(map(len, cells)):
            table = doc.add_table(rows=len(cells), cols=max(map(len, cells)), style="Table Grid")
            for i, row in enumerate(cells):
                for j, cell in enumerate(row):
                    _inline(table.cell(i, j).paragraphs[0], cell)
    else:
        if node.tag in ("h1", "h2", "h3"):
            par = doc.add_heading(level=int(node.tag[1]))
        else:
            par = doc.add_paragraph(style="Quote" if node.tag == "blockquote" else None)
        for name, value in (("center", WD_ALIGN_PARAGRAPH.CENTER), ("right", WD_ALIGN_PARAGRAPH.RIGHT),
                            ("justify", WD_ALIGN_PARAGRAPH.JUSTIFY)):
            if f"text-align:{name}" in node.attrs.get("style", ""):
                par.alignment = value
        _inline(par, node)


def html_to_docx(markup: str) -> bytes:
    tree = _Tree()
    tree.feed(sanitize(markup))
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.5)
    normal = doc.styles["Normal"]
    normal.font.name, normal.font.size = "Times New Roman", Pt(12)
    loose = _Node("p")
    for kid in tree.root.kids:
        if not isinstance(kid, str) and kid.tag in BLOCKS:
            if loose.kids:
                _block(doc, loose, {})
                loose = _Node("p")
            _block(doc, kid, {})
        elif not isinstance(kid, str) or kid.strip():
            loose.kids.append(kid)
    if loose.kids:
        _block(doc, loose, {})
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def docx_to_pdf(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.docx"
        src.write_bytes(data)
        try:
            subprocess.run(["soffice", f"-env:UserInstallation=file://{tmp}/profile", "--headless",
                            "--convert-to", "pdf", "--outdir", tmp, str(src)],
                           check=True, capture_output=True, timeout=90)
            return (Path(tmp) / "in.pdf").read_bytes()
        except (OSError, subprocess.SubprocessError):
            raise UserError("PDF export failed. Check that LibreOffice is installed on the server.")


def redline(old_html: str, new_html: str) -> str:
    """Word-level comparison: <del> for removed text, <ins> for added."""
    def words(markup):
        t = _Tree()
        t.feed(markup)
        out = []

        def walk(n):
            for k in n.kids:
                if isinstance(k, str):
                    out.extend(k.split())
                else:
                    walk(k)
                    if k.tag in BLOCKS | {"li", "tr", "br"}:
                        out.append("\n")
        walk(t.root)
        return out

    a, b = words(old_html), words(new_html)

    def show(ws):
        return " ".join("<br>" if w == "\n" else html.escape(w) for w in ws)

    parts = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if op == "equal":
            parts.append(show(a[i1:i2]))
        else:
            if i2 > i1:
                parts.append(f"<del>{show(a[i1:i2])}</del>")
            if j2 > j1:
                parts.append(f"<ins>{show(b[j1:j2])}</ins>")
    return " ".join(parts)
