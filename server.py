from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256
from http.client import HTTPException
import json
from os import environ
from secrets import choice
from secrets import token_hex
from threading import Event, Lock, Thread
import time
from time import monotonic
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from random import sample, shuffle
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, render_template_string, request, session, url_for
from markupsafe import Markup
from sqlalchemy.exc import SQLAlchemyError

from app.database import db
from app.run_tables import load_study_configuration, persist_raw_events, persist_unfinished_raw_events, register_run_table_commands
from app.raw_exports import register_raw_export_command
from city_candidates import CANDIDATE_CITIES

app = Flask(__name__, template_folder="app/templates", static_folder="app/static")
app.config.update(
    TURNSTILE_ENABLED=environ.get("TURNSTILE_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
    TURNSTILE_SITE_KEY=environ.get("TURNSTILE_SITE_KEY", "").strip(),
    TURNSTILE_SECRET_KEY=environ.get("TURNSTILE_SECRET_KEY", "").strip(),
    TURNSTILE_HOSTNAMES=tuple(sorted({
        host.strip() for host in environ.get("TURNSTILE_HOSTNAMES", "").split(",") if host.strip()
    })),
    FLASK_SECRET_KEY=environ.get("FLASK_SECRET_KEY", "").strip(),
    PROLIFIC_COMPLETION_URL=environ.get("PROLIFIC_COMPLETION_URL", "https://www.prolific.com/").strip(),
    STUDY_RUN_ID=environ.get("STUDY_RUN_ID", "test").strip().lower() or "test",
    SQLALCHEMY_DATABASE_URI=environ.get("STUDY_DATABASE_URL", "sqlite:///:memory:"),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    TIMEOUT_SWEEPER_ENABLED=True,
)
# Load one validated configuration for both runtime behavior and the metadata initializer.
STUDY_CONFIG_PATH = Path(environ.get(
    "STUDY_CONFIG_PATH",
    Path(__file__).resolve().parent / "config" / "study_test.json",
))
STUDY_CONFIGURATION = load_study_configuration(STUDY_CONFIG_PATH)
# Bind Flask-SQLAlchemy after configuring the app; run tables are created explicitly during deployment and tests.
db.init_app(app)
register_run_table_commands(app)
register_raw_export_command(app)
# A generated development key must never count as a configured verification key.
app.config["SECRET_KEY"] = app.config["FLASK_SECRET_KEY"] or (
    None if app.config["TURNSTILE_ENABLED"] else token_hex(32)
)
rooms = {}
rooms_lock = Lock()
_timeout_sweeper_started = False
_timeout_sweeper_wait = Event()
# Private eligible answers and room associations share rooms_lock. Never serialize
# these records into a browser session, template, or API response.
screening_submissions = {}
# Keep page timing outside the signed browser cookie; this state will be archived at feedback submission.
study_sessions = {}
STUDY_PAGE_ENDPOINTS = {
    "verify_human": "verification",
    # Turnstile is optional; when enabled, its rendered challenge is part of verification duration.
    "landing": "landing",
    "consent": "consent",
    "consent_decision": "consent-decision",
    "travel_intro": "travel-intro",
    "travel_cities": "travel-cities",
    "instructions": "instructions",
    "room": "room",
    "role_instructions": "role-instructions",
    "dialogue": "dialogue",
    "study_phase": "study-phase",
    "feedback": "feedback",
    "debriefing": "debriefing",
    "study_ended": "study-ended",
    "screened_out_cities": "screened-out",
    "submit_feedback": "feedback",
}
ROOM_CODES = tuple(f"ROOM{number:02d}" for number in range(1, 10001))
SCREENING_VERSION = "english-cities-v1"
TURNSTILE_ACTION = "study-entry"
TURNSTILE_TIMEOUT_SECONDS = 5
TURNSTILE_MAX_RESPONSE_BYTES = 16384
PROLIFIC_ID_QUERY_PARAMETER = "PROLIFIC_PID"


def _utc_timestamp():
    """Return a server-generated UTC ISO timestamp for study events."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _new_raw_event(
    event_type,
    event_data,
    *,
    participant_id=None,
    room_id=None,
    room_code=None,
    dialogue_number=None,
    turn_number=None,
    occurred_at=None,
    started_at=None,
    ended_at=None,
    duration_seconds=None,
):
    """Build a private raw-event row using only server-owned IDs and timestamps."""
    return {
        "event_id": token_hex(16),
        "participant_id": participant_id,
        "room_id": room_id,
        "room_code": room_code,
        "event_type": event_type,
        "dialogue_number": dialogue_number,
        "turn_number": turn_number,
        "occurred_at": occurred_at,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "event_data": event_data,
    }


def _buffer_participant_event(participant_id, event_type, event_data, **event_fields):
    """Append one event to the participant's process-memory buffer for save-at-feedback."""
    event = _new_raw_event(
        event_type,
        event_data,
        participant_id=participant_id,
        room_id=event_fields.pop("room_id", None),
        room_code=event_fields.pop("room_code", None),
        **event_fields,
    )
    with rooms_lock:
        state = study_sessions.setdefault(participant_id, {"page_visits": [], "open_page_visit": None})
        state.setdefault("raw_events", []).append(event)
    return event


def _buffer_participant_event_once(participant_id, marker, event_type, event_data, **event_fields):
    """Append a participant milestone once, retaining its event ID in the participant's private state."""
    event = _new_raw_event(
        event_type,
        event_data,
        participant_id=participant_id,
        room_id=event_fields.pop("room_id", None),
        room_code=event_fields.pop("room_code", None),
        **event_fields,
    )
    with rooms_lock:
        state = study_sessions.setdefault(participant_id, {"page_visits": [], "open_page_visit": None})
        state.setdefault("raw_events", [])
        existing_event_id = state.get(marker)
        if existing_event_id:
            return _find_buffered_event(state["raw_events"], existing_event_id)
        state["raw_events"].append(event)
        state[marker] = event["event_id"]
    return event


def _find_buffered_event(events, event_id):
    """Return a participant's or room's buffered event by its opaque ID."""
    return next((event for event in events if event["event_id"] == event_id), None)


def _attach_room_to_open_page_visit(participant_state, room_id, room_code):
    """Fill room context on the active page interval and its raw event after matching."""
    visit = participant_state.get("open_page_visit")
    if not visit:
        return
    visit["room_id"] = room_id
    event = _find_buffered_event(participant_state.get("raw_events", []), visit.get("event_id"))
    if event is not None:
        event["room_id"] = room_id
        event["room_code"] = room_code


def _ensure_participant_id(started=False):
    """Create or migrate the stable participant ID and remember study start time."""
    participant_id = session.get("participant_id")
    if not isinstance(participant_id, str) or not participant_id:
        # Preserve existing participants' IDs when their signed cookie still has the old key.
        participant_id = session.pop("study_session_id", None)
        if not isinstance(participant_id, str) or not participant_id:
            participant_id = token_hex(16)
        session["participant_id"] = participant_id
    else:
        # Remove the legacy alias after migration so one identity has one canonical cookie key.
        session.pop("study_session_id", None)

    if started and not session.get("study_started_at"):
        session["study_started_at"] = _utc_timestamp()

    with rooms_lock:
        state = study_sessions.setdefault(participant_id, {
            "study_started_at": session.get("study_started_at"),
            "consent_accepted": session.get("consent_accepted") is True,
            "consent_accepted_at": session.get("consent_accepted_at"),
            "entry_verified": _human_verified(),
            "travel_intro_seen": session.get("travel_intro_seen") is True,
            "travel_screened_out": session.get("travel_screened_out") is True,
            "screening_complete_version": session.get("travel_screening_complete"),
            "instructions_complete": session.get("instructions_complete") is True,
            "page_visits": [],
            "raw_events": [],
            "open_page_visit": None,
        })
        # Older in-process state created before event buffering gets the new collection fields safely.
        state.setdefault("raw_events", [])
        state.setdefault("page_visits", [])
        # Admission after a failed check must never be reported as a trusted pass, including after reconfiguration.
        state["entry_verified"] = _human_verified()
        # A session cookie may outlive process memory; restore only its opaque ID and start timestamp.
        if state.get("study_started_at") is None:
            state["study_started_at"] = session.get("study_started_at")
        if started and state.get("study_started_event_id") is None:
            # Record study start once even when the Start and consent POSTs are repeated.
            started_at = state.get("study_started_at") or _utc_timestamp()
            state["study_started_at"] = started_at
            start_event = _new_raw_event(
                "study_started",
                {},
                participant_id=participant_id,
                occurred_at=started_at,
            )
            state["raw_events"].append(start_event)
            state["study_started_event_id"] = start_event["event_id"]
    return participant_id


def _capture_prolific_id_from_request():
    """Retain one valid Prolific ID from the incoming link in server memory only."""
    submitted_ids = request.args.getlist(PROLIFIC_ID_QUERY_PARAMETER)
    if len(submitted_ids) != 1 or not submitted_ids[0].strip() or len(submitted_ids[0]) > 128:
        return
    participant_id = _ensure_participant_id()
    with rooms_lock:
        state = study_sessions.get(participant_id)
        if state is not None and not state.get("prolific_id"):
            state["prolific_id"] = submitted_ids[0].strip()


def _update_study_session(participant_id, **values):
    """Update server-side study metadata without copying private credentials into the archive."""
    if not participant_id:
        return
    with rooms_lock:
        state = study_sessions.get(participant_id)
        if state is not None:
            state.update(values)


def _close_open_page_visit(participant_id, exited_at):
    """Close the current page interval using a server timestamp, if one is open."""
    with rooms_lock:
        state = study_sessions.get(participant_id)
        visit = state.get("open_page_visit") if state else None
        if not visit or visit.get("exited_at") is not None:
            return
        visit["exited_at"] = exited_at
        entered_at = datetime.fromisoformat(visit["entered_at"])
        exit_time = datetime.fromisoformat(exited_at)
        visit["duration_seconds"] = max(0.0, (exit_time - entered_at).total_seconds())
        # Close the matching raw interval in memory; the database receives it at the agreed later batch save.
        if visit.get("event_id"):
            event = _find_buffered_event(state.get("raw_events", []), visit["event_id"])
            if event is not None:
                event["ended_at"] = exited_at
                event["duration_seconds"] = visit["duration_seconds"]
        state["open_page_visit"] = None


def _record_page_visit(participant_id, page_name, entered_at):
    """Start a page visit and close the previous one at this server-observed transition."""
    with rooms_lock:
        state = study_sessions.setdefault(participant_id, {
            "study_started_at": session.get("study_started_at"),
            "page_visits": [],
            "raw_events": [],
            "open_page_visit": None,
        })
        # Initialize event storage even when an older state dictionary is restored in tests or development.
        state.setdefault("raw_events", [])
        previous = state.get("open_page_visit")
        if previous and previous.get("exited_at") is None:
            previous["exited_at"] = entered_at
            entered_time = datetime.fromisoformat(previous["entered_at"])
            exit_time = datetime.fromisoformat(entered_at)
            previous["duration_seconds"] = max(0.0, (exit_time - entered_time).total_seconds())
            # Update the prior page's raw interval when the next server-observed page begins.
            if previous.get("event_id"):
                event = _find_buffered_event(state.get("raw_events", []), previous["event_id"])
                if event is not None:
                    event["ended_at"] = entered_at
                    event["duration_seconds"] = previous["duration_seconds"]

        # Keep verification timing in its dedicated first event rather than creating an earlier raw page event.
        page_visit_event = None if page_name == "verification" else _new_raw_event(
            "page_visit",
            {"page_name": page_name},
            participant_id=participant_id,
            room_id=rooms.get(state.get("room_code"), {}).get("archive_id"),
            room_code=state.get("room_code"),
            started_at=entered_at,
        )
        visit = {
            "sequence": len(state["page_visits"]) + 1,
            "page_name": page_name,
            "room_id": rooms.get(state.get("room_code"), {}).get("archive_id"),
            "entered_at": entered_at,
            "exited_at": None,
            "duration_seconds": None,
            "event_id": page_visit_event["event_id"] if page_visit_event else None,
        }
        state["page_visits"].append(visit)
        # Page intervals remain mutable in memory until their exit is server-observed.
        if page_visit_event is not None:
            state["raw_events"].append(page_visit_event)
        state["open_page_visit"] = visit


def _human_verification_configured(): # Returns True if human verification is properly configured.
    return all((
        app.config["TURNSTILE_SITE_KEY"],
        app.config["TURNSTILE_SECRET_KEY"],
        app.config["TURNSTILE_HOSTNAMES"],
        app.config["FLASK_SECRET_KEY"],
        app.config["SECRET_KEY"] == app.config["FLASK_SECRET_KEY"],
    )) # Returns True if all required human verification configuration is present and valid.


def _human_verification_fingerprint():
    # No key or token is stored in the signed (readable) browser session.
    configuration = json.dumps([
        app.config["TURNSTILE_ENABLED"], app.config["TURNSTILE_SITE_KEY"],
        app.config["TURNSTILE_SECRET_KEY"], sorted(app.config["TURNSTILE_HOSTNAMES"]),
        TURNSTILE_ACTION,
    ])
    return sha256(configuration.encode("utf-8")).hexdigest()


def _human_verified():
    return (
        session.get("human_verified") is True
        and session.get("human_verification_config") == _human_verification_fingerprint()
    )


def _human_verification_recorded():
    # A recorded outcome permits entry; legacy, correctly fingerprinted passes remain valid.
    return _human_verified() or (
        session.get("human_verification_completed") is True
        and session.get("human_verification_config") == _human_verification_fingerprint()
    )


def _verification_unavailable(): # Returns a response indicating that human verification is temporarily unavailable.
    message = "Entry verification is temporarily unavailable. Please try again later."
    if request.path.startswith("/api/"):
        return jsonify(error=message, verification_url=url_for("verify_human")), 503
    return render_template("verify_human.html", error=message, site_key=None), 503


@app.before_request # Ensures that human verification is completed before processing any request.
def require_human_verification(): # Redirects to human verification if not already verified.
    # Capture the study link ID before any redirect can discard its query parameters.
    if request.method == "GET" and not request.path.startswith("/api/") and request.endpoint != "static":
        _capture_prolific_id_from_request()
    if (
        not app.config["TURNSTILE_ENABLED"]
        or request.endpoint in (None, "static", "verify_human")
    ): # Skip human verification for static files, the verification page itself, or if Turnstile is disabled.
        return None
    if not _human_verification_configured(): # Returns an error page if human verification is not properly configured.
        return _verification_unavailable()
    if _human_verification_recorded(): # Any recorded outcome permits entry, not only a trusted pass.
        return None
    if request.path.startswith("/api/"): # Return a JSON error for API requests if human verification is not completed.
        return jsonify(
            error="Please complete entry verification before continuing.",
            verification_url=url_for("verify_human"),
        ), 403
    # Never replay a blocked POST or accept a browser-supplied redirect target.
    # Redirect browser requests to the human verification page if not verified.
    return redirect(url_for("verify_human"))


@app.after_request # Ensures that the human verification page is not cached by the browser.
def prevent_verification_caching(response): # Modify response headers to prevent caching of the verification page.
    if request.endpoint == "verify_human" or (
        app.config["TURNSTILE_ENABLED"] and request.endpoint != "static"
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.after_request
def record_study_page_visit(response):
    # Track rendered study pages only; frequent JSON room polling is not a page transition.
    page_name = STUDY_PAGE_ENDPOINTS.get(request.endpoint)
    if (
        page_name is None
        or response.mimetype != "text/html"
        or 300 <= response.status_code < 400
        or response.status_code >= 500
    ):
        return response
    participant_id = _ensure_participant_id()
    _record_page_visit(participant_id, page_name, _utc_timestamp())
    with rooms_lock:
        state = study_sessions[participant_id]
        if state.get("screened_out_event_id"):
            # The transition just closed the prior visit; the current page must remain mutable.
            if not _persist_screened_out_participant(participant_id):
                return app.make_response(_timeout_retry_response())
        room, pid = _bound_room(session.get("room_code", ""))
        if room is not None and room.get("termination"):
            if not _persist_unfinished_room(room):
                return app.make_response(_timeout_retry_response())
            if request.endpoint == "debriefing" and response.status_code == 200 and room["termination"]["statuses"][pid] == "partner_left":
                # Only a successfully rendered debriefing unlocks the unfinished partner's handoff.
                study_sessions[participant_id]["unfinished_debriefing_seen"] = True
    return response


@app.route("/verify-human", methods=["GET", "POST"]) # Route for handling human verification page and form submission.
def verify_human(): # Handles the human verification logic for GET and POST requests.
    if not app.config["TURNSTILE_ENABLED"]: # Redirect to landing page if Turnstile is not enabled.
        return redirect(url_for("landing"))
    if not _human_verification_configured(): # Return error page if human verification is not properly configured.
        return _verification_unavailable()
    if _human_verification_recorded(): # Repeated visits must not evaluate or record another outcome.
        return redirect(url_for("landing"))

    participant_id = _ensure_participant_id()
    with rooms_lock:
        # Serialize this participant's submissions without blocking unrelated rooms during provider I/O.
        verification_lock = study_sessions[participant_id].setdefault("verification_lock", Lock())
    with verification_lock:
        return _record_human_verification(participant_id)


def _record_human_verification(participant_id):
    """Evaluate and record entry once while holding this participant's verification lock."""
    fingerprint = _human_verification_fingerprint()
    # Scope the milestone and timing to this configuration so reconfiguration requires a new entry.
    marker = "human_verification_completed_" + fingerprint
    with rooms_lock:
        participant_state = study_sessions[participant_id]
        if participant_state.get("verification_config") != fingerprint:
            participant_state["verification_config"] = fingerprint
            participant_state["verification_visit_start"] = len(participant_state["page_visits"])
        recorded_event = _find_buffered_event(
            participant_state["raw_events"], participant_state.get(marker),
        )
    if recorded_event is not None:
        # A stale cookie retry reuses the server's milestone rather than contacting the provider again.
        session["human_verified"] = recorded_event["event_data"]["verified"] is True
        session["human_verification_completed"] = True
        session["human_verification_config"] = fingerprint
        _update_study_session(participant_id, entry_verified=session["human_verified"])
        return redirect(url_for("landing"))

    if request.method == "POST": # Handle form submission for human verification.
        submitted_at = _utc_timestamp()
        with rooms_lock:
            participant_state = study_sessions[participant_id]
            # A direct POST still needs a server-observed interval, never a client timestamp.
            has_verification_visit = any(
                visit["page_name"] == "verification"
                for visit in participant_state["page_visits"][participant_state["verification_visit_start"]:]
            )
        if not has_verification_visit:
            _record_page_visit(participant_id, "verification", submitted_at)
        tokens = request.form.getlist("cf-turnstile-response") # Retrieve Turnstile response token from form.
        token = tokens[0] if len(tokens) == 1 else ""
        outcome = "not_completed"
        verified = None
        if isinstance(token, str) and token.strip() and len(token) <= 2048:
            verification_request = Request(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data=urlencode({
                    "secret": app.config["TURNSTILE_SECRET_KEY"], "response": token,
                }).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            ) # Construct the HTTP request for Turnstile verification.
            try:
                with urlopen(verification_request, timeout=TURNSTILE_TIMEOUT_SECONDS) as upstream: # Send the verification request to Cloudflare Turnstile.
                    raw = upstream.read(TURNSTILE_MAX_RESPONSE_BYTES + 1) # Read the response with a size limit.
                if len(raw) > TURNSTILE_MAX_RESPONSE_BYTES: # Check if response exceeds the maximum allowed size.
                    raise ValueError("Verification response exceeds limit")
                result = json.loads(raw) # Parse the JSON response.
                if not isinstance(result, dict) or type(result.get("success")) is not bool: # Validate the structure of the response.
                    raise ValueError("Invalid verification response")
                if result["success"] is True and ( # Further validate the response fields if verification succeeded.
                    not isinstance(result.get("action"), str)
                    or not isinstance(result.get("hostname"), str)
                ):
                    raise ValueError("Invalid verification response") # Raise error if required fields are missing or of incorrect type.
                if (
                    result["success"] is True
                    and result.get("action") == TURNSTILE_ACTION
                    and result.get("hostname") in app.config["TURNSTILE_HOSTNAMES"]
                ): # Check if verification succeeded and the action and hostname are valid.
                    outcome, verified = "passed", True
                else:
                    outcome, verified = "failed", False
            except (URLError, OSError, HTTPException, ValueError, RecursionError):
                # Do not log exceptions: upstream messages can contain submitted secrets.
                outcome, verified = "unavailable", None

        completed_at = _utc_timestamp()
        # Close timing for every participant outcome before granting study admission.
        _close_open_page_visit(participant_id, completed_at)
        with rooms_lock:
            participant_state = study_sessions[participant_id]
            verification_visits = [
                {
                    "started_at": visit["entered_at"],
                    "ended_at": visit["exited_at"],
                    "duration_seconds": visit["duration_seconds"],
                }
                for visit in participant_state["page_visits"][participant_state["verification_visit_start"]:]
                if visit["page_name"] == "verification"
            ]
            prolific_id = participant_state.get("prolific_id")
        event = _buffer_participant_event_once(
            participant_id, marker, "human_verification_completed",
            {
                "verified": verified,
                "outcome": outcome,
                "prolific_id": prolific_id,
                "verification_page_visits": verification_visits,
            },
            occurred_at=completed_at,
            started_at=verification_visits[0]["started_at"],
            ended_at=completed_at,
            duration_seconds=sum(visit["duration_seconds"] or 0.0 for visit in verification_visits),
        )
        # Use the retained milestone's result even if another request recorded it first.
        session["human_verified"] = event["event_data"]["verified"] is True
        session["human_verification_completed"] = True
        session["human_verification_config"] = fingerprint
        _update_study_session(participant_id, entry_verified=session["human_verified"])
        return redirect(url_for("landing"))
    return render_template(
        "verify_human.html", error=None, site_key=app.config["TURNSTILE_SITE_KEY"],
    )


def consent_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("consent_accepted") is not True:
            if request.path.startswith("/api/"):
                return jsonify(error="Please provide consent before continuing."), 403
            return redirect(url_for("consent"))
        return view(*args, **kwargs)

    return wrapped


def _screening_complete():
    with rooms_lock: # Ensure thread-safe access to screening submissions; ensures screening answers were actually retrieved safely.
        submission = screening_submissions.get(session.get("screening_submission_id"))
        return (
            session.get("travel_intro_seen") is True
            and session.get("travel_screening_complete") == SCREENING_VERSION
            and submission is not None
            and submission["version"] == SCREENING_VERSION
        ) # Return True if the screening is complete, False otherwise.


def screening_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("travel_screened_out") is True:
            if request.path.startswith("/api/"):
                return jsonify(error="This study is not available after the travel screening."), 403
            return redirect(url_for("screened_out_cities"))
        if not _screening_complete():
            if request.path.startswith("/api/"):
                return jsonify(error="Please complete the travel questions before continuing."), 403
            return redirect(url_for("travel_intro"))
        return view(*args, **kwargs)

    return wrapped


def instructions_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("instructions_complete") is not True:
            if request.path.startswith("/api/"):
                return jsonify(error="Please continue from the instructions before matching."), 403
            return redirect(url_for("instructions"))
        return view(*args, **kwargs)

    return wrapped


def _get_room_participant_id(data):
    if not isinstance(data, dict):
        return None
    room_participant_id = data.get("room_participant_id")
    if not isinstance(room_participant_id, str) or not room_participant_id or len(room_participant_id) > 64:
        return None
    return room_participant_id


def _message_for_client(message):
    return {
        key: message[key]
        for key in ("id", "room_participant_id", "role", "text")
    } | {"is_claim": message.get("is_claim", False)}


def _bound_room(code, claimed_room_participant_id=None):
    """Called under rooms_lock. Browser IDs never grant membership."""
    room_participant_id = session.get("room_participant_id")
    room = rooms.get(code.upper())
    if (
        room is None
        or session.get("room_code") != code.upper()
        or room_participant_id not in room["participants"]
        or not session.get("room_token")
        or room["owners"].get(room_participant_id) != session["room_token"]
        or (claimed_room_participant_id is not None and claimed_room_participant_id != room_participant_id)
    ):
        return None, None
    return room, room_participant_id


def _chat_ready(room):
    return (
        len(room["participants"]) == 2
        and all(role is not None for role in room["participants"].values())
        and all(pid in room["ready"] for pid in room["participants"])
    )


def _timeout_now():
    """Keep message deadlines independent of the existing transition/typing clock."""
    return time.monotonic()


def _timeout_utc():
    """Timeout bookkeeping must not consume timestamps reserved for protocol actions."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _actionable_message_owner(room):
    """Called under rooms_lock; rating, category and judgement time are not writing time."""
    claim = room.get("current_claim")
    if (
        room.get("termination") or room.get("phase_gate") or not _chat_ready(room) or not claim
        or claim.get("question_turns_ended")
    ):
        return None
    role = room.get("next_speaker")
    if role == "interviewer" and (
        claim.get("interviewer_question_count", 0) >= STUDY_CONFIGURATION["questions_per_dialogue"]
        or claim.get("pending_question_type_message_id") is not None
    ):
        return None
    # The interviewee rates the previous question while the interviewer writes the next.
    if role == "interviewee" and claim.get("pending_question_heat_event_id") is not None:
        return None
    return next((pid for pid, assigned in room["participants"].items() if assigned == role), None)


def _timeout_event(room, code, timer, event_type, event_data, occurred_at):
    """Called under rooms_lock; all timeout event coordinates come from the saved turn."""
    return _new_raw_event(
        event_type, event_data,
        participant_id=room["participant_ids"][timer["owner"]],
        room_id=room["archive_id"], room_code=code,
        dialogue_number=timer["dialogue_number"], turn_number=timer["turn_number"],
        occurred_at=occurred_at,
    )


def _close_timeout_page_visit(state, ended_at):
    """Called under rooms_lock; finish mutable page intervals before append-only archival."""
    visit = state.get("open_page_visit")
    if visit and visit.get("exited_at") is None:
        duration = max(0.0, (datetime.fromisoformat(ended_at) - datetime.fromisoformat(visit["entered_at"])).total_seconds())
        visit.update(exited_at=ended_at, duration_seconds=duration)
        event = _find_buffered_event(state.get("raw_events", []), visit.get("event_id"))
        if event is not None:
            event.update(ended_at=ended_at, duration_seconds=duration)
        state["open_page_visit"] = None


def _persist_screened_out_participant(participant_id):
    """Called under rooms_lock; archive closed, unpaired events without discarding the buffer."""
    state = study_sessions.get(participant_id)
    if not state or not state.get("screened_out_event_id"):
        # A cookie alone cannot prove that the private screening outcome was saved.
        return False
    saved = state.setdefault("unfinished_saved_event_ids", set())
    visit = state.get("open_page_visit")
    open_event_id = visit.get("event_id") if visit else None
    pending = [
        event for event in state.get("raw_events", [])
        if event["event_id"] not in saved
        and event["event_id"] != open_event_id
        # Never freeze an interval that a later page transition still needs to close.
        and not (event.get("started_at") is not None and event.get("ended_at") is None)
    ]
    if not pending:
        return True
    try:
        # Serialize insertion and saved-ID bookkeeping so concurrent retries stay append-only.
        persist_unfinished_raw_events(db.engine, app.config["STUDY_RUN_ID"], pending)
    except Exception:
        # Retain all events for retry and never log private answers or exception payloads.
        return False
    saved.update(event["event_id"] for event in pending)
    return True


def _screened_out_redirect():
    """Retry pending archival before acknowledging an already rejected screening."""
    with rooms_lock:
        if not _persist_screened_out_participant(session.get("participant_id")):
            return _timeout_retry_response()
    return redirect(url_for("screened_out_cities"))


def _persist_unfinished_room(room):
    """Called under rooms_lock; retain stable buffered IDs and retry failed transactions."""
    events = list(room.get("raw_events", []))
    open_event_ids = set()
    for participant_id in room["participant_ids"].values():
        state = study_sessions.get(participant_id, {})
        events.extend(state.get("raw_events", []))
        visit = state.get("open_page_visit")
        if visit:
            # A later safe point closes this interval; never insert a row we would need to update.
            open_event_ids.add(visit.get("event_id"))
    saved = room.setdefault("unfinished_saved_event_ids", set())
    pending = [event for event in events if event["event_id"] not in saved | open_event_ids]
    if not pending:
        return True
    try:
        # Keep the transaction under rooms_lock so termination and both participants' events commit atomically.
        persist_unfinished_raw_events(db.engine, app.config["STUDY_RUN_ID"], pending)
    except Exception:
        # Database/serialization failures are retryable; never log participant IDs, text or exception payloads.
        return False
    saved.update(event["event_id"] for event in pending)
    return True


def _terminate_unfinished_room(room, code, timer, reason):
    """Called under rooms_lock; freeze both participants' departure outcomes exactly once."""
    if room.get("termination"):
        return
    occurred_at = _timeout_utc()
    departed_id = room["participant_ids"][timer["owner"]]
    statuses = {pid: "left" if pid == timer["owner"] else "partner_left" for pid in room["participants"]}
    room["termination"] = {"statuses": statuses, "reason": reason, "occurred_at": occurred_at}
    room["typing"].clear()
    for pid, status in statuses.items():
        state = study_sessions.get(room["participant_ids"][pid], {})
        _close_timeout_page_visit(state, occurred_at)
        room.setdefault("raw_events", []).append(_new_raw_event(
            "study_terminated",
            {"departure_status": status, "reason": reason, "departed_participant_id": departed_id,
             "role": room["participants"][pid]},
            participant_id=room["participant_ids"][pid], room_id=room["archive_id"], room_code=code,
            dialogue_number=timer["dialogue_number"], turn_number=timer["turn_number"],
            occurred_at=occurred_at,
        ))


def _sync_message_timeout(room, code, now=None):
    """Called under rooms_lock after protocol mutations; polling never resets a turn."""
    if room.get("termination"):
        return
    owner = _actionable_message_owner(room)
    if owner is None:
        room["message_timeout"] = None
        return
    claim = room["current_claim"]
    role = room["participants"][owner]
    turn_number = claim["interviewer_question_count"] + (role == "interviewer")
    timer = room.get("message_timeout")
    if timer and (timer["owner"], timer["dialogue_number"], timer["turn_number"]) == (owner, claim["dialogue_id"], turn_number):
        return
    now = _timeout_now() if now is None else now
    settings = STUDY_CONFIGURATION.get("message_timeouts", {})
    room["message_timeout"] = {
        "turn_id": token_hex(16), "owner": owner, "dialogue_number": claim["dialogue_id"],
        "turn_number": turn_number, "phase": "writing",
        "deadline": now + settings.get("message_seconds", 30),
    }
    _start_timeout_sweeper()


def _advance_message_timeout(room, code, now=None):
    """Called under rooms_lock; advance from the original deadline, not the next poll."""
    if room.get("termination"):
        return
    now = _timeout_now() if now is None else now
    _sync_message_timeout(room, code, now)
    timer = room.get("message_timeout")
    if not timer or now < timer["deadline"]:
        return
    if timer["phase"] == "writing":
        timer["phase"] = "confirmation"
        timer["deadline"] += STUDY_CONFIGURATION.get("message_timeouts", {}).get("confirmation_seconds", 10)
        room.setdefault("raw_events", []).append(_timeout_event(
            room, code, timer, "message_timeout_prompted",
            {"role": room["participants"][timer["owner"]], "turn_id": timer["turn_id"]}, _timeout_utc(),
        ))
    if now >= timer["deadline"]:
        reason = "extension_timeout" if timer["phase"] == "extension" else "confirmation_timeout"
        _terminate_unfinished_room(room, code, timer, reason)


def _termination_for_client(room, room_participant_id):
    """Called under rooms_lock; never disclose the partner's identity or timeout state."""
    return {
        "study_terminated": True, "termination_url": url_for("study_ended"),
        "departure_status": room["termination"]["statuses"][room_participant_id],
    }


def _timeout_retry_response():
    return jsonify(error="This action could not be saved. Please try again."), 503


def _room_timeout_response(room, code, room_participant_id):
    """Called under rooms_lock only AFTER membership validation, before accepting actions."""
    _sync_study_phase(room, code.upper())
    _advance_message_timeout(room, code.upper())
    if room.get("termination"):
        if not _persist_unfinished_room(room):
            return _timeout_retry_response()
        status = 200 if request.endpoint in ("get_room_messages", "confirm_message_presence") else 409
        return jsonify(_termination_for_client(room, room_participant_id)), status
    if room.get("phase_gate") and request.endpoint not in (
        "room_status", "match_room", "report_inappropriate", "set_question_heat",
    ):
        # Gate navigation precedes ordinary message fields; mutations remain unavailable.
        # Report/rating handlers preserve accepted retries and reject new actions without an active claim.
        return jsonify(next_url=url_for("study_phase")), 200 if request.method == "GET" else 409
    if request.endpoint == "get_room_messages":
        destination = _phase_destination(room, room_participant_id)
        if destination != url_for("dialogue"):
            # Own final navigation wins over countdown fields without blocking the partner's mutations.
            return jsonify(next_url=destination, dialogue_complete=_dialogue_complete(room, room_participant_id))
    if request.endpoint in ("send_room_message", "set_typing"):
        timer = room.get("message_timeout")
        if timer and timer["phase"] == "confirmation" and timer["owner"] == room_participant_id:
            return jsonify(error="Please respond to the presence confirmation before continuing."), 409
    return None


def _message_timeout_for_client(room, room_participant_id):
    """Called under rooms_lock; the nonowner always receives null."""
    timer = room.get("message_timeout")
    if not timer or timer["owner"] != room_participant_id:
        return None
    return {"turn_id": timer["turn_id"], "phase": timer["phase"],
            "seconds_remaining": max(0.0, timer["deadline"] - _timeout_now())}


def _sweep_message_timeouts():
    """Run one deterministic scan, including its own context for daemon and test callers."""
    with app.app_context():
        with rooms_lock:
            now = _timeout_now()
            for code, room in rooms.items():
                if room.get("message_timeout") or room.get("termination"):
                    _advance_message_timeout(room, code, now)
                    if room.get("termination"):
                        _persist_unfinished_room(room)


def _run_timeout_sweeper():
    while not _timeout_sweeper_wait.wait(1.0):
        try:
            _sweep_message_timeouts()
        except Exception:
            # Keep future retries alive without logging potentially sensitive exception details.
            continue


def _start_timeout_sweeper():
    """Called under rooms_lock, lazily after fork and once per serving process."""
    global _timeout_sweeper_started
    if app.config["TIMEOUT_SWEEPER_ENABLED"] and not _timeout_sweeper_started:
        _timeout_sweeper_started = True
        Thread(target=_run_timeout_sweeper, name="message-timeouts", daemon=True).start()


@app.before_request
def guard_unfinished_study():
    """Preserve terminal binding on navigation; room actions recheck inside their mutation lock."""
    if request.endpoint in (None, "static", "verify_human"):
        return None
    with rooms_lock:
        code = session.get("room_code", "")
        # A foreign code/claimed ID must never advance even the requester's own timer.
        if request.path.startswith("/api/rooms/"):
            code = (request.view_args or {}).get("code", "")
            if request.method == "GET":
                claimed_pid = request.args.get("room_participant_id")
                if claimed_pid is None and request.endpoint != "room_status":
                    return None
            else:
                claimed_pid = _get_room_participant_id(request.get_json(silent=True))
                if claimed_pid is None:
                    return None
            room, pid = _bound_room(code, claimed_pid)
            if room is not None:
                return _room_timeout_response(room, code, pid)
            return None
        claimed_pid = None
        if request.endpoint == "role_instructions":
            claimed_pid = request.values.get("room_participant_id")
            data = request.get_json(silent=True)
            if isinstance(data, dict) and "room_participant_id" in data:
                claimed_pid = data["room_participant_id"]
        room, pid = _bound_room(code, claimed_pid)
        if room is None:
            return None
        if request.endpoint == "match_room":
            data = request.get_json(silent=True)
            if _get_room_participant_id(data) != pid:
                return None
        _sync_study_phase(room, code)
        _advance_message_timeout(room, code)
        if not room.get("termination"):
            return None
        if not _persist_unfinished_room(room):
            return _timeout_retry_response()
        if request.path.startswith("/api/"):
            if request.endpoint == "study_phase_status":
                return jsonify(next_url=None, **_termination_for_client(room, pid))
            return jsonify(_termination_for_client(room, pid)), 409
        if request.endpoint not in ("study_ended", "debriefing", "complete_study"):
            return redirect(url_for("study_ended"))
    return None


def _unfinished_page_response(room, code, pid):
    """Called under rooms_lock after binding; return None for the unchanged finished flow."""
    _advance_message_timeout(room, code)
    if not room.get("termination"):
        return None
    if not _persist_unfinished_room(room):
        return _timeout_retry_response()
    status = room["termination"]["statuses"][pid]
    if request.endpoint == "study_ended":
        response = app.make_response(render_template(
            "unfinished_study_ended.html", departure_status=status,
            next_url=url_for("debriefing") if status == "partner_left" else None,
        ))
    elif request.endpoint == "debriefing" and status == "partner_left":
        response = app.make_response(render_template(
            "debriefing.html", unfinished_partner=True, completion_url=url_for("complete_study"),
        ))
    elif request.endpoint == "complete_study" and status == "partner_left":
        state = study_sessions.get(room["participant_ids"][pid], {})
        if not state.get("unfinished_debriefing_seen"):
            return redirect(url_for("debriefing"))
        completed_at = state.get("unfinished_completed_at") or _timeout_utc()
        state["unfinished_completed_at"] = completed_at
        _close_timeout_page_visit(state, completed_at)
        if not state.get("study_completed_event_id"):
            started_at = state.get("study_started_at")
            duration = max(0.0, (datetime.fromisoformat(completed_at) - datetime.fromisoformat(started_at)).total_seconds()) if started_at else None
            event = _new_raw_event(
                "study_completed", {"handoff_initiated": True},
                participant_id=room["participant_ids"][pid], room_id=room["archive_id"], room_code=code,
                occurred_at=completed_at, started_at=started_at, ended_at=completed_at, duration_seconds=duration,
            )
            state.setdefault("raw_events", []).append(event)
            state["study_completed_event_id"] = event["event_id"]
        if not _persist_unfinished_room(room):
            return _timeout_retry_response()
        return redirect(app.config["PROLIFIC_COMPLETION_URL"])
    else:
        return redirect(url_for("study_ended"))
    response.headers["Cache-Control"] = "no-store"
    return response


def _final_dialogue_ready(room, pid):
    """Called under rooms_lock; final departure depends only on the bound role's work."""
    if pid not in room["participants"] or not _chat_ready(room):
        return False
    claim = room.get("current_claim")
    if room["participants"][pid] == "interviewer":
        # Clearing the tenth claim happens only after valid judgement and Continue archival.
        return room["current_claim_index"] >= 10 and claim is None
    if room["participants"][pid] != "interviewee":
        return False
    if claim is not None:
        # Partner categorisation/judgement must not delay the interviewee's own final check.
        return (claim["dialogue_id"] == 10 and claim.get("question_turns_ended") is True
                and claim.get("pending_question_heat_event_id") is None)
    # A saved final dialogue proves its final answer and required rating preceded Continue.
    return room["current_claim_index"] >= 10 and any(
        item["dialogue_number"] == 10 for item in room.get("dialogues", [])
    )


def _final_check_gate(room):
    """Called under rooms_lock; save one final check without blocking the active claim APIs."""
    phase = STUDY_CONFIGURATION["phases"][-1]
    if not phase["attention_check"] or not any(_final_dialogue_ready(room, pid) for pid in room["participants"]):
        return None
    history = room.setdefault("phase_gate_history", {})
    key = (phase["id"], "attention_check")
    if key not in history:
        # The interviewee may arrive before Continue; otherwise use the actual archived city.
        claim = room.get("current_claim") or next(
            item for item in room["dialogues"] if item["dialogue_number"] == 10
        )
        city_id = claim["city_id"]
        distractors = [item for item in dict.fromkeys(STUDY_CONFIGURATION["attention_check"]["distractor_city_ids"])
                       if item != city_id]
        names = {item: name for item, name, _ in CANDIDATE_CITIES}
        options = [{"id": item, "name": names[item]} for item in [city_id, *sample(distractors, 4)]]
        shuffle(options)  # Save the same five shuffled options for both participants and all retries.
        history[key] = {"phase_id": phase["id"], "phase_index": len(STUDY_CONFIGURATION["phases"]),
                        "stage": "attention_check", "dialogue_number": 10, "correct_city_id": city_id,
                        "submissions": {}, "started_at": {}, "options": options}
    return history[key]


def _participant_phase_gate(room, pid):
    """Called under rooms_lock; earlier gates are paired, the final check is participant-bound."""
    if room.get("phase_gate"):
        return room["phase_gate"]
    if _final_dialogue_ready(room, pid):
        gate = _final_check_gate(room)
        if gate and pid not in gate["submissions"]:
            return gate
    return None


def _dialogue_complete(room, pid=None):
    """Called under rooms_lock; report completion without exposing the claim order."""
    if pid is not None:
        if not _final_dialogue_ready(room, pid):
            return False
        if not STUDY_CONFIGURATION["phases"][-1]["attention_check"]:
            return True
        gate = _final_check_gate(room)
        return gate is not None and pid in gate["submissions"]
    if room["current_claim"] is not None or room.get("phase_gate") or not room.get("phases_resolved"):
        return False
    interviewee_room_participant_id = next(
        (room_participant_id for room_participant_id, role in room["participants"].items() if role == "interviewee"),
        None,
    )
    submission = screening_submissions.get(room["screening_submission_ids"].get(interviewee_room_participant_id))
    order = submission.get("order") if submission else None
    return (
        isinstance(order, list)
        and len(order) == 10
        and room["current_claim_index"] >= len(order)
    )


def _advance_transition(room, now):
    """Called under rooms_lock; advance the room once when its countdown expires."""
    transition_end = room.get("transition_end")
    if not isinstance(transition_end, (int, float)):
        return None, False

    seconds_remaining = max(0.0, transition_end - now)
    if seconds_remaining == 0 and room.get("transition_advanced") is not True:
        room["current_claim_index"] += 1
        room["current_claim"] = None
        room["next_speaker"] = None
        room["typing"].clear()
        room["transition_advanced"] = True
    return seconds_remaining, seconds_remaining == 0


def _acknowledge_transition(room, room_participant_id):
    """Called under rooms_lock; retain transition state until both participants arrive."""
    if room.get("transition_advanced") is not True:
        return
    pending = room.get("transition_pending")
    if not isinstance(pending, set):
        return
    pending.discard(room_participant_id)
    if not pending:
        room.pop("transition_end", None)
        room.pop("transition_advanced", None)
        room.pop("transition_pending", None)


def _room_condition(room):
    """Called under rooms_lock; resolve the private interviewer-held assignment."""
    interviewer = next(pid for pid, role in room["participants"].items() if role == "interviewer")
    return room["conditions"][interviewer]


def _phase_for_dialogue(dialogue_index):
    """Return the configured phase and one-based index for a zero-based claim index."""
    boundary = 0
    for phase_index, phase in enumerate(STUDY_CONFIGURATION["phases"], 1):
        boundary += phase["dialogue_count"]
        if dialogue_index < boundary:
            return phase_index, phase
    raise ValueError("Dialogue index is outside the configured phases.")


def _effective_feedback(room, phase):
    """Called under rooms_lock; both configured manipulation switches must allow feedback."""
    condition = _room_condition(room)
    return (
        STUDY_CONFIGURATION["condition_allocation"]["conditions"][condition]["feedback_enabled"]
        and phase["feedback"][condition]
    )


def _sync_study_phase(room, code):
    """Called under rooms_lock; the sole idempotent creator of phase gates and boundaries."""
    if room.get("termination") or not _chat_ready(room):
        return
    _advance_transition(room, monotonic())
    if room.get("phase_gate"):
        return
    announced = room.setdefault("phases_announced", set())
    completed = room.setdefault("phases_completed", set())
    checked = room.setdefault("phases_checked", set())
    boundary = 0
    for phase_index, phase in enumerate(STUDY_CONFIGURATION["phases"], 1):
        start = boundary
        boundary += phase["dialogue_count"]
        stage = None
        if room["current_claim_index"] >= boundary:
            if phase_index not in completed:
                room.setdefault("raw_events", []).append(_new_raw_event(
                    "phase_completed",
                    {"phase_id": phase["id"], "phase_index": phase_index,
                     "feedback_enabled": _effective_feedback(room, phase)},
                    room_id=room["archive_id"], room_code=code, dialogue_number=boundary,
                    occurred_at=_utc_timestamp(),
                ))
                completed.add(phase_index)
            if phase_index == len(STUDY_CONFIGURATION["phases"]):
                # Final completion stays at Continue; the saved final check never becomes a paired API gate.
                gate = _final_check_gate(room)
                if gate and set(gate["submissions"]) >= set(room["participants"]):
                    checked.add(phase_index)
                room["phases_resolved"] = not phase["attention_check"] or phase_index in checked
                return
            if phase["attention_check"] and phase_index not in checked:
                stage = "attention_check"
        elif phase_index not in announced:
            stage = "announcement"
        else:
            return
        if stage is None:
            continue
        gate = {"phase_id": phase["id"], "phase_index": phase_index, "stage": stage,
                "dialogue_number": boundary if stage == "attention_check" else start + 1,
                "submissions": {}, "started_at": {}, "options": []}
        if stage == "attention_check":
            # Use the actual completed claim, never a client answer or a reconstructed sample.
            last_claim = next(claim for claim in room["dialogues"] if claim["dialogue_number"] == boundary)
            gate["correct_city_id"] = last_claim["city_id"]
            # Deduplicate and exclude the correct city so sampling yields four distinct distractors.
            distractor_city_ids = [
                city_id for city_id in dict.fromkeys(STUDY_CONFIGURATION["attention_check"]["distractor_city_ids"])
                if city_id != last_claim["city_id"]
            ]
            # Sample once per gate; its saved options keep both participants and retries consistent.
            city_ids = [last_claim["city_id"], *sample(distractor_city_ids, 4)]
            names = {city_id: name for city_id, name, _ in CANDIDATE_CITIES}
            gate["options"] = [{"id": city_id, "name": names[city_id]} for city_id in city_ids]
            shuffle(gate["options"])
        else:
            room.setdefault("raw_events", []).append(_new_raw_event(
                "phase_started",
                {"phase_id": phase["id"], "phase_index": phase_index,
                 "feedback_enabled": _effective_feedback(room, phase)},
                room_id=room["archive_id"], room_code=code, dialogue_number=start + 1,
                occurred_at=_utc_timestamp(),
            ))
        room["phase_gate"] = gate
        room.setdefault("phase_gate_history", {})[(phase["id"], stage)] = gate
        room["message_timeout"] = None
        room["typing"].clear()
        # A gate replaces the expired countdown for both browsers, so old acknowledgements cannot strand Continue.
        for key in ("transition_end", "transition_advanced", "transition_pending"):
            room.pop(key, None)
        return
    room["phases_resolved"] = True


def _phase_destination(room, pid):
    """Called under rooms_lock; navigation targets are exclusively server-whitelisted routes."""
    if _participant_phase_gate(room, pid):
        return url_for("study_phase")
    return url_for("feedback") if _dialogue_complete(room, pid) else url_for("dialogue")


def _phase_for_client(room, pid, error=None):
    """Called under rooms_lock; project only this participant's public gate fields."""
    gate = _participant_phase_gate(room, pid)
    phase = STUDY_CONFIGURATION["phases"][gate["phase_index"] - 1]
    return dict(
        stage=gate["stage"], phase_id=gate["phase_id"],
        phase_text=phase["announcement"][_room_condition(room)] if gate["stage"] == "announcement" else "",
        prompt=STUDY_CONFIGURATION["attention_check"]["prompt"],
        options=[dict(option) for option in gate["options"]],
        submitted=pid in gate["submissions"], error=error,
    )


@app.route("/study-phase", methods=["GET", "POST"])
@consent_required
@screening_required
@instructions_required
def study_phase():
    with rooms_lock:
        code = session.get("room_code", "")
        room, pid = _bound_room(code)
        if room is None or room["participants"][pid] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, code, pid)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        _sync_study_phase(room, code)
        gate = _participant_phase_gate(room, pid)
        error = None
        response_status = 200
        if request.method == "POST":
            phase_ids = request.form.getlist("phase_id")
            stages = request.form.getlist("stage")
            if len(phase_ids) != 1 or len(stages) != 1:
                return "This action is not available.", 400
            submitted_gate = room.get("phase_gate_history", {}).get((phase_ids[0], stages[0]))
            if submitted_gate is None or (submitted_gate is not gate and pid not in submitted_gate["submissions"]):
                return "This action is no longer available.", 409
            city_ids = request.form.getlist("city_id")
            if stages[0] == "attention_check" and (len(city_ids) != 1 or not city_ids[0] or len(city_ids[0]) > 128):
                error, response_status = "Choose one city before continuing.", 400
            else:
                answer = city_ids[0] if stages[0] == "attention_check" else True
                if submitted_gate is not None and pid in submitted_gate["submissions"]:
                    # Preserve accepted values even if a lost-response retry arrives after the gate resolves.
                    if submitted_gate["submissions"][pid] != answer:
                        return "That response has already been recorded.", 409
                    if room.get("feedback_submissions") and not _persist_finished_room(room):
                        return _timeout_retry_response()
                    return redirect(_phase_destination(room, pid))
                if stages[0] == "attention_check" and answer not in {option["id"] for option in gate["options"]}:
                    error, response_status = "Choose one city before continuing.", 400
                elif pid not in gate["started_at"]:
                    error, response_status = "Open this page before continuing.", 409
                else:
                    ended_at = _utc_timestamp()
                    started_at = gate["started_at"][pid]
                    data = {"phase_id": gate["phase_id"], "phase_index": gate["phase_index"],
                            "role": room["participants"][pid]}
                    event_type = "phase_ready"
                    if stages[0] == "attention_check":
                        event_type = "attention_check_submitted"
                        data.update(selected_city_id=answer, correct_city_id=gate["correct_city_id"],
                                    correct=answer == gate["correct_city_id"])
                    room.setdefault("raw_events", []).append(_new_raw_event(
                        event_type, data, participant_id=room["participant_ids"][pid],
                        room_id=room["archive_id"], room_code=code,
                        dialogue_number=gate["dialogue_number"], occurred_at=ended_at,
                        started_at=started_at, ended_at=ended_at,
                        duration_seconds=max(0.0, (datetime.fromisoformat(ended_at) - datetime.fromisoformat(started_at)).total_seconds()),
                    ))
                    gate["submissions"][pid] = answer
                    if set(gate["submissions"]) >= set(room["participants"]):
                        marker = "phases_checked" if stages[0] == "attention_check" else "phases_announced"
                        room[marker].add(gate["phase_index"])
                        if room.get("phase_gate") is gate:
                            room["phase_gate"] = None
                        _sync_study_phase(room, code)
                    if room.get("feedback_submissions") and not _persist_finished_room(room):
                        return _timeout_retry_response()
                    return redirect(_phase_destination(room, pid))
        if gate is None:
            if error:
                return error, response_status
            return redirect(_phase_destination(room, pid))
        response = app.make_response(render_template("study_phase.html", **_phase_for_client(room, pid, error)))
        response.status_code = response_status
        response.headers["Cache-Control"] = "no-store"
        if request.method == "GET" and response_status == 200 and pid not in gate["started_at"]:
            # Refreshes must not reset the answer interval; polling never starts it.
            gate["started_at"][pid] = _utc_timestamp()
        return response


@app.get("/api/study-phase")
@consent_required
@screening_required
@instructions_required
def study_phase_status():
    with rooms_lock:
        code = session.get("room_code", "")
        room, pid = _bound_room(code)
        if room is None:
            return jsonify(error="This action is not available."), 403
        if not _chat_ready(room):
            return jsonify(error="Both participants must be ready."), 403
        _sync_study_phase(room, code)
        _advance_message_timeout(room, code)
        if room.get("termination"):
            if not _persist_unfinished_room(room):
                return _timeout_retry_response()
            return jsonify(next_url=None, **_termination_for_client(room, pid))
        gate = _participant_phase_gate(room, pid)
        same_gate = gate and request.args.get("phase_id") == gate["phase_id"] and request.args.get("stage") == gate["stage"]
        response = jsonify(next_url=None if same_gate else _phase_destination(room, pid))
        response.headers["Cache-Control"] = "no-store"
        return response


@app.get("/")
def landing():
    # Create an opaque per-browser study reference so the landing visit can be timed without storing the cookie.
    _ensure_participant_id()
    return render_template("landing.html")


@app.get("/dialogue")
@consent_required
@screening_required
@instructions_required
def dialogue():
    with rooms_lock:
        room, room_participant_id = _bound_room(session.get("room_code", ""))
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        _advance_transition(room, monotonic())
        _sync_study_phase(room, session["room_code"])
        destination = _phase_destination(room, room_participant_id)
        if destination != url_for("dialogue"):
            return redirect(destination)
        # If there is no current claim, generate one based on the interviewee's next city and screening answers.
        if room["current_claim"] is None:
            # Identify the interviewee and retrieve their next city and corresponding screening answer.
            interviewee_room_participant_id = next(
                (room_participant_id for room_participant_id, role in room["participants"].items() if role == "interviewee"),
                None,
            )
            # Retrieve the screening submission for the interviewee.
            submission_id = room["screening_submission_ids"].get(interviewee_room_participant_id)
            # Look up the submission in the global screening_submissions dictionary.
            submission = screening_submissions.get(submission_id)
            # Extract the order of cities from the submission, if available.
            order = submission.get("order") if submission else None
            # Reject missing or malformed saved claim orders before checking their length or indexing them.
            if not isinstance(order, list) or len(order) != 10:
                return "The dialogue claims could not be loaded. Please contact the researcher.", 409
            # Select the claim using the room's zero-based index into the saved shuffled order.
            next_city = (
                order[room["current_claim_index"]]
                if order and room["current_claim_index"] < len(order)
                else None
            )
            # Retrieve the interviewee's answer for the next city.
            answer = submission["answers"].get(next_city) if submission and next_city else None
            # Look up the human-readable city name for the next city.
            city_name = next(
                (name for city_id, name, _ in CANDIDATE_CITIES if city_id == next_city),
                None,
            )
            # If any of the required information is missing or invalid, return an error.
            if (
                interviewee_room_participant_id is None
                or answer is None
                or answer.get("visited") not in ("yes", "no")
                or city_name is None
            ):
                return "The dialogue claim could not be loaded. Please contact the researcher.", 409
            # Use one server timestamp for the visible claim and the dialogue's start boundary.
            claim_started_at = _utc_timestamp()
            # Construct the claim message based on the interviewee's answer and the city name.
            claim_message = {
                "id": len(room["messages"]) + 1,
                "room_participant_id": interviewee_room_participant_id,
                "role": "interviewee",
                "text": f"I have visited {city_name} in the past three years.",
                "is_claim": True,
                "timestamp": claim_started_at,
            }
            # Append the claim message to the room's message list.
            room["messages"].append(claim_message)
            # Keep correctness metadata server-side; client message projection omits it.
            # Add a server-side dialogue ID/index for this claim, based on the interviewee's saved shuffled order.
            room["current_claim"] = {
                "city_id": next_city,
                "claim_text": claim_message["text"],
                "truth_status": answer["visited"] == "yes",
                "dialogue_id": room["current_claim_index"]+1,
                "opening_message_id": claim_message["id"],
                "started_at": claim_started_at,
                "conversation_ended_at": None,
                "judgement_started_at": None,
                "judgement_submitted_at": None,
                "judgement_duration_seconds": None,
            }
            # Buffer the dialogue boundary and claim facts together so the room export can be derived from raw events.
            room["raw_events"].append({
                "event_id": token_hex(16),
                "participant_id": room["participant_ids"][interviewee_room_participant_id],
                "room_id": room["archive_id"],
                "room_code": session["room_code"],
                "event_type": "dialogue_started",
                "dialogue_number": room["current_claim"]["dialogue_id"],
                "occurred_at": claim_started_at,
                "started_at": claim_started_at,
                "event_data": {
                    "role": "interviewee",
                    "city_id": next_city,
                    "claim": claim_message["text"],
                    "ground_truth": room["current_claim"]["truth_status"],
                    "phase_id": _phase_for_dialogue(room["current_claim_index"])[1]["id"],
                    "phase_index": _phase_for_dialogue(room["current_claim_index"])[0],
                    "feedback_enabled": _effective_feedback(room, _phase_for_dialogue(room["current_claim_index"])[1]),
                    "questions_per_dialogue": STUDY_CONFIGURATION["questions_per_dialogue"],
                },
            })
            # Initialize the interviewer-question counter for this claim to zero. Store the count in this room's current_claim state, so it resets for each new claim.
            room["current_claim"]["interviewer_question_count"] = 0
            # After creating the opening claim, set the room's next speaker to "interviewer".
            room["next_speaker"] = "interviewer"
            # Discard any typing pings sent before the opening claim was created.
            room["typing"].clear()
            # The current claim now reflects the interviewee's latest response.
        _acknowledge_transition(room, room_participant_id)
        # Start writing immediately with the claim, even when the owner never polls.
        _sync_message_timeout(room, session["room_code"])
        # Pass this participant's server-derived role into the template so interviewer-only judgement controls are never sent to the interviewee.
        return render_template(
            "dialogue.html", role=room["participants"][room_participant_id],
            questions_per_dialogue=STUDY_CONFIGURATION["questions_per_dialogue"],
        )


@app.get("/debriefing")
@consent_required
@screening_required
@instructions_required
def debriefing():
    with rooms_lock:
        room, room_participant_id = _bound_room(session.get("room_code", ""))
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        if not _dialogue_complete(room, room_participant_id):
            return redirect(_phase_destination(room, room_participant_id))
        if room_participant_id not in room.get("feedback_submissions", {}):
            return redirect(url_for("feedback"))
        _acknowledge_transition(room, room_participant_id)
        response = app.make_response(render_template("debriefing.html"))
        response.headers["Cache-Control"] = "no-store"
        return response


@app.get("/feedback")
@consent_required
@screening_required
@instructions_required
def feedback():
    with rooms_lock:
        room, room_participant_id = _bound_room(session.get("room_code", ""))
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        if not _dialogue_complete(room, room_participant_id):
            return redirect(_phase_destination(room, room_participant_id))
        _acknowledge_transition(room, room_participant_id)
        # Keep the completion page final for this participant after feedback is saved.
        submitted = room_participant_id in room.get("feedback_submissions", {})
        response = app.make_response(render_template("feedback.html", submitted=submitted))
        response.headers["Cache-Control"] = "no-store"
        return response

@app.get("/study-ended")
@consent_required
@screening_required
@instructions_required
def study_ended():
    # Recheck the participant's server-owned room and completion state before showing the final destination.
    with rooms_lock:
        room, room_participant_id = _bound_room(session.get("room_code", ""))
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        if not _dialogue_complete(room, room_participant_id):
            return redirect(_phase_destination(room, room_participant_id))
        if room_participant_id not in room.get("feedback_submissions", {}):
            return redirect(url_for("feedback"))
        # Disable caching so a stale final page does not linger after navigation.
        response = app.make_response(render_template(
            "study_ended.html",
            completion_url=url_for("complete_study"),
        ))
        response.headers["Cache-Control"] = "no-store" # Prevent caching of the final page
        return response


@app.get("/complete-study")
@consent_required
@screening_required
@instructions_required
def complete_study():
    # Revalidate completion on the server before recording the final redirect timestamp.
    with rooms_lock:
        room, room_participant_id = _bound_room(session.get("room_code", ""))
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        if not _dialogue_complete(room, room_participant_id):
            return redirect(_phase_destination(room, room_participant_id))
        if room_participant_id not in room.get("feedback_submissions", {}):
            return redirect(url_for("feedback"))

        # Record when this app initiates the external handoff; Prolific's successful receipt is not observable here.
        redirect_at = session.get("prolific_redirect_at") or _utc_timestamp()
        participant_id = session.get("participant_id", "")
        state = study_sessions.get(participant_id)
        if state is not None:
            started_at = state.get("study_started_at")
            duration_seconds = None
            if started_at:
                duration_seconds = max(
                    0.0,
                    (datetime.fromisoformat(redirect_at) - datetime.fromisoformat(started_at)).total_seconds(),
                )
            participants_completed_at = room.setdefault("participants_completed_at", {})
            previous_redirect_at = participants_completed_at.get(room_participant_id)
            if previous_redirect_at is None:
                participants_completed_at[room_participant_id] = redirect_at
            room_completed_at = room.get("completed_at")
            if room_completed_at is None and set(participants_completed_at) >= set(room["participants"]):
                room_completed_at = redirect_at
            # Close the final page interval in memory at the server-observed handoff request.
            final_visit = state.get("open_page_visit")
            if final_visit and final_visit.get("exited_at") is None:
                final_visit["exited_at"] = redirect_at
                entered_at = datetime.fromisoformat(final_visit["entered_at"])
                exited_at = datetime.fromisoformat(redirect_at)
                final_visit["duration_seconds"] = max(0.0, (exited_at - entered_at).total_seconds())
                if final_visit.get("event_id"):
                    raw_visit_event = _find_buffered_event(state.get("raw_events", []), final_visit["event_id"])
                    if raw_visit_event is not None:
                        raw_visit_event["ended_at"] = redirect_at
                        raw_visit_event["duration_seconds"] = final_visit["duration_seconds"]
                state["open_page_visit"] = None

            # Buffer the final study interval once; its raw event is committed alongside the handoff timing row.
            if state.get("study_completed_event_id") is None:
                completion_event = _new_raw_event(
                    "study_completed",
                    {"handoff_initiated": True},
                    participant_id=participant_id,
                    room_id=room["archive_id"],
                    room_code=session.get("room_code"),
                    occurred_at=redirect_at,
                    started_at=started_at,
                    ended_at=redirect_at,
                    duration_seconds=duration_seconds,
                )
                state.setdefault("raw_events", []).append(completion_event)
                state["study_completed_event_id"] = completion_event["event_id"]

            # Save closed intervals for both participants without freezing the partner's pending judgement/page.
            if not _persist_finished_room(room):
                return "Could not save your completion time. Please try again.", 503

            session["prolific_redirect_at"] = previous_redirect_at or redirect_at
            state["prolific_redirect_at"] = previous_redirect_at or redirect_at
            state["duration_seconds"] = duration_seconds
            if room_completed_at is not None:
                room["completed_at"] = room_completed_at
        else:
            return "Could not save your completion time. Please try again.", 503

    # The final study page has remained open until this same-origin redirect request.
    final_redirect_at = session["prolific_redirect_at"]
    _close_open_page_visit(participant_id, final_redirect_at)
    # Redirect using only the server-configured destination, never a browser-provided URL.
    return redirect(app.config["PROLIFIC_COMPLETION_URL"])


def _persist_finished_room(room):
    """Called under rooms_lock; incrementally save closed events while either participant finishes."""
    events = list(room.get("raw_events", []))
    open_event_ids = set()
    for participant_id in room["participant_ids"].values():
        state = study_sessions.get(participant_id, {})
        events.extend(state.get("raw_events", []))
        visit = state.get("open_page_visit")
        if visit:
            open_event_ids.add(visit.get("event_id"))
    # A partner may still be judging; insert its interval only once Continue closes it.
    pending = [event for event in events if event["event_id"] not in open_event_ids
               and not (event["event_type"] == "judgement_submitted" and event.get("ended_at") is None)]
    try:
        # Serialize completion writes with protocol mutations so stable IDs remain retry-safe.
        persist_raw_events(db.engine, app.config["STUDY_RUN_ID"], pending)
    except (SQLAlchemyError, KeyError, TypeError, ValueError):
        return False  # Do not log participant text or database exception payloads.
    return True


@app.post("/submit_feedback")
@consent_required
@screening_required
@instructions_required
def submit_feedback():
    # Bind this submission to the room participant in the signed session, not a posted participant ID.
    room_code = session.get("room_code", "")
    room_participant_id = session.get("room_participant_id", "")
    errors = {}
    values = {
        "task_skill": request.form.get("task_skill", ""),
        "task_difficulty": request.form.get("task_difficulty", ""),
        "task_motivation": request.form.get("task_motivation", ""),
        "strategy": request.form.get("strategy", ""),
        "additional_feedback": request.form.get("additional_feedback", ""),
    }

    with rooms_lock:
        room, room_participant_id = _bound_room(room_code, room_participant_id)
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, room_code, room_participant_id)
        if terminal is not None:
            return terminal
        if not _chat_ready(room):
            return redirect(url_for("role_instructions"))
        if not _dialogue_complete(room, room_participant_id):
            return redirect(_phase_destination(room, room_participant_id))
        # Preserve the first saved form response; refreshes or repeated POSTs cannot overwrite it.
        if room_participant_id in room.get("feedback_submissions", {}):
            return redirect(url_for("debriefing"))

        # Each required rating must be exactly one value from the seven-point scale.
        for field in ("task_skill", "task_difficulty", "task_motivation"):
            submitted_values = request.form.getlist(field)
            if len(submitted_values) != 1 or submitted_values[0] not in {str(value) for value in range(1, 8)}:
                errors[field] = "Choose one rating from 1 to 7."

        # Count whitespace-separated words so repeated spaces cannot bypass the five-word limit.
        strategy_words = values["strategy"].split()
        if not strategy_words:
            errors["strategy"] = "Enter your main strategy."
        elif len(strategy_words) > 5:
            errors["strategy"] = "Use no more than five words."

        if errors:
            response = app.make_response(render_template(
                "feedback.html", submitted=False, errors=errors, values=values,
            ))
            response.status_code = 400
            response.headers["Cache-Control"] = "no-store"
            return response

        # Prepare the participant's validated feedback using a server-generated timestamp.
        feedback_record = {
            "task_skill": int(values["task_skill"]),
            "task_difficulty": int(values["task_difficulty"]),
            "task_motivation": int(values["task_motivation"]),
            "strategy": values["strategy"].strip(),
            "additional_feedback": values["additional_feedback"],
            "timestamp": _utc_timestamp(),
        }
        # Buffer validated feedback before atomically saving every participant and room event for the run.
        room.setdefault("feedback_submissions", {})[room_participant_id] = feedback_record
        # Buffer validated feedback with the stable participant identity for the same feedback transaction.
        feedback_event = _new_raw_event(
            "feedback_submitted",
            {key: value for key, value in feedback_record.items() if key != "timestamp"},
            participant_id=room["participant_ids"][room_participant_id],
            room_id=room["archive_id"],
            room_code=room_code,
            occurred_at=feedback_record["timestamp"],
        )
        room.setdefault("raw_events", []).append(feedback_event)
        if not _persist_finished_room(room):
            # Keep the response retryable if persistence failed; do not claim that feedback was saved.
            room["feedback_submissions"].pop(room_participant_id, None)
            room["raw_events"] = [
                event for event in room.get("raw_events", [])
                if event["event_id"] != feedback_event["event_id"]
            ]
            response = app.make_response(render_template(
                "feedback.html",
                submitted=False,
                errors={"database": "We could not securely save your feedback. Please try again."},
                values=values,
            ))
            response.status_code = 503
            response.headers["Cache-Control"] = "no-store"
            return response
    # Use Post/Redirect/Get so refreshing the confirmation page does not resubmit the form.
    return redirect(url_for("debriefing"))


