"""The negotiation summary a person reads and confirms before a supplier is chosen, terms are accepted, a deal is signed or payment is released.

Built by CODE from the project's own records (offers and the hash-chained audit), never written by a model, so it can be checked against the chain.
Each side sees only what it is entitled to: the buyer sees every thread and its own limits, a supplier sees only its own thread, its own agent's
reasoning and the judge's verdicts on its own conduct. The other side's limits and reasoning never appear. The `hash` covers the content that
matters (not the clock), so a confirmation binds to exactly what was read; if the record changes before the person answers, it must be read again."""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sourceloop.audit.canonical import dumps, sha256_hex
from sourceloop.data.enums import ApprovalKindEnum as K
from sourceloop.data.enums import MessageTypeEnum
from sourceloop.data.models import (
    Approval,
    AuditEvent,
    Contract,
    Mandate,
    Message,
    Offer,
    Project,
    ProjectSupplier,
    Supplier,
)
from sourceloop.policy.judge import CODES
from sourceloop.policy.leverage import describe, describe_supplier

ACK_KINDS = frozenset({K.AWARD, K.SIGNATURE, K.SUPPLIER_ACCEPT, K.HOLD_RELEASE})  # the points where a company is committed or money moves
Q1, Q4 = Decimal("0.1"), Decimal("0.0001")
MOVE_TEXT = {
    "COUNTER_STEADY": "the planned step towards the other side",
    "COUNTER_FIRM": "a firm counter that gives up little",
    "COUNTER_GENEROUS": "a counter that moves further towards the other side",
    "COUNTER_LEAD_TRADE": "a lower price in exchange for a longer delivery time",
    "COUNTER_HOLD_LEAD": "a counter that keeps the first delivery time",
    "COUNTER_EARLY_PAY": "paying sooner in exchange for a smaller move on price",
    "ACCEPT": "accepting the other side's latest price",
    "WALK": "ending the negotiation without a deal",
}


async def agreed_offer(db: AsyncSession, pid: uuid.UUID, supplier_id: str) -> Offer | None:
    """The offer both sides settled on: the one the last ACCEPT between the buyer and this supplier points at (the supplier usually accepts the buyer's
    last counter, so it is NOT necessarily the supplier's own last quote). None when no accept exists."""
    me = f"supplier:{supplier_id}"
    acc = (await db.execute(select(Message).where(Message.project_id == pid, Message.type == MessageTypeEnum.ACCEPT, (Message.from_agent == me) | (Message.to_agent == me))
                            .order_by(Message.seq.desc()).limit(1))).scalar_one_or_none()
    oid = (acc.payload or {}).get("offer_id") if acc else None
    if not oid:
        return None
    try:
        key = uuid.UUID(str(oid))
    except ValueError:
        return None
    return (await db.execute(select(Offer).where(Offer.project_id == pid, Offer.message_id == key))).scalar_one_or_none()


def _ev(r: AuditEvent) -> dict[str, Any]:
    return (r.evidence or [{}])[0] if isinstance(r.evidence, list) and r.evidence else {}


def _pct(a: Decimal, b: Decimal) -> str | None:
    return str(((a - b) / a * 100).quantize(Q1)) if a > 0 else None


