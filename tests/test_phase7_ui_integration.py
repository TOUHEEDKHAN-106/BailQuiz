"""Phase 7 integration tests: FastAPI server endpoints and UI/index.html backend wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import src.server as server_mod
from tests.test_phase4_retrieval import _build_fixture_db, _sample_multi_case_chunks


def test_ui_homepage_and_health_endpoint() -> None:
    """GET / serves intact UI/index.html and GET /health returns 200 OK."""
    client = TestClient(server_mod.app)

    home = client.get("/")
    assert home.status_code == 200
    html = home.text
    # Updated Emerald / Jade / Brass Lady Justice identity and backend hooks preserved
    assert "#091512" in html
    assert "#10453B" in html
    assert "#39D6A0" in html
    assert "#C69B63" in html
    assert "#19151D" not in html
    assert "#502C40" not in html
    assert "fetch('/api/quiz'" in html
    assert "fetch('/api/grade'" in html
    assert "Check my answer" in html
    assert "Skip question (0 points)" in html
    assert "View evidence" in html
    assert "Change topic" in html
    assert 'id="evidence-reader-panel"' in html
    assert "IndianBailJudgments-1200 by Sneha Deshmukh (CC BY 4.0)" in html

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["service"] == "bailquiz"


def test_api_quiz_end_to_end_ok_and_non_quiz_states(tmp_path: Path, monkeypatch) -> None:
    """POST /api/quiz runs the Phase 4-6 pipeline and returns grounded Q&As or safe states."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    monkeypatch.setenv("BAILQUIZ_CHROMA_DIR", str(chroma_dir))

    # Mock Groq Chat Completions inside src.generator for deterministic end-to-end server test
    def fake_create(**_kwargs):
        payload = {
            "status": "ok",
            "explanation": [
                {
                    "sentence": "The complainant applied under Section 439(2) Cr.P.C. to cancel bail.",
                    "passage_id": "9202_c0000",
                },
                {
                    "sentence": "The Court refused the cancellation request and dismissed the application.",
                    "passage_id": "9202_c0003",
                },
            ],
            "questions": [
                {
                    "question": "What relief did the complainant seek?",
                    "answer": "Cancellation of the bail earlier granted to the applicant.",
                    "passage_id": "9202_c0000",
                },
                {
                    "question": "What did the Court decide on the cancellation request?",
                    "answer": "The Court refused the request to cancel bail and dismissed the application.",
                    "passage_id": "9202_c0003",
                },
                {
                    "question": "Why did the Court reach that conclusion?",
                    "answer": "It found no cogent material or supervening circumstance showing misuse of liberty.",
                    "passage_id": "9202_c0002",
                },
            ],
        }
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(payload)),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=200, completion_tokens=150, total_tokens=350),
        )

    class FakeGroq:
        def __init__(self, **_kwargs) -> None:
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=fake_create)
            )

    monkeypatch.setenv("GROQ_API_KEY", "dummy-test-key")
    monkeypatch.setattr("src.generator.groq.Groq", FakeGroq)

    client = TestClient(server_mod.app)

    # 1. Successful refused-cancellation quiz
    ok_resp = client.post(
        "/api/quiz",
        json={"query": "Find a case where the court refused to cancel bail."},
    )
    assert ok_resp.status_code == 200
    ok_data = ok_resp.json()
    assert ok_data["status"] == "ok"
    assert ok_data["selected_case_id"] == "9202"
    assert ok_data["quiz_session_id"]
    assert len(ok_data["explanation"]) == 2
    assert len(ok_data["questions"]) == 3
    # Reference answers and evidence must stay server-side until grading succeeds
    for q_item in ok_data["questions"]:
        assert "answer" not in q_item
        assert "excerpt" not in q_item
        assert "passage_id" not in q_item

    # Grading Q2 unlocks Q2's reference answer and evidence
    grade_resp = client.post(
        "/api/grade",
        json={
            "quiz_session_id": ok_data["quiz_session_id"],
            "question_number": 2,
            "student_answer": "The Court refused the request to cancel bail and dismissed the application.",
        },
    )
    assert grade_resp.status_code == 200
    grade_data = grade_resp.json()
    assert grade_data["status"] == "ok"
    assert grade_data["score"] == 1
    assert grade_data["page_or_para"] == "Page 4, Para 8"
    assert "refused the request to cancel bail" in grade_data["excerpt"]

    # 2. Ambiguous query -> clarify_topic
    clarify_resp = client.post("/api/quiz", json={"query": "Give me a bail quiz"})
    assert clarify_resp.status_code == 200
    assert clarify_resp.json()["status"] == "clarify_topic"

    # 3. Prediction / advice -> out_of_scope
    oos_resp = client.post("/api/quiz", json={"query": "Will I get bail in my case?"})
    assert oos_resp.status_code == 200
    assert oos_resp.json()["status"] == "out_of_scope"


def test_api_quiz_empty_production_index_returns_no_match(tmp_path: Path, monkeypatch) -> None:
    """Empty Chroma index returns exact no_match fallback via /api/quiz."""
    from src.indexer import index_chunks

    empty_chunks = tmp_path / "empty.jsonl"
    empty_chunks.write_text("", encoding="utf-8")
    empty_chroma = tmp_path / "empty_chroma"
    index_chunks(chunks_path=empty_chunks, chroma_dir=empty_chroma)
    monkeypatch.setenv("BAILQUIZ_CHROMA_DIR", str(empty_chroma))
    client = TestClient(server_mod.app)

    resp = client.post("/api/quiz", json={"query": "Quiz me on anticipatory bail"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "no_match"
    assert data["message"] == "No verified quiz is available for this topic yet."
