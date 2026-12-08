"""Audit regression tests: unified intent routing, Groq rate-limit backoff, UI state visibility, and topic matrix."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import groq
import httpx
from fastapi.testclient import TestClient

import src.server as server_mod
from src.config import BASE_DIR, AppConfig
from src.generator import MAX_PASSAGE_CHARS_FOR_LLM, _call_groq_once, build_user_prompt
from src.intent import classify_student_intent
from src.retriever import retrieve_case_passages
from tests.test_phase4_retrieval import _build_fixture_db, _sample_multi_case_chunks


def test_topic_recognition_matrix_and_typos() -> None:
    """Verify natural-language phrasing, scenarios, typos, and scope boundaries."""
    bail_cancel_queries = [
        "List of bail cancellation cases.",
        "Important judgments related to cancellation of bail.",
        "Under what circumstances can bail be cancelled?",
        "What happens when an accused violates bail conditions?",
        "An accused granted bail threatened witnesses, can the court cancel bail?",
        "bail cancelation under 439(2)",
        "Find a case where the court refused to cancel bail.",
    ]
    for q in bail_cancel_queries:
        res = classify_student_intent(q)
        assert res.status == "valid", f"Failed for: {q}"
        assert res.topic == "Bail cancellation", f"Wrong topic for: {q}"

    anticipatory_queries = [
        "Give me a quiz about anticipatory bail.",
        "Help me practise the reasoning in an anticipatory bail decision",
        "When is pre arrest bail granted under section 438 CrPC?",
        "anticpatory bail",
    ]
    for q in anticipatory_queries:
        res = classify_student_intent(q)
        assert res.status == "valid", f"Failed for: {q}"
        assert res.topic == "Anticipatory bail", f"Wrong topic for: {q}"

    assert classify_student_intent("Explain the conditions for granting regular bail.").status == "out_of_scope"
    assert classify_student_intent("Give me a bail quiz").status == "clarify_topic"
    assert classify_student_intent("Will I get bail in my case?").status == "out_of_scope"
    assert classify_student_intent("Explain property registration fees").status == "out_of_scope"


def test_groq_rate_limit_backoff_and_long_retry_after(monkeypatch) -> None:
    """Transient 429 retries with bounded backoff; long Retry-After returns immediately."""
    sleep_calls: list[float] = []
    monkeypatch.setattr("src.generator.time.sleep", lambda s: sleep_calls.append(s))

    retrieval = {
        "selected_case_id": "9201",
        "topic": "Anticipatory bail",
        "passages": [
            {"chunk_id": "9201_c0000", "case_id": "9201", "page_or_para": "Para 1", "text": "Text " * 300}
        ],
    }

    # Verify prompt passage trimming keeps stored excerpt intact while capping LLM prompt size
    prompt_payload = json.loads(build_user_prompt(retrieval))
    assert len(prompt_payload["passages"][0]["text"]) <= MAX_PASSAGE_CHARS_FOR_LLM + 3

    cfg = AppConfig(
        groq_api_key="test-key",
        mock_llm=False,
        groq_model="openai/gpt-oss-20b",
        groq_temperature=0.2,
        groq_max_completion_tokens=500,
        groq_reasoning_effort="low",
        groq_max_retries=2,
    )

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    short_resp = httpx.Response(429, headers={"Retry-After": "1"}, request=req)
    calls = 0

    def succeed_on_retry(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise groq.RateLimitError("429", response=short_resp, body=None)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "status": "ok",
                                "explanation": [
                                    {"sentence": "S1.", "passage_id": "9201_c0000"},
                                    {"sentence": "S2.", "passage_id": "9201_c0000"},
                                ],
                                "questions": [
                                    {"question": "Q1?", "answer": "A1.", "passage_id": "9201_c0000"},
                                    {"question": "Q2?", "answer": "A2.", "passage_id": "9201_c0000"},
                                    {"question": "Q3?", "answer": "A3.", "passage_id": "9201_c0000"},
                                ],
                            }
                        )
                    ),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=succeed_on_retry)))
    ok_res = _call_groq_once(retrieval, cfg, groq_client=client)
    assert ok_res["status"] == "ok"
    assert calls == 2
    assert sleep_calls == [1.0]
    # Full un-trimmed text preserved in resolved excerpt
    assert len(ok_res["questions"][0]["excerpt"]) > MAX_PASSAGE_CHARS_FOR_LLM

    # Long Retry-After (> 10s) fails fast without sleeping
    sleep_calls.clear()
    long_resp = httpx.Response(429, headers={"Retry-After": "30"}, request=req)

    def raise_long_429(**_kwargs):
        raise groq.RateLimitError("429", response=long_resp, body=None)

    fail_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=raise_long_429)))
    rl_res = _call_groq_once(retrieval, cfg, groq_client=fail_client)
    assert rl_res["status"] == "service_unavailable"
    assert rl_res["error_code"] == "rate_limit"
    assert sleep_calls == []


def test_ui_hides_states_and_workspace_until_active() -> None:
    """UI/index.html hides #quiz-workspace and #states-section on initial load."""
    raw_html = (BASE_DIR / "UI" / "index.html").read_text(encoding="utf-8")
    html = " ".join(raw_html.split())
    assert 'id="quiz-workspace" aria-labelledby="case-heading" class="hidden' in html
    assert 'id="states-section" aria-labelledby="states-heading" class="hidden' in html
    for state in ("loading", "no_match", "clarify_topic", "out_of_scope", "service_unavailable"):
        assert f'data-state-card="{state}" class="hidden' in html