def _thread(sid: str, name: str, offers: list[Offer], moves: dict[tuple[str, int, str], dict], verdicts: list[AuditEvent], you: bool,
            leverage: list[AuditEvent], ended: dict[str, str] | None = None, notes: dict[Any, str] | None = None) -> dict[str, Any]:
    quotes = [o for o in offers if o.side == "supplier"]
    counters = [o for o in offers if o.side != "supplier"]
    steps: list[dict[str, Any]] = []
    prev: dict[str, Decimal] = {}
    lead_was: int | None = None
    for o in sorted(offers, key=lambda x: (x.round, x.side != "supplier")):
        who = "supplier" if o.side == "supplier" else "buyer"
        # the move that produced a step is its author's choice in the previous round (the buyer's counter at round r answers the supplier's round-r quote)
        mv = moves.get((sid, o.round if who == "buyer" else o.round - 1, who))
        label = ("You" if you else name) if who == "supplier" else ("The buyer" if you else "The buyer's agent")
        s: dict[str, Any] = {"round": o.round, "by": who, "unit_price": str(o.unit_price), "lead_time_weeks": o.lead_time_weeks,
                             "text": f"Round {o.round}: {label} {'quoted' if who == 'supplier' else 'countered at'} {o.unit_price.quantize(Q4)} per unit, {o.lead_time_weeks} weeks."}
        days = (o.terms or {}).get("payment_days")
        if days is not None:   # a payment term one side put on the table
            s["payment_days"] = days
            s["text"] += f" Payment in {days} days."
        if lead_was is not None and o.lead_time_weeks != lead_was:   # delivery time moved: a trade, not just a price step
            s["lead_from_weeks"] = lead_was
            s["text"] += f" Delivery changes from {lead_was} to {o.lead_time_weeks} weeks."
        lead_was = o.lead_time_weeks
        if notes and notes.get(o.message_id):   # what the agent said out loud with this move (display only)
            s["said"] = notes[o.message_id]
        if who in prev:   # how far this side moved from its own previous figure
            s["moved_pct"] = _pct(max(prev[who], o.unit_price), min(prev[who], o.unit_price))
        prev[who] = o.unit_price
        if mv and ((you and who == "supplier") or (not you)):
            how = "the model chose it from the code's list" if mv.get("source") == "model" else "the standard rule chose it"
            s["why"] = f"Move: {MOVE_TEXT.get(str(mv.get('chosen')), str(mv.get('chosen')).lower().replace('_', ' '))} ({how})."
        steps.append(s)
    notes = []
    for r in verdicts:
        ev = _ev(r)
        if ev.get("supplier") != sid or (you and ev.get("actor") != "supplier"):
            continue
        for c in ev.get("codes", []):
            if c in CODES:
                notes.append({"round": ev.get("round"), "by": ("you" if you else "supplier") if ev.get("actor") == "supplier" else "buyer",
                              "level": r.outcome, "text": CODES[c][1]})
    said = []
    for r in leverage:
        ev = _ev(r)
        if ev.get("supplier") != sid:
            continue
        if r.action == "supplier_leverage_stated":
            text = describe_supplier(tuple(ev.get("signals", ())))
            said.append({"by": "supplier", "text": text.replace("The supplier said:", "You told the buyer:" if you else f"{name} told your agent:")})
        else:
            text = describe(tuple(ev.get("signals", ())), ev.get("price_gap_band"))
            said.append({"by": "buyer", "text": text.replace("The buyer said:", "The buyer told you:" if you else f"Your agent told {name}:")})
    out: dict[str, Any] = {"supplier_id": sid, "name": name, "rounds": max((o.round for o in offers), default=0), "steps": steps, "conduct": notes, "leverage": said}
    if quotes:
        first, last = quotes[0].unit_price, quotes[-1].unit_price
        out["opening_quote"], out["latest_quote"] = str(first), str(last)
        out["supplier_moved_pct"] = _pct(first, last)
    if counters:
        out["latest_counter"] = str(counters[-1].unit_price)
    if quotes and counters and quotes[-1].unit_price > 0:
        out["remaining_gap_pct"] = _pct(max(counters[-1].unit_price, quotes[-1].unit_price), min(counters[-1].unit_price, quotes[-1].unit_price))   # between the buyer's latest counter and the supplier's latest quote
    if ended:
        out["ended"] = ended
    return out


_STOP_TEXT = {"JUDGED_STOP": "stopped after a conduct check", "NO_AGREEMENT": "ended without an agreement"}