@app.get("/room")
@consent_required
@screening_required
@instructions_required
def room():
    with rooms_lock:
        bound_room, pid = _bound_room(session.get("room_code", ""))
        if bound_room is not None:
            terminal = _unfinished_page_response(bound_room, session["room_code"], pid)
            if terminal is not None:
                return terminal
    return render_template("room.html")


@app.get("/consent")
def consent():
    # Ensure direct consent links still receive a pseudonymous study ID for later page timing.
    _ensure_participant_id()
    if session.get("consent_accepted") is True:
        if _screening_complete() and session.get("travel_screened_out") is not True:
            return redirect(url_for("instructions"))
        return redirect(url_for("travel_intro"))
    # Include the trusted configured snapshot, so the letter shown matches run metadata.
    information_letter = STUDY_CONFIGURATION["participant_materials"]["information_letter"]
    return render_template(
        "consent.html",
        information_letter_template=app.jinja_env.from_string(information_letter["text"]),
    )


@app.get("/start")
def start_study():
    # Preserve the first server timestamp for the participant's Start-the-study click.
    participant_id = _ensure_participant_id(started=True)
    _close_open_page_visit(participant_id, session["study_started_at"])
    return redirect(url_for("consent")) # redirect to consent page


@app.post("/consent") # Handle consent decision (accept or deny)
def consent_decision():
    decision = request.form.get("decision")
    if decision not in ("accept", "deny"):
        return "Invalid consent choice.", 400
    # Drop legacy city selections; current progress and screen-out survive return visits.
    session.pop("other_city_ids", None)
    session.pop("other_cities_complete", None)
    if decision == "accept":
        # Ensure a direct consent POST still has a server-timed study start.
        participant_id = _ensure_participant_id(started=True)
        session["consent_accepted"] = True
        session.setdefault("consent_accepted_at", _utc_timestamp())
        _update_study_session(
            participant_id,
            consent_accepted=True,
            consent_accepted_at=session["consent_accepted_at"],
        )
        # Record the participant's accepted study consent once; declined sessions never reach the feedback batch.
        _buffer_participant_event_once(
            participant_id,
            "consent_decision_event_id",
            "consent_decided",
            {"decision": "accept"},
            occurred_at=session["consent_accepted_at"],
        )
        if _screening_complete() and session.get("travel_screened_out") is not True:
            return redirect(url_for("instructions"))
        return redirect(url_for("travel_intro"))
    session.pop("consent_accepted", None)
    session.pop("consent_accepted_at", None)
    _update_study_session(
        session.get("participant_id"),
        consent_accepted=False,
        consent_accepted_at=None,
    )
    return render_template("no_consent.html")


