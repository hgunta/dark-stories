import os, uuid, sqlite3, time, secrets, re
from threading import RLock
from typing import Dict
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict
from typing import Literal
from feedback import FeedbackStore
from playtest_store import PlaytestStore
from playtest_review_routes import router as review_pages, api as review_api
from rate_limit import RequestLimiter
from multiplayer import append_public, public_snapshot
from dotenv import load_dotenv
from openai import OpenAI
from game import load_mystery, looks_like_hypothesis, check_solution, sanitize_output, classify_question, direct_yes_fact_question, looks_like_complete_theory_attempt, EXPERIMENTAL_IDS
from fastapi.responses import FileResponse
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from analytics_recorder import AnalyticsRecorder
from typing import List
import json
import random, string


# load env vars
load_dotenv()
USE_API = os.getenv("USE_API", "false").lower() == "true"
API_KEY = os.getenv("OPENAI_API_KEY")

# Existing OpenAI moderation remains the default. Neon AI Gateway is an
# optional, explicitly selected provider; never silently switch or spend
# inference credits based only on the presence of Neon credentials.
_gateway_host = os.getenv("NEON_AI_GATEWAY_BASE_URL", "").rstrip("/")
_gateway_token = os.getenv("NEON_AI_GATEWAY_TOKEN", "")
NEON_GATEWAY_CONFIGURED = bool(
    _gateway_host.startswith("https://") and _gateway_token
)
MODERATOR_PROVIDER = os.getenv("DARK_STORIES_MODERATOR_PROVIDER", "openai").lower()
if MODERATOR_PROVIDER not in {"openai", "neon"}:
    raise RuntimeError("Unknown DARK_STORIES_MODERATOR_PROVIDER")
if USE_API and MODERATOR_PROVIDER == "neon" and not NEON_GATEWAY_CONFIGURED:
    raise RuntimeError("Neon moderator selected but gateway credentials missing")
if USE_API and MODERATOR_PROVIDER == "openai" and not API_KEY:
    raise RuntimeError("USE_API=true but no OPENAI_API_KEY set in backend/.env")
if not USE_API:
    client = None
elif MODERATOR_PROVIDER == "neon":
    # Neon Gateway's bare host expects /v1 for OpenAI Chat Completions.
    # The existing moderator tool schema is compatible with that dialect.
    client = OpenAI(api_key=_gateway_token, base_url=_gateway_host + "/v1")
else:
    client = OpenAI(api_key=API_KEY)

app = FastAPI(title="Dark Stories")
# No environment variable, startup hook, path, or endpoint can enable this.
analytics_recorder = AnalyticsRecorder()
# Local-only MVP: feedback is lost on restart; no disk or external collection.
feedback_store = FeedbackStore()
request_limiter = RequestLimiter()
# Preview-only, explicitly configured. Never infer storage from production flags.
_playtest_url = os.getenv("DARK_STORIES_PLAYTEST_DB_URL")
playtest_store = (PlaytestStore(_playtest_url) if
    os.getenv("DARK_STORIES_PLAYTEST_ENABLED") == "true" and _playtest_url else None)

# Reviewer routes are disabled unless a long secret is configured.
# The root game never exposes this store directly.
app.state.playtest_store_for_review=playtest_store
app.include_router(review_pages)
app.include_router(review_api)

# Only published cases can be opened through the public API.
BETA_ORIGINAL_CASE_IDS = frozenset({"ms-001", "ms-002", "ms-003"})
BETA_ALL_CASE_IDS = BETA_ORIGINAL_CASE_IDS | EXPERIMENTAL_IDS

def _all_case_collection_enabled():
    # Preserve production's explicit deployment-level privacy switch.
    return os.getenv("DARK_STORIES_BETA_COLLECT_ALL", "false").lower() == "true"

def _playtest_case_enabled(case_id):
    return case_id in EXPERIMENTAL_IDS or (
        _all_case_collection_enabled() and case_id in BETA_ORIGINAL_CASE_IDS
    )

def _playtest_record(room, kind, player_text, label, moderator_text=""):
    sid = room.get("playtest_session")
    if not sid or playtest_store is None:
        return
    with ROOM_LOCK:
        room["playtest_ordinal"] = room.get("playtest_ordinal",0)+1
        ordinal = room["playtest_ordinal"]
        opted = room.get("playtest_consented",False) and not room.get("playtest_multiplayer",False)
        extra = {"default_review": True} if room.get("playtest_default_review") else {}
    try:
        playtest_store.record(sid,ordinal,kind,player_text,label,
                              consent_on=opted,moderator_text=moderator_text,**extra)
    except Exception:
        # Collection may not change gameplay or leak user input into logs.
        pass

def _playtest_finish(room, outcome):
    sid = room.get("playtest_session")
    if sid and playtest_store is not None:
        try:
            playtest_store.finish(sid,outcome)
        except Exception:
            pass

def _playtest_hint(room):
    sid=room.get("playtest_session")
    if sid and playtest_store is not None:
        try:
            playtest_store.hint(sid)
        except Exception:
            pass



def analytics_mode():
    return "ai" if os.getenv("USE_API", "false").lower() == "true" and client is not None else "offline"


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    route = getattr(request.scope.get("route"), "path", None)
    operation = {
        "/api/create_room": "create", "/api/message": "message",
        "/api/hint": "hint", "/api/reveal": "reveal", "/api/join/{room_code}": "join",
    }.get(route)
    if operation:
        analytics_recorder.error(operation, "invalid_request", analytics_mode(), http_status=422)
    return await request_validation_exception_handler(request, exc)


FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