async def _ends(db: AsyncSession, pid: uuid.UUID, you: bool, by_sid: dict[str, list[Offer]], names: dict[str, str], offers: list[Offer],
                rows: list[AuditEvent]) -> dict[str, dict[str, str]]:
    """How each negotiation ended, in plain words and by a code: who accepted what, who walked away, or a stop by the conduct check. A negotiation
    that is still going has no entry. Only threads that exist in this view are described."""
    by_msg = {o.message_id: o for o in offers}
    out: dict[str, dict[str, str]] = {}
    msgs = (await db.execute(select(Message).where(Message.project_id == pid, Message.type.in_((MessageTypeEnum.ACCEPT, MessageTypeEnum.REJECT))).order_by(Message.seq))).scalars()
    for m in msgs:
        sid = next((x.split(":", 1)[1] for x in (m.from_agent, m.to_agent) if x.startswith("supplier:")), None)
        if sid not in by_sid:
            continue
        sup_acts = m.from_agent.startswith("supplier:")
        who_sup = "You" if you else names.get(sid, sid)
        who_buy = "The buyer" if you else "The buyer's agent"
        if m.type is MessageTypeEnum.ACCEPT:
            try:
                o = by_msg.get(uuid.UUID(str((m.payload or {}).get("offer_id"))))
            except ValueError:
                o = None
            at = f" at {o.unit_price.quantize(Q4)} per unit, {o.lead_time_weeks} weeks (round {o.round})" if o else ""
            out[sid] = ({"code": "ACCEPTED_BY_SUPPLIER", "text": f"{who_sup} accepted the buyer's counter{at}."} if sup_acts
                        else {"code": "ACCEPTED_BY_BUYER", "text": f"{who_buy} accepted the quote{at}."})
            if (m.payload or {}).get("note"):
                out[sid]["said"] = str(m.payload["note"])
        else:
            why = _STOP_TEXT.get(str((m.payload or {}).get("reason_code")), "ended without an agreement")
            out[sid] = ({"code": "ENDED_BY_SUPPLIER", "text": f"{who_sup} ended the negotiation without an agreement."} if sup_acts
                        else {"code": "ENDED_BY_BUYER", "text": f"{who_buy} {why if why.startswith('stopped') else 'walked away without a deal'}."})
            if (m.payload or {}).get("note"):
                out[sid]["said"] = str(m.payload["note"])
    for r in rows:
        if r.action == "candidate_dropped" and _ev(r).get("supplier") in by_sid and sid_not_ended(out, _ev(r)["supplier"]):
            code = str(r.rule_id or "DROPPED")
            out[_ev(r)["supplier"]] = {"code": code, "text": "This negotiation was stopped by the platform's conduct check." if code.startswith("JUDGE") else "This negotiation was stopped by a rule."}
    return out


def sid_not_ended(out: dict[str, dict[str, str]], sid: str) -> bool:
    return sid not in out


def _moves(xs: list[Decimal]) -> list[Decimal]:
    """How far one side moved from its own previous figure each time, in percent."""
    return [abs((xs[i - 1] - xs[i]) / xs[i - 1] * 100) for i in range(1, len(xs)) if xs[i - 1] > 0]


def _insights(you: bool, t: dict[str, Any], own: dict[str, Any] | None) -> tuple[list[dict[str, str]], str]:
    """Where THIS side stands in one negotiation, in plain words, and a code for it. Built only from the side's own limits and what both sides said
    openly (the quotes and counters), never from the other side's limits. 'Probably' marks an inference from behaviour, not a fact."""
    steps = t["steps"]
    q = [Decimal(x["unit_price"]) for x in steps if x["by"] == "supplier"]
    c = [Decimal(x["unit_price"]) for x in steps if x["by"] == "buyer"]
    out: list[dict[str, str]] = []
    cap = (own or {}).get("cap")
    ended = t.get("ended")
    out.append({"kind": "round", "text": f"{t['rounds']} round{'' if t['rounds'] == 1 else 's'} so far" + (f", at most {cap}." if cap else ".")})
    other, mine_ = (c, q) if you else (q, c)
    om, mm = _moves(other), _moves(mine_)
    who = "The buyer" if you else t["name"]
    if len(om) >= 2:
        shrinking = om[-1] < om[0] * Decimal("0.6")
        out.append({"kind": "pace", "text": f"{who} has moved {', then '.join(f'{x.quantize(Q1)}%' for x in om)} between its figures"
                    + (": each step is smaller than the last, so it is probably getting close to its limit (an inference from how it moves, not something it said)." if shrinking else ".")})
    elif len(om) == 1:
        out.append({"kind": "pace", "text": f"{who} has moved {om[0].quantize(Q1)}% once."})
    if len(mm) >= 1:
        out.append({"kind": "pace", "text": f"{'You' if you else 'Your agent'} moved {', then '.join(f'{x.quantize(Q1)}%' for x in mm)}."})
    verdict = "KEEP_TALKING"
    if you and own and own.get("floor") is not None and c:
        f, last = Decimal(str(own["floor"])), c[-1]
        if last >= f:
            out.append({"kind": "limit", "text": f"The buyer's latest counter ({last.quantize(Q4)}) is {((last - f) / f * 100).quantize(Q1)}% above your floor ({f.quantize(Q4)}), so you could accept it and keep that margin."})
        else:
            out.append({"kind": "limit", "text": f"The buyer's latest counter ({last.quantize(Q4)}) is {((f - last) / f * 100).quantize(Q1)}% below your floor ({f.quantize(Q4)}); your agent cannot accept it."})
            verdict = "BELOW_YOUR_FLOOR"
        out.append({"kind": "stop", "text": f"Your agent will not go below {f.quantize(Q4)}. If the buyer stops moving before it gets there, the negotiation ends without a deal."})
    if not you and own and q:
        last = q[-1]
        hi, tg = own.get("highest"), own.get("target")
        if hi is not None:
            h = Decimal(str(hi))
            if last <= h:
                out.append({"kind": "limit", "text": f"{t['name']}'s latest quote ({last.quantize(Q4)}) is {((h - last) / h * 100).quantize(Q1)}% below your highest price ({h.quantize(Q4)}): your agent could accept it."})
            else:
                out.append({"kind": "limit", "text": f"{t['name']}'s latest quote ({last.quantize(Q4)}) is above your highest price ({h.quantize(Q4)}); it has to come down by at least {((last - h) / last * 100).quantize(Q1)}% before your agent can accept."})
                verdict = "ABOVE_YOUR_LIMIT"
        if tg is not None:
            g = Decimal(str(tg))
            out.append({"kind": "limit", "text": f"Against your target ({g.quantize(Q4)}) the latest quote is " + ("at or below it." if last <= g else f"{((last - g) / g * 100).quantize(Q1)}% above it.")})
        out.append({"kind": "stop", "text": "Your agent stops when a quote falls inside your highest price and the rounds are well used, or when the supplier stops moving and no deal fits."})
    gap = t.get("remaining_gap_pct")
    if not ended and gap is not None and Decimal(gap) < 1 and verdict == "KEEP_TALKING":
        verdict = "CLOSE_TO_DEAL"
        out.append({"kind": "stop", "text": f"The two sides are only {gap}% apart: one more small move would settle it."})
    if ended:
        verdict = "AGREED" if ended["code"].startswith("ACCEPTED") else "ENDED"
        out.append({"kind": "stop", "text": ended["text"]})
    return out, verdict


