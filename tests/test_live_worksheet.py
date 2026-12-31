import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import live_worksheet as lw

SHEET = {
    "title": "Fractions recap", "grade": "Grade 6", "subject": "Mathematics", "teacher": "Ms. A",
    "questions": [
        {"type": "mcq", "q": "Half of 10?", "options": ["2", "5", "8"], "answer": 1},
        {"type": "tf", "q": "1/2 = 2/4", "answer": "True"},
        {"type": "fill", "q": "LCM of 2 and 3 is ________ and HCF is ___.", "answer": [["6", "six"], "1 / one"]},
        {"type": "match", "q": "Match", "pairs": [["1/2", "0.5"], ["1/4", "0.25"], ["3/4", "0.75"]]},
        {"type": "short", "q": "Capital of India?", "answer": ["New Delhi", "Delhi"]},
        {"type": "mcq", "q": "broken", "options": ["a"], "answer": 0},
    ],
}


def test_clean_sheet_keeps_valid_questions_and_normalises_answers():
    s = lw.clean_sheet(SHEET)
    assert [q["type"] for q in s["questions"]] == ["mcq", "tf", "fill", "match", "short"]
    assert s["questions"][1]["answer"] is True
    assert s["questions"][2]["answer"] == [["6", "six"], ["1", "one"]]


def test_student_view_hides_every_answer():
    s = lw.clean_sheet(SHEET)
    v = lw.student_view(s, "abc")
    text = json.dumps(v)
    assert '"answer"' not in text and '"pairs"' not in text
    assert sorted(v["questions"][3]["right"]) == ["0.25", "0.5", "0.75"]
    assert v["questions"][2]["blanks"] == 2


def test_mark_accepts_variants_and_gives_part_credit():
    s = lw.clean_sheet(SHEET)
    res, score = lw.mark(s, {"0": 1, "1": True, "2": [" Six. ", "2"], "3": ["0.5", "0.75", "0.25"], "4": "new  delhi"})
    assert [r["score"] for r in res] == [1.0, 1.0, 0.5, 0.33, 1.0]
    assert score == 3.83
    assert lw.mark_one({"type": "short", "answer": [".5"]}, "5")[0] == 0
    assert lw.clean_sheet({"questions": [{"type": "short", "q": "Half?", "answer": "1/2"}]})["questions"][0]["answer"] == ["1/2"]
    assert lw.mark_one({"type": "short", "answer": ["?"]}, "")[0] == 0
    assert lw.mark_one({"type": "short", "answer": ["?"]}, "!")[0] == 0
    assert lw.mark_one({"type": "short", "answer": ["?"]}, " ? ")[0] == 1
    assert lw.mark_one({"type": "short", "answer": ["New Delhi"]}, "\u201cNew Delhi.\u201d")[0] == 1
    assert res[2]["correct"] == ["6", "1"]


@pytest.mark.parametrize("given,key,ok", [
    ("EVAPORATION", "evaporation", True), ("evaporaton", "Evaporation", True), ("the Evaporation", "evaporation", True),
    ("by evaporation", "evaporation", True), ("Jupitar", "Jupiter", True), ("leaf", "leaves", True),
    ("water vapour", "Water Vapor", True), ("Mahatma gandhi", "Mahatma Gandhi", True),
    ("not evaporation", "evaporation", False), ("condensation", "evaporation", False), ("went", "want", False),
    ("Indira Gandhi", "Mahatma Gandhi", False), ("gandhi", "Mahatma Gandhi", False), ("1947", "1948", False),
    ("the sun is a star and the moon is not", "sun", False),
    ("South Pole", "North Pole", False), ("can't swim", "can swim", False), ("can swim", "can't swim", False),
    ("liquid to solid", "solid to liquid", False), ("x-y", "x+y", False), ("a - b", "a + b", False),
    ("Water cycle", "water-cycle", True), ("solid to liquid", "Solid to Liquid", True),
    ("evaporation" * 50, "evaporation", False),
])
def test_short_answers_accept_close_matches(given, key, ok):
    assert lw.mark_one({"type": "short", "answer": [key, "other"]}, given)[0] == float(ok)


def test_every_typed_answer_ignores_case():
    s = lw.clean_sheet({"questions": [
        {"type": "fill", "q": "The sun ___ in the east.", "answer": [["rises"]]},
        {"type": "match", "q": "Match", "pairs": [["Dog", "Puppy"], ["Cat", "Kitten"]]},
        {"type": "short", "q": "Red planet?", "answer": ["Mars"]}]})
    _, score = lw.mark(s, {"0": ["RISES"], "1": ["puppy", "KITTEN"], "2": "mARS"})
    assert score == 3
    assert lw.mark_one(s["questions"][0], ["rise"])[0] == 0


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import aiosqlite

    async def get_db():
        db = await aiosqlite.connect(str(tmp_path / "t.db"))
        db.row_factory = aiosqlite.Row
        return db

    monkeypatch.setattr(lw, "get_db", get_db)
    monkeypatch.setattr(lw, "_ready", False)
    monkeypatch.setenv("LW_REVIEW_KEY", "rev-key")
    monkeypatch.delenv("LW_SHEET_HOOK", raising=False)
    monkeypatch.delenv("LW_APPROVAL", raising=False)
    lw._hits.clear()

    async def no_check(sheet):
        return None
    monkeypatch.setattr(lw, "self_check", no_check)
    app = FastAPI()
    app.include_router(lw.router)
    return TestClient(app, headers={"origin": "http://localhost:8080"})


