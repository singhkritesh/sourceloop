"""How SBN and the organizations behave: status (pending / active / suspended), the organization's own signed limits, SBN's console."""
import uuid
from decimal import Decimal as D
from types import SimpleNamespace

from sqlalchemy import select

from api_support import Api, w  # noqa: F401
from sourceloop.api import governance as G
from sourceloop.api.service import registry
from sourceloop.clock import SystemClock
from sourceloop.data import db as dbm
from sourceloop.data.audit_store import append_in_session
from sourceloop.data.models import (
    AuditEvent,
    ImmutableError,
    Mandate,
    OrgMandate,
    Project,
    Supplier,
    WatchlistEntry,
)


async def new_org(w, name="Initech Buyer", email="boss@initech.test", kind="BUYER"):  # noqa: F811
    sa = await w.client("admin")
    r = await sa.post("/admin/orgs", {"name": name, "kind": kind, "admin_email": email})
    assert r.status_code == 201, r.text
    c = Api(w.app)
    assert (await c.login(email, r.json()["initial_password"])).status_code == 200
    return r.json()["org"]["id"], c


async def link_suppliers(w):  # noqa: F811
    """The test world has no registry rows in the database: add the two demo suppliers, linked to their organizations (what the seed script does)."""
    async with dbm.session_scope() as s:
        for i, sid in enumerate(w.demo_suppliers, start=1):
            if await s.get(Supplier, sid) is None:
                rec = registry(42)[0].get(sid)
                s.add(Supplier(id=sid, org_id=w.orgs[f"sup{i}"], name=rec.name, name_norm=rec.name.lower(), country=rec.country))


# ------------------------------------------------------------------ admitting an organization
async def test_a_new_organization_is_pending_until_it_declares_itself_signs_its_limits_and_sbn_verifies(w):  # noqa: F811
    oid, admin = await new_org(w)
    sa = await w.client("admin")
    assert (await admin.get("/org")).json()["status"] == "PENDING"
    r = await sa.post(f"/admin/orgs/{oid}/verify")
    assert r.status_code == 422 and r.json()["error"]["code"] == "NOT_READY"
    assert "legal name" in r.json()["error"]["message"] and "signed limits" in r.json()["error"]["message"]
    assert (await admin.put("/org/identity", {"legal_name": "Initech Industries Ltd", "signatory": "Dana Reyes"})).status_code == 200
    assert (await admin.put("/org/mandate", {"payload": {"max_price_pct_of_index": 130, "target_price_pct_of_index": 95}})).status_code == 201
    assert (await sa.post(f"/admin/orgs/{oid}/verify")).json() == {"status": "ACTIVE"}
    assert (await admin.get("/org")).json()["status"] == "ACTIVE"
    assert (await sa.post(f"/admin/orgs/{oid}/verify")).status_code == 409           # only a pending organization can be verified
    async with dbm.get_sessionmaker()() as s:   # the steps are on the organization's own chain, without the limits
        acts = [e.action for e in (await s.execute(select(AuditEvent).where(AuditEvent.project_id == f"org:{oid}").order_by(AuditEvent.seq))).scalars()]
    assert acts == ["org.created", "org.identity_declared", "org.mandate_signed", "org.verified"]


async def test_a_pending_buyer_organization_cannot_start_a_project(w):  # noqa: F811
    oid, admin = await new_org(w)
    r = await admin.post("/org/users", {"email": "buyer@initech.test", "role": "BUYER"})
    buyer = Api(w.app)
    assert (await buyer.login("buyer@initech.test", r.json()["initial_password"])).status_code == 200
    r = await buyer.post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ORG_NOT_ACTIVE"


async def test_a_declared_name_that_resembles_a_watchlist_entry_stays_pending(w):  # noqa: F811
    async with dbm.session_scope() as s:
        s.add(WatchlistEntry(id=uuid.uuid4(), name="Blocked Trading Company", aliases=[], country="IR", list_name="OFAC_SDN"))
    oid, admin = await new_org(w, "Hits Org", "hits@hits.test")
    await admin.put("/org/identity", {"legal_name": "Blocked Trading Company", "signatory": "A Person"})
    await admin.put("/org/mandate", {"payload": {}})
    sa = await w.client("admin")
    r = await sa.post(f"/admin/orgs/{oid}/verify")
    assert r.status_code == 422 and r.json()["error"]["code"] == "WATCHLIST_HIT" and r.json()["error"]["details"]["lists"] == ["OFAC_SDN"]
    assert (await admin.get("/org")).json()["status"] == "PENDING"                   # a hit is never cleared automatically