@app.get("/travel-intro")
@consent_required
def travel_intro():
    if session.get("travel_screened_out") is True:
        return _screened_out_redirect()
    if _screening_complete():
        return redirect(url_for("instructions"))
    return render_template("travel_intro.html")


@app.post("/travel-intro")
@consent_required
def begin_travel_screening():
    if session.get("travel_screened_out") is True:
        return _screened_out_redirect()
    if _screening_complete():
        return redirect(url_for("instructions"))
    session["travel_intro_seen"] = True
    _update_study_session(session.get("participant_id"), travel_intro_seen=True)
    return redirect(url_for("travel_cities"))


@app.route("/travel-cities", methods=["GET", "POST"])
@consent_required
def travel_cities():
    with rooms_lock:
        # Concurrent requests can carry a cookie issued before the rejection was recorded.
        screened_out = session.get("travel_screened_out") is True or bool(
            study_sessions.get(session.get("participant_id"), {}).get("screened_out_event_id")
        )
    if screened_out:
        session["travel_screened_out"] = True
        return _screened_out_redirect()
    if session.get("travel_intro_seen") is not True:
        return redirect(url_for("travel_intro"))
    if _screening_complete():
        return redirect(url_for("instructions"))

    values = {}
    errors = {}
    if request.method == "POST":
        for city_id, _, _ in CANDIDATE_CITIES:
            for field, allowed in (("visited", {"yes", "no"}), ("familiarity", {str(n) for n in range(1, 8)})):
                key = f"{field}_{city_id}"
                values[key] = request.form.get(key, "")
                if len(request.form.getlist(key)) != 1 or values[key] not in allowed:
                    errors[key] = "Please choose Yes or No." if field == "visited" else "Please choose a rating from 1 to 7."
        # Validate all 40 fields before making any eligibility decision.
        if not errors:
            yes_count = sum(values[f"visited_{city_id}"] == "yes" for city_id, _, _ in CANDIDATE_CITIES)
            session.pop("other_city_ids", None)
            session.pop("other_cities_complete", None)
            session.pop("instructions_complete", None)
            if yes_count >= 5 and len(CANDIDATE_CITIES) - yes_count >= 5:
                with rooms_lock:
                    # Recheck after validation so a concurrent rejection cannot become an eligible submission.
                    if study_sessions.get(session.get("participant_id"), {}).get("screened_out_event_id"):
                        session["travel_screened_out"] = True
                        if not _persist_screened_out_participant(session.get("participant_id")):
                            return _timeout_retry_response()
                        return redirect(url_for("screened_out_cities"))
                    # Only server-generated IDs select records. Ignore extra form
                    # keys, including IDs, timestamps, versions and truth fields.
                    submission_id = token_hex(32)
                    answers = {
                        city_id: {
                            "visited": values[f"visited_{city_id}"],
                            "familiarity": int(values[f"familiarity_{city_id}"]),
                        }
                        for city_id, _, _ in CANDIDATE_CITIES
                    }
                    visited_city_ids = [
                        city_id for city_id, answer in answers.items()
                        if answer["visited"] == "yes"
                    ]
                    not_visited_city_ids = [
                        city_id for city_id, answer in answers.items()
                        if answer["visited"] == "no"
                    ]
                    sampled_visited = sample(visited_city_ids, 5)
                    sampled_not_visited = sample(not_visited_city_ids, 5)
                    combined_sampled = sampled_visited + sampled_not_visited
                    shuffle(combined_sampled)
                    screening_submitted_at = _utc_timestamp()
                    screening_submissions[submission_id] = {
                        "version": SCREENING_VERSION,
                        "timestamp": screening_submitted_at,
                        "answers": answers,
                        "order": combined_sampled,
                    }
                    # Preserve the eligible screening answers and server-selected claim order in the participant's event buffer.
                    participant_id = session.get("participant_id", "")
                    participant_state = study_sessions.get(participant_id)
                    if participant_state is not None:
                        participant_state.setdefault("raw_events", []).append(_new_raw_event(
                            "screening_completed",
                            {
                                "submission_id": submission_id,
                                "screening_version": SCREENING_VERSION,
                                "answers": answers,
                                "claim_order": list(combined_sampled),
                                "eligible": True,
                            },
                            participant_id=participant_id,
                            occurred_at=screening_submitted_at,
                        ))
                    # Re-screening replaces only this owner's room reference;
                    # no participant's retained record is deleted or overwritten.
                    bound_room, room_participant_id = _bound_room(session.get("room_code", ""))
                    if bound_room is not None:
                        bound_room["screening_submission_ids"][room_participant_id] = submission_id
                    session["screening_submission_id"] = submission_id
                session["travel_screening_complete"] = SCREENING_VERSION
                _update_study_session(
                    session.get("participant_id"),
                    screening_complete_version=SCREENING_VERSION,
                    travel_screened_out=False,
                )
                return redirect(url_for("instructions"))
            participant_id = _ensure_participant_id()
            with rooms_lock:
                participant_state = study_sessions[participant_id]
                if not participant_state.get("screened_out_event_id"):
                    screened_out_at = _utc_timestamp()
                    # Freeze questionnaire timing at rejection, even if the redirect is never followed.
                    _close_timeout_page_visit(participant_state, screened_out_at)
                    event = _new_raw_event(
                        "screened_out",
                        {
                            "reason": "travel_eligibility",
                            "screening_version": SCREENING_VERSION,
                            "eligible": False,
                            "visited_city_count": yes_count,
                            "not_visited_city_count": len(CANDIDATE_CITIES) - yes_count,
                            "answers": {
                                city_id: {
                                    "visited": values[f"visited_{city_id}"],
                                    "familiarity": int(values[f"familiarity_{city_id}"]),
                                }
                                for city_id, _, _ in CANDIDATE_CITIES
                            },
                        },
                        participant_id=participant_id,
                        occurred_at=screened_out_at,
                    )
                    participant_state["raw_events"].append(event)
                    # Keep the original outcome and event ID through failed writes and repeated POSTs.
                    participant_state["screened_out_event_id"] = event["event_id"]
                participant_state.update(screening_complete_version=None, travel_screened_out=True)
                session.pop("travel_screening_complete", None)
                session["travel_screened_out"] = True
                if not _persist_screened_out_participant(participant_id):
                    return _timeout_retry_response()
            return redirect(url_for("screened_out_cities"))

    return render_template("travel_cities.html", cities=CANDIDATE_CITIES, values=values, errors=errors), 400 if errors else 200


