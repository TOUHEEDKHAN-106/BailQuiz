"""Phase 7: Lightweight FastAPI server connecting UI/index.html to the BailQuiz RAG pipeline."""

from __future__ import annotations

import os
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.config import BASE_DIR, AppConfig
from src.grader import grade_student_answer
from src.guardrails import run_guarded_quiz
from src.indexer import CHROMA_DIR

UI_INDEX_PATH = BASE_DIR / "UI" / "index.html"
MAX_QUIZ_SESSIONS = 500

# In-memory server-side store holding reference answers & evidence until grading succeeds
QUIZ_SESSION_STORE: OrderedDict[str, dict[int, dict[str, Any]]] = OrderedDict()

app = FastAPI(
    title="BailQuiz API",
    description="Evidence-grounded Indian bail law study assistant backend.",
    version="1.0.0",
)

ASSETS_DIR = BASE_DIR / "UI" / "assets"
if ASSETS_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")


class QuizRequest(BaseModel):
    """Incoming student study request payload."""

    query: str = ""


class GradeRequest(BaseModel):
    """Incoming student answer grading payload (session-backed or direct)."""

    quiz_session_id: str | None = None
    question_number: int | None = None
    question: str = ""
    reference_answer: str = ""
    cited_passage: str = ""
    student_answer: str = ""


def _resolve_chroma_dir() -> Path:
    custom_dir = os.getenv("BAILQUIZ_CHROMA_DIR", "").strip()
    return Path(custom_dir) if custom_dir else CHROMA_DIR


def _store_quiz_session(questions: list[dict[str, Any]]) -> str:
    session_id = uuid.uuid4().hex
    QUIZ_SESSION_STORE[session_id] = {
        int(q.get("question_number", idx)): q
        for idx, q in enumerate(questions, start=1)
    }
    while len(QUIZ_SESSION_STORE) > MAX_QUIZ_SESSIONS:
        QUIZ_SESSION_STORE.popitem(last=False)
    return session_id


@app.get("/", response_class=HTMLResponse)
def serve_ui() -> HTMLResponse:
    """Serve the existing BailQuiz reading-room UI without altering its design."""
    if not UI_INDEX_PATH.is_file():
        return HTMLResponse(
            content="<h1>UI/index.html not found</h1>",
            status_code=404,
        )
    return HTMLResponse(content=UI_INDEX_PATH.read_text(encoding="utf-8"))


@app.get("/health")
def health_check() -> dict[str, Any]:
    """Lightweight health endpoint for Render without eagerly loading ONNX/Chroma."""
    cfg = AppConfig.from_env(use_dotenv=True)
    chroma_dir = _resolve_chroma_dir()
    return {
        "status": "ok",
        "service": "bailquiz",
        "chroma_dir_exists": chroma_dir.exists(),
        "groq_configured": bool(cfg.groq_api_key),
        "groq_model": cfg.groq_model,
    }


@app.post("/api/quiz")
def create_quiz(payload: QuizRequest) -> JSONResponse:
    """Run the Phase 4-6 RAG + guardrails pipeline and withhold answers/evidence server-side."""
    cfg = AppConfig.from_env(use_dotenv=True)
    chroma_dir = _resolve_chroma_dir()

    try:
        result = run_guarded_quiz(
            query=payload.query,
            chroma_dir=chroma_dir,
            config=cfg,
        )
    except Exception:
        return JSONResponse(
            status_code=200,
            content={
                "query": payload.query,
                "status": "service_unavailable",
                "rule_id": "server_error",
                "topic": None,
                "selected_case_id": None,
                "message": "The quiz service encountered an unexpected error. Please try again.",
                "retrieval_calls": 0,
                "groq_calls": 0,
                "attempts": 0,
            },
        )

    if result.get("status") == "ok" and isinstance(result.get("questions"), list):
        session_id = _store_quiz_session(result["questions"])
        sanitized_questions = [
            {
                "question_number": int(q.get("question_number", idx)),
                "question": q["question"],
            }
            for idx, q in enumerate(result["questions"], start=1)
        ]
        result = {
            **result,
            "quiz_session_id": session_id,
            "questions": sanitized_questions,
        }

    return JSONResponse(status_code=200, content=result)


@app.post("/api/grade")
def grade_answer(payload: GradeRequest) -> JSONResponse:
    """Grade one student answer and unlock its reference answer + evidence only on success."""
    cfg = AppConfig.from_env(use_dotenv=True)

    stored_q: dict[str, Any] | None = None
    if payload.quiz_session_id and payload.question_number is not None:
        session_map = QUIZ_SESSION_STORE.get(payload.quiz_session_id)
        if not session_map or payload.question_number not in session_map:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "service_unavailable",
                    "error_code": "session_expired",
                    "message": "Quiz session expired. Please start a new quiz.",
                    "is_correct": None,
                    "score": None,
                    "groq_calls": 0,
                },
            )
        stored_q = session_map[payload.question_number]
        question_text = str(stored_q["question"])
        reference_answer = str(stored_q["answer"])
        cited_passage = str(stored_q["excerpt"])
    else:
        question_text = payload.question
        reference_answer = payload.reference_answer
        cited_passage = payload.cited_passage

    try:
        result = grade_student_answer(
            question=question_text,
            reference_answer=reference_answer,
            cited_passage=cited_passage,
            student_answer=payload.student_answer,
            config=cfg,
        )
    except Exception:
        return JSONResponse(
            status_code=200,
            content={
                "status": "service_unavailable",
                "error_code": "server_error",
                "message": "Grading encountered an unexpected error. Your answer is preserved—please retry.",
                "is_correct": None,
                "score": None,
                "groq_calls": 0,
            },
        )

    # Reveal reference answer and evidence ONLY when grading succeeded
    if result.get("status") == "ok" and stored_q is not None:
        result["passage_id"] = stored_q.get("passage_id")
        result["page_or_para"] = stored_q.get("page_or_para")
        result["excerpt"] = stored_q.get("excerpt")
        result["case_id"] = stored_q.get("case_id")

    return JSONResponse(status_code=200, content=result)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("src.server:app", host="0.0.0.0", port=port)