# ------------------------------------------------------------------ suspension
async def test_suspension_needs_a_reason_blocks_new_projects_and_can_be_lifted(w):  # noqa: F811
    sa, buyer = await w.client("admin"), await w.client("buyer")
    acme = str(w.orgs["acme"])
    assert (await sa.post(f"/admin/orgs/{acme}/suspend", {"reason": "short"})).status_code == 422
    assert (await sa.post(f"/admin/orgs/{acme}/suspend", {"reason": "repeated conduct flags in negotiations"})).json() == {"status": "SUSPENDED"}
    r = await buyer.post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ORG_NOT_ACTIVE"
    oa = await w.client("org_admin")
    assert (await oa.put("/org/mandate", {"payload": {}})).status_code == 403          # no changes while suspended
    assert (await sa.post(f"/admin/orgs/{acme}/reinstate", {"reason": "reviewed with the organization"})).json() == {"status": "ACTIVE"}
    assert (await buyer.post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})).status_code == 201
    ev = await w.client("evaluator")
    assert (await ev.post(f"/admin/orgs/{acme}/suspend", {"reason": "an evaluator may not do this"})).status_code == 403
    assert (await sa.post(f"/admin/orgs/{w.orgs['platform']}/suspend", {"reason": "SBN cannot suspend itself"})).status_code == 404


async def test_a_suspended_supplier_organization_is_not_found_or_quoted(w):  # noqa: F811
    await link_suppliers(w)
    sid = w.demo_suppliers[0]
    sa = await w.client("admin")
    async with dbm.get_sessionmaker()() as s:
        assert sid not in await G.inactive_supplier_ids(s)
    await sa.post(f"/admin/orgs/{w.orgs['sup1']}/suspend", {"reason": "licence lapsed, under review"})
    async with dbm.get_sessionmaker()() as s:
        assert await G.inactive_supplier_ids(s) == {sid}
        spec, rt, *_ = await w.service._build_runtime(s, (await _cfg(w)), 1, mode="replay", scenario="happy", need_index=0, seed=42,
                                                      need_fields={}, token_cap=None, pid=uuid.uuid4(), buyer_org_id=w.orgs["acme"])
    assert sid not in spec.supplier_pool and len(spec.supplier_pool) > 0


async def _cfg(w):  # noqa: F811
    from sourceloop.api.studio_support import active_pin
    async with dbm.get_sessionmaker()() as s:
        return (await active_pin(s, w.settings, w.service.studio_lock)).cfg


# ------------------------------------------------------------------ the organization's own limits
async def test_limits_are_validated_signed_versioned_and_never_shown_to_sbn(w):  # noqa: F811
    oa = await w.client("org_admin")
    for bad in ({"max_price_pct_of_index": 100, "target_price_pct_of_index": 120}, {"excluded_countries": ["Vietnam"]}, {"bogus": 1}):
        r = await oa.put("/org/mandate", {"payload": bad})
        assert r.status_code == 422 and r.json()["error"]["code"] == "MANDATE_REJECTED", bad
    assert (await oa.put("/org/mandate", {"payload": {"max_price_pct_of_index": 125, "target_price_pct_of_index": 90, "excluded_countries": ["RU"]}, "note": "first"})).json() == {"version": 1}
    assert (await oa.put("/org/mandate", {"payload": {"max_price_pct_of_index": 120, "target_price_pct_of_index": 90}})).json() == {"version": 2}
    mine = (await oa.get("/org/mandate")).json()
    assert mine["visible"] and mine["active_version"] == 2 and mine["active"]["max_price_pct_of_index"] == "120" and len(mine["versions"]) == 2
    sa = await w.client("admin")
    theirs = (await sa.get(f"/org/mandate?org_id={w.orgs['acme']}")).json()
    assert theirs["visible"] is False and "active" not in theirs and theirs["active_version"] == 2   # SBN sees that a version exists, not what it says
    assert "120" not in str(theirs)
    assert (await (await w.client("buyer")).get("/org/mandate")).status_code == 403             # even the org's own buyer user
    assert (await oa.get(f"/org/mandate?org_id={w.orgs['globex']}")).status_code == 404         # another organization is a 404
    async with dbm.get_sessionmaker()() as s:
        row = (await s.execute(select(OrgMandate).where(OrgMandate.version == 2))).scalar_one()
        assert row.signature and len(row.signature) == 64
        row.note = "tampered"
        try:
            await s.commit()
            raise AssertionError("an organization mandate must be immutable")
        except Exception as e:  # noqa: BLE001
            assert isinstance(e, ImmutableError) or "immutable" in str(e)


async def test_a_project_is_built_from_the_organizations_limits_and_keeps_the_version_it_started_with(w):  # noqa: F811
    oa, buyer = await w.client("org_admin"), await w.client("buyer")
    await oa.put("/org/mandate", {"payload": {"max_price_pct_of_index": 120, "target_price_pct_of_index": 90, "excluded_countries": ["RU"]}})
    p1 = (await buyer.post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})).json()["id"]
    await oa.put("/org/mandate", {"payload": {"max_price_pct_of_index": 150, "target_price_pct_of_index": 100}})
    p2 = (await buyer.post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})).json()["id"]
    idx = registry(42)[0].index_price
    async with dbm.get_sessionmaker()() as s:
        got = {}
        for pid in (p1, p2):
            pr = await s.get(Project, uuid.UUID(pid))
            m = await s.get(Mandate, pr.buyer_mandate_id)
            got[pid] = (pr.brief["org_overrides"]["mandates"]["buyer"]["version"], D(str(m.payload["max_unit_price"])), D(str(m.payload["target_unit_price"])),
                        m.payload["excluded_countries"], idx[pr.brief["category"]])
    (v1, hi1, lo1, ex1, i1), (v2, hi2, lo2, _ex2, i2) = got[p1], got[p2]
    assert (v1, v2) == (1, 2)
    assert hi1 == (i1 * D("1.2")).quantize(D("0.0001")) and lo1 == (i1 * D("0.9")).quantize(D("0.0001")) and "RU" in ex1
    assert hi2 == (i2 * D("1.5")).quantize(D("0.0001")) and lo2 == (i2 * D("1")).quantize(D("0.0001"))
    # a draft rebuilt later (eviction) uses the version it was pinned to, so its stored mandate still matches
    w.service.handles.pop(p1, None)
    assert (await buyer.post(f"/projects/{p1}/start")).status_code == 202


