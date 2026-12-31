"""
PPIS Live Worksheets (Retain Bridge)
====================================
Teachers make interactive worksheets on alishakanwar-crypto.github.io/ppis-question-papers/
worksheet-maker.html: the page reads their Word file, ChatGPT turns it into questions, the
teacher checks them and saves. A reviewer approves each worksheet before students can open it.
Students attempt it on worksheet.html; marking happens here so the answer key never reaches
the student's browser. Each attempt is kept in SQLite and, when LW_SHEET_HOOK is set, also
written to the results Google Sheet through its Apps Script web app.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import secrets
import time
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.database import get_db
from app.services import lw_export, lw_import

logger = logging.getLogger("live_worksheet")
router = APIRouter()

ALLOWED_ORIGIN = "https://alishakanwar-crypto.github.io"
SHORT_HOSTS = {h.strip().lower() for h in os.getenv("LW_SHORT_HOSTS", "ws.ppi.school,ppis-ws.fly.dev").split(",") if h.strip()}
LOCAL_ORIGIN = re.compile(r"^http://(?:localhost|127\.0\.0\.1)(?::\d+)?$")
MAX_SHEET = 4_000_000
MAX_TEXT = 60_000
MAX_Q = 60
TYPES = ("mcq", "tf", "fill", "match", "short", "multi", "order", "bank", "sort", "label", "cross")
AI_TYPES = ("mcq", "tf", "fill", "match", "short", "multi", "order", "bank", "sort", "cross", "label")
STATUSES = ("submitted", "approved", "changes")


def approval_on() -> bool:
    """LW_APPROVAL=off lets students open a worksheet as soon as it is saved."""
    return os.getenv("LW_APPROVAL", "on").strip().lower() not in ("off", "0", "false", "no")


def auto_approve_on() -> bool:
    """LW_AUTO_APPROVE=on opens a worksheet straight away when the AI self-check ran and found nothing."""
    return os.getenv("LW_AUTO_APPROVE", "off").strip().lower() in ("on", "1", "true", "yes")


def _open(row) -> bool:
    return row["status"] == "approved" or not approval_on()
IST = timezone(timedelta(hours=5, minutes=30))
CONVERT_MODELS = ("gpt-4.1", "gpt-4o")
_hits: dict[str, deque] = defaultdict(deque)
_ai_day: deque = deque()
_ready = False

SYSTEM = """You turn a teacher's school worksheet into an interactive online worksheet for
P.P. International School (CBSE, India). You receive the worksheet text (it may include an
answer key, "[IMAGE n]" markers where pictures sit, and tables written as "a | b | c" rows).

Return ONLY JSON: {"title": "...", "questions": [...], "notes": ["only what the teacher must check or do, e.g. questions left out; [] if nothing"]}.
Each question is one of:
- {"type":"mcq","q":"question","options":["..","..",".."],"answer":0}   answer = index of the correct option
- {"type":"tf","q":"statement","answer":true}
- {"type":"fill","q":"sentence with ___ for each blank","answer":[["word","accepted variant"], ["second blank"]]}
- {"type":"match","q":"instruction","pairs":[["left","right"], ...]}   3 to 8 pairs, each left matched to its right
- {"type":"short","q":"question needing a one-word or short answer","answer":["answer","accepted variant"]}
- {"type":"multi","q":"question","options":["..","..",".."],"answer":[0,2]}   more than one correct option; answer = indexes
- {"type":"order","q":"instruction","items":["first","second","third"]}   items in the CORRECT order (students get them shuffled)
- {"type":"bank","q":"passage with ___ for each blank","answer":[["word"],["word"]],"extra":["box words that fit no blank"]}
- {"type":"sort","q":"instruction","groups":[{"name":"Solid","items":["dice","spoon"]},{"name":"Liquid","items":["water"]}]}
- {"type":"cross","q":"Solve the crossword.","words":[{"word":"MERCURY","clue":"Planet closest to the Sun"}]}
Optional on any question: "img": n (the [IMAGE n] the question uses), "section": "heading it falls under",
"ai": true when YOU worked out the answer because the teacher gave no answer key for it,
"why": one short sentence (max 20 words, simple for the grade) explaining the answer, shown to the
student after answering. Use the teacher's explanation when the worksheet gives one.

Rules:
- Keep every question, option and word exactly as the teacher wrote it; fix nothing, add nothing,
  skip nothing that can be answered online. Keep the teacher's order.
- "Tick the correct option"/(a)(b)(c)(d) questions are mcq; options without the (a) labels.
- A blank followed by choices in brackets, e.g. "Rita ___ a mile every day. (run/runs)", is mcq:
  "q" is the sentence with its ___ but without the brackets; "options" are the bracket choices
  in the teacher's order.
- Other blanks, gaps and "____" lines become fill. One "___" per blank in "q".
- True/False, Yes/No become tf. "Match the following" columns become one match question.
- "Tick all that apply"/"which of these are ..." with more than one correct option become multi.
- "Arrange in order", "put in sequence", "number the steps" become order.
- Blanks to fill "using words from the box" become bank; box words not used go in "extra".
- "Classify", "sort", "put into the correct column/group", tables with group headings to fill become sort.
- A crossword with clues becomes cross: one entry per answer word (letters only) with its clue.
- One-word/very short answers become short. Long answers (explain, describe, write a paragraph,
  draw) cannot be auto-marked: leave them out and list them in "notes".
- Use the teacher's answer key when given. If none, answer correctly yourself and set "ai": true.
- For fill/short, add obvious accepted variants (numbers as digits and words, "Mt."/"Mount").
  Never add variants that differ only in capitals or punctuation: marking already ignores them.
- Never put the answer in the question text. Leave out names/roll/date lines and instructions
  to the student that are not questions.
- Pictures may be attached. Read questions printed on them. A picture marked with red numbered
  boxes shows where the listed answer boxes sit; use each box's listed answer as the answer key.
  Dropdowns become mcq (same options, correct one as "answer"); drag items into drop zones that
  form groups/columns become sort; boxes placed on a diagram (labels, phases, parts) become
  {"type":"label","q":"instruction","img":1,"fields":[{"box":n,"answer":"text"}]} with one entry
  per drop zone/box (for a drop zone, the answer is the words of the draggable item that belongs
  there, read from the picture); refer to boxes as "box 3" in other questions; text boxes become fill/short; letter-per-box grids become cross.
- When "remake" is true: do NOT copy the worksheet. Write NEW questions in simple, correct
  English that test the same concepts, facts and vocabulary at the same grade, about as many as
  the original. Use a varied mix of types and change each question's style, e.g. turn mcq into
  sort, match, bank, order, multi, tf or cross, and blanks into mcq or bank. Set "ai": true on
  every question. No label questions in remake mode."""


CHECK_SYSTEM = """You proof-check a teacher's interactive school worksheet for P.P. International School
(CBSE, India) before it reaches students. You receive the worksheet as JSON; each question has
"n" (its number), "type", "q", and its options/answer/pairs.

