"""Word and PDF copies of a Live Worksheet in PPIS format, with the answer key on a new page."""

from __future__ import annotations

import base64
import html
import io
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.services.lw_import import PYMUPDF_LOCK

HERE = Path(__file__).resolve().parent.parent
LOGO = HERE / "static" / "ppis-logo.png"
FONTS = HERE / "fonts"
LETTERS = "abcdefghijklmnopqrstuvwxyz"
BLANK = "__________"
MAX_PIXELS = 25_000_000
MAX_SIDE = 2000


def _img_bytes(data_url: str) -> bytes | None:
    m = re.match(r"data:image/[\w.+-]+;base64,(.*)$", data_url or "", re.S)
    if not m:
        return None
    try:
        im = Image.open(io.BytesIO(base64.b64decode(m.group(1))))
        if im.width * im.height > MAX_PIXELS:
            return None
        im.draft("RGB", (MAX_SIDE, MAX_SIDE))
        im.load()
        im.thumbnail((MAX_SIDE, MAX_SIDE))
    except Exception:
        return None
    return _png(im)


def _png(im: Image.Image) -> bytes:
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA")
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def _marked(data_url: str, spots: list[dict]) -> bytes | None:
    """The labelling picture with a numbered circle on each spot."""
    raw = _img_bytes(data_url)
    if raw is None:
        return None
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    d = ImageDraw.Draw(im)
    r = max(10, min(im.size) // 28)
    try:
        font = ImageFont.truetype(str(FONTS / "LiberationSerif-Bold.ttf"), int(r * 1.3))
    except OSError:
        font = ImageFont.load_default()
    for i, s in enumerate(spots, 1):
        x, y = s["x"] / 100 * im.width, s["y"] / 100 * im.height
        d.ellipse((x - r, y - r, x + r, y + r), fill="white", outline="#c8102e", width=max(2, r // 5))
        d.text((x, y), str(i), fill="black", font=font, anchor="mm")
    return _png(im)


def _blanks(q: str) -> str:
    return q.replace("___", BLANK)


def _alts(a: list[str]) -> str:
    return " / ".join(a)


def blocks(sheet: dict, view: dict) -> tuple[list, list]:
    """Return (worksheet blocks, answer-key blocks).

    view is the student view of the sheet, so the shuffled order matches what students see.
    """
    ws, key = [], []
    section = None
    for n, (q, v) in enumerate(zip(sheet["questions"], view["questions"]), 1):
        if q.get("section") and q["section"] != section:
            section = q["section"]
            ws.append(("section", section))
            key.append(("section", section))
        t = q["type"]
        text = _blanks(q["q"]) if t in ("fill", "bank") else q["q"]
        if t == "tf":
            text += "   (True / False)"
        if t == "multi":
            text += "   (Tick all the correct answers.)"
        ws.append(("q", n, text))
        if q.get("img") and t != "label":
            b = _img_bytes(q["img"])
            if b:
                ws.append(("img", b))
        if t in ("mcq", "multi"):
            ws.append(("lines", [f"({LETTERS[i]}) {o}" for i, o in enumerate(q["options"])]))
            ans = [q["answer"]] if t == "mcq" else q["answer"]
            k = ", ".join(f"({LETTERS[i]}) {q['options'][i]}" for i in ans)
        elif t == "tf":
            ws.append(("lines", ["Answer: " + BLANK]))
            k = "True" if q["answer"] else "False"
        elif t == "fill":
            k = "; ".join(_alts(a) for a in q["answer"])
        elif t == "bank":
            ws.insert(len(ws) - 1, ("box", "Word box:   " + "   |   ".join(v["bank"])))
            k = "; ".join(_alts(a) for a in q["answer"])
        elif t == "short":
            ws.append(("lines", ["Ans. " + BLANK * 4]))
            k = _alts(q["answer"])
        elif t == "match":
            rows = [[f"{i + 1}. {l}", f"({LETTERS[i]}) {r}"] for i, (l, r) in enumerate(zip(v["left"], v["right"]))]
            ws.append(("table", ["Column A", "Column B"], rows, [0.5, 0.5]))
            k = ";  ".join(f"{i + 1} – ({LETTERS[v['right'].index(p[1])]}) {p[1]}" for i, p in enumerate(q["pairs"]))
        elif t == "order":
            ws.append(("lines", [f"(   )  {x}" for x in v["items"]]))
            k = " → ".join(q["items"])
        elif t == "sort":
            ws.append(("box", "Word box:   " + "   |   ".join(v["bank"])))
            most = max(2, *(len(g["items"]) for g in q["groups"]))
            ws.append(("table", v["groups"], [[""] * len(v["groups"]) for _ in range(most)], None))
            k = ";  ".join(f"{g['name']}: {', '.join(g['items'])}" for g in q["groups"])
        elif t == "label":
            b = _marked(q["img"], q["labels"])
            if b:
                ws.append(("img", b))
            ws.append(("box", "Word box:   " + "   |   ".join(v["bank"])))
            ws.append(("lines", [f"{i}. {BLANK * 2}" for i in range(1, len(q["labels"]) + 1)]))
            k = ";  ".join(f"{i}. {_alts(lb['answer'])}" for i, lb in enumerate(q["labels"], 1))
        elif t == "cross":
            g = q["grid"]
            ws.append(("img", _grid_png(g)))
            for d, name in (("A", "Across"), ("D", "Down")):
                es = [e for e in g["entries"] if e["dir"] == d]
                if es:
                    ws.append(("lines", [name + ":"] + [f"{e['num']}. {e['clue']} ({e['len']})" for e in es]))
            k = ";  ".join(f"{e['num']} {'Across' if e['dir'] == 'A' else 'Down'}: {e['word']}" for e in g["entries"])
        else:
            k = ""
        key.append(("ans", n, k, q.get("why", "")))
    return ws, key


def _meta_line(sheet: dict) -> str:
    bits = [("Grade", sheet.get("grade")), ("Subject", sheet.get("subject")),
            ("Topic", sheet.get("topic") or sheet.get("chapter") or sheet.get("concept"))]
    return "   |   ".join(b if re.match(r"(grade|class)\b", b, re.I) else f"{a}: {b}" for a, b in bits if b)


def _letters_grid(g: dict) -> tuple[dict, dict]:
    letters, nums = {}, {}
    for e in g["entries"]:
        dr, dc = (0, 1) if e["dir"] == "A" else (1, 0)
        for i, ch in enumerate(e["word"]):
            letters[(e["r"] + dr * i, e["c"] + dc * i)] = ch
        nums[(e["r"], e["c"])] = e["num"]
    return letters, nums


def _grid_png(g: dict) -> bytes:
    letters, nums = _letters_grid(g)
    cs = 56
    im = Image.new("RGB", (g["cols"] * cs + 4, g["rows"] * cs + 4), "white")
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype(str(FONTS / "LiberationSerif-Regular.ttf"), 17)
    except OSError:
        font = ImageFont.load_default()
    for (r, c) in letters:
        x, y = c * cs + 2, r * cs + 2
        d.rectangle((x, y, x + cs, y + cs), outline="black", width=3)
        if (r, c) in nums:
            d.text((x + 5, y + 3), str(nums[(r, c)]), fill="black", font=font)
    return _png(im)


# ---------------------------------------------------------------- Word

def to_docx(sheet: dict, view: dict) -> bytes:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor

    ws, key = blocks(sheet, view)
    doc = Document()
    s = doc.sections[0]
    s.page_width, s.page_height = Mm(210), Mm(297)
    s.left_margin = s.right_margin = Mm(18)
    s.top_margin = s.bottom_margin = Mm(15)
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Times New Roman", Pt(12)
    rf = st.element.get_or_add_rPr().get_or_add_rFonts()
    rf.set(qn("w:cs"), "Nirmala UI")
    rf.set(qn("w:eastAsia"), "Times New Roman")
    st.paragraph_format.space_after = Pt(2)
    width = 174

    def para(text="", bold=False, italic=False, size=12, align=None, before=0, after=2, indent=0):
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.space_before, pf.space_after = Pt(before), Pt(after)
        if indent:
            pf.left_indent = Mm(indent)
        if align:
            p.alignment = align
        if text:
            r = p.add_run(text)
            r.bold, r.italic, r.font.size = bold, italic, Pt(size)
        return p

    def shade(cell, fill):
        sh = OxmlElement("w:shd")
        sh.set(qn("w:val"), "clear")
        sh.set(qn("w:color"), "auto")
        sh.set(qn("w:fill"), fill)
        cell._tc.get_or_add_tcPr().append(sh)

    def table(head, rows, widths):
        cols = len(head) if head else len(rows[0])
        t = doc.add_table(rows=0, cols=cols)
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        t.autofit = False
        ws_mm = [width * (w if widths else 1 / cols) for w in (widths or [1] * cols)]
        for i, row in enumerate(([head] if head else []) + rows):
            cells = t.add_row().cells
            for j, txt in enumerate(row):
                cells[j].width = Mm(ws_mm[j])
                p = cells[j].paragraphs[0]
                p.paragraph_format.space_after = Pt(1)
                r = p.add_run(txt or "")
                r.bold = bool(head) and i == 0
                if head and i == 0:
                    shade(cells[j], "F2DCDB")
                if not txt:
                    p.paragraph_format.space_after = Pt(10)
        para(after=2)

    def header(title):
        p = para(after=2)
        p.paragraph_format.left_indent = Mm(-5)
        p.add_run().add_picture(str(LOGO), height=Mm(13))
        para(title, bold=True, size=14, align=WD_ALIGN_PARAGRAPH.CENTER, after=2)
        if _meta_line(sheet):
            para(_meta_line(sheet), size=11, align=WD_ALIGN_PARAGRAPH.CENTER, after=4)

    def render(items, answer=False):
        for b in items:
            kind = b[0]
            if kind == "section":
                para(b[1], bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, before=6, after=2)
            elif kind == "q":
                p = para(before=6, after=2)
                r = p.add_run(f"Q{b[1]}. ")
                r.bold = True
                p.add_run(b[2])
            elif kind == "lines":
                for line in b[1]:
                    para(line, indent=8, after=1)
            elif kind == "box":
                table(None, [[b[1]]], [1])
            elif kind == "table":
                table(b[1], b[2], b[3])
            elif kind == "img":
                im = Image.open(io.BytesIO(b[1]))
                w = min(110.0, im.width / 3.78)
                h = w * im.height / im.width
                if h > 80:
                    w = w * 80 / h
                p = para(align=WD_ALIGN_PARAGRAPH.CENTER, after=2)
                p.add_run().add_picture(io.BytesIO(b[1]), width=Mm(w))
            elif kind == "ans":
                p = para(before=3, after=1)
                r = p.add_run(f"Q{b[1]}. ")
                r.bold = True
                p.add_run(b[2])
                if b[3]:
                    para(b[3], italic=True, size=11, indent=8, after=1).runs[0].font.color.rgb = RGBColor(0x44, 0x44, 0x44)

    title = sheet.get("title") or "Worksheet"
    header(title)
    p = para(before=2, after=6)
    p.add_run("Name: " + "_" * 28 + "     Class & Section: " + "_" * 10 + "     Date: " + "_" * 10).bold = True
    if sheet.get("instructions"):
        para(sheet["instructions"], italic=True, after=4)
    render(ws)
    doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    header(title + " – Answer Key")
    render(key, answer=True)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


# ---------------------------------------------------------------- PDF

CSS = """
@font-face{font-family:ppis;src:url(LiberationSerif-Regular.ttf)}
@font-face{font-family:ppis;font-weight:bold;src:url(LiberationSerif-Bold.ttf)}
@font-face{font-family:ppis;font-style:italic;src:url(LiberationSerif-Italic.ttf)}
@font-face{font-family:hin;src:url(NotoSansDevanagari-Regular.ttf)}
@font-face{font-family:hin;font-weight:bold;src:url(NotoSansDevanagari-Bold.ttf)}
body{font-family:ppis,hin;font-size:12pt}
p{margin:0 0 2pt 0}
.t{text-align:center;font-weight:bold;font-size:14pt;margin:2pt 0}
.m{text-align:center;font-size:11pt;margin-bottom:6pt}
.s{text-align:center;font-weight:bold;margin-top:8pt}
.q{margin-top:7pt}
.l{margin-left:22pt}
.w{font-style:italic;font-size:11pt;color:#444;margin-left:22pt}
.c{text-align:center}
table{border-collapse:collapse;margin:3pt 0 5pt 0}
td,th{border:1px solid #000;padding:3pt 5pt;vertical-align:top}
th{background:#f2dcdb;text-align:left}
"""


def to_pdf(sheet: dict, view: dict) -> bytes:
    with PYMUPDF_LOCK:
        return _to_pdf(sheet, view)


def _to_pdf(sheet: dict, view: dict) -> bytes:
    import pymupdf

    ws, key = blocks(sheet, view)
    arch = pymupdf.Archive()
    for f in FONTS.glob("*.ttf"):
        arch.add(f.read_bytes(), f.name)
    arch.add(LOGO.read_bytes(), "logo.png")
    n_img = 0

    def e(t):
        return html.escape(str(t)).replace("  ", " &#160;")

    def render(items):
        nonlocal n_img
        out = []
        for b in items:
            kind = b[0]
            if kind == "section":
                out.append(f'<p class="s">{e(b[1])}</p>')
            elif kind == "q":
                out.append(f'<p class="q"><b>Q{b[1]}.</b> {e(b[2])}</p>')
            elif kind == "lines":
                out += [f'<p class="l">{e(x)}</p>' for x in b[1]]
            elif kind == "box":
                out.append(f'<table width="100%" style="width:100%"><tr><td>{e(b[1])}</td></tr></table>')
            elif kind == "table":
                head, rows, widths = b[1], b[2], b[3]
                cols = len(head) if head else len(rows[0])
                pct = [int(100 * (w if widths else 1 / cols)) for w in (widths or [1] * cols)]
                h = "".join(f'<th style="width:{p}%">{e(x)}</th>' for x, p in zip(head, pct)) if head else ""
                body = "".join("<tr>" + "".join(f"<td>{e(c) if c else '&#160;<br/>&#160;'}</td>" for c in r) + "</tr>"
                               for r in rows)
                out.append(f'<table width="100%" style="width:100%"><tr>{h}</tr>{body}</table>')
            elif kind == "img":
                n_img += 1
                name = f"img{n_img}.png"
                arch.add(b[1], name)
                im = Image.open(io.BytesIO(b[1]))
                w = min(300.0, im.width * 0.75)
                if w * im.height / im.width > 220:
                    w = 220 * im.width / im.height
                out.append(f'<p class="c"><img src="{name}" width="{int(w)}"/></p>')
            elif kind == "ans":
                out.append(f'<p class="q"><b>Q{b[1]}.</b> {e(b[2])}</p>')
                if b[3]:
                    out.append(f'<p class="w">{e(b[3])}</p>')
        return "".join(out)

    def header(title):
        meta = _meta_line(sheet)
        return (f'<p><img src="logo.png" width="120"/></p><p class="t">{e(title)}</p>'
                + (f'<p class="m">{e(meta)}</p>' if meta else ""))

    title = sheet.get("title") or "Worksheet"
    name = ("<p><b>Name: " + "_" * 26 + "&#160;&#160;&#160; Class &amp; Section: " + "_" * 9
            + "&#160;&#160;&#160; Date: " + "_" * 9 + "</b></p>")
    instr = f'<p class="w" style="margin-left:0">{e(sheet["instructions"])}</p>' if sheet.get("instructions") else ""
    parts = [header(title) + name + instr + render(ws), header(title + " – Answer Key") + render(key)]

    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    page = pymupdf.paper_rect("a4")
    left, top = 51 - 14, 42
    where = pymupdf.Rect(left, top, page.width - 51, page.height - 42)
    for part in parts:
        story = pymupdf.Story(f"<style>{CSS}</style><body>{part}</body>", archive=arch)
        more = 1
        while more:
            dev = writer.begin_page(page)
            more, _ = story.place(where)
            story.draw(dev)
            writer.end_page()
    writer.close()
    return buf.getvalue()
