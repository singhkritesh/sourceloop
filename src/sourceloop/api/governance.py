"""How SBN and the organizations behave: organization status, the organization's own limits (mandate), identity screening and conduct counts.

* An organization is PENDING until SBN verifies it, then ACTIVE; SBN can SUSPEND and reinstate it. Only an ACTIVE buyer organization starts projects and
  only an ACTIVE supplier organization is found, quoted and awarded.
* The organization mandate holds the organization's OWN limits: a buyer's price ceiling/target (shares of the market index) and excluded countries,
  a supplier's minimum margin. Versioned, signed, pinned per project. Only the organization's admin reads the values; SBN sees that a version exists.
* A new limits version applies to NEW projects only (the project records the versions it was built with).
Pure functions here; routes are in routers/governance.py."""
from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sourceloop.data.models import Organization, OrgMandate, Supplier, WatchlistEntry

PENDING, ACTIVE, SUSPENDED = "PENDING", "ACTIVE", "SUSPENDED"
_ISO2 = re.compile(r"^[A-Z]{2}$")


class BuyerLimits(BaseModel):
    """Shares of the market index price of the category (100 = the index itself)."""
    model_config = ConfigDict(extra="forbid")
    side: Literal["buyer"] = "buyer"
    max_price_pct_of_index: Decimal = Field(default=Decimal("145"), ge=50, le=300)
    target_price_pct_of_index: Decimal = Field(default=Decimal("100"), ge=30, le=300)
    excluded_countries: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _check(self) -> BuyerLimits:
        if self.target_price_pct_of_index > self.max_price_pct_of_index:
            raise ValueError("the target price cannot be above the ceiling")
        bad = [c for c in self.excluded_countries if not _ISO2.match(c)]
        if bad:
            raise ValueError("countries are two-letter codes such as VN")
        return self


class SupplierLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    side: Literal["supplier"] = "supplier"
    min_margin_pct: Decimal = Field(default=Decimal("15"), ge=0, le=200)


DEFAULTS: dict[str, dict[str, Any]] = {"BUYER": BuyerLimits().model_dump(mode="json"), "SUPPLIER": SupplierLimits().model_dump(mode="json")}


class MandateInvalid(Exception):
    def __init__(self, issues: list[dict[str, str]]):
        self.issues = issues


def parse_limits(kind: str, payload: dict[str, Any]) -> BuyerLimits | SupplierLimits:
    model = BuyerLimits if kind == "BUYER" else SupplierLimits
    try:
        return model.model_validate({**payload, "side": kind.lower()})
    except Exception as e:  # noqa: BLE001 - reported as codes and plain sentences
        errs = getattr(e, "errors", lambda: [])()
        raise MandateInvalid([{"path": ".".join(str(x) for x in er.get("loc", ())) or "limits", "message": str(er.get("msg", "not allowed")).removeprefix("Value error, ")}
                              for er in errs] or [{"path": "limits", "message": "not allowed"}]) from None


def canonical_limits(m: BuyerLimits | SupplierLimits) -> dict[str, Any]:
    return m.model_dump(mode="json")


# ---------------------------------------------------------------- pins and the runtime
async def resolve_mandate_pins(db: AsyncSession, buyer_org_id: uuid.UUID) -> dict[str, Any]:
    """The ACTIVE limits versions now: the buyer organization's and every supplier organization's. A new project records exactly these."""
    bv = (await db.execute(select(Organization.mandate_version).where(Organization.id == buyer_org_id))).scalar_one_or_none()
    rows = (await db.execute(select(Supplier.id, Organization.id, Organization.mandate_version).join(Organization, Organization.id == Supplier.org_id)
                             .where(Organization.mandate_version.is_not(None)).order_by(Supplier.id))).all()
    return {"buyer": {"org": str(buyer_org_id), "version": bv} if bv else None,
            "suppliers": {sid: {"org": str(oid), "version": v} for sid, oid, v in rows}}


async def load_mandates(db: AsyncSession, pins: dict[str, Any] | None) -> tuple[BuyerLimits | None, dict[str, SupplierLimits]]:
    """Read the pinned immutable versions. A recorded version that is gone or no longer valid fails closed (raises MandateInvalid)."""
    pins = pins or {}

    async def one(ref: dict[str, Any], kind: str) -> Any:
        row = (await db.execute(select(OrgMandate).where(OrgMandate.org_id == uuid.UUID(ref["org"]), OrgMandate.version == int(ref["version"])))).scalar_one_or_none()
        if row is None:
            raise MandateInvalid([{"path": "mandate", "message": "a recorded limits version no longer exists"}])
        return parse_limits(kind, row.payload)
    buyer = await one(pins["buyer"], "BUYER") if pins.get("buyer") else None
    sup = {sid: await one(ref, "SUPPLIER") for sid, ref in sorted((pins.get("suppliers") or {}).items())}
    return buyer, sup


def apply_mandates(spec: Any, buyer: BuyerLimits | None, suppliers: dict[str, SupplierLimits]) -> None:
    """Organization limits replace the scenario's generated factors for the sides that stated them."""
    if buyer is not None:
        spec.buyer_max_factor = buyer.max_price_pct_of_index / 100
        spec.buyer_target_factor = buyer.target_price_pct_of_index / 100
        spec.extra_excluded = tuple(sorted(buyer.excluded_countries))
    for sid, lim in suppliers.items():
        spec.supplier_margin[sid] = lim.min_margin_pct


async def inactive_supplier_ids(db: AsyncSession) -> frozenset[str]:
    """Suppliers whose organization is not ACTIVE (pending or suspended) are never found, quoted or awarded."""
    rows = (await db.execute(select(Supplier.id).join(Organization, Organization.id == Supplier.org_id).where(Organization.status != ACTIVE))).scalars()
    return frozenset(rows)


# ---------------------------------------------------------------- identity screening
async def screen_name(db: AsyncSession, name: str, threshold: float = 88.0) -> list[str]:
    """Watchlists a declared legal name resembles (names are compared, never cleared automatically). Empty = no similar entry."""
    n = name.strip().lower()
    hits: set[str] = set()
    for w in (await db.execute(select(WatchlistEntry))).scalars():
        for cand in (w.name, *[str(a) for a in (w.aliases or ())]):
            if fuzz.token_sort_ratio(n, cand.lower()) >= threshold:
                hits.add(w.list_name)
    return sorted(hits)


# ---------------------------------------------------------------- conduct
def conduct_state(flags: int, warn_at: int, review_at: int) -> str:
    return "REVIEW" if flags >= review_at else "WATCH" if flags >= warn_at else "OK"