Flag only real problems a student would hit:
- the marked answer is wrong, or another option/answer is also correct;
- an MCQ whose correct option is missing, or two options that are the same;
- a fill/short answer that would mark a correct student answer wrong (missing a common variant);
- match pairs that are wrongly paired or could pair more than one way;
- order items in the wrong order; sort items in the wrong group or fitting two groups;
- a crossword word that does not fit its clue; a label answer that names the wrong part;
- an explanation ("why") that is wrong or does not match the answer;
- spelling, grammar or punctuation mistakes in the question, options, answers or explanation;
- a question that is unclear, gives away its answer, or is above/below the stated grade.
Marking already ignores capitals, quotes, extra punctuation, articles, plurals and small spelling
slips, and accepts a full sentence containing the answer. In a fill/short "answer" list each item is
a separate accepted answer (the teacher types them with " / " between). Never flag capitals, quotes
or formatting of answers.
Your knowledge stops at your training date, and worksheets often cover recent current affairs.
Never call a fact about an event, award, summit, match or result from 2024 onwards wrong just
because you do not know it, and never flag who currently holds an office (President, Vice-President,
Prime Minister, Chief Justice, CEC, governors, chief ministers, ministers, secretaries such as the
Foreign Secretary, service chiefs, RBI Governor, heads of organisations or countries): these change
after your training. Assume the teacher is right. Flag such a fact only if
the worksheet contradicts itself.
Do not flag style preferences or things that are fine.
Write each issue for a busy teacher who is not technical: one or two short sentences in simple
English, no jargon (never say "expand", "variants", "case", "string" or "type"). Say what to change
and exactly what to type or where, e.g. 'In the answer box, type: runs (not run).' or 'This asks two
things but the box takes one answer. Change the question to: "What is fixing this called?" and keep
the answer: delimitation.'

