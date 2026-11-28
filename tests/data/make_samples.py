"""Generate the synthetic sample files in ``tests/data/samples`` (first written for the phase 0 spike).

All content is made up. Not run by the test suite; regenerate with:

    uv run --with python-docx --with fpdf2 --with pillow --with python-pptx --with openpyxl \
        python tests/data/make_samples.py tests/data/samples
"""

from __future__ import annotations

import datetime as dt
import io
import struct
import sys
from pathlib import Path

from docx import Document
from docx.shared import Inches
from fpdf import FPDF
from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches as PInches

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)


def png_bytes(text: str, size: tuple[int, int] = (900, 260)) -> bytes:
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf", 28)
    except OSError:
        font = ImageFont.load_default()
    y = 20
    for line in text.splitlines():
        d.text((20, y), line, fill="black", font=font)
        y += 40
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# --- DOCX -------------------------------------------------------------------
def make_docx() -> None:
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "VERTROUWELIJK – koptekst"
    doc.sections[0].footer.paragraphs[0].text = "Voettekst pagina"
    doc.add_heading("Projectvoorstel Gamma – datamigratie", level=1)
    p = doc.add_paragraph("Dit voorstel beschrijft de ")
    p.add_run("aanpak").bold = True
    p.add_run(" en de ")
    p.add_run("planning").italic = True
    p.add_run(" voor café-klant Zoë. Ëen test met accenten: é è ë ï ç.")
    doc.add_heading("Doelstellingen", level=2)
    for item in ["CRM migreren naar Dynamics 365", "Dubbele klanten opschonen", "Go-live vóór 1 juli"]:
        doc.add_paragraph(item, style="List Bullet")
    doc.add_heading("Stappen", level=2)
    for item in ["Analyse", "Mapping", "Testmigratie", "Cut-over"]:
        doc.add_paragraph(item, style="List Number")
    doc.add_heading("Budget", level=2)
    t = doc.add_table(rows=4, cols=3)
    t.style = "Table Grid"
    rows = [("Fase", "Dagen", "Kost (€)"), ("Analyse", "5", "4.500"), ("Bouw", "20", "18.000"),
            ("Totaal", "", "22.500")]
    for r, row in enumerate(rows):
        for c, val in enumerate(row):
            t.cell(r, c).text = val
    t.cell(3, 0).merge(t.cell(3, 1))
    img = OUT / "_diagram.png"
    img.write_bytes(png_bytes("Architectuurschema\nCRM -> Service Bus -> D365"))
    doc.add_picture(str(img), width=Inches(4))
    doc.add_paragraph("Zie figuur hierboven voor de integratie.")
    try:
        para = doc.add_paragraph("Deze zin heeft een opmerking.")
        doc.add_comment(para.runs, text="Reviewer: budget nog bevestigen", author="Reviewer")
    except AttributeError:
        pass
    doc.save(OUT / "voorstel.docx")
    img.unlink()


# --- PPTX -------------------------------------------------------------------
def make_pptx() -> None:
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = "Architecture review – Beta"
    s.placeholders[1].text = "Steering committee, 12 May 2026"
    s.notes_slide.notes_text_frame.text = "Speaker note: open with the decision, not the history."

    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "Options"
    tf = s.placeholders[1].text_frame
    tf.text = "Microservices"
    for text, level in [("High flexibility", 1), ("High ops cost", 1), ("Modular monolith", 0),
                        ("Simple deploys", 1)]:
        para = tf.add_paragraph()
        para.text, para.level = text, level

    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "Cost comparison"
    tbl = s.shapes.add_table(3, 3, PInches(1), PInches(2), PInches(6), PInches(1.5)).table
    for r, row in enumerate([("Option", "Build", "Run/yr"), ("Microservices", "€300k", "€120k"),
                             ("Monolith", "€180k", "€60k")]):
        for c, val in enumerate(row):
            tbl.cell(r, c).text = val

    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "Incidents per quarter"
    cd = CategoryChartData()
    cd.categories = ["Q1", "Q2", "Q3"]
    cd.add_series("Incidents", (12, 7, 3))
    s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, PInches(1), PInches(2), PInches(6),
                       PInches(4), cd)

    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "Whiteboard photo"
    img = OUT / "_wb.png"
    img.write_bytes(png_bytes("Decision: modular monolith\nOwner: team Beta"))
    pic = s.shapes.add_picture(str(img), PInches(1), PInches(2), width=PInches(6))
    pic._element.nvPicPr.cNvPr.set("descr", "Photo of whiteboard with the final decision")
    prs.save(OUT / "review.pptx")
    img.unlink()


