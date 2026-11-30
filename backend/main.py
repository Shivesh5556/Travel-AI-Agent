"""
Ghumi Ghumi - the API.

Run it with:
    uvicorn main:app --reload

Then open http://127.0.0.1:8000/docs to poke at every endpoint without the
frontend. FastAPI builds that page automatically from the Pydantic models.

The one design decision worth explaining: POST /api/trips does NOT wait for
the plan. It saves the trip, starts the agent in the background and returns
an id immediately. The browser then opens /api/trips/{id}/stream and watches
the agent work live. If we made it wait, the user would stare at a spinner
for fifteen seconds with no idea whether it was working.
"""

import asyncio
import contextlib
import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from collections import defaultdict, deque

from pydantic import BaseModel, Field
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import cache
import config
import llm
import metrics
import monitor
import payments
import translate
from agent import events
from agent import editor, multicity
from agent.loop import finish_money, plan_trip
import calendar_export
import groups
import inspire
from database import get_session, init_db
from db_models import Alert, GroupExpense, GroupMember, GroupVote, SharedTrip, Trip, TripGroup
from schemas import (INTEREST_CHOICES, GroupExpenseIn, GroupJoin, GroupVoteIn, InspireIn,
                     MultiCityRequest,
                     TravelerDetails, TripDetail,
                     TripRequest, TripSummary)