@app.get("/instructions")
@consent_required
@screening_required
def instructions():
    if session.get("instructions_complete") is True:
        return redirect(url_for("room"))
    return render_template("instructions.html")


@app.post("/instructions")
@consent_required
@screening_required
def continue_to_matching():
    # Create one timestamped event for the participant's explicit instructions continuation.
    participant_id = session.get("participant_id", "")
    instructions_completed_at = _utc_timestamp()
    session["instructions_complete"] = True
    _update_study_session(session.get("participant_id"), instructions_complete=True)
    _buffer_participant_event_once(
        participant_id,
        "instructions_completed_event_id",
        "instructions_completed",
        {},
        occurred_at=instructions_completed_at,
    )
    return redirect(url_for("room"))


@app.route("/role-instructions", methods=["GET", "POST"])
@consent_required
@screening_required
@instructions_required
def role_instructions():
    with rooms_lock:
        claimed_room_participant_id = request.values.get("room_participant_id")
        data = request.get_json(silent=True)
        if isinstance(data, dict) and "room_participant_id" in data:
            claimed_room_participant_id = data["room_participant_id"]
        room, room_participant_id = _bound_room(session.get("room_code", ""), claimed_room_participant_id)
        if claimed_room_participant_id is not None and claimed_room_participant_id != session.get("room_participant_id"):
            return "This participant is not in the room.", 403
        if room is None or room["participants"][room_participant_id] is None:
            return redirect(url_for("room"))
        terminal = _unfinished_page_response(room, session["room_code"], room_participant_id)
        if terminal is not None:
            return terminal
        if request.method == "POST":
            # Record readiness only on the first accepted click; repeated POSTs remain idempotent.
            if room_participant_id not in room["ready"]:
                ready_at = _utc_timestamp()
                # The initial announcement shares the role-readiness click instead of another page.
                phase = STUDY_CONFIGURATION["phases"][0]
                if not room.get("initial_phase_started"):
                    room["raw_events"].append(_new_raw_event(
                        "phase_started",
                        {"phase_id": phase["id"], "phase_index": 1,
                         "feedback_enabled": _effective_feedback(room, phase)},
                        room_id=room["archive_id"], room_code=session["room_code"],
                        dialogue_number=1, occurred_at=ready_at,
                    ))
                    room["initial_phase_started"] = True
                started_at = room.get("initial_phase_visit_started_at", {}).get(room_participant_id)
                room["raw_events"].append(_new_raw_event(
                    "phase_ready",
                    {"phase_id": phase["id"], "phase_index": 1,
                     "role": room["participants"][room_participant_id]},
                    participant_id=room["participant_ids"][room_participant_id],
                    room_id=room["archive_id"], room_code=session["room_code"],
                    dialogue_number=1, occurred_at=ready_at,
                    started_at=started_at, ended_at=ready_at,
                    duration_seconds=max(0.0, (datetime.fromisoformat(ready_at) - datetime.fromisoformat(started_at)).total_seconds()) if started_at else None,
                ))
                room["ready"].add(room_participant_id)
                room["raw_events"].append(_new_raw_event(
                    "participant_ready",
                    {"role": room["participants"][room_participant_id]},
                    participant_id=room["participant_ids"][room_participant_id],
                    room_id=room["archive_id"],
                    room_code=session["room_code"],
                    occurred_at=ready_at,
                ))
                if _chat_ready(room):
                    room.setdefault("phases_announced", set()).add(1)
            _sync_message_timeout(room, session["room_code"])
            return redirect(url_for("role_instructions"))
        if _chat_ready(room):
            # Start the room timeline when both participants are ready to enter the shared chat.
            room.setdefault("chat_started_at", _utc_timestamp())
            return redirect(url_for("dialogue"))
        # Resolve the interviewer-held condition on the server and select this participant's role variant.
        interviewer_room_participant_id = next(
            participant_id
            for participant_id, participant_role in room["participants"].items()
            if participant_role == "interviewer"
        )
        condition = room["conditions"][interviewer_room_participant_id]
        role_instruction = STUDY_CONFIGURATION[
            "condition_allocation"
        ]["conditions"][condition]["role_instructions"][room["participants"][room_participant_id]]
        # Mark only repository-managed instruction HTML as safe; participant input never enters this value.
        role_instruction_html = Markup(render_template_string(
            role_instruction["text"], questions_per_dialogue=STUDY_CONFIGURATION["questions_per_dialogue"],
        ))
        response = app.make_response(render_template(
            "role_instructions.html",
            role=room["participants"][room_participant_id],
            role_instruction_html=role_instruction_html,
            initial_phase_text=STUDY_CONFIGURATION["phases"][0]["announcement"][condition],
            ready=room_participant_id in room["ready"],
            code=session["room_code"],
        ))
        response.headers["Cache-Control"] = "no-store"
        if room_participant_id not in room["ready"]:
            visits = room.setdefault("initial_phase_visit_started_at", {})
            if room_participant_id not in visits:
                visits[room_participant_id] = _utc_timestamp()
        return response