# --- XLSX -------------------------------------------------------------------
def make_xlsx() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget 2026"
    ws.merge_cells("A1:E1")
    ws["A1"] = "Budget opleidingen en licenties"
    ws.append([])
    ws.append(["Post", "Q1", "Q2", "Q3", "Totaal"])
    for name, *qs in [("Opleidingen", 4000, 2500, 1000), ("Licenties", 12000, 0, 0),
                      ("Reizen", 800.5, 1200, 400)]:
        r = ws.max_row + 1
        ws.append([name, *qs, f"=SUM(B{r}:D{r})"])
    ws["B4"].number_format = '"€"#,##0.00'
    ws2 = wb.create_sheet("Planning")
    ws2.append(["Mijlpaal", "Datum", "Klaar"])
    ws2.append(["Kick-off", dt.date(2026, 3, 3), True])
    ws2.append(["Go-live", dt.datetime(2026, 6, 30, 9, 0), False])
    wb.save(OUT / "budget.xlsx")


# --- PDF --------------------------------------------------------------------
def make_pdfs() -> None:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 12, "Jaarverslag team Delta 2026", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.multi_cell(0, 6, "Het team leverde dit jaar drie projecten op. De klanttevredenheid "
                   "steeg naar 8,4. Belangrijkste les: start de datamigratie vroeg, omdat "
                   "datakwaliteit altijd tegenvalt. Accenten: é è ë.")
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(0, 10, "Kerncijfers", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    with pdf.table() as table:
        for row in [("Project", "Dagen", "NPS"), ("Alpha", "120", "42"), ("Beta", "300", "55"),
                    ("Gamma", "80", "61")]:
            r = table.row()
            for v in row:
                r.cell(v)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(0, 10, "Bijlage: risico's", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    for line in ["- Afhankelijkheid van één expert", "- Licentiekosten stijgen 2027"]:
        pdf.cell(0, 7, line, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(OUT / "jaarverslag.pdf"))

    scan = FPDF()
    scan.add_page()
    img = OUT / "_scan.png"
    img.write_bytes(png_bytes("Getekend contract\nPartij A en Partij B\nDatum 1 april 2026",
                              (1200, 400)))
    scan.image(str(img), x=10, y=10, w=190)
    scan.output(str(OUT / "scan-contract.pdf"))
    img.unlink()


# --- MSG (hand-built OLE/CFB, MS-OXMSG layout) -------------------------------
FREESECT, ENDOFCHAIN, FATSECT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD
NOSTREAM = 0xFFFFFFFF


def _utf16(s: str) -> bytes:
    return s.encode("utf-16-le")


def make_msg() -> None:
    """Write a Unicode .msg with sender, to, cc, subject, date, plain + HTML body, 1 attachment."""
    sent = dt.datetime(2026, 11, 20, 14, 30, tzinfo=dt.timezone.utc)
    filetime = int((sent - dt.datetime(1601, 1, 1, tzinfo=dt.timezone.utc)).total_seconds() * 1e7)

    def props(header: bytes, longs: list[tuple[int, int]], times: list[tuple[int, int]]) -> bytes:
        out = header
        for pid, val in longs:
            out += struct.pack("<IIQ", (pid << 16) | 0x0003, 6, val)
        for pid, val in times:
            out += struct.pack("<IIQ", (pid << 16) | 0x0040, 6, val)
        return out

    top_props = props(struct.pack("<8sIIII8s", b"", 1, 1, 1, 1, b""),
                      [(0x3FFD, 65001)], [(0x0039, filetime), (0x0E06, filetime)])
    # tree: (name, kind, data|children)   kind: 1 storage, 2 stream
    recip = ("__recip_version1.0_#00000000", 1, [
        ("__properties_version1.0", 2, b"\0" * 8),
        ("__substg1.0_3001001F", 2, _utf16("Jan Collega")),
        ("__substg1.0_39FE001F", 2, _utf16("collega@example.com")),
    ])
    attach = ("__attach_version1.0_#00000000", 1, [
        ("__properties_version1.0", 2, b"\0" * 8),
        ("__substg1.0_3707001F", 2, _utf16("offerte-v2.txt")),
        ("__substg1.0_37010102", 2, b"Offerte v2: 22.500 EUR excl. btw."),
    ])
    html = ("<html><body><p>Hoi team,</p><p>Hierbij de <b>offerte v2</b>.</p>"
            "<table><tr><td>Totaal</td><td>22.500</td></tr></table></body></html>")
    tree = [
        ("__properties_version1.0", 2, top_props),
        ("__substg1.0_0037001F", 2, _utf16("Offerte Gamma – versie 2")),
        ("__substg1.0_0C1F001F", 2, _utf16("projectleider@example.com")),
        ("__substg1.0_0C1A001F", 2, _utf16("Projectleider")),
        ("__substg1.0_0E04001F", 2, _utf16("Jan Collega")),
        ("__substg1.0_0E03001F", 2, _utf16("Finance Team")),
        ("__substg1.0_1000001F", 2, _utf16(
            "Hoi team,\r\n\r\nHierbij de offerte v2. Het totaal is 22.500 euro.\r\n"
            "Graag feedback vóór vrijdag.\r\n\r\nGroeten,\r\nProjectleider")),
        ("__substg1.0_10130102", 2, html.encode("utf-8")),
        ("__substg1.0_001A001F", 2, _utf16("IPM.Note")),
        recip,
        attach,
    ]
    (OUT / "offerte.msg").write_bytes(_build_cfb(tree))


def _build_cfb(tree: list) -> bytes:
    entries: list[dict] = [{"name": "Root Entry", "type": 5, "children": []}]
    ministream = bytearray()

    def add(nodes: list, parent_idx: int) -> None:
        for name, kind, payload in nodes:
            idx = len(entries)
            e = {"name": name, "type": kind, "children": []}
            entries.append(e)
            entries[parent_idx]["children"].append(idx)
            if kind == 2:
                assert len(payload) < 4096
                e["start"] = len(ministream) // 64
                e["size"] = len(payload)
                ministream.extend(payload + b"\0" * (-len(payload) % 64))
            else:
                add(payload, idx)

    add(tree, 0)
    for e in entries:  # sibling chain: sorted by (len, upper), linked as a right-leaning list
        kids = sorted(e["children"], key=lambda i: (len(entries[i]["name"]),
                                                    entries[i]["name"].upper()))
        e["child"] = kids[0] if kids else NOSTREAM
        for a, b in zip(kids, kids[1:] + [None]):
            entries[a]["right"] = b if b is not None else NOSTREAM

    n_mini = len(ministream) // 64
    minifat = [i + 1 for i in range(n_mini)]
    minifat[-1] = ENDOFCHAIN
    # per-stream chains: break the sequential chain at each stream end
    for e in entries:
        if e["type"] == 2:
            last = e["start"] + (e["size"] + 63) // 64 - 1
            minifat[last] = ENDOFCHAIN
    minifat_bytes = struct.pack(f"<{len(minifat)}I", *minifat)
    minifat_bytes += b"\xff" * (-len(minifat_bytes) % 512)
    ministream_bytes = bytes(ministream) + b"\0" * (-len(ministream) % 512)

    n_dir = (len(entries) * 128 + 511) // 512
    n_minifat = len(minifat_bytes) // 512
    n_ms = len(ministream_bytes) // 512
    fat_sector, dir_start = 0, 1
    minifat_start = dir_start + n_dir
    ms_start = minifat_start + n_minifat
    total = ms_start + n_ms
    assert total <= 128
    fat = [FREESECT] * 128
    fat[fat_sector] = FATSECT
    for start, count in [(dir_start, n_dir), (minifat_start, n_minifat), (ms_start, n_ms)]:
        for s in range(start, start + count):
            fat[s] = s + 1
        fat[start + count - 1] = ENDOFCHAIN

    entries[0]["start"], entries[0]["size"] = ms_start, len(ministream)
    dir_bytes = bytearray()
    for e in entries:
        name = _utf16(e["name"]) + b"\0\0"
        dir_bytes += struct.pack(
            "<64sHBBIII16sIQQIQ", name, len(name), e["type"], 1,
            NOSTREAM, e.get("right", NOSTREAM), e["child"], b"", 0, 0, 0,
            e.get("start", ENDOFCHAIN if e["type"] == 1 else 0), e.get("size", 0))
    dir_bytes += (b"\0" * 64 + struct.pack("<HBBIII", 0, 0, 0, NOSTREAM, NOSTREAM, NOSTREAM)
                  + b"\0" * 48) * ((n_dir * 512 - len(dir_bytes)) // 128)

    difat = [fat_sector] + [FREESECT] * 108
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII", bytes.fromhex("D0CF11E0A1B11AE1"), b"", 0x3E, 3, 0xFFFE,
        9, 6, b"", 0, 1, dir_start, 0, 4096, minifat_start, n_minifat, ENDOFCHAIN, 0,
    ) + struct.pack("<109I", *difat)
    return (header + struct.pack("<128I", *fat) + bytes(dir_bytes) + minifat_bytes
            + ministream_bytes)


if __name__ == "__main__":
    make_docx()
    make_pptx()
    make_xlsx()
    make_pdfs()
    make_msg()
    (OUT / "notities.txt").write_text("Losse notitie: bel klant Gamma terug.\n", encoding="utf-8")
    (OUT / "foto.png").write_bytes(png_bytes("Foto van flipchart\nActies: A, B, C"))
    print("\n".join(sorted(p.name for p in OUT.iterdir())))