def test_full_flow_review_attempt_results(client):
    r = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()
    sid, key = r["id"], r["key"]
    assert sid == sid.lower()
    assert r["status"] == "submitted"
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 423
    # teacher preview works before approval and is not stored
    p = client.post(f"/api/lw/sheets/{sid}/submit", json={"key": key, "answers": {"0": 1}}).json()
    assert p["preview"] and p["score"] == 1.0
    assert client.post(f"/api/lw/sheets/{sid}/review", json={"key": "wrong", "status": "approved"}).status_code == 403
    assert client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"}).json()["ok"]
    v = client.get(f"/api/lw/sheets/{sid}").json()
    assert "answer" not in json.dumps(v["sheet"]["questions"])
    assert client.post(f"/api/lw/sheets/{sid}/submit", json={"answers": {}}).status_code == 400
    for name, ans in (("Riya", {"0": 1, "1": True}), ("Kabir", {"0": 0, "1": True})):
        client.post(f"/api/lw/sheets/{sid}/submit", json={"student": name, "cls": "6", "section": "A", "answers": ans})
    res = client.get(f"/api/lw/sheets/{sid}/results", params={"key": key}).json()
    assert res["count"] == 2
    assert [q["pct"] for q in res["questions"]][:3] == [50, 100, 0]
    assert client.get(f"/api/lw/sheets/{sid}/results", params={"key": "x"}).status_code == 403
    lst = client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"]
    assert client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved", "updated_at": "old"}).status_code == 409
    assert lst[0]["id"] == sid and lst[0]["attempts"] == 2
    # a teacher edit sends it back for review; a reviewer edit keeps the status
    assert client.post("/api/lw/sheets", json={"id": sid, "key": key, "sheet": SHEET}).json()["status"] == "submitted"
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"})
    assert client.post("/api/lw/sheets", json={"id": sid, "key": "rev-key", "sheet": SHEET}).json()["status"] == "approved"
    assert client.post("/api/lw/sheets", json={"id": sid, "key": "bad", "sheet": SHEET}).status_code == 403


def test_other_origins_are_refused(client):
    assert client.post("/api/lw/sheets", json={"sheet": SHEET}, headers={"origin": "https://evil.example"}).status_code == 403


def test_alts_drop_case_only_repeats():
    assert lw._alts("runs / Runs / RUNS.") == ["runs"]
    assert lw._alts(["6", "six", "Six"]) == ["6", "six"]


def test_self_check_flags_reach_teacher_and_reviewer_not_students(client, monkeypatch):
    seen = {}

    async def fake_check(sheet):
        seen.update(lw._for_check(sheet))
        return {"flags": [{"n": 1, "issue": 'Answer should be "runs".'}], "at": "now"}
    monkeypatch.setattr(lw, "self_check", fake_check)
    r = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()
    assert r["check"]["flags"][0]["n"] == 1
    assert seen["questions"][0]["n"] == 1 and isinstance(seen["questions"][0]["answer"], str)
    assert "img" not in json.dumps(seen)
    lst = client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"]
    assert lst[0]["check"]["flags"][0]["issue"].startswith("Answer")
    assert client.get(f"/api/lw/sheets/{r['id']}", params={"key": r["key"]}).json()["sheet"]["check"]["flags"]
    client.post(f"/api/lw/sheets/{r['id']}/review", json={"key": "rev-key", "status": "approved"})
    assert "check" not in client.get(f"/api/lw/sheets/{r['id']}").json()["sheet"]


def test_reviewer_emailed_on_submit_not_on_reviewer_edit(client, monkeypatch):
    sent = []

    async def fake_send(to, subject, body, **kw):
        sent.append((to, subject, body))
        return True

    import app.services.email_service as es
    monkeypatch.setattr(es, "send_email_async", fake_send)
    monkeypatch.setenv("LW_SMTP_PASSWORD", "app-pw")
    sheet = {**SHEET, "teacher": "Ms. Shikha"}
    r = client.post("/api/lw/sheets", json={"sheet": sheet}).json()
    client.post("/api/lw/sheets", json={"id": r["id"], "key": r["key"], "sheet": sheet})
    client.post("/api/lw/sheets", json={"id": r["id"], "key": "rev-key", "sheet": sheet})
    assert len(sent) == 2
    assert sent[0][0] == "alisha.kanwar@ppischool.in"
    assert sent[0][1].startswith("New worksheet to review") and sent[1][1].startswith("Updated")
    assert "Ms. Shikha" in sent[0][2] and "worksheet-review.html?key=rev-key" in sent[0][2]


