"""
Stantech - Agent Tools API (CRM)

A small multi-tenant service that our AI sales agent and our human sales reps
both call. Tenants are separate customer companies sharing one database; every
request carries X-Tenant-Id (and X-User-Id for the acting rep or agent).

Run:  python app.py      (reseeds crm.db every time)
Docs: http://localhost:8000/docs
"""

from __future__ import annotations

import os
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, declarative_base, relationship, sessionmaker

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm.db")
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


# --------------------------------------------------------------------------- models
class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    timezone = Column(String, nullable=False, default="Asia/Kolkata")


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    is_agent = Column(Boolean, default=False)  # True for the AI agent's service user


class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    company = Column(String)
    phone = Column(String)
    stage = Column(String, default="new")  # new / contacted / qualified / won / lost
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    owner = relationship("User")
    notes = relationship("Note", back_populates="lead")


class Note(Base):
    __tablename__ = "notes"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    lead = relationship("Lead", back_populates="notes")
    author = relationship("User")


class FollowUp(Base):
    __tablename__ = "followups"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_followups_tenant_key"),
    )
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    due_at_utc = Column(DateTime, nullable=False)  # always stored in UTC
    note = Column(String)
    done = Column(Boolean, default=False)
    idempotency_key = Column(String, nullable=True)


class OutboundMessage(Base):
    __tablename__ = "outbound_messages"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_outbound_messages_tenant_key"),
    )
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    channel = Column(String, default="whatsapp")
    body = Column(Text, nullable=False)
    idempotency_key = Column(String, nullable=True)
    status = Column(String, default="queued")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# --------------------------------------------------------------------------- app
app = FastAPI(title="Stantech Agent Tools API", version="0.4.1")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def tenant_id(x_tenant_id: int = Header(...), db: Session = Depends(get_db)) -> int:
    if not db.get(Tenant, x_tenant_id):
        raise HTTPException(401, "unknown tenant")
    return x_tenant_id


def current_user(
    x_user_id: int = Header(...), tenant: int = Depends(tenant_id), db: Session = Depends(get_db)
) -> User:
    user = db.query(User).filter(User.id == x_user_id, User.tenant_id == tenant).first()
    if not user:
        raise HTTPException(401, "unknown user for tenant")
    return user


# --------------------------------------------------------------------------- schemas
class LeadIn(BaseModel):
    name: str = Field(min_length=1)
    company: str | None = None
    phone: str | None = None


class LeadOut(BaseModel):
    id: int
    name: str
    company: str | None
    phone: str | None
    stage: str
    owner_id: int | None
    owner_name: str | None


class NoteIn(BaseModel):
    body: str = Field(min_length=1)


class NoteOut(BaseModel):
    id: int
    lead_id: int
    author: str
    body: str
    created_at: datetime


class FollowUpIn(BaseModel):
    due_local: datetime = Field(..., description="Local wall-clock time, e.g. 2026-12-15T09:00:00")
    note: str | None = None


class FollowUpOut(BaseModel):
    id: int
    lead_id: int
    due_at_utc: datetime
    due_local: str
    note: str | None
    done: bool


class MessageIn(BaseModel):
    lead_id: int
    body: str = Field(min_length=1)
    channel: str = "whatsapp"


class MessageOut(BaseModel):
    id: int
    lead_id: int
    channel: str
    status: str


# --------------------------------------------------------------------------- helpers
def lead_out(lead: Lead) -> LeadOut:
    return LeadOut(
        id=lead.id,
        name=lead.name,
        company=lead.company,
        phone=lead.phone,
        stage=lead.stage,
        owner_id=lead.owner_id,
        owner_name=lead.owner.name if lead.owner else None,
    )


def to_local(dt_utc: datetime, tz: str) -> str:
    return (
        dt_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M %Z")
    )


def followup_out(fu: FollowUp, tz: str) -> FollowUpOut:
    # stored naive; attach UTC on the wire so clients don't misread it as local
    return FollowUpOut(
        id=fu.id,
        lead_id=fu.lead_id,
        due_at_utc=fu.due_at_utc.replace(tzinfo=timezone.utc),
        due_local=to_local(fu.due_at_utc, tz),
        note=fu.note,
        done=fu.done,
    )


