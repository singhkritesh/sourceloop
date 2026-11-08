"""Buyer lead agent. Talks only through its AgentChannel and typed tools (no data/policy/orchestrator imports).

Strategy lives in code (concession schedule); an LLM may later *choose among code-supplied options*
via the `Chooser` hook, never invent prices.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from sourceloop.agents.common import contracts as K
from sourceloop.agents.common import par
from sourceloop.agents.common.deliberate import Deliberator, Move, Pick, RuleDeliberator
from sourceloop.agents.common.narrate import Narrator, number_forms
from sourceloop.agents.common.tools import ToolRunner, TurnGuard
from sourceloop.agents.common.trade import Trade, buyer_reservation, early_pay_price, extra_weeks
from sourceloop.bus.bus import AgentChannel, Delivered, SendResult
from sourceloop.bus.messages import Envelope
from sourceloop.data.enums import MessageTypeEnum as T

Q4 = Decimal("0.0001")


class Chooser(Protocol):
    def choose(self, options: tuple[Decimal, ...], context: dict) -> int: ...


class RuleChooser:
    def choose(self, options: tuple[Decimal, ...], context: dict) -> int:
        return 0


@dataclass
class BuyerPolicy:
    """Negotiation behaviour (all editable in the Studio via workflow/agent config)."""
    concession: Decimal = Decimal("0.45")      # fraction of the gap closed per round
    opening_discount: Decimal = Decimal("0.90")  # opening counter as a share of the supplier's offer
    delay_penalty_pct: Decimal = Decimal("20")
    news_escalate_severity: float = 0.7
    news_min_confidence: float = 0.6
    max_tool_calls_per_turn: int = 12


@dataclass
class Evaluated:
    supplier_id: str
    offer: Envelope
    landed_total: Decimal
    delay_probability: float
    news_severity: float


SAID = {"CAPACITY_TIGHT": "this order takes a large share of its capacity", "FASTER_THAN_ASKED": "it can deliver faster than you asked",
        "STRONG_RECORD": "it has a strong delivery record"}


class BuyerAgent:
    id = "buyer"
    patience = Decimal(1)              # 1 = the acceptable price rises steadily with the rounds; higher = holds out longer early, gives more late
    min_accept_round = 1               # class defaults, so an agent built without __init__ (tests) behaves as before
    narrator: Narrator | None = None
    trade = Trade()                    # off unless the Studio switches it on (workflow.negotiation.trade_terms)
    max_lead: int | None = None        # the buyer's own mandate maximum for delivery time

    def __init__(self, channel: AgentChannel, tools: ToolRunner, max_unit_price: Decimal, target_price: Decimal | None,
                 max_rounds: int, min_step_pct: Decimal, policy: BuyerPolicy | None = None,
                 chooser: Chooser | None = None, deliberator: Deliberator | None = None, narrator: Narrator | None = None,
                 min_accept_round: int = 1) -> None:
        self.ch, self.tools = channel, tools
        self.max_price, self.target = max_unit_price, target_price   # own mandate values: allowed to know
        self.max_rounds, self.min_step_pct = max_rounds, min_step_pct
        self.policy = policy or BuyerPolicy()
        self.chooser = chooser or RuleChooser()
        self.deliberator: Deliberator = deliberator or RuleDeliberator()
        self.last_pick: Pick | None = None
        self.narrator = narrator          # None = no spoken note (replay, tests)
        self.min_accept_round = min_accept_round   # the agent keeps talking until this round unless the price already meets its target
        self._said: dict[str, str] = {}              # per supplier: the words that go with the move just chosen (the negotiations with the finalists run at the same time)
        self._move: dict[str, Move] = {}             # per supplier: the move just chosen
        self._ref_lead: dict[str, int] = {}          # per supplier: the delivery time of its first quote (what the buyer asked for and was offered)
        self._days: dict[str, int] = {}              # per supplier: a shorter payment term the buyer has put on the table
        self.supplier_pressure: dict[str, tuple[str, ...]] = {}   # what each supplier has truthfully said about its own position (set by the orchestrator after it verified it)

    def _guard(self) -> TurnGuard:
        return TurnGuard(max_calls=self.policy.max_tool_calls_per_turn)

    # ---------- discovery / qualification ----------
    async def discover(self, need: K.NeedSpec, longlist: int, min_countries: int):
        return await self.tools.call(K.RESEARCH, K.ResearchIn(need=need, longlist_size=longlist, min_countries=min_countries),
                                     guard=self._guard())

    async def send_all(self, type_: T, targets: list[str], payload_of) -> dict[str, SendResult]:
        res = await par.gather(*[self.ch.send(type_, t, payload_of(t)) for t in targets])
        return dict(zip(targets, res, strict=True))

    async def screen(self, need: K.NeedSpec, supplier_id: str, declared: tuple[tuple[str, float], ...] = ()):
        return await self.tools.call(K.COMPLIANCE, K.ComplianceIn(need=need, supplier_id=supplier_id, declared=declared), guard=self._guard())

    async def region_risk(self, country: str, lead_weeks: int):
        g = self._guard()
        news, weather = await par.gather(self.tools.call(K.NEWS, K.NewsIn(country=country), guard=g),
                                       self.tools.call(K.WEATHER, K.WeatherIn(origin_country=country, lead_time_weeks=lead_weeks), guard=g))
        return news, weather

    async def report_qualification(self, supplier_id: str, status: str, reasons: tuple[str, ...]) -> SendResult:
        return await self.ch.send(T.QUAL_RESULT, "orchestrator", {"status": status, "reasons": list(reasons)[:20]})

    # ---------- sourcing ----------
    async def evaluate(self, supplier_id: str, offer: Envelope, country: str, weather_p: float, news_sev: float) -> Evaluated:
        price = Decimal(str(offer.payload["unit_price"]))
        lc = await self.tools.call(K.LANDED, K.LandedIn(unit_price=price, origin_country=country,
                                                        delay_probability=min(1.0, weather_p + news_sev * 0.1),
                                                        delay_penalty_pct=self.policy.delay_penalty_pct), guard=self._guard())
        total = lc.value.total if lc.ok and lc.value else Decimal("Infinity")
        return Evaluated(supplier_id, offer, total, weather_p, news_sev)

    def _reservation(self, rnd: int) -> Decimal:
        """Highest price the buyer will ACCEPT in round `rnd` (never above its mandate)."""
        lo = self.target if self.target is not None else self.max_price * Decimal("0.85")
        frac = (Decimal(rnd) / Decimal(max(self.max_rounds, 1))) ** self.patience
        return min(self.max_price, lo + (self.max_price - lo) * frac)

    def _res(self, rnd: int, extra: int = 0) -> Decimal:
        """What the buyer accepts this round, lower when the supplier's delivery is `extra` weeks later than first quoted (the wait has to be paid for)."""
        return buyer_reservation(self._reservation(rnd), self.trade, extra)

    def decide(self, last_supplier_price: Decimal, my_last_counter: Decimal | None, rnd: int, extra: int = 0) -> tuple[str, Decimal | None]:
        """Returns ("accept", None) | ("counter", price) | ("walk", None). Prices come from code, not an LLM."""
        if last_supplier_price <= self._res(rnd, extra) and (rnd >= self.min_accept_round or (self.target is not None and last_supplier_price <= self.target)):
            return "accept", None
        if rnd >= self.max_rounds:
            return "walk", None
        base = my_last_counter if my_last_counter is not None else (last_supplier_price * self.policy.opening_discount)
        if my_last_counter is not None:
            base = my_last_counter + (last_supplier_price - my_last_counter) * self.policy.concession
        price = min(base, self.max_price).quantize(Q4)
        if my_last_counter is not None and price <= my_last_counter * (1 + self.min_step_pct / 100):
            price = min(self.max_price, my_last_counter * (1 + self.min_step_pct / 100 * 2)).quantize(Q4)
        if price >= last_supplier_price:
            return "accept", None
        options = (price,)
        return "counter", options[self.chooser.choose(options, {"round": rnd})]

    def moves(self, last_supplier_price: Decimal, my_last_counter: Decimal | None, rnd: int, extra: int = 0, sid: str | None = None,
              lead: int | None = None) -> list[Move]:
        """The legal moves this round, the rule-based one FIRST. Every price is the code's: a counter stays above the agent's own previous
        counter by the minimum step, below the supplier's price and at or below the agent's ceiling."""
        action, price = self.decide(last_supplier_price, my_last_counter, rnd, extra)
        first = (Move("ACCEPT", "accept", last_supplier_price, f"Accept the supplier's latest price of {last_supplier_price}.") if action == "accept"
                 else Move("WALK", "walk", None, "End the negotiation with this supplier without a deal.") if action == "walk" or price is None
                 else Move("COUNTER_STEADY", "counter", price, f"Counter at {price}, the planned step towards the supplier."))
        out = [first]
        floor = (my_last_counter * (1 + self.min_step_pct / 100)).quantize(Q4) if my_last_counter is not None else None

        def add(m: Move) -> None:
            if all((m.kind, m.price) != (o.kind, o.price) for o in out):
                out.append(m)
        can_accept = rnd >= self.min_accept_round or (self.target is not None and last_supplier_price <= self.target)
        # accepting is offered as an alternative only when the price meets what the agent would accept this round, or at the last round; otherwise a chooser
        # could close early at a price the agent's own schedule says is too high
        acceptable = last_supplier_price <= self._res(rnd, extra) or rnd >= self.max_rounds
        if first.kind != "accept" and last_supplier_price <= self.max_price and can_accept and acceptable:
            add(Move("ACCEPT", "accept", last_supplier_price, f"Accept the supplier's latest price of {last_supplier_price}."))
        if rnd < self.max_rounds and first.kind in ("counter", "accept"):
            base = my_last_counter if my_last_counter is not None else (last_supplier_price * self.policy.opening_discount)
            firm = min(self.max_price, (floor if floor is not None else (last_supplier_price * Decimal("0.85"))).quantize(Q4))
            split = min(self.max_price, (base + (last_supplier_price - base) * min(Decimal(1), self.policy.concession * Decimal("1.6"))).quantize(Q4))
            for lab, pr, txt in (("COUNTER_FIRM", firm, "a firm counter that barely moves"), ("COUNTER_SPLIT", split, "a counter that splits the remaining gap")):
                if pr < last_supplier_price and (my_last_counter is None or pr > my_last_counter) and (floor is None or pr >= floor):
                    add(Move(lab, "counter", pr, f"Counter at {pr}: {txt}."))
        if self.trade.enabled and sid is not None and first.kind == "counter" and first.price is not None:
            ref = self._ref_lead.get(sid)
            if extra > 0 and ref is not None and first.price is not None:   # the supplier asked for a longer wait: one option is to hold the first delivery time
                out.append(Move("COUNTER_HOLD_LEAD", "counter", first.price, f"Counter at {first.price} and keep the delivery time at {ref} weeks instead of the {lead} the supplier asked for.", lead_weeks=ref))
            if sid not in self._days and my_last_counter is not None and self.trade.early_days < self.trade.base_days:   # never on the opening counter   # offer to pay sooner, in return for a smaller move on price
                ep = early_pay_price(first.price, next((m.price for m in out if m.label == "COUNTER_FIRM" and m.price is not None), first.price))
                lo = (my_last_counter * (1 + self.min_step_pct / 100)).quantize(Q4) if my_last_counter is not None else None
                if ep < last_supplier_price and (lo is None or ep >= lo) and (my_last_counter is None or ep > my_last_counter) and ep <= first.price:
                    early = Move("COUNTER_EARLY_PAY", "counter", ep, f"Counter at {ep} and offer to pay in {self.trade.early_days} days instead of {self.trade.base_days}, in return for a smaller move on price.",
                                 payment_days=self.trade.early_days)
                    # a sweetener to close: from the third round, when the two prices are within 3%, paying sooner is the planned counter
                    out.insert(0 if (rnd >= 3 and (last_supplier_price - ep) / last_supplier_price * 100 <= 3) else len(out), early)
        if self.max_lead is not None and lead is not None and lead > self.max_lead:   # the platform refuses an acceptance beyond the buyer's own maximum delivery time
            out = [m for m in out if m.kind != "accept"] or out
        if first.kind != "walk":
            add(Move("WALK", "walk", None, "End the negotiation with this supplier without a deal."))
        return out

    async def deliberate(self, supplier_id: str, last_supplier_price: Decimal, my_last_counter: Decimal | None, rnd: int,
                         extra: tuple[str, ...] = (), lead: int | None = None) -> tuple[str, Decimal | None]:
        """Same contract as `decide`, but the choice among the legal moves goes to the deliberator (a model in a live run)."""
        ref = self._ref_lead.setdefault(supplier_id, lead) if lead is not None else None
        later = extra_weeks(lead, ref) if (lead is not None and ref is not None) else 0
        mv = self.moves(last_supplier_price, my_last_counter, rnd, later, supplier_id, lead)
        trade_lines = ((f"The supplier now asks for delivery in {lead} weeks; its first quote was {ref} weeks. Waiting longer should be paid for with a lower price.",) if later > 0 else ())
        if any(m.payment_days for m in mv):
            trade_lines += ("Paying sooner is worth money to the supplier: one of the options offers it, so your price can move a little less.",)
        if supplier_id in self._days:
            trade_lines += (f"You have offered to pay in {self._days[supplier_id]} days instead of {self.trade.base_days}.",)
        said = self.supplier_pressure.get(supplier_id, ())
        if len(said) >= 2 and mv[0].kind == "counter":   # a supplier with several real strengths: the planned counter moves towards it (still the code's price, still under the ceiling)
            split = next((m for m in mv if m.label == "COUNTER_SPLIT"), None)
            if split is not None:
                mv.remove(split)
                mv.insert(0, split)
        gap = (last_supplier_price - my_last_counter) / last_supplier_price * 100 if my_last_counter else None
        situation = (f"You are the buyer. Round {rnd} of {self.max_rounds}.",
                     f"The supplier's latest price is {last_supplier_price}; your ceiling is {self.max_price}"
                     + (f", your target is {self.target}." if self.target is not None else "."),
                     f"Your previous counter was {my_last_counter} (the remaining gap is {gap.quantize(Decimal('0.1'))}% of the supplier's price)."
                     if my_last_counter is not None else "You have not countered yet.", *extra, *trade_lines,
                     *(("The supplier has told you: " + "; ".join(SAID[x] for x in said if x in SAID) + ". Weigh this, but never go above your ceiling.",) if said else ()))
        pick = await self.deliberator.pick("buyer", supplier_id, rnd, situation, mv)
        self.last_pick = pick
        m = mv[pick.index]
        self._move[supplier_id] = m
        if m.payment_days is not None and m.kind == "counter":
            self._days[supplier_id] = m.payment_days
        self._said[supplier_id] = await self._speak(supplier_id, rnd, m, last_supplier_price, my_last_counter, said)
        return m.kind, m.price

    async def _speak(self, sid: str, rnd: int, m: Move, supplier_price: Decimal, my_last: Decimal | None, said: tuple[str, ...]) -> str:
        """What the buyer says with this move. Only facts that are already public between the two sides go in: never the ceiling or the target."""
        if self.narrator is None:
            return ""
        gap = ((supplier_price - m.price) / supplier_price * 100).quantize(Decimal("0.1")) if m.price is not None and supplier_price else None
        facts = (f"This is round {rnd} of {self.max_rounds}.", f"The supplier's latest price is {supplier_price}.",
                 f"Your previous counter was {my_last}." if my_last is not None else "You have not countered yet.",
                 f"What you are about to do: {m.text}", *((f"After this move the two prices are {gap}% apart.",) if gap is not None else ()),
                 *(("The supplier has told you: " + "; ".join(SAID[x] for x in said if x in SAID) + ".",) if said else ()))
        return await self.narrator.say("buyer", rnd, m, facts, number_forms(rnd, self.max_rounds, supplier_price, my_last, m.price, gap, 100))

    def _note(self, sid: str) -> dict[str, str]:
        n = self._said.pop(sid, "")
        return {"note": n} if n else {}

    async def recommend_award(self, finalists: list[dict]) -> tuple[str, Pick]:
        """Which finalist to recommend to the buyer's human. Menu = the finalists, cheapest landed cost first (the rule's choice). The human
        still decides; this only changes which supplier is pre-selected and why."""
        best = Decimal(str(finalists[0]["landed"]))
        mv = [Move(f["supplier_id"], "award", None,
                   f"{f['name']}: landed cost {((Decimal(str(f['landed'])) - best) / best * 100).quantize(Decimal('0.1'))}% above the cheapest, "
                   f"delivery-delay risk {float(f['delay_p']):.0%}, lead time {f['lead']} weeks.") for f in finalists]
        pick = await self.deliberator.pick("award", None, 0, ("The negotiations are finished. These suppliers made a final offer.",), mv)
        self.last_pick = pick
        return mv[pick.index].label, pick

    async def counter(self, supplier_id: str, last: Envelope, price: Decimal, rnd: int) -> SendResult:
        m, days = self._move.pop(supplier_id, None), self._days.get(supplier_id)
        lead = m.lead_weeks if (m is not None and m.lead_weeks is not None) else int(last.payload["lead_time_weeks"])
        if self.max_lead is not None and lead > self.max_lead:   # never agree to a delivery time beyond the buyer's own maximum
            lead = self._ref_lead.get(supplier_id, self.max_lead)
        return await self.ch.send(T.COUNTER, f"supplier:{supplier_id}",
                                  {"round": rnd, "unit_price": str(price), "lead_time_weeks": lead,
                                   "capacity_units": int(last.payload["capacity_units"]), **({"payment_days": days} if days is not None else {}), **self._note(supplier_id)},
                                  in_reply_to=last.id)

    async def accept(self, supplier_id: str, target: Envelope) -> SendResult:
        return await self.ch.send(T.ACCEPT, f"supplier:{supplier_id}", {"offer_id": str(target.id), **self._note(supplier_id)}, in_reply_to=target.id)

    async def walk(self, supplier_id: str, code: str = "NO_AGREEMENT") -> SendResult:
        return await self.ch.send(T.REJECT, f"supplier:{supplier_id}", {"reason_code": code, **self._note(supplier_id)})

    # ---------- contracting ----------
    async def draft_contract(self, supplier_id: str, clause_keys: tuple[str, ...], deviations: tuple[str, ...] = ()) -> SendResult:
        return await self.ch.send(T.CONTRACT_DRAFT, f"supplier:{supplier_id}",
                                  {"clause_keys": list(clause_keys), "deviations": list(deviations)})

    async def request_signature(self, supplier_id: str, contract_id: str) -> SendResult:
        return await self.ch.send(T.SIGN_REQUEST, f"supplier:{supplier_id}", {"contract_id": contract_id})


def delivered(res: SendResult) -> bool:
    return isinstance(res, Delivered)