def test_reviewer_email_sent_from_alisha_as_devin_never_info(client, monkeypatch):
    sent = []

    async def fake_send(to, subject, body, **kw):
        sent.append(kw)
        return True

    import app.services.email_service as es
    monkeypatch.setattr(es, "send_email_async", fake_send)
    monkeypatch.delenv("LW_SMTP_PASSWORD", raising=False)
    client.post("/api/lw/sheets", json={"sheet": SHEET})
    assert sent == []
    monkeypatch.setenv("LW_SMTP_PASSWORD", "app-pw")
    client.post("/api/lw/sheets", json={"sheet": SHEET})
    assert sent == [{"sender_name": "Alisha Kanwar", "smtp_user": "alisha.kanwar@ppischool.in", "smtp_password": "app-pw"}]


def test_review_mail_subject_is_one_line():
    subject, _ = lw._review_mail({"title": "Verbs\r\nBcc: x@y.z", "questions": [{}]}, again=False)
    assert "\n" not in subject and "\r" not in subject


def test_reviewer_email_goes_through_apps_script_webhook(client, monkeypatch):
    posted, smtp = [], []

    class FakeClient:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json):
            posted.append((url, json))
            return type("R", (), {"status_code": 200, "text": "ok"})()

    async def fake_send(*a, **kw):
        smtp.append(kw)
        return True

    import app.services.email_service as es
    monkeypatch.setattr(es, "send_email_async", fake_send)
    monkeypatch.setattr(lw.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("LW_SMTP_PASSWORD", "app-pw")
    monkeypatch.setenv("LW_MAIL_WEBHOOK", "https://script.google.com/macros/s/x/exec")
    monkeypatch.setenv("LW_MAIL_TOKEN", "tok")
    client.post("/api/lw/sheets", json={"sheet": SHEET})
    assert smtp == []
    url, body = posted[0]
    assert url.endswith("/exec") and body["token"] == "tok" and body["name"] == "Alisha Kanwar"
    assert body["to"] == "alisha.kanwar@ppischool.in" and body["subject"].startswith("New worksheet to review")


NEW = {
    "title": "Matter", "grade": "Grade 5", "subject": "Science", "feedback": "each",
    "questions": [
        {"type": "multi", "q": "Which are solids?", "options": ["ice", "milk", "stone", "air"], "answer": [0, 2],
         "why": "Solids keep their shape."},
        {"type": "order", "q": "Arrange the water cycle.", "items": ["Evaporation", "Condensation", "Precipitation"]},
        {"type": "bank", "q": "Water ___ at 100 degrees and ___ at 0.", "answer": [["boils"], ["freezes"]],
         "extra": ["melts", "boils"]},
        {"type": "sort", "q": "Sort them.", "groups": [{"name": "Solid", "items": ["dice", "spoon"]},
                                                       {"name": "Liquid", "items": ["water"]},
                                                       {"name": "Gas", "items": ["oxygen", "dice"]}]},
        {"type": "label", "q": "Label the moon phases.", "img": "data:image/png;base64,AAAA",
         "labels": [{"x": 10, "y": 20, "answer": "Full moon"}, {"x": 60, "y": 20, "answer": "New moon / new"}]},
        {"type": "cross", "q": "Solve the crossword.", "words": [
            {"word": "Mercury", "clue": "Closest planet to the Sun"}, {"word": "Venus", "clue": "Hottest planet"},
            {"word": "Jupiter", "clue": "Largest planet"}, {"word": "Mars", "clue": "Red planet"},
            {"word": "Earth", "clue": "Our planet"}]},
        {"type": "label", "q": "no picture", "labels": [{"x": 1, "y": 1, "answer": "x"}]},
        {"type": "sort", "q": "one group", "groups": [{"name": "A", "items": ["a", "b"]}]},
    ],
}


def _grid_cells(g):
    cells = {}
    for e in g["entries"]:
        dr, dc = (0, 1) if e["dir"] == "A" else (1, 0)
        for k, ch in enumerate(e["word"]):
            pos = (e["r"] + dr * k, e["c"] + dc * k)
            assert cells.get(pos, ch) == ch
            cells[pos] = ch
    return cells


def test_new_types_clean_hide_and_mark():
    s = lw.clean_sheet(NEW)
    assert [q["type"] for q in s["questions"]] == ["multi", "order", "bank", "sort", "label", "cross"]
    assert s["questions"][2]["extra"] == ["melts"]
    assert s["questions"][3]["groups"][2]["items"] == ["oxygen"]
    cw = s["questions"][5]["grid"]
    assert len(cw["entries"]) == 5 and {e["word"] for e in cw["entries"]} >= {"MERCURY", "JUPITER"}
    cells = _grid_cells(cw)
    assert all(0 <= r < cw["rows"] and 0 <= c < cw["cols"] for r, c in cells)
    assert len(cells) < sum(e["len"] for e in cw["entries"])  # words cross

    v = lw.student_view(s, "abc")
    text = json.dumps(v)
    for secret in ('"answer"', '"word"', '"labels"', '"why"', '"items": ["dice"'):
        assert secret not in text
    assert sorted(v["questions"][1]["items"]) == sorted(NEW["questions"][1]["items"])
    assert v["questions"][1]["items"] != NEW["questions"][1]["items"]
    assert sorted(v["questions"][2]["bank"]) == ["boils", "freezes", "melts"]
    assert v["questions"][3]["groups"] == ["Solid", "Liquid", "Gas"]
    assert v["questions"][4]["spots"] == [{"x": 10.0, "y": 20.0}, {"x": 60.0, "y": 20.0}]

    words = {e["word"]: i for i, e in enumerate(cw["entries"])}
    cross = [""] * 5
    cross[words["MERCURY"]], cross[words["VENUS"]] = "mercury", "Ve nus"
    res, _ = lw.mark(s, {
        "0": [0, 2], "1": ["Evaporation", "Precipitation", "Condensation"], "2": ["boils", "melts"],
        "3": {"dice": "Solid", "spoon": "Liquid", "water": "Liquid", "oxygen": "gas"},
        "4": ["full moon", "new"], "5": cross})
    assert [r["score"] for r in res] == [1.0, 0.33, 0.5, 0.75, 1.0, 0.4]
    assert res[0]["why"] == "Solids keep their shape."
    assert res[3]["correct"]["Gas"] == ["oxygen"]
    assert lw.mark_one(s["questions"][0], [0, 1, 2])[0] == 0.5
    assert lw.mark_one(s["questions"][0], [1, 3])[0] == 0
    res, _ = lw.mark(s, {"0": [0, 2]}, {"0": 2})
    assert res[0]["score"] == 0.5


def test_crossword_places_every_word_even_without_shared_letters():
    g = lw.build_crossword([{"word": "ABC", "clue": "x"}, {"word": "XYZ", "clue": "y"}, {"word": "CAT", "clue": "z"}])
    assert len(g["entries"]) == 3
    _grid_cells(g)
    nums = [(e["num"], e["dir"]) for e in g["entries"]]
    assert len(set(nums)) == 3


def test_instant_check_shows_answer_only_when_right_or_final(client):
    sid = client.post("/api/lw/sheets", json={"sheet": NEW}).json()["id"]
    assert client.post(f"/api/lw/sheets/{sid}/check", json={"n": 0, "answer": [0]}).status_code == 423
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"})
    wrong = client.post(f"/api/lw/sheets/{sid}/check", json={"n": 0, "answer": [1]}).json()
    assert wrong == {"score": 0.0}
    last = client.post(f"/api/lw/sheets/{sid}/check", json={"n": 0, "answer": [1], "final": True}).json()
    assert last["correct"] == [0, 2] and last["why"]
    right = client.post(f"/api/lw/sheets/{sid}/check", json={"n": 1, "answer": NEW["questions"][1]["items"]}).json()
    assert right["score"] == 1.0 and right["correct"]
    sub = client.post(f"/api/lw/sheets/{sid}/submit", json={"student": "A", "answers": {"0": [0, 2]},
                                                              "tries": {"0": 2}}).json()
    assert sub["results"][0]["score"] == 0.5
    got = client.get(f"/api/lw/sheets/{sid}").json()["sheet"]
    assert got["feedback"] == "each"


def test_import_refuses_private_and_non_http_links():
    from app.services import lw_import

    for url in ("http://127.0.0.1:8000/x", "http://169.254.169.254/latest", "http://10.0.0.5/", "file:///etc/passwd", "ftp://example.com/a"):
        with pytest.raises(lw_import.ImportError_):
            lw_import._get(url)


def test_import_reads_pdf_and_picture():
    import base64
    import io

    import pymupdf
    from PIL import Image

    from app.services import lw_import

    doc = pymupdf.open()
    doc.new_page().insert_text((50, 60), "1. The green pigment in leaves is called chlorophyll.\n2. Roots absorb water and minerals from the soil.", fontsize=11)
    pdf = lw_import.read_file("w.pdf", "data:application/pdf;base64," + base64.b64encode(doc.tobytes()).decode())
    assert "chlorophyll" in pdf["text"] and len(pdf["images"]) == 1
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, "PNG")
    pic = lw_import.read_file("w.png", "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode())
    assert pic["images"][0].startswith("data:image/") and "[IMAGE 1]" in pic["text"]
    with pytest.raises(lw_import.ImportError_):
        lw_import.read_file("w.png", "data:image/png;base64,bm90IGFuIGltYWdl")


def test_label_from_liveworksheet_boxes_uses_real_answers():
    spots = {
        1: {"x": 10, "y": 20, "answer": ["new", "*full", "first quarter"], "kind": "choose"},
        2: {"x": 30, "y": 40, "answer": ["drop:1"], "kind": "drop"},
        3: {"x": 50, "y": 60, "answer": ["m", "M"], "kind": "text"},
    }
    q = lw._spots_to_label({"type": "label", "q": "Label it", "fields": [1, {"box": 2, "answer": "SUN"}, "3", 9]}, spots)
    assert [lab["answer"] for lab in q["labels"]] == [["full"], ["SUN"], ["m", "M"]]
    assert lw._spots_to_label({"type": "label", "fields": [9]}, spots) is None


def test_convert_from_link_and_remake(client, monkeypatch):
    from app.services import lw_import

    async def fake_read(url):
        if "wayground" in url:
            raise lw_import.ImportError_("That site needs a login")
        return {"text": "Worksheet: phases of the moon. #1 dropdown", "images": ["data:image/png;base64,AAA"], "vision": [],
                "spots": {1: {"x": 5, "y": 5, "answer": ["*full", "new"], "kind": "choose"}}}

    seen = {}

    async def fake_ask(c, text, meta, images=None, remake=False):
        seen.update(images=images, remake=remake, text=text)
        return {"title": "Moon", "questions": [{"type": "label", "q": "Label", "img": 1, "fields": [1]},
                                               {"type": "essay", "q": "Draw"}], "notes": []}

    monkeypatch.setattr(lw_import, "read_url", fake_read)
    monkeypatch.setattr(lw, "_ask", fake_ask)
    monkeypatch.setattr("app.services.openai_service.get_client", lambda: object())
    r = client.post("/api/lw/convert", json={"url": "https://www.liveworksheets.com/w/1", "text": "answer key: full"})
    d = r.json()
    assert r.status_code == 200 and d["images"] == ["data:image/png;base64,AAA"]
    assert d["questions"] == [{"type": "label", "q": "Label", "img": 1, "labels": [{"x": 5, "y": 5, "answer": ["full"]}], "section": "", "why": ""}]
    assert seen["images"] == ["data:image/png;base64,AAA"] and "answer key: full" in seen["text"] and not seen["remake"]
    client.post("/api/lw/convert", json={"url": "https://www.liveworksheets.com/w/1", "remake": True})
    assert seen["remake"] is True
    r = client.post("/api/lw/convert", json={"url": "https://wayground.com/admin/quiz/1"})
    assert r.status_code == 400 and "login" in r.json()["error"]


def test_approval_switch_off_opens_worksheets_on_save(client, monkeypatch):
    monkeypatch.setenv("LW_APPROVAL", "off")
    r = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()
    assert r["approval"] is False and r["status"] == "submitted"
    sid = r["id"]
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 200
    assert client.get(f"/api/lw/sheets/{sid}", params={"key": r["key"]}).json()["approval"] is False
    assert client.post(f"/api/lw/sheets/{sid}/check", json={"n": 0, "answer": 1}).status_code == 200
    assert client.post(f"/api/lw/sheets/{sid}/submit", json={"student": "Riya", "answers": {"0": 1}}).status_code == 200
    monkeypatch.setenv("LW_APPROVAL", "on")
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 423


@pytest.mark.parametrize("given,ok", [
    ("The actor thanked her fans.", True), ("the actor thanked his fans", True), ("actor", True),
    ("The actress thanked her fans.", False), ("The actor actress thanked her fans", False),
    ("The actor", True), ("The waiter thanked her fans.", False), ("The actor hated her fans.", False),
])
def test_rewritten_sentence_counts_as_the_answer(given, ok):
    q = {"type": "short", "q": "Rewrite the sentence by changing the gender of the underlined noun:\nThe actress thanked her fans.", "answer": ["actor"]}
    assert lw.mark_one(q, given)[0] == float(ok)


def test_rewritten_sentence_small_slips_and_pronouns():
    q = {"type": "short", "q": "Rewrite the sentence by changing the gender of the underlined noun: The king rode his horse.", "answer": ["queen"]}
    assert lw.mark_one(q, "The queen rose his horse")[0] == 1.0
    assert lw.mark_one(q, "The queen rode her horse.")[0] == 1.0
    assert lw.mark_one(q, "The king rode his horse.")[0] == 0.0


def test_teacher_emailed_on_approve_and_send_back(client, monkeypatch):
    sent = []

    async def fake_mail(to, subject, body):
        sent.append((to, subject, body))

    monkeypatch.setattr(lw, "_send_mail", fake_mail)
    monkeypatch.setenv("LW_NOTIFY_REVIEWER", "off")
    sheet = {**SHEET, "teacher": "Ms. Prabhjot", "title": "Nouns", "email": " Prabhjot@PPISchool.in "}
    r = client.post("/api/lw/sheets", json={"sheet": sheet}).json()
    sid = r["id"]
    assert "email" not in client.get(f"/api/lw/sheets/{sid}").json().get("sheet", {})
    out = client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "changes", "comment": "Q2: add the passage"}).json()
    assert out["emailed"] == "prabhjot@ppischool.in"
    to, subject, body = sent[-1]
    assert to == "prabhjot@ppischool.in" and subject.startswith("Changes needed: Nouns")
    assert "Q2: add the passage" in body and f"worksheet-maker.html?id={sid}&key={r['key']}" in body
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"})
    assert sent[-1][1].startswith("Worksheet approved") and f"worksheet.html?id={sid}" in sent[-1][2]
    assert client.get(f"/api/lw/sheets/{sid}").json()["sheet"].get("email") is None


