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
    assert sent == [{"sender_name": "Devin", "smtp_user": "alisha.kanwar@ppischool.in", "smtp_password": "app-pw"}]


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
    assert url.endswith("/exec") and body["token"] == "tok" and body["name"] == "Devin"
    assert body["to"] == "alisha.kanwar@ppischool.in" and body["subject"].startswith("New worksheet to review")
