"""Phase 6: Pre-retrieval request guardrails, post-generation quiz checks, and retry orchestration."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from src.config import AppConfig
from src.data_cleaner import _extract_name_patterns
from src.generator import NO_QUIZ_MESSAGE, _call_groq_once
from src.indexer import CHROMA_DIR, COLLECTION_NAME, EMBEDDING_MODEL_NAME
from src.intent import classify_student_intent
from src.retriever import retrieve_case_passages

logger = logging.getLogger("bailquiz.guardrails")

MAX_CASE_ATTEMPTS = 2

_HONORIFIC_NAME_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Shri|Smt)\.\s+[A-Z][a-z]{2,}\b|\balias\s+[A-Z][a-z]{2,}\b"
)

# Cancellation outcome patterns in verified passages
_PASSAGE_CANCEL_REFUSED_RE = re.compile(
    r"(?:application|request|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)"
    r"\s+(?:is|was|stands)?\s*(?:dismissed|refused|rejected|declined)"
    r"|(?:refused|dismissed|rejected|declined)\s+(?:the\s+)?"
    r"(?:application|request|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)"
    r"|bail\s+was\s+not\s+cancelled",
    re.IGNORECASE,
)
_PASSAGE_CANCEL_GRANTED_RE = re.compile(
    r"(?:application|request|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)"
    r"\s+(?:is|was|stands)?\s*(?:allowed|granted)"
    r"|(?:allowed|granted)\s+(?:the\s+)?"
    r"(?:application|request|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)"
    r"|(?<!not\s)bail\s+(?:is|was)\s+cancelled",
    re.IGNORECASE,
)

# Contradiction patterns in generated questions/answers
_DRAFT_CLAIMS_CANCELLED_RE = re.compile(
    r"why\s+did\s+the\s+court\s+cancel\s+bail"
    r"|why\s+was\s+bail\s+cancelled"
    r"|on\s+what\s+grounds?\s+(?:did\s+the\s+court\s+cancel|was\s+bail\s+cancelled)"
    r"|(?:court|bench)\s+(?:allowed|granted)\s+(?:the\s+)?(?:request|application|plea)?\s*(?:to\s+cancel|for\s+cancellation)"
    r"|(?<!not\s)(?:court\s+)?cancelled\s+(?:the\s+)?bail",
    re.IGNORECASE,
)
_DRAFT_CLAIMS_CANCEL_REFUSED_RE = re.compile(
    r"why\s+did\s+the\s+court\s+(?:refuse|dismiss|reject)\s+(?:to\s+cancel|the\s+cancellation)"
    r"|(?:court|bench)\s+(?:refused|dismissed|rejected)\s+(?:the\s+)?(?:request|application|plea)?\s*(?:to\s+cancel|for\s+cancellation)",
    re.IGNORECASE,
)


def _log_guardrail_event(status: str, case_id: str | None, rule_id: str) -> None:
    """Log only neutral status, neutral case_id, and rule_id (no PII or raw queries)."""
    logger.info(
        "guardrail_event status=%s case_id=%s rule_id=%s",
        status,
        case_id or "none",
        rule_id,
    )


def _normalize_question(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def check_student_request(query: str) -> dict[str, Any]:
    """Pre-retrieval guardrail checking student input before any retrieval or Groq call."""
    intent = classify_student_intent(query)
    if intent.status != "valid":
        _log_guardrail_event(intent.status, None, intent.rule_id)
    return {
        "status": intent.status,
        "rule_id": intent.rule_id,
        "topic": intent.topic,
        "message": intent.message,
    }


def _detect_decision_contradiction(
    text_to_check: str,
    cited_passage_text: str,
    all_case_text: str,
) -> bool:
    """Catch clear decision-polarity contradictions against verified passage evidence."""
    passage_scope = f"{cited_passage_text}\n{all_case_text}"
    refused_in_source = bool(_PASSAGE_CANCEL_REFUSED_RE.search(passage_scope))
    granted_in_source = bool(_PASSAGE_CANCEL_GRANTED_RE.search(passage_scope))

    if refused_in_source and not granted_in_source:
        if _DRAFT_CLAIMS_CANCELLED_RE.search(text_to_check):
            return True

    if granted_in_source and not refused_in_source:
        if _DRAFT_CLAIMS_CANCEL_REFUSED_RE.search(text_to_check):
            return True

    return False


def _has_privacy_leak(visible_texts: list[str], known_names: list[str] | None) -> bool:
    """Check all student-visible strings for known accused names, aliases, or honorific leaks."""
    patterns: list[str] = []
    for raw_name in known_names or []:
        patterns.extend(_extract_name_patterns(raw_name))
    unique_patterns = sorted(set(patterns), key=len, reverse=True)

    for text in visible_texts:
        if _HONORIFIC_NAME_RE.search(text):
            return True
        for pat in unique_patterns:
            if re.search(r"(?<!\w)" + re.escape(pat) + r"(?!\w)", text, flags=re.IGNORECASE):
                return True
    return False


def validate_quiz_before_release(
    quiz_draft: dict[str, Any],
    retrieval_result: dict[str, Any],
    known_names: list[str] | None = None,
) -> dict[str, Any]:
    """Validate structure, citations, decision alignment, privacy, and completeness before display."""
    selected_case_id = str(retrieval_result.get("selected_case_id") or "")

    if quiz_draft.get("status") != "ok":
        rule_id = "GR-OUT-STRUCTURE"
        _log_guardrail_event("guardrail_rejected", selected_case_id, rule_id)
        return {
            "status": "guardrail_rejected",
            "rule_id": rule_id,
            "selected_case_id": selected_case_id,
            "message": str(quiz_draft.get("message") or "Quiz draft did not complete cleanly."),
        }

    passages = retrieval_result.get("passages", [])
    passage_lookup = {p["chunk_id"]: p for p in passages}
    all_case_text = "\n".join(str(p.get("text", "")) for p in passages)

    explanation = quiz_draft.get("explanation")
    questions = quiz_draft.get("questions")

    if not isinstance(explanation, list) or not (2 <= len(explanation) <= 4):
        _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-STRUCTURE")
        return {
            "status": "guardrail_rejected",
            "rule_id": "GR-OUT-STRUCTURE",
            "selected_case_id": selected_case_id,
            "message": "Explanation must contain 2 to 4 grounded sentences.",
        }

    if not isinstance(questions, list) or len(questions) != 3:
        _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-STRUCTURE")
        return {
            "status": "guardrail_rejected",
            "rule_id": "GR-OUT-STRUCTURE",
            "selected_case_id": selected_case_id,
            "message": "Quiz must contain exactly three distinct questions.",
        }

    verified_explanation: list[dict[str, Any]] = []
    for item in explanation:
        sentence = str(item.get("sentence", "")).strip()
        pid = str(item.get("passage_id") or "").strip()
        src = passage_lookup.get(pid)
        if (
            not sentence
            or src is None
            or str(src.get("case_id")) != selected_case_id
            or not str(src.get("page_or_para", "")).strip()
            or (item.get("case_id") and str(item.get("case_id")) != selected_case_id)
        ):
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-CITATION")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-CITATION",
                "selected_case_id": selected_case_id,
                "message": "Explanation citation failed single-case passage verification.",
            }
        if _detect_decision_contradiction(sentence, str(src["text"]), all_case_text):
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-DECISION")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-DECISION",
                "selected_case_id": selected_case_id,
                "message": "Explanation contradicts the court decision in the cited passage.",
            }
        verified_explanation.append(
            {
                "sentence": sentence,
                "passage_id": pid,
                "case_id": selected_case_id,
                "page_or_para": str(src["page_or_para"]),
                "excerpt": str(src["text"]),
            }
        )

    seen_questions: set[str] = set()
    verified_questions: list[dict[str, Any]] = []
    for idx, q_item in enumerate(questions, start=1):
        q_text = str(q_item.get("question", "")).strip()
        a_text = str(q_item.get("answer", "")).strip()
        pid = str(q_item.get("passage_id") or "").strip()
        if not q_text or not a_text:
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-STRUCTURE")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-STRUCTURE",
                "selected_case_id": selected_case_id,
                "message": "All three questions and answers must be non-empty.",
            }

        norm_q = _normalize_question(q_text)
        if norm_q in seen_questions:
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-STRUCTURE")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-STRUCTURE",
                "selected_case_id": selected_case_id,
                "message": "Quiz contains duplicate questions.",
            }
        seen_questions.add(norm_q)

        src = passage_lookup.get(pid)
        if (
            src is None
            or str(src.get("case_id")) != selected_case_id
            or not str(src.get("page_or_para", "")).strip()
            or (q_item.get("case_id") and str(q_item.get("case_id")) != selected_case_id)
        ):
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-CITATION")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-CITATION",
                "selected_case_id": selected_case_id,
                "message": f"Question {idx} citation failed single-case passage verification.",
            }

        combined_qa = f"{q_text} {a_text}"
        if _detect_decision_contradiction(combined_qa, str(src["text"]), all_case_text):
            _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-DECISION")
            return {
                "status": "guardrail_rejected",
                "rule_id": "GR-OUT-DECISION",
                "selected_case_id": selected_case_id,
                "message": f"Question {idx} contradicts the court decision in the cited passage.",
            }

        verified_questions.append(
            {
                "question_number": idx,
                "question": q_text,
                "answer": a_text,
                "passage_id": pid,
                "case_id": selected_case_id,
                "page_or_para": str(src["page_or_para"]),
                "excerpt": str(src["text"]),
            }
        )

    visible_texts: list[str] = [
        f"Case {selected_case_id}",
        str(retrieval_result.get("topic") or ""),
    ]
    for exp in verified_explanation:
        visible_texts.extend([exp["sentence"], exp["excerpt"]])
    for q_item in verified_questions:
        visible_texts.extend([q_item["question"], q_item["answer"], q_item["excerpt"]])

    if _has_privacy_leak(visible_texts, known_names):
        _log_guardrail_event("guardrail_rejected", selected_case_id, "GR-OUT-PRIVACY")
        return {
            "status": "guardrail_rejected",
            "rule_id": "GR-OUT-PRIVACY",
            "selected_case_id": selected_case_id,
            "message": "Draft withheld because an accused name or alias was detected.",
        }

    _log_guardrail_event("ok", selected_case_id, "GR-OUT-PASS")
    return {
        "status": "ok",
        "rule_id": "GR-OUT-PASS",
        "selected_case_id": selected_case_id,
        "topic": retrieval_result.get("topic"),
        "explanation": verified_explanation,
        "questions": verified_questions,
        "human_review_note": (
            "Citations confirm passage existence; legal accuracy of paraphrases still "
            "requires human review."
        ),
    }


def run_guarded_quiz(
    query: str,
    chroma_dir: Path = CHROMA_DIR,
    collection_name: str = COLLECTION_NAME,
    model_name: str = EMBEDDING_MODEL_NAME,
    config: AppConfig | None = None,
    groq_client: Any | None = None,
    known_names_by_case: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Run pre-retrieval guardrail, bounded 2-case retrieval+generation, and post-generation guardrails."""
    pre_check = check_student_request(query)
    if pre_check["status"] != "valid":
        return {
            "query": query,
            "status": pre_check["status"],
            "rule_id": pre_check["rule_id"],
            "topic": None,
            "selected_case_id": None,
            "message": pre_check["message"],
            "retrieval_calls": 0,
            "groq_calls": 0,
            "attempts": 0,
        }

    cfg = config or AppConfig.from_env(use_dotenv=True)
    exclude_case_ids: set[str] = set()
    retrieval_calls = 0
    groq_calls = 0
    attempts = 0
    last_failure_rule = "GR-OUT-FALLBACK"

    for attempt_no in range(1, MAX_CASE_ATTEMPTS + 1):
        retrieval_calls += 1
        retrieval = retrieve_case_passages(
            query=query,
            chroma_dir=chroma_dir,
            collection_name=collection_name,
            model_name=model_name,
            top_k=5,
            exclude_case_ids=exclude_case_ids or None,
        )
        if retrieval["status"] != "ok":
            _log_guardrail_event("no_match", None, last_failure_rule)
            return {
                "query": query,
                "status": "no_match",
                "rule_id": last_failure_rule,
                "topic": pre_check["topic"],
                "selected_case_id": None,
                "message": NO_QUIZ_MESSAGE,
                "retrieval_calls": retrieval_calls,
                "groq_calls": groq_calls,
                "attempts": attempts,
            }

        attempts = attempt_no
        case_id = str(retrieval["selected_case_id"])
        exclude_case_ids.add(case_id)

        draft = _call_groq_once(retrieval, cfg, groq_client=groq_client)
        groq_calls += 1

        # Keep operational failures separate from "no matching case"
        if draft.get("status") == "service_unavailable":
            err_code = str(draft.get("error_code") or "service_unavailable")
            _log_guardrail_event("service_unavailable", case_id, err_code)
            return {
                **draft,
                "query": query,
                "rule_id": err_code,
                "retrieval_calls": retrieval_calls,
                "groq_calls": groq_calls,
                "attempts": attempts,
            }

        if draft.get("status") == "insufficient_evidence":
            last_failure_rule = "GR-OUT-INSUFFICIENT"
            _log_guardrail_event("insufficient_evidence", case_id, last_failure_rule)
            continue

        known_names = (known_names_by_case or {}).get(case_id)
        checked = validate_quiz_before_release(
            draft,
            retrieval,
            known_names=known_names,
        )
        if checked["status"] == "ok":
            checked["query"] = query
            checked["retrieval_calls"] = retrieval_calls
            checked["groq_calls"] = groq_calls
            checked["attempts"] = attempts
            return checked

        last_failure_rule = str(checked.get("rule_id") or "GR-OUT-FALLBACK")

    _log_guardrail_event("no_match", None, "GR-OUT-FALLBACK")
    return {
        "query": query,
        "status": "no_match",
        "rule_id": "GR-OUT-FALLBACK",
        "topic": pre_check["topic"],
        "selected_case_id": None,
        "message": NO_QUIZ_MESSAGE,
        "retrieval_calls": retrieval_calls,
        "groq_calls": groq_calls,
        "attempts": attempts,
    }
