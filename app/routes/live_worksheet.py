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
from fastapi.responses import JSONResponse

from app.database import get_db

logger = logging.getLogger("live_worksheet")
router = APIRouter()

ALLOWED_ORIGIN = "https://alishakanwar-crypto.github.io"
LOCAL_ORIGIN = re.compile(r"^http://(?:localhost|127\.0\.0\.1)(?::\d+)?$")
MAX_SHEET = 4_000_000
MAX_TEXT = 60_000
MAX_Q = 60
TYPES = ("mcq", "tf", "fill", "match", "short")
STATUSES = ("submitted", "approved", "changes")
IST = timezone(timedelta(hours=5, minutes=30))
CONVERT_MODELS = ("gpt-4.1", "gpt-4o")
_hits: dict[str, deque] = defaultdict(deque)
_ai_day: deque = deque()
_ready = False

SYSTEM = """You turn a teacher's school worksheet into an interactive online worksheet for
P.P. International School (CBSE, India). You receive the worksheet text (it may include an
answer key, "[IMAGE n]" markers where pictures sit, and tables written as "a | b | c" rows).

Return ONLY JSON: {"title": "...", "questions": [...], "notes": ["short notes for the teacher"]}.
Each question is one of:
- {"type":"mcq","q":"question","options":["..","..",".."],"answer":0}   answer = index of the correct option
- {"type":"tf","q":"statement","answer":true}
- {"type":"fill","q":"sentence with ___ for each blank","answer":[["word","accepted variant"], ["second blank"]]}
- {"type":"match","q":"instruction","pairs":[["left","right"], ...]}   3 to 8 pairs, each left matched to its right
- {"type":"short","q":"question needing a one-word or short answer","answer":["answer","accepted variant"]}
Optional on any question: "img": n (the [IMAGE n] the question uses), "section": "heading it falls under",
"ai": true when YOU worked out the answer because the teacher gave no answer key for it.

Rules:
- Keep every question, option and word exactly as the teacher wrote it; fix nothing, add nothing,
  skip nothing that can be answered online. Keep the teacher's order.
- "Tick the correct option"/(a)(b)(c)(d) questions are mcq; options without the (a) labels.
- A blank followed by choices in brackets, e.g. "Rita ___ a mile every day. (run/runs)", is mcq:
  "q" is the sentence with its ___ but without the brackets; "options" are the bracket choices
  in the teacher's order.
- Other blanks, gaps and "____" lines become fill. One "___" per blank in "q".
- True/False, Yes/No become tf. "Match the following" columns become one match question.
- One-word/very short answers become short. Long answers (explain, describe, write a paragraph,
  draw) cannot be auto-marked: leave them out and list them in "notes".
- Use the teacher's answer key when given. If none, answer correctly yourself and set "ai": true.
- For fill/short, add obvious accepted variants (numbers as digits and words, "Mt."/"Mount").
  Never add variants that differ only in capitals or punctuation: marking already ignores them.
- Never put the answer in the question text. Leave out names/roll/date lines and instructions
  to the student that are not questions."""


CHECK_SYSTEM = """You proof-check a teacher's interactive school worksheet for P.P. International School
(CBSE, India) before it reaches students. You receive the worksheet as JSON; each question has
"n" (its number), "type", "q", and its options/answer/pairs.

Flag only real problems a student would hit:
- the marked answer is wrong, or another option/answer is also correct;
- an MCQ whose correct option is missing, or two options that are the same;
- a fill/short answer that would mark a correct student answer wrong (missing a common variant);
- match pairs that are wrongly paired or could pair more than one way;
- spelling, grammar or punctuation mistakes in the question, options or answers;
- a question that is unclear, gives away its answer, or is above/below the stated grade.
Do not flag style preferences or things that are fine. Each issue: one short sentence in plain
English that says what is wrong and the fix, e.g. 'Answer should be "runs", not "run".'

Return ONLY JSON: {"flags": [{"n": 3, "issue": "..."}]}. Use [] when nothing is wrong."""