def test_reviewer_can_add_teacher_email_for_old_worksheets(client, monkeypatch):
    sent = []

    async def fake_mail(to, subject, body):
        sent.append(to)

    monkeypatch.setattr(lw, "_send_mail", fake_mail)
    monkeypatch.setenv("LW_NOTIFY_REVIEWER", "off")
    sid = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()["id"]
    assert client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "changes", "comment": "x"}).json()["emailed"] == ""
    assert client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "changes", "comment": "x", "email": "bad"}).json()["emailed"] == ""
    assert sent == []
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "changes", "comment": "x", "email": "t@ppischool.in"})
    assert sent == ["t@ppischool.in"]
    lst = client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"]
    assert lst[0]["email"] == "t@ppischool.in"


def test_reviewer_email_can_be_switched_off_while_teacher_email_stays(client, monkeypatch):
    sent = []

    async def fake_mail(to, subject, body):
        sent.append(to)

    monkeypatch.setattr(lw, "_send_mail", fake_mail)
    monkeypatch.setenv("LW_NOTIFY_REVIEWER", "off")
    sid = client.post("/api/lw/sheets", json={"sheet": {**SHEET, "email": "t@ppischool.in"}}).json()["id"]
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"})
    assert sent == ["t@ppischool.in"]


def _with_check(monkeypatch, flags):
    async def fake_check(sheet):
        return None if flags is None else {"flags": flags, "at": "now"}
    monkeypatch.setattr(lw, "self_check", fake_check)


