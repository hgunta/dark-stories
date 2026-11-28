"""Source-level regression guards for preview's notified-default chat review."""
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def read(path):
    return (ROOT / path).read_text(encoding="utf-8")

def test_no_automatic_permission_sheet_and_notice_present():
    html = read("frontend/index.html")
    assert "We save game chats started here by default" in html
    assert "Save my chats: On" in html
    assert "Save my chats: Off" in html
    assert '<footer class="landing-privacy-footer"' in html
    assert '<summary id="review-summary">Privacy</summary>' in html
    assert "maybeOfferSharingSheet()" not in html
    assert "localStorage.getItem(SHARING_PROMPT_KEY) === \"declined\"" in html
    assert 'transcript_capture:(REVIEW_NOTICE_PRESENTED && reviewDefaultEnabled())?"default_notice_v1":"off"' in html
    assert 'id="case-privacy"' not in html
    assert 'id="case-review-notice"' not in html
    assert 'id="review-delete-saved"' in html
    assert 'id="review-preference"' in html
    assert "rememberReviewReceipt(TRANSCRIPT_DELETE_TOKEN)" in html

def test_default_review_is_not_marked_explicit_consent():
    app = read("backend/app.py")
    store = read("backend/playtest_store.py")
    review = read("backend/playtest_review.py")
    assert 'transcript_capture: Literal["off", "default_notice_v1"] = "off"' in app
    assert 'capture_basis="default_notice_v1"' in app
    assert "CREATE TABLE IF NOT EXISTS ds_playtest_default_capture" in store
    assert "REFERENCES ds_playtest_default_capture" in store
    assert "REFERENCES ds_playtest_default_transcript" in review
    export = review.split("def reviewed_examples", 1)[1]
    assert "FROM ds_playtest_review_labels r" in export
    assert "JOIN ds_playtest_transcript t" in export
    assert "ds_playtest_default_" not in export.split("# Legacy", 1)[0]
    assert "playtest_store.disable_transcript(sid)" in app
    assert "redact(text) if consent_on else" in store
    assert "30 days" in store

def test_rehearsal_note_is_retired():
    game = read("backend/game.py")
    html = read("frontend/index.html")
    assert '"ex-002"' not in game.split("EXPERIMENTAL_IDS = ", 1)[1].split("\n", 1)[0]
    assert "'ex-002'" not in html.split("renderExperimentalCases(items.filter", 1)[1].split("\n", 1)[0]