# Serve the SPA index.html at '/'
@app.get("/", include_in_schema=False)
def root():
    return FileResponse(FRONTEND_DIR / "index.html")

# If you later add images/js/css files in frontend/, expose them under /static
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

# 4-letter codes (avoid confusing chars like 0/O, 1/I)
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # 24 chars, all caps, no I/O
def gen_code(existing: set[str]) -> str:
    for _ in range(100):  # try up to 100 times to avoid collision
        code = "".join(random.choice(ALPHABET) for _ in range(4))
        if code not in existing:
            return code
    raise RuntimeError("Could not generate a unique room code.")

# In-memory rooms and a code→room_id map
ROOMS: Dict[str, dict] = {}
CODE_MAP: Dict[str, str] = {}  # CODE -> room_id

# Process-local, monotonic idle expiry. This removes rooms/code mappings but
# does not retain historical identifiers or make rooms survive restarts.
ROOM_IDLE_SECONDS = 2 * 60 * 60
ROOM_LOCK = RLock()


def _expire_idle_rooms(now):
    """Caller holds ROOM_LOCK; cleanup is lazy on room requests."""
    expired = [
        rid for rid, room in ROOMS.items()
        if now - room.get("last_activity", now) >= ROOM_IDLE_SECONDS
    ]
    for rid in expired:
        room = ROOMS.pop(rid, None)
        if room is not None:
            code = room.get("code")
            if CODE_MAP.get(code) == rid:
                CODE_MAP.pop(code, None)
    return len(expired)


def find_room(room_id=None, room_code=None, *, touch=True):
    """Resolve and touch a live room atomically with expiry cleanup."""
    with ROOM_LOCK:
        now = time.monotonic()
        _expire_idle_rooms(now)
        room = ROOMS.get(room_id) if room_id else None
        if room is None and room_code:
            rid = CODE_MAP.get(room_code.strip().upper())
            room = ROOMS.get(rid) if rid else None
        if room is not None and touch:
            room["last_activity"] = now
        return room


class CreateRoomReq(BaseModel):
    mystery_id: str = "ms-001"
    # Old clients and direct API callers remain capture-off by default.
    # The preview browser explicitly selects the versioned notice flow.
    transcript_capture: Literal["off", "default_notice_v1"] = "off"

class RoomResp(BaseModel):
    room_id: str         # internal id (unchanged)
    room_code: str       # NEW: the 4-letter code
    premise: str
    title: str
    # Returned only to the original experimental-room creator.
    playtest_consent_key: str | None = None
    playtest_deletion_token: str | None = None

class MsgReq(BaseModel):
    # Accept either room_id OR room_code (clients can use whichever they have)
    room_id: str | None = None
    room_code: str | None = None
    text: str
    # Set by the same chat composer when the player clicks Solve case.
    solution_attempt: bool = False

class JoinResp(BaseModel):
    room_id: str
    room_code: str
    title: str
    premise: str
    mystery_id: str
    solved: bool

class MsgResp(BaseModel):
    reply: str
    solved: bool

class QuestionMsgResp(MsgResp):
    # Add progress metadata only to /api/message; hints and reveals keep
    # their existing, strict two-field response contracts.
    almost_solved: bool | None = None

class PrivateGuessReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_id: str = Field(min_length=1, max_length=128)
    guess: str = Field(min_length=1, max_length=1000)


class PrivateGuessResp(BaseModel):
    correct: bool
    solved: bool
    reply: str


class PlaytestConsentReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_id: str = Field(min_length=1,max_length=128)
    consent_key: str = Field(min_length=32,max_length=100)

class PlaytestDeletionReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deletion_token: str = Field(min_length=20,max_length=150)

@app.get("/api/neon/gateway_catalog", include_in_schema=False)
def neon_gateway_catalog():
    # Read-only probe; never generates tokens or charges for inference.
    # This is intentionally separate from the normal gameplay route.
    if not NEON_GATEWAY_CONFIGURED:
        return {"reachable": False, "available_model_count": 0}
    try:
        gateway = OpenAI(api_key=_gateway_token, base_url=_gateway_host + "/v1")
        catalog = gateway.models.list(timeout=8)
        enabled = sum(
            1 for item in catalog.data
            if getattr(item, "enabled", False) or
               bool((getattr(item, "model_extra", None) or {}).get("enabled", False))
        )
        return {"reachable": True, "available_model_count": enabled,
                "catalog_count": len(catalog.data)}
    except Exception:
        # Don't leak remote error bodies, internal endpoints or credentials.
        return {"reachable": False, "available_model_count": 0}

@app.get("/api/neon/status", include_in_schema=False)
def neon_status():
    # Safe, metadata-only health. A configured gateway or realtime endpoint
    # does not by itself prove model inference or websocket subscriptions.
    return {
        "postgres_connected": playtest_status()["enabled"],
        "ai_gateway_configured": NEON_GATEWAY_CONFIGURED,
        "ai_gateway_active_for_moderator": bool(
            USE_API and MODERATOR_PROVIDER == "neon" and client is not None
        ),
        "realtime_configured": bool(
            os.getenv("NEON_REALTIME_URL") and os.getenv("NEON_REALTIME_SECRET")
        ),
        "realtime_live_subscription_verified": False
    }

@app.get("/api/playtest/status", include_in_schema=False)
def playtest_status():
    if playtest_store is None:
        return {"enabled":False, "all_cases":False}
    try:
        playtest_store.initialize()
        return {"enabled":True, "all_cases":_all_case_collection_enabled()}
    except Exception:
        # Never expose database credentials or errors to public clients.
        return {"enabled":False, "all_cases":False}

