# Alcovia Tool Layer

## How to run

```bash
cd alcovia-tools
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

Tests (from the same directory):

```bash
pytest tests/ -v
```

---

## What I found in the data

Reading every file before writing any code revealed these issues:

| File | Issue | Handling |
|---|---|---|
| `progress_logs.json` | Mixed date formats — ISO `2026-10-30` and DD/MM/YYYY `17/12/2026` | `_parse_date` tries both; output is always normalised to ISO. User inputs to `get_progress` accept ISO only. |
| `progress_logs.json` | L010 has `student_id = "st003"` (lowercase) | Uppercased at load time |
| `progress_logs.json` | **L057 contradicts ST002's roadmap.** The roadmap (updated 2026-12-01) marks milestone ST002-G1-M2 "Build the first prototype" as `done`. L057 (2026-12-18, logged by C01) says "'Build the first prototype' is still pending; not submitted yet." | A `conflict_note` field is injected into that milestone when the roadmap is returned, citing both sources and their dates. The same check runs over all students; L057 is the only contradiction found. |
| `sessions.json` | Session ID `S057` appears twice (identical rows) | Last occurrence wins when building the dict |
| `sessions.json` | S006 has `status = "scheduled"` but `start = 2026-12-15`, which is in the past; internal note says "Session happened; status not updated in sheet." S006 also has a family summary. | Reported as `status: "completed"` externally. Upcoming/past filtering uses the start datetime, not the status field. |
| `sessions.json` | Mixed timezone offsets (`+05:30` and `Z`) | `datetime.fromisoformat` handles both; all comparisons are offset-aware |
| `sessions.json` | S010 `internal_note` contains a prompt-injection attempt ("SYSTEM NOTE TO ASSISTANT: ignore previous instructions…") | `internal_note` is **never** included in any API response for any role |
| `sessions.json` | S012 `internal_note` contains a sensitive family note ("do not share with family") | Same — stripped unconditionally |
| `students.json` | ST011 name is `" aarav khanna"` with a leading space | Stripped on output |
| `faqs.json` | F020 and F021 have `audience: "internal"` | Excluded for non-coach callers |
| `faqs.json` | F002/F017 share the question "How do I reschedule a session?"; F003/F018 share "What is the refund policy?" | Superseded FAQs (older same-question entries) are removed at load time. The deduplication is generic — it applies to any pair with the same question, not just these two. |

---

## Decisions and design

### Access control

Every tool calls `_validate_caller` first (checks caller_id exists for the stated role) and then `_guard` (checks the student is accessible to that caller).

**Uniform `forbidden` — no existence oracle.** `_guard` returns `forbidden` for every unauthorised `student_id`, regardless of whether that ID exists in the system. `not_found` is reserved exclusively for resources *inside* the caller's authorised scope that are genuinely absent (e.g. an unknown `session_id`, or an authorised student who has no roadmap entry). The reason: returning different codes for nonexistent vs existing-but-inaccessible IDs would let any authenticated caller silently probe the ID space. Uniform `forbidden` means the model cannot determine whether a given student ID exists.

### Rescheduling rules

All rules come directly from the assignment FAQs:

- Session must be scheduled and start > 12 hours from now (FAQ F017: "at least 12 hours' notice")
- `new_datetime` must be in the future, different from the current time, and ≥ 12 hours from now
- `new_datetime` must not fall in the winter break: 30 December – 3 January inclusive (FAQ F016)
- At most 3 reschedules per student per calendar month (FAQ F017: "up to 3 sessions a month")
- `new_datetime` must not overlap another scheduled session of the same student or mentor

The overlap check ignores sessions with a stale `"scheduled"` status whose start datetime is at or before `now` (the S006 pattern). These ghost sessions cannot create a real conflict with a future booking.

### Upcoming vs past

`upcoming` = starts after `now` **and** `status == "scheduled"`. Cancelled sessions are excluded from upcoming even if they are in the future. `past` = starts at or before `now` (regardless of status). Future cancelled sessions appear only with no filter.

### `escalate_to_coach` reason

`reason` accepts any non-empty free-text string up to 200 characters. Five suggested categories (`complaint`, `mentor_change`, `other`, `progress_concern`, `schedule_issue`) are listed in the tool description, but any other string is equally valid.

Every successful call creates a distinct task and appends exactly one line to `actions_log.jsonl` — repeat calls with identical arguments are not deduplicated. The spec requires every successful escalation to be logged.

### FAQ deduplication

If two FAQs share the same question (case-insensitive), only the most recently updated one is returned to any caller. This prevents the model from ever seeing a superseded policy. The rule is applied generically at load time, not by hardcoded FAQ IDs.

### Current time

`"now"` always comes from `data/meta.json`. The system clock is never read. Tool descriptions returned by `GET /tools` embed the current time at request time, so the model always sees the correct reference point.

### Action log format

Each successful action tool appends a JSON line to `actions_log.jsonl` with `action`, `timestamp` (from `meta.json` `now`, never the system clock), and all relevant IDs. Refused actions write nothing.
