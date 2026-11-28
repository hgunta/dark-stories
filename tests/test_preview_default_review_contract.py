"""Source-level regression guards for preview's notified-default chat review."""
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def read(path):
    return (ROOT / path).read_text(encoding="utf-8")

def test_no_automatic_permission_sheet_and_notice_present():
    html = read("frontend/index.html")
    assert "Game chats are saved by default for human moderator review" in html
    assert "maybeOfferSharingSheet()" not in html
    assert "localStorage.getItem(SHARING_PROMPT_KEY) === \"declined\"" in html
    assert 'transcript_capture:reviewDefaultEnabled()?"default_notice_v1":"off"' in html
    assert 'id="review-delete-saved"' in html
    assert 'id="review-preference"' in html
    assert "rememberReviewReceipt(TRANSCRIPT_DELETE_TOKEN)" in html

def test_default_review_is_not_marked_explicit_consent():
    app = read("backend/app.py")
    store = read("backend/playtest_store.py")
    review = read("backend/playtest_review.py")
    assert 'transcript_capture: Literal["off", "default_notice_v1"] = "off"' in app
    assert 'capture_basis="default_notice_v1"' in app
    assert "capture_basis TEXT NOT NULL DEFAULT 'explicit_opt_in'" in store
    assert "c.capture_basis = 'explicit_opt_in'" in review
    assert "playtest_store.disable_transcript(sid)" in app
    assert "redact(text) if consent_on else" in store
    assert "30 days" in store