async def build(db: AsyncSession, proj: Project, side: str, mine: set[str] | None = None) -> dict[str, Any]:
    """`side` is BUYER or SUPPLIER; a supplier passes the ids of its own organization's suppliers in this project."""
    you = side == "SUPPLIER"
    pid = proj.id
    names = {s.id: s.name for s in (await db.execute(select(Supplier).join(ProjectSupplier, ProjectSupplier.supplier_id == Supplier.id)
                                                     .where(ProjectSupplier.project_id == pid))).scalars()}
    q = select(Offer).where(Offer.project_id == pid).order_by(Offer.round, Offer.supplier_id, Offer.side)
    if you:
        q = q.where(Offer.supplier_id.in_(mine or {"-"}))
    offers = list((await db.execute(q)).scalars())
    rows = list((await db.execute(select(AuditEvent).where(AuditEvent.project_id == str(pid), AuditEvent.action.in_(("agent_decision", "negotiation_judged", "payment_term_selected", "leverage_stated", "supplier_leverage_stated", "candidate_dropped")))
                                  .order_by(AuditEvent.seq))).scalars())
    moves: dict[tuple[str, int, str], dict] = {}
    for r in rows:
        ev = _ev(r)
        if r.action == "agent_decision" and ev.get("supplier") is not None and ev.get("round") is not None:
            moves[(ev["supplier"], int(ev["round"]), "buyer" if ev.get("agent") == "buyer" else "supplier")] = ev
    judged = [r for r in rows if r.action == "negotiation_judged"]
    stated = [r for r in rows if r.action in ("leverage_stated", "supplier_leverage_stated")]
    by_sid: dict[str, list[Offer]] = {}
    for o in offers:
        by_sid.setdefault(o.supplier_id, []).append(o)
    ends = await _ends(db, pid, you, by_sid, names, offers, rows)
    if proj.status.value in ("DONE", "STOPPED"):   # the project is over: a thread with no accept and no walk-away simply ran out without an agreement
        for sid in by_sid:
            ends.setdefault(sid, {"code": "NO_AGREEMENT", "text": "The project ended before these two sides reached an agreement."})
    spoken = {m.id: str((m.payload or {}).get("note") or "") for m in (await db.execute(
        select(Message).where(Message.project_id == pid, Message.type.in_((MessageTypeEnum.OFFER, MessageTypeEnum.COUNTER))))).scalars()}
    threads = [_thread(s, names.get(s, s), v, moves, judged, you, stated, ends.get(s), spoken) for s, v in sorted(by_sid.items())]
    contract = (await db.execute(select(Contract).where(Contract.project_id == pid))).scalar_one_or_none()
    deal: dict[str, Any] | None = None
    if contract and (not you or contract.supplier_id in (mine or set())):
        t = next((x for x in threads if x["supplier_id"] == contract.supplier_id), None)
        agreed = await agreed_offer(db, pid, contract.supplier_id)
        days = next((_ev(r).get("payment_days") for r in reversed(rows) if r.action == "payment_term_selected" and _ev(r).get("supplier") == contract.supplier_id), None)
        if days is None and agreed is not None:   # a term the two agents agreed in the rounds
            days = (agreed.terms or {}).get("payment_days")
        deal = {"supplier": contract.supplier_id if not you else None, "name": names.get(contract.supplier_id) if not you else None,
                "unit_price": str(agreed.unit_price.quantize(Q4)) if agreed else (t or {}).get("latest_quote"), "lead_time_weeks": agreed.lead_time_weeks if agreed else None, "payment_days": days, "clauses": list(contract.clauses or []), "deviations": list(contract.deviations or []),
                "signed": contract.status == "SIGNED"}
    limits = None
    own_buyer: dict[str, Any] | None = None
    if not you and proj.buyer_mandate_id:
        m = await db.get(Mandate, proj.buyer_mandate_id)
        pl = m.payload if m else {}
        limits = {"target_unit_price": pl.get("target_unit_price"), "highest_unit_price": pl.get("max_unit_price")} if pl else None
        own_buyer = {"target": pl.get("target_unit_price"), "highest": pl.get("max_unit_price"), "cap": pl.get("max_rounds")} if pl else None
    own_sup: dict[str, dict[str, Any]] = {}
    if you:   # a supplier's own floor, from its own signed mandate; never anything of the buyer's
        for sid in sorted(by_sid):
            ps = await db.get(ProjectSupplier, (pid, sid))
            sm = (await db.get(Mandate, ps.supplier_mandate_id)).payload if ps and ps.supplier_mandate_id else None
            if sm:
                floor = (Decimal(str(sm["unit_cost"])) * (1 + Decimal(str(sm["min_margin_pct"])) / 100)).quantize(Q4)
                own_sup[sid] = {"floor": str(floor), "cap": sm.get("max_rounds")}
    for th in threads:
        th["insights"], th["verdict"] = _insights(you, th, own_sup.get(th["supplier_id"]) if you else own_buyer)
    if you and own_sup:
        limits = {"lowest_unit_price": min(v["floor"] for v in own_sup.values())}
    payment = None
    if not you:  # the bank details check belongs to the buyer's payment release; the confirmation binds to it
        hold = (await db.execute(select(Approval).where(Approval.project_id == pid, Approval.kind == K.HOLD_RELEASE).order_by(Approval.created_at.desc()))).scalars().first()
        bc = ((hold.evidence or {}).get("bank_check")) if hold else None
        if bc:
            payment = {"account_ending": bc.get("account_ending"), "checks": bc.get("checks", []), "passed": bool(bc.get("ok")),
                       "external_verification": bc.get("external_verification")}
    head = (await db.execute(select(AuditEvent.seq, AuditEvent.hash).where(AuditEvent.project_id == str(pid)).order_by(AuditEvent.seq.desc()).limit(1))).first()
    count = (await db.execute(select(func.count()).select_from(AuditEvent).where(AuditEvent.project_id == str(pid)))).scalar_one()
    content = {"side": side, "threads": threads, "deal": deal, "payment": payment, "your_limits": limits,
               "how_to_read": ("These are the offers and your agent's reasons, taken from the project's tamper-evident record. The other company's limits are never shown."
                               if you else "Every quote and counter, who chose each move, the judge's conduct notes and your own limits. Suppliers' limits are never visible to anyone but the supplier.")}
    h = sha256_hex(dumps(content))
    return {**content, "hash": h, "record": {"events": count, "head_seq": head[0] if head else None, "head_hash": head[1] if head else None},
            "assumptions": ["Payment-term prices use an assumed financing rate."] if deal and deal.get("payment_days") else []}


async def for_principal(db: AsyncSession, proj_id: uuid.UUID, side: str, mine: set[str] | None) -> dict[str, Any]:
    proj = await db.get(Project, proj_id)
    assert proj is not None
    return await build(db, proj, side, mine)