def test_auto_approve_only_clean_checked_worksheets(client, monkeypatch):
    sent = []

    async def fake_mail(to, subject, body):
        sent.append((to, subject, body))

    monkeypatch.setattr(lw, "_send_mail", fake_mail)
    monkeypatch.setenv("LW_NOTIFY_REVIEWER", "off")
    sheet = {**SHEET, "title": "Nouns", "email": "t@ppischool.in"}
    _with_check(monkeypatch, [])
    r = client.post("/api/lw/sheets", json={"sheet": sheet}).json()
    assert r["status"] == "submitted" and r["auto"] is False  # switch is off by default
    monkeypatch.setenv("LW_AUTO_APPROVE", "on")
    r = client.post("/api/lw/sheets", json={"sheet": sheet}).json()
    sid, key = r["id"], r["key"]
    assert r["status"] == "approved" and r["auto"] is True
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 200
    assert sent[-1][0] == "t@ppischool.in" and "passed the automatic check" in sent[-1][2]
    lst = client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"]
    assert next(s for s in lst if s["id"] == sid)["auto_at"]
    # flagged or unchecked edits close it and wait for the reviewer
    _with_check(monkeypatch, [{"n": 1, "issue": "Answer is wrong."}])
    assert client.post("/api/lw/sheets", json={"id": sid, "key": key, "sheet": sheet}).json()["status"] == "submitted"
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 423
    _with_check(monkeypatch, None)
    assert client.post("/api/lw/sheets", json={"id": sid, "key": key, "sheet": sheet}).json()["status"] == "submitted"
    _with_check(monkeypatch, [])
    assert client.post("/api/lw/sheets", json={"id": sid, "key": key, "sheet": sheet}).json()["status"] == "approved"
    # reviewer can still send an auto-approved worksheet back; the auto mark goes
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "changes", "comment": "Q1"})
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 423
    lst = client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"]
    assert next(s for s in lst if s["id"] == sid)["auto_at"] == ""
    monkeypatch.setenv("LW_APPROVAL", "off")
    assert client.post("/api/lw/sheets", json={"sheet": sheet}).json()["auto"] is False


