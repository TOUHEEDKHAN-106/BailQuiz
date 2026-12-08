"""Phase 5 verification tests: stateless Groq generation, validation, retry, and error handling."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import groq
import httpx

from src.config import AppConfig
from src.generator import NO_QUIZ_MESSAGE, SYSTEM_PROMPT, generate_quiz_for_query
from src.indexer import CHROMA_DIR
from tests.test_phase4_retrieval import _build_fixture_db, _sample_multi_case_chunks


class _MockCompletions:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs, len(self.calls))


class _MockGroqClient:
    def __init__(self, handler) -> None:
        self.chat = SimpleNamespace(completions=_MockCompletions(handler))

    @property
    def call_count(self) -> int:
        return len(self.chat.completions.calls)


def _mock_response(payload: dict | str, finish_reason: str = "stop") -> SimpleNamespace:
    content = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(prompt_tokens=220, completion_tokens=180, total_tokens=400),
    )


def _test_config() -> AppConfig:
    return AppConfig(
        groq_api_key="test-key",
        mock_llm=False,
        groq_model="openai/gpt-oss-20b",
        groq_temperature=0.2,
        groq_max_completion_tokens=500,
        groq_reasoning_effort="low",
    )


def test_scenario_a_refused_cancellation_quiz_and_python_citation_resolution(tmp_path: Path) -> None:
    """Scenario A: Generates 3 distinct Q&As from Case 9202, preserves refused outcome, resolves excerpts in Python."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())

    def handler(kwargs, _call_no):
        assert kwargs["model"] == "openai/gpt-oss-20b"
        assert kwargs["temperature"] == 0.2
        assert kwargs["max_completion_tokens"] == 500
        assert kwargs["reasoning_effort"] == "low"
        assert len(kwargs["messages"]) == 2
        assert kwargs["messages"][0]["content"] == SYSTEM_PROMPT

        return _mock_response(
            {
                "status": "ok",
                "explanation": [
                    {
                        "sentence": "The complainant applied to cancel the bail earlier granted to the applicant based on alleged witness contact.",
                        "passage_id": "9202_c0000",
                    },
                    {
                        "sentence": "The Court refused the cancellation request and dismissed the application because no cogent material showed misuse of liberty.",
                        "passage_id": "9202_c0003",
                    },
                ],
                "questions": [
                    {
                        "question": "What relief did the complainant seek under Section 439(2) Cr.P.C.?",
                        "answer": "Cancellation of the bail earlier granted to the applicant.",
                        "passage_id": "9202_c0000",
                    },
                    {
                        "question": "What did the Court decide on the cancellation request?",
                        "answer": "The Court refused the request to cancel bail and dismissed the application, leaving earlier bail intact.",
                        "passage_id": "9202_c0003",
                    },
                    {
                        "question": "Why did the Court refuse to cancel bail?",
                        "answer": "There was no cogent material or supervening circumstance showing misuse of liberty.",
                        "passage_id": "9202_c0002",
                    },
                ],
            }
        )

    mock_client = _MockGroqClient(handler)
    res = generate_quiz_for_query(
        "Find a case where the court refused to cancel bail.",
        chroma_dir=chroma_dir,
        config=_test_config(),
        groq_client=mock_client,
    )

    assert res["status"] == "ok"
    assert res["selected_case_id"] == "9202"
    assert res["groq_calls"] == 1
    assert len(res["explanation"]) == 2
    assert len(res["questions"]) == 3
    assert res["questions"][1]["page_or_para"] == "Page 4, Para 8"
    assert "refused the request to cancel bail" in res["questions"][1]["excerpt"]
    assert "refused" in res["questions"][1]["answer"].lower()


def test_scenario_b_no_matching_case_calls_groq_zero_times(tmp_path: Path) -> None:
    """Scenario B: Empty/no_match retrieval returns NO_QUIZ_MESSAGE with 0 Groq calls."""
    from src.indexer import index_chunks

    empty_chunks = tmp_path / "empty.jsonl"
    empty_chunks.write_text("", encoding="utf-8")
    empty_chroma = tmp_path / "empty_chroma"
    index_chunks(chunks_path=empty_chunks, chroma_dir=empty_chroma)

    mock_client = _MockGroqClient(lambda *_args: _mock_response({}))

    res = generate_quiz_for_query(
        "Quiz me on anticipatory bail",
        chroma_dir=empty_chroma,
        config=_test_config(),
        groq_client=mock_client,
    )
    assert res["status"] == "no_match"
    assert res["message"] == NO_QUIZ_MESSAGE
    assert res["groq_calls"] == 0
    assert mock_client.call_count == 0

    oos = generate_quiz_for_query(
        "Find a judgment about property registration fees.",
        chroma_dir=empty_chroma,
        config=_test_config(),
        groq_client=mock_client,
    )
    assert oos["status"] == "out_of_scope"
    assert oos["groq_calls"] == 0
    assert mock_client.call_count == 0


