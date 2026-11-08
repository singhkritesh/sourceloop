"""How SBN and the organizations behave (see api/governance.py).

Organization side: `/org/mandate` (the organization's own limits, ADMIN of that organization; SBN staff see only that a version exists),
`/org/identity` (declared legal name and signatory). SBN side: `/admin/console`, verify / suspend / reinstate, conduct thresholds.
Every mutation appends an event to the organization's hash chain (`org:<id>`) in the same transaction."""
from __future__ import annotations

import uuid
from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sourceloop.api import governance as G
from sourceloop.api import security
from sourceloop.api.deps import Principal, require_role
from sourceloop.api.errors import ApiError
from sourceloop.api.routers.org import READ, _audit, _lock, target_org
from sourceloop.data import db as dbm
from sourceloop.data.db import get_session
from sourceloop.data.enums import RoleEnum as R
from sourceloop.data.models import AuditEvent, Organization, OrgMandate, Project, Supplier, User

router = APIRouter(tags=["governance"])
SBN = (R.SUPER_ADMIN, R.EVALUATOR)


# ---------------------------------------------------------------- the organization's own limits
class MandateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict[str, Any]
    note: str = Field(default="", max_length=300)


@router.get("/org/mandate")
async def get_mandate(org_id: uuid.UUID | None = Query(None), p: Principal = Depends(require_role(*READ)), db: AsyncSession = Depends(get_session)) -> dict:
    org = await target_org(db, p, org_id)
    rows = (await db.execute(select(OrgMandate).where(OrgMandate.org_id == org.id).order_by(OrgMandate.version.desc()))).scalars().all()
    out: dict[str, Any] = {"kind": org.kind.value, "status": org.status, "active_version": org.mandate_version,
                           "versions": [{"version": r.version, "note": r.note, "created_at": r.created_at.isoformat(), "created_by": str(r.created_by),
                                         "signed": bool(r.signature)} for r in rows]}
    if p.role is R.ADMIN:   # the values are the organization's own: SBN and evaluators never see them
        active = next((r for r in rows if r.version == org.mandate_version), None)
        out |= {"visible": True, "active": active.payload if active else None, "defaults": G.DEFAULTS[org.kind.value]}
    else:
        out |= {"visible": False}
    return out


