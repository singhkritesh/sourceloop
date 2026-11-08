"""The negotiation summary: each side reads only its own view, and where a company is committed or money moves the decision is refused until the
summary as it stands NOW was confirmed. The confirmation is part of the audit chain."""
import uuid

from sqlalchemy import select

from api_support import Api, resolve_all, w  # noqa: F401
from sourceloop.data import db as dbm
from sourceloop.data.models import AuditEvent
from test_studio_api import new_project, no_network, publish_change  # noqa: F401


async def _until_award(w):  # noqa: ANN001, F811
    r = await publish_change(w, lambda c: c["workflow"].update(require_summary_ack=True) or c["workflow"]["checkpoints"].update(supplier_acceptance=True))
    assert r.status_code == 201, r.text
    b = await w.client("buyer")
    p = await new_project(w)
    await b.post(f"/projects/{p['id']}/start")
    await w.service.join(p["id"])
    for _ in range(12):
        items = (await b.get(f"/approvals?status=PENDING&project_id={p['id']}")).json()["items"]
        if any(a["kind"] == "AWARD" for a in items):
            return b, p["id"], next(a for a in items if a["kind"] == "AWARD")
        await resolve_all(w, p["id"], only={"COMPLIANCE_FLAG"})
        await w.service.join(p["id"])
    raise AssertionError("the award was never asked")


async def test_the_award_needs_the_summary_confirmed_and_the_confirmation_is_audited(w):  # noqa: F811
    b, pid, item = await _until_award(w)
    s = (await b.get(f"/projects/{pid}/negotiation-summary")).json()
    assert s["ack_required"] is True and s["threads"] and s["side"] == "BUYER" and s["record"]["head_hash"] and len(s["hash"]) == 64
    assert any(t["steps"] and "per unit" in t["steps"][0]["text"] for t in s["threads"])
    body = {"status": "APPROVED", "version": item["version"]}
    r = await b.post(f"/approvals/{item['id']}/resolve", body)
    assert r.status_code == 422 and r.json()["error"]["code"] == "SUMMARY_NOT_CONFIRMED"
    r = await b.post(f"/approvals/{item['id']}/resolve", {**body, "summary_hash": "0" * 64})
    assert r.status_code == 409 and r.json()["error"]["code"] == "SUMMARY_CHANGED"
    r = await b.post(f"/approvals/{item['id']}/resolve", {**body, "summary_hash": s["hash"]})
    assert r.status_code == 200, r.text
    async with dbm.session_scope() as db:
        rows = (await db.execute(select(AuditEvent).where(AuditEvent.project_id == str(pid), AuditEvent.action == "approval_resolved"))).scalars().all()
    assert any((e.evidence[0] or {}).get("summary_ack") == s["hash"] for e in rows)


async def test_declining_never_needs_the_summary(w):  # noqa: F811
    b, pid, item = await _until_award(w)
    r = await b.post(f"/approvals/{item['id']}/resolve", {"status": "REJECTED", "version": item["version"], "comment": "none of these suit us this quarter"})
    assert r.status_code == 200, r.text


async def test_a_supplier_sees_only_its_own_thread_and_never_the_buyers_limits(w):  # noqa: F811
    from sourceloop.api.negotiation_summary import build
    from sourceloop.data.models import Project
    b, pid, item = await _until_award(w)
    full = (await b.get(f"/projects/{pid}/negotiation-summary")).json()
    assert len(full["threads"]) >= 1 and full["your_limits"]
    sid = full["threads"][0]["supplier_id"]
    async with dbm.session_scope() as db:
        mine = await build(db, await db.get(Project, uuid.UUID(str(pid))), "SUPPLIER", {sid})
    assert mine["side"] == "SUPPLIER" and set(mine["your_limits"] or {}) <= {"lowest_unit_price"} and [t["supplier_id"] for t in mine["threads"]] == [sid]
    assert all("by" in st and st["by"] in ("supplier", "buyer") for st in mine["threads"][0]["steps"])
    assert "target_unit_price" not in str(mine) and "highest_unit_price" not in str(mine) and full["your_limits"]["highest_unit_price"] not in str(mine["threads"])
    assert mine["hash"] != full["hash"]
    mi = mine["threads"][0]["insights"]
    assert mi and all(set(i) == {"kind", "text"} for i in mi) and mine["threads"][0]["verdict"]
    assert full["your_limits"]["highest_unit_price"] not in str(mi) and "target" not in str(mi).lower()      # a supplier's insights never carry the buyer's limits
    bi = full["threads"][0]["insights"]
    assert bi and not any(mine["your_limits"]["lowest_unit_price"] in i["text"] for i in bi)             # nor the buyer's carry the supplier's floor
    assert (await (await w.client("outsider")).get(f"/projects/{pid}/negotiation-summary")).status_code == 404


async def test_every_screen_shows_the_one_price_both_sides_agreed(w):  # noqa: F811
    """The supplier usually accepts the buyer's LAST counter, so the agreed price is not the supplier's own last quote. The summary (both sides), the buyer's
    award and the supplier's contract card all show the accepted offer, and it is one of the offers actually made."""
    b = await w.client("buyer")
    p = await new_project(w)
    await b.post(f"/projects/{p['id']}/start")
    await w.service.join(p["id"])
    pid = p["id"]
    for _ in range(12):
        await resolve_all(w, pid)
        await w.service.join(pid)
        if (await b.get(f"/projects/{pid}/overview")).json().get("contract"):
            break
    ov = (await b.get(f"/projects/{pid}/overview")).json()
    assert ov["award"], "the scenario should end in a deal"
    agreed, winner = ov["award"]["unit_price"], ov["award"]["supplier_id"]
    bs = (await b.get(f"/projects/{pid}/negotiation-summary")).json()
    assert float(bs["deal"]["unit_price"]) == float(agreed)
    made = {float(o["unit_price"]) for o in ov["offers"] if o["supplier_id"] == winner}
    assert float(agreed) in made
    seen: dict[int, list[str]] = {}
    for o in (x for x in ov["offers"] if x["supplier_id"] == winner):
        seen.setdefault(o["round"], []).append(o["side"])
    assert all(sides == sorted(sides, reverse=True) for sides in seen.values())  # inside a round the quote comes first, then the counter
    for who in ("supplier1", "supplier2"):
        c = await w.client(who)
        sov = (await c.get(f"/projects/{pid}/overview")).json()
        if sov.get("contract"):
            assert float(sov["contract"]["agreed_unit_price"]) == float(agreed)
            assert float((await c.get(f"/projects/{pid}/negotiation-summary")).json()["deal"]["unit_price"]) == float(agreed)