@app.get("/screened-out-cities")
@consent_required
def screened_out_cities():
    if session.get("travel_screened_out") is not True:
        return redirect(url_for("travel_intro"))
    with rooms_lock:
        if not _persist_screened_out_participant(session.get("participant_id")):
            return _timeout_retry_response()
    return render_template("screened_out.html")


@app.post("/api/rooms")
@consent_required
@screening_required
@instructions_required
def match_room(): # Handles the API request to match a participant to a room
    data = request.get_json(silent=True) or {}
    room_participant_id = _get_room_participant_id(data)
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400

    with rooms_lock:
        # Returning clients keep their place, even when every room is occupied. This ensures that participants who have already been assigned a room do not lose their spot.
        for code, room in rooms.items():
            if room_participant_id in room["participants"]:
                bound_room, _ = _bound_room(code, room_participant_id)
                if bound_room is None:
                    return jsonify(error="This room participant ID is already in use."), 403
                timeout_response = _room_timeout_response(room, code, room_participant_id)
                if timeout_response is not None:
                    return timeout_response
                role = room["participants"][room_participant_id]
                if role is None:
                    return jsonify(code=code, status="waiting")
                return jsonify(code=code, status="paired", role=role)

        if session.get("room_participant_id") not in (None, room_participant_id):
            return jsonify(error="This session is bound to another room participant."), 403

        # Fill a waiting room before opening the next unused code.
        code = next((code for code in ROOM_CODES if code in rooms and len(rooms[code]["participants"]) == 1), None)
        if code is None:
            code = next((code for code in ROOM_CODES if code not in rooms), None)
            if code is None:
                return jsonify(error="All rooms are currently occupied."), 409
            token = token_hex(32)
            # Add a room field for the next allowed speaker; initialize it to None until the claim exists.
            participant_id = session.get("participant_id", "")
            rooms[code] = {"archive_id": token_hex(16), "created_at": _utc_timestamp(), "participants": {room_participant_id: None}, "messages": [], "dialogues": [], "raw_events": [], "typing": {}, "ready": set(), "owners": {room_participant_id: token}, "participant_ids": {room_participant_id: participant_id}, "current_claim": None, "current_claim_index": 0, "next_speaker": None}
            rooms[code]["screening_submission_ids"] = {room_participant_id: session["screening_submission_id"]} # Store the screening submission ID for this room participant.
            session.update(room_code=code, room_participant_id=room_participant_id, room_token=token)
            study_state = study_sessions.get(participant_id)
            if study_state is not None:
                study_state.update(room_code=code, room_participant_id=room_participant_id)
                # Update the page interval event that was open when this participant entered matching.
                _attach_room_to_open_page_visit(study_state, rooms[code]["archive_id"], code)
            return jsonify(code=code, status="waiting")

        token = token_hex(32)
        participant_id = session.get("participant_id", "")
        rooms[code]["owners"][room_participant_id] = token
        rooms[code].setdefault("participant_ids", {})[room_participant_id] = participant_id
        rooms[code]["screening_submission_ids"][room_participant_id] = session["screening_submission_id"] # Store the screening submission ID for this room participant.
        session.update(room_code=code, room_participant_id=room_participant_id, room_token=token)
        participants = rooms[code]["participants"] # Get the dictionary of participants for the current room
        participants[room_participant_id] = None # Initialize the room membership role until assigned.
        roles = ["interviewer", "interviewee"] # List of possible roles for participants in the room
        if choice((True, False)):
            roles.reverse()
        participants.update(zip(participants, roles)) # Assign roles to participants in the room, pairing them with the available roles
        rooms[code]["paired_at"] = _utc_timestamp()
        for paired_room_participant_id in participants:
            study_state = study_sessions.get(
                rooms[code]["participant_ids"].get(paired_room_participant_id, ""),
            )
            if study_state is not None:
                study_state.update(room_code=code, room_participant_id=paired_room_participant_id)
                # Attach the shared room identifiers to each participant's currently open page event.
                _attach_room_to_open_page_visit(study_state, rooms[code]["archive_id"], code)
        # Find the participant who was assigned the interviewer role.
        interviewer_room_participant_id = next(
            room_participant_id for room_participant_id, role in participants.items() if role == "interviewer"
        )
        # Choose uniformly from configured condition keys; only server-side room state stores the label.
        condition_names = tuple(STUDY_CONFIGURATION["condition_allocation"]["conditions"])
        assigned_condition = choice(condition_names)
        # Keep the condition in server-side room state, keyed by the interviewer ID.
        rooms[code]["conditions"] = {interviewer_room_participant_id: assigned_condition}
        # Buffer the authoritative role and condition assignment; it is batch-written at feedback with the rest of the study.
        rooms[code]["raw_events"].append({
            "event_id": token_hex(16),
            "room_id": rooms[code]["archive_id"],
            "room_code": code,
            "event_type": "room_paired",
            "occurred_at": rooms[code]["paired_at"],
            "event_data": {
                "participants": [
                    {
                        "participant_id": rooms[code]["participant_ids"][room_participant_id],
                        "role": role,
                    }
                    for room_participant_id, role in participants.items()
                ],
                "condition": assigned_condition,
            },
        })
        return jsonify(code=code, status="paired", role=participants[room_participant_id])


