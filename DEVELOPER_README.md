# Developer guide — Stantech Agent Tools API

A guide for AI agents and human coders working on this codebase.

## Project overview

A small **multi-tenant CRM "agent tools" API** (FastAPI + SQLAlchemy + SQLite) in a
single file, `app.py`. Two kinds of clients call it:

- **human sales reps** through a web app, and
- **an AI sales agent** that runs autonomously: it claims leads, writes notes,
  schedules follow-ups, and queues WhatsApp messages.

Several customer companies ("tenants") share one database. Every request carries
`X-Tenant-Id`; write requests also carry `X-User-Id` (the rep, or the tenant's agent
service user). Client behaviour that shapes the API contract:

- the agent **retries any call that times out** (identical request),
- it polls `GET /followups/due` every minute,
- several agent workers run **in parallel**, so two can hit the same lead at once.

### Files

| File | Purpose |
|---|---|
| `app.py` | The entire service: models, endpoints, seed |
| `test_app.py` | pytest suite (55 tests) covering all endpoints |
| `pyproject.toml` | ruff lint/format configuration |
| `.gitignore` | Ignores caches, the reseeded `crm.db`, and tooling state |
| `requirements.txt` | Runtime dependencies |
| `requirements-dev.txt` | Runtime + test/lint dependencies |
| `README.md` | Original task brief |
| `DEVELOPER_README.md` | This guide |
| `SUBMISSION_NOTE.md` | Short cover note for the submission |
| `docs/NOTES.md` | Change writeup: tickets fixed, production fixes, deliberate omissions |
| `session-transcript.md` | Complete, unedited AI session transcript |

## Prerequisites

- Python 3.10+ (developed and tested on 3.14)
- pip

## Installation

```bash
pip install -r requirements.txt          # runtime only
pip install -r requirements-dev.txt      # runtime + pytest, httpx, ruff
```

## Running the application

```bash
python app.py
```

**This reseeds `crm.db` from scratch on every run** — two tenants (Acme Motors =
tenant 1, users 1–3; Zenith Pharma = tenant 2, users 4–6), 60 leads, notes, and a few
follow-ups. Any data you wrote manually is wiped. The server listens on
`0.0.0.0:8000`.

To run *without* reseeding (keeps the existing DB):

```bash
uvicorn app:app --port 8000
```

## API documentation

Interactive docs (Swagger UI): **http://localhost:8000/docs**
ReDoc: http://localhost:8000/redoc

## Running tests

```bash
pytest test_app.py -v
```

Notes for anyone extending the suite:

- Tests run against a **throwaway in-memory SQLite** DB via a FastAPI
  `get_db` dependency override. The project `crm.db` is never touched — keep it that
  way; do not call `seed()` from tests (it drops/recreates the real DB).
- Fixture data is built directly in `_seed()` inside `test_app.py` (tenants 1–2,
  users 1–6, 25 Acme + 5 Zenith leads, notes, follow-ups).

## Lint and formatting checks

```bash
ruff check app.py test_app.py
ruff format --diff app.py test_app.py   # preview formatter changes
ruff format app.py test_app.py          # apply formatter
```

(If `ruff` is not on PATH: `python -m ruff …`.)

Config lives in `pyproject.toml`: line length 100, rules `E4/E7/E9/F` (pycodestyle
subset + pyflakes), `I` (import sort), `UP` (pyupgrade). `B008` is deliberately *not*
enabled — `Depends(...)`/`Header(...)` in parameter defaults is the FastAPI idiom.
After editing Python files, run **both** `ruff check --fix` and `ruff format`.

## Important design decisions

**Headers are the auth/tenancy boundary.** `X-Tenant-Id` is validated against the
`tenants` table (401 for unknown tenants) in the `tenant_id` dependency — one check
covers every endpoint. `X-User-Id` is resolved against that tenant in `current_user`
(401 on mismatch). There are no passwords/tokens; this is intentional for the task's
scope. Every query filters by `tenant_id` — when you add an endpoint, 404 for
cross-tenant resources rather than leaking their existence.

**Datetime convention: store naive UTC, expose aware UTC.** `FollowUp.due_at_utc`
stores naive UTC (SQLite strips tzinfo anyway). On the way out, `followup_out()`
attaches `timezone.utc` so JSON carries an explicit offset. Follow-ups are *scheduled*
in the tenant's timezone: `schedule_followup` converts the incoming local wall-clock
time through `ZoneInfo(tenant.timezone)` to UTC before storing. `due_local` is a
display string, not a machine value.

**Idempotency: first-write-wins, tenant-scoped.** `POST /messages` and
`POST /leads/{id}/followups` accept an optional `Idempotency-Key` header. A repeated
key returns the *original* row unchanged (the new payload is ignored). Uniqueness is
`(tenant_id, idempotency_key)` via a `UniqueConstraint`; a concurrent duplicate insert
is caught as `IntegrityError` and resolved by returning the winner's row. Keys are
scoped per tenant — the same key in another tenant is a different operation.

**Claiming a lead is a single conditional UPDATE.** `claim_lead` issues
`UPDATE … SET owner_id = :user WHERE … AND owner_id IS NULL` so parallel workers
cannot both win the race. Outcomes: row updated → 200 (idempotent retry by the same
user also returns 200); owned by someone else → 409; unknown lead → 404. Stage flips
`new → contacted` only for the winner.

**Product rules are intentional — keep them.** In particular: *only the lead's owner
(or a user with `is_agent=True`) may add a note to an owned lead* (`add_note`).
Do not "fix" this check.

**The agent must be able to complete follow-ups.** `POST /followups/{id}/done`
(idempotent, requires `X-User-Id`) sets `done=True`; `/followups/due` only returns
`done=False` rows. Without this the poll-every-minute agent would re-act forever.

**Search uses parameterized raw SQL on purpose.** The comment in `list_leads` records
why (ORM `ilike` was slow on big tenants). The query is fully parameterized — never
interpolate request data into SQL strings.

**Seed data is deterministic** (`random.Random(42)`) and includes known search targets
(`O'Brien`, `D'Souza`) and a confidential cross-tenant note (Zenith lead 50) used to
test isolation. Both tenants are seeded with `Asia/Kolkata` (UTC+5:30).

**Scope choices** (see `docs/NOTES.md` for the full list): duplicate `POST /leads` /
`POST /notes` on retry are not deduped (low harm), `GET /messages` is unbounded, and
no audit columns (`created_by` on follow-ups) were added — flagged as product
decisions, not bugs.