from tools import geo


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs once when the server starts, and once when it stops."""
    config.validate_payment_config()
    await init_db()
    await _fail_stale_trips()
    await monitor.purge_old_trips()
    monitor.start()

    missing = config.missing_required_keys()
    if missing:
        print("\n" + "=" * 66)
        print("  GHUMI GHUMI IS RUNNING BUT CANNOT PLAN TRIPS YET")
        print("=" * 66)
        for item in missing:
            print(f"  MISSING  {item['key']}")
            print(f"           {item['what']}")
            print(f"           Get one: {item['where']}  ({item['cost']})")
        print("  Put them in backend/.env, then restart this server.")
        print("=" * 66 + "\n")
    else:
        # Ask Groq which models are live and lock one in before any request
        # arrives. Groq retires models often; this stops that breaking a demo.
        await llm.verify_model()
        print("[app] all required keys present. Config:", config.status())
        print("[app] planning with OpenStreetMap + Wikipedia + Wikivoyage + Wikidata + "
             "Geoapify (+ Ticketmaster if set), merged and deduplicated, so every plan "
             "is built from a wide pool of real places before the budget "
             "solver picks what fits.")
        if not config.CONTACT_CONFIGURED:
            print("[app] WARNING: NOMINATIM_CONTACT is not an email address. Wikipedia/Wikivoyage usually "
                  "answer 403 without a contact in the User-Agent, and plans lose two of "
                  "their best sources. Put your email in NOMINATIM_CONTACT in backend/.env.")
        if config.FOURSQUARE_LEGACY_KEY:
            print("[app] Foursquare is OFF: FOURSQUARE_API_KEY is an old 'fsq3' key. Foursquare "
                  "retired that API on 15 May 2026 and the new Places API refuses these keys "
                  "(HTTP 401). Create a Service API key in the Foursquare developer console, "
                  "or leave FOURSQUARE_API_KEY empty - it is optional.")
        elif config.FOURSQUARE_ENABLED:
            print("[app] Foursquare places also active as a bonus cross-check.")
        else:
            print("[app] Foursquare not configured (optional) - add "
                 "FOURSQUARE_API_KEY in .env for one more cross-check source.")

    yield
    monitor.stop()


async def _fail_stale_trips():
    """A trip still 'running' at startup was interrupted by a restart - its
    background task is gone. Mark it failed so the page shows a clear message
    instead of waiting forever."""
    from database import SessionLocal
    async with SessionLocal() as session:
        result = await session.execute(
            update(Trip).where(Trip.status == "running").values(
                status="failed",
                plan={"ok": False, "reason": "The server restarted while this trip was "
                                             "being planned. Please plan it again."}))
        await session.commit()
        if result.rowcount:
            print(f"[app] marked {result.rowcount} interrupted trip(s) as failed")


# ---------------------------------------------------------------------------
# Who is asking (anonymous) and how often
# ---------------------------------------------------------------------------

SESSION_COOKIE = "gg-session"
_SESSION_PATTERN = re.compile(r"^[a-f0-9]{64}$")
_recent_plans: dict[str, deque] = defaultdict(deque)
_rate_last_cleanup = 0.0
_running_plans: set[str] = set()
_creation_lock = asyncio.Lock()
_idempotency: dict[tuple[str, str], tuple[str, str, float]] = {}
IDEMPOTENCY_TTL_SECONDS = 3600
MAX_IDEMPOTENCY_ENTRIES = 4096


def _validate_origin(request: Request) -> None:
    """Reject cookie-authenticated writes from an unrelated browser origin."""
    origin = request.headers.get("origin")
    own_origin = str(request.base_url).rstrip("/")
    allowed = {item.strip() for item in config.CORS_ORIGINS}
    if origin and origin != own_origin and origin not in allowed:
        raise HTTPException(403, "This origin cannot modify trips")


def client_id(request: Request) -> str:
    """Private capability, issued in an HttpOnly cookie. Headers cannot forge it."""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        _validate_origin(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    if not _SESSION_PATTERN.fullmatch(token):
        raise HTTPException(401, "Start a browser session before accessing a trip")
    return hashlib.sha256(token.encode()).hexdigest()


def _require_owner(trip: Trip, owner: str) -> None:
    # Trips created before private sessions cannot be claimed through their URL.
    if not trip.owner_id or not secrets.compare_digest(trip.owner_id, owner):
        raise HTTPException(404, "No trip with that id")


def _rate_limit(key: str, limit: int | None = None) -> None:
    """Independent IP and session windows, bounded to recent callers."""
    global _rate_last_cleanup
    now = time.monotonic()
    if now - _rate_last_cleanup >= 60:
        for old_key, old_window in list(_recent_plans.items()):
            if not old_window or now - old_window[-1] > 3600:
                _recent_plans.pop(old_key, None)
        _rate_last_cleanup = now
    window = _recent_plans[key]
    while window and now - window[0] > 3600:
        window.popleft()
    limit = config.MAX_TRIPS_PER_HOUR if limit is None else limit
    if len(window) >= limit:
        retry = int(3600 - (now - window[0])) + 1
        raise HTTPException(429, "Too many requests. Please try again later.",
                            headers={"Retry-After": str(retry)})
    window.append(now)


def _limit_client(request: Request, owner: str, operation: str, limit: int) -> None:
    ip = request.client.host if request.client else "unknown"
    _rate_limit(f"{operation}:ip:{ip}", limit)
    _rate_limit(f"{operation}:session:{owner}", limit)


def _prune_idempotency() -> None:
    now = time.monotonic()
    for key, (_, _, expires) in list(_idempotency.items()):
        if expires <= now:
            _idempotency.pop(key, None)


def _require_admin(x_admin_token: str | None) -> None:
    if not config.ADMIN_TOKEN or not x_admin_token or not secrets.compare_digest(x_admin_token.encode(), config.ADMIN_TOKEN.encode()):
        raise HTTPException(403, "Admin token required")


app = FastAPI(
    title="Ghumi Ghumi",
    description="An agentic travel planner for India. FastAPI + React.",
    version="3.0.0",
    lifespan=lifespan,
)

# The React dev server runs on a different port, so the browser needs
# permission to call us. That is all CORS is.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Basics
# ---------------------------------------------------------------------------

@app.post("/api/session", tags=["meta"])
async def start_session(request: Request, response: Response):
    """Issue a private browser capability without exposing it to JavaScript."""
    _validate_origin(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    if not _SESSION_PATTERN.fullmatch(token):
        ip = request.client.host if request.client else "unknown"
        _rate_limit(f"session:ip:{ip}", 120)
        token = secrets.token_hex(32)
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax", path="/",
        secure=config.SESSION_COOKIE_SECURE or request.url.scheme == "https",
        max_age=config.SESSION_COOKIE_MAX_AGE,
    )
    return {"ready": True}


@app.get("/api/health", tags=["meta"])
async def health():
    """What is switched on. The frontend shows this in the footer."""
    status = config.status()
    status["model"] = llm.ACTIVE_MODEL if config.LLM_ENABLED else None
    return {"status": "ok", "config": status}


@app.get("/api/meta", tags=["meta"])
async def meta():
    status = config.status()
    status["model"] = llm.ACTIVE_MODEL if config.LLM_ENABLED else None
    return {
        "interests": INTEREST_CHOICES,
        "config": status,
        "note": ("This is an estimated planning budget. Hotel, train, bus and "
                 "return fares are estimates. Duffel test keys return demo "
                 "outbound inventory. Confirm availability with providers."),
    }


@app.get("/api/metrics", tags=["meta"])
async def get_metrics(x_admin_token: str | None = Header(default=None)):
    """How slow and how expensive this server has been since it started."""
    _require_admin(x_admin_token)
    data = metrics.summary()
    data["cache_hit_rate_percent"] = cache.hit_rate()
    data["cache"] = cache.STATS
    return data


class TranslateRequest(BaseModel):
    lang: str = "hi"
    texts: list[str] = Field(default_factory=list, max_length=300)


@app.post("/api/translate", tags=["meta"])
async def translate_texts(body: TranslateRequest, request: Request,
                          owner: str = Depends(client_id)):
    """
    Translate plan text (day descriptions, tips, warnings...) into another
    language. Returns the strings in the same order. Place names, numbers and
    rupee amounts are left alone. If the model is busy the English text comes
    back unchanged, so the page never breaks.
    """
    if body.lang not in translate.LANGUAGES:
        raise HTTPException(status_code=400, detail=f"Unsupported language '{body.lang}'")
    if any(len(t) > 1500 for t in body.texts) or sum(map(len, body.texts)) > config.MAX_TRANSLATION_CHARS:
        raise HTTPException(422, "Translation text exceeds the request size limit")
    _limit_client(request, owner, "translate", config.MAX_TRANSLATIONS_PER_HOUR)
    texts = body.texts
    translations, complete = await translate.translate_with_status(texts, body.lang)
    return {"lang": body.lang, "translations": translations, "complete": complete}


@app.get("/api/geo/search", tags=["meta"])
async def geo_search(q: str = ""):
    """
    Autocomplete for a city name.

    Returns several candidates rather than one guess, so the frontend can
    show a picker exactly when it matters: when two real places share a
    name (Goa in India vs Genoa in Italy, or India's several towns called
    Bilaspur). Used by the "Leaving from" / "Going to" fields.
    """
    results = await geo.search_candidates(q)
    return {"query": q, "results": results}


# ---------------------------------------------------------------------------
# Trips
# ---------------------------------------------------------------------------

def _to_summary(trip: Trip) -> dict:
    return {
        "id": trip.id,
        "source_city": trip.source_city,
        "destination_city": trip.destination_city,
        "start_date": trip.start_date,
        "end_date": trip.end_date,
        "travelers": trip.travelers,
        "budget_inr": trip.budget_inr,
        "status": trip.status,
        "fits_budget": trip.fits_budget,
        "total_cost_inr": trip.total_cost_inr,
        "created_at": trip.created_at.isoformat() if trip.created_at else "",
    }


@app.post("/api/trips", response_model=TripSummary, status_code=202, tags=["trips"])
async def create_trip(req: TripRequest, background: BackgroundTasks, request: Request,
                      session: AsyncSession = Depends(get_session),
                      owner: str = Depends(client_id),
                      idempotency_key: str | None = Header(default=None, min_length=8, max_length=128)):
    """
    Start planning a trip.

    Returns straight away with status "running". Watch /api/trips/{id}/stream
    to see it happen, then GET /api/trips/{id} for the finished plan.
    """
    return await _start_trip(req, background, request, session, owner, idempotency_key)


@app.post("/api/trips/multi", response_model=TripSummary, status_code=202, tags=["trips"])
async def create_multi_city_trip(req: MultiCityRequest, background: BackgroundTasks, request: Request,
                                 session: AsyncSession = Depends(get_session),
                                 owner: str = Depends(client_id),
                                 idempotency_key: str | None = Header(default=None, min_length=8,
                                                                      max_length=128)):
    """
    v33: plan 2-4 cities in a row on one budget (Delhi -> Agra -> Jaipur -> Delhi).
    Same flow as a single trip: watch /stream, then GET the trip.
    """
    return await _start_trip(req, background, request, session, owner, idempotency_key)


async def _start_trip(req, background: BackgroundTasks, request: Request, session: AsyncSession,
                      owner: str, idempotency_key: str | None):
    """Shared by single- and multi-city trips: same checks, limits and idempotency."""
    # Refuse rather than quietly plan with guessed data.
    missing = config.missing_required_keys()
    if missing:
        raise HTTPException(503, {
            "error": "setup_incomplete",
            "message": "Ghumi Ghumi needs API keys before it can plan a real trip.",
            "missing": missing,
        })

    fingerprint = hashlib.sha256(json.dumps(
        req.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()
    async with _creation_lock:
        _prune_idempotency()
        if idempotency_key:
            previous = _idempotency.get((owner, idempotency_key))
            if previous:
                previous_fingerprint, previous_id, _ = previous
                if fingerprint != previous_fingerprint:
                    raise HTTPException(409, "This idempotency key was used for a different trip")
                previous_trip = await session.get(Trip, previous_id)
                if previous_trip is None:
                    raise HTTPException(409, "That trip was deleted; submit with a new idempotency key")
                _require_owner(previous_trip, owner)
                return _to_summary(previous_trip)
        if len(_running_plans) >= config.MAX_CONCURRENT_PLANS:
            raise HTTPException(429, "The planner is busy. Please try again shortly.",
                                headers={"Retry-After": "10"})
        _limit_client(request, owner, "plan", config.MAX_TRIPS_PER_HOUR)

        multi = isinstance(req, MultiCityRequest)
        trip = Trip(
            owner_id=owner,
            source_city=req.source_city,
            destination_city=(" → ".join(s.city.split(",")[0] for s in req.stops)[:120]
                              if multi else req.destination_city),
            start_date=req.start_date.isoformat(),
            end_date=req.end_date.isoformat(),
            travelers=req.travelers,
            budget_inr=req.budget_inr,
            interests=req.interests,
            travel_style=req.travel_style,
            notes=req.notes,
            request=req.model_dump(mode="json"),
            status="running",
        )
        session.add(trip)
        await session.commit()
        await session.refresh(trip)

        _running_plans.add(trip.id)
        if idempotency_key:
            while len(_idempotency) >= MAX_IDEMPOTENCY_ENTRIES:
                _idempotency.pop(next(iter(_idempotency)))
            _idempotency[(owner, idempotency_key)] = (
                fingerprint, trip.id, time.monotonic() + IDEMPOTENCY_TTL_SECONDS)

        # Open the event stream BEFORE the background task starts, otherwise the
        # first few events can be emitted before anyone is listening.
        events.open_stream(trip.id)
        background.add_task(_run_agent, trip.id, req)

        return _to_summary(trip)


async def _run_agent(trip_id: str, req: TripRequest, edits: list | None = None,
                     post_ops: list | None = None):
    try:
        await _run_agent_work(trip_id, req, edits, post_ops)
    finally:
        _running_plans.discard(trip_id)


async def _run_agent_work(trip_id: str, req: TripRequest, edits: list | None = None,
                          post_ops: list | None = None):
    """Runs in the background. Saves whatever the agent produces.

    `edits` is the chat-edit history to keep on the new plan; `post_ops` are
    plan-level changes ("lighten day 2") asked for in the same message as a
    trip-level one ("and budget 40k") - they run on the NEW plan.
    """
    try:
        if isinstance(req, MultiCityRequest):
            plan = await multicity.plan_multi(trip_id, req)
        else:
            plan = await plan_trip(trip_id, req)
        status = "done" if plan.get("ok") else "failed"
        if edits:
            if post_ops and plan.get("ok"):
                done, refused = editor.apply_to_plan(plan, post_ops)
                finish_money(plan, req)
                edits[-1]["applied"] = edits[-1].get("applied", []) + done
                edits[-1]["refused"] = edits[-1].get("refused", []) + refused
            plan["edits"] = edits
    except Exception as e:
        print(f"[app] planning {trip_id} blew up: {type(e).__name__}: {e}")
        await events.emit(trip_id, "error", f"Planning failed: {e}", kind="warn")
        plan = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
        status = "failed"

    cost = metrics.cost_for_trip(trip_id)

    try:
        async with get_session_direct() as session:
            trip = await session.get(Trip, trip_id)
            if trip is None:
                return
            trip.plan = plan
            trip.trace = events.history(trip_id)
            trip.status = status
            trip.fits_budget = bool(plan.get("fits"))
            trip.total_cost_inr = int((plan.get("budget") or {}).get("total_inr", 0))
            trip.replan_rounds = len([a for a in plan.get("attempts", []) if not a.get("upgrade")])
            trip.plan_cost_inr = cost["cost_inr"]
            trip.plan_ms = (plan.get("meta") or {}).get("ms", 0.0)
            await session.commit()
    finally:
        # Only now is it safe to tell the frontend the stream is done - that
        # is its cue to fetch the trip, and the plan above must already be
        # committed by the time it does. The finally makes sure the stream
        # still closes (rather than hanging the browser) even if the save
        # itself failed.
        await events.close_stream(trip_id)


def get_session_direct():
    """Background tasks cannot use Depends(), so they open a session by hand."""
    from database import SessionLocal
    return SessionLocal()


# There is deliberately no "list all trips" endpoint: trips are view-once and
# belong to nobody's history. The browser deletes its trip when it is done
# with it (DELETE below) and monitor.purge_old_trips clears anything left over.


@app.get("/api/trips/{trip_id}", response_model=TripDetail, tags=["trips"])
async def get_trip(trip_id: str, session: AsyncSession = Depends(get_session),
                   owner: str = Depends(client_id)):
    result = await session.execute(
        select(Trip).where(Trip.id == trip_id).options(selectinload(Trip.alerts)))
    trip = result.scalar_one_or_none()

    if trip is None:
        raise HTTPException(404, "No trip with that id")

    _require_owner(trip, owner)
    data = _to_summary(trip)
    data.update({
        "interests": trip.interests or [],
        "travel_style": trip.travel_style or "balanced",
        "notes": trip.notes or "",
        "plan": trip.plan or {},
        "trace": trip.trace or [],
        "replan_rounds": trip.replan_rounds,
        "plan_cost_inr": trip.plan_cost_inr,
        "plan_ms": trip.plan_ms,
        "alerts": [{
            "id": a.id, "kind": a.kind, "severity": a.severity,
            "message": a.message, "suggestion": a.suggestion,
            "created_at": a.created_at.isoformat() if a.created_at else "",
        } for a in trip.alerts],
    })
    return data


@app.delete("/api/trips/{trip_id}", tags=["trips"])
async def delete_trip(trip_id: str, session: AsyncSession = Depends(get_session),
                      owner: str = Depends(client_id)):
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    await session.delete(trip)
    await session.commit()
    events.cleanup(trip_id)
    return {"deleted": trip_id}


# ---------------------------------------------------------------------------
# v32: change a plan by chatting
# ---------------------------------------------------------------------------
class EditRequest(BaseModel):
    message: str = Field(min_length=2, max_length=300)


EDIT_EXAMPLES = ["Make day 2 relaxed", "Budget 40k", "Add one more day", "Cheaper hotel",
                 "Swap day 1 and day 3", "Skip museums", "We are vegetarian"]


def _request_from_row(trip: Trip) -> dict:
    """Trips planned before v32 did not store their request; rebuild the basics."""
    return {"source_city": trip.source_city, "destination_city": trip.destination_city,
            "start_date": trip.start_date, "end_date": trip.end_date,
            "travelers": trip.travelers, "budget_inr": trip.budget_inr,
            "interests": trip.interests or [], "travel_style": trip.travel_style or "balanced",
            "notes": trip.notes or ""}


@app.post("/api/trips/{trip_id}/edit", tags=["trips"])
async def edit_trip(trip_id: str, body: EditRequest, background: BackgroundTasks,
                    request: Request, session: AsyncSession = Depends(get_session),
                    owner: str = Depends(client_id)):
    """
    Change a finished trip with one sentence ("make day 2 relaxed", "budget 40k").

    Plan-only changes are done straight away (mode "local"). Changes to the
    trip itself re-run the whole agent on the same trip id (mode "replan"):
    watch /stream exactly like a new trip.
    """
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if trip.status == "running" or trip_id in _running_plans:
        raise HTTPException(409, "This trip is still being planned. Try again when it is done.")
    _limit_client(request, owner, "edit", config.MAX_EDITS_PER_HOUR)

    if (trip.request or {}).get("stops") or (trip.plan or {}).get("multi_city"):
        raise HTTPException(422, "Changing a multi-city trip by chat is not supported yet. "
                                 "Plan it again from the form with the new cities or nights.")
    base_request = trip.request or _request_from_row(trip)
    plan = trip.plan or {}
    trip_text = (f"{base_request.get('source_city')} to {base_request.get('destination_city')}, "
                 f"{base_request.get('start_date')} to {base_request.get('end_date')}, "
                 f"{base_request.get('travelers')} traveller(s), budget Rs {base_request.get('budget_inr')}, "
                 f"style {base_request.get('travel_style')}")
    parsed = await editor.parse(body.message, plan, trip_text, trip_id)
    ops = parsed["ops"]
    if not ops:
        return JSONResponse(status_code=422, content={
            "detail": "I could not turn that into a change to this trip.",
            "examples": EDIT_EXAMPLES})

    entry = {"message": body.message, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "via": parsed["via"], "ops": ops}
    history = list(plan.get("edits") or [])[-19:]

    if editor.needs_replan(ops):
        missing = config.missing_required_keys()
        if missing:
            raise HTTPException(503, {"error": "setup_incomplete", "missing": missing,
                                      "message": "Ghumi Ghumi needs API keys before it can re-plan."})
        try:
            new_req, said = editor.apply_to_request(base_request, ops)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        async with _creation_lock:
            if len(_running_plans) >= config.MAX_CONCURRENT_PLANS:
                raise HTTPException(429, "The planner is busy. Please try again shortly.",
                                    headers={"Retry-After": "10"})
            post_ops = [o for o in ops if o["op"] in editor.PLAN_OPS]
            entry["applied"] = said
            trip.source_city = new_req.source_city
            trip.destination_city = new_req.destination_city
            trip.start_date = new_req.start_date.isoformat()
            trip.end_date = new_req.end_date.isoformat()
            trip.travelers = new_req.travelers
            trip.budget_inr = new_req.budget_inr
            trip.interests = new_req.interests
            trip.travel_style = new_req.travel_style
            trip.notes = new_req.notes
            trip.request = new_req.model_dump(mode="json")
            trip.status = "running"
            trip.trace = []
            # An edited trip is a fresh trip: restart the TRIP_TTL_HOURS clock.
            from db_models import now as _now
            trip.created_at = _now()
            await session.commit()
            _running_plans.add(trip.id)
            events.cleanup(trip.id)
            events.open_stream(trip.id)
            background.add_task(_run_agent, trip.id, new_req, history + [entry], post_ops)
        return {"mode": "replan", "applied": said, "refused": [], "via": parsed["via"],
                "trip": _to_summary(trip)}

    if not plan.get("days"):
        raise HTTPException(422, "There is no day plan to change yet. Try changing the budget or dates.")
    from copy import deepcopy
    new_plan = deepcopy(plan)
    done, refused = editor.apply_to_plan(new_plan, ops)
    if done:
        try:
            req = TripRequest(**base_request)
        except Exception:
            req = None
        if req is not None:
            finish_money(new_plan, req)
        from agent import critic
        new_plan["issues"] = [i for i in critic.rule_checks(new_plan, trip_text, trip.destination_city)
                              if i.get("for_traveller")]
        entry.update(applied=done, refused=refused)
        new_plan["edits"] = history + [entry]
        trip.plan = new_plan
        trip.fits_budget = bool(new_plan.get("fits"))
        trip.total_cost_inr = int((new_plan.get("budget") or {}).get("total_inr", 0))
        await session.commit()
    return {"mode": "local", "applied": done, "refused": refused, "via": parsed["via"],
            "trip": _to_summary(trip)}


# ---------------------------------------------------------------------------
# v32: share links and calendar files
# ---------------------------------------------------------------------------
# What a shared copy keeps. Left out: the notes and what we read from them
# ("preferences"), chat edits, agent internals - those can be personal.
SHARED_PLAN_KEYS = ("ok", "destination", "transport", "stay", "budget", "weather", "days",
                    "tips", "total_km", "fits", "issues", "tickets", "season",
                    "recommendation_summary", "savings_note",
                    # v33 multi-city
                    "multi_city", "route", "legs", "return_home")
PRIVATE_PLAN_KEYS = ("preferences", "edits", "meta", "attempts")


def _public_plan(plan: dict) -> dict:
    """What a share link or group link may show: no notes, no edits, no internals."""
    snapshot = {k: plan[k] for k in SHARED_PLAN_KEYS if k in plan}
    if snapshot.get("legs"):
        snapshot["legs"] = [
            {**leg, "plan": {k: v for k, v in (leg.get("plan") or {}).items()
                             if k not in PRIVATE_PLAN_KEYS}}
            for leg in snapshot["legs"]]
    return snapshot


def _share_url(request: Request, token: str) -> str:
    base = config.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return f"{base}/?share={token}"


async def _live_share(session: AsyncSession, token: str) -> SharedTrip:
    from db_models import now as _now
    shared = await session.get(SharedTrip, token)
    expires = shared.expires_at if shared else None
    if expires is not None and expires.tzinfo is None:          # SQLite drops the zone
        from datetime import timezone as _tz
        expires = expires.replace(tzinfo=_tz.utc)
    if shared is None or expires <= _now():
        raise HTTPException(404, "This share link has expired or does not exist")
    return shared


@app.post("/api/trips/{trip_id}/share", tags=["share"])
async def share_trip(trip_id: str, request: Request, session: AsyncSession = Depends(get_session),
                     owner: str = Depends(client_id)):
    """Make a read-only copy of a finished plan, behind an unguessable link."""
    from datetime import timedelta as _td
    from db_models import now as _now
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if trip.status != "done" or not (trip.plan or {}).get("ok"):
        raise HTTPException(409, "Only a finished plan can be shared")
    _limit_client(request, owner, "share", config.MAX_SHARES_PER_HOUR)

    snapshot = _public_plan(trip.plan)
    summary = {"source_city": trip.source_city, "destination_city": trip.destination_city,
               "start_date": trip.start_date, "end_date": trip.end_date,
               "travelers": trip.travelers, "budget_inr": trip.budget_inr}
    # Sharing the same plan twice gives the same link.
    existing = (await session.execute(
        select(SharedTrip).where(SharedTrip.trip_id == trip_id, SharedTrip.expires_at > _now())
    )).scalars().all()
    shared = next((s for s in existing if s.plan == snapshot and s.summary == summary), None)
    if shared is None:
        shared = SharedTrip(trip_id=trip_id, plan=snapshot, summary=summary,
                            expires_at=_now() + _td(days=config.SHARE_TTL_DAYS))
        session.add(shared)
        await session.commit()
        await session.refresh(shared)
    return {"token": shared.token, "url": _share_url(request, shared.token),
            "expires_at": shared.expires_at.isoformat()}


@app.get("/api/shared/{token}", tags=["share"])
async def get_shared(token: str, session: AsyncSession = Depends(get_session)):
    """Anyone with the link can read it. No session needed - that is the point."""
    if not re.fullmatch(r"[A-Za-z0-9_\-]{16,40}", token):
        raise HTTPException(404, "This share link has expired or does not exist")
    shared = await _live_share(session, token)
    return {"token": shared.token, **shared.summary, "plan": shared.plan,
            "expires_at": shared.expires_at.isoformat(), "read_only": True}


def _ics_response(plan: dict, city: str, uid: str, url: str = "") -> Response:
    body = calendar_export.build_ics(plan, city, uid, url)
    name = re.sub(r"[^a-z0-9]+", "-", (city or "trip").split(",")[0].lower()).strip("-") or "trip"
    return Response(body, media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="ghumi-ghumi-{name}.ics"',
                             "Cache-Control": "no-store"})


@app.get("/api/trips/{trip_id}/calendar.ics", tags=["share"])
async def trip_calendar(trip_id: str, session: AsyncSession = Depends(get_session),
                        owner: str = Depends(client_id)):
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if not (trip.plan or {}).get("days"):
        raise HTTPException(409, "This trip has no day plan yet")
    return _ics_response(trip.plan, trip.destination_city, trip.id)


@app.get("/api/shared/{token}/calendar.ics", tags=["share"])
async def shared_calendar(token: str, request: Request, session: AsyncSession = Depends(get_session)):
    if not re.fullmatch(r"[A-Za-z0-9_\-]{16,40}", token):
        raise HTTPException(404, "This share link has expired or does not exist")
    shared = await _live_share(session, token)
    return _ics_response(shared.plan, shared.summary.get("destination_city", ""), token,
                         _share_url(request, token))


# ---------------------------------------------------------------------------
# v33: group trips - vote on stops, split expenses, compare with the plan
# ---------------------------------------------------------------------------
TOKEN_RE = r"[A-Za-z0-9_\-]{16,40}"


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _aware(moment):
    from datetime import timezone as _tz
    return moment.replace(tzinfo=_tz.utc) if moment is not None and moment.tzinfo is None else moment


async def _live_group(session: AsyncSession, token: str) -> TripGroup:
    from db_models import now as _now
    if not re.fullmatch(TOKEN_RE, token or ""):
        raise HTTPException(404, "This group link has expired or does not exist")
    group = await session.get(TripGroup, token)
    if group is None or _aware(group.expires_at) <= _now():
        raise HTTPException(404, "This group link has expired or does not exist")
    return group


async def _group_member(session: AsyncSession, group: TripGroup, key: str | None) -> GroupMember | None:
    if not key or len(key) > 100:
        return None
    member = (await session.execute(select(GroupMember).where(
        GroupMember.group_token == group.token, GroupMember.key_hash == _hash_key(key)))).scalar_one_or_none()
    return member


async def _require_member(session, group, key) -> GroupMember:
    member = await _group_member(session, group, key)
    if member is None:
        raise HTTPException(401, "Join the group first (your name is enough)")
    return member


def _group_url(request: Request, token: str) -> str:
    base = config.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return f"{base}/?group={token}"


@app.post("/api/trips/{trip_id}/group", tags=["groups"])
async def start_group(trip_id: str, request: Request, session: AsyncSession = Depends(get_session),
                      owner: str = Depends(client_id)):
    """
    Turn a finished plan into a group trip: one link for everyone, to vote on
    the stops and log what they spend. Calling it again refreshes the plan the
    group sees (votes and expenses are kept).
    """
    from datetime import timedelta as _td
    from db_models import now as _now
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if trip.status != "done" or not (trip.plan or {}).get("ok"):
        raise HTTPException(409, "Only a finished plan can become a group trip")
    _limit_client(request, owner, "share", config.MAX_SHARES_PER_HOUR)
    summary = {"source_city": trip.source_city, "destination_city": trip.destination_city,
               "start_date": trip.start_date, "end_date": trip.end_date,
               "travelers": trip.travelers, "budget_inr": trip.budget_inr,
               "interests": trip.interests or [], "travel_style": trip.travel_style,
               "request": {k: v for k, v in (trip.request or {}).items() if k != "notes"}}
    group = (await session.execute(select(TripGroup).where(
        TripGroup.trip_id == trip_id, TripGroup.expires_at > _now()))).scalars().first()
    if group is None:
        group = TripGroup(trip_id=trip_id, expires_at=_now() + _td(days=config.GROUP_TTL_DAYS))
        session.add(group)
    group.plan = _public_plan(trip.plan)
    group.summary = summary
    await session.commit()
    await session.refresh(group)
    return {"token": group.token, "url": _group_url(request, group.token),
            "expires_at": _aware(group.expires_at).isoformat()}


@app.get("/api/groups/{token}", tags=["groups"])
async def get_group(token: str, session: AsyncSession = Depends(get_session),
                    x_member_key: str | None = Header(default=None)):
    """Everything the group page shows. Anyone with the link can read it."""
    group = await _live_group(session, token)
    me = await _group_member(session, group, x_member_key)
    members = (await session.execute(select(GroupMember).where(
        GroupMember.group_token == token).order_by(GroupMember.created_at))).scalars().all()
    names = {m.id: m.name for m in members}
    votes = [{"member_id": v.member_id, "stop_key": v.stop_key, "value": v.value}
             for v in (await session.execute(select(GroupVote).where(
                 GroupVote.group_token == token))).scalars().all()]
    expenses = [{"id": e.id, "payer_id": e.payer_id, "payer": names.get(e.payer_id, "?"),
                 "amount_inr": e.amount_inr, "category": e.category, "note": e.note,
                 "split_ids": e.split_ids or [], "at": _aware(e.created_at).isoformat(),
                 "mine": bool(me and e.created_by == me.id)}
                for e in (await session.execute(select(GroupExpense).where(
                    GroupExpense.group_token == token).order_by(GroupExpense.created_at))).scalars().all()]

    stops = groups.plan_stops(group.plan)
    summary = groups.vote_summary(votes, me.id if me else None)
    for stop in stops:
        stop["votes"] = summary.get(stop["key"], {"up": 0, "down": 0, "mine": 0})
    balance = groups.balances(expenses, list(names))
    return {
        "token": token, **{k: v for k, v in group.summary.items() if k != "request"},
        "plan": group.plan, "expires_at": _aware(group.expires_at).isoformat(), "read_only": True,
        "members": [{"id": m.id, "name": m.name} for m in members],
        "me": me.id if me else None,
        "stops": stops,
        "group_notes": groups.group_notes(stops, summary, len(members)),
        "expenses": expenses,
        "categories": list(groups.CATEGORIES),
        "balances": [{"member_id": m, "name": names[m], "balance_inr": v} for m, v in balance.items()],
        "settle_up": [{**pay, "from_name": names.get(pay["from"], "?"), "to_name": names.get(pay["to"], "?")}
                      for pay in groups.settle_up(balance)],
        "spent_vs_plan": groups.spent_vs_plan(expenses, group.plan.get("budget")),
        "total_spent_inr": sum(e["amount_inr"] for e in expenses),
        "planned_total_inr": int((group.plan.get("budget") or {}).get("total_inr", 0)),
        "request": group.summary.get("request") or {},
    }


@app.post("/api/groups/{token}/members", tags=["groups"])
async def join_group(token: str, body: GroupJoin, request: Request,
                     session: AsyncSession = Depends(get_session), owner: str = Depends(client_id)):
    """Join with just a name. The answer holds your private member key: keep it."""
    group = await _live_group(session, token)
    _limit_client(request, owner, "group", config.MAX_GROUP_ACTIONS_PER_HOUR)
    members = (await session.execute(select(GroupMember).where(
        GroupMember.group_token == token))).scalars().all()
    if len(members) >= groups.MAX_MEMBERS:
        raise HTTPException(409, f"A group can have at most {groups.MAX_MEMBERS} members")
    if any(m.name.casefold() == body.name.casefold() for m in members):
        raise HTTPException(409, "Someone in the group already uses that name - add an initial")
    key = secrets.token_urlsafe(24)
    member = GroupMember(group_token=token, name=body.name, key_hash=_hash_key(key))
    session.add(member)
    await session.commit()
    return {"member_id": member.id, "member_key": key, "name": member.name}


@app.post("/api/groups/{token}/votes", tags=["groups"])
async def vote(token: str, body: GroupVoteIn, request: Request,
               session: AsyncSession = Depends(get_session), owner: str = Depends(client_id),
               x_member_key: str | None = Header(default=None)):
    group = await _live_group(session, token)
    member = await _require_member(session, group, x_member_key)
    _limit_client(request, owner, "group", config.MAX_GROUP_ACTIONS_PER_HOUR)
    if body.stop_key not in {s["key"] for s in groups.plan_stops(group.plan)}:
        raise HTTPException(422, "That stop is not in this plan")
    existing = (await session.execute(select(GroupVote).where(
        GroupVote.group_token == token, GroupVote.member_id == member.id,
        GroupVote.stop_key == body.stop_key))).scalar_one_or_none()
    if body.value == 0:
        if existing:
            await session.delete(existing)
    elif existing:
        existing.value = body.value
    else:
        session.add(GroupVote(group_token=token, member_id=member.id,
                              stop_key=body.stop_key, value=body.value))
    await session.commit()
    return {"ok": True}


@app.post("/api/groups/{token}/expenses", tags=["groups"])
async def add_expense(token: str, body: GroupExpenseIn, request: Request,
                      session: AsyncSession = Depends(get_session), owner: str = Depends(client_id),
                      x_member_key: str | None = Header(default=None)):
    group = await _live_group(session, token)
    member = await _require_member(session, group, x_member_key)
    _limit_client(request, owner, "group", config.MAX_GROUP_ACTIONS_PER_HOUR)
    if body.category not in groups.CATEGORIES:
        raise HTTPException(422, f"category must be one of {list(groups.CATEGORIES)}")
    member_ids = set((await session.execute(select(GroupMember.id).where(
        GroupMember.group_token == token))).scalars().all())
    split = list(dict.fromkeys(body.split_ids)) or sorted(member_ids)
    if body.payer_id not in member_ids or not set(split) <= member_ids:
        raise HTTPException(422, "The payer and everyone sharing must be group members")
    count = len((await session.execute(select(GroupExpense.id).where(
        GroupExpense.group_token == token))).scalars().all())
    if count >= groups.MAX_EXPENSES:
        raise HTTPException(409, f"A group can log at most {groups.MAX_EXPENSES} expenses")
    expense = GroupExpense(group_token=token, payer_id=body.payer_id, created_by=member.id,
                           amount_inr=body.amount_inr, category=body.category,
                           note=" ".join(body.note.split()), split_ids=split)
    session.add(expense)
    await session.commit()
    return {"id": expense.id}


@app.delete("/api/groups/{token}/expenses/{expense_id}", tags=["groups"])
async def delete_expense(token: str, expense_id: str, request: Request,
                         session: AsyncSession = Depends(get_session), owner: str = Depends(client_id),
                         x_member_key: str | None = Header(default=None)):
    group = await _live_group(session, token)
    member = await _require_member(session, group, x_member_key)
    _limit_client(request, owner, "group", config.MAX_GROUP_ACTIONS_PER_HOUR)
    expense = await session.get(GroupExpense, expense_id)
    if expense is None or expense.group_token != token:
        raise HTTPException(404, "No such expense")
    if expense.created_by != member.id:
        raise HTTPException(403, "Only the person who added an expense can remove it")
    await session.delete(expense)
    await session.commit()
    return {"ok": True}


@app.post("/api/inspire", tags=["trips"])
async def inspire_from_reel(body: InspireIn, request: Request, owner: str = Depends(client_id)):
    """
    v33: read an Instagram Reel / YouTube link or a pasted caption and return
    the destination and named places, ready to fill in the trip form.
    """
    if not (body.url or (body.text or "").strip()):
        raise HTTPException(422, "Paste a Reel link or its caption.")
    _limit_client(request, owner, "inspire", config.MAX_INSPIRE_PER_HOUR)
    try:
        return await inspire.inspire(body.url, body.text)
    except inspire.InspireError as e:
        raise HTTPException(422, str(e)) from e


@app.get("/api/trips/{trip_id}/stream", tags=["trips"])
async def stream_trip(trip_id: str, session: AsyncSession = Depends(get_session),
                      owner: str = Depends(client_id)):
    """
    Server-Sent Events: the live agent trace.

    In the browser this is just:
        const source = new EventSource("/api/trips/abc123/stream");
        source.onmessage = (e) => console.log(JSON.parse(e.data));

    v24: a trip that is already finished (a share link, "My trips", a page
    refresh, or anything after a server restart) gets its saved trace plus the
    end marker straight away. v23 opened a fresh, empty queue and waited for
    an end marker that had already been consumed - the page spun forever.
    """
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if trip.status != "running":
        saved = list(trip.trace or [])

        async def finished():
            for past in saved:
                yield events.format_sse(past)
            yield events.format_sse({"seq": -1, "step": "__end__", "message": "",
                                     "kind": "done", "data": {}, "at": time.time()})

        return StreamingResponse(finished(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    queue = events.subscribe(trip_id)

    async def generate():
        # Replay anything that already happened, so a refresh does not lose
        # the earlier steps.
        for past in events.history(trip_id):
            yield events.format_sse(past)

        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
            except asyncio.TimeoutError:
                # A comment line keeps the connection alive through proxies.
                yield ": keep-alive\n\n"
                continue

            if event.get("step") == "__end__":
                yield events.format_sse(event)
                break

            yield events.format_sse(event)

    async def generate_and_unsubscribe():
        try:
            async for chunk in generate():
                yield chunk
        finally:
            events.unsubscribe(trip_id, queue)

    return StreamingResponse(
        generate_and_unsubscribe(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Monitoring
# ---------------------------------------------------------------------------

@app.post("/api/monitor/run", tags=["monitor"])
async def run_monitor_now(request: Request, trip_id: str | None = None,
                          x_admin_token: str | None = Header(default=None),
                          session: AsyncSession = Depends(get_session),
                          owner: str = Depends(client_id)):
    """
    Force the background monitor to run right now - for one trip (what the
    "Re-check this trip" button does) or, with the admin token when one is
    configured, for every trip.

    It normally runs every 30 minutes, which is useless in a live demo. Press
    this button instead of waiting.
    """
    if not trip_id:
        _require_admin(x_admin_token)
    else:
        trip = await session.get(Trip, trip_id)
        if trip is None:
            raise HTTPException(404, "No trip with that id")
        _require_owner(trip, owner)
    _limit_client(request, owner, "monitor", config.MAX_MONITOR_RUNS_PER_HOUR)
    # Also un-blacklist any map server we gave up on. Pressing this button
    # after a failed plan is the natural "try again properly" action.
    from tools import webclient
    webclient.reset_mirrors()

    created = await monitor.run_once(trip_id)
    return {"alerts_created": created, "map_servers_reset": True}


# ---------------------------------------------------------------------------
# Checkout (Razorpay TEST MODE - no real money, ever)
# ---------------------------------------------------------------------------

@app.post("/api/trips/{trip_id}/checkout", tags=["checkout"])
async def start_checkout(trip_id: str, traveler: TravelerDetails,
                         session: AsyncSession = Depends(get_session),
                         owner: str = Depends(client_id)):
    """Create a Razorpay test order for the planned trip."""
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")
    _require_owner(trip, owner)
    if trip.status != "done":
        raise HTTPException(400, "This trip has not finished planning yet")
    if not config.PAYMENTS_ENABLED:
        raise HTTPException(400, "Checkout is off. Add RAZORPAY_KEY_ID and "
                                 "RAZORPAY_KEY_SECRET to backend/.env to switch it on.")

    amount = trip.total_cost_inr or (trip.plan.get("budget") or {}).get("total_inr", 0)
    if amount <= 0:
        raise HTTPException(400, "This trip has no cost to pay")

    try:
        order = await payments.create_order(amount_inr=amount, receipt=trip_id)
    except payments.PaymentsNotConfigured as e:
        raise HTTPException(400, str(e))

    plan = dict(trip.plan or {})
    plan["checkout"] = {
        "order_id": order["id"],
        "amount_inr": amount,
        "traveler": traveler.model_dump(),
    }
    trip.plan = plan
    await session.commit()

    return {
        "order_id": order["id"],
        "amount_paise": order["amount"],
        "amount_inr": amount,
        "key_id": config.RAZORPAY_KEY_ID,
        "test_mode": True,
    }


@app.post("/api/trips/{trip_id}/verify", tags=["checkout"])
async def verify_payment(trip_id: str, body: dict,
                         session: AsyncSession = Depends(get_session),
                         owner: str = Depends(client_id)):
    """
    Razorpay's widget calls back with three values. We check the signature
    ourselves before believing any of it.
    """
    trip = await session.get(Trip, trip_id)
    if trip is None:
        raise HTTPException(404, "No trip with that id")

    _require_owner(trip, owner)
    plan = dict(trip.plan or {})
    checkout = plan.get("checkout") or {}

    order_id = body.get("razorpay_order_id")
    payment_id = body.get("razorpay_payment_id")
    signature = body.get("razorpay_signature")

    if order_id != checkout.get("order_id"):
        raise HTTPException(400, "That order id does not belong to this trip")

    if not payments.verify_signature(order_id, payment_id, signature):
        raise HTTPException(400, "Signature check failed - this payment is not genuine")

    plan["booking"] = {
        "pnr": payments.make_pnr(trip_id, payment_id),   # a demo reference, NOT a railway PNR
        "payment_id": payment_id,
        "paid_inr": checkout.get("amount_inr", 0),
        "traveler": checkout.get("traveler", {}),
        "test_mode": True,
        "disclaimer": ("DEMO ONLY: created with Razorpay test keys. No money moved, and no "
                       "train, flight or hotel has been reserved - book those with the "
                       "providers directly. This reference is not a PNR."),
    }
    trip.plan = plan
    await session.commit()

    return plan["booking"]


# ---------------------------------------------------------------------------
# The website itself (production / Render)
#
# In development Vite serves the React app on :5173 and proxies /api here.
# In production `npm run build` writes frontend/dist, and this one FastAPI
# process serves BOTH the API and the site - one free Render service, same
# origin, no CORS. Declared last so every /api route above wins.
# ---------------------------------------------------------------------------

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

if FRONTEND_DIST.is_dir():
    if (FRONTEND_DIST / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def website(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(404, "No such API route")
        candidate = (FRONTEND_DIST / full_path).resolve()
        if full_path and candidate.is_file() and FRONTEND_DIST in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")

