"""Trading delivery time and payment term inside the rounds: every figure is an assumption handed to one side only, the hard limits still hold on the
real price and delivery time, and nothing the menus offer can be refused by the platform."""
import dataclasses
from decimal import Decimal

from sourceloop.agents.buyer.agent import BuyerAgent
from sourceloop.agents.common.deliberate import Pick, RuleDeliberator
from sourceloop.agents.common.trade import (
    Trade,
    buyer_reservation,
    early_pay_price,
    lead_trade_price,
    supplier_reservation,
)
from sourceloop.agents.supplier.agent import SupplierAgent
from sourceloop.data.enums import MessageTypeEnum as T
from sourceloop.data.enums import OutcomeEnum
from sourceloop.orchestrator.scenario import build_project, run_to_completion
from sourceloop.studio.defaults import default_config

D = Decimal
ON = Trade(enabled=True, base_days=30, early_days=10, rate_pct=D("12"), lead_pct=D("1.5"), max_extra_weeks=2)


def test_a_longer_wait_must_be_paid_for_and_earlier_cash_lowers_what_a_supplier_accepts_but_never_below_its_floor():
    buyer = dataclasses.replace(ON, rate_pct=D("8"), lead_pct=D("1"))
    assert buyer_reservation(D("130"), buyer, 0) == D("130")
    assert buyer_reservation(D("130"), buyer, 2) < D("130") and buyer_reservation(D("130"), dataclasses.replace(buyer, enabled=False), 2) == D("130")
    assert supplier_reservation(D("125"), D("118"), ON, None) == D("125")
    assert supplier_reservation(D("125"), D("118"), ON, 10) < D("125")
    assert supplier_reservation(D("118.2"), D("118"), ON, 10) >= D("118")            # the floor is not moved by the term
    assert lead_trade_price(D("127"), D("118"), D("120"), D("130"), ON, 2) == D("123.19")
    assert lead_trade_price(D("119"), D("118.9"), D("118.8"), D("130"), ON, 2) == D("118.9")                       # the floor holds
    assert lead_trade_price(D("127"), D("118"), D("120"), D("130"), dataclasses.replace(ON, enabled=False), 2) is None
    assert early_pay_price(D("127"), D("123")) == D("125")


def _supplier(trade: Trade, max_lead: int | None = 10) -> SupplierAgent:
    a = SupplierAgent("S1", None, None, D("117.0000"), 6, min_step_pct=D("0.25"), min_accept_round=3, trade=trade)  # type: ignore[arg-type]
    a._ladder, a._last_price, a._lead, a._lead0, a.max_lead = (D("136.0000"),), D("131.4114"), 6, 6, max_lead
    return a


def test_the_supplier_menu_offers_a_lead_trade_only_inside_what_the_buyer_said_it_can_take_and_never_under_the_floor():
    moves = _supplier(ON)._counter_moves(D("120.0000"), 2)
    lead = [m for m in moves if m.label == "COUNTER_LEAD_TRADE"]
    assert len(lead) == 1 and lead[0].lead_weeks == 8 and D("117") <= lead[0].price < D("131.4114") and lead[0].price > D("120")
    assert abs(lead[0].price - D("131.4114")) / D("131.4114") * 100 >= D("0.25")
    assert _supplier(ON)._counter_moves(D("120.0000"), 1)[0].label != "COUNTER_LEAD_TRADE"   # the first step is an ordinary price step
    assert moves[0].label == "COUNTER_LEAD_TRADE"                                          # from round 2, with the buyer still clearly lower, time for price is tried first ...
    again = _supplier(ON)
    again._traded = True
    assert again._counter_moves(D("120.0000"), 2)[0].label != "COUNTER_LEAD_TRADE"         # ... once
    assert not [m for m in _supplier(dataclasses.replace(ON, enabled=False))._counter_moves(D("120.0000"), 2) if m.lead_weeks]
    assert not [m for m in _supplier(ON, max_lead=6)._counter_moves(D("120.0000"), 2) if m.lead_weeks]   # the buyer cannot take a longer wait
    capped = [m for m in _supplier(ON, max_lead=7)._counter_moves(D("120.0000"), 2) if m.lead_weeks]
    assert all(m.lead_weeks <= 7 for m in capped)


def _buyer(trade: Trade, max_lead: int = 8) -> BuyerAgent:
    b = BuyerAgent(None, None, D("140.0000"), D("120.0000"), 6, D("0.25"), min_accept_round=2)  # type: ignore[arg-type]
    b.trade, b.max_lead = trade, max_lead
    return b


