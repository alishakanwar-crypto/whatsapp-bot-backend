"""Read a worksheet from a link, PDF or picture for the Live Worksheet converter.

Returns text plus pictures for ChatGPT. liveworksheets.com pages carry their answer boxes
(with answers) as JSON, so those boxes are drawn as numbered marks on the page picture.
"""
from __future__ import annotations

import asyncio
import base64
import html
import io
import ipaddress
import json
import re
import socket
from urllib.parse import urljoin, urlparse

from PIL import Image, ImageDraw, ImageFont

MAX_PAGE = 6_000_000
MAX_PAGES = 6
LW_HOST = "www.liveworksheets.com"


class ImportError_(Exception):
    """A user-facing reason the source could not be read."""


def data_url(raw: bytes | Image.Image, max_side: int = 1400, quality: int = 80) -> str:
    im = raw if isinstance(raw, Image.Image) else Image.open(io.BytesIO(raw))
    im = im.convert("RGB")
    k = min(1.0, max_side / max(im.size))
    if k < 1:
        im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def _get(url: str) -> tuple[str, bytes, str]:
    from curl_cffi import requests

    for _ in range(4):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname or not _public_host(u.hostname):
            raise ImportError_("That link can't be opened. Paste a full https:// link to a public page.")
        r = requests.get(url, impersonate="chrome", timeout=25, allow_redirects=False, stream=True)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            url = urljoin(url, r.headers["location"])
            continue
        if r.status_code == 403 and r.headers.get("cf-mitigated") == "challenge":
            raise ImportError_("This site blocks the school server from opening its pages. Open the worksheet in your browser, "
                               "take a screenshot (or print it to PDF) and upload that instead.")
        if r.status_code in (401, 403):
            raise ImportError_("That site needs a login, so it can't be read from the link. Download the worksheet as a PDF or take a screenshot and upload it instead.")
        if r.status_code >= 400:
            raise ImportError_(f"That page could not be opened (error {r.status_code}). Check the link.")
        body = b""
        for chunk in r.iter_content():
            body += chunk
            if len(body) > MAX_PAGE:
                raise ImportError_("That page is too large to read.")
        return url, body, r.headers.get("content-type", "")
    raise ImportError_("That link redirects too many times.")


def page_text(h: str) -> str:
    h = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>", " ", h)
    h = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/tr|option)\b[^>]*>", "\n", h)
    t = html.unescape(re.sub(r"<[^>]+>", " ", h))
    lines = [re.sub(r"[ \t\u00a0]+", " ", x).strip() for x in t.split("\n")]
    return "\n".join(x for x in lines if x)


def _font(size: int):
    for f in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _describe(k: int, c: str) -> str:
    if c.startswith("choose:"):
        opts = c[7:].split("/")
        right = [o[1:] for o in opts if o.startswith("*")]
        return f"#{k} dropdown, options {[o.lstrip('*') for o in opts]}, correct: {right[0] if right else '?'}"
    if c.startswith("drag:"):
        return f"#{k} draggable item {c[5:]} (its words are printed on the page inside box #{k})"
    if c.startswith("drop:"):
        return f"#{k} drop zone where draggable item {c[5:]} belongs"
    if c.startswith("join:"):
        return f"#{k} matching dot {c[5:]} (dots with the same value are joined by a line)"
    if c.startswith("select:"):
        return f"#{k} click-to-select: {c[7:]}"
    if c.startswith(("tick:", "check:")):
        return f"#{k} tick box ({c.split(':', 1)[1]})"
    if c.startswith(("listen:", "speak:", "play:", "link:", "video:")) or not c.strip():
        return ""
    return f"#{k} text box, answer: {c.replace('/', ' or ')}"


