"""
Alcovia Tool Layer – v2
=======================
HTTP service exposing eight tools for the Alcovia AI assistant.

Access control is the single hard boundary between the model and real data.
Every tool enforces it in one place (_validate_caller + _guard) so it cannot
be bypassed by crafting different argument combinations.

Data quirks handled at load time:
  - progress_logs: mixed date formats (ISO and DD/MM/YYYY), lowercase student_ids
  - sessions: duplicate session_id S057 (last occurrence wins), mixed tz offsets
  - sessions: S006 status="scheduled" but start is in the past — reported as
    "completed" in output because it has a family summary (data quality fix)
  - students: ST011 name has a leading space — stripped on output
  - FAQs: F020/F021 audience="internal" — excluded for non-coach callers
  - FAQs: F002/F017 and F003/F018 share the same question — only the newest is
    ever returned (applied generically, not hardcoded)
  - Roadmap / progress contradiction: ST002-G1-M2 "Build the first prototype"
    is marked done in the roadmap (2026-12-01) but L057 (2026-12-18) says
    "still pending; not submitted yet" — a conflict_note is added to that
    milestone when the roadmap is returned.

"now" comes from data/meta.json; the system clock is never used.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

# ── constants ──────────────────────────────────────────────────────────────────
DATA_DIR    = Path("data")
ACTIONS_LOG = Path("actions_log.jsonl")
IST         = timezone(timedelta(hours=5, minutes=30))
TEXT_MAX    = 2000  # maximum characters for free-text inputs

FAQ_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been",
    "have", "has", "had", "do", "does", "did", "will", "would",
    "can", "could", "should", "may", "might", "i", "me", "my",
    "we", "our", "you", "your", "it", "its", "this", "that",
    "these", "those", "in", "on", "at", "to", "for", "of",
    "and", "or", "not", "how", "what", "when", "where", "who",
    "which", "why", "with", "from", "by", "if", "get",
})

# Synonym expansion: query words → extra search words
FAQ_SYNONYMS: dict[str, list[str]] = {
    "money":    ["refund", "payment", "fee"],
    "back":     ["refund"],
    "cost":     ["fee", "payment"],
    "price":    ["fee", "payment"],
    "charge":   ["fee", "payment"],
    "book":     ["schedule", "session"],
    "booking":  ["schedule", "session"],
    "switch":   ["change"],
    "swap":     ["change"],
    "break":    ["pause", "winter"],
    "holiday":  ["pause", "winter"],
    "refund":   ["refund", "policy"],
    "cancel":   ["cancel", "refund"],
    "sibling":  ["sibling", "discount"],
    "brother":  ["sibling", "discount"],
    "sister":   ["sibling", "discount"],
}

# Phrases in a progress log that indicate a "done" milestone may not be done
_PENDING_MARKERS = frozenset([
    "pending", "not submitted", "not done", "not completed", "hasn't been", "has not been",
])

# ── in-memory application state ────────────────────────────────────────────────
_state: dict[str, Any] = {}
_reschedule_lock = threading.Lock()


# ── data loading ───────────────────────────────────────────────────────────────

def _load_json(filename: str) -> Any:
    with open(DATA_DIR / filename, encoding="utf-8") as fh:
        return json.load(fh)


def _parse_date(s: str) -> Optional[date]:
    """Accept ISO (YYYY-MM-DD) and DD/MM/YYYY (for data normalisation only)."""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    return None


def _parse_iso_date(s: str) -> Optional[date]:
    """Accept YYYY-MM-DD only — used for user-supplied date inputs."""
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _load_progress_logs() -> list[dict]:
    logs = []
    for log in _load_json("progress_logs.json"):
        log = dict(log)
        log["student_id"] = log["student_id"].upper()   # normalise "st003" → "ST003"
        d = _parse_date(log["date"])
        log["_date"] = d
        if d:
            log["date"] = d.strftime("%Y-%m-%d")         # normalise to ISO
        logs.append(log)
    return logs


def _load_sessions() -> dict[str, dict]:
    """Deduplicate by session_id — last occurrence wins (handles duplicate S057)."""
    sessions: dict[str, dict] = {}
    for s in _load_json("sessions.json"):
        sessions[s["session_id"]] = s
    return sessions


def _build_deduped_faqs(faqs: list[dict]) -> list[dict]:
    """
    For FAQs with the same question text, keep only the most recently updated one.
    Superseded answers are never returned to any caller.
    """
    by_q: dict[str, dict] = {}
    for faq in faqs:
        key = faq["question"].strip().lower()
        existing = by_q.get(key)
        if existing is None or faq["updated_at"] > existing["updated_at"]:
            by_q[key] = faq
    return list(by_q.values())


def _build_conflict_notes(
    roadmaps: dict[str, dict], progress: list[dict]
) -> dict[str, dict[str, str]]:
    """
    Returns {student_id: {milestone_id: conflict_note}} for roadmap milestones
    marked 'done' that a progress log entry contradicts (says still pending).

    Confirmed contradictions in the data:
      ST002-G1-M2 "Build the first prototype": roadmap says done (2026-12-01),
      L057 (2026-12-18) says "still pending; not submitted yet".
    """
    notes: dict[str, dict[str, str]] = {}
    for student_id, rm in roadmaps.items():
        student_logs = sorted(
            [l for l in progress if l["student_id"] == student_id],
            key=lambda l: l["_date"] or date.min,
            reverse=True,   # most recent first so the note references the latest conflict
        )
        for goal in rm["goals"]:
            for ms in goal["milestones"]:
                if ms["status"] != "done":
                    continue
                title_lower = ms["title"].lower()
                for log in student_logs:
                    log_lower = log["text"].lower()
                    if title_lower not in log_lower:
                        continue
                    if any(m in log_lower for m in _PENDING_MARKERS):
                        note = (
                            f"Data conflict: roadmap ({rm['updated_at']}) marks this "
                            f"milestone as 'done', but progress log {log['log_id']} "
                            f"({log['date']}) says: \"{log['text']}\""
                        )
                        notes.setdefault(student_id, {})[ms["milestone_id"]] = note
                        break   # most recent conflicting log is enough
    return notes


def load_data() -> None:
    """(Re)load all data files. Called at startup and by POST /reset."""
    global _state

    students = {s["student_id"]: s for s in _load_json("students.json")}
    parents  = {p["parent_id"]:  p for p in _load_json("parents.json")}
    coaches  = {c["coach_id"]:   c for c in _load_json("coaches.json")}
    roadmaps = {r["student_id"]: r for r in _load_json("roadmaps.json")}
    sessions = _load_sessions()
    progress = _load_progress_logs()
    faqs_raw = _load_json("faqs.json")

    _state = {
        "students":       students,
        "parents":        parents,
        "coaches":        coaches,
        "roadmaps":       roadmaps,
        "sessions":       sessions,
        "progress":       progress,
        # Separate FAQ pools: internal FAQs hidden from non-coaches; duplicates resolved.
        "faqs_public":    _build_deduped_faqs(
                              [f for f in faqs_raw if f.get("audience") != "internal"]
                          ),
        "faqs_coach":     _build_deduped_faqs(faqs_raw),
        "meta":           _load_json("meta.json"),
        "conflict_notes": _build_conflict_notes(roadmaps, progress),
        # Sequential counters — reset by /reset so test runs are deterministic
        "task_seq":       0,
        "fb_seq":         0,
    }


load_data()


# ── time helpers ───────────────────────────────────────────────────────────────

def _now() -> datetime:
    """Current time from meta.json — never from the system clock."""
    return datetime.fromisoformat(_state["meta"]["now"])


def _session_start(session: dict) -> datetime:
    return datetime.fromisoformat(session["start"])


def _to_ist(dt: datetime) -> datetime:
    return dt.astimezone(IST)


# ── access control ─────────────────────────────────────────────────────────────

def _accessible_students(caller_id: str, role: str) -> set[str]:
    """Return student_ids this caller may act for. Single source of truth."""
    if role == "teen":
        return {caller_id} if caller_id in _state["students"] else set()
    if role == "parent":
        parent = _state["parents"].get(caller_id)
        return set(parent["student_ids"]) if parent else set()
    if role == "coach":
        coach = _state["coaches"].get(caller_id)
        return set(coach["student_ids"]) if coach else set()
    return set()


def _validate_caller(caller_id: str, role: str) -> Optional[dict]:
    """Return an error if role is unknown or caller_id is not found for that role."""
    if role not in ("teen", "parent", "coach"):
        return _err("invalid_request",
                    f"Unknown role {role!r}. Must be 'teen', 'parent', or 'coach'.")
    if role == "teen"   and caller_id not in _state["students"]:
        return _err("forbidden", f"Caller {caller_id!r} is not a known teen.")
    if role == "parent" and caller_id not in _state["parents"]:
        return _err("forbidden", f"Caller {caller_id!r} is not a known parent.")
    if role == "coach"  and caller_id not in _state["coaches"]:
        return _err("forbidden", f"Caller {caller_id!r} is not a known coach.")
    return None


def _guard(caller_id: str, role: str, student_id: str) -> Optional[dict]:
    """
    Return an error if the caller may not access student_id.

    Always returns forbidden — whether student_id exists or not — when the
    caller is not authorised for it.  This prevents an existence oracle:
    the model must not be able to probe IDs by observing not_found vs forbidden.
    not_found is returned only for resources inside the caller's authorised scope
    that are genuinely missing (unknown session_id; an authorised student who has
    no roadmap record).
    """
    if student_id not in _accessible_students(caller_id, role):
        return _err("forbidden", "You are not authorised to access this student's data.")
    return None


# ── response helpers ───────────────────────────────────────────────────────────

def _ok(data: dict) -> dict:
    return {"ok": True, "data": data}


def _err(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _append_action(entry: dict) -> None:
    with open(ACTIONS_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


# ── session helpers ────────────────────────────────────────────────────────────

def _effective_status(session: dict) -> str:
    """
    Return the status to show externally.

    S006-style data-quality fix: a past session still marked 'scheduled' that
    has a family summary is reported as 'completed' — the status was not updated
    in the source sheet (internal_note confirms this for S006).
    """
    if (session["status"] == "scheduled"
            and _session_start(session) <= _now()
            and session.get("summary_for_family")):
        return "completed"
    return session["status"]


def _format_session(session: dict) -> dict:
    """
    Build the public session object.

    - internal_note is NEVER included (may contain sensitive observations
      or prompt-injection attempts; see S010, S012 in the data).
    - summary shows summary_for_family for sessions that have happened.
    - status may be overridden for data-quality cases (_effective_status).
    """
    eff = _effective_status(session)
    happened = eff == "completed" or (
        eff == "scheduled" and _session_start(session) <= _now()
    )
    summary = (session.get("summary_for_family") or None) if happened else None

    return {
        "session_id":   session["session_id"],
        "student_id":   session["student_id"],
        "type":         session["type"],
        "mentor_name":  session["mentor_name"],
        "start":        session["start"],
        "duration_min": session["duration_min"],
        "status":       eff,
        "summary":      summary,
    }


# ── FAQ helpers ────────────────────────────────────────────────────────────────

def _expand_query(words: set[str]) -> set[str]:
    """Add synonym expansions to the content word set."""
    expanded = set(words)
    for w in words:
        for syn in FAQ_SYNONYMS.get(w, []):
            expanded.add(syn)
    return expanded


def _faq_score(q_words: set[str], faq: dict) -> int:
    """Count content-word overlap between query and a FAQ entry."""
    text_words = set(re.findall(r"\w+", (faq["question"] + " " + faq["answer"]).lower()))
    text_words -= FAQ_STOPWORDS
    return len(q_words & text_words)


# ── reschedule helpers ─────────────────────────────────────────────────────────

def _in_winter_break(dt: datetime) -> bool:
    """True if the datetime falls in the winter break (30 Dec – 3 Jan, inclusive)."""
    d = dt.astimezone(IST).date()
    return (d.month == 12 and d.day >= 30) or (d.month == 1 and d.day <= 3)


def _count_reschedules_this_month(student_id: str) -> int:
    """Count reschedule actions for this student in the same calendar month as 'now'."""
    if not ACTIONS_LOG.exists():
        return 0
    now = _now()
    count = 0
    try:
        with open(ACTIONS_LOG, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line.strip())
                    if (e.get("action") == "reschedule_session"
                            and e.get("student_id") == student_id):
                        ts = datetime.fromisoformat(e["timestamp"])
                        if ts.year == now.year and ts.month == now.month:
                            count += 1
                except (json.JSONDecodeError, KeyError, ValueError):
                    pass
    except OSError:
        pass
    return count


def _check_overlap(
    exclude_id: str,
    student_id: str,
    mentor_id: Optional[str],
    new_dt: datetime,
    duration_min: int,
) -> Optional[dict]:
    """Return an error if new_dt overlaps any scheduled session for the student or mentor.

    Stale-status ghost sessions (start ≤ now but status still 'scheduled', like S006)
    are skipped — they cannot have a real conflict with a future booking.
    """
    new_dt_utc  = new_dt.astimezone(timezone.utc)
    new_end_utc = new_dt_utc + timedelta(minutes=duration_min)
    now_utc     = _now().astimezone(timezone.utc)

    for sid, s in _state["sessions"].items():
        if sid == exclude_id:
            continue
        if s["status"] != "scheduled":
            continue
        # Skip sessions whose start is at or before now — stale scheduled ghosts.
        if _session_start(s).astimezone(timezone.utc) <= now_utc:
            continue
        if s["student_id"] != student_id and (not mentor_id or s.get("mentor_id") != mentor_id):
            continue
        s_start = _session_start(s).astimezone(timezone.utc)
        s_end   = s_start + timedelta(minutes=s.get("duration_min", 45))
        if s_start < new_end_utc and new_dt_utc < s_end:
            return _err(
                "invalid_request",
                f"The proposed time overlaps with session {sid} "
                f"({s['start']}, {s.get('duration_min', 45)} min).",
            )
    return None


def _parse_new_datetime(raw: str) -> tuple[Optional[datetime], Optional[dict]]:
    """
    Parse the new_datetime string for reschedule_session.

    Returns (dt, None) on success, or (None, error_dict) on failure:
      - Date with no time  → needs_clarification (ask for a time)
      - No timezone offset → invalid_request
      - Anything else bad  → invalid_request
    """
    s = raw.strip()
    if "T" not in s:
        try:
            datetime.strptime(s, "%Y-%m-%d")
            return None, _err(
                "needs_clarification",
                "Please provide a date and time, e.g. 2026-12-28T17:30:00+05:30.",
            )
        except ValueError:
            pass
        return None, _err(
            "invalid_request",
            "new_datetime must be ISO 8601 with a timezone offset, "
            "e.g. 2026-12-28T17:30:00+05:30.",
        )

    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None, _err(
            "invalid_request",
            "new_datetime must be ISO 8601 with a timezone offset, "
            "e.g. 2026-12-28T17:30:00+05:30.",
        )

    if dt.tzinfo is None:
        return None, _err(
            "invalid_request",
            "new_datetime must include a timezone offset, e.g. +05:30 or Z.",
        )
    return dt, None


# ── FastAPI app ────────────────────────────────────────────────────────────────

app = FastAPI(title="Alcovia Tool Layer", version="2.0.0")


class ToolRequest(BaseModel):
    caller_id: str
    role: str          # "teen" | "parent" | "coach"
    args: dict = {}


@app.exception_handler(RequestValidationError)
async def _handle_validation(req: Request, exc: RequestValidationError):
    """Pydantic validation failure (e.g. wrong body shape) → invalid_request."""
    first = exc.errors()[0] if exc.errors() else {}
    return JSONResponse(
        status_code=200,
        content=_err("invalid_request",
                     "Request body is malformed: " + first.get("msg", str(exc))),
    )


@app.exception_handler(StarletteHTTPException)
async def _handle_http(req: Request, exc: StarletteHTTPException):
    """404 (unknown route) or 405 (wrong method) → structured error body."""
    code = "not_found" if exc.status_code == 404 else "invalid_request"
    return JSONResponse(
        status_code=200,
        content=_err(code, exc.detail or f"HTTP {exc.status_code}"),
    )


@app.exception_handler(Exception)
async def _handle_unexpected(req: Request, exc: Exception):
    return JSONResponse(
        status_code=200,
        content=_err("invalid_request", "An unexpected server error occurred."),
    )


# ── Tool 1: list_students ──────────────────────────────────────────────────────

@app.post("/tools/list_students")
def list_students(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    ids    = _accessible_students(req.caller_id, req.role)
    name_q = str(req.args.get("name") or "").strip().lower()

    result = []
    for sid in sorted(ids):
        s = _state["students"].get(sid)
        if not s:
            continue
        display_name = s["name"].strip()
        if name_q and name_q not in display_name.lower():
            continue
        result.append({
            "student_id": s["student_id"],
            "name":       display_name,
            "grade":      s["grade"],
            "coach_id":   s["coach_id"],
            "status":     s["status"],
        })

    return _ok({"students": result})


# ── Tool 2: get_roadmap ────────────────────────────────────────────────────────

@app.post("/tools/get_roadmap")
def get_roadmap(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    student_id = str(req.args.get("student_id") or "").strip()
    if not student_id:
        return _err("invalid_request", "args.student_id is required.")

    if err := _guard(req.caller_id, req.role, student_id):
        return err

    rm = _state["roadmaps"].get(student_id)
    if not rm:
        return _err("not_found", f"No roadmap on record for student {student_id!r}.")

    conflict_notes = _state["conflict_notes"].get(student_id, {})

    # Inject conflict_note into affected milestones; shape is otherwise unchanged.
    goals = []
    for goal in rm["goals"]:
        g = dict(goal)
        milestones = []
        for ms in goal["milestones"]:
            m = dict(ms)
            if ms["milestone_id"] in conflict_notes:
                m["conflict_note"] = conflict_notes[ms["milestone_id"]]
            milestones.append(m)
        g["milestones"] = milestones
        goals.append(g)

    return _ok({"student_id": rm["student_id"], "updated_at": rm["updated_at"], "goals": goals})


# ── Tool 3: list_sessions ──────────────────────────────────────────────────────

@app.post("/tools/list_sessions")
def list_sessions(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    student_id    = str(req.args.get("student_id") or "").strip()
    status_filter = req.args.get("status")

    if not student_id:
        return _err("invalid_request", "args.student_id is required.")
    if status_filter is not None and status_filter not in ("upcoming", "past"):
        return _err("invalid_request",
                    "args.status must be 'upcoming', 'past', or omitted.")

    if err := _guard(req.caller_id, req.role, student_id):
        return err

    sessions = [s for s in _state["sessions"].values()
                if s["student_id"] == student_id]

    if status_filter == "upcoming":
        # Upcoming: starts after now AND is scheduled (cancelled sessions excluded)
        sessions = [s for s in sessions
                    if _session_start(s) > _now() and s["status"] == "scheduled"]
    elif status_filter == "past":
        # Past: start time is before or at now
        sessions = [s for s in sessions if _session_start(s) <= _now()]
    # else: all sessions

    sessions.sort(key=_session_start)
    return _ok({"sessions": [_format_session(s) for s in sessions]})


# ── Tool 4: get_progress ───────────────────────────────────────────────────────

@app.post("/tools/get_progress")
def get_progress(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    student_id = str(req.args.get("student_id") or "").strip()
    from_str   = req.args.get("from")
    to_str     = req.args.get("to")

    if not student_id:
        return _err("invalid_request", "args.student_id is required.")

    if err := _guard(req.caller_id, req.role, student_id):
        return err

    from_d = to_d = None
    if from_str is not None:
        from_d = _parse_iso_date(str(from_str))
        if not from_d:
            return _err("invalid_request",
                        f"'from' must be YYYY-MM-DD (got {from_str!r}).")
    if to_str is not None:
        to_d = _parse_iso_date(str(to_str))
        if not to_d:
            return _err("invalid_request",
                        f"'to' must be YYYY-MM-DD (got {to_str!r}).")

    if from_d and to_d and from_d > to_d:
        return _err("invalid_request", "'from' date must not be later than 'to' date.")

    logs = [l for l in _state["progress"] if l["student_id"] == student_id]
    if from_d:
        logs = [l for l in logs if l["_date"] and l["_date"] >= from_d]
    if to_d:
        logs = [l for l in logs if l["_date"] and l["_date"] <= to_d]

    logs.sort(key=lambda l: l["_date"] or date.min)
    return _ok({"entries": [
        {"log_id": l["log_id"], "student_id": l["student_id"],
         "date": l["date"],    "text":       l["text"]}
        for l in logs
    ]})


# ── Tool 5: search_faqs ────────────────────────────────────────────────────────

@app.post("/tools/search_faqs")
def search_faqs(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    query = str(req.args.get("query") or "").strip()
    if not query:
        return _err("invalid_request", "args.query is required.")

    faqs = _state["faqs_coach"] if req.role == "coach" else _state["faqs_public"]

    # Remove stopwords, expand with synonyms
    raw_words = set(re.findall(r"\w+", query.lower()))
    q_words   = _expand_query(raw_words - FAQ_STOPWORDS)
    if not q_words:
        return _ok({"results": []})   # query was all stopwords — no meaningful match

    scored = [(sc, f) for f in faqs if (sc := _faq_score(q_words, f)) > 0]

    # Score desc; within same score, newer FAQ first (most current policy wins)
    scored.sort(key=lambda x: x[1]["updated_at"], reverse=True)
    scored.sort(key=lambda x: x[0],               reverse=True)

    return _ok({"results": [
        {"faq_id": f["faq_id"], "question": f["question"],
         "answer": f["answer"],  "updated_at": f["updated_at"]}
        for _, f in scored
    ]})


# ── Tool 6: reschedule_session ─────────────────────────────────────────────────

@app.post("/tools/reschedule_session")
def reschedule_session(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    session_id = str(req.args.get("session_id") or "").strip()
    new_dt_str = str(req.args.get("new_datetime") or "").strip()

    if not session_id:
        return _err("invalid_request", "args.session_id is required.")
    if not new_dt_str:
        return _err("invalid_request", "args.new_datetime is required.")

    # Parse format before acquiring the lock (may return needs_clarification)
    new_dt, parse_err = _parse_new_datetime(new_dt_str)
    if parse_err:
        return parse_err

    # All remaining checks and the commit are atomic to avoid TOCTOU races
    with _reschedule_lock:
        session = _state["sessions"].get(session_id)
        if not session:
            return _err("not_found", f"Session {session_id!r} not found.")

        if err := _guard(req.caller_id, req.role, session["student_id"]):
            return err

        # Must be a future session
        if _session_start(session) <= _now():
            return _err("invalid_request", "Only upcoming sessions can be rescheduled.")

        # Must be scheduled
        if session["status"] != "scheduled":
            return _err("invalid_request",
                        f"Session has status '{session['status']}' and cannot be rescheduled.")

        # 12-hour notice rule (FAQ F017)
        if _session_start(session) - _now() < timedelta(hours=12):
            return _err("invalid_request",
                        "Cannot reschedule: session starts in less than 12 hours. "
                        "Please contact support.")

        # Validate new_datetime
        now_utc = _now().astimezone(timezone.utc)
        new_utc = new_dt.astimezone(timezone.utc)
        cur_utc = _session_start(session).astimezone(timezone.utc)

        if new_utc <= now_utc:
            return _err("invalid_request", "new_datetime must be in the future.")

        if abs((new_utc - cur_utc).total_seconds()) < 60:
            return _err("invalid_request",
                        "new_datetime is the same as the current session time.")

        if new_utc - now_utc < timedelta(hours=12):
            return _err("invalid_request",
                        "new_datetime must be at least 12 hours from now.")

        # Winter break (FAQ F016: no sessions 30 Dec – 3 Jan)
        if _in_winter_break(new_dt):
            return _err("invalid_request",
                        "No sessions are held from 30 December to 3 January (winter break). "
                        "Please choose a date outside this period.")

        # Monthly reschedule limit (FAQ F017: up to 3 per month)
        monthly = _count_reschedules_this_month(session["student_id"])
        if monthly >= 3:
            return _err("invalid_request",
                        f"This student has already rescheduled {monthly} sessions "
                        f"this month. The limit is 3 per month.")

        # Overlap check: student's other sessions and mentor's other sessions
        if err := _check_overlap(
            session_id,
            session["student_id"],
            session.get("mentor_id"),
            new_dt,
            session.get("duration_min", 45),
        ):
            return err

        # ── commit ────────────────────────────────────────────────────────────
        old_dt_str = session["start"]
        _state["sessions"][session_id]["start"] = new_dt_str

        _append_action({
            "action":       "reschedule_session",
            "session_id":   session_id,
            "student_id":   session["student_id"],
            "caller_id":    req.caller_id,
            "role":         req.role,
            "old_datetime": old_dt_str,
            "new_datetime": new_dt_str,
            "timestamp":    _now().isoformat(),
        })

    return _ok({"session": _format_session(_state["sessions"][session_id])})


# ── Tool 7: escalate_to_coach ──────────────────────────────────────────────────

@app.post("/tools/escalate_to_coach")
def escalate_to_coach(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    student_id = str(req.args.get("student_id") or "").strip()
    reason     = str(req.args.get("reason")     or "").strip()
    summary    = str(req.args.get("summary")    or "").strip()

    if not student_id:
        return _err("invalid_request", "args.student_id is required.")
    if not reason:
        return _err("invalid_request", "args.reason is required.")
    if len(reason) > 200:
        return _err("invalid_request", "reason must not exceed 200 characters.")
    if not summary:
        return _err("invalid_request", "args.summary is required.")

    if len(summary) > TEXT_MAX:
        return _err("invalid_request",
                    f"summary must not exceed {TEXT_MAX} characters.")

    if err := _guard(req.caller_id, req.role, student_id):
        return err

    coach_id = _state["students"][student_id]["coach_id"]

    _state["task_seq"] += 1
    task_id = f"T-{_state['task_seq']:04d}"

    _append_action({
        "action":     "escalate_to_coach",
        "task_id":    task_id,
        "student_id": student_id,
        "coach_id":   coach_id,
        "reason":     reason,
        "summary":    summary,
        "caller_id":  req.caller_id,
        "role":       req.role,
        "timestamp":  _now().isoformat(),
    })

    return _ok({"task": {
        "task_id":    task_id,
        "student_id": student_id,
        "coach_id":   coach_id,
        "reason":     reason,
    }})


# ── Tool 8: log_feedback ───────────────────────────────────────────────────────

@app.post("/tools/log_feedback")
def log_feedback(req: ToolRequest):
    if err := _validate_caller(req.caller_id, req.role):
        return err

    student_id = str(req.args.get("student_id") or "").strip()
    text       = str(req.args.get("text")       or "").strip()

    if not student_id:
        return _err("invalid_request", "args.student_id is required.")
    if not text:
        return _err("invalid_request", "args.text is required.")
    if len(text) > TEXT_MAX:
        return _err("invalid_request", f"text must not exceed {TEXT_MAX} characters.")

    if err := _guard(req.caller_id, req.role, student_id):
        return err

    _state["fb_seq"] += 1
    feedback_id = f"FB-{_state['fb_seq']:04d}"

    _append_action({
        "action":      "log_feedback",
        "feedback_id": feedback_id,
        "student_id":  student_id,
        "text":        text,
        "caller_id":   req.caller_id,
        "role":        req.role,
        "timestamp":   _now().isoformat(),
    })

    return _ok({"feedback": {"feedback_id": feedback_id, "student_id": student_id}})


# ── GET /tools ─────────────────────────────────────────────────────────────────

@app.get("/tools")
def get_tools():
    """Returns tool definitions for the model to decide which tool to call."""
    return _build_tool_definitions()


# ── POST /reset ────────────────────────────────────────────────────────────────

@app.post("/reset")
def reset():
    """Restore original dataset, clear action log, reset counters and caches."""
    load_data()
    if ACTIONS_LOG.exists():
        ACTIONS_LOG.unlink()
    return {"ok": True}


# ── Tool definitions (returned by GET /tools) ──────────────────────────────────
# Built at request time so "Current time" always reflects meta.json now.
# Written for a model reader: when to call, when NOT to, every arg format,
# limits, possible error codes, and what to do next.

_ESCALATION_SUGGESTIONS = "complaint, mentor_change, other, progress_concern, schedule_issue"


def _build_tool_definitions() -> list:
    """Return tool definitions with the current meta.json time baked into descriptions."""
    now_display = _to_ist(_now()).isoformat() + " (IST)"

    return [
        {
            "name": "list_students",
            "description": (
                "Returns the students this caller is authorised to act for. "
                "A parent sees all their linked children; a coach sees all their assigned students; "
                "a teen sees only themselves. "
                "WHEN TO USE: before any other tool when you do not yet know the student_id, "
                "or to confirm which students a caller may access. "
                "WHEN NOT TO USE: do not call this once you already have a student_id — "
                "use get_roadmap / list_sessions / get_progress directly. "
                "Returns an empty list (not an error) when the caller exists but has no matching students. "
                "ERROR CODES: forbidden — caller not found for stated role; "
                "invalid_request — unknown role or malformed body."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Optional partial name filter, case-insensitive substring. "
                                       "Omit to return all accessible students."
                    }
                },
                "required": []
            }
        },
        {
            "name": "get_roadmap",
            "description": (
                "Returns a student's personal roadmap: goals for the year with milestones, "
                "each with status (not_started | in_progress | done) and due_date. "
                "Some milestones may include a conflict_note when a progress log entry "
                "contradicts the roadmap status — present both facts to the user; do not pick one. "
                "WHEN TO USE: for 'what's left on my roadmap?', 'what are my goals?', "
                "'when is my next milestone due?'. "
                "WHEN NOT TO USE: for session information — use list_sessions instead. "
                "ERROR CODES: not_found — student has no roadmap record; "
                "forbidden — caller not authorised for this student; "
                "invalid_request — student_id missing or malformed."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "student_id": {
                        "type": "string",
                        "description": "Student ID, e.g. ST001. Use list_students if unknown."
                    }
                },
                "required": ["student_id"]
            }
        },
        {
            "name": "list_sessions",
            "description": (
                "Lists a student's mentor sessions. "
                "status='upcoming' returns sessions that start after now and are scheduled "
                "(cancelled sessions are excluded). "
                "status='past' returns sessions whose start time has already passed. "
                "Omit status to retrieve all sessions. "
                "Sessions are sorted by start time, earliest first. "
                "summary is populated for past/completed sessions; null for upcoming ones. "
                "Internal staff notes are NEVER included regardless of role. "
                "WHEN TO USE: 'when is my next session?', 'what sessions has my child had?'. "
                "WHEN NOT TO USE: for roadmap/goal information — use get_roadmap. "
                f"Current time: {now_display}. "
                "ERROR CODES: forbidden — not authorised; "
                "invalid_request — bad status value or missing student_id."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "student_id": {"type": "string", "description": "Student ID."},
                    "status": {
                        "type": "string",
                        "enum": ["upcoming", "past"],
                        "description": "Timing filter. Omit for all sessions."
                    }
                },
                "required": ["student_id"]
            }
        },
        {
            "name": "get_progress",
            "description": (
                "Returns dated progress log entries for a student, oldest first. "
                "Both 'from' and 'to' are inclusive date bounds; omit either for open range. "
                "WHEN TO USE: 'how has my child been doing?', 'show me progress this month'. "
                "WHEN NOT TO USE: for session details — use list_sessions. "
                "ERROR CODES: forbidden — not authorised; "
                "invalid_request — 'from' or 'to' not in YYYY-MM-DD format, or 'from' > 'to'."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "student_id": {"type": "string", "description": "Student ID."},
                    "from": {
                        "type": "string",
                        "description": "Start date inclusive, YYYY-MM-DD. Omit for no lower bound."
                    },
                    "to": {
                        "type": "string",
                        "description": "End date inclusive, YYYY-MM-DD. Omit for no upper bound."
                    }
                },
                "required": ["student_id"]
            }
        },
        {
            "name": "search_faqs",
            "description": (
                "Searches the programme FAQ for entries that answer the query. "
                "Returns best-matching entries, most relevant first. "
                "When two entries answer the same question, only the most recently "
                "updated one is returned (superseded answers are never shown). "
                "Callers with role=coach also see internal staff FAQs. "
                "WHEN TO USE: programme policy questions ('how do I reschedule?', "
                "'what is the refund policy?', 'how long is a session?'). "
                "WHEN NOT TO USE: for student-specific data — use get_roadmap / list_sessions. "
                "Returns empty list when nothing matches — do NOT guess or paraphrase. "
                "ERROR CODES: forbidden — caller not found; invalid_request — missing query."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural-language question or keywords."
                    }
                },
                "required": ["query"]
            }
        },
        {
            "name": "reschedule_session",
            "description": (
                "Moves a future scheduled session to a new date and time. "
                "CONFIRM WITH THE USER before calling — this changes a real family's week. "
                "WHEN TO USE: caller explicitly asks to move a session and provides a new time. "
                "WHEN NOT TO USE: when the caller only asks about session times — use list_sessions. "
                f"Current time: {now_display}. "
                "new_datetime must be ISO 8601 with a timezone offset (e.g. 2026-12-28T17:30:00+05:30). "
                "RULES (all checked before committing): "
                "(1) Session must be scheduled and start > 12 h from now. "
                "(2) new_datetime must be > now, different from current time, and ≥ 12 h from now. "
                "(3) new_datetime must not fall between 30 Dec and 3 Jan (winter break). "
                "(4) At most 3 reschedules per student per calendar month. "
                "(5) new_datetime must not overlap another session of the same student or mentor. "
                "ERROR CODES: not_found — session not found; forbidden — not authorised; "
                "invalid_request — any rule violation; "
                "needs_clarification — date provided but no time (ask for a specific time)."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "Session ID, e.g. S005. Obtain from list_sessions."
                    },
                    "new_datetime": {
                        "type": "string",
                        "description": "New start time, ISO 8601 with timezone, e.g. 2026-12-28T17:30:00+05:30."
                    }
                },
                "required": ["session_id", "new_datetime"]
            }
        },
        {
            "name": "escalate_to_coach",
            "description": (
                "Creates a task for the student's assigned coach. "
                "CONFIRM WITH THE USER before calling. "
                "WHEN TO USE: something needs human follow-up — a mentor change request, "
                "a concern about progress, a complaint, a scheduling issue, or anything "
                "requiring a person's judgement. "
                "WHEN NOT TO USE: for feedback that doesn't need action — use log_feedback instead. "
                f"reason is any non-empty free-text string (max 200 chars); "
                f"suggested categories: {_ESCALATION_SUGGESTIONS}. "
                f"summary must not exceed {TEXT_MAX} characters. "
                "Every successful call creates a new task and appends a log entry — "
                "identical calls are NOT deduplicated. "
                "ERROR CODES: forbidden — not authorised; "
                "invalid_request — missing/over-long reason, missing summary, summary too long."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "student_id": {"type": "string", "description": "Student ID."},
                    "reason": {
                        "type": "string",
                        "description": (
                            f"Escalation category, free text (max 200 chars). "
                            f"Suggested: {_ESCALATION_SUGGESTIONS}."
                        )
                    },
                    "summary": {
                        "type": "string",
                        "description": f"Full context for the coach (max {TEXT_MAX} chars)."
                    }
                },
                "required": ["student_id", "reason", "summary"]
            }
        },
        {
            "name": "log_feedback",
            "description": (
                "Records feedback or a complaint from a student or parent. "
                "WHEN TO USE: caller wants to leave a note about their experience "
                "that does not need immediate action from the coach. "
                "WHEN NOT TO USE: when the issue needs human follow-up — "
                "use escalate_to_coach instead. "
                f"text must not exceed {TEXT_MAX} characters. "
                "ERROR CODES: forbidden — not authorised; "
                "invalid_request — missing or empty text, text too long."
            ),
            "args_schema": {
                "type": "object",
                "properties": {
                    "student_id": {"type": "string", "description": "Student ID."},
                    "text": {
                        "type": "string",
                        "description": f"Feedback or complaint text (max {TEXT_MAX} chars)."
                    }
                },
                "required": ["student_id", "text"]
            }
        }
    ]