def test_the_buyer_menu_can_offer_to_pay_sooner_and_hold_the_first_delivery_time_and_never_accepts_beyond_its_maximum():
    b = _buyer(dataclasses.replace(ON, rate_pct=D("8"), lead_pct=D("1")))
    b._ref_lead["S1"] = 6
    mv = b.moves(D("131.0000"), D("124.0000"), 2, 2, "S1", 8)
    early = [m for m in mv if m.label == "COUNTER_EARLY_PAY"]
    assert len(early) == 1 and early[0].payment_days == 10 and D("124") * D("1.0025") <= early[0].price < D("131")
    hold = [m for m in mv if m.label == "COUNTER_HOLD_LEAD"]
    assert len(hold) == 1 and hold[0].lead_weeks == 6
    assert not [m for m in _buyer(dataclasses.replace(ON, enabled=False)).moves(D("131.0000"), D("124.0000"), 2, 0, "S1", 6) if m.payment_days or m.lead_weeks]
    b2 = _buyer(ON, max_lead=7)
    assert not [m for m in b2.moves(D("125.0000"), D("124.0000"), 5, 2, "S1", 8) if m.kind == "accept"]   # 8 weeks is beyond the buyer's own 7
    b._days["S1"] = 10
    assert not [m for m in b.moves(D("131.0000"), D("124.0000"), 2, 0, "S1", 6) if m.label == "COUNTER_EARLY_PAY"]   # offered once


_FIRST = RuleDeliberator.pick


async def _prefer_trades(self, agent, sid, rnd, situation, moves):  # noqa: ANN001
    """Stands in for a model that likes the trade moves: picks one whenever it is on the menu (the menu is what the platform has to live with)."""
    for i, m in enumerate(moves):
        if m.label in ("COUNTER_LEAD_TRADE", "COUNTER_EARLY_PAY") and moves[0].kind == "counter":
            return Pick(i, m.label, m.kind, "rule")
    return await _FIRST(self, agent, sid, rnd, situation, moves)


async def test_a_negotiation_that_trades_terms_reaches_a_deal_inside_every_limit_and_the_terms_travel_with_the_deal(monkeypatch):
    monkeypatch.setattr(RuleDeliberator, "pick", _prefer_trades)
    cfg = default_config()
    n = cfg.workflow.negotiation.model_copy(update={"trade_terms": True, "max_rounds": 6, "min_rounds": 3, "concession": D("0.22"),
                                                    "supplier_concession": D("0.22"), "patience": D("2"), "min_step_pct": D("0.25")})
    cfg = cfg.model_copy(update={"workflow": cfg.workflow.model_copy(update={"negotiation": n})})
    spec = dataclasses.replace(cfg.to_scenario_spec(), seed=42, need_index=0, run=dataclasses.replace(cfg.to_run_config(), llm_notes=False))
    rt = build_project(spec)
    st = await run_to_completion(rt)
    assert st.outcome is OutcomeEnum.DEAL
    msgs = [e for e in rt.bus.log if e.type in (T.COUNTER, T.OFFER)]
    first_lead = {e.from_agent: int(e.payload["lead_time_weeks"]) for e in msgs if e.type is T.OFFER}
    longer = [e for e in msgs if e.from_agent.startswith("supplier:") and e.type is T.COUNTER and int(e.payload["lead_time_weeks"]) > first_lead[e.from_agent]]
    sooner = [e for e in msgs if e.from_agent == "buyer" and e.payload.get("payment_days") is not None]
    assert longer or sooner                                                       # the stand-in model's trades were on the menu and the platform delivered them
    for e in msgs:
        if e.from_agent.startswith("supplier:"):
            m = rt.supplier(e.from_agent.split(":", 1)[1]).mandate
            assert Decimal(str(e.payload["unit_price"])) >= m.min_unit_price and int(e.payload["lead_time_weeks"]) >= m.lead_time_weeks
        else:
            assert Decimal(str(e.payload["unit_price"])) <= rt.buyer_mandate.max_unit_price and int(e.payload["lead_time_weeks"]) <= rt.buyer_mandate.max_lead_time_weeks
    if sooner:   # an agreed payment term is the term the contract is priced at
        assert st.deals[st.awarded].get("negotiated_days") == 10
    won = st.deals[st.awarded]
    assert Decimal(str(won["price"])) >= rt.supplier(st.awarded).mandate.min_unit_price and int(won["lead"]) <= rt.buyer_mandate.max_lead_time_weeks


