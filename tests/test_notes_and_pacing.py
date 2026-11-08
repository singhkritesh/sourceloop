"""What agents say is only a description of the move the code chose, and the agents keep talking until the configured round."""
import dataclasses
from decimal import Decimal

from sourceloop.agents.common.narrate import TemplateNarrator, clean_note, number_forms
from sourceloop.data.enums import MessageTypeEnum as T
from sourceloop.data.enums import OutcomeEnum
from sourceloop.orchestrator.runtime import RunConfig
from sourceloop.orchestrator.scenario import ScenarioSpec, build_project, run_to_completion


def test_a_note_may_only_use_numbers_it_was_given_and_never_a_link_or_markup():
    ok = number_forms(130.7048, 129.5, 2, 6, Decimal("0.9"))
    assert clean_note("I can come down to 130.70 this round; that is 2 of 6 rounds.", ok)
    assert clean_note("We would like to close this soon, thank you.", ok)
    assert clean_note("My floor is 118.4 so I cannot go lower.", ok) is None            # a number nobody gave it
    assert clean_note("See https://example.com for details", ok) is None
    assert clean_note("<b>Final</b> offer", ok) is None
    assert clean_note("x" * 400, ok) is None
    assert clean_note("", ok) is None


async def _run(**run):  # noqa: ANN003
    spec = ScenarioSpec(seed=42, need_index=0, narrator=run.pop("narrator", None), run=dataclasses.replace(RunConfig(), **run))
    rt = build_project(spec)
    return rt, await run_to_completion(rt)


async def test_every_move_carries_a_spoken_note_and_the_note_changes_nothing_else():
    plain_rt, plain = await _run()
    said_rt, said = await _run(narrator=TemplateNarrator())
    assert plain.outcome is OutcomeEnum.DEAL and said.outcome is OutcomeEnum.DEAL and said.awarded == plain.awarded
    assert {s: d["price"] for s, d in said.deals.items()} == {s: d["price"] for s, d in plain.deals.items()}   # same prices, same winner
    negotiating = [e for e in said_rt.bus.log if e.type in (T.OFFER, T.COUNTER, T.ACCEPT) and e.from_agent != "orchestrator"]
    assert negotiating and all(e.payload.get("note") for e in negotiating)
    assert not any(e.payload.get("note") for e in plain_rt.bus.log if e.type in (T.OFFER, T.COUNTER, T.ACCEPT))


async def test_the_agents_keep_talking_until_the_minimum_round_and_never_leave_their_limits():
    rt, st = await _run(min_rounds=3)
    assert st.outcome is OutcomeEnum.DEAL
    accepts = [e for e in rt.bus.log if e.type is T.ACCEPT]
    assert accepts
    by_offer = {str(e.id): e for e in rt.bus.log}
    for a in accepts:
        target = by_offer[a.payload["offer_id"]]
        assert int(target.payload["round"]) >= 3 or Decimal(str(target.payload["unit_price"])) <= (rt.buyer_mandate.target_unit_price or Decimal(0)) \
            or a.from_agent.startswith("supplier:")
    for e in rt.bus.log:
        if e.type in (T.COUNTER, T.OFFER) and e.from_agent.startswith("supplier:"):
            assert Decimal(str(e.payload["unit_price"])) >= rt.supplier(e.from_agent.split(":", 1)[1]).mandate.min_unit_price
        if e.type is T.COUNTER and e.from_agent == "buyer":
            assert Decimal(str(e.payload["unit_price"])) <= rt.buyer_mandate.max_unit_price


def test_a_note_about_a_price_must_state_that_price_and_no_currency_symbol():
    allowed = number_forms(129.8143, 124.9463, 2, 6)
    must = number_forms(124.9463)
    assert clean_note("We can do 124.95 per unit this round.", allowed, must)
    assert clean_note("I am pleased to present our quote of 129.81 per unit.", allowed, must) is None   # talks about the old price, not the proposal
    assert clean_note("We can do $124.95 per unit.", allowed, must) == "We can do 124.95 per unit."   # a currency symbol is dropped, the text stands
    assert clean_note("We would like to keep talking.", allowed) is not None
    from sourceloop.agents.common.narrate import ACCEPT_WORD
    assert clean_note("I propose accepting your counter of 124.95.", allowed, must, ACCEPT_WORD) is None   # that is a counter, not an acceptance
    assert clean_note("I accept your counter of 124.95.", allowed, must) is not None


