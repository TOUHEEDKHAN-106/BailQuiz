"""Phase 7 interactive grading & scoring tests: exact, paraphrase, reversed outcome, skip, lock, and timeout."""

from __future__ import annotations

import json
from types import SimpleNamespace

import groq
import httpx
from fastapi.testclient import TestClient

import src.server as server_mod
from src.config import BASE_DIR, AppConfig
from src.grader import grade_student_answer


def _grade_cfg() -> AppConfig:
    return AppConfig(
        groq_api_key="test-key",
        mock_llm=False,
        groq_model="openai/gpt-oss-20b",
        groq_temperature=0.2,
        groq_max_completion_tokens=500,
        groq_reasoning_effort="low",
        groq_max_retries=1,
    )


def test_combined_2_of_3_score_exact_paraphrase_and_reversed_outcome() -> None:
    """Exact match (1) + valid paraphrase (1) + reversed outcome (0) = 2/3."""
    def mock_create(**kwargs):
        user_data = json.loads(kwargs["messages"][1]["content"])
        student = user_data["student_answer"].lower()
        if "dismissed" in student:
            resp = {"is_correct": True, "feedback": "Correct — dismissing the request means bail was not cancelled."}
        elif "cancelled bail" in student:
            resp = {"is_correct": False, "feedback": "Incorrect — the court refused to cancel bail, it did not cancel bail."}
        else:
            resp = {"is_correct": False, "feedback": "Incorrect — reason missing."}
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(resp)), finish_reason="stop")]
        )

    mock_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=mock_create)))

    # Q1: Exact normalized match -> 1 pt, 0 Groq calls
    r1 = grade_student_answer(
        question="Under which provision did the complainant apply?",
        reference_answer="Section 439(2) Cr.P.C.",
        cited_passage="The complainant applied under Section 439(2) Cr.P.C. to cancel bail.",
        student_answer="section 439 2 cr p c",
        config=_grade_cfg(),
        groq_client=mock_client,
    )
    assert r1["status"] == "ok" and r1["score"] == 1 and r1["groq_calls"] == 0

    # Q2: Valid paraphrase -> 1 pt
    r2 = grade_student_answer(
        question="What did the court decide about the cancellation request?",
        reference_answer="The court refused to cancel bail.",
        cited_passage="The application to cancel bail is dismissed.",
        student_answer="The cancellation request was dismissed",
        config=_grade_cfg(),
        groq_client=mock_client,
    )
    assert r2["status"] == "ok" and r2["score"] == 1 and r2["groq_calls"] == 1

    # Q3: Reversed outcome -> 0 pts
    r3 = grade_student_answer(
        question="What did the court decide about the cancellation request?",
        reference_answer="The court refused to cancel bail.",
        cited_passage="The application to cancel bail is dismissed.",
        student_answer="The court cancelled bail",
        config=_grade_cfg(),
        groq_client=mock_client,
    )
    assert r3["status"] == "ok" and r3["score"] == 0 and r3["groq_calls"] == 1

    total = r1["score"] + r2["score"] + r3["score"]
    assert total == 2


def test_blank_input_and_grading_timeout_preserve_score(monkeypatch) -> None:
    """Blank input is rejected; timeout returns service_unavailable with score=None."""
    monkeypatch.setattr("src.grader.time.sleep", lambda *_: None)

    blank = grade_student_answer(
        question="Q?",
        reference_answer="Ref.",
        cited_passage="Passage.",
        student_answer="   \n  ",
        config=_grade_cfg(),
    )
    assert blank["status"] == "invalid_input"
    assert blank["score"] is None
    assert blank["groq_calls"] == 0

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")

    def raise_timeout(**_kwargs):
        raise groq.APITimeoutError(request=req)

    timeout_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=raise_timeout)))
    to_res = grade_student_answer(
        question="Why did the court refuse?",
        reference_answer="No misuse of liberty was shown.",
        cited_passage="No misuse of liberty was shown.",
        student_answer="Because no misuse was shown.",
        config=_grade_cfg(),
        groq_client=timeout_client,
    )
    assert to_res["status"] == "service_unavailable"
    assert to_res["error_code"] == "timeout"
    assert to_res["score"] is None


def test_api_grade_endpoint_and_ui_scoring_controls() -> None:
    """Verify POST /api/grade exact match and UI/index.html answer, skip, lock, and score elements."""
    client = TestClient(server_mod.app)
    resp = client.post(
        "/api/grade",
        json={
            "question": "Under which section was bail sought?",
            "reference_answer": "Section 438 Cr.P.C.",
            "cited_passage": "Application filed under Section 438 Cr.P.C.",
            "student_answer": "Section 438 CrPC",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["is_correct"] is True
    assert data["score"] == 1

    html = (BASE_DIR / "UI" / "index.html").read_text(encoding="utf-8")
    for required_text in (
        "Your answer",
        "Check my answer",
        "Skip question (0 points)",
        "0 of 3 answered",
        "Your score: 0/3",
        "Reference answer: Hidden (question skipped)",
        "st.status !== 'unanswered' || st.grading",
    ):
        assert required_text in html


def test_session_gating_keeps_answer_and_evidence_hidden_on_blank_and_timeout(monkeypatch) -> None:
    """Blank or failed grading on a session never leaks reference_answer or evidence."""
    monkeypatch.setattr("src.grader.time.sleep", lambda *_: None)
    sid = server_mod._store_quiz_session(
        [
            {
                "question_number": 1,
                "question": "What did the court decide?",
                "answer": "The court dismissed the cancellation request.",
                "passage_id": "9501_c0001",
                "page_or_para": "Para 3",
                "excerpt": "The application to cancel bail is dismissed.",
            }
        ]
    )
    client = TestClient(server_mod.app)

    blank = client.post(
        "/api/grade",
        json={"quiz_session_id": sid, "question_number": 1, "student_answer": "   "},
    ).json()
    assert blank["status"] == "invalid_input"
    assert "reference_answer" not in blank
    assert "excerpt" not in blank

    # Simulate timeout on non-exact answer -> answer & evidence stay hidden
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")

    class TimeoutGroq:
        def __init__(self, **_kwargs) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **_kw: (_ for _ in ()).throw(groq.APITimeoutError(request=req))
                )
            )

    monkeypatch.setenv("GROQ_API_KEY", "dummy-key")
    monkeypatch.setattr("src.grader.groq.Groq", TimeoutGroq)

    err = client.post(
        "/api/grade",
        json={
            "quiz_session_id": sid,
            "question_number": 1,
            "student_answer": "The court refused cancellation.",
        },
    ).json()
    assert err["status"] == "service_unavailable"
    assert err["score"] is None
    assert "reference_answer" not in err
    assert "excerpt" not in err