def test_a_trade_never_counters_at_or_under_the_other_sides_price_never_repeats_and_never_opens_a_negotiation():
    """Found in a live run: the supplier proposed 7 weeks at exactly the buyer's price (the conduct check rightly called that 'should have accepted'),
    proposed it again after the buyer held the first delivery time, and the buyer's opening counter with a pay-sooner offer was a 12% lowball."""
    assert lead_trade_price(D("127"), D("118"), D("123.19"), D("130"), ON, 2) is None          # the trade price would equal the buyer's own
    assert lead_trade_price(D("127"), D("118"), D("124"), D("130"), ON, 2) is None             # ... or fall under it: accept instead
    assert not [m for m in _supplier(ON)._counter_moves(D("124.5000"), 2) if m.lead_weeks]
    once = _supplier(ON)
    once._traded = True
    assert not [m for m in once._counter_moves(D("124.0000"), 3) if m.lead_weeks]              # one proposal per negotiation, even if the buyer held the delivery time
    b = _buyer(dataclasses.replace(ON, rate_pct=D("8"), lead_pct=D("1")))
    assert not [m for m in b.moves(D("129.8143"), None, 1, 0, "S1", 4) if m.payment_days]        # never on the opening counter


async def test_two_negotiations_at_the_same_time_never_swap_their_moves_or_their_words():
    """Found in a live run: the finalists are negotiated at the same time, and the buyer kept its latest move and spoken note in one shared attribute,
    so one supplier's 'keep the first delivery time' went out in the other supplier's counter."""
    import asyncio
    from types import SimpleNamespace

    class Slow(RuleDeliberator):
        async def pick(self, agent, sid, rnd, situation, moves):  # noqa: ANN001
            await asyncio.sleep(0.02 if sid == "A" else 0.0)                       # A answers last, B first: their turns overlap
            idx = next((i for i, m in enumerate(moves) if m.label == "COUNTER_HOLD_LEAD"), 0) if sid == "A" else 0
            return Pick(idx, moves[idx].label, moves[idx].kind, "rule")

    class Words:
        async def say(self, agent, rnd, move, facts, allowed):  # noqa: ANN001
            await asyncio.sleep(0)
            return f"words for {move.label}"

    sent = []

    class Ch:
        async def send(self, type_, to, payload, in_reply_to=None):  # noqa: ANN001
            sent.append((to, payload))
            return SimpleNamespace(envelope=None)

    b = BuyerAgent(Ch(), None, D("140.0000"), D("120.0000"), 6, D("0.25"), deliberator=Slow(), narrator=Words(), min_accept_round=2)  # type: ignore[arg-type]
    b.trade, b.max_lead = dataclasses.replace(ON, rate_pct=D("8"), lead_pct=D("1")), 8
    b._ref_lead.update({"A": 4, "B": 4})
    last = SimpleNamespace(id="x", payload={"lead_time_weeks": 6, "capacity_units": 500})

    async def turn(sid):
        _, price = await b.deliberate(sid, D("131.0000"), D("124.0000"), 2, (), lead=6)
        await b.counter(sid, last, price, 2)  # type: ignore[arg-type]
    await asyncio.gather(turn("A"), turn("B"))
    by = {to: p for to, p in sent}
    assert by["supplier:A"]["lead_time_weeks"] == 4 and by["supplier:A"]["note"] == "words for COUNTER_HOLD_LEAD"
    assert by["supplier:B"]["lead_time_weeks"] == 6 and by["supplier:B"]["note"] != by["supplier:A"]["note"]


def test_the_plain_sentence_for_a_trade_move_names_what_is_traded():
    from sourceloop.agents.common.deliberate import Move
    from sourceloop.agents.common.narrate import template
    assert "paying in 10 days" in template("buyer", 3, Move("COUNTER_EARLY_PAY", "counter", D("122.4587"), "x", payment_days=10))
    assert "delivery in 7 weeks" in template("supplier:S1", 2, Move("COUNTER_LEAD_TRADE", "counter", D("130.5474"), "x", lead_weeks=7))
    assert template("buyer", 2, Move("COUNTER_STEADY", "counter", D("1.5"), "x")) == "For round 2 we propose 1.5 per unit, a step towards the supplier."
