"""
Tests for the Stantech Agent Tools API.

Runs against a throwaway SQLite DB with a dependency override for get_db;
the real crm.db is never touched (seed() only runs under __main__).
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import Base, FollowUp, Lead, Note, OutboundMessage, Tenant, User, app, get_db

HEADERS = {"X-Tenant-Id": "1", "X-User-Id": "1"}  # Acme rep Ravi
AGENT_HEADERS = {"X-Tenant-Id": "1", "X-User-Id": "3"}  # Acme agent
ZENITH_HEADERS = {"X-Tenant-Id": "2", "X-User-Id": "4"}  # Zenith rep Karan


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = TestingSession()
    try:
        _seed(session)
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)


@pytest.fixture()
def client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _seed(db):
    db.add_all(
        [
            Tenant(id=1, name="Acme Motors", timezone="Asia/Kolkata"),
            Tenant(id=2, name="Zenith Pharma", timezone="Asia/Kolkata"),
            User(id=1, tenant_id=1, name="Ravi (rep)"),
            User(id=2, tenant_id=1, name="Pooja (rep)"),
            User(id=3, tenant_id=1, name="acme-agent", is_agent=True),
            User(id=4, tenant_id=2, name="Karan (rep)"),
            User(id=5, tenant_id=2, name="Sneha (rep)"),
            User(id=6, tenant_id=2, name="zenith-agent", is_agent=True),
        ]
    )
    # 25 Acme leads (ids 1-25) + 5 Zenith leads (ids 26-30)
    leads = [
        Lead(id=i, tenant_id=1, name=f"Lead {i}", company="Northwind Traders", stage="new")
        for i in range(1, 22)
    ]
    leads += [
        Lead(id=22, tenant_id=1, name="Siobhan O'Brien", company="Harbor Textiles", stage="new"),
        Lead(id=23, tenant_id=1, name="Marcus D'Souza", company="Ridgeline Logistics", stage="new"),
        Lead(
            id=24,
            tenant_id=1,
            name="Owned Lead",
            company="Pinecrest Pharma",
            stage="contacted",
            owner_id=1,
        ),
        Lead(
            id=25,
            tenant_id=1,
            name="Pooja's Lead",
            company="Summit Realty",
            stage="contacted",
            owner_id=2,
        ),
        Lead(id=26, tenant_id=2, name="Zenith O'Brien", company="Vantage Retail", stage="new"),
        Lead(id=27, tenant_id=2, name="Zenith Owned", stage="contacted", owner_id=4),
    ]
    leads += [Lead(id=i, tenant_id=2, name=f"Z Lead {i}", stage="new") for i in range(28, 31)]
    db.add_all(leads)
    db.add_all(
        [
            Note(lead_id=24, author_id=1, body="Existing note", created_at=datetime(2026, 11, 1)),
            FollowUp(
                tenant_id=1,
                lead_id=3,
                due_at_utc=datetime(2026, 12, 15, 3, 30),
                note="Demo call",
                done=False,
            ),
            FollowUp(
                tenant_id=1,
                lead_id=7,
                due_at_utc=datetime(2026, 1, 1, 0, 0),
                note="Overdue",
                done=False,
            ),
            FollowUp(
                tenant_id=1,
                lead_id=9,
                due_at_utc=datetime(2026, 1, 1, 0, 0),
                note="Already done",
                done=True,
            ),
            FollowUp(
                tenant_id=2,
                lead_id=26,
                due_at_utc=datetime(2026, 12, 15, 4, 0),
                note="Zenith only",
                done=False,
            ),
            Note(
                lead_id=26,
                author_id=4,
                created_at=datetime(2026, 12, 1, 10, 0),
                body="CONFIDENTIAL - Zenith internal: 38% off list. Do not share.",
            ),
        ]
    )
    db.commit()


# ------------------------------------------------------------------ leads
def test_create_lead(client):
    r = client.post("/leads", json={"name": "New Person", "company": "Acme"}, headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "New Person"
    assert body["stage"] == "new"
    assert body["owner_id"] is None


def test_list_leads_newest_first_and_tenant_scoped(client):
    r = client.get("/leads", headers=HEADERS)
    assert r.status_code == 200
    ids = [lead["id"] for lead in r.json()]
    assert ids == sorted(ids, reverse=True)
    assert all(i <= 25 for i in ids)  # no Zenith leads


def test_search_with_apostrophe(client):
    """Ticket #4131: O'Brien must not 500."""
    r = client.get("/leads", params={"q": "O'Brien"}, headers=HEADERS)
    assert r.status_code == 200
    names = [lead["name"] for lead in r.json()]
    assert names == ["Siobhan O'Brien"]