@app.post("/api/playtest/consent", include_in_schema=False)
def playtest_consent(req: PlaytestConsentReq):
    room = find_room(room_id=req.room_id)
    if not room or not _playtest_case_enabled(room["mystery"]["mystery_id"]):
        raise HTTPException(404,"Experimental session not found")
    if room.get("playtest_multiplayer") or room["state"]["solved"]:
        raise HTTPException(409,"Only active single-player sessions can opt in")
    expected=room.get("playtest_consent_key")
    if not expected or not secrets.compare_digest(req.consent_key,expected):
        raise HTTPException(403,"Only the room creator can enable sharing")
    sid=room.get("playtest_session")
    if not sid or playtest_store is None:
        raise HTTPException(503,"Transcript sharing is unavailable.")
    if room.get("playtest_consented"):
        raise HTTPException(409,"This session already opted in")
    try:
        token=playtest_store.consent(sid)
    except ValueError:
        raise HTTPException(409,"This session cannot enable transcript sharing") from None
    except Exception:
        raise HTTPException(503,"Transcript sharing is unavailable.") from None
    with ROOM_LOCK:
        room["playtest_consented"]=True
    return {"enabled":True,"deletion_token":token}

@app.post("/api/playtest/delete", include_in_schema=False)
def playtest_delete(req: PlaytestDeletionReq):
    if playtest_store is None:
        raise HTTPException(503,"Transcript deletion is temporarily unavailable")
    try:
        deleted=playtest_store.delete_receipt(req.deletion_token)
    except Exception:
        raise HTTPException(503,"Transcript deletion is temporarily unavailable") from None
    # Idempotent / non-enumerating: a reused token gets the same response.
    return {"deleted":True}

class FeedbackReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    room_id: str
    rating: int = Field(strict=True, ge=1, le=5)
    issue: Literal["none", "confusing_clues", "incorrect_answer", "spoiler", "other"] = "none"
    note: str = Field(default="", max_length=500)

# Curated causal fact chains. These are private server-side game rules, not
# additional mystery JSON fields or anything returned in public API responses.
# A complete set of affirmative answers is sufficient without retelling it.
CURATED_DISCOVERY_CHAINS = {
    "ms-001": [0, 1, 2, 3],  # victims, container, breakage, consequence
    "ms-002": [0, 1, 2, 3],  # stature, reach, object, action
    "ms-003": [0, 1, 2],     # balloon, danger, fatal escape
}

# Independent checks on the *player's actual words*, not the AI's indices.
# Each evidence item must have been affirmed in a question that explicitly
# tests it. Patterns are intentionally conservative to avoid false wins.
CURATED_DISCOVERY_CUES = {
    "ms-001": {
        0: (r"\b(fish|goldfish|aquatic|pet fish)\b",),
        1: (r"\b(bowl|aquarium|tank|container)\b",),
        2: (r"\b(broke|break|broken|shatter\w*|smash\w*|crack\w*)\b",
            r"\b(fishbowl|bowl|aquarium|tank|glass)\b"),
        3: (r"\b(die|died|dying|dead|death|suffocat\w*|without water|no water|out of water)\b",),
    },
    "ms-002": {
        0: (r"\b(short|shorter|small|little|height|not tall|too short)\b",),
        1: (r"\b(reach|touch|press|push|too short|not tall|unable|couldn't|cannot|can't)\b",
            r"\b(button|10th|tenth|top floor)\b"),
        2: (r"\b(umbrella|parasol)\b",),
        3: (r"\b(umbrella|parasol)\b",
            r"\b(reach|press|push|touch|tip|button|10th|tenth)\b"),
    },
    "ms-003": {
        0: (r"\b(balloon|airship|airborne|flying|in the air)\b",),
        1: (r"\b(altitude|descending|descend\w*|sinking|lose height|losing height|too heavy|weight|lighten\w*)\b",),
        2: (r"\b(jump\w*|fell|fall\w*|push\w*|thrown|throw\w*|drop\w*)\b",),
    },
}


def grounded_discovery_indices(mystery_id: str, question: str, candidate_indices, previous_confirmed):
    """Credit only explicit, affirmative, player-stated discoveries.

    The model's fact indices are suggestions, not proof. In particular, a
    model cannot mark 'umbrella' and 'uses it to press' as discovered from
    'Is the man short?'. Unreviewed cases do not use automatic completion.
    """
    cues = CURATED_DISCOVERY_CUES.get(mystery_id, {})
    grounded = set()
    for index in candidate_indices:
        requirements = cues.get(index)
        if not requirements:
            continue
        if all(re.search(pattern, question, flags=re.IGNORECASE) for pattern in requirements):
            grounded.add(index)
    # Allow natural follow-up pronouns after the player *actually* discovered
    # the object: "Was he using it to press the button?" should count too.
    if (mystery_id == "ms-002" and 3 in candidate_indices
            and 2 in previous_confirmed
            and re.search(r"\b(it|that|this|the object)\b", question, re.I)
            and re.search(r"\b(reach|press|push|touch|tip|button|10th|tenth)\b", question, re.I)):
        grounded.add(3)
    return grounded