def test_no_counter_on_the_supplier_menu_can_be_refused_by_the_platform():
    """The menu the model chooses from must only hold moves the rules accept: at or above the floor, below its last price, and at least the minimum step."""
    from sourceloop.agents.supplier.agent import SupplierAgent
    for last in (Decimal("131.4114"), Decimal("128.0000"), Decimal("119.5000")):
        for buyer in (Decimal("118.0000"), Decimal("127.7000"), Decimal("131.2000"), Decimal("131.4000")):
            for rnd in (1, 2, 3, 4, 5):
                a = SupplierAgent("S1", None, None, Decimal("117.0000"), 6, min_step_pct=Decimal("0.5"), min_accept_round=3)  # type: ignore[arg-type]
                a._ladder, a._last_price = (Decimal("136.0000"),), last
                moves = a._counter_moves(buyer, rnd)
                assert moves and moves[-1].kind == "walk" or moves[0].kind == "walk"
                for m in moves:
                    if m.kind == "counter":
                        assert Decimal("117.0000") <= m.price < last and abs(m.price - last) / last * 100 >= Decimal("0.5") and m.price >= buyer
                    if m.kind == "accept":
                        assert m.price >= Decimal("117.0000")


async def test_each_round_is_asked_with_its_own_facts_so_a_cached_answer_cannot_repeat():
    """The model client caches by template + user message, so the round's facts must be in the USER message (a stale first answer once repeated all project)."""
    from sourceloop.agents.common.deliberate import Move
    from sourceloop.subagents.narration import LLMNarrator, Note
    seen: list[dict] = []

    class Res:
        def __init__(self, m: str) -> None:
            self.data = Note(message=m)

    class FakeLLM:
        async def complete_json(self, **kw):  # noqa: ANN003
            seen.append(kw)
            return Res("We propose 130.55 per unit this round.")
    n = LLMNarrator(FakeLLM(), "P1")  # type: ignore[arg-type]
    mv = Move("COUNTER_STEADY", "counter", Decimal("130.5500"), "Counter at 130.5500.")
    out = await n.say("buyer", 2, mv, ("Round 2 of 6.", "Counter at 130.5500."), number_forms(2, 6, Decimal("130.55")))
    assert out == "We propose 130.55 per unit this round."
    await n.say("buyer", 3, mv, ("Round 3 of 6.", "Counter at 130.5500."), number_forms(3, 6, Decimal("130.55")))
    assert seen[0]["user"] != seen[1]["user"] and "Round 2 of 6." in seen[0]["user"] and "Round 3 of 6." in seen[1]["user"]
    assert "Round 2" not in seen[0]["system"] and "130.55" not in seen[0]["system"]      # nothing round-specific in the cached part


def test_early_acceptance_is_only_on_the_menu_when_the_agents_own_schedule_allows_it():
    """A chooser (the model) must not be able to close early at a price the agent's own schedule calls too high (buyer) or too low (supplier)."""
    from sourceloop.agents.buyer.agent import BuyerAgent
    from sourceloop.agents.supplier.agent import SupplierAgent
    b = BuyerAgent(None, None, Decimal("137"), Decimal("95"), 6, Decimal("0.25"), min_accept_round=3)  # type: ignore[arg-type]
    b.patience = Decimal(2)
    mid = b.moves(Decimal("125"), Decimal("122"), 3)
    assert not any(m.kind == "accept" for m in mid) and any(m.kind == "counter" for m in mid)       # round 3: 125 is above what it would accept now
    assert any(m.kind == "accept" for m in b.moves(Decimal("125"), Decimal("124.5"), 6))             # the last round: closing is on the menu
    assert any(m.kind == "accept" for m in b.moves(Decimal("100"), Decimal("98"), 3))                # a price under its schedule: accepting is the rule
    s = SupplierAgent("S1", None, None, Decimal("117"), 6, min_step_pct=Decimal("0.25"), min_accept_round=3, patience=Decimal(2))  # type: ignore[arg-type]
    s._ladder, s._last_price = (Decimal("136.5314"),), Decimal("132.1095")
    early = s._counter_moves(Decimal("130.5496"), 3)
    assert not any(m.kind == "accept" for m in early) and any(m.kind == "counter" for m in early)     # round 3 of 6: it holds out
    assert any(m.kind == "accept" for m in s._counter_moves(Decimal("130.5496"), 6))                  # the last round: it may close