@router.put("/org/mandate", status_code=201)
async def put_mandate(body: MandateBody, request: Request, p: Principal = Depends(require_role(R.ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    org = await target_org(db, p, None)
    if org.status == G.SUSPENDED:
        raise ApiError(403, "ORG_SUSPENDED", "your organization is suspended; limits cannot change until SBN lifts the suspension")
    try:
        limits = G.parse_limits(org.kind.value, body.payload)
    except G.MandateInvalid as e:
        raise ApiError(422, "MANDATE_REJECTED", "these limits are not allowed", details={"issues": e.issues}) from None
    payload = G.canonical_limits(limits)
    async with _lock(org.id):
        now = request.app.state.clock.now()
        nxt = (await db.execute(select(func.coalesce(func.max(OrgMandate.version), 0)).where(OrgMandate.org_id == org.id))).scalar_one() + 1
        sig = security.sign_payload(request.app.state.settings, org.id, payload)
        db.add(OrgMandate(org_id=org.id, version=nxt, side=org.kind.value.lower(), payload=payload, signature=sig, note=body.note.strip(), created_by=p.id, created_at=now))
        await db.execute(update(Organization).where(Organization.id == org.id).values(mandate_version=nxt))
        await _audit(db, org.id, p, "org.mandate_signed", now, version=nxt)   # never the values
        await db.commit()
    return {"version": nxt}


class IdentityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    legal_name: str = Field(min_length=2, max_length=200)
    signatory: str = Field(min_length=2, max_length=200)


@router.put("/org/identity")
async def put_identity(body: IdentityBody, request: Request, p: Principal = Depends(require_role(R.ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    """What the organization DECLARES about itself (self-reported, unverified until SBN verifies it)."""
    org = await target_org(db, p, None)
    if org.status == G.SUSPENDED:
        raise ApiError(403, "ORG_SUSPENDED", "your organization is suspended")
    now = request.app.state.clock.now()
    await db.execute(update(Organization).where(Organization.id == org.id).values(legal_name=body.legal_name.strip(), signatory=body.signatory.strip()))
    await _audit(db, org.id, p, "org.identity_declared", now, legal_name=body.legal_name.strip(), signatory=body.signatory.strip())
    await db.commit()
    return {"legal_name": body.legal_name.strip(), "signatory": body.signatory.strip(), "status": org.status}


@router.get("/org/identity")
async def get_identity(org_id: uuid.UUID | None = Query(None), p: Principal = Depends(require_role(*READ)), db: AsyncSession = Depends(get_session)) -> dict:
    org = await target_org(db, p, org_id)
    return {"legal_name": org.legal_name, "signatory": org.signatory, "status": org.status, "status_reason": org.status_reason}


# ---------------------------------------------------------------- SBN console
async def _conduct(db: AsyncSession) -> dict[uuid.UUID, Counter]:
    """Flagged negotiation turns per ORGANIZATION: a buyer turn counts for the project's buyer organization, a supplier turn for that supplier's
    organization. Counted from the judge's audited verdicts (codes only)."""
    owner = {str(pid): oid for pid, oid in (await db.execute(select(Project.id, Project.buyer_org_id))).all()}
    sup_org = {sid: oid for sid, oid in (await db.execute(select(Supplier.id, Supplier.org_id).where(Supplier.org_id.is_not(None)))).all()}
    rows = (await db.execute(select(AuditEvent.project_id, AuditEvent.outcome, AuditEvent.evidence)
                             .where(AuditEvent.action == "negotiation_judged", AuditEvent.outcome.in_(("CONCERN", "INAPPROPRIATE"))))).all()
    out: dict[uuid.UUID, Counter] = {}
    for pid, outcome, ev in rows:
        e = (ev or [{}])[0] if isinstance(ev, list) else {}
        org = owner.get(pid) if e.get("actor") == "buyer" else sup_org.get(e.get("supplier"))
        if org is not None:
            out.setdefault(org, Counter())[outcome] += 1
    return out


@router.get("/admin/console")
async def console(request: Request, p: Principal = Depends(require_role(*SBN)), db: AsyncSession = Depends(get_session)) -> dict:
    row = await dbm.get_setting(db)
    warn, review = (row.conduct_warn_at, row.conduct_review_at) if row else (2, 5)
    conduct = await _conduct(db)
    users = dict((await db.execute(select(User.org_id, func.count()).group_by(User.org_id))).all())
    projects = dict((await db.execute(select(Project.buyer_org_id, func.count()).group_by(Project.buyer_org_id))).all())
    orgs = (await db.execute(select(Organization).order_by(Organization.kind, Organization.name))).scalars().all()
    items = []
    for o in orgs:
        c = conduct.get(o.id, Counter())
        flags = c["CONCERN"] + 2 * c["INAPPROPRIATE"]   # an inappropriate turn counts double
        items.append({"id": str(o.id), "name": o.name, "kind": o.kind.value, "platform": o.id == p.org_id, "status": o.status, "status_reason": o.status_reason,
                      "legal_name": o.legal_name, "signatory": o.signatory, "mandate_version": o.mandate_version, "users": users.get(o.id, 0),
                      "projects": projects.get(o.id, 0), "concerns": c["CONCERN"], "inappropriate": c["INAPPROPRIATE"], "flags": flags,
                      "conduct": G.conduct_state(flags, warn, review)})
    by_status = Counter(i["status"] for i in items if not i["platform"])
    proj = Counter(s.value for s in (await db.execute(select(Project.status))).scalars())
    eff = await request.app.state.service.effective_settings(db)
    return {"thresholds": {"warn_at": warn, "review_at": review}, "kill_switch": eff["kill_switch"], "llm_mode": eff["llm_mode"],
            "organizations": {"by_status": dict(by_status), "items": items}, "projects": dict(proj),
            "needs_attention": [i["id"] for i in items if not i["platform"] and (i["status"] == G.PENDING or i["conduct"] == "REVIEW")]}


class Thresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")
    warn_at: int = Field(ge=1, le=100)
    review_at: int = Field(ge=1, le=1000)


@router.put("/admin/console/thresholds")
async def set_thresholds(body: Thresholds, request: Request, p: Principal = Depends(require_role(R.SUPER_ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    if body.review_at <= body.warn_at:
        raise ApiError(422, "THRESHOLDS_INVALID", "the review level must be above the watch level")
    row = await dbm.get_setting(db)
    if row is None:
        raise ApiError(409, "NOT_CONFIGURED", "settings are not initialised yet")
    now = request.app.state.clock.now()
    await db.execute(update(type(row)).where(type(row).id == 1).values(conduct_warn_at=body.warn_at, conduct_review_at=body.review_at))
    await _audit(db, p.org_id, p, "sbn.conduct_thresholds_set", now, warn_at=body.warn_at, review_at=body.review_at)
    await db.commit()
    return {"warn_at": body.warn_at, "review_at": body.review_at}


# ---------------------------------------------------------------- SBN: admit, suspend, reinstate
class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=300)


async def _member(db: AsyncSession, p: Principal, oid: uuid.UUID) -> Organization:
    org = await db.get(Organization, oid)
    if org is None or org.id == p.org_id:   # SBN's own organization is never verified or suspended through this route
        raise ApiError(404, "NOT_FOUND", "organization not found")
    return org


@router.post("/admin/orgs/{oid}/verify")
async def verify_org(oid: uuid.UUID, request: Request, p: Principal = Depends(require_role(R.SUPER_ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    """Admit an organization: it must have declared a legal name and an authorised signatory and signed its limits, and the name must not resemble a
    watchlist entry (a hit is never cleared automatically: the organization stays PENDING with the lists named)."""
    org = await _member(db, p, oid)
    if org.status != G.PENDING:
        raise ApiError(409, "NOT_PENDING", "only a pending organization can be verified")
    missing = [m for m, ok in (("legal name", org.legal_name), ("authorised signatory", org.signatory), ("signed limits", org.mandate_version)) if not ok]
    if missing:
        raise ApiError(422, "NOT_READY", "the organization has not yet provided: " + ", ".join(missing))
    hits = await G.screen_name(db, org.legal_name or "")
    now = request.app.state.clock.now()
    if hits:
        await db.execute(update(Organization).where(Organization.id == oid).values(status_reason="legal name resembles a watchlist entry: " + ", ".join(hits)))
        await _audit(db, oid, p, "org.verification_blocked", now, lists=hits)
        await db.commit()
        raise ApiError(422, "WATCHLIST_HIT", "the declared legal name resembles a watchlist entry; it stays pending", details={"lists": hits})
    await db.execute(update(Organization).where(Organization.id == oid).values(status=G.ACTIVE, status_reason=None))
    await _audit(db, oid, p, "org.verified", now, legal_name=org.legal_name, signatory=org.signatory, screened="no similar watchlist entry")
    await db.commit()
    return {"status": G.ACTIVE}


@router.post("/admin/orgs/{oid}/suspend")
async def suspend_org(oid: uuid.UUID, body: Reason, request: Request, p: Principal = Depends(require_role(R.SUPER_ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    org = await _member(db, p, oid)
    if len(body.reason.strip()) < 10:
        raise ApiError(422, "REASON_REQUIRED", "give a reason of at least 10 characters")
    if org.status == G.SUSPENDED:
        raise ApiError(409, "ALREADY_SUSPENDED", "already suspended")
    now = request.app.state.clock.now()
    await db.execute(update(Organization).where(Organization.id == oid).values(status=G.SUSPENDED, status_reason=body.reason.strip()))
    await _audit(db, oid, p, "org.suspended", now, reason=body.reason.strip(), previous=org.status)
    await db.commit()
    return {"status": G.SUSPENDED}


@router.post("/admin/orgs/{oid}/reinstate")
async def reinstate_org(oid: uuid.UUID, body: Reason, request: Request, p: Principal = Depends(require_role(R.SUPER_ADMIN)), db: AsyncSession = Depends(get_session)) -> dict:
    org = await _member(db, p, oid)
    if org.status != G.SUSPENDED:
        raise ApiError(409, "NOT_SUSPENDED", "only a suspended organization can be reinstated")
    if len(body.reason.strip()) < 10:
        raise ApiError(422, "REASON_REQUIRED", "give a reason of at least 10 characters")
    now = request.app.state.clock.now()
    await db.execute(update(Organization).where(Organization.id == oid).values(status=G.ACTIVE, status_reason=None))
    await _audit(db, oid, p, "org.reinstated", now, reason=body.reason.strip())
    await db.commit()
    return {"status": G.ACTIVE}