@app.post("/api/create_room", response_model=RoomResp, response_model_exclude_none=True)
def create_room(req: CreateRoomReq):
    allowed, retry_after = request_limiter.allow_create()
    if not allowed:
        raise HTTPException(429, "Too many new games. Please try again shortly.",
                            headers={"Retry-After": str(retry_after)})
    if req.mystery_id not in BETA_ALL_CASE_IDS:
        analytics_recorder.error("create", "unknown_mystery", analytics_mode())
        raise HTTPException(404, "Mystery not found")
    try:
        m = load_mystery(req.mystery_id)
    except FileNotFoundError:
        analytics_recorder.error("create", "unknown_mystery", analytics_mode())
        raise HTTPException(404, "Mystery not found") from None
    except Exception:
        analytics_recorder.error("create", "internal", analytics_mode())
        raise HTTPException(503, "Could not start a game. Please try again.") from None
    with ROOM_LOCK:
        now = time.monotonic()
        _expire_idle_rooms(now)
        rid = uuid.uuid4().hex[:8]
        code = gen_code(set(CODE_MAP.keys()))
        ROOMS[rid] = {
            "id": rid,
            "mystery": m,
            "state": {
                "asked": 0,
                "hints_used": 0,
                "solved": False,
                "confirmed_true": set(),
                "confirmed_false": set(),
            },
            "forbidden": set(map(str.lower, m["forbidden_reveals"])),
            "code": code,
            "last_activity": now,
            "public_events": [],
            "next_public_seq": 1,
        }
        CODE_MAP[code] = rid
    # A storage outage must not block opening a published case.
    # Default review additionally requires the existing production flag.
    room=ROOMS[rid]
    if _playtest_case_enabled(m["mystery_id"]) and (
            playtest_store is not None or m["mystery_id"] in EXPERIMENTAL_IDS):
        room["playtest_session"]=None
        room["playtest_consent_key"]=secrets.token_urlsafe(32)
        room["playtest_ordinal"]=0
        room["playtest_consented"]=False
        room["playtest_multiplayer"]=False
        if playtest_store is not None:
            try:
                room["playtest_session"]=playtest_store.start(
                    m["mystery_id"],os.getenv("RENDER_GIT_COMMIT","preview-unknown")[:40])
            except Exception:
                pass
    deletion_token = None
    if (_all_case_collection_enabled() and req.transcript_capture == "default_notice_v1"
            and room.get("playtest_session") and playtest_store is not None):
        try:
            deletion_token = playtest_store.consent(room["playtest_session"], capture_basis="default_notice_v1")
            room["playtest_default_review"] = True
            room["playtest_consented"] = True  # legacy internal capture flag, not evidence of consent
        except Exception:
            # Capture fails closed; a storage failure never prevents play.
            pass
    analytics_recorder.start(ROOMS[rid], analytics_mode())
    return RoomResp(room_id=rid, room_code=code, premise=m["premise_public"], title=m["title"],
                    playtest_consent_key=room.get("playtest_consent_key"),
                    playtest_deletion_token=deletion_token)

@app.get("/api/join/{room_code}", response_model=JoinResp)
def join(room_code: str):
    code = room_code.strip().upper()
    room = find_room(room_code=code)
    if room is None:
        analytics_recorder.error("join", "unknown_room", analytics_mode(), http_status=404)
        raise HTTPException(404, "Room not found")
    m, st = room["mystery"], room["state"]
    # A shared room can contain other people's questions. Stop collecting
    # transcript text and purge any earlier opt-in recording before join.
    if _playtest_case_enabled(m["mystery_id"]):
        sid=room.get("playtest_session")
        if sid and playtest_store is not None:
            try:
                playtest_store.disable_transcript(sid)
            except Exception:
                raise HTTPException(503,"Could not safely join this experimental room") from None
        with ROOM_LOCK:
            room["playtest_multiplayer"]=True
            room["playtest_consented"]=False
    return JoinResp(
        room_id=room["id"],
        room_code=code,
        title=m["title"],
        premise=m["premise_public"],
        mystery_id=m["mystery_id"],
        solved=st["solved"]
    )

@app.get("/api/room_state/{room_code}")
def room_state(room_code: str):
    # Read-only polling does NOT renew the room inactivity deadline.
    room = find_room(room_code=room_code, touch=False)
    if room is None:
        raise HTTPException(404, "Room not found")
    with ROOM_LOCK:
        return public_snapshot(room)


def list_mysteries() -> List[dict]:
    mdir = (Path(__file__).resolve().parent / "mysteries")
    items = []
    for mid in sorted(BETA_ORIGINAL_CASE_IDS):
        with open(mdir / f"{mid}.json", "r", encoding="utf-8") as f:
            data = json.load(f)
            items.append({"id": data["mystery_id"], "title": data["title"],
                          "difficulty": data.get("metadata", {}).get("difficulty", "medium"),
                          "tags": data.get("metadata", {}).get("tags", [])})
    return items

@app.get("/api/mysteries")

def api_mysteries(include_premise: bool = False):
    items = list_mysteries()
    if include_premise:
        # The public story text is safe; solutions and private facts remain hidden.
        for item in items:
            item["premise"] = load_mystery(item["id"])["premise_public"]
    return items

@app.get("/api/experimental_mysteries", include_in_schema=False)
def api_experimental_mysteries(include_premise: bool = False):
    # Public premises are opt-in; canonical solutions stay server-side.
    cases = []
    for mid in sorted(EXPERIMENTAL_IDS):
        m = load_mystery(mid)
        item = {"id": mid, "title": m["title"],
                "difficulty": m.get("metadata", {}).get("difficulty", "medium"),
                "tags": ["experimental"]}
        if include_premise:
            item["premise"] = m["premise_public"]
        cases.append(item)
    return cases

def get_room_by_selector(room_id: str | None, room_code: str | None):
    return find_room(room_id=room_id, room_code=room_code)