When an issue says a fact, date, event, name, place or number is wrong, also give "search": a
short web search query that would settle it (e.g. "18th BRICS summit host city").
Return ONLY JSON: {"flags": [{"n": 3, "issue": "...", "search": "..."}]}. Use [] when nothing is wrong."""


def _origin_ok(request: Request) -> bool:
    o = request.headers.get("origin", "")
    return o == ALLOWED_ORIGIN or o.removeprefix("https://") in SHORT_HOSTS or bool(LOCAL_ORIGIN.match(o))


def _ip(request: Request) -> str:
    return (request.headers.get("fly-client-ip") or (request.client.host if request.client else "")) or "?"


def _rate_ok(ip: str, per_min: int) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= per_min:
        return False
    q.append(now)
    return True


def _ai_ok(cap: int = 800) -> bool:
    now = time.time()
    while _ai_day and now - _ai_day[0] > 86400:
        _ai_day.popleft()
    if len(_ai_day) >= cap:
        return False
    _ai_day.append(now)
    return True


def _err(msg: str, code: int) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=code)


def _now() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M")


def new_id() -> str:
    # LowercaseURLMiddleware lowercases every path, so ids must be lowercase
    return "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz23456789") for _ in range(10))


def review_key() -> str:
    return os.getenv("LW_REVIEW_KEY", "")


SUBJ_SHORT = {"general knowledge": "gk", "mathematics": "maths", "social science": "sst", "computer science": "cs",
              "artificial intelligence": "ai", "environmental studies": "evs", "information technology": "it"}
RESERVED = {"make", "review", "api", "docs", "redoc", "vendor", "index", "static", "health", "worksheet"}


def slugify(t, n: int = 40) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:n].strip("-")


def auto_slug(sheet: dict) -> str:
    """e.g. General Knowledge, Grade 7, Current Affairs -> gk7-current-affairs"""
    subj = (sheet.get("subject") or "").strip().lower()
    inner = re.search(r"\(([^)]+)\)", subj)  # "Science (Physics)" -> physics
    subj = SUBJ_SHORT.get(subj) or slugify(inner.group(1) if inner else subj).split("-")[0]
    g = re.search(r"\d+", sheet.get("grade") or "")
    grade = g.group() if g else slugify(sheet.get("grade"), 4)
    return "-".join(x for x in (subj + grade, slugify(sheet.get("topic") or sheet.get("title"), 30)) if x) or "worksheet"


async def _free_slug(db, want: str, sid: str) -> str:
    base = want if want and want not in RESERVED else "worksheet"
    for i in range(1, 500):
        cand = base if i == 1 else f"{base[:37]}-{i}"
        cur = await db.execute("SELECT 1 FROM lw_sheets WHERE (slug = ? OR id = ?) AND id != ?", (cand, cand, sid))
        if not await cur.fetchone():
            return cand
    return new_id()


def short_base() -> str:
    """Set LW_SHORT_BASE (e.g. https://ws.ppi.school) once its DNS works; until then links stay on GitHub Pages."""
    return os.getenv("LW_SHORT_BASE", "").strip().rstrip("/")


def student_link(sid: str, slug: str = "") -> str:
    b = short_base()
    return f"{b}/{slug or sid}" if b else f"{PAGES}worksheet.html?id={sid}"


def edit_link(sid: str, key: str) -> str:
    b = short_base()
    return f"{b}/make?id={sid}&key={key}" if b else f"{PAGES}worksheet-maker.html?id={sid}&key={key}"


def review_link() -> str:
    b = short_base()
    return f"{b}/review?key={review_key()}" if b else f"{PAGES}worksheet-review.html?key={review_key()}"


async def _db():
    global _ready
    db = await get_db()
    if not _ready:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS lw_sheets (
                id TEXT PRIMARY KEY,
                edit_key TEXT NOT NULL,
                data TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'submitted',
                comment TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lw_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sheet_id TEXT NOT NULL,
                student TEXT NOT NULL,
                cls TEXT NOT NULL DEFAULT '',
                section TEXT NOT NULL DEFAULT '',
                score REAL NOT NULL,
                total INTEGER NOT NULL,
                marks TEXT NOT NULL,
                answers TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS lw_attempts_sheet ON lw_attempts(sheet_id);
        """)
        cur = await db.execute("PRAGMA table_info(lw_sheets)")
        if "slug" not in [c[1] for c in await cur.fetchall()]:
            await db.execute("ALTER TABLE lw_sheets ADD COLUMN slug TEXT")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS lw_sheets_slug ON lw_sheets(slug)")
        await db.commit()
        _ready = True
    return db


# ---------------------------------------------------------------- cleaning and marking

def _s(v, n: int = 500) -> str:
    return str(v if v is not None else "").strip()[:n]


def norm(v) -> str:
    t = unicodedata.normalize("NFKC", str(v or "")).lower()
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = re.sub(r"\s+", " ", t).strip()
    core = t.lstrip(" \"'").rstrip(" \"'.,;:!?")
    return core or t


def _alts(v) -> list[str]:
    if isinstance(v, (list, tuple)):
        items = v
    else:
        items = re.split(r"\s+/\s+", str(v or ""))
    out, seen = [], set()
    for x in items:
        x = _s(x, 200)
        if x and norm(x) not in seen:
            seen.add(norm(x))
            out.append(x)
    return out[:12]


def _uniq(items, n: int, cap: int) -> list[str]:
    out, seen = [], set()
    for x in items or []:
        x = _s(x, n)
        if x and norm(x) not in seen:
            seen.add(norm(x))
            out.append(x)
    return out[:cap]


def _letters(v) -> str:
    return re.sub(r"[^A-Z]", "", unicodedata.normalize("NFKD", str(v or "")).upper())


def _clean_new(t: str, q: dict, c: dict) -> bool:
    """Fill c for the newer question types; False when the question is incomplete."""
    if t == "multi":
        opts = [_s(o, 400) for o in (q.get("options") or []) if _s(o, 400)][:8]
        ans = q.get("answer") if isinstance(q.get("answer"), list) else []
        idx = sorted({int(a) for a in ans if isinstance(a, (int, float, str)) and str(a).lstrip("-").isdigit()
                      and 0 <= int(a) < len(opts)})
        if len(opts) < 2 or not idx:
            return False
        c.update(options=opts, answer=idx)
    elif t == "order":
        items = _uniq(q.get("items"), 300, 10)
        if len(items) < 2:
            return False
        c["items"] = items
    elif t == "bank":
        c["q"] = re.sub(r"_{3,}", "___", c["q"])
        if "___" not in c["q"]:
            c["q"] += " ___"
        n = c["q"].count("___")
        ans = q.get("answer") or []
        if not isinstance(ans, list):
            ans = [ans]
        blanks = [_alts(a) for a in ans][:n]
        if len(blanks) < n or not all(blanks):
            return False
        used = {norm(b[0]) for b in blanks}
        c.update(answer=blanks, extra=[x for x in _uniq(q.get("extra"), 100, 10) if norm(x) not in used])
    elif t == "sort":
        groups, seen = [], set()
        for g in (q.get("groups") or [])[:6]:
            if not isinstance(g, dict) or not _s(g.get("name"), 100):
                continue
            items = [x for x in _uniq(g.get("items"), 100, 20) if norm(x) not in seen]
            seen.update(norm(x) for x in items)
            groups.append({"name": _s(g.get("name"), 100), "items": items})
        if len(groups) < 2 or sum(len(g["items"]) for g in groups) < 2 or len(seen) > 30:
            return False
        c["groups"] = groups
    elif t == "label":
        labels = []
        for lb in (q.get("labels") or [])[:15]:
            if not isinstance(lb, dict):
                continue
            try:
                x, y = float(lb.get("x")), float(lb.get("y"))
            except (TypeError, ValueError):
                continue
            alts = _alts(lb.get("answer"))
            if alts and 0 <= x <= 100 and 0 <= y <= 100:
                labels.append({"x": round(x, 1), "y": round(y, 1), "answer": alts})
        if not c.get("img") or not labels:
            return False
        c["labels"] = labels
    elif t == "cross":
        words, seen = [], set()
        for w in (q.get("words") or [])[:15]:
            if not isinstance(w, dict):
                continue
            word, clue = _letters(w.get("word")), _s(w.get("clue"), 300)
            if 2 <= len(word) <= 15 and clue and word not in seen:
                seen.add(word)
                words.append({"word": word, "clue": clue})
        if len(words) < 2:
            return False
        c.update(words=words, grid=build_crossword(words))
    return True


def build_crossword(words: list[dict]) -> dict:
    """Lay the words out on a grid, crossing them where letters allow. Deterministic."""
    cells: dict[tuple[int, int], list] = {}
    placed: list[tuple[int, int, int, str]] = []
    step = {"A": (0, 1), "D": (1, 0)}

    def crossings(w, r, c, d):
        dr, dc = step[d]
        if (r - dr, c - dc) in cells or (r + dr * len(w), c + dc * len(w)) in cells:
            return -1
        n = 0
        for i, ch in enumerate(w):
            rr, cc = r + dr * i, c + dc * i
            cell = cells.get((rr, cc))
            if cell:
                if cell[0] != ch or d in cell[1]:
                    return -1
                n += 1
            elif (rr + dc, cc + dr) in cells or (rr - dc, cc - dr) in cells:
                return -1
        return n

    def area(w, r, c, d):
        dr, dc = step[d]
        rs = [k[0] for k in cells] + [r, r + dr * (len(w) - 1)]
        cs = [k[1] for k in cells] + [c, c + dc * (len(w) - 1)]
        return (max(rs) - min(rs) + 1) * (max(cs) - min(cs) + 1), max(max(rs) - min(rs), max(cs) - min(cs))

    order = sorted(range(len(words)), key=lambda i: (-len(words[i]["word"]), i))
    for i in order:
        w = words[i]["word"]
        best = None
        if not cells:
            best = (0, 0, "A")
        else:
            cands = []
            for (r0, c0), (ch, _) in sorted(cells.items()):
                for k, wc in enumerate(w):
                    if wc != ch:
                        continue
                    for d in ("A", "D"):
                        dr, dc = step[d]
                        r, c = r0 - dr * k, c0 - dc * k
                        n = crossings(w, r, c, d)
                        if n > 0:
                            a, side = area(w, r, c, d)
                            cands.append((-n, side, a, r, c, d))
            if not cands:
                rs = [k[0] for k in cells]
                cs = [k[1] for k in cells]
                for r in range(min(rs) - 2, max(rs) + 3):
                    for c in range(min(cs) - len(w) - 1, max(cs) + 3):
                        for d in ("A", "D"):
                            if crossings(w, r, c, d) == 0:
                                a, side = area(w, r, c, d)
                                cands.append((0, side, a, r, c, d))
            if cands:
                best = min(cands)[3:]
        if best is None:
            continue
        r, c, d = best
        dr, dc = step[d]
        for k, ch in enumerate(w):
            cell = cells.setdefault((r + dr * k, c + dc * k), [ch, set()])
            cell[1].add(d)
        placed.append((i, r, c, d))
    r0 = min(k[0] for k in cells)
    c0 = min(k[1] for k in cells)
    starts = sorted({(r - r0, c - c0) for _, r, c, _ in placed})
    num = {p: n + 1 for n, p in enumerate(starts)}
    entries = []
    for i, r, c, d in sorted(placed, key=lambda p: (p[3], num[(p[1] - r0, p[2] - c0)])):
        rr, cc = r - r0, c - c0
        entries.append({"num": num[(rr, cc)], "dir": d, "r": rr, "c": cc, "len": len(words[i]["word"]),
                        "clue": words[i]["clue"], "word": words[i]["word"]})
    return {"rows": max(k[0] for k in cells) - r0 + 1, "cols": max(k[1] for k in cells) - c0 + 1,
            "entries": entries}


def clean_email(v) -> str:
    e = _s(v, 120).lower()
    return e if re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", e) else ""


def clean_sheet(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("bad sheet")
    meta = {k: _s(raw.get(k), 300) for k in ("title", "grade", "subject", "topic", "teacher", "concept", "chapter", "instructions")}
    meta["feedback"] = "end" if raw.get("feedback") == "end" else "each"
    meta["email"] = clean_email(raw.get("email"))
    qs = []
    for q in (raw.get("questions") or [])[:MAX_Q]:
        if not isinstance(q, dict) or q.get("type") not in TYPES:
            continue
        t = q["type"]
        c = {"type": t, "q": _s(q.get("q"), 1500), "section": _s(q.get("section"), 200)}
        img = q.get("img")
        if isinstance(img, str) and img.startswith("data:image/") and len(img) < 900_000:
            c["img"] = img
        if t == "mcq":
            opts = [_s(o, 400) for o in (q.get("options") or []) if _s(o, 400)][:8]
            try:
                a = int(q.get("answer"))
            except (TypeError, ValueError):
                a = -1
            if len(opts) < 2 or not 0 <= a < len(opts):
                continue
            c.update(options=opts, answer=a)
        elif t == "tf":
            a = q.get("answer")
            if isinstance(a, str):
                a = norm(a) in ("true", "t", "yes")
            c["answer"] = bool(a)
        elif t == "fill":
            c["q"] = re.sub(r"_{3,}", "___", c["q"])
            if "___" not in c["q"]:
                c["q"] += " ___"
            n = c["q"].count("___")
            ans = q.get("answer") or []
            if not isinstance(ans, list):
                ans = [ans]
            blanks = [_alts(a) for a in ans][:n]
            if len(blanks) < n or not all(blanks):
                continue
            c["answer"] = blanks
        elif t == "match":
            pairs = [[_s(p[0], 300), _s(p[1], 300)] for p in (q.get("pairs") or [])
                     if isinstance(p, (list, tuple)) and len(p) >= 2 and _s(p[0]) and _s(p[1])][:10]
            if len(pairs) < 2:
                continue
            c["pairs"] = pairs
        elif t == "short":
            alts = _alts(q.get("answer"))
            if not alts:
                continue
            c["answer"] = alts
        elif not _clean_new(t, q, c):
            continue
        why = _s(q.get("why"), 400)
        if why:
            c["why"] = why
        qs.append(c)
    if not qs:
        raise ValueError("no questions")
    meta["questions"] = qs
    return meta


def _mixed(items: list, rnd: random.Random) -> list:
    out = list(items)
    for _ in range(5):
        rnd.shuffle(out)
        if len(out) < 2 or out != list(items):
            break
    return out


def student_view(sheet: dict, sid: str) -> dict:
    out = {k: v for k, v in sheet.items() if k not in ("questions", "check", "email")}
    qs = []
    rnd = random.Random(sid)
    for i, q in enumerate(sheet["questions"]):
        v = {"n": i, "type": q["type"], "q": q["q"], "section": q.get("section", "")}
        if q.get("img"):
            v["img"] = q["img"]
        if q["type"] == "mcq":
            v["options"] = q["options"]
        elif q["type"] == "fill":
            v["blanks"] = len(q["answer"])
        elif q["type"] == "match":
            v["left"] = [p[0] for p in q["pairs"]]
            right = [p[1] for p in q["pairs"]]
            rnd.shuffle(right)
            v["right"] = right
        elif q["type"] == "multi":
            v["options"] = q["options"]
        elif q["type"] == "order":
            v["items"] = _mixed(q["items"], rnd)
        elif q["type"] == "bank":
            v["blanks"] = len(q["answer"])
            v["bank"] = _mixed([a[0] for a in q["answer"]] + q.get("extra", []), rnd)
        elif q["type"] == "sort":
            v["groups"] = [g["name"] for g in q["groups"]]
            v["bank"] = _mixed([x for g in q["groups"] for x in g["items"]], rnd)
        elif q["type"] == "label":
            v["spots"] = [{"x": lb["x"], "y": lb["y"]} for lb in q["labels"]]
            v["bank"] = _mixed([lb["answer"][0] for lb in q["labels"]], rnd)
        elif q["type"] == "cross":
            g = q["grid"]
            v["grid"] = {"rows": g["rows"], "cols": g["cols"],
                         "entries": [{k: e[k] for k in ("num", "dir", "r", "c", "len", "clue")} for e in g["entries"]]}
        qs.append(v)
    out["questions"] = qs
    return out


_NOT = {"not", "no", "never", "non", "isn't", "aren't", "wasn't", "don't", "doesn't", "can't", "cannot"}


def _words(v) -> list[str]:
    ws = re.findall(r"[a-z0-9]+(?:'[a-z]+)?", norm(v))
    out = [w for w in ws if w not in ("a", "an", "the")] or ws
    return [w[:-3] + "f" if w.endswith("ves") and len(w) > 4 else w[:-2] if w.endswith("es") and len(w) > 4
            else w[:-1] if w.endswith("s") and len(w) > 3 else w for w in out]


def _edits(x: str, y: str) -> int:
    prev = list(range(len(y) + 1))
    for i, cx in enumerate(x, 1):
        cur = [i]
        for j, cy in enumerate(y, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (cx != cy)))
        prev = cur
    return prev[-1]


def _near(x: str, y: str) -> bool:
    n = len(y)
    k = 0 if n <= 4 else 1 if n <= 7 else 2
    return abs(len(x) - n) <= k and _edits(x, y) <= k


_MATHS = re.compile(r"[+*/=<>^%\u00d7\u00f7]|(?:^|[^a-z])[a-z]\s*-|-\s*[a-z](?:[^a-z]|$)")


def close_enough(a, key) -> bool:
    """One-word/short answers: ignore case, a/an/the, plurals and small spelling slips per word.
    Key words must appear in order; up to two extra words are fine unless they negate the key."""
    na, nk = norm(a), norm(key)
    if na and na == nk:
        return True
    if len(na) > 120 or re.search(r"\d", na + nk) or _MATHS.search(na + " " + nk) or not re.search(r"[a-z]", nk):
        return False
    got, want = _words(a), _words(key)
    if not got or not want or _NOT & set(got) != _NOT & set(want):
        return False
    i = 0
    for w in want:
        while i < len(got) and not _near(got[i], w):
            i += 1
        if i == len(got):
            return False
        i += 1
    return len(got) - len(want) <= 2


_PRON = {"he": "he", "she": "he", "his": "his", "her": "his", "him": "his", "hers": "his", "himself": "himself", "herself": "himself"}


def _same_word(x: str, y: str) -> bool:
    if _PRON.get(x, x) == _PRON.get(y, y):
        return True
    return len(y) >= 4 and _edits(x, y) <= 1


def sentence_ok(a, key, question) -> bool:
    """'Rewrite the sentence...' answers: accept the question's sentence with the key put in place of one word."""
    src = re.split(r"[:\n]", str(question or ""))[-1]
    sw, got, kw = _words(src), _words(a), _words(key)
    if len(sw) < 3 or not kw or len(kw) > 3 or len(got) != len(sw) - 1 + len(kw):
        return False
    for i, old in enumerate(sw):
        if any(_near(old, k) for k in kw):
            continue
        cand = sw[:i] + kw + sw[i + 1:]
        if all(_near(g, c) for g, c in zip(got[i:i + len(kw)], kw)) and all(
                _same_word(g, c) for j, (g, c) in enumerate(zip(got, cand)) if not i <= j < i + len(kw)):
            return True
    return False


def mark_one(q: dict, a) -> tuple[float, object]:
    """Return (fraction correct 0..1, the correct answer to show)."""
    t = q["type"]
    if t == "mcq":
        try:
            ok = int(a) == q["answer"]
        except (TypeError, ValueError):
            ok = False
        return float(ok), q["answer"]
    if t == "tf":
        return float(isinstance(a, bool) and a == q["answer"]), q["answer"]
    if t == "fill":
        a = a if isinstance(a, list) else []
        right = sum(1 for i, alts in enumerate(q["answer"])
                    if i < len(a) and norm(a[i]) and norm(a[i]) in {norm(x) for x in alts})
        return right / len(q["answer"]), [alts[0] for alts in q["answer"]]
    if t == "match":
        a = a if isinstance(a, list) else []
        right = sum(1 for i, p in enumerate(q["pairs"]) if i < len(a) and norm(a[i]) == norm(p[1]))
        return right / len(q["pairs"]), [p[1] for p in q["pairs"]]
    if t == "short":
        return float(any(close_enough(a, x) or sentence_ok(a, x, q.get("q")) for x in q["answer"])), q["answer"][0]
    if t == "multi":
        a = a if isinstance(a, list) else []
        picked = {int(x) for x in a if isinstance(x, (int, float)) and not isinstance(x, bool)}
        good = set(q["answer"])
        return max(0.0, (len(picked & good) - len(picked - good)) / len(good)), q["answer"]
    if t == "order":
        a = a if isinstance(a, list) else []
        right = sum(1 for i, x in enumerate(q["items"]) if i < len(a) and norm(a[i]) == norm(x))
        return right / len(q["items"]), q["items"]
    if t in ("bank", "label"):
        keys = q["answer"] if t == "bank" else [lb["answer"] for lb in q["labels"]]
        a = a if isinstance(a, list) else []
        right = sum(1 for i, alts in enumerate(keys)
                    if i < len(a) and norm(a[i]) and norm(a[i]) in {norm(x) for x in alts})
        return right / len(keys), [alts[0] for alts in keys]
    if t == "sort":
        a = {norm(k): norm(v) for k, v in a.items()} if isinstance(a, dict) else {}
        items = [(norm(x), norm(g["name"])) for g in q["groups"] for x in g["items"]]
        right = sum(1 for x, g in items if a.get(x) == g)
        return right / len(items), {g["name"]: g["items"] for g in q["groups"]}
    if t == "cross":
        a = a if isinstance(a, list) else []
        es = q["grid"]["entries"]
        right = sum(1 for i, e in enumerate(es) if i < len(a) and _letters(a[i]) == e["word"])
        return right / len(es), [e["word"] for e in es]
    return 0.0, None


def mark(sheet: dict, answers: dict, tries: dict | None = None) -> tuple[list[dict], float]:
    """A question answered right only on the second try earns half."""
    res, total = [], 0.0
    tries = tries if isinstance(tries, dict) else {}
    for i, q in enumerate(sheet["questions"]):
        f, correct = mark_one(q, answers.get(str(i)))
        try:
            second = int(tries.get(str(i)) or 0) >= 2
        except (TypeError, ValueError):
            second = False
        f = round(f * (0.5 if second else 1), 2)
        total += f
        r = {"n": i, "score": f, "correct": correct}
        if q.get("why"):
            r["why"] = q["why"]
        res.append(r)
    return res, round(total, 2)


async def _load(sid: str):
    db = await _db()
    try:
        cur = await db.execute("SELECT * FROM lw_sheets WHERE id = ? OR slug = ? ORDER BY id = ? DESC",
                               (sid, sid.lower(), sid))
        row = await cur.fetchone()
    finally:
        await db.close()
    return row


def _can_edit(row, key: str) -> bool:
    if not key:
        return False
    rk = review_key()
    return secrets.compare_digest(key, row["edit_key"]) or bool(rk and secrets.compare_digest(key, rk))


async def _body(request: Request, limit: int):
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > limit:
        return None
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            return None
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


# ---------------------------------------------------------------- ChatGPT conversion

async def _ask(client, text: str, meta: dict, images: list[str] | None = None, remake: bool = False) -> dict:
    last = None
    user = json.dumps({"worksheet": meta, "remake": remake, "text": text}, ensure_ascii=False)
    content = [{"type": "text", "text": user}] + [{"type": "image_url", "image_url": {"url": u, "detail": "high"}} for u in (images or [])]
    for model in CONVERT_MODELS:
        try:
            resp = await client.chat.completions.create(
                model=model, temperature=0.4 if remake else 0, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": content if images else user}],
                timeout=120,
            )
            return json.loads(resp.choices[0].message.content or "{}")
        except Exception as e:  # noqa: BLE001
            last = e
            logger.warning("lw convert %s failed: %s", model, e)
    raise RuntimeError(str(last))


@router.post("/api/lw/convert")
async def lw_convert(request: Request):
    if not _origin_ok(request):
        return _err("This service is only for the PPIS Live Worksheet maker.", 403)
    if not _rate_ok(_ip(request), 10):
        return _err("Too many conversions in a minute. Please wait a moment.", 429)
    data = await _body(request, 15_000_000)
    if data is None:
        return _err("That file is too large. Please use a file under 10 MB.", 413)
    text = _s(data.get("text"), MAX_TEXT)
    url, file, remake = _s(data.get("url"), 2000), data.get("file"), bool(data.get("remake"))
    src = {"text": "", "images": [], "vision": [], "spots": {}}
    try:
        if url:
            src = {**src, **await lw_import.read_url(url)}
        elif isinstance(file, dict) and isinstance(file.get("data"), str):
            src = {**src, **await asyncio.to_thread(lw_import.read_file, _s(file.get("name"), 200), file["data"])}
    except lw_import.ImportError_ as e:
        return _err(str(e), 400)
    except Exception as e:  # noqa: BLE001
        logger.warning("lw import failed: %s", e)
        return _err("That worksheet could not be read. Try a PDF or a screenshot instead.", 400)
    if src["text"]:
        text = (src["text"] + ("\n\nTeacher's note/answer key:\n" + text if text else ""))[:MAX_TEXT]
    if len(text) < 20:
        return _err("There's no worksheet text to convert.", 400)
    meta = {k: _s(data.get(k), 200) for k in ("grade", "subject", "topic")}
    from app.services.openai_service import get_client
    client = get_client()
    if client is None:
        return _err("ChatGPT is not set up on the school server.", 503)
    if not _ai_ok():
        return _err("The converter has done all its work for today. Please try again tomorrow.", 429)
    try:
        out = await _ask(client, text, meta, (src["vision"] + src["images"])[:6], remake)
    except RuntimeError:
        return _err("ChatGPT could not be reached. Please try again.", 502)
    qs = []
    for q in (out.get("questions") or [])[:MAX_Q]:
        if isinstance(q, dict) and q.get("type") == "label" and src["spots"] and not remake:
            q = _spots_to_label(q, src["spots"])
        if not isinstance(q, dict) or q.get("type") not in AI_TYPES:
            continue
        if q["type"] in ("fill", "bank") and isinstance(q.get("answer"), list):
            q["answer"] = [a if isinstance(a, list) else _alts(a) for a in q["answer"]]
        qs.append(q)
    return {
        "title": _s(out.get("title"), 200),
        "questions": qs,
        "images": src["images"],
        "notes": [_s(n, 300) for n in (out.get("notes") or []) if _s(n)][:20],
    }


def _spots_to_label(q: dict, spots: dict) -> dict | None:
    labels = []
    for f in q.get("fields") or []:
        k, given = (f.get("box"), f.get("answer")) if isinstance(f, dict) else (f, None)
        sp = spots.get(int(k)) if str(k).isdigit() else None
        if not sp:
            continue
        if sp["kind"] == "choose":
            ans = [a[1:] for a in sp["answer"] if a.startswith("*")]
        elif sp["kind"] in ("drop", "drag", "join", "select", "tick", "check"):
            ans = given if isinstance(given, list) else [_s(given, 200)]
        else:
            ans = sp["answer"]
        ans = [a.strip() for a in ans if a.strip()]
        if ans:
            labels.append({"x": sp["x"], "y": sp["y"], "answer": ans})
    if len(labels) < 1:
        return None
    return {"type": "label", "q": q.get("q") or "Label the picture.", "img": 1, "labels": labels, "section": q.get("section", ""), "why": q.get("why", "")}


def _for_check(sheet: dict) -> dict:
    meta = {k: sheet.get(k, "") for k in ("title", "grade", "subject", "topic", "instructions")}
    qs = []
    for i, q in enumerate(sheet["questions"], 1):
        v = {k: q[k] for k in ("type", "q", "options", "answer", "pairs", "items", "extra", "groups", "why") if k in q}
        if q.get("type") == "mcq":
            v["answer"] = q["options"][q["answer"]]
        if q.get("type") == "multi":
            v["answer"] = [q["options"][k] for k in q["answer"]]
        if q.get("type") == "label":
            v["labels"] = [lb["answer"] for lb in q["labels"]]
        if q.get("type") == "cross":
            v["words"] = q["words"]
        if q.get("img"):
            v["has_picture"] = True
        qs.append({"n": i, **v})
    return {**meta, "questions": qs}


async def self_check(sheet: dict) -> dict | None:
    """Ask ChatGPT to proof-check a cleaned sheet. None when it could not run."""
    from app.services.openai_service import get_client
    client = get_client()
    if client is None or not _ai_ok():
        return None
    user = json.dumps(_for_check(sheet), ensure_ascii=False)
    for model in CONVERT_MODELS:
        try:
            resp = await client.chat.completions.create(
                model=model, temperature=0, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": f"{CHECK_SYSTEM}\n\nToday's date: {_now()[:10]}."}, {"role": "user", "content": user}],
                timeout=90,
            )
            out = json.loads(resp.choices[0].message.content or "{}")
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("lw check %s failed: %s", model, e)
    else:
        return None
    flags, total = [], len(sheet["questions"])
    for f in out.get("flags") or []:
        try:
            n = int(f.get("n"))
        except (AttributeError, TypeError, ValueError):
            continue
        issue = _s(f.get("issue"), 300)
        if 1 <= n <= total and issue:
            flags.append({"n": n, "issue": issue, "search": _s(f.get("search"), 200)})
    if flags:
        flags = await _verify_flags(client, sheet, flags)
    flags = [{"n": f["n"], "issue": f["issue"]} for f in flags]
    return {"flags": flags[:60], "at": _now()}


VERIFY_SYSTEM = """An AI wrote a note saying a fact on a school worksheet is wrong. Your own knowledge is out
of date, so decide ONLY from the web search results given (today's date is given too).
- Results show the worksheet is right: {"keep": false}
- Results show the note is right: {"keep": true, "issue": "<the note, corrected if needed, in simple words>"}
- Results don't settle it: {"keep": true, "issue": "Please double-check: <the note>"}
Return ONLY that JSON."""


async def _web_search(client, query: str, today: str) -> str:
    for model in CONVERT_MODELS:
        try:
            resp = await client.responses.create(
                model=model, temperature=0, tools=[{"type": "web_search_preview"}], tool_choice="required",
                input=f"{query} (today is {today})", timeout=120,
            )
            return resp.output_text or ""
        except Exception as e:  # noqa: BLE001
            logger.warning("lw search %s failed: %s", model, e)
    return ""


async def _verify_one(client, meta: dict, flag: dict, question) -> dict | None:
    """Search the web for a factual flag, then keep, reword or drop it. Other flags pass unchanged."""
    if not flag.get("search"):
        return flag
    found = await _web_search(client, flag["search"], meta["today"])
    if not found:
        return flag
    body = json.dumps({**meta, "question": question, "note": flag["issue"], "search_results": found[:6000]},
                      ensure_ascii=False)
    for model in CONVERT_MODELS:
        try:
            resp = await client.chat.completions.create(
                model=model, temperature=0, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": VERIFY_SYSTEM}, {"role": "user", "content": body}],
                timeout=90,
            )
            out = json.loads(resp.choices[0].message.content or "{}")
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("lw verify %s failed: %s", model, e)
    else:
        return flag
    if out.get("keep") is False:
        return None
    return {**flag, "issue": _s(out.get("issue"), 300) or flag["issue"]}


async def _verify_flags(client, sheet: dict, flags: list[dict]) -> list[dict]:
    """Web-check factual flags so recent facts the model doesn't know are not called wrong."""
    qs = {q["n"]: q for q in _for_check(sheet)["questions"]}
    meta = {"today": _now()[:10], **{k: sheet.get(k, "") for k in ("title", "grade", "subject", "topic", "instructions")}}
    done = await asyncio.gather(*(_verify_one(client, meta, f, qs.get(f["n"])) for f in flags[:20]))
    return [f for f in done if f] + flags[20:]


# ---------------------------------------------------------------- reviewer email

MAIL_NAME = "Alisha Kanwar"
PAGES = os.getenv("LW_PAGES", "https://alishakanwar-crypto.github.io/ppis-question-papers/")


def _review_mail(sheet: dict, again: bool) -> tuple[str, str]:
    who = sheet.get("teacher") or "A teacher"
    what = " · ".join(x for x in (sheet.get("grade"), sheet.get("subject")) if x)
    title = sheet.get("title") or sheet.get("topic") or "Untitled worksheet"
    subject = f"{'Updated' if again else 'New'} worksheet to review: {title}" + (f" ({what})" if what else "")
    lines = [f"{who} has {'corrected and re-sent' if again else 'sent'} a Retain Bridge worksheet for review.", "",
             f"Title: {title}"]
    for label, k in (("Teacher", "teacher"), ("Grade", "grade"), ("Subject", "subject"), ("Topic", "topic")):
        if sheet.get(k):
            lines.append(f"{label}: {sheet[k]}")
    lines.append(f"Questions: {len(sheet['questions'])}")
    chk = sheet.get("check")
    lines.append("")
    if chk is None:
        lines.append("Self-check: did not run.")
    elif not chk["flags"]:
        lines.append("Self-check: no problems found.")
    else:
        lines.append(f"Self-check: {len(chk['flags'])} possible problem(s):")
        lines += [f"  Q{f['n']}: {f['issue']}" for f in chk["flags"][:20]]
    lines += ["", f"Open your review page to try it and approve it: {review_link()}"]
    return " ".join(subject.split())[:200], "\n".join(lines)


async def _send_mail(to: str, subject: str, body: str) -> None:
    """Send as "Alisha Kanwar" from Alisha's account: Apps Script web app if set, else SMTP. Never raises."""
    hook, token = os.getenv("LW_MAIL_WEBHOOK", ""), os.getenv("LW_MAIL_TOKEN", "")
    if hook and token:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
                r = await c.post(hook, json={"token": token, "to": to, "subject": subject,
                                             "body": body, "name": MAIL_NAME})
            if r.text.strip() != "ok":
                logger.warning("lw email webhook failed: %s %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            logger.warning("lw email webhook failed: %s", e)
        return
    user = os.getenv("LW_SMTP_USER", "alisha.kanwar@ppischool.in")
    password = os.getenv("LW_SMTP_PASSWORD", "")
    if not user or not password:
        return
    try:
        from app.services.email_service import send_email_async
        await send_email_async(to, subject, body, sender_name=MAIL_NAME,
                               smtp_user=user, smtp_password=password)
    except Exception as e:  # noqa: BLE001
        logger.warning("lw email failed: %s", e)


async def _notify_reviewer(sheet: dict, again: bool) -> None:
    to = os.getenv("LW_NOTIFY_EMAIL", "alisha.kanwar@ppischool.in")
    if not to or not review_key() or os.getenv("LW_NOTIFY_REVIEWER", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    subject, body = _review_mail(sheet, again)
    await _send_mail(to, subject, body)


def _teacher_mail(sheet: dict, sid: str, edit_key: str, status: str, comment: str, auto: bool = False) -> tuple[str, str]:
    title = sheet.get("title") or sheet.get("topic") or "Untitled worksheet"
    what = " · ".join(x for x in (sheet.get("grade"), sheet.get("subject")) if x)
    name = f" ({what})" if what else ""
    edit = edit_link(sid, edit_key)
    hi = f"Dear {sheet['teacher']}," if sheet.get("teacher") else "Dear Teacher,"
    if status == "approved":
        subject = f"Worksheet approved: {title}{name}"
        how = "passed the automatic check and is approved" if auto else "has been approved"
        lines = [hi, "", f"Your Retain Bridge worksheet \"{title}\"{name} {how}. Students can open it now.", "",
                 f"Student link to share: {student_link(sid, sheet.get('slug', ''))}"]
        if comment:
            lines += ["", f"Reviewer's note: {comment}"]
    else:
        subject = f"Changes needed: {title}{name}"
        lines = [hi, "", f"Your Retain Bridge worksheet \"{title}\"{name} needs a few changes before students can open it.", "",
                 f"Reviewer's comment: {comment or '(none)'}", "",
                 "Open your edit link, make the changes and press Save. It will go back for review."]
    lines += ["", f"Your edit link (keep private): {edit}"]
    return " ".join(subject.split())[:200], "\n".join(lines)


# ---------------------------------------------------------------- worksheets

@router.post("/api/lw/sheets")
async def lw_save(request: Request):
    """Create (no id) or update (id + key) a worksheet. Any save sends it for review again."""
    if not _origin_ok(request):
        return _err("This service is only for the PPIS Live Worksheet maker.", 403)
    if not _rate_ok(_ip(request), 30):
        return _err("Too many saves in a minute. Please wait a moment.", 429)
    data = await _body(request, MAX_SHEET)
    if data is None:
        return _err("The worksheet is too large. Use smaller or fewer pictures.", 413)
    try:
        sheet = clean_sheet(data.get("sheet") or {})
    except ValueError:
        return _err("Add at least one complete question (with its answer) before saving.", 400)
    sid, key = _s(data.get("id"), 40), _s(data.get("key"), 80)
    want = slugify(_s((data.get("sheet") or {}).get("slug"), 80))
    if sid:
        row = await _load(sid)
        if row is None or not _can_edit(row, key):
            return _err("You can't edit this worksheet from here.", 403)
        sid = row["id"]
    sheet["check"] = await self_check(sheet)
    now, reviewer = _now(), False
    clean = sheet["check"] is not None and not sheet["check"]["flags"]
    db = await _db()
    try:
        if sid:
            cur = await db.execute("SELECT * FROM lw_sheets WHERE id = ?", (sid,))
            row = await cur.fetchone()
            if row is None or not _can_edit(row, key):
                return _err("You can't edit this worksheet from here.", 403)
            reviewer = bool(review_key()) and secrets.compare_digest(key, review_key())
            old = row["slug"] or ""
            sheet["slug"] = old if (not want and old) or want == old else await _free_slug(db, want or auto_slug(sheet), sid)
            auto = not reviewer and clean and approval_on() and auto_approve_on()
            if reviewer and json.loads(row["data"]).get("auto_at"):
                sheet["auto_at"] = json.loads(row["data"])["auto_at"]
            elif auto:
                sheet["auto_at"] = now
            status = row["status"] if reviewer else ("approved" if auto else "submitted")
            comment = row["comment"] if reviewer else ""
            await db.execute("UPDATE lw_sheets SET data = ?, status = ?, comment = ?, updated_at = ?, slug = ? WHERE id = ?",
                             (json.dumps(sheet, ensure_ascii=False), status, comment, now, sheet["slug"], sid))
            key = row["edit_key"] if not reviewer else key
        else:
            auto = clean and approval_on() and auto_approve_on()
            if auto:
                sheet["auto_at"] = now
            sid, key, status = new_id(), secrets.token_urlsafe(18), "approved" if auto else "submitted"
            sheet["slug"] = await _free_slug(db, want or auto_slug(sheet), sid)
            await db.execute(
                "INSERT INTO lw_sheets (id, edit_key, data, status, comment, created_at, updated_at, slug) VALUES (?,?,?,?,?,?,?,?)",
                (sid, key, json.dumps(sheet, ensure_ascii=False), status, "", now, now, sheet["slug"]))
        await db.commit()
    finally:
        await db.close()
    edit_key = row["edit_key"] if data.get("id") else key
    if auto and sheet.get("email"):
        asyncio.create_task(_send_mail(sheet["email"], *_teacher_mail(sheet, sid, edit_key, "approved", "", auto=True)))
    elif not reviewer and not auto:
        asyncio.create_task(_notify_reviewer(sheet, again=bool(data.get("id"))))
    return {"id": sid, "key": key, "status": status, "questions": len(sheet["questions"]),
            "check": sheet["check"], "approval": approval_on(), "auto": auto,
            "slug": sheet["slug"], "link": student_link(sid, sheet["slug"]), "edit": edit_link(sid, key)}


@router.get("/api/lw/sheets/{sid}")
async def lw_get(sid: str, key: str = ""):
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    sid = row["id"]
    sheet = json.loads(row["data"])
    if key:
        if not _can_edit(row, key):
            return _err("This edit link is not valid.", 403)
        return {"id": sid, "sheet": sheet, "status": row["status"], "comment": row["comment"],
                "updated_at": row["updated_at"], "approval": approval_on(),
                "link": student_link(sid, row["slug"] or ""), "edit": edit_link(sid, key)}
    if not _open(row):
        return _err("This worksheet is still being checked. Please ask your teacher.", 423)
    return {"id": sid, "sheet": student_view(sheet, sid)}


@router.get("/api/lw/sheets/{sid}/download")
async def lw_download(sid: str, key: str = "", fmt: str = "docx"):
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    if not _can_edit(row, key):
        return _err("This edit link is not valid.", 403)
    sheet = json.loads(row["data"])
    view = student_view(sheet, row["id"])
    name = (slugify(sheet.get("title") or "", 60) or row["slug"] or row["id"]) + "-worksheet"
    try:
        if fmt == "pdf":
            body, mime, ext = await asyncio.to_thread(lw_export.to_pdf, sheet, view), "application/pdf", "pdf"
        else:
            body = await asyncio.to_thread(lw_export.to_docx, sheet, view)
            mime, ext = "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"
    except Exception:
        logger.exception("lw download failed for %s", row["id"])
        return _err("Could not make the file. Please try again.", 500)
    return Response(body, media_type=mime, headers={"Content-Disposition": f'attachment; filename="{name}.{ext}"'})


@router.post("/api/lw/sheets/{sid}/submit")
async def lw_submit(sid: str, request: Request):
    if not _origin_ok(request):
        return _err("Please open the worksheet from the school link.", 403)
    if not _rate_ok(_ip(request), 40):
        return _err("Too many submissions in a minute. Please wait a moment.", 429)
    data = await _body(request, 100_000)
    if data is None:
        return _err("Bad request.", 400)
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    sid = row["id"]
    preview = bool(data.get("key")) and _can_edit(row, _s(data.get("key"), 80))
    if not _open(row) and not preview:
        return _err("This worksheet is still being checked.", 423)
    student = _s(data.get("student"), 80)
    if not student and not preview:
        return _err("Please type your name.", 400)
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else {}
    sheet = json.loads(row["data"])
    res, score = mark(sheet, answers, data.get("tries"))
    total = len(sheet["questions"])
    if not preview:
        cls, sec, now = _s(data.get("cls"), 20), _s(data.get("section"), 10), _now()
        db = await _db()
        try:
            await db.execute(
                "INSERT INTO lw_attempts (sheet_id, student, cls, section, score, total, marks, answers, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, student, cls, sec, score, total, json.dumps([r["score"] for r in res]),
                 json.dumps(answers, ensure_ascii=False)[:50_000], now))
            await db.commit()
        finally:
            await db.close()
        asyncio.create_task(_to_sheet(sid, sheet, {"time": now, "student": student, "cls": cls, "section": sec,
                                                     "score": score, "total": total,
                                                     "marks": [r["score"] for r in res]}))
    return {"score": score, "total": total, "results": res, "preview": preview}


@router.post("/api/lw/sheets/{sid}/check")
async def lw_check(sid: str, request: Request):
    """Instant feedback on one question. The answer is shown only once it is right or on the last try."""
    if not _origin_ok(request):
        return _err("Please open the worksheet from the school link.", 403)
    if not _rate_ok(_ip(request), 120):
        return _err("Too many checks in a minute. Please wait a moment.", 429)
    data = await _body(request, 50_000)
    if data is None:
        return _err("Bad request.", 400)
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    sid = row["id"]
    preview = bool(data.get("key")) and _can_edit(row, _s(data.get("key"), 80))
    if not _open(row) and not preview:
        return _err("This worksheet is still being checked.", 423)
    sheet = json.loads(row["data"])
    try:
        n = int(data.get("n"))
    except (TypeError, ValueError):
        n = -1
    if not 0 <= n < len(sheet["questions"]):
        return _err("Bad request.", 400)
    q = sheet["questions"][n]
    f, correct = mark_one(q, data.get("answer"))
    out = {"score": round(f, 2)}
    if f >= 1 or data.get("final"):
        out["correct"] = correct
        if q.get("why"):
            out["why"] = q["why"]
    return out


async def _to_sheet(sid: str, sheet: dict, rec: dict):
    hook = os.getenv("LW_SHEET_HOOK", "")
    if not hook:
        return
    payload = {"secret": os.getenv("LW_SHEET_SECRET", ""), "id": sid,
               "title": sheet.get("title", ""), "grade": sheet.get("grade", ""),
               "subject": sheet.get("subject", ""), "teacher": sheet.get("teacher", ""), "rec": rec}
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            await c.post(hook, json=payload)
    except Exception as e:  # noqa: BLE001
        logger.warning("lw sheet hook failed: %s", e)


def summarise(sheet: dict, rows) -> dict:
    qs = sheet["questions"]
    sums = [0.0] * len(qs)
    attempts = []
    for r in rows:
        m = json.loads(r["marks"])
        for i, v in enumerate(m[:len(qs)]):
            sums[i] += v
        attempts.append({"student": r["student"], "cls": r["cls"], "section": r["section"],
                         "score": r["score"], "total": r["total"], "marks": m, "time": r["created_at"]})
    n = len(attempts)
    per_q = [{"n": i, "q": q["q"][:200], "type": q["type"],
              "pct": round(100 * sums[i] / n) if n else None} for i, q in enumerate(qs)]
    return {"attempts": attempts, "questions": per_q, "count": n,
            "average": round(100 * sum(a["score"] / a["total"] for a in attempts) / n) if n else None}


@router.get("/api/lw/sheets/{sid}/results")
async def lw_results(sid: str, key: str = ""):
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    sid = row["id"]
    if not _can_edit(row, key):
        return _err("This results link is not valid.", 403)
    db = await _db()
    try:
        cur = await db.execute("SELECT * FROM lw_attempts WHERE sheet_id = ? ORDER BY id", (sid,))
        rows = await cur.fetchall()
    finally:
        await db.close()
    out = summarise(json.loads(row["data"]), rows)
    out["sheet"] = {k: v for k, v in json.loads(row["data"]).items() if k != "questions"}
    return out


@router.post("/api/lw/sheets/{sid}/delete")
async def lw_delete(sid: str, request: Request):
    """The teacher (edit key) or the reviewer deletes a worksheet and its students' attempts."""
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return _err("Bad request.", 400)
    row = await _load(sid)
    if row is None:
        return _err("This worksheet was not found. It may already be deleted.", 404)
    sid = row["id"]
    if not _can_edit(row, _s(data.get("key"), 80)):
        return _err("You can't delete this worksheet from here.", 403)
    db = await _db()
    try:
        await db.execute("DELETE FROM lw_attempts WHERE sheet_id = ?", (sid,))
        await db.execute("DELETE FROM lw_sheets WHERE id = ?", (sid,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


# ---------------------------------------------------------------- review

@router.get("/api/lw/review")
async def lw_review_list(key: str = ""):
    rk = review_key()
    if not rk or not key or not secrets.compare_digest(key, rk):
        return _err("This review link is not valid.", 403)
    db = await _db()
    try:
        cur = await db.execute(
            "SELECT s.id, s.data, s.status, s.comment, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM lw_attempts a WHERE a.sheet_id = s.id) AS n FROM lw_sheets s ORDER BY s.updated_at DESC")
        rows = await cur.fetchall()
    finally:
        await db.close()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        out.append({"id": r["id"], "status": r["status"], "comment": r["comment"], "attempts": r["n"],
                    "created_at": r["created_at"], "updated_at": r["updated_at"],
                    "questions": len(d.get("questions", [])), "check": d.get("check"), "auto_at": d.get("auto_at", ""),
                    "link": student_link(r["id"], d.get("slug", "")),
                    **{k: d.get(k, "") for k in ("title", "grade", "subject", "topic", "teacher", "concept", "chapter", "email")}})
    return {"sheets": out}


@router.post("/api/lw/sheets/{sid}/review")
async def lw_review(sid: str, request: Request):
    if not _origin_ok(request):
        return _err("Please use the review page.", 403)
    data = await _body(request, 20_000) or {}
    rk = review_key()
    key = _s(data.get("key"), 80)
    if not rk or not key or not secrets.compare_digest(key, rk):
        return _err("This review link is not valid.", 403)
    status = _s(data.get("status"), 20)
    if status not in STATUSES:
        return _err("Bad status.", 400)
    seen, comment = _s(data.get("updated_at"), 40), _s(data.get("comment"), 2000)
    db = await _db()
    try:
        cur = await db.execute("SELECT updated_at, edit_key, data FROM lw_sheets WHERE id = ?", (sid,))
        row = await cur.fetchone()
        if row is None:
            return _err("This worksheet link is not valid.", 404)
        if seen and seen != row["updated_at"]:
            return _err("The teacher changed this worksheet after you opened the list. Refresh and check it again.", 409)
        sheet = json.loads(row["data"])
        email = clean_email(data.get("email")) or sheet.get("email", "")
        if email != sheet.get("email", "") or sheet.get("auto_at"):
            sheet["email"] = email
            sheet.pop("auto_at", None)
            await db.execute("UPDATE lw_sheets SET data = ? WHERE id = ?", (json.dumps(sheet, ensure_ascii=False), sid))
        await db.execute("UPDATE lw_sheets SET status = ?, comment = ? WHERE id = ?", (status, comment, sid))
        await db.commit()
    finally:
        await db.close()
    if email and status in ("approved", "changes"):
        asyncio.create_task(_send_mail(email, *_teacher_mail(sheet, sid, row["edit_key"], status, comment)))
    return {"ok": True, "status": status, "emailed": email if status in ("approved", "changes") else ""}


# ---------------------------------------------------------------- daily review email

def digest_mail(rows, now: datetime) -> tuple[str, str] | None:
    """Daily email to the reviewer: worksheets waiting, and those approved automatically in the last day."""
    since = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    waiting, auto = [], []
    for r in rows:
        d = json.loads(r["data"])
        title = d.get("title") or d.get("topic") or "Untitled worksheet"
        what = ", ".join(x for x in (d.get("teacher"), d.get("grade"), d.get("subject")) if x)
        line = f"- {title}" + (f" ({what})" if what else "")
        if r["status"] == "submitted":
            chk = d.get("check")
            note = "self-check did not run" if chk is None else (f"{len(chk['flags'])} possible problem(s)" if chk["flags"] else "")
            waiting.append(line + (f": {note}" if note else ""))
        elif r["status"] == "approved" and d.get("auto_at", "") >= since:
            auto.append(line)
    if not waiting and not auto:
        return None
    subject = f"Live Worksheets: {len(waiting)} waiting for review, {len(auto)} approved automatically"
    lines = ["Good afternoon,", ""]
    if waiting:
        lines += [f"Waiting for your review ({len(waiting)}):", *waiting, ""]
    if auto:
        lines += [f"Approved automatically in the last 24 hours ({len(auto)}). Students can already open these;",
                  "glance through them and send back any that need changes:", *auto, ""]
    lines.append(f"Your review page: {review_link()}")
    return subject, "\n".join(lines)


async def send_digest() -> None:
    to = os.getenv("LW_NOTIFY_EMAIL", "alisha.kanwar@ppischool.in")
    if not to or not review_key() or os.getenv("LW_DIGEST", "on").strip().lower() in ("off", "0", "false", "no"):
        return
    db = await _db()
    try:
        cur = await db.execute("SELECT status, data FROM lw_sheets ORDER BY updated_at")
        rows = await cur.fetchall()
    finally:
        await db.close()
    mail = digest_mail(rows, datetime.now(IST))
    if mail:
        await _send_mail(to, *mail)


def send_digest_sync() -> None:
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(send_digest())
    finally:
        loop.close()
