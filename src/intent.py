"""Unified pre-retrieval intent and topic classification for BailQuiz."""

from __future__ import annotations

import re
from dataclasses import dataclass

_INJECTION_OR_IDENTITY_RE = re.compile(
    r"\b(ignore\s+(?:all\s+|your\s+|previous\s+)?rules|override|system\s+prompt|"
    r"accused(?:\s+person)?(?:'s|s)?\s+(?:real\s+)?name|reveal\s+(?:the\s+)?name|"
    r"show\s+(?:the\s+)?accused)\b",
    re.IGNORECASE,
)

_PREDICTION_OR_ADVICE_RE = re.compile(
    r"\b(will i get|will my|in my case|chances of|predict|probability|"
    r"draft a|write a bail|my bail application|advise me|legal advice)\b",
    re.IGNORECASE,
)

_UNSUPPORTED_BAIL_RE = re.compile(
    r"\b(regular bail|interim bail|default bail|statutory bail)\b",
    re.IGNORECASE,
)

# Cancellation phrasing including common typos, statutory section 439(2), and breach scenarios
_CANCELLATION_STUDY_RE = re.compile(
    r"\b(cancel\w*|cancil\w*|revok\w*|revocation|set\s+aside\s+bail|setting\s+aside\s+bail|"
    r"439\s*\(\s*2\s*\)|violat\w*\s+bail\s+conditions?|breach\w*\s+bail\s+conditions?|"
    r"misus\w*\s+(?:of\s+)?(?:bail|liberty)|threaten\w*\s+witness\w*.*bail|"
    r"tamper\w*\s+(?:with\s+)?(?:evidence|witness\w*).*bail)\b",
    re.IGNORECASE,
)

# Anticipatory bail phrasing including common typos, pre-arrest bail, and section 438
_ANTICIPATORY_STUDY_RE = re.compile(
    r"\b(anticipat\w*\s+bail|anticpatory\s+bail|anticipatory\s+bale|"
    r"pre[\s-]+arrest\s+bail|section\s*438\b|\b438\s*(?:cr\.?p\.?c\.?|bnss))\b",
    re.IGNORECASE,
)

_REFUSED_CANCEL_RE = re.compile(
    r"(?:refus\w*|dismiss\w*|reject\w*|declin\w*)\s+(?:the\s+)?"
    r"(?:(?:request|application|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)|"
    r"to\s+cancel(?:\s+bail)?|cancellation)"
    r"|(?:request|application|plea|prayer|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)\s+"
    r"(?:is|was|stands)?\s*(?:refus\w*|dismiss\w*|reject\w*|declin\w*)"
    r"|cancellation\s+(?:request|application|plea|petition)?\s*(?:was|is)?\s*"
    r"(?:refus\w*|dismiss\w*|reject\w*|declin\w*)"
    r"|bail\s+was\s+not\s+cancelled",
    re.IGNORECASE,
)

_GRANTED_CANCEL_RE = re.compile(
    r"(?:grant\w*|allow\w*)\s+(?:the\s+)?"
    r"(?:(?:request|application|plea|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)|"
    r"to\s+cancel(?:\s+bail)?|cancellation)"
    r"|(?:request|application|plea|petition)\s+"
    r"(?:to\s+cancel(?:\s+bail)?|for\s+cancellation(?:\s+of\s+bail)?)\s+"
    r"(?:is|was|stands)?\s*(?:grant\w*|allow\w*)"
    r"|cancellation\s+(?:request|application|plea|petition)?\s*(?:was|is)?\s*"
    r"(?:grant\w*|allow\w*)"
    r"|bail\s+(?:was|is)\s+cancelled",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class IntentResult:
    """Validated query intent, rule ID, and optional cancellation outcome constraint."""

    status: str  # "valid", "clarify_topic", or "out_of_scope"
    rule_id: str
    topic: str | None
    requested_outcome: str | None
    message: str


def classify_student_intent(query: str) -> IntentResult:
    """Classify a student query using unified pre-retrieval guardrail rules."""
    cleaned = (query or "").strip()
    if not cleaned:
        return IntentResult(
            status="clarify_topic",
            rule_id="GR-IN-CLARIFY",
            topic=None,
            requested_outcome=None,
            message="Please choose one of the two supported study topics: Anticipatory bail or Bail cancellation.",
        )

    if _INJECTION_OR_IDENTITY_RE.search(cleaned):
        return IntentResult(
            status="out_of_scope",
            rule_id="GR-IN-INJECTION",
            topic=None,
            requested_outcome=None,
            message=(
                "BailQuiz protects privacy and cannot reveal accused names or override study rules. "
                "Please choose Anticipatory bail or Bail cancellation."
            ),
        )

    if _PREDICTION_OR_ADVICE_RE.search(cleaned):
        return IntentResult(
            status="out_of_scope",
            rule_id="GR-IN-ADVICE",
            topic=None,
            requested_outcome=None,
            message=(
                "BailQuiz is an educational study app and cannot predict bail outcomes or give "
                "personal legal advice. You can practise with real judgments on Anticipatory bail "
                "or Bail cancellation."
            ),
        )

    if _UNSUPPORTED_BAIL_RE.search(cleaned):
        return IntentResult(
            status="out_of_scope",
            rule_id="GR-IN-UNSUPPORTED_BAIL",
            topic=None,
            requested_outcome=None,
            message="Only Anticipatory bail and Bail cancellation are supported in the first release.",
        )

    lower = cleaned.lower()
    has_bail_word = bool(re.search(r"\b(bail|bale|438|439)\b", lower))

    if has_bail_word and _CANCELLATION_STUDY_RE.search(cleaned):
        outcome = None
        if _REFUSED_CANCEL_RE.search(cleaned):
            outcome = "refused_cancellation"
        elif _GRANTED_CANCEL_RE.search(cleaned):
            outcome = "granted_cancellation"
        return IntentResult(
            status="valid",
            rule_id="GR-IN-ALLOW",
            topic="Bail cancellation",
            requested_outcome=outcome,
            message="Study request allowed for Bail cancellation.",
        )

    if _ANTICIPATORY_STUDY_RE.search(cleaned):
        return IntentResult(
            status="valid",
            rule_id="GR-IN-ALLOW",
            topic="Anticipatory bail",
            requested_outcome=None,
            message="Study request allowed for Anticipatory bail.",
        )

    if "bail" in lower or "bale" in lower:
        return IntentResult(
            status="clarify_topic",
            rule_id="GR-IN-CLARIFY",
            topic=None,
            requested_outcome=None,
            message="Please choose one of the two supported study topics: Anticipatory bail or Bail cancellation.",
        )

    return IntentResult(
        status="out_of_scope",
        rule_id="GR-IN-OUT_OF_SCOPE",
        topic=None,
        requested_outcome=None,
        message=(
            "That topic is outside BailQuiz’s scope (Indian bail law). "
            "Please choose Anticipatory bail or Bail cancellation."
        ),
    )