def test_daily_digest_lists_waiting_and_auto_approved():
    from datetime import datetime
    now = datetime(2027, 1, 5, 15, 0, tzinfo=lw.IST)
    rows = [
        {"status": "submitted", "data": json.dumps({"title": "Nouns", "teacher": "Ms. P", "grade": "Grade 4", "check": {"flags": [{"n": 2, "issue": "x"}]}})},
        {"status": "submitted", "data": json.dumps({"title": "Verbs", "check": None})},
        {"status": "approved", "data": json.dumps({"title": "Plants", "auto_at": "2027-01-05 09:00"})},
        {"status": "approved", "data": json.dumps({"title": "Old", "auto_at": "2027-01-01 09:00"})},
        {"status": "approved", "data": json.dumps({"title": "Manual"})},
        {"status": "changes", "data": json.dumps({"title": "Back"})},
    ]
    subject, body = lw.digest_mail(rows, now)
    assert subject == "Live Worksheets: 2 waiting for review, 1 approved automatically"
    assert "Nouns (Ms. P, Grade 4): 1 possible problem(s)" in body and "Verbs: self-check did not run" in body
    assert "Plants" in body and "Old" not in body and "Manual" not in body and "Back" not in body
    assert "worksheet-review.html?key=" in body
    assert lw.digest_mail(rows[3:], now) is None


