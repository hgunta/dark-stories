"""Public release contract: eight published cases, review safeguards,
and an in-conversation rating card. Source controls are explicitly enforced.
"""
from pathlib import Path

PUBLIC_IDS={"ms-001","ms-002","ms-003"}
EXPERIMENTAL_IDS={"ex-001","ex-004","ex-005","ex-006","ex-007"}

def test_beta_public_catalogs_and_starts(client):
    ordinary=client.get("/api/mysteries")
    experimental=client.get("/api/experimental_mysteries")
    assert ordinary.status_code == 200
    assert experimental.status_code == 200
    assert {m["id"] for m in ordinary.json()} == PUBLIC_IDS
    assert {m["id"] for m in experimental.json()} == EXPERIMENTAL_IDS
    for mid in sorted(PUBLIC_IDS|EXPERIMENTAL_IDS):
        response=client.post("/api/create_room",json={"mystery_id":mid})
        assert response.status_code==200, mid
    draft_ids = {p.stem for p in (Path(__file__).resolve().parents[1] / "backend" / "mysteries").glob("ms-*.json")} - PUBLIC_IDS
    for mid in sorted(draft_ids | {"ex-002","ex-003","missing","../secrets"}):
        response=client.post("/api/create_room",json={"mystery_id":mid})
        assert response.status_code==404
        assert response.json()=={"detail":"Mystery not found"}

def test_privacy_controls_and_notice_are_available_without_in_game_prompt():
    html=(Path(__file__).resolve().parents[1]/"frontend"/"index.html").read_text()
    assert 'id="review-summary"' in html
    assert 'id="review-preference"' in html
    assert 'id="review-delete-saved"' in html
    assert "PLAYTEST_ALL_CASES_READY" in html
    assert "maybeOfferSharingSheet()" not in html
    assert 'id="case-privacy"' not in html
    assert 'checked id="playtest-opt-in"' not in html

def test_feedback_is_moved_into_chat_on_all_terminal_paths():
    html=(Path(__file__).resolve().parents[1]/"frontend"/"index.html").read_text()
    assert "function showCaseFeedback()" in html
    assert "el('chat').appendChild(panel)" in html
    assert "function resetCaseFeedback()" in html
    assert "el('game-view').querySelector('.game-panel').appendChild(panel)" in html
    assert 'id="rating-stars"' in html
    assert html.count('class="rating-star"') == 5
    assert "How was this case?" not in html
    # Single-chat solve and reveal both show the same feedback card.
    assert html.count("showCaseFeedback();")>=2
    assert "Rate it below" not in html