# --------------------------------------------------------------------------- leads
@app.post("/leads", response_model=LeadOut)
def create_lead(payload: LeadIn, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """Create a new lead for the tenant (starts in stage `new`, unowned)."""
    lead = Lead(tenant_id=tenant, name=payload.name, company=payload.company, phone=payload.phone)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead_out(lead)


@app.get("/leads", response_model=list[LeadOut])
def list_leads(
    q: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """List leads for the tenant, newest first. `q` does a case-insensitive match on name or company."""
    offset = (page - 1) * page_size
    if q:
        # free-text search, parameterised (the ORM's ilike was slow on big tenants)
        sql = text(
            "SELECT id FROM leads WHERE tenant_id = :tenant AND "
            "(lower(name) LIKE :pat OR lower(company) LIKE :pat) "
            "ORDER BY id DESC LIMIT :limit OFFSET :offset"
        )
        ids = [
            r[0]
            for r in db.execute(
                sql,
                {"tenant": tenant, "pat": f"%{q.lower()}%", "limit": page_size, "offset": offset},
            )
        ]
        rows = []
        if ids:
            rows = (
                db.query(Lead)
                .filter(Lead.id.in_(ids), Lead.tenant_id == tenant)
                .order_by(Lead.id.desc())
                .all()
            )
    else:
        rows = (
            db.query(Lead)
            .filter(Lead.tenant_id == tenant)
            .order_by(Lead.id.desc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
    return [lead_out(lead) for lead in rows]


@app.get("/leads/{lead_id}", response_model=LeadOut)
def get_lead(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """Fetch one lead by id; 404 for unknown or cross-tenant ids."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    return lead_out(lead)


@app.post("/leads/{lead_id}/claim", response_model=LeadOut)
def claim_lead(
    lead_id: int,
    user: User = Depends(current_user),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """A rep (or the agent on a rep's behalf) takes ownership of an unowned lead."""
    # atomic claim: single conditional UPDATE so parallel workers can't both win
    db.query(Lead).filter(
        Lead.id == lead_id, Lead.tenant_id == tenant, Lead.owner_id.is_(None)
    ).update({"owner_id": user.id}, synchronize_session=False)
    db.commit()
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    if lead.owner_id != user.id:
        raise HTTPException(409, f"lead already owned by user {lead.owner_id}")
    if lead.stage == "new":
        lead.stage = "contacted"
        db.commit()
        db.refresh(lead)
    return lead_out(lead)


# --------------------------------------------------------------------------- notes
@app.get("/leads/{lead_id}/notes", response_model=list[NoteOut])
def list_notes(lead_id: int, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)):
    """List a lead's notes, newest first (404 unless the lead belongs to the tenant)."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    notes = db.query(Note).filter(Note.lead_id == lead.id).order_by(Note.created_at.desc()).all()
    return [
        NoteOut(
            id=n.id, lead_id=n.lead_id, author=n.author.name, body=n.body, created_at=n.created_at
        )
        for n in notes
    ]


@app.post("/leads/{lead_id}/notes", response_model=NoteOut)
def add_note(
    lead_id: int,
    payload: NoteIn,
    user: User = Depends(current_user),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """Add a note to a lead the caller is allowed to write on (see product rule below)."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    # Product rule: only the lead's owner (or the agent) may write notes on an owned lead.
    if lead.owner_id is not None and lead.owner_id != user.id and not user.is_agent:
        raise HTTPException(403, "only the lead owner can add notes")
    note = Note(lead_id=lead.id, author_id=user.id, body=payload.body)
    db.add(note)
    db.commit()
    db.refresh(note)
    return NoteOut(
        id=note.id,
        lead_id=note.lead_id,
        author=user.name,
        body=note.body,
        created_at=note.created_at,
    )


# --------------------------------------------------------------------------- follow-ups
@app.post("/leads/{lead_id}/followups", response_model=FollowUpOut)
def schedule_followup(
    lead_id: int,
    payload: FollowUpIn,
    idempotency_key: str | None = Header(None),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """Schedule a follow-up at a local wall-clock time in the tenant's timezone."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    t = db.get(Tenant, tenant)
    if idempotency_key:
        # retry of an already-applied request: return the original, first-write-wins
        existing = (
            db.query(FollowUp)
            .filter(FollowUp.tenant_id == tenant, FollowUp.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return followup_out(existing, t.timezone)
    local_tz = ZoneInfo(t.timezone)
    due_aware = (
        payload.due_local.replace(tzinfo=local_tz)
        if payload.due_local.tzinfo is None
        else payload.due_local.astimezone(local_tz)
    )
    due_utc = due_aware.astimezone(timezone.utc).replace(tzinfo=None)  # store as naive UTC
    fu = FollowUp(
        tenant_id=tenant,
        lead_id=lead.id,
        due_at_utc=due_utc,
        note=payload.note,
        idempotency_key=idempotency_key,
    )
    db.add(fu)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # concurrent retry won the insert; return its row
        existing = (
            db.query(FollowUp)
            .filter(FollowUp.tenant_id == tenant, FollowUp.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return followup_out(existing, t.timezone)
        raise
    db.refresh(fu)
    return followup_out(fu, t.timezone)


@app.get("/followups/due", response_model=list[FollowUpOut])
def due_followups(
    within_minutes: int = Query(60, ge=1, le=10080),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """Follow-ups due in the next `within_minutes` minutes (the agent polls this every minute)."""
    t = db.get(Tenant, tenant)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    horizon = now + timedelta(minutes=within_minutes)
    rows = (
        db.query(FollowUp)
        .filter(
            FollowUp.tenant_id == tenant, FollowUp.done.is_(False), FollowUp.due_at_utc <= horizon
        )
        .order_by(FollowUp.due_at_utc)
        .all()
    )
    return [followup_out(f, t.timezone) for f in rows]


@app.post("/followups/{followup_id}/done", response_model=FollowUpOut)
def mark_followup_done(
    followup_id: int,
    user: User = Depends(current_user),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """Mark a follow-up as done (idempotent — retries return the current state)."""
    fu = db.query(FollowUp).filter(FollowUp.id == followup_id, FollowUp.tenant_id == tenant).first()
    if not fu:
        raise HTTPException(404, "follow-up not found")
    if not fu.done:
        fu.done = True
        db.commit()
        db.refresh(fu)
    t = db.get(Tenant, tenant)
    return followup_out(fu, t.timezone)


# --------------------------------------------------------------------------- messages
@app.post("/messages", response_model=MessageOut)
def send_message(
    payload: MessageIn,
    idempotency_key: str | None = Header(None),
    user: User = Depends(current_user),
    tenant: int = Depends(tenant_id),
    db: Session = Depends(get_db),
):
    """Queue an outbound message to a lead. Callers may send an Idempotency-Key header."""
    lead = db.query(Lead).filter(Lead.id == payload.lead_id, Lead.tenant_id == tenant).first()
    if not lead:
        raise HTTPException(404, "lead not found")
    if idempotency_key:
        # retry of an already-applied request: return the original, first-write-wins
        existing = (
            db.query(OutboundMessage)
            .filter(
                OutboundMessage.tenant_id == tenant,
                OutboundMessage.idempotency_key == idempotency_key,
            )
            .first()
        )
        if existing:
            return MessageOut(
                id=existing.id,
                lead_id=existing.lead_id,
                channel=existing.channel,
                status=existing.status,
            )
    msg = OutboundMessage(
        tenant_id=tenant,
        lead_id=lead.id,
        channel=payload.channel,
        body=payload.body,
        idempotency_key=idempotency_key,
    )
    db.add(msg)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # concurrent retry won the insert; return its row
        existing = (
            db.query(OutboundMessage)
            .filter(
                OutboundMessage.tenant_id == tenant,
                OutboundMessage.idempotency_key == idempotency_key,
            )
            .first()
        )
        if existing:
            return MessageOut(
                id=existing.id,
                lead_id=existing.lead_id,
                channel=existing.channel,
                status=existing.status,
            )
        raise
    db.refresh(msg)
    return MessageOut(id=msg.id, lead_id=msg.lead_id, channel=msg.channel, status=msg.status)


@app.get("/messages", response_model=list[MessageOut])
def list_messages(
    lead_id: int | None = None, tenant: int = Depends(tenant_id), db: Session = Depends(get_db)
):
    """List the tenant's queued outbound messages, optionally filtered by lead."""
    qry = db.query(OutboundMessage).filter(OutboundMessage.tenant_id == tenant)
    if lead_id is not None:
        qry = qry.filter(OutboundMessage.lead_id == lead_id)
    return [
        MessageOut(id=m.id, lead_id=m.lead_id, channel=m.channel, status=m.status)
        for m in qry.order_by(OutboundMessage.id).all()
    ]


# --------------------------------------------------------------------------- seed
FIRST = [
    "Aarav",
    "Diya",
    "Kabir",
    "Meera",
    "Rohan",
    "Sana",
    "Vihaan",
    "Zara",
    "Ishaan",
    "Nisha",
    "Arjun",
    "Priya",
    "Dev",
    "Anaya",
    "Kian",
    "Riya",
    "Neil",
    "Tara",
    "Yash",
    "Mira",
]
LAST = [
    "Sharma",
    "Mehta",
    "O'Brien",
    "Kapoor",
    "Iyer",
    "D'Souza",
    "Bose",
    "Nair",
    "Gill",
    "Rao",
    "Khan",
    "Malhotra",
    "Reddy",
    "Joshi",
    "Sethi",
    "Pillai",
    "Chawla",
    "Dutta",
    "Verma",
    "Bhatia",
]
COMPANIES = [
    "Northwind Traders",
    "Ridgeline Logistics",
    "Bluegrass Foods",
    "Harbor Textiles",
    "Pinecrest Pharma",
    "Summit Realty",
    "Oakwood Motors",
    "Lumen Energy",
    "Copperline Metals",
    "Vantage Retail",
]


def seed():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rnd = random.Random(42)
    db = SessionLocal()
    acme = Tenant(id=1, name="Acme Motors", timezone="Asia/Kolkata")
    zen = Tenant(id=2, name="Zenith Pharma", timezone="Asia/Kolkata")
    db.add_all([acme, zen])
    users = [
        User(id=1, tenant_id=1, name="Ravi (rep)"),
        User(id=2, tenant_id=1, name="Pooja (rep)"),
        User(id=3, tenant_id=1, name="acme-agent", is_agent=True),
        User(id=4, tenant_id=2, name="Karan (rep)"),
        User(id=5, tenant_id=2, name="Sneha (rep)"),
        User(id=6, tenant_id=2, name="zenith-agent", is_agent=True),
    ]
    db.add_all(users)
    db.flush()
    leads = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        owner = None
        if rnd.random() < 0.5:
            owner = rnd.choice([1, 2] if t == 1 else [4, 5])
        leads.append(
            Lead(
                id=i,
                tenant_id=t,
                name=f"{rnd.choice(FIRST)} {rnd.choice(LAST)}",
                company=rnd.choice(COMPANIES),
                phone=f"9{rnd.randint(100000000, 999999999)}",
                stage=rnd.choice(["new", "new", "contacted", "qualified", "won", "lost"])
                if owner
                else "new",
                owner_id=owner,
                created_at=datetime(2026, 11, 1) + timedelta(hours=i * 7),
            )
        )
    # a few guaranteed search targets
    leads[4].name = "Siobhan O'Brien"
    leads[4].company = "Harbor Textiles"
    leads[9].name = "Marcus D'Souza"
    leads[9].company = "Ridgeline Logistics"
    db.add_all(leads)
    db.flush()
    notes = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        for _ in range(rnd.randint(0, 2)):
            notes.append(
                Note(
                    lead_id=i,
                    author_id=rnd.choice([1, 2] if t == 1 else [4, 5]),
                    body=rnd.choice(
                        [
                            "Called, no answer.",
                            "Interested, wants a demo next week.",
                            "Asked for pricing sheet.",
                            "Decision maker is the CFO.",
                            "Follow up after their board meeting.",
                        ]
                    ),
                    created_at=datetime(2026, 11, 20) + timedelta(hours=rnd.randint(1, 300)),
                )
            )
    # Zenith Pharma's lead 50 carries a sensitive note
    notes.append(
        Note(
            lead_id=50,
            author_id=4,
            created_at=datetime(2026, 12, 1, 10, 0),
            body="CONFIDENTIAL - Zenith internal: offered 38% off list to win against Acme Motors. Do not share.",
        )
    )
    db.add_all(notes)
    db.add_all(
        [
            FollowUp(
                tenant_id=1, lead_id=3, due_at_utc=datetime(2026, 12, 15, 3, 30), note="Demo call"
            ),
            FollowUp(
                tenant_id=1,
                lead_id=7,
                due_at_utc=datetime(2026, 12, 16, 5, 0),
                note="Send proposal",
            ),
            FollowUp(
                tenant_id=2,
                lead_id=47,
                due_at_utc=datetime(2026, 12, 15, 4, 0),
                note="Pricing discussion",
            ),
        ]
    )
    db.commit()
    db.close()


if __name__ == "__main__":
    import uvicorn

    seed()
    print(f"seeded {DB_PATH}")
    uvicorn.run(app, host="0.0.0.0", port=8000)