def _liveworksheet(h: str) -> dict:
    m = re.search(r'<script type="application/json" data-drupal-selector="drupal-settings-json">(.*?)</script>', h, re.DOTALL)
    ws = json.loads(m.group(1)).get("worksheet") if m else None
    if not ws or not ws.get("json"):
        raise ImportError_("That liveworksheets page has no worksheet on it.")
    fields = json.loads(ws["json"])
    first = re.search(r"/sites/default/files/styles/worksheet/public/(def_files/[^\"'\s?]+?)001\.(jpg|png|jpeg|gif)", h)
    if not first:
        raise ImportError_("The worksheet picture could not be found on that page.")
    pages = []
    for i in range(1, MAX_PAGES + 1):
        try:
            _, raw, ct = _get(f"https://{LW_HOST}/sites/default/files/{first.group(1)}{i:03d}.{first.group(2)}")
        except ImportError_:
            break
        if "image" not in ct:
            break
        pages.append(Image.open(io.BytesIO(raw)).convert("RGB"))
    if not pages:
        raise ImportError_("The worksheet picture could not be downloaded.")
    w = 1000
    pages = [p.resize((w, round(p.height * w / p.width))) for p in pages]
    sheet = Image.new("RGB", (w, sum(p.height for p in pages)), "white")
    y = 0
    for p in pages:
        sheet.paste(p, (0, y))
        y += p.height
    marked, draw, font = sheet.copy(), None, _font(18)
    draw = ImageDraw.Draw(marked)
    boxes, lines, label_spots = [], [], {}
    for k, f in enumerate(fields, 1):
        c, top, left, hgt, wid = str(f[0]), *(float(v) for v in f[1:5])
        d = _describe(k, c)
        if not d:
            continue
        lines.append(d)
        draw.rectangle((left, top, left + wid, top + hgt), outline="red", width=3)
        draw.rectangle((left, top - 20, left + 12 * len(str(k)) + 14, top), fill="red")
        draw.text((left + 4, top - 20), str(k), fill="white", font=font)
        label_spots[k] = {"x": round(100 * (left + wid / 2) / w, 1), "y": round(100 * (top + hgt / 2) / sheet.height, 1),
                          "answer": (c[7:].split("/") if c.startswith("choose:") else c.split("/")), "kind": c.split(":", 1)[0] if ":" in c else "text"}
        boxes.append(k)
    title = re.search(r"<title>(.*?)</title>", h, re.DOTALL)
    instr = re.search(r"Author's Instructions</[^>]+>\s*(?:<[^>]+>\s*)*([^<]{5,600})", h)
    text = (f"Worksheet from liveworksheets.com: {html.unescape(title.group(1).split('|')[0].strip()) if title else ''}\n"
            + (f"Author's instructions: {html.unescape(instr.group(1).strip())}\n" if instr else "")
            + "The worksheet is the picture [IMAGE 1]; every answer box on it is marked by a red numbered box.\n"
            + "Answer boxes on the page:\n" + "\n".join(lines))
    return {"text": text, "images": [data_url(marked, 1600, 85)], "vision": [], "spots": label_spots}


def _parse(url: str, body: bytes, ct: str) -> dict:
    if "pdf" in ct or body[:5] == b"%PDF-":
        return read_pdf(body)
    if ct.startswith("image/"):
        return read_image(body)
    h = body.decode("utf-8", "ignore")
    if urlparse(url).hostname == LW_HOST:
        return _liveworksheet(h)
    t = page_text(h)
    if re.search(r"(?i)(wayground|quizizz|kahoot)\.", url) and len(t) < 1500:
        raise ImportError_("That site needs a login to show its questions, so it can't be read from the link. Download the worksheet as a PDF or take a screenshot and upload it instead.")
    if len(t) < 40:
        raise ImportError_("No questions could be read from that page. Download it as a PDF or take a screenshot and upload it instead.")
    return {"text": f"Web page: {url}\n\n{t[:60_000]}", "images": [], "vision": []}


async def read_url(url: str) -> dict:
    url = url.strip()
    if not re.match(r"(?i)^https?://", url):
        url = "https://" + url

    def work():
        final, body, ct = _get(url)
        return _parse(final, body, ct)
    return await asyncio.to_thread(work)


def read_pdf(raw: bytes) -> dict:
    import pymupdf

    try:
        doc = pymupdf.open(stream=raw, filetype="pdf")
    except Exception as e:
        raise ImportError_("That PDF could not be opened.") from e
    text = "\n\n".join(p.get_text() for p in doc).strip()
    imgs = [data_url(Image.open(io.BytesIO(p.get_pixmap(dpi=110).tobytes("png"))), 1400) for p in list(doc)[:MAX_PAGES]]
    note = f"The worksheet PDF has {doc.page_count} page(s); page n is [IMAGE n].\n"
    return {"text": note + (text[:60_000] if len(text) > 80 else "(scanned PDF: read the questions from the page pictures)"), "images": imgs, "vision": []}


def read_image(raw: bytes) -> dict:
    try:
        url = data_url(raw, 1600)
    except Exception as e:
        raise ImportError_("That picture could not be opened.") from e
    return {"text": "The worksheet is the picture [IMAGE 1]: read its questions from it.", "images": [url], "vision": []}


def read_file(name: str, data_b64: str) -> dict:
    try:
        raw = base64.b64decode(data_b64.split(",", 1)[-1], validate=False)
    except ValueError as e:
        raise ImportError_("That file could not be read.") from e
    if raw[:5] == b"%PDF-" or name.lower().endswith(".pdf"):
        return read_pdf(raw)
    return read_image(raw)