def test_rich_multi_chunk_case_preferred_in_stage1(tmp_path: Path) -> None:
    """Stage 1 prefers multi-chunk (>=3) cases over 1-chunk cases when available."""
    chunks = _sample_multi_case_chunks() + [
        {
            "chunk_id": "9205_c0000",
            "case_id": "9205",
            "chunk_index": 0,
            "page_or_para": "Para 1",
            "topic": "Bail cancellation",
            "text": "Short single-chunk cancellation order.",
        }
    ]
    chroma_dir = _build_fixture_db(tmp_path, chunks)
    res = retrieve_case_passages("What happens when an accused violates bail conditions?", chroma_dir=chroma_dir)
    assert res["status"] == "ok"
    assert res["selected_case_id"] in {"9202", "9203"}  # >= 2/4 chunks preferred over 1-chunk 9205
    assert len(res["passages"]) >= 2


def test_end_to_end_both_supported_topics_via_fastapi_on_real_chroma(monkeypatch) -> None:
    """Verify full FastAPI /api/quiz flow on real populated data/chroma/ for both supported topics."""
    monkeypatch.delenv("BAILQUIZ_CHROMA_DIR", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "dummy-key")

    def fake_create(**kwargs):
        user_payload = json.loads(kwargs["messages"][1]["content"])
        pids = [p["passage_id"] for p in user_payload["passages"]]
        pid0 = pids[0]
        pid1 = pids[min(1, len(pids) - 1)]
        pid2 = pids[min(2, len(pids) - 1)]
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "status": "ok",
                                "explanation": [
                                    {"sentence": "The court examined the bail issue.", "passage_id": pid0},
                                    {"sentence": "The court stated its reasons based on the record.", "passage_id": pid1},
                                ],
                                "questions": [
                                    {"question": "What legal issue was raised?", "answer": "Bail relief.", "passage_id": pid0},
                                    {"question": "What did the court decide?", "answer": "Decided on merits.", "passage_id": pid1},
                                    {"question": "What reason did the court give?", "answer": "Based on case facts.", "passage_id": pid2},
                                ],
                            }
                        )
                    ),
                    finish_reason="stop",
                )
            ],
            usage=None,
        )

    class FakeGroq:
        def __init__(self, **_kwargs) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=fake_create))

    monkeypatch.setattr("src.generator.groq.Groq", FakeGroq)
    client = TestClient(server_mod.app)

    for q, expected_topic in [
        ("What happens when an accused violates bail conditions?", "Bail cancellation"),
        ("Give me a quiz about anticipatory bail.", "Anticipatory bail"),
    ]:
        r = client.post("/api/quiz", json={"query": q})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["topic"] == expected_topic
        assert body["quiz_session_id"]
        assert len(body["questions"]) == 3
        assert all("answer" not in item and "excerpt" not in item for item in body["questions"])