@app.get("/api/rooms/<code>") # Retrieves the status of a specific room for a participant
@consent_required
@screening_required
@instructions_required
def room_status(code):
    claimed_room_participant_id = request.args.get("room_participant_id")
    with rooms_lock: # Ensures thread-safe access to the rooms dictionary
        room, room_participant_id = _bound_room(code, claimed_room_participant_id)
        if room is None:
            return jsonify(error="This session is not a participant in the room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response

        participants = room["participants"]
        if room_participant_id not in participants:
            return jsonify(error="This participant is not in the room."), 403

        role = participants[room_participant_id]
        chat_ready = _chat_ready(room)
    if role is None: # If the participant has not been assigned a role yet, they are still waiting
        return jsonify(code=code.upper(), status="waiting", chat_ready=False)
    return jsonify(code=code.upper(), status="paired", role=role, chat_ready=chat_ready)


@app.post("/api/rooms/<code>/messages")
@consent_required
@screening_required
@instructions_required
def send_room_message(code): # Handles sending a message to a specific room by a participant
    data = request.get_json(silent=True) or {} # Get the JSON data from the request body, or use an empty dictionary if none is provided
    room_participant_id = _get_room_participant_id(data) # Extract the room membership ID from the request data.
    text = data.get("text") if isinstance(data, dict) else None
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400
    if not isinstance(text, str) or not text.strip():
        return jsonify(error="A non-empty message is required."), 400 # Return an error if the message text is empty or not a string
    text = text.strip() # Trim leading and trailing whitespace from the message text
    if len(text) > 2000:
        return jsonify(error="Messages must be 2000 characters or fewer."), 400 # Return an error if the message exceeds the character limit    

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if "turn_id" in data:
            timer = room.get("message_timeout")
            if not isinstance(data["turn_id"], str) or not timer or timer["owner"] != room_participant_id or data["turn_id"] != timer["turn_id"]:
                return jsonify(error="This action is no longer available for that turn."), 409
        # Ensure that the opening claim has been made before allowing messages to be sent
        if room["current_claim"] is None:
            return jsonify(error="The opening claim must be available before messages can be sent."), 403
        role = room["participants"][room_participant_id]
        # Enforce the configured limit before accepting another interviewer message.
        if role == "interviewer" and room["current_claim"]["interviewer_question_count"] >= STUDY_CONFIGURATION["questions_per_dialogue"]:
            return jsonify(error="This claim has already received all interviewer questions."), 403
        # Do not let an interviewer start another question until the previous one is categorized.
        if (
            role == "interviewer"
            and room["current_claim"].get("pending_question_type_message_id") is not None
        ):
            return jsonify(error="Categorize the previous question before sending another one."), 403
        if (
            role == "interviewee"
            and room["current_claim"].get("pending_question_heat_event_id") is not None
        ):
            return jsonify(error="Rate the previous question before sending another answer."), 403
        # Reject this request unless role matches the room's next allowed speaker.
        if role != room["next_speaker"]:
            return jsonify(error="It is not your turn to speak."), 403
        question_type = data.get("question_type")
        if role == "interviewer":
            # Require the message first and its category through the separate follow-up endpoint.
            if question_type is not None:
                return jsonify(error="Submit the message first, then assign its question type."), 400
        else:
            if question_type is not None:
                return jsonify(error="Interviewee messages cannot have a question type."), 400
        # Assign the message's one-based turn number from the authoritative server-side question counter.
        turn_number = room["current_claim"]["interviewer_question_count"] + 1 if role == "interviewer" else room["current_claim"]["interviewer_question_count"]
        answered_question = None
        if role == "interviewee":
            # Bind the later rating to this turn's interviewer question, not to client-supplied ids.
            opening_message_id = room["current_claim"]["opening_message_id"]
            answered_question = next((
                item for item in reversed(room["messages"])
                if item["id"] >= opening_message_id
                and item["role"] == "interviewer"
                and item["turn_number"] == turn_number
            ), None)
            if answered_question is None or not isinstance(answered_question.get("raw_event_id"), str):
                return jsonify(error="The current question could not be matched to your answer."), 409
        participant_id = room["participant_ids"][room_participant_id]
        message_timestamp = _utc_timestamp()
        raw_event_id = token_hex(16)
        message = {
            "id": len(room["messages"]) + 1,
            "room_participant_id": room_participant_id,
            "role": role,
            "text": text,
            "timestamp": message_timestamp,
            "raw_event_id": raw_event_id,
            "turn_number": turn_number,
        }
        if role == "interviewer":
            # Track category separately while immediately giving the interviewee the next turn.
            room["current_claim"]["pending_question_type_message_id"] = message["id"]
        room["messages"].append(message)
        if role == "interviewee" and answered_question is not None:
            # Require the interviewee's rating after their answer and before the next question or judgement.
            room["current_claim"]["pending_question_heat_event_id"] = answered_question["raw_event_id"]
        # Buffer message content with the stable identity and server-derived dialogue/turn coordinates.
        room["raw_events"].append({
            "event_id": raw_event_id,
            "participant_id": participant_id,
            "room_id": room["archive_id"],
            "room_code": code.upper(),
            "event_type": "message_sent",
            "dialogue_number": room["current_claim"]["dialogue_id"],
            "turn_number": turn_number,
            "occurred_at": message_timestamp,
            "event_data": {"role": role, "message": text, "is_claim": False},
        })
        # If the accepted message is from the interviewer, increment this claim's question count.
        if role == "interviewer":
            room["current_claim"]["interviewer_question_count"] += 1
        # The final configured question still requires its answer before the conversation ends.
        if room["current_claim"]["interviewer_question_count"] >= STUDY_CONFIGURATION["questions_per_dialogue"] and role == "interviewee":
            room["current_claim"]["question_turns_ended"] = True
            # End conversation timing at the server's acceptance of the final answer.
            room["current_claim"]["conversation_ended_at"] = message["timestamp"]
            dialogue_started_at = room["current_claim"].get("started_at")
            dialogue_duration_seconds = 0.0
            if dialogue_started_at:
                dialogue_duration_seconds = max(
                    0.0,
                    (datetime.fromisoformat(message["timestamp"]) - datetime.fromisoformat(dialogue_started_at)).total_seconds(),
                )
            room["current_claim"]["dialogue_duration_seconds"] = dialogue_duration_seconds
            # Buffer the completed conversation interval at the server-accepted final answer.
            room["raw_events"].append(_new_raw_event(
                "dialogue_completed",
                {
                    "claim": room["current_claim"]["claim_text"],
                    "city_id": room["current_claim"]["city_id"],
                    "ground_truth": room["current_claim"]["truth_status"],
                    "role": role,
                },
                participant_id=room["participant_ids"][room_participant_id],
                room_id=room["archive_id"],
                room_code=code.upper(),
                dialogue_number=room["current_claim"]["dialogue_id"],
                started_at=dialogue_started_at,
                ended_at=message["timestamp"],
                duration_seconds=dialogue_duration_seconds,
            ))
            # Judgement timing starts at the same boundary and runs through any feedback shown before Continue.
            room["current_claim"]["judgement_started_at"] = message["timestamp"]
        if room["current_claim"].get("question_turns_ended"):
            room["next_speaker"] = None
        else:
            # The next participant may act while interviewer category recording proceeds independently.
            room["next_speaker"] = "interviewer" if role == "interviewee" else "interviewee"
            # A new actionable turn starts now; category/rating gates leave the timer paused.
            _sync_message_timeout(room, code.upper())

    return jsonify(message=_message_for_client(message)), 201 # Return the newly created message without its private timestamp


@app.post("/api/rooms/<code>/presence")
@consent_required
@screening_required
@instructions_required
def confirm_message_presence(code):
    data = request.get_json(silent=True)
    pid = _get_room_participant_id(data)
    if pid is None or not isinstance(data.get("turn_id"), str) or not data["turn_id"] or len(data["turn_id"]) > 64 or type(data.get("present")) is not bool:
        return jsonify(error="A valid presence confirmation is required."), 400
    with rooms_lock:
        room, pid = _bound_room(code, pid)
        if room is None or not _chat_ready(room):
            return jsonify(error="This action is not available."), 403
        timeout_response = _room_timeout_response(room, code, pid)
        if timeout_response is not None:
            return timeout_response
        timer = room.get("message_timeout")
        if not timer or timer["owner"] != pid or timer["turn_id"] != data["turn_id"]:
            return jsonify(error="This action is no longer available for that turn."), 409
        if timer.get("present") is True:
            # The first Yes fixes the deadline; a later No cannot reverse the accepted answer.
            if data["present"] is True:
                return jsonify(ok=True)
            return jsonify(error="That confirmation has already been recorded."), 409
        if timer["phase"] != "confirmation":
            return jsonify(error="This action is not available yet."), 409
        accepted_at = _timeout_now()
        # Recheck at acceptance, so a response cannot cross the deadline during request validation.
        _advance_message_timeout(room, code.upper(), accepted_at)
        if room.get("termination"):
            return _room_timeout_response(room, code, pid)
        timer["present"] = data["present"]
        room.setdefault("raw_events", []).append(_timeout_event(
            room, code.upper(), timer, "message_presence_confirmed",
            {"role": room["participants"][pid], "turn_id": timer["turn_id"], "present": data["present"]},
            _timeout_utc(),
        ))
        if data["present"]:
            timer["phase"] = "extension"
            timer["deadline"] = accepted_at + STUDY_CONFIGURATION.get("message_timeouts", {}).get("extension_seconds", 20)
            return jsonify(ok=True)
        _terminate_unfinished_room(room, code.upper(), timer, "declined")
        return _room_timeout_response(room, code, pid)


@app.post("/api/rooms/<code>/question-type")
@consent_required
@screening_required
@instructions_required
def set_question_type(code):
    # Accept a category only for the interviewer’s pending message in the active dialogue.
    data = request.get_json(silent=True) or {}
    room_participant_id = _get_room_participant_id(data)
    question_type = data.get("question_type") if isinstance(data, dict) else None
    allowed_question_types = ["open-ended", "closed-ended", "follow-up", "clarification", "probing"]
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400
    if question_type not in allowed_question_types:
        return jsonify(error="A valid question type is required."), 400

    with rooms_lock:
        # Bind the request to its assigned room and reject stale or unrelated participants.
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if room["current_claim"] is None:
            return jsonify(error="There is no active question to categorize."), 403
        if room["participants"].get(room_participant_id) != "interviewer":
            return jsonify(error="Only the interviewer can categorize a question."), 403

        # Require the one pending message rather than allowing a category to be changed later.
        pending_message_id = room["current_claim"].get("pending_question_type_message_id")
        if pending_message_id is None:
            return jsonify(error="There is no question waiting for a category."), 403
        message = next(
            (item for item in room["messages"] if item["id"] == pending_message_id),
            None,
        )
        if message is None or message["room_participant_id"] != room_participant_id:
            return jsonify(error="The pending question could not be found."), 409
        target_event_id = message.get("raw_event_id")
        if not isinstance(target_event_id, str):
            return jsonify(error="The pending question event could not be found."), 409

        # Save private metadata and append a separate raw event linked to the sent question.
        assigned_at = _utc_timestamp()
        message["question_type"] = question_type
        room["raw_events"].append({
            "event_id": token_hex(16),
            "participant_id": room["participant_ids"][room_participant_id],
            "room_id": room["archive_id"],
            "room_code": code.upper(),
            "event_type": "question_type_assigned",
            "dialogue_number": room["current_claim"]["dialogue_id"],
            "turn_number": message["turn_number"],
            "occurred_at": assigned_at,
            "event_data": {"target_event_id": target_event_id, "question_type": question_type},
        })
        # Clear only the category gate; preserve whichever participant currently owns the conversation turn.
        del room["current_claim"]["pending_question_type_message_id"]
        _sync_message_timeout(room, code.upper())

    return jsonify(ok=True), 200


@app.post("/api/rooms/<code>/question-heat")
@consent_required
@screening_required
@instructions_required
def set_question_heat(code):
    # Accept a rating only for the interviewer question awaiting this interviewee's response.
    data = request.get_json(silent=True) or {}
    room_participant_id = _get_room_participant_id(data)
    heat_rating = data.get("heat_rating") if isinstance(data, dict) else None
    dialogue_number = data.get("dialogue_number") if isinstance(data, dict) else None
    turn_number = data.get("turn_number") if isinstance(data, dict) else None
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400
    if isinstance(heat_rating, bool) or not isinstance(heat_rating, int) or not 1 <= heat_rating <= 5:
        return jsonify(error="Choose a question rating from 1 to 5."), 400
    if isinstance(dialogue_number, bool) or not isinstance(dialogue_number, int):
        return jsonify(error="A valid dialogue number is required."), 400
    if isinstance(turn_number, bool) or not isinstance(turn_number, int):
        return jsonify(error="A valid question number is required."), 400

    with rooms_lock:
        # Bind the submission to the interviewee assigned to this active room.
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if room["participants"].get(room_participant_id) != "interviewee":
            return jsonify(error="Only the interviewee can rate a question."), 403
        participant_id = room["participant_ids"][room_participant_id]
        existing_rating = next((
            event for event in room.get("raw_events", [])
            if event["event_type"] == "question_heat_rated"
            and event["participant_id"] == participant_id
            and event["dialogue_number"] == dialogue_number
            and event["turn_number"] == turn_number
        ), None)
        if existing_rating is not None:
            # A retry after a lost response is idempotent only when it repeats the saved value.
            if existing_rating["event_data"].get("heat_rating") == heat_rating:
                destination = _phase_destination(room, room_participant_id)
                return jsonify(ok=True, **({"next_url": destination} if destination != url_for("dialogue") else {})), 200
            return jsonify(error="That question already has a different rating."), 409
        if room["current_claim"] is None:
            return jsonify(error="There is no active question to rate."), 403
        if dialogue_number != room["current_claim"]["dialogue_id"]:
            return jsonify(error="That rating belongs to a different dialogue."), 409

        # The pending target is server-owned; the submitted turn number only rejects stale retries.
        target_event_id = room["current_claim"].get("pending_question_heat_event_id")
        if target_event_id is None:
            return jsonify(error="There is no answered question waiting for a rating."), 403
        target_message = next((
            message for message in room["messages"]
            if message.get("raw_event_id") == target_event_id
            and message.get("role") == "interviewer"
        ), None)
        if target_message is None:
            return jsonify(error="The question waiting for a rating could not be found."), 409
        if turn_number != target_message["turn_number"]:
            return jsonify(error="That rating belongs to a different question."), 409

        rated_at = _utc_timestamp()
        room["raw_events"].append({
            "event_id": token_hex(16),
            "participant_id": participant_id,
            "room_id": room["archive_id"],
            "room_code": code.upper(),
            "event_type": "question_heat_rated",
            "dialogue_number": room["current_claim"]["dialogue_id"],
            "turn_number": target_message["turn_number"],
            "occurred_at": rated_at,
            "event_data": {"target_event_id": target_event_id, "heat_rating": heat_rating},
        })
        # Clearing the server-side target makes retries unable to create duplicate rating events.
        del room["current_claim"]["pending_question_heat_event_id"]
        _sync_message_timeout(room, code.upper())
        destination = _phase_destination(room, room_participant_id)

    return jsonify(ok=True, **({"next_url": destination} if destination != url_for("dialogue") else {})), 201


def _dialogue_report(room, room_participant_id, dialogue_number):
    """Called under rooms_lock; find only this participant's report for this dialogue."""
    participant_id = room["participant_ids"][room_participant_id]
    return next((
        event for event in room.get("raw_events", [])
        if event["event_type"] == "dialogue_report_recorded"
        and event["participant_id"] == participant_id
        and event["dialogue_number"] == dialogue_number
    ), None)


def _record_dialogue_report(room, code, room_participant_id, reported, occurred_at):
    """Called under rooms_lock; append a server-owned report outcome exactly once."""
    dialogue_number = room["current_claim"]["dialogue_id"]
    if _dialogue_report(room, room_participant_id, dialogue_number) is None:
        room.setdefault("raw_events", []).append(_new_raw_event(
            "dialogue_report_recorded",
            {"report_inappropriate": reported, "role": room["participants"][room_participant_id]},
            participant_id=room["participant_ids"][room_participant_id],
            room_id=room["archive_id"],
            room_code=code.upper(),
            dialogue_number=dialogue_number,
            occurred_at=occurred_at,
        ))


@app.post("/api/rooms/<code>/report-inappropriate")
@consent_required
@screening_required
@instructions_required
def report_inappropriate(code):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A valid report request is required."), 400
    room_participant_id = _get_room_participant_id(data)
    dialogue_number = data.get("dialogue_number")
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400
    if (
        isinstance(dialogue_number, bool)
        or not isinstance(dialogue_number, int)
        or not 1 <= dialogue_number <= 10
    ):
        return jsonify(error="A valid dialogue number is required."), 400

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="This action is not available."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        existing = _dialogue_report(room, room_participant_id, dialogue_number)
        if existing is not None:
            # Lost-response retries remain safe even after this dialogue has ended.
            if existing["event_data"]["report_inappropriate"] is True:
                return jsonify(ok=True), 200
            return jsonify(error="This action is no longer available for that dialogue."), 409
        claim = room["current_claim"]
        if (
            claim is None
            or claim["dialogue_id"] != dialogue_number
            or room.get("transition_end") is not None
        ):
            return jsonify(error="This action is not available for that dialogue."), 409
        _record_dialogue_report(room, code, room_participant_id, True, _utc_timestamp())
    return jsonify(ok=True), 201


# Accept judgements only after every configured answer and its required category/rating.
@app.post("/api/rooms/<code>/judgement")
@consent_required
@screening_required
@instructions_required
def submit_judgement(code):
    data = request.get_json(silent=True) or {}
    room_participant_id = _get_room_participant_id(data)
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if room["current_claim"] is None:
            return jsonify(error="The opening claim must be available before submitting a judgement."), 403
        if room["participants"][room_participant_id] != "interviewer":
            return jsonify(error="Only the interviewer can submit a judgement."), 403
        if room["current_claim"].get("question_turns_ended") is not True:
            return jsonify(error="All questions must be answered before submitting a judgement."), 403
        if room["current_claim"].get("pending_question_type_message_id") is not None:
            return jsonify(error="Categorize the final question before submitting a judgement."), 403
        if room["current_claim"].get("pending_question_heat_event_id") is not None:
            return jsonify(error="This action is not available yet."), 403

        judgement = data.get("judgement")
        confidence = data.get("confidence")
        if judgement not in ["true", "false"]:
            return jsonify(error="Judgement must be true or false."), 400
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not (0 <= confidence <= 100):
            return jsonify(error="Confidence must be a number between 0 and 100."), 400

        existing = room["current_claim"].get("judgement")
        if existing is not None:
            if existing["judgement"] != judgement or existing["confidence"] != confidence:
                return jsonify(error="That judgement has already been recorded."), 409
            response_data = {"status": "ok"}
            # The manipulation requires both the general condition and the current phase switches.
            if _effective_feedback(room, _phase_for_dialogue(room["current_claim_index"])[1]):
                response_data["correct"] = existing["correct"]
            return jsonify(response_data), 200
        judgement_submitted_at = _utc_timestamp()
        truth_status = room["current_claim"].get("truth_status")
        correct = ((judgement == "true") == truth_status)
        room["current_claim"]["judgement"] = {
            "judgement": judgement,
            "confidence": confidence,
            "correct": correct,
            "timestamp": judgement_submitted_at,
        }
        room["current_claim"]["judgement_submitted_at"] = judgement_submitted_at
        # Buffer the interviewer's judgement using the dialogue's decision interval start.
        judgement_event = _new_raw_event(
            "judgement_submitted",
            {"judgement": judgement, "confidence": confidence, "correct": correct},
            participant_id=room["participant_ids"][room_participant_id],
            room_id=room["archive_id"],
            room_code=code.upper(),
            dialogue_number=room["current_claim"]["dialogue_id"],
            occurred_at=judgement_submitted_at,
            started_at=room["current_claim"].get("judgement_started_at"),
        )
        room.setdefault("raw_events", []).append(judgement_event)
        room["current_claim"]["judgement_event_id"] = judgement_event["event_id"]
        # Manipulation: correctness is interviewer-only and needs both condition and phase permission.
        if _effective_feedback(room, _phase_for_dialogue(room["current_claim_index"])[1]):
            return jsonify(status="ok", correct=correct), 201
        else:
            return jsonify(status="ok"), 201
    

@app.post("/api/rooms/<code>/continue") # Advances the claim index after a judgement; only the bound interviewer can perform this action
@consent_required
@screening_required
@instructions_required
def continue_claim(code):
    data = request.get_json(silent=True) or {}
    room_participant_id = _get_room_participant_id(data)
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if room["participants"][room_participant_id] != "interviewer":
            return jsonify(error="Only the interviewer can continue to the next claim."), 403
        if _final_dialogue_ready(room, room_participant_id):
            # Retry the saved final Continue without repeating report, timing, archival or advancement.
            if room.get("feedback_submissions") and not _persist_finished_room(room):
                return _timeout_retry_response()
            return jsonify(status="ok", next_url=_phase_destination(room, room_participant_id)), 200
        if room["current_claim"] is None:
            return jsonify(error="The opening claim must be available before continuing."), 403
        if room["current_claim"].get("judgement") is None:
            return jsonify(error="A judgement must be submitted before continuing."), 403
        if room.get("transition_end") is not None:
            return jsonify(error="The next dialogue transition is already in progress."), 409

        # End judgement timing on the interviewer's Continue click, including any feedback wait.
        judgement_ended_at = _utc_timestamp()
        # Close reporting at the same boundary, without inventing false outcomes for unfinished dialogues.
        for participant in room["participants"]:
            _record_dialogue_report(room, code, participant, False, judgement_ended_at)
        judgement_started_at = room["current_claim"].get("judgement_started_at")
        judgement_duration_seconds = 0.0
        if judgement_started_at:
            room["current_claim"]["judgement_ended_at"] = judgement_ended_at
            judgement_duration_seconds = max(
                0.0,
                (datetime.fromisoformat(judgement_ended_at) - datetime.fromisoformat(judgement_started_at)).total_seconds(),
            )
        room["current_claim"]["judgement_duration_seconds"] = judgement_duration_seconds
        # Close the buffered judgement interval at the interviewer-controlled Continue boundary.
        judgement_event_id = room["current_claim"].get("judgement_event_id")
        judgement_event = _find_buffered_event(room.get("raw_events", []), judgement_event_id)
        if judgement_event is not None:
            judgement_event["ended_at"] = judgement_ended_at
            judgement_event["duration_seconds"] = judgement_duration_seconds
        # Record the accepted transition separately so dialogue advancement can be reconstructed from raw actions.
        room.setdefault("raw_events", []).append(_new_raw_event(
            "dialogue_continued",
            {},
            participant_id=room["participant_ids"][room_participant_id],
            room_id=room["archive_id"],
            room_code=code.upper(),
            dialogue_number=room["current_claim"]["dialogue_id"],
            occurred_at=judgement_ended_at,
        ))

        # Preserve the completed dialogue in the room snapshot before transition advancement clears current_claim.
        current_claim = room["current_claim"]
        judgement_record = current_claim["judgement"]
        conversation_ended_at = current_claim.get("conversation_ended_at")
        conversation_started_at = current_claim.get("started_at")
        room.setdefault("dialogues", []).append({
            "dialogue_number": current_claim["dialogue_id"],
            "city_id": current_claim["city_id"],
            "claim_text": current_claim.get("claim_text", ""),
            "truth_status": current_claim["truth_status"],
            "started_at": conversation_started_at,
            "conversation_ended_at": conversation_ended_at,
            "dialogue_duration_seconds": current_claim.get("dialogue_duration_seconds", 0.0),
            "judgement": judgement_record["judgement"],
            "confidence": judgement_record["confidence"],
            "correct": judgement_record["correct"],
            "judgement_submitted_at": current_claim.get("judgement_submitted_at"),
            "judgement_ended_at": current_claim.get("judgement_ended_at"),
            "judgement_duration_seconds": current_claim.get("judgement_duration_seconds", 0.0),
        })

        if current_claim["dialogue_id"] == 10:
            # Final Continue archives above, then clears immediately; there is no next-dialogue countdown.
            room["current_claim_index"] += 1
            room["current_claim"] = None
            room["next_speaker"] = None
            room["typing"].clear()
            for key in ("transition_end", "transition_advanced", "transition_pending"):
                room.pop(key, None)
            _sync_study_phase(room, code.upper())
            _sync_message_timeout(room, code.upper())
            if room.get("feedback_submissions") and not _persist_finished_room(room):
                return _timeout_retry_response()
            return jsonify(status="ok", next_url=_phase_destination(room, room_participant_id)), 201

        # Start a server-timed 3-second transition on this valid Continue click; keep the current claim until the countdown expires. We need to store the transition deadline in the room.
        transition_start = monotonic() # Record the start time of the transition
        transition_end = transition_start + 3.0
        room["transition_end"] = transition_end # Store the transition deadline in the room
        room["transition_advanced"] = False
        room["transition_pending"] = set(room["participants"])
        _sync_message_timeout(room, code.upper())
    return jsonify(status="ok"), 201

TYPING_WINDOW_SECONDS = 3.0


@app.post("/api/rooms/<code>/typing") # Sets the typing status for a participant in a specific room; used to indicate that the participant is currently typing
@consent_required
@screening_required
@instructions_required
def set_typing(code):
    data = request.get_json(silent=True) or {} # Parse the JSON body of the request, or use an empty dictionary if parsing fails
    room_participant_id = _get_room_participant_id(data)
    if room_participant_id is None:
        return jsonify(error="A room participant ID is required."), 400

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response
        if room["current_claim"] is None:
            return jsonify(error="The opening claim must be available before typing."), 403
        # Reject typing pings unless this participant's role is room["next_speaker"].
        if room["next_speaker"] != room["participants"][room_participant_id]:
            return jsonify(error="It's not your turn to type."), 403
        # Category selection remains a required interviewer action even if the interviewee has answered quickly.
        if (
            room["participants"][room_participant_id] == "interviewer"
            and room["current_claim"].get("pending_question_type_message_id") is not None
        ):
            return jsonify(error="Categorize the previous question before typing another one."), 403
        if (
            room["participants"][room_participant_id] == "interviewee"
            and room["current_claim"].get("pending_question_heat_event_id") is not None
        ):
            return jsonify(error="Rate the previous question before typing another answer."), 403

        room["typing"][room_participant_id] = monotonic() # Update this room participant's typing time.
    return jsonify(status="ok") # Return a success status after setting the typing indicator


@app.get("/api/rooms/<code>/messages") # Retrieves messages from a specific room for a participant and indicates if their partner is currently typing
@consent_required
@screening_required
@instructions_required
def get_room_messages(code):
    room_participant_id = request.args.get("room_participant_id", "")
    try:
        after_id = max(0, int(request.args.get("after_id", "0")))
    except ValueError:
        return jsonify(error="after_id must be a non-negative integer."), 400

    with rooms_lock:
        room, room_participant_id = _bound_room(code, room_participant_id)
        if room is None or not _chat_ready(room):
            return jsonify(error="Both participants must be ready in your assigned room."), 403
        timeout_response = _room_timeout_response(room, code, room_participant_id)
        if timeout_response is not None:
            return timeout_response

        messages = [
            _message_for_client(message)
            for message in room["messages"]
            if message["id"] > after_id
            and message["id"] >= (
                room["current_claim"]["opening_message_id"]
                if room["current_claim"] is not None
                else len(room["messages"]) + 1
            )
        ]
        now = monotonic()
        seconds_remaining, transition_expired = _advance_transition(room, now)
        partner_typing = any(
            partner_id != room_participant_id and now - last < TYPING_WINDOW_SECONDS
            for partner_id, last in room["typing"].items()
        )
        current_claim = room["current_claim"]
        question_count = current_claim["interviewer_question_count"] if current_claim else 0
        question_turns_ended = bool(current_claim and current_claim.get("question_turns_ended"))
        question_type_pending = bool(
            current_claim and current_claim.get("pending_question_type_message_id") is not None
        )
        question_heat_pending = bool(
            current_claim and current_claim.get("pending_question_heat_event_id") is not None
        )
        interviewee_question_heat_turn_number = None
        if question_heat_pending and room["participants"][room_participant_id] == "interviewee":
            pending_question = next((
                message for message in room["messages"]
                if message.get("raw_event_id") == current_claim.get("pending_question_heat_event_id")
            ), None)
            if pending_question is not None:
                interviewee_question_heat_turn_number = pending_question["turn_number"]
        if question_turns_ended:
            question_number = STUDY_CONFIGURATION["questions_per_dialogue"]
        elif question_type_pending:
            # Keep both participants on the question that was sent but is not yet answerable.
            question_number = max(question_count, 1)
        elif room["next_speaker"] == "interviewee":
            question_number = max(question_count, 1)
        else:
            question_number = min(question_count + 1, STUDY_CONFIGURATION["questions_per_dialogue"])
        # A participant keeps receiving the completion signal until its page request acknowledges the transition.
        pending = room.get("transition_pending", set())
        transition_complete = transition_expired and room_participant_id in pending
        if room_participant_id not in pending:
            seconds_remaining = None
        # Report only the completion boolean, never the private shuffled claim order.
        dialogue_complete = _dialogue_complete(room, room_participant_id)
        dialogue_number = current_claim["dialogue_id"] if current_claim else None
        own_report = _dialogue_report(room, room_participant_id, dialogue_number) if current_claim else None
        own_report_inappropriate = bool(
            own_report and own_report["event_data"].get("report_inappropriate") is True
        )
        report_available = current_claim is not None and room.get("transition_end") is None
        # This response is bound to the requester; it exposes no city answer or claim truth.
        can_send = room["next_speaker"] == room["participants"][room_participant_id]
        if room["participants"][room_participant_id] == "interviewer" and question_type_pending:
            can_send = False
        if room["participants"][room_participant_id] == "interviewee" and question_heat_pending:
            can_send = False
        # Only the interviewer needs to know why the turn is paused; the category itself stays private.
        interviewer_question_type_pending = (
            question_type_pending and room["participants"][room_participant_id] == "interviewer"
        )
        interviewer_judgement_available = (
            room["participants"][room_participant_id] == "interviewer"
            and question_turns_ended
            and not question_type_pending
            and not question_heat_pending
        )
        message_timeout = _message_timeout_for_client(room, room_participant_id)
        if message_timeout and message_timeout["phase"] == "confirmation":
            # The presence decision is required before this owner's next message can be accepted.
            can_send = False
        caller_role = room["participants"][room_participant_id]

    response_data = dict(
        message_timeout=message_timeout,
        messages=messages,
        partner_typing=partner_typing,
        can_send=can_send,
        question_number=question_number,
        questions_per_dialogue=STUDY_CONFIGURATION["questions_per_dialogue"],
        question_turns_ended=question_turns_ended,
        dialogue_complete=dialogue_complete,
        seconds_remaining=seconds_remaining,
        transition_complete=transition_complete,
        dialogue_number=dialogue_number,
        report_inappropriate=own_report_inappropriate,
        report_available=report_available,
    )
    if interviewer_question_type_pending:
        # Keep category-workflow state out of the interviewee's response.
        response_data["question_type_pending"] = True
    if caller_role == "interviewer":
        # Show judgement controls only when the server accepts the next protocol step.
        response_data["judgement_available"] = interviewer_judgement_available
    if interviewee_question_heat_turn_number is not None:
        # Only the interviewee receives the rating prompt and its server-selected question number.
        response_data["question_heat_pending"] = True
        response_data["question_heat_turn_number"] = interviewee_question_heat_turn_number
    return jsonify(response_data)