def _origin_ok(request: Request) -> bool:
    o = request.headers.get("origin", "")
    return o == ALLOWED_ORIGIN or bool(LOCAL_ORIGIN.match(o))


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


def clean_sheet(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("bad sheet")
    meta = {k: _s(raw.get(k), 300) for k in ("title", "grade", "subject", "topic", "teacher", "concept", "chapter", "instructions")}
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
        qs.append(c)
    if not qs:
        raise ValueError("no questions")
    meta["questions"] = qs
    return meta


def student_view(sheet: dict, sid: str) -> dict:
    out = {k: v for k, v in sheet.items() if k not in ("questions", "check")}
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
        qs.append(v)
    out["questions"] = qs
    return out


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
        return float(bool(norm(a)) and norm(a) in {norm(x) for x in q["answer"]}), q["answer"][0]
    return 0.0, None


def mark(sheet: dict, answers: dict) -> tuple[list[dict], float]:
    res, total = [], 0.0
    for i, q in enumerate(sheet["questions"]):
        f, correct = mark_one(q, answers.get(str(i)))
        f = round(f, 2)
        total += f
        res.append({"n": i, "score": f, "correct": correct})
    return res, round(total, 2)


async def _load(sid: str):
    db = await _db()
    try:
        cur = await db.execute("SELECT * FROM lw_sheets WHERE id = ?", (sid,))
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

async def _ask(client, text: str, meta: dict) -> dict:
    last = None
    user = json.dumps({"worksheet": meta, "text": text}, ensure_ascii=False)
    for model in CONVERT_MODELS:
        try:
            resp = await client.chat.completions.create(
                model=model, temperature=0, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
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
    data = await _body(request, 300_000)
    if data is None:
        return _err("The worksheet is too long. Please split it into two.", 413)
    text = _s(data.get("text"), MAX_TEXT)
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
        out = await _ask(client, text, meta)
    except RuntimeError:
        return _err("ChatGPT could not be reached. Please try again.", 502)
    qs = []
    for q in (out.get("questions") or [])[:MAX_Q]:
        if not isinstance(q, dict) or q.get("type") not in TYPES:
            continue
        if q["type"] == "fill" and isinstance(q.get("answer"), list):
            q["answer"] = [a if isinstance(a, list) else _alts(a) for a in q["answer"]]
        qs.append(q)
    return {
        "title": _s(out.get("title"), 200),
        "questions": qs,
        "notes": [_s(n, 300) for n in (out.get("notes") or []) if _s(n)][:20],
    }


def _for_check(sheet: dict) -> dict:
    meta = {k: sheet.get(k, "") for k in ("title", "grade", "subject", "topic", "instructions")}
    qs = []
    for i, q in enumerate(sheet["questions"], 1):
        v = {k: q[k] for k in ("type", "q", "options", "answer", "pairs") if k in q}
        if q.get("type") == "mcq":
            v["answer"] = q["options"][q["answer"]]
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
                messages=[{"role": "system", "content": CHECK_SYSTEM}, {"role": "user", "content": user}],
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
            flags.append({"n": n, "issue": issue})
    return {"flags": flags[:60], "at": _now()}


# ---------------------------------------------------------------- reviewer email

PAGES = "https://alishakanwar-crypto.github.io/ppis-question-papers/"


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
    lines += ["", f"Open your review page to try it and approve it: {PAGES}worksheet-review.html?key={review_key()}"]
    return " ".join(subject.split())[:200], "\n".join(lines)


async def _notify_reviewer(sheet: dict, again: bool) -> None:
    to = os.getenv("LW_NOTIFY_EMAIL", "alisha.kanwar@ppischool.in")
    hook, token = os.getenv("LW_MAIL_WEBHOOK", ""), os.getenv("LW_MAIL_TOKEN", "")
    if to and hook and token and review_key():
        try:
            subject, body = _review_mail(sheet, again)
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
                r = await c.post(hook, json={"token": token, "to": to, "subject": subject,
                                             "body": body, "name": "Devin"})
            if r.text.strip() != "ok":
                logger.warning("lw review email webhook failed: %s %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            logger.warning("lw review email webhook failed: %s", e)
        return
    user = os.getenv("LW_SMTP_USER", "alisha.kanwar@ppischool.in")
    password = os.getenv("LW_SMTP_PASSWORD", "")
    if not to or not user or not password or not review_key():
        return
    try:
        from app.services.email_service import send_email_async
        subject, body = _review_mail(sheet, again)
        await send_email_async(to, subject, body, sender_name="Devin",
                               smtp_user=user, smtp_password=password)
    except Exception as e:  # noqa: BLE001
        logger.warning("lw review email failed: %s", e)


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
    if sid:
        row = await _load(sid)
        if row is None or not _can_edit(row, key):
            return _err("You can't edit this worksheet from here.", 403)
    sheet["check"] = await self_check(sheet)
    now, reviewer = _now(), False
    db = await _db()
    try:
        if sid:
            cur = await db.execute("SELECT * FROM lw_sheets WHERE id = ?", (sid,))
            row = await cur.fetchone()
            if row is None or not _can_edit(row, key):
                return _err("You can't edit this worksheet from here.", 403)
            reviewer = bool(review_key()) and secrets.compare_digest(key, review_key())
            status = row["status"] if reviewer else "submitted"
            await db.execute("UPDATE lw_sheets SET data = ?, status = ?, updated_at = ? WHERE id = ?",
                             (json.dumps(sheet, ensure_ascii=False), status, now, sid))
            key = row["edit_key"] if not reviewer else key
        else:
            sid, key, status = new_id(), secrets.token_urlsafe(18), "submitted"
            await db.execute(
                "INSERT INTO lw_sheets (id, edit_key, data, status, comment, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (sid, key, json.dumps(sheet, ensure_ascii=False), status, "", now, now))
        await db.commit()
    finally:
        await db.close()
    if not reviewer:
        asyncio.create_task(_notify_reviewer(sheet, again=bool(data.get("id"))))
    return {"id": sid, "key": key, "status": status, "questions": len(sheet["questions"]),
            "check": sheet["check"]}


@router.get("/api/lw/sheets/{sid}")
async def lw_get(sid: str, key: str = ""):
    row = await _load(sid)
    if row is None:
        return _err("This worksheet link is not valid.", 404)
    sheet = json.loads(row["data"])
    if key:
        if not _can_edit(row, key):
            return _err("This edit link is not valid.", 403)
        return {"id": sid, "sheet": sheet, "status": row["status"], "comment": row["comment"],
                "updated_at": row["updated_at"]}
    if row["status"] != "approved":
        return _err("This worksheet is still being checked. Please ask your teacher.", 423)
    return {"id": sid, "sheet": student_view(sheet, sid)}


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
    preview = bool(data.get("key")) and _can_edit(row, _s(data.get("key"), 80))
    if row["status"] != "approved" and not preview:
        return _err("This worksheet is still being checked.", 423)
    student = _s(data.get("student"), 80)
    if not student and not preview:
        return _err("Please type your name.", 400)
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else {}
    sheet = json.loads(row["data"])
    res, score = mark(sheet, answers)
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
                    "questions": len(d.get("questions", [])), "check": d.get("check"),
                    **{k: d.get(k, "") for k in ("title", "grade", "subject", "topic", "teacher", "concept", "chapter")}})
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
    seen = _s(data.get("updated_at"), 40)
    db = await _db()
    try:
        cur = await db.execute("SELECT updated_at FROM lw_sheets WHERE id = ?", (sid,))
        row = await cur.fetchone()
        if row is not None and seen and seen != row["updated_at"]:
            return _err("The teacher changed this worksheet after you opened the list. Refresh and check it again.", 409)
        cur = await db.execute("UPDATE lw_sheets SET status = ?, comment = ? WHERE id = ?",
                               (status, _s(data.get("comment"), 2000), sid))
        await db.commit()
        if cur.rowcount == 0:
            return _err("This worksheet link is not valid.", 404)
    finally:
        await db.close()
    return {"ok": True, "status": status}