def test_teacher_deletes_worksheet_and_attempts(client):
    r = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()
    sid, key = r["id"], r["key"]
    client.post(f"/api/lw/sheets/{sid}/review", json={"key": "rev-key", "status": "approved"})
    client.post(f"/api/lw/sheets/{sid}/submit", json={"student": "Riya", "cls": "6", "section": "A", "answers": {"0": 1}})
    assert client.post(f"/api/lw/sheets/{sid}/delete", json={"key": "wrong"}).status_code == 403
    assert client.post(f"/api/lw/sheets/{sid}/delete", json={"key": key}).json()["ok"]
    assert client.get(f"/api/lw/sheets/{sid}").status_code == 404
    assert client.post(f"/api/lw/sheets/{sid}/delete", json={"key": key}).status_code == 404
    assert client.get("/api/lw/review", params={"key": "rev-key"}).json()["sheets"] == []
    sid2 = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()["id"]
    assert client.post(f"/api/lw/sheets/{sid2}/delete", json={"key": "rev-key"}).json()["ok"]


class _FakeAI:
    def __init__(self, found, verdicts):
        self.found, self.verdicts, self.searched = found, verdicts, []
        self.responses = type("Rs", (), {"create": self._search})()
        self.chat = type("Ch", (), {"completions": type("Co", (), {"create": self._judge})()})()

    async def _search(self, **kw):
        q = kw["input"].split(" (today")[0]
        self.searched.append(q)
        if isinstance(self.found[q], Exception):
            raise self.found[q]
        return type("R", (), {"output_text": self.found[q]})()

    async def _judge(self, **kw):
        note = json.loads(kw["messages"][1]["content"])["note"]
        msg = type("M", (), {"content": self.verdicts[note]})()
        return type("R", (), {"choices": [type("Ch", (), {"message": msg})()]})()


def test_verify_flags_web_checks_only_factual_flags():
    sheet = {"grade": "Grade 7", "subject": "GK", "questions": [
        {"type": "short", "q": "Who won the FIFA World Cup 2026?", "answer": ["Spain"]},
        {"type": "short", "q": "Capital of Australia?", "answer": ["Sydney"]},
        {"type": "short", "q": "Wht is ECI?", "answer": ["Election Commission of India"]},
        {"type": "short", "q": "Who is the Foreign Secretary?", "answer": ["Pavan Kapoor"]}]}
    flags = [{"n": 1, "issue": "not played yet", "search": "world cup 2026 winner"},
             {"n": 2, "issue": "should be Canberra", "search": "capital of australia"},
             {"n": 3, "issue": "spelling Wht", "search": ""},
             {"n": 4, "issue": "it is Misri", "search": "foreign secretary india"}]
    ai = _FakeAI({"world cup 2026 winner": "Spain won", "capital of australia": "Canberra",
                  "foreign secretary india": RuntimeError("down")},
                 {"not played yet": '{"keep": false}',
                  "should be Canberra": '{"keep": true, "issue": "Change the answer to: Canberra."}'})
    out = asyncio.run(lw._verify_flags(ai, sheet, flags))
    assert [(f["n"], f["issue"]) for f in out] == [
        (2, "Change the answer to: Canberra."), (3, "spelling Wht"), (4, "it is Misri")]
    assert "" not in ai.searched


def test_short_names_open_the_worksheet_and_stay_unique(client, monkeypatch):
    monkeypatch.setenv("LW_APPROVAL", "off")
    monkeypatch.setenv("LW_SHORT_BASE", "https://ws.ppi.school")
    gk = {**SHEET, "subject": "General Knowledge", "grade": "Grade 7", "topic": "Current Affairs!"}
    a = client.post("/api/lw/sheets", json={"sheet": gk}).json()
    b = client.post("/api/lw/sheets", json={"sheet": gk}).json()
    assert (a["slug"], b["slug"]) == ("gk7-current-affairs", "gk7-current-affairs-2")
    assert lw.auto_slug({"subject": "Science (Physics)", "grade": "Grade 8", "topic": "Force and Pressure"}) == "physics8-force-and-pressure"
    assert a["link"] == "https://ws.ppi.school/gk7-current-affairs"
    assert a["edit"].startswith("https://ws.ppi.school/make?id=")
    v = client.get("/api/lw/sheets/gk7-current-affairs").json()
    assert v["id"] == a["id"]
    r = client.post("/api/lw/sheets/gk7-current-affairs/submit", json={"student": "Riya", "answers": {"0": 1}})
    assert r.status_code == 200
    assert client.get(f"/api/lw/sheets/{a['id']}/results", params={"key": a["key"]}).json()["count"] == 1
    # teacher renames; a taken or reserved name gets a number / fallback
    c = client.post("/api/lw/sheets", json={"id": a["id"], "key": a["key"], "sheet": {**gk, "slug": "GK Quiz"}}).json()
    assert c["slug"] == "gk-quiz"
    d = client.post("/api/lw/sheets", json={"id": b["id"], "key": b["key"], "sheet": {**gk, "slug": "gk-quiz"}}).json()
    assert d["slug"] == "gk-quiz-2"
    e = client.post("/api/lw/sheets", json={"sheet": {**gk, "slug": "review"}}).json()
    assert e["slug"] == "worksheet"
    # saving again without a name keeps it
    assert client.post("/api/lw/sheets", json={"id": a["id"], "key": a["key"], "sheet": gk}).json()["slug"] == "gk-quiz"