@app.post("/api/feedback", status_code=201)
def submit_feedback(req: FeedbackReq):
    # Feedback requires a completed room; do not expose an admin/read API.
    room = find_room(room_id=req.room_id)
    if room is None:
        raise HTTPException(404, "Room not found")
    if not room["state"]["solved"]:
        raise HTTPException(409, "Finish the mystery before rating it")
    mid=room["mystery"]["mystery_id"]
    if _playtest_case_enabled(mid) and playtest_store is not None:
        sid=room.get("playtest_session")
        if not sid or playtest_store is None:
            raise HTTPException(503,"Durable experimental feedback is unavailable.")
        try:
            result=playtest_store.feedback(sid,req.rating,req.issue,req.note)
        except Exception:
            raise HTTPException(503,"Durable experimental feedback is unavailable.") from None
    else:
        try:
            result=feedback_store.submit(req.room_id,mid,req.rating,req.issue,req.note)
        except (sqlite3.Error,OSError):
            raise HTTPException(503,"Feedback temporarily unavailable") from None
    if result == "unsupported":
        raise HTTPException(422, "This feedback store accepts ratings and issue categories only")
    if result == "duplicate":
        raise HTTPException(409, "Feedback already submitted for this game")
    if result == "full":
        raise HTTPException(503, "Feedback temporarily unavailable")
    return {"status": "received"}


@app.post("/api/feedback/details")
def submit_feedback_details(req: FeedbackReq):
    """Optional written feedback after a saved star rating, at most once."""
    room = find_room(room_id=req.room_id)
    if room is None:
        raise HTTPException(404, "Room not found")
    if not room["state"]["solved"]:
        raise HTTPException(409, "Finish the mystery before rating it")
    if req.issue == "none" and not req.note.strip():
        raise HTTPException(422, "Provide feedback to submit")
    mid = room["mystery"]["mystery_id"]
    if _playtest_case_enabled(mid) and playtest_store is not None:
        sid = room.get("playtest_session")
        if not sid or playtest_store is None:
            raise HTTPException(503, "Feedback temporarily unavailable")
        try:
            result = playtest_store.feedback_details(sid,req.rating,req.issue,req.note)
        except Exception:
            raise HTTPException(503, "Feedback temporarily unavailable") from None
    else:
        try:
            result = feedback_store.add_details(req.room_id,req.rating,req.issue,req.note)
        except (sqlite3.Error,OSError):
            raise HTTPException(503, "Feedback temporarily unavailable") from None
    if result == "unsupported":
        raise HTTPException(422, "This feedback store accepts ratings and issue categories only")
    if result != "updated":
        raise HTTPException(409, "Rating required or feedback already submitted")
    return {"status": "received"}


@app.post("/api/hint", response_model=MsgResp)
def hint(req: MsgReq):
    room = get_room_by_selector(req.room_id, req.room_code)
    if not room:
        analytics_recorder.error("hint", "unknown_room", analytics_mode(), http_status=404)
        raise HTTPException(404, "Room not found")
    st = room["state"]; m = room["mystery"]
    hint_attempt = analytics_recorder.hint_requested(room, analytics_mode())
    i = st["hints_used"]
    if i < len(m["hints"]):
        st["hints_used"] += 1
        _playtest_hint(room)
        reply = f"Hint {st['hints_used']}: {m['hints'][i]}"
        _playtest_record(room,"hint","","hint",reply)
        analytics_recorder.hint_delivered(room, hint_attempt, st["hints_used"])
        with ROOM_LOCK:
            append_public(room, "hint", reply=reply)
    else:
        reply = "No more hints."
    return MsgResp(reply=reply, solved=st["solved"])

@app.post("/api/reveal", response_model=MsgResp)
def reveal(req: MsgReq):
    room = get_room_by_selector(req.room_id, req.room_code)
    if not room:
        analytics_recorder.error("reveal", "unknown_room", analytics_mode(), http_status=404)
        raise HTTPException(404, "Room not found")

    st = room["state"]
    m = room["mystery"]

    was_solved = st["solved"]
    # End the game (even if already solved, we still return the solution summary)
    st["solved"] = True
    analytics_recorder.revealed(room, analytics_mode(), was_solved)
    if not was_solved:
        with ROOM_LOCK:
            append_public(room, "revealed")
        _playtest_finish(room,"revealed")
    reply=f"🟥 Solution revealed: {m['solution_summary']}"
    if not was_solved:
        _playtest_record(room,"reveal","","revealed",reply)
    return MsgResp(reply=reply, solved=True)

@app.post("/api/private_guess", response_model=PrivateGuessResp)
def private_guess(req: PrivateGuessReq):
    """Only the requesting HTTP client receives feedback on the submitted guess.

    Ordinary /api/message traffic remains public; callers must explicitly use
    this endpoint for private guesses. No guess text is put in the room feed.
    """
    room = find_room(room_id=req.room_id)
    if room is None:
        raise HTTPException(404, "Room not found")
    with ROOM_LOCK:
        if room["state"]["solved"]:
            raise HTTPException(409, "This mystery has already ended")

    guess = req.guess.strip()
    if not guess:
        raise HTTPException(422, "Enter a solution guess")

    allowed, retry_after = request_limiter.allow_question(room["id"])
    if not allowed:
        raise HTTPException(429, "Too many questions. Please try again shortly.",
                            headers={"Retry-After": str(retry_after)})

    m = room["mystery"]
    # Classification is separate from public questioning: do not map any
    # guessed fact indices or write the guess into the shared question feed.
    prompt = (
        "You evaluate a private lateral-thinking mystery solution. "
        "Return ONLY moderator_decide with label Solved if the player's guess "
        "semantically matches the acceptable solution; otherwise label No. "
        "Do not reveal facts, the correct explanation, hints or nudges. "
        "Return empty fact_indices and short_explanation. "
        "The core mechanism and its consequence are sufficient. "
        "Do NOT demand incidental details, wording, specific names, surnames, "
        "or guessed backstory. A paraphrase that explains the public paradox "
        "counts as Solved. Never grade on similarity of wording. "
        "Minimum sufficient explanation: " + m.get("minimum_solution", m["solution_summary"]) +
        " Private acceptable solutions: " + json.dumps(m["acceptable_solutions"])
    )
    try:
        if analytics_mode() == "offline":
            # Deterministic local-preview fallback, not a semantic AI judge.
            correct = check_solution(guess, m["acceptable_solutions"])
        else:
            label, _, _ = classify_question(guess, prompt, client)
            correct = label == "Solved"
    except Exception:
        raise HTTPException(503, "Could not check your guess. Please retry.") from None

    with ROOM_LOCK:
        # A concurrent question, guess or reveal may have ended the game while
        # the moderator was processing. Never emit duplicate solve activity.
        if room["state"]["solved"] or ROOMS.get(room["id"]) is not room:
            raise HTTPException(409, "This mystery has already ended")
        if correct:
            room["state"]["solved"] = True
            append_public(room, "solved")
    reply=("Correct! You solved the mystery." if correct
           else "Not quite. Keep investigating.")
    _playtest_record(room,"private_guess",guess,"solved" if correct else "no",reply)
    if correct:
        _playtest_finish(room,"solved")

    return PrivateGuessResp(correct=correct, solved=correct, reply=reply)