async def test_a_supplier_organizations_minimum_margin_becomes_its_agents_floor(w):  # noqa: F811
    await link_suppliers(w)
    sid, sup_admin = w.demo_suppliers[0], await w.client("sup_admin")
    assert (await sup_admin.put("/org/mandate", {"payload": {"min_margin_pct": 42}})).json() == {"version": 1}
    assert (await sup_admin.put("/org/mandate", {"payload": {"min_margin_pct": 15, "side": "buyer"}})).status_code == 201   # 'side' is forced to the org's own kind
    await sup_admin.put("/org/mandate", {"payload": {"min_margin_pct": 42}})
    async with dbm.get_sessionmaker()() as s:
        spec, rt, *_ = await w.service._build_runtime(s, await _cfg(w), 1, mode="replay", scenario="happy", need_index=0, seed=42, need_fields={},
                                                      token_cap=None, pid=uuid.uuid4(), buyer_org_id=w.orgs["acme"])
    assert spec.supplier_margin[sid] == D("42") and spec.org_pins["mandates"]["suppliers"][sid]["version"] == 3
    assert rt.make_supplier(sid).mandate.min_margin_pct == D("42")


def test_apply_mandates_only_touches_the_sides_that_stated_limits():
    spec = SimpleNamespace(buyer_max_factor=D("1.45"), buyer_target_factor=D("1.0"), extra_excluded=(), supplier_margin={})
    G.apply_mandates(spec, None, {})
    assert (spec.buyer_max_factor, spec.supplier_margin) == (D("1.45"), {})
    G.apply_mandates(spec, G.parse_limits("BUYER", {"max_price_pct_of_index": 110, "target_price_pct_of_index": 80, "excluded_countries": ["VN", "CN"]}),
                     {"S1": G.parse_limits("SUPPLIER", {"min_margin_pct": 20})})
    assert spec.buyer_max_factor == D("1.1") and spec.buyer_target_factor == D("0.8") and spec.extra_excluded == ("CN", "VN") and spec.supplier_margin == {"S1": D("20")}


# ------------------------------------------------------------------ SBN console
async def test_console_counts_flagged_turns_per_organization_and_sbn_sets_the_thresholds(w):  # noqa: F811
    await link_suppliers(w)
    sa = await w.client("admin")
    pid = (await (await w.client("buyer")).post("/projects", {"title": "t", "need_text": "500 PCB assemblies", "scenario": "happy"})).json()["id"]
    sid = w.demo_suppliers[0]
    async with dbm.session_scope() as s:
        now = SystemClock().now()
        for outcome, actor in (("INAPPROPRIATE", "buyer"), ("INAPPROPRIATE", "buyer"), ("CONCERN", "buyer"), ("CONCERN", "supplier")):
            await append_in_session(s, pid, now, actor_type="orchestrator", actor_id="orchestrator", action="negotiation_judged", rule_id=None, outcome=outcome,
                                    evidence=[{"supplier": sid, "actor": actor, "action": "counter", "round": 2, "codes": ["J_X"]}])
    c = (await sa.get("/admin/console")).json()
    by = {o["name"]: o for o in c["organizations"]["items"]}
    assert (by["Acme Buyer"]["flags"], by["Acme Buyer"]["conduct"]) == (5, "REVIEW")   # 2 inappropriate count double, plus 1 concern
    sup = next(o for o in c["organizations"]["items"] if o["id"] == str(w.orgs["sup1"]))
    assert (sup["flags"], sup["conduct"]) == (1, "OK")
    assert str(w.orgs["acme"]) in c["needs_attention"] and c["thresholds"] == {"warn_at": 2, "review_at": 5}
    assert (await sa.put("/admin/console/thresholds", {"warn_at": 5, "review_at": 5})).status_code == 422
    assert (await sa.put("/admin/console/thresholds", {"warn_at": 3, "review_at": 8})).status_code == 200
    again = (await sa.get("/admin/console")).json()
    assert again["thresholds"] == {"warn_at": 3, "review_at": 8} and {o["name"]: o for o in again["organizations"]["items"]}["Acme Buyer"]["conduct"] == "WATCH"
    # SBN proposes, it does not act alone: nothing is suspended by the count
    assert by["Acme Buyer"]["status"] == "ACTIVE"
    assert (await (await w.client("evaluator")).get("/admin/console")).status_code == 200
