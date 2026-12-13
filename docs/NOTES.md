# Submission note

## Technical handoff

**Changes.** Three support tickets fixed: follow-ups convert tenant-local time to UTC
before storage (#4127); lead search is parameterized, closing both the apostrophe crash
and an SQL-injection hole (#4131); pagination returns exactly `page_size` rows with no
boundary repeats (#4140). Production fixes: cross-tenant note reads now 404;
`Idempotency-Key` enforced on messages and follow-ups (first-write-wins, tenant-scoped
unique constraints); lead claim is a conditional UPDATE — atomic and idempotent on
retry; added `POST /followups/{id}/done`; unknown tenants rejected with 401. Additional
fixes: input bounds, explicit UTC offsets on the wire, `min_length` validation.

**Verification.** 55 tests passing, 82% line coverage, every endpoint exercised; ruff
lint and format clean; key behaviors spot-checked against a live server. The suite runs
on a throwaway in-memory DB, so `crm.db` is never touched by tests.

**Decisions.** Naive-UTC storage, aware-UTC serialization; idempotency is
first-write-wins and tenant-scoped; product rules kept verbatim (owner/agent note
permission); claim races solved at the SQL layer rather than with locks; duplicate
leads/notes on retry and unbounded message history deliberately left (below).

---

## Part 1 — support tickets

- **#4127 wrong follow-up time:** `schedule_followup` stamped the local wall-clock time
  as UTC. It now converts through the tenant's timezone (`ZoneInfo`) to UTC before
  storing; 09:00 IST stores as 03:30 UTC and round-trips in `due_local`.
- **#4131 apostrophe 500:** the `q` search was f-string-interpolated raw SQL. Replaced
  with a fully parameterized query (also closes the SQL-injection hole); added a tenant
  filter on the follow-up id lookup as defence in depth.
- **#4140 pagination repeat:** the plain listing fetched `page_size + 1` rows and never
  trimmed the extra one, so pages were 11 long and the boundary row repeated. Now both
  the plain and search paths return exactly `page_size`.

## Part 2 — production review

Fixed:

- **Cross-tenant note leak:** `GET /leads/{id}/notes` never checked the lead's tenant —
  any tenant could read any lead's notes (including a seeded confidential one). Now 404s
  for foreign leads, like every other lead-scoped endpoint.
- **Duplicate WhatsApp (support hint #1):** `Idempotency-Key` on `POST /messages` was
  stored but never checked, so every timeout-retry re-queued the message. Now dedupes on
  `(tenant_id, idempotency_key)` — first-write-wins, with a unique constraint as the
  backstop for concurrent retries. The same treatment was added to
  `POST /leads/{id}/followups`, since the agent retries those identically too.
- **Two reps on one lead (support hint #2):** `claim_lead` was read-then-write, so two
  parallel workers could both pass the owner check. Replaced with a single conditional
  `UPDATE … WHERE owner_id IS NULL`; a re-claim by the same user now returns 200
  (idempotent for retries) instead of 409, other users still get 409.
- **No way to complete a follow-up:** added `POST /followups/{id}/done` (requires
  `X-User-Id`, idempotent). Without it the agent's poll re-acted on the same follow-up
  forever — a second plausible cause of duplicate messages.
- **Unknown tenant accepted:** any `X-Tenant-Id` was accepted, causing 500s on some
  routes and orphan rows on `POST /leads`. The header dependency now validates the
  tenant (401) once, covering every endpoint.

Additional fixes: `within_minutes` bounded to 1–10080; `due_at_utc` now serialized with
an explicit UTC offset (the column stores UTC but the JSON had none); `min_length=1` on
lead name / note body / message body; legacy `Query.get()` → `Session.get()`.

## Deliberately left alone

- Duplicate `POST /leads` and `POST /notes` on retry — low harm (an extra lead or note),
  no idempotency key plumbed through for them.
- `GET /messages` returns unbounded history — add pagination if volume grows.
- No `GET /leads/{id}/followups` — nothing reported requires it.
- No `created_by` on follow-ups / no `X-User-Id` on `create_lead` — audit trail is a
  product/schema decision, not a bug.
- Claiming `won`/`lost` leads — product call.
- `add_note`'s owner-check race — microsecond window, worst case is one extra note.
- Indexes and `check_same_thread=False` — fine at this scale.

## Tests

`test_app.py` — 55 tests, all endpoints, both tenants, product rules preserved
(owner/agent note permissions), regression cases for all three tickets, and coverage
for every Part 2 change (including same-key/different-payload, same-key/different-tenant
and cross-tenant mutation cases). Runs on a throwaway in-memory DB via a `get_db`
dependency override — the project `crm.db` is never touched by the suite.

```bash
pip install -r requirements-dev.txt
pytest test_app.py -v
```

All changes were also spot-checked against a live server on a temp copy of the DB.
