"""Tests for the centered blindfolded Lady Justice emerald/jade UI and 4-stop flow."""

from __future__ import annotations

from fastapi.testclient import TestClient

from src.server import app

client = TestClient(app)


def test_lady_justice_desktop_and_mobile_assets_served() -> None:
    for asset_path in ("/assets/lady-justice.jpg", "/assets/lady-justice-mobile.jpg"):
        resp = client.get(asset_path)
        assert resp.status_code == 200
        assert resp.headers.get("content-type", "").startswith("image/")
        assert len(resp.content) > 10_000


def test_homepage_emerald_palette_backdrop_bento_and_deliberate_reveal() -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Emerald, deep green-black, vibrant jade, antique brass, zero purple
    for color in ("#091512", "#10453B", "#39D6A0", "#C69B63", "#F4EFE6"):
        assert color in html
    for purple in ("#19151D", "#502C40", "obsidian-plum", "black-cherry"):
        assert purple not in html

    # Full-page centered Lady Justice backdrop + mobile portrait crop + sticky header offset
    assert 'id="site-header"' in html
    assert 'id="justice-backdrop"' in html
    assert 'srcset="/assets/lady-justice-mobile.jpg"' in html
    assert 'src="/assets/lady-justice.jpg"' in html
    assert 'id="hero-scroll-track"' in html
    assert 'id="try-explorer-btn"' in html
    assert "Try Explorer Mode" in html
    assert 'id="skip-intro-btn"' in html
    assert "Explore topics ↓" in html

    # 4 clear stops & staggered topic selection
    assert "Choose your topic" in html
    assert "Study this case" in html
    assert "topic-stagger-card" in html
    assert 'id="case-review-stop"' in html
    assert "Case at a glance" in html
    assert "Your task · 3 questions" in html
    assert "Answer the 3 questions ↓" in html
    assert 'id="questions-stop"' in html
    assert "Review my score" in html

    # Deliberate word-by-word reveal + Show instantly + screen-reader single live region
    for num in (1, 2, 3):
        assert f'id="student-answer-{num}"' in html
        assert f'id="check-btn-{num}"' in html
        assert f'id="skip-btn-{num}"' in html
        assert f'id="evidence-btn-{num}"' in html
        assert f'id="answer-{num}"' in html
        assert f'id="answer-sr-{num}"' in html
        assert f'id="answer-stream-{num}"' in html
        assert f'id="answer-instant-{num}"' in html

    assert 'id="evidence-reader-panel"' in html
    assert 'id="evidence-sr"' in html
    assert 'id="evidence-stream"' in html
    assert 'id="evidence-instant-btn"' in html
    assert "Show instantly" in html
    assert "prefers-reduced-motion: reduce" in html
    assert "handleJusticeImgError" in html


def test_scrolling_and_topic_selection_never_auto_trigger_quiz_in_js() -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    scroll_fn_start = html.index("function updateJusticeCamera()")
    scroll_fn_end = html.index("function revealTopicCards()")
    scroll_block = html[scroll_fn_start:scroll_fn_end]
    assert "runQuizRequest" not in scroll_block
    assert "/api/quiz" not in scroll_block

    topic_handler_start = html.index("document.querySelectorAll('.topic-btn').forEach")
    clarify_handler_start = html.index("document.querySelectorAll('.clarify-topic-btn').forEach")
    topic_handler_block = html[topic_handler_start:clarify_handler_start]
    assert "aria-pressed" in topic_handler_block
    assert "is-selected" in topic_handler_block
    assert "runQuizRequest" not in topic_handler_block
    assert "/api/quiz" not in topic_handler_block