@app.post("/api/message", response_model=QuestionMsgResp, response_model_exclude_none=True)
def message(req: MsgReq):
    room = get_room_by_selector(req.room_id, req.room_code)
    if not room:
        analytics_recorder.error("message", "unknown_room", analytics_mode(), http_status=404)
        raise HTTPException(404, "Room not found")
    m = room["mystery"]; st = room["state"]; forbidden = room["forbidden"]

    # facts are now objects: {"text": str, "required": bool, (optional) truth: bool}
    def fact_text(f):
        if isinstance(f, str):
            return f  # backwards compatibility if any old files remain
        return f.get("text", "")

    def is_required(f):
        if isinstance(f, str):
            return True
        return f.get("required", True)

    indexed_facts_lines = []
    for i, f in enumerate(m.get("facts", [])):
        tag = "req" if is_required(f) else "opt"
        indexed_facts_lines.append(f"{i}. ({tag}) {fact_text(f)}")
    indexed_facts_str = "\n".join(indexed_facts_lines)


    if st["solved"]:
        return MsgResp(reply="Game over. Create a new room.", solved=True)

    text = req.text.strip()
    if text.lower() in ("/premise","/rules","/help"):
        if text.lower()=="/premise":
            return MsgResp(reply=f"Premise: {m['premise_public']}", solved=False)
        return MsgResp(reply="Ask yes/no questions. I answer Yes/No/Irrelevant/Unknown. Use /hint. Propose a solution when ready.", solved=False)

    # if looks_like_hypothesis(text):
    #     solved = check_solution(text, m["acceptable_solutions"])
    #     if solved:
    #         st["solved"] = True
    #         return MsgResp(reply=f"Solved! {m['solution_summary']}", solved=True)
    #     return MsgResp(reply="No.", solved=False)

    # Question → LLM or stub
    system_prompt = f"""
    You are the Dark Stories Moderator. You privately know the solution and all private facts.

    Your job: respond to the player's input with a strict label and a tiny optional nudge.
    Never reveal forbidden nouns or any direct spoilers.

    Allowed labels (exactly one):
    - "Yes"
    - "No"
    - "Ask a Yes/No question"
    - "Irrelevant"
    - "Unknown"
    - "Solved"
    - "AlmostSolved"

    General rules:
    - The player should ask yes/no questions. 
    - If the question is a closed-ended, interrogative sentence designed to elicit a simple "yes" or "no" response, confirming or denying a statement - Answer with a "Yes" or "No".\n    - IMPORTANT: Judge the *meaning*, not exact words. "Two fish", "2 fish", and "two goldfish" all describe two fish. If a player identifies a broader category that is logically true, answer Yes even if a more specific term exists.\n    - Do not say No because a true guess is incomplete. Identify a correct fact with Yes; the player needs a separate full causal explanation to solve the case.\n    - Never contradict an already established true fact or the private facts. Interpret pronouns ("they", "the couple") in context.\n    - Confirm true partial facts with Yes; never reject a broader true category such as "two fish".
    - If a player names a central mechanism without explaining how it resolves the mystery, label AlmostSolved, not Solved.
    - Solved requires a coherent explanation linking the cause to the outcome, not merely the right object, device, actor, or setting.
    - The question mark does not by itself prevent solving, but question-form answers are confirmed through the separate Solve case step to prevent mistaken automatic endings.
    - Do not demand incidental details or precise authored wording.
    - If the question asked by player seeks more than just a "Yes" or "No", label "Ask a Yes/No question" and give a short nudge to rephrase.
    - If the question is about something unrelated to the mystery, label "Irrelevant".
    - If the question is related but cannot be determined from the facts, label "Unknown".
    - Do not output any other words as the primary label (no extra categories, no headings).

    Nudges:
    - Never output short_explanation for ANY label (empty string).
    - Never offer an unsolicited clue or mention a hidden mechanism, actor, device, location or solution direction.
    - Only explicitly requested /hint actions provide clues; those are handled separately outside this moderator.

    Hypotheses / solutions:
    - Solved: a genuinely complete causal account, preferably given as a proposed explanation.
    - AlmostSolved: the player correctly identifies the distinctive mechanism or most of the explanation, but has not explicitly connected cause and consequence.
    - Yes: a correct but isolated fact, not an explanation or a distinctive mechanism.
    - Never use AlmostSolved for speculative, incorrect, vague, or unrelated claims.
    - Use no unsolicited hints, even for AlmostSolved. The UI supplies a fixed spoiler-free invitation to explain.
    - If a true Yes/No question contains a full causal explanation, you may label Solved; the server will invite an explicit solution submission rather than auto-ending from the question.
    - An incorrect causal claim must not be treated as close merely because it mentions an important word.

    Fact mapping (critical for auto-solve):
    - Facts are listed below with indices.
    - When the player's input is a YES/NO QUESTION, return fact_indices: the indices of any facts the question directly tests.
    - Only include fact indices if the mapping is clear. Do not guess.
    - You may include multiple indices if one question tests multiple facts.
    - For "Ask a Yes/No question","Irrelevant", "AlmostSolved", and "Unknown", include only facts clearly tested, not inferred guesses.

    Forbidden nouns (must never appear in your output):
    {m["forbidden_reveals"]}

    Public premise (you may restate this only):
    {m["premise_public"]}

    Private facts (indexed; do not reveal forbidden nouns):
    {indexed_facts_str}

    Acceptable solutions (private; do not reveal them verbatim):
    {m["acceptable_solutions"]}

    Output format:
    Use the tool moderator_decide with:
    - label: one of the allowed labels (including AlmostSolved)
    - short_explanation: optional <=10-word nudge
    - fact_indices: optional list of integers (see Fact mapping)
    """

    # system_prompt = f"""
    # You are the Dark Stories Moderator. You privately know the solution and facts.
    # Rules:
    # - Only reveal the public premise.
    # - Answer strictly with: Yes / No / AskYesNo / Irrelevant / Unknown.
    # - Optionally add <=10 words as a nudge (no spoilers).
    # - For hypotheses, say 'Solved' only if matching acceptable solutions; otherwise 'No'.
    # - Hints only on '/hint'. Never reveal forbidden nouns.
    # - If the question cannot be answered with Yes or No, respond "AskYesNo" and a short nudge.
    # Premise (public): {m["premise_public"]}
    # Facts (private): {m["facts"]}
    # Acceptable solutions (private): {m["acceptable_solutions"]}
    # Forbidden nouns (private): {m["forbidden_reveals"]}
    # """

    allowed, retry_after = request_limiter.allow_question(room["id"])
    if not allowed:
        raise HTTPException(429, "Too many questions. Please try again shortly.",
                            headers={"Retry-After": str(retry_after)})
    question_attempt = analytics_recorder.question(room, analytics_mode())
    origins = []

    # Separate final-theory grading from ordinary factual Yes/No moderation.
    # A multi-clause explanation can be written as a question and must not
    # loop forever through an AlmostSolved answer.
    final_theory_checked = False

    def check_final_theory():
        nonlocal final_theory_checked
        if final_theory_checked or analytics_mode() != "ai":
            return None
        final_theory_checked = True
        solve_prompt = (
            "You are the Dark Stories final-theory judge. "
            "Return moderator_decide with label Solved when the player's theory "
            "correctly explains the central mechanism and its consequence; otherwise label No. "
            "Treat a full causal explanation phrased as a yes/no question as a solution attempt, "
            "not as a request for a simple Yes. Ignore minor spelling mistakes. "
            "A correct but concise explanation counts as solved. "
            "A concise explanation of the actual mechanism and its fatal "
            "consequence is sufficient; don't require incidental details. "
            "Judge meaning, not wording. Do not demand incidental plot details, "
            "named objects, former surnames or precise authored phrases. "
            "Return empty short_explanation and fact_indices. "
            "Minimum sufficient explanation: " +
            m.get("minimum_solution", m["solution_summary"]) +
            " Other valid paraphrases: " + json.dumps(m["acceptable_solutions"])
        )
        try:
            solution_label, _, _ = classify_question(
                text, solve_prompt, client, observe_origin=origins.append)
        except Exception:
            # An explicit Solve case action must not silently become a
            # misleading 'You're close' when the final judge is unavailable.
            if req.solution_attempt:
                raise HTTPException(503, "Could not check your solution right now. Please retry.") from None
            return None
        if solution_label != "Solved":
            return None
        with ROOM_LOCK:
            if st["solved"] or ROOMS.get(room["id"]) is not room:
                raise HTTPException(409, "This mystery has already ended")
            st["solved"] = True
            # Share only terminal status, never the player's theory.
            append_public(room, "solved")
        _playtest_record(room,"question",text,"solved",
                         "✅ Correct! You solved the mystery.")
        _playtest_finish(room,"solved")
        analytics_recorder.answered(
            room, question_attempt, "solved",
            origins[-1] if origins else "ai_tool",
            solve_method="moderator_label"
        )
        return QuestionMsgResp(
            reply="✅ Correct! You solved the mystery.",
            solved=True
        )

    # Evaluate obvious solution narratives before ordinary moderation.
    if req.solution_attempt or looks_like_complete_theory_attempt(text):
        result = check_final_theory()
        if result is not None:
            return result

    direct = direct_yes_fact_question(text, m)
    try:
        if direct is not None:
            label, fact_indices = direct
            nudge = ""
            origins.append("authored_fact_alias")
        else:
            label, nudge, fact_indices = classify_question(text, system_prompt, client, observe_origin=origins.append)
    except Exception as exc:
        from openai import APITimeoutError
        code = ("invalid_ai_output" if isinstance(exc, json.JSONDecodeError) else
                "ai_timeout" if isinstance(exc, APITimeoutError) else
                "ai_failure" if analytics_mode() == "ai" else "internal")
        analytics_recorder.error("message", code, analytics_mode(), room=room, attempt=question_attempt)
        # Never return upstream exception text (which may include private inputs).
        # Leave the game open so the player can retry.
        raise HTTPException(503, "The moderator is unavailable. Please try again.") from None
    response_origin = origins[-1] if origins else ("offline_stub" if analytics_mode() == "offline" else "ai_fallback")

    ALLOWED = {"Yes", "No", "AskYesNo", "Irrelevant", "Unknown", "AlmostSolved", "Solved"}

    # Only award an affirmative discovery if the player *actually asked*
    # about it. AI classifications can over-assign indices from the private
    # solution; those inferred details must NEVER complete the case.
    valid_indices = {
        index for index in fact_indices
        if type(index) is int and 0 <= index < len(m.get("facts", []))
    }
    if label == "No":
        st["confirmed_false"].update(valid_indices)
    elif label == "Yes":
        grounded = grounded_discovery_indices(
            m["mystery_id"], text, valid_indices, st["confirmed_true"]
        )
        if m["mystery_id"] in CURATED_DISCOVERY_CHAINS:
            st["confirmed_true"].update(grounded)
        else:
            st["confirmed_true"].update(valid_indices)

    # Some editorially reviewed cases identify the entire causal chain through
    # explicit fact indices. Once EVERY link has been affirmatively established
    # across the conversation, don't require the player to repeat it in prose.
    # Cases without this curated rubric retain the stricter final-theory judge.
    discovery_indices = CURATED_DISCOVERY_CHAINS.get(m["mystery_id"], [])
    discovery_indices_valid = (
        isinstance(discovery_indices, list)
        and len(discovery_indices) >= 2
        and all(type(index) is int and 0 <= index < len(m.get("facts", []))
                for index in discovery_indices)
    )
    if discovery_indices_valid and set(discovery_indices).issubset(st["confirmed_true"]):
        with ROOM_LOCK:
            if st["solved"] or ROOMS.get(room["id"]) is not room:
                raise HTTPException(409, "This mystery has already ended")
            st["solved"] = True
            append_public(room, "solved")
        reply = "✅ Correct! You solved the mystery."
        _playtest_record(room, "question", text, "solved", reply)
        _playtest_finish(room, "solved")
        analytics_recorder.answered(
            room, question_attempt, "solved", response_origin,
            solve_method="confirmed_discoveries"
        )
        return QuestionMsgResp(reply=reply, solved=True)

    required_idxs = {
        i for i, f in enumerate(m.get("facts", []))
        if is_required(f)
    }

    # For cases without a curated discovery chain, fact coverage only signals
    # progress; causal theories still use the independent semantic judge.
    facts_complete = bool(required_idxs and required_idxs.issubset(st["confirmed_true"]))

    invalid_label = label not in ALLOWED
    if invalid_label:
        label = "Unknown"

    # A general-moderator AlmostSolved/Solved result can reflect a full
    # explanation that escaped the lightweight syntax router. Check it once
    # with the independent semantic judge; never auto-solve from a partial
    # confirmation or from fact indices alone.
    # An isolated long factual question is still just a fact. Only try this
    # fallback for a plausible chain of events, never merely because the
    # ordinary moderator enthusiastically returned Solved or AlmostSolved.
    has_event_chain = len(text) >= 35 and any(
        conjunction in f" {text.lower()} " for conjunction in (" and ", " then ")
    )
    if has_event_chain and (label in {"Solved", "AlmostSolved"} or (label == "Yes" and facts_complete)):
        result = check_final_theory()
        if result is not None:
            return result

    # The ordinary question moderator cannot directly end the game.
    if label == "Solved":
        label = "AlmostSolved"

    if label == "AlmostSolved" or (label == "Yes" and facts_complete):
        st["almost_solved"] = True
        _playtest_record(room,"question",text,"almost_solved",
                         "Yes. You're close — keep investigating the missing link.")
        analytics_recorder.answered(room, question_attempt, "almost_solved", response_origin)
        # A near-solution may contain the twist; keep its text out of public
        # multiplayer feeds just as we do for the explicit private guess.
        return QuestionMsgResp(
            reply="Yes. You're close — keep investigating the missing link.",
            solved=False, almost_solved=True
        )

    if label == "AskYesNo":
        _playtest_record(room,"question",text,"ask_yes_no",
                         "Cannot answer. Please ask a yes/no question.")
        analytics_recorder.answered(room, question_attempt, "ask_yes_no", response_origin)
        base = "Cannot answer. Please ask a yes/no question."
        # Unsolicited nudges have caused spoilers; /hint is the only clue channel.
        with ROOM_LOCK:
            append_public(room, "question", question=text, reply="Ask a Yes/No question")
        return MsgResp(reply=base, solved=False)

    analytics_recorder.answered(room, question_attempt, label.lower(), response_origin)
    label = sanitize_output(label, forbidden)
    # Never surface model-generated nudges to players; even non-forbidden
    # wording can disclose the hidden solution by implication.
    nudge = ""

    st["asked"] += 1
    with ROOM_LOCK:
        append_public(room, "question", question=text, reply=label)
    out = ("Unknown. Please ask a yes/no question." if invalid_label else
           "Unknown. (offline mode)" if response_origin == "offline_stub" and label == "Unknown" else
           label)
    if response_origin == "authored_fact_alias" and label == "Yes":
        out = "Yes."
    stored_label = label.lower() if label.lower() in {
        "yes","no","unknown","irrelevant","almost_solved","solved"
    } else "unknown"
    _playtest_record(room,"question",text,stored_label,out)
    return MsgResp(reply=out, solved=st["solved"])