def test_links_fall_back_to_github_pages_without_short_base(client, monkeypatch):
    monkeypatch.delenv("LW_SHORT_BASE", raising=False)
    a = client.post("/api/lw/sheets", json={"sheet": SHEET}).json()
    assert a["link"] == f"{lw.PAGES}worksheet.html?id={a['id']}"


def test_short_host_serves_pages(monkeypatch):
    from app.routes import lw_short
    got = []

    async def fake(path):
        got.append(path)
        return 200, b"<html>" + path.encode(), "text/html; charset=utf-8"
    monkeypatch.setattr(lw_short, "fetch_page", fake)
    app = FastAPI()
    app.add_middleware(lw_short.ShortHostMiddleware)

    @app.get("/api/ping")
    async def ping():
        return {"ok": True}
    c = TestClient(app)
    h = {"host": "ws.ppi.school"}
    assert c.get("/", headers=h).text == "<html>worksheet-maker.html"
    assert c.get("/make?id=x&key=y", headers=h).text == "<html>worksheet-maker.html"
    assert c.get("/review?key=k", headers=h).text == "<html>worksheet-review.html"
    assert c.get("/gk7-current-affairs", headers=h).text == "<html>worksheet.html"
    assert c.get("/ppis-logo.png", headers=h).text == "<html>ppis-logo.png"
    assert c.get("/vendor/jszip.min.js", headers=h).text == "<html>vendor/jszip.min.js"
    assert c.get("/a/../b.html", headers=h).status_code in (404, 200) and "../" not in "".join(got)
    assert c.get("/api/ping", headers=h).json() == {"ok": True}
    assert c.get("/gk7", headers={"host": "ppis-whatsapp-bot.fly.dev"}).status_code == 404
    assert c.get("/gk7", headers={"host": "ppis-whatsapp-bot.fly.dev", "x-lw-host": "ppis-ws.fly.dev"}).text == "<html>worksheet.html"


ALL_TYPES = {"title": "All types", "grade": "Grade 4", "subject": "Science", "teacher": "T", "email": "t@ppischool.in",
             "questions": [
                 {"type": "mcq", "q": "Red planet?", "options": ["Mars", "Venus"], "answer": 0, "why": "Iron oxide."},
                 {"type": "tf", "q": "The Sun is a star.", "answer": True},
                 {"type": "fill", "q": "Earth goes round the ___.", "answer": [["Sun"]]},
                 {"type": "short", "q": "Closest planet?", "answer": "Mercury"},
                 {"type": "match", "q": "Match.", "pairs": [["Earth", "Life"], ["Mars", "Red"]]},
                 {"type": "multi", "q": "Gas giants?", "options": ["Jupiter", "Mars", "Saturn"], "answer": [0, 2]},
                 {"type": "order", "q": "Order from the Sun.", "items": ["Mercury", "Venus", "Earth"]},
                 {"type": "bank", "q": "The ___ is a star.", "answer": [["Sun"]], "extra": ["Moon"]},
                 {"type": "sort", "q": "Sort.", "groups": [{"name": "Planet", "items": ["Mars"]}, {"name": "Star", "items": ["Sun"]}]},
                 {"type": "cross", "q": "Solve.", "words": [{"word": "EARTH", "clue": "Home"}, {"word": "SUN", "clue": "Star"}]},
                 {"type": "mcq", "q": "राम ने क्या पढ़ा?", "options": ["किताब", "अख़बार"], "answer": 0},
             ]}


def test_download_word_and_pdf_with_answer_key(client):
    import io

    import pymupdf
    from docx import Document

    r = client.post("/api/lw/sheets", json={"sheet": ALL_TYPES}).json()
    sid, key = r["id"], r["key"]
    assert client.get(f"/api/lw/sheets/{sid}/download", params={"key": "bad"}).status_code == 403
    w = client.get(f"/api/lw/sheets/{sid}/download", params={"key": key, "fmt": "docx"})
    assert w.status_code == 200 and "attachment" in w.headers["content-disposition"]
    text = "\n".join(p.text for p in Document(io.BytesIO(w.content)).paragraphs)
    assert "Q11." in text and "All types – Answer Key" in text and "(a) Mars" in text and "Iron oxide." in text
    p = client.get(f"/api/lw/sheets/{sid}/download", params={"key": "rev-key", "fmt": "pdf"})
    assert p.status_code == 200 and p.headers["content-type"] == "application/pdf"
    pdf = "".join(pg.get_text() for pg in pymupdf.open(stream=p.content, filetype="pdf")).replace("\xa0", " ")
    assert "All types – Answer Key" in pdf and "1 Across: SUN" in pdf and "(a) Mars" in pdf