def test_rejects_unknown_id_duplicate_questions_malformed_and_truncated(tmp_path: Path) -> None:
    """Validator rejects unknown IDs, duplicate questions, malformed JSON, and length truncation."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    q = "Quiz me on anticipatory bail"

    # Unknown passage_id
    bad_id_client = _MockGroqClient(
        lambda *_: _mock_response(
            {
                "status": "ok",
                "explanation": [
                    {"sentence": "Sentence 1.", "passage_id": "9201_c0000"},
                    {"sentence": "Sentence 2.", "passage_id": "9999_c9999"},
                ],
                "questions": [
                    {"question": "Q1?", "answer": "A1", "passage_id": "9201_c0000"},
                    {"question": "Q2?", "answer": "A2", "passage_id": "9201_c0002"},
                    {"question": "Q3?", "answer": "A3", "passage_id": "9201_c0004"},
                ],
            }
        )
    )
    r1 = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=bad_id_client)
    assert r1["error_code"] == "unknown_passage_id"
    assert bad_id_client.call_count == 1  # No retry for validation errors

    # Duplicate questions
    dup_client = _MockGroqClient(
        lambda *_: _mock_response(
            {
                "status": "ok",
                "explanation": [
                    {"sentence": "Sentence 1.", "passage_id": "9201_c0000"},
                    {"sentence": "Sentence 2.", "passage_id": "9201_c0004"},
                ],
                "questions": [
                    {"question": "What did the court decide?", "answer": "Granted.", "passage_id": "9201_c0004"},
                    {"question": "what did the court decide", "answer": "Granted.", "passage_id": "9201_c0004"},
                    {"question": "Why?", "answer": "Cooperated.", "passage_id": "9201_c0003"},
                ],
            }
        )
    )
    r2 = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=dup_client)
    assert r2["error_code"] == "duplicate_questions"

    # Malformed JSON
    malformed_client = _MockGroqClient(lambda *_: _mock_response("{not valid json"))
    r3 = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=malformed_client)
    assert r3["error_code"] == "malformed_json"

    # Truncated finish_reason == "length"
    trunc_client = _MockGroqClient(lambda *_: _mock_response('{"status": "ok"', finish_reason="length"))
    r4 = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=trunc_client)
    assert r4["error_code"] == "truncated_response"


def test_insufficient_evidence_retries_once_and_handles_service_errors(tmp_path: Path) -> None:
    """Insufficient evidence triggers 1 retry; missing key, timeout, and 429 return service_unavailable."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    q = "Quiz me on anticipatory bail"

    # Retry succeeds on second case
    def retry_then_ok(_kwargs, call_no):
        if call_no == 1:
            return _mock_response({"status": "insufficient_evidence", "reason": "Only 2 Q&As supported."})
        return _mock_response(
            {
                "status": "ok",
                "explanation": [
                    {"sentence": "First sentence.", "passage_id": "9204_c0000"},
                    {"sentence": "Second sentence.", "passage_id": "9204_c0000"},
                ],
                "questions": [
                    {"question": "Q1?", "answer": "A1", "passage_id": "9204_c0000"},
                    {"question": "Q2?", "answer": "A2", "passage_id": "9204_c0000"},
                    {"question": "Q3?", "answer": "A3", "passage_id": "9204_c0000"},
                ],
            }
        )

    retry_client = _MockGroqClient(retry_then_ok)
    ok_res = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=retry_client)
    assert ok_res["status"] == "ok"
    assert ok_res["groq_calls"] == 2

    # Missing API key
    no_key_cfg = AppConfig(
        groq_api_key="",
        mock_llm=True,
        groq_model="openai/gpt-oss-20b",
        groq_temperature=0.2,
        groq_max_completion_tokens=500,
        groq_reasoning_effort="low",
    )
    missing_key_res = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=no_key_cfg, groq_client=None)
    assert missing_key_res["status"] == "service_unavailable"
    assert missing_key_res["error_code"] == "missing_api_key"

    # Rate limit 429
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(429, request=req)

    def raise_rate_limit(*_args):
        raise groq.RateLimitError("Rate limit exceeded", response=resp, body=None)

    rl_res = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=_MockGroqClient(raise_rate_limit))
    assert rl_res["status"] == "service_unavailable"
    assert rl_res["error_code"] == "rate_limit"

    # Timeout
    def raise_timeout(*_args):
        raise groq.APITimeoutError(request=req)

    to_res = generate_quiz_for_query(q, chroma_dir=chroma_dir, config=_test_config(), groq_client=_MockGroqClient(raise_timeout))
    assert to_res["status"] == "service_unavailable"
    assert to_res["error_code"] == "timeout"
