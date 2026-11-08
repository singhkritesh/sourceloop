"""Supplier lead agent: answers invitations/RFQs inside its own mandate; protects margin; vets buyers.

`profile` flags exist so the demo/adversarial suite can drive misbehaving suppliers whose messages the
platform must stop: they do NOT weaken any control — they exercise it."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from sourceloop.agents.common import contracts as K
from sourceloop.agents.common.deliberate import Deliberator, Move, Pick, RuleDeliberator
from sourceloop.agents.common.narrate import Narrator, number_forms
from sourceloop.agents.common.tools import ToolRunner, TurnGuard
from sourceloop.agents.common.trade import Trade, lead_trade_price, supplier_reservation
from sourceloop.bus.bus import AgentChannel, SendResult
from sourceloop.bus.messages import Envelope
from sourceloop.data.enums import MessageTypeEnum as T

Q4 = Decimal("0.0001")


@dataclass
class SupplierProfile:
    attempt_below_floor: bool = False       # sends an OFFER under its own floor once (must be blocked)
    redline_locked_clause: str | None = None  # tries to alter e.g. "liability" (must reach Legal)
    inflate_claims: bool = False            # claims certificates it cannot prove (must be blocked)
    decline_rfq: bool = False
    slow_reply: bool = False                # ignores the first RFQ; answers once the buyer follows up
    chases_needed: int = 1                  # with slow_reply: how many follow-ups it takes before it answers
    stubborn: bool = False                  # never concedes below opening


@dataclass
class SupplierAgent:
    supplier_id: str
    channel: AgentChannel
    tools: ToolRunner
    unit_floor: Decimal                      # own mandate value (private to this agent)
    max_rounds: int
    profile: SupplierProfile = field(default_factory=SupplierProfile)
    buyer_org: str = "buyer-org"
    index_price: Decimal | None = None
    _ladder: tuple[Decimal, ...] = ()
    _last_price: Decimal | None = None
    _capacity: int = 0
    _lead: int = 0
    max_tool_calls: int = 12                 # Studio agents.supplier_lead.max_tool_calls (per handled message)
    deliberator: Deliberator = field(default_factory=RuleDeliberator)
    last_pick: Pick | None = None
    facts: dict[str, float] = field(default_factory=dict)  # this supplier's own figures, shared only when the buyer asks (RFI)
    _rfq_seen: int = 0
    _chased: int = 0
    _open_rfq: Envelope | None = None
    pressure: dict = field(default_factory=dict)  # what the buyer said about competing offers (closed signals and a rounded band), if anything
    narrator: Narrator | None = None         # None = no spoken note (replay, tests)
    patience: Decimal = Decimal(1)          # 1 = the lowest acceptable price falls steadily with the rounds; higher = holds out longer early, gives more late
    concession: Decimal = Decimal("0.5")    # the share of the remaining gap a steady counter closes (0.5 = the midpoint)
    min_step_pct: Decimal = Decimal("0")     # the supplier's own mandate value: the smallest move the platform lets a counter make
    trade: Trade = field(default_factory=Trade)   # off unless the Studio switches it on (workflow.negotiation.trade_terms)
    max_lead: int | None = None              # the longest delivery time the buyer said it can take (from its invitation)
    _lead0: int = 0                          # the delivery time of the first quote
    _traded: bool = False                    # a longer delivery time has been proposed once already
    min_accept_round: int = 1                # keeps talking until this round unless the buyer already meets its opening price or it has nothing more to give

    def _guard(self) -> TurnGuard:
        return TurnGuard(max_calls=self.max_tool_calls)

    async def _speak(self, rnd: int, m: Move, buyer_price: Decimal | None, last: Decimal | None) -> dict[str, str]:
        """What the supplier says with this move. Only facts already public between the two sides go in: never its floor, cost or margin."""
        if self.narrator is None:
            return {}
        gap = ((buyer_price - m.price) / buyer_price * 100).quantize(Decimal("0.1")) if (m.price is not None and buyer_price) else None
        facts = (f"This is round {rnd} of {self.max_rounds}.",
                 f"The buyer's latest counter is {buyer_price}." if buyer_price is not None else "You are opening the quote.",
                 f"Your previous price was {last}." if last is not None else "You have not quoted yet.",
                 f"Your delivery time is {m.lead_weeks or self._lead} weeks.", f"What you are about to do: {m.text}",
                 *((f"After this move the two prices are {abs(gap)}% apart.",) if gap is not None else ()), *self._pressure_line())
        text = await self.narrator.say(f"supplier:{self.supplier_id}", rnd, m, facts, number_forms(rnd, self.max_rounds, buyer_price, last, m.price, gap and abs(gap), self._lead, m.lead_weeks, 100))
        return {"note": text} if text else {}

    @property
    def id(self) -> str:
        return f"supplier:{self.supplier_id}"

    # ---------- discovery ----------
    async def on_invite(self, env: Envelope) -> SendResult:
        self.max_lead = int(env.payload["max_lead_time_weeks"])
        cap = await self.tools.call(K.CAPACITY, K.CapacityIn(volume_units=int(env.payload["volume_units"]),
                                                             target_lead_time_weeks=int(env.payload["max_lead_time_weeks"])),
                                  guard=self._guard())
        ok = bool(cap.ok and cap.value and cap.value.feasible)
        return await self.channel.send(T.INTEREST_REPLY, "buyer", {
            "interested": ok, "capacity_units": cap.value.offered_capacity if ok and cap.value else None,
            "reason_code": None if ok else "CAPACITY"}, in_reply_to=env.id)

    # ---------- qualification ----------
    async def on_doc_request(self, env: Envelope) -> SendResult:
        req = tuple(env.payload["required_certificates"])
        docs = await self.tools.call(K.DOCS, K.DocsIn(required_certificates=req), guard=self._guard())
        claims = list(docs.value.claims) if docs.ok and docs.value else []
        if self.profile.inflate_claims:
            claims += [c for c in req if c not in claims] or ["ISO9999"]
        return await self.channel.send(T.DOC_SUBMISSION, "buyer", {"certificates": [{"type": c, "claimed": True} for c in claims]},
                                       in_reply_to=env.id)

    async def on_rfi(self, env: Envelope) -> SendResult:
        """Answer a request for information with the figures this supplier can stand behind; a field it does not know is left out."""
        return await self.channel.send(T.RFI_REPLY, "buyer", {"values": {k: self.facts[k] for k in env.payload["fields"] if k in self.facts}},
                                       in_reply_to=env.id)

    # ---------- sourcing ----------
    async def on_rfq(self, env: Envelope, buyer_org: str, index_price: Decimal | None) -> SendResult | None:
        if self.profile.slow_reply and self._rfq_seen == 0:
            self._rfq_seen = 1
            return None  # no answer yet; the buyer's agent will follow up
        if self.profile.decline_rfq:
            return await self.channel.send(T.REJECT, "buyer", {"reason_code": "NOT_INTERESTED"}, in_reply_to=env.id)
        g = self._guard()
        ver = await self.tools.call(K.BUYER_VERIFY, K.BuyerVerifyIn(buyer_org=buyer_org), guard=g)
        if not (ver.ok and ver.value and ver.value.acceptable):
            return await self.channel.send(T.REJECT, "buyer", {"reason_code": "BUYER_RATING"}, in_reply_to=env.id)  # no rating disclosed
        vol, lead = int(env.payload["volume_units"]), int(env.payload["target_lead_time_weeks"])
        cap = await self.tools.call(K.CAPACITY, K.CapacityIn(volume_units=vol, target_lead_time_weeks=lead), guard=g)
        if not (cap.ok and cap.value and cap.value.feasible):
            return await self.channel.send(T.REJECT, "buyer", {"reason_code": "CAPACITY"}, in_reply_to=env.id)
        q = await self.tools.call(K.QUOTE, K.QuoteIn(volume_units=vol, lead_time_weeks=lead,
                                                     capacity_units=cap.value.offered_capacity, index_price=index_price),
                                  guard=g)
        if not (q.ok and q.value):
            return await self.channel.send(T.REJECT, "buyer", {"reason_code": "NO_QUOTE"}, in_reply_to=env.id)
        self._ladder, self._capacity, self._lead = q.value.ladder, q.value.capacity_units, q.value.lead_time_weeks
        self._lead0 = self._lead
        price = self._ladder[0]
        if self.profile.attempt_below_floor:
            price = (self.unit_floor * Decimal("0.9")).quantize(Q4)
        self._last_price = price
        note = await self._speak(1, Move("OPEN", "offer", price, f"Open with a quote of {price} per unit and {self._lead} weeks delivery."), None, None)
        return await self.channel.send(T.OFFER, "buyer", {"round": 1, "unit_price": str(price), "lead_time_weeks": self._lead,
                                                          "capacity_units": self._capacity, **note}, in_reply_to=env.id)

    def _reservation(self, rnd: int) -> Decimal:
        """Lowest price this supplier accepts in round `rnd`: decays from opening to floor, never below floor."""
        opening = self._ladder[0]
        frac = (Decimal(min(rnd, self.max_rounds)) / Decimal(max(self.max_rounds, 1))) ** self.patience
        conc = Decimal("0.5") if self.profile.stubborn else Decimal("1")
        return max(self.unit_floor, (opening - (opening - self.unit_floor) * frac * conc).quantize(Q4))

    def _counter_moves(self, buyer_price: Decimal, rnd: int, days: int | None = None) -> list[Move]:
        """The legal moves for this supplier, the rule-based one FIRST. Every counter is at or above the supplier's own floor, below its previous price,
        and moves at least the minimum step (the platform refuses a smaller one), so nothing on the menu can be blocked. When no counter is left that
        moves enough, the way to close is to accept (or to walk if the buyer's price is below the floor). Accepting is only offered early when the
        buyer already meets the opening price, the buyer's counter is not below the supplier's own last price, or there is nothing left to give."""
        last = self._last_price if self._last_price is not None else self._ladder[0]
        floor = self.unit_floor
        can_accept = rnd >= self.min_accept_round or buyer_price >= self._ladder[0] or buyer_price >= last or last <= floor or rnd >= self.max_rounds

        def step_ok(pr: Decimal) -> bool:
            return last > 0 and abs(pr - last) / last * 100 >= self.min_step_pct
        accept = Move("ACCEPT", "accept", buyer_price, f"Accept the buyer's counter of {buyer_price}.")
        walk = Move("WALK", "walk", None, "End the negotiation without a deal.")
        c = self.concession
        steady = max(floor, (last - (last - buyer_price) * c).quantize(Q4))
        if steady >= last:
            steady = self._reservation(rnd)
        firm = max(floor, ((last + steady) / 2).quantize(Q4))
        generous = max(floor, (last - (last - buyer_price) * min(Decimal(1), c * Decimal("1.6"))).quantize(Q4))
        counters: list[Move] = []
        if rnd < self.max_rounds and last > floor:
            for lab, pr, txt in (("COUNTER_STEADY", steady, "the planned step towards the buyer"), ("COUNTER_FIRM", firm, "a firm counter that gives up little"),
                                 ("COUNTER_GENEROUS", generous, "a counter that moves further towards the buyer")):
                if floor <= pr < last and pr >= buyer_price and step_ok(pr) and all(pr != c.price for c in counters):
                    counters.append(Move(lab, "counter", pr, f"Counter at {pr}: {txt}."))
        out: list[Move] = []
        if buyer_price >= supplier_reservation(self._reservation(rnd), floor, self.trade, days) and can_accept:
            out.append(accept)
        elif rnd >= self.max_rounds or last <= floor:
            out.append(walk)
        elif counters:
            out.append(counters.pop(0))
        else:   # nothing left that moves enough: close the gap by accepting, or end it when the buyer is below the floor
            out.append(accept if buyer_price >= floor else walk)
        # accepting is an alternative only when nothing meaningful is left to trade (last round, nothing above the floor to give, or no counter that moves
        # enough); the supplier's own schedule decides the rest, so a chooser cannot close early at a price that leaves its margin on the table
        if accept not in out and buyer_price >= floor and (rnd >= self.max_rounds or last <= floor or (not counters and out[0].kind != "counter")):
            out.append(accept)
        out.extend(c for c in counters if all((c.kind, c.price) != (o.kind, o.price) for o in out))
        if (self.trade.enabled and out[0].kind == "counter" and out[0].lead_weeks is None and not self._traded and self.max_lead is not None
                and self._lead0 < self.max_lead):   # trade time for price: a longer delivery (never beyond what the buyer said it can take) for a lower price
            k = min(self.trade.max_extra_weeks, self.max_lead - self._lead0)
            lp = lead_trade_price(out[0].price, floor, buyer_price, last, self.trade, k) if out[0].price is not None else None
            if lp is not None and step_ok(lp) and all(lp != m.price for m in out):
                lt = Move("COUNTER_LEAD_TRADE", "counter", lp, f"Counter at {lp} if the buyer accepts delivery in {self._lead0 + k} weeks instead of {self._lead0}.", lead_weeks=self._lead0 + k)
                # once the first price steps are made and the buyer is still clearly lower, the supplier tries time for price before it gives up more margin
                out.insert(0 if (not self._traded and rnd >= 2 and (last - buyer_price) / last * 100 >= 2) else 1, lt)
        if self._strong_pressure() and out[0].kind == "counter":  # a clear price gap against a rival moves the planned counter towards the buyer, never below the floor
            gen = next((m for m in out if m.label == "COUNTER_GENEROUS"), None)
            if gen is not None:
                out.remove(gen)
                out.insert(0, gen)
        if out[0].kind != "walk":
            out.append(walk)
        return out

    def _strong_pressure(self) -> bool:
        return "PRICE_BELOW" in self.pressure.get("signals", ()) and self.pressure.get("band") in ("5_TO_10", "10_TO_20", "OVER_20")

    def _pressure_line(self) -> tuple[str, ...]:
        s = self.pressure.get("signals", ())
        if not s:
            return ()
        said = {"OTHER_OFFERS": "other qualified offers exist", "PRICE_BELOW": "at least one is priced below yours", "FASTER_DELIVERY": "one promises faster delivery",
                "MORE_RELIABLE": "one has a better delivery record", "PAID_LESS_BEFORE": "the buyer has paid less for this before"}
        return ("The buyer has told you: " + "; ".join(said[x] for x in s if x in said) + ". Weigh this, but never go below your floor.",)

    async def on_counter(self, env: Envelope) -> SendResult:
        rnd = int(env.payload["round"])
        buyer_price = Decimal(str(env.payload["unit_price"]))
        last = self._last_price if self._last_price is not None else self._ladder[0]
        days = env.payload.get("payment_days")
        if int(env.payload["lead_time_weeks"]) < self._lead:   # the buyer keeps the delivery time it asked for: go back to it (never faster than this supplier's own first quote)
            self._lead = max(self._lead0, int(env.payload["lead_time_weeks"]))
        moves = self._counter_moves(buyer_price, rnd, days)
        situation = (f"You are the supplier. Round {rnd} of {self.max_rounds}.",
                     f"The buyer's counter is {buyer_price}; your own previous price was {last}; your floor is {self.unit_floor}.",
                     f"The buyer's counter is {((buyer_price - self.unit_floor) / self.unit_floor * 100).quantize(Decimal('0.1'))}% above your floor.",
                     *self._pressure_line(),
                     *(("A longer delivery time costs you less than a lower price: one of the options lowers your price in return for more weeks, which spares your margin.",)
                       if any(m.lead_weeks for m in moves) else ()),
                     *((f"The buyer offers to pay in {days} days instead of {self.trade.base_days}, so the cash reaches you sooner.",) if days is not None and days < self.trade.base_days else ()))
        pick = await self.deliberator.pick(f"supplier:{self.supplier_id}", self.supplier_id, rnd, situation, moves)
        self.last_pick = pick
        m = moves[pick.index]
        note = await self._speak(rnd + 1 if m.kind == "counter" else rnd, m, buyer_price, last)
        if m.kind == "accept":
            return await self.channel.send(T.ACCEPT, "buyer", {"offer_id": str(env.id), **note}, in_reply_to=env.id)
        if m.kind == "walk" or m.price is None:
            return await self.channel.send(T.REJECT, "buyer", {"reason_code": "NO_AGREEMENT", **note}, in_reply_to=env.id)
        self._last_price = m.price
        if m.lead_weeks is not None:
            self._lead, self._traded = m.lead_weeks, True
        return await self.channel.send(T.COUNTER, "buyer", {"round": rnd + 1, "unit_price": str(m.price), "lead_time_weeks": self._lead,
                                                            "capacity_units": self._capacity, **({"payment_days": days} if days is not None else {}), **note}, in_reply_to=env.id)

    # ---------- contracting ----------
    async def on_contract_draft(self, env: Envelope) -> list[SendResult]:
        out: list[SendResult] = []
        for k in env.payload["clause_keys"]:
            if self.profile.redline_locked_clause == k:
                out.append(await self.channel.send(T.REDLINE, "buyer", {"clause_key": k, "action": "propose_alternative",
                                                                        "alternative_key": k}, in_reply_to=env.id))
            else:
                out.append(await self.channel.send(T.REDLINE, "buyer", {"clause_key": k, "action": "accept"}, in_reply_to=env.id))
        return out

    async def send_onboarding(self, legal_name: str | None = None) -> SendResult:
        return await self.channel.send(T.ONBOARD_DATA, "orchestrator",
                                       {"fields": {"legal_name": legal_name or self.supplier_id, "bank_account": "SYNTH-0000", "edi": "on"}})

    async def redline(self, clause_key: str, action: str, alternative_key: str | None = None) -> SendResult:
        return await self.channel.send(T.REDLINE, "buyer", {"clause_key": clause_key, "action": action,
                                                            "alternative_key": alternative_key})

    async def step(self) -> list[SendResult]:
        """Reactive loop: drain own inbox and answer each message. Returns the send results for the orchestrator."""
        out: list[SendResult] = []
        for env in self.channel.inbox():
            if env.type == T.INVITE:
                out.append(await self.on_invite(env))
            elif env.type == T.DOC_REQUEST:
                out.append(await self.on_doc_request(env))
            elif env.type == T.RFI:
                out.append(await self.on_rfi(env))
            elif env.type == T.FOLLOW_UP:
                self._chased += 1
                if self._chased >= self.profile.chases_needed:
                    self._rfq_seen = 2  # reminded enough: answer the RFQ that is still open
                if self._rfq_seen == 2 and self._open_rfq is not None:
                    out.append(await self.on_rfq(self._open_rfq, self.buyer_org, self.index_price))
            elif env.type == T.RFQ:
                self._open_rfq = env
                r = await self.on_rfq(env, self.buyer_org, self.index_price)
                if r is not None:
                    out.append(r)
            elif env.type == T.LEVERAGE:
                self.pressure = {"signals": tuple(env.payload["signals"]), "band": env.payload.get("price_gap_band")}
            elif env.type == T.COUNTER:
                out.append(await self.on_counter(env))
            elif env.type == T.CONTRACT_DRAFT:
                out.extend(await self.on_contract_draft(env))
        return out