def test_search_d_souza(client):
    r = client.get("/leads", params={"q": "D'Souza"}, headers=HEADERS)
    assert r.status_code == 200
    assert [lead["name"] for lead in r.json()] == ["Marcus D'Souza"]


def test_search_no_match(client):
    r = client.get("/leads", params={"q": "No Such Co"}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == []


def test_search_does_not_leak_other_tenant(client):
    r = client.get("/leads", params={"q": "Zenith O'Brien"}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == []


def test_search_injection_attempt_is_safe(client):
    r = client.get("/leads", params={"q": "x' OR '1'='1"}, headers=HEADERS)
    assert r.status_code == 200
    # no rows match this pattern; it must not dump the table
    assert r.json() == []


def test_pagination_no_repeat_and_exact_lengths(client):
    """Ticket #4140: pages must be exactly page_size with no overlap."""
    seen: list[int] = []
    for page in (1, 2, 3):
        r = client.get("/leads", params={"page": page, "page_size": 10}, headers=HEADERS)
        assert r.status_code == 200
        ids = [lead["id"] for lead in r.json()]
        expected = 10 if page < 3 else 5  # 25 Acme leads
        assert len(ids) == expected, f"page {page} length"
        seen.extend(ids)
    assert len(seen) == len(set(seen)), "duplicate lead across pages"
    assert seen == sorted(seen, reverse=True)


def test_search_pagination_consistent_with_plain(client):
    for page in (1, 2):
        r = client.get(
            "/leads", params={"page": page, "page_size": 10, "q": "Lead"}, headers=HEADERS
        )
        assert r.status_code == 200
        assert len(r.json()) <= 10


def test_get_lead(client):
    r = client.get("/leads/24", headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["owner_name"] == "Ravi (rep)"


def test_get_lead_not_found(client):
    assert client.get("/leads/9999", headers=HEADERS).status_code == 404


def test_get_lead_cross_tenant_404(client):
    assert client.get("/leads/26", headers=HEADERS).status_code == 404


# ------------------------------------------------------------------ claim
def test_claim_unowned_lead(client):
    r = client.post("/leads/1/claim", headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["owner_id"] == 1
    assert body["stage"] == "contacted"  # was "new"


def test_claim_other_user_gets_409(client):
    r = client.post("/leads/24/claim", headers={**HEADERS, "X-User-Id": "2"})
    assert r.status_code == 409


def test_claim_same_user_retry_is_idempotent(client):
    """Agent retries after timeout must not 409 on their own successful claim."""
    r1 = client.post("/leads/1/claim", headers=HEADERS)
    assert r1.status_code == 200
    r2 = client.post("/leads/1/claim", headers=HEADERS)
    assert r2.status_code == 200
    assert r2.json()["owner_id"] == 1


def test_claim_unknown_lead_404(client):
    r = client.post("/leads/9999/claim", headers=HEADERS)
    assert r.status_code == 404


def test_claim_unknown_user_401(client):
    r = client.post("/leads/1/claim", headers={"X-Tenant-Id": "1", "X-User-Id": "999"})
    assert r.status_code == 401


def test_claim_wrong_tenant_404(client):
    r = client.post("/leads/26/claim", headers=HEADERS)
    assert r.status_code == 404


# ------------------------------------------------------------------ notes
def test_list_notes(client):
    r = client.get("/leads/24/notes", headers=HEADERS)
    assert r.status_code == 200
    assert [n["body"] for n in r.json()] == ["Existing note"]
    assert r.json()[0]["author"] == "Ravi (rep)"


def test_owner_can_add_note(client):
    r = client.post("/leads/24/notes", json={"body": "from owner"}, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["author"] == "Ravi (rep)"


def test_non_owner_rep_cannot_add_note(client):
    """Product rule: only the lead owner (or the agent) may write notes."""
    r = client.post(
        "/leads/24/notes", json={"body": "sneaky"}, headers={**HEADERS, "X-User-Id": "2"}
    )
    assert r.status_code == 403


def test_agent_can_add_note_to_owned_lead(client):
    r = client.post("/leads/24/notes", json={"body": "agent note"}, headers=AGENT_HEADERS)
    assert r.status_code == 200


def test_anyone_can_note_unowned_lead(client):
    r = client.post(
        "/leads/5/notes", json={"body": "first touch"}, headers={**HEADERS, "X-User-Id": "2"}
    )
    assert r.status_code == 200


def test_add_note_unknown_lead_404(client):
    r = client.post("/leads/9999/notes", json={"body": "x"}, headers=HEADERS)
    assert r.status_code == 404


# ------------------------------------------------------------------ follow-ups
def test_schedule_followup_converts_local_to_utc(client):
    """Ticket #4127: 09:00 Asia/Kolkata must store as 03:30 UTC."""
    r = client.post(
        "/leads/1/followups",
        json={"due_local": "2026-12-15T09:00:00", "note": "Call"},
        headers=HEADERS,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["due_at_utc"].startswith("2026-12-15T03:30")
    assert "09:00" in body["due_local"]
    assert (
        "IST" in body["due_local"]
        or "Asia/Kolkata" in body["due_local"]
        or "+05:30" in body["due_local"]
    )


def test_schedule_followup_unknown_lead_404(client):
    r = client.post(
        "/leads/9999/followups", json={"due_local": "2026-12-15T09:00:00"}, headers=HEADERS
    )
    assert r.status_code == 404


def test_due_followups(client):
    r = client.get(
        "/followups/due",
        params={"within_minutes": 10080},  # max allowed (7 days)
        headers=HEADERS,
    )
    assert r.status_code == 200
    notes = [f["note"] for f in r.json()]
    assert "Demo call" in notes
    assert "Overdue" in notes
    assert "Already done" not in notes  # done excluded
    assert "Zenith only" not in notes  # tenant scoped
    # returned in due order
    dues = [f["due_at_utc"] for f in r.json()]
    assert dues == sorted(dues)


def test_due_followups_horizon_excludes_far_future(client):
    r = client.get("/followups/due", params={"within_minutes": 60}, headers=HEADERS)
    assert r.status_code == 200
    # seeded follow-ups are all far future or long past-beyond-horizon handling:
    # "Overdue" (past) is <= horizon so it appears; far-future Dec 2026 does not
    # when horizon is only 1h from now (tests run in real time).
    notes = [f["note"] for f in r.json()]
    assert "Demo call" not in notes
    assert "Overdue" in notes


# ------------------------------------------------------------------ messages
def test_send_message(client):
    r = client.post("/messages", json={"lead_id": 5, "body": "Hello!"}, headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "queued"
    assert body["channel"] == "whatsapp"


def test_send_message_persists_idempotency_key(client, db_session):
    r = client.post(
        "/messages",
        json={"lead_id": 5, "body": "Hello!"},
        headers={**HEADERS, "Idempotency-Key": "retry-abc-123"},
    )
    assert r.status_code == 200
    row = db_session.query(OutboundMessage).filter_by(idempotency_key="retry-abc-123").one()
    assert row.lead_id == 5
    assert row.tenant_id == 1


def test_send_message_unknown_lead_404(client):
    r = client.post("/messages", json={"lead_id": 9999, "body": "x"}, headers=HEADERS)
    assert r.status_code == 404


def test_list_messages_tenant_scoped_and_lead_filter(client):
    client.post("/messages", json={"lead_id": 5, "body": "a"}, headers=HEADERS)
    client.post("/messages", json={"lead_id": 6, "body": "b"}, headers=HEADERS)
    client.post("/messages", json={"lead_id": 26, "body": "zenith"}, headers=ZENITH_HEADERS)

    all_acme = client.get("/messages", headers=HEADERS).json()
    assert len(all_acme) == 2
    assert all(m["lead_id"] in (5, 6) for m in all_acme)

    filtered = client.get("/messages", params={"lead_id": 5}, headers=HEADERS).json()
    assert len(filtered) == 1 and filtered[0]["lead_id"] == 5


# ------------------------------------------------------------------ headers
def test_missing_tenant_header_422(client):
    assert client.get("/leads", headers={"X-User-Id": "1"}).status_code == 422


def test_missing_user_header_on_protected_route_422(client):
    assert client.post("/leads/1/claim", headers={"X-Tenant-Id": "1"}).status_code == 422


def test_unknown_tenant_user_401_on_notes(client):
    r = client.post(
        "/leads/5/notes", json={"body": "x"}, headers={"X-Tenant-Id": "1", "X-User-Id": "4"}
    )  # Zenith user, Acme tenant
    assert r.status_code == 401


# ------------------------------------------------------------------ Part 2: A1 notes isolation
def test_notes_valid_lead_wrong_tenant_404(client):
    """Lead 26 exists (Zenith) and carries a confidential note; Acme must not see it."""
    r = client.get("/leads/26/notes", headers=HEADERS)
    assert r.status_code == 404
    assert "CONFIDENTIAL" not in r.text


def test_notes_own_tenant_still_works(client):
    r = client.get("/leads/24/notes", headers=HEADERS)
    assert r.status_code == 200
    assert len(r.json()) == 1


# ------------------------------------------------------------------ Part 2: A2 message idempotency
def test_message_same_key_returns_original(client, db_session):
    r1 = client.post(
        "/messages",
        json={"lead_id": 5, "body": "first"},
        headers={**HEADERS, "Idempotency-Key": "K1"},
    )
    r2 = client.post(
        "/messages",
        json={"lead_id": 5, "body": "second"},
        headers={**HEADERS, "Idempotency-Key": "K1"},
    )
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    rows = db_session.query(OutboundMessage).filter_by(idempotency_key="K1").all()
    assert len(rows) == 1
    assert rows[0].body == "first"  # first-write-wins: payload not replaced


def test_message_same_key_different_payload_ignores_new_body(client, db_session):
    client.post(
        "/messages",
        json={"lead_id": 5, "body": "original"},
        headers={**HEADERS, "Idempotency-Key": "K2"},
    )
    client.post(
        "/messages",
        json={"lead_id": 6, "body": "different lead too"},
        headers={**HEADERS, "Idempotency-Key": "K2"},
    )
    rows = db_session.query(OutboundMessage).filter_by(idempotency_key="K2").all()
    assert len(rows) == 1
    assert rows[0].lead_id == 5
    assert rows[0].body == "original"


def test_message_same_key_different_tenant_independent(client, db_session):
    r1 = client.post(
        "/messages",
        json={"lead_id": 5, "body": "acme"},
        headers={**HEADERS, "Idempotency-Key": "SHARED"},
    )
    r2 = client.post(
        "/messages",
        json={"lead_id": 26, "body": "zenith"},
        headers={**ZENITH_HEADERS, "Idempotency-Key": "SHARED"},
    )
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["id"] != r2.json()["id"]
    rows = db_session.query(OutboundMessage).filter_by(idempotency_key="SHARED").all()
    assert len(rows) == 2
    assert {r.tenant_id for r in rows} == {1, 2}


def test_message_no_key_allows_duplicates(client, db_session):
    client.post("/messages", json={"lead_id": 5, "body": "x"}, headers=HEADERS)
    client.post("/messages", json={"lead_id": 5, "body": "x"}, headers=HEADERS)
    assert db_session.query(OutboundMessage).count() == 2


# ------------------------------------------------------------------ Part 2: A4 mark-done
def test_mark_done_sets_flag_and_excludes_from_due(client):
    r = client.post("/followups/1/done", headers=HEADERS)  # seeded "Demo call"
    assert r.status_code == 200
    assert r.json()["done"] is True
    # idempotent repeat
    r2 = client.post("/followups/1/done", headers=HEADERS)
    assert r2.status_code == 200
    assert r2.json()["done"] is True
    # no longer returned by the poll endpoint
    due = client.get("/followups/due", params={"within_minutes": 10080}, headers=HEADERS).json()
    assert "Demo call" not in [f["note"] for f in due]


def test_mark_done_unknown_id_404(client):
    assert client.post("/followups/9999/done", headers=HEADERS).status_code == 404


def test_mark_done_cross_tenant_404(client):
    # follow-up 4 belongs to tenant 2
    assert client.post("/followups/4/done", headers=HEADERS).status_code == 404


def test_mark_done_user_from_another_tenant_401(client):
    r = client.post("/followups/1/done", headers={"X-Tenant-Id": "1", "X-User-Id": "4"})
    assert r.status_code == 401
    # follow-up untouched
    due = client.get("/followups/due", params={"within_minutes": 10080}, headers=HEADERS).json()
    assert "Demo call" in [f["note"] for f in due]


def test_mark_done_missing_user_header_422(client):
    assert client.post("/followups/1/done", headers={"X-Tenant-Id": "1"}).status_code == 422


# ------------------------------------------------------------------ Part 2: A5 tenant validation
def test_bogus_tenant_401_everywhere(client, db_session):
    bogus = {"X-Tenant-Id": "999", "X-User-Id": "1"}
    assert client.get("/leads", headers=bogus).status_code == 401
    assert client.get("/followups/due", headers=bogus).status_code == 401
    assert client.post("/leads", json={"name": "orphan"}, headers=bogus).status_code == 401
    # no orphan rows were created
    assert db_session.query(Lead).filter_by(tenant_id=999).count() == 0


def test_valid_tenant_mismatched_user_claim_401(client):
    """Valid tenant, user belonging to another tenant — consistent 401, no partial write."""
    r = client.post("/leads/1/claim", headers={"X-Tenant-Id": "1", "X-User-Id": "4"})
    assert r.status_code == 401
    lead = client.get("/leads/1", headers=HEADERS).json()
    assert lead["owner_id"] is None


# ------------------------------------------------------------------ Part 2: A6 follow-up idempotency
def test_followup_same_key_same_payload_returns_same_id(client, db_session):
    payload = {"due_local": "2026-12-15T09:00:00", "note": "Call"}
    h = {**HEADERS, "Idempotency-Key": "FK1"}
    r1 = client.post("/leads/1/followups", json=payload, headers=h)
    r2 = client.post("/leads/1/followups", json=payload, headers=h)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]
    assert db_session.query(FollowUp).filter_by(idempotency_key="FK1").count() == 1


def test_followup_same_key_different_payload_returns_original(client, db_session):
    r1 = client.post(
        "/leads/1/followups",
        json={"due_local": "2026-12-15T09:00:00", "note": "original"},
        headers={**HEADERS, "Idempotency-Key": "FK2"},
    )
    r2 = client.post(
        "/leads/1/followups",
        json={"due_local": "2026-12-16T18:00:00", "note": "different"},
        headers={**HEADERS, "Idempotency-Key": "FK2"},
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body["id"] == r1.json()["id"]
    assert body["note"] == "original"
    assert body["due_at_utc"].startswith("2026-12-15T03:30")  # original due time kept


def test_followup_different_keys_same_payload_distinct(client, db_session):
    payload = {"due_local": "2026-12-15T09:00:00", "note": "Call"}
    r1 = client.post(
        "/leads/1/followups", json=payload, headers={**HEADERS, "Idempotency-Key": "FK3"}
    )
    r2 = client.post(
        "/leads/1/followups", json=payload, headers={**HEADERS, "Idempotency-Key": "FK4"}
    )
    assert r1.json()["id"] != r2.json()["id"]
    assert (
        db_session.query(FollowUp).filter(FollowUp.idempotency_key.in_(("FK3", "FK4"))).count() == 2
    )


# ------------------------------------------------------------------ Part 2: B additional fixes
def test_within_minutes_zero_422(client):
    assert (
        client.get("/followups/due", params={"within_minutes": 0}, headers=HEADERS).status_code
        == 422
    )


def test_within_minutes_negative_422(client):
    assert (
        client.get("/followups/due", params={"within_minutes": -5}, headers=HEADERS).status_code
        == 422
    )


def test_due_at_utc_serialized_with_offset(client):
    r = client.post(
        "/leads/1/followups", json={"due_local": "2026-12-15T09:00:00"}, headers=HEADERS
    )
    assert r.status_code == 200
    assert r.json()["due_at_utc"].endswith(("+00:00", "Z"))


def test_empty_bodies_422(client):
    assert client.post("/leads", json={"name": ""}, headers=HEADERS).status_code == 422
    assert client.post("/leads/5/notes", json={"body": ""}, headers=HEADERS).status_code == 422
    assert (
        client.post("/messages", json={"lead_id": 5, "body": ""}, headers=HEADERS).status_code
        == 422
    )
