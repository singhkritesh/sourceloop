"""Trading something besides price inside the rounds: a longer delivery time for a lower price, an earlier payment for a smaller price move.

Every figure here is an ASSUMPTION the operator sets in the Studio (what a week of lead time is worth, what money costs each side), never a measured
fact, and each agent is handed only its OWN value, so neither side learns what the other's time or money is worth. The platform's hard limits
(floor, ceiling, maximum lead time, minimum step) are still checked by the policy engine on the real price and lead time; this module only decides what an
agent is willing to give for what it gets. Pure functions, `Decimal` only."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

Q4 = Decimal("0.0001")


@dataclass(frozen=True)
class Trade:
    enabled: bool = False
    base_days: int = 30                  # the standard payment term a price is quoted at
    early_days: int = 10                 # the shorter term a buyer may offer in return for a smaller price move
    rate_pct: Decimal = Decimal("8")     # this agent's OWN yearly cost of money (assumed)
    lead_pct: Decimal = Decimal("1")     # this agent's OWN value of one week of delivery time, in % of the price (a buyer: what a week costs it; a supplier: what a week saves it) (assumed)
    max_extra_weeks: int = 2             # the most a supplier proposes to add to its delivery time in one trade


def extra_weeks(lead: int, reference: int) -> int:
    """Weeks beyond the reference delivery time (the first quote's); faster than the reference earns nothing."""
    return max(0, lead - reference)


def buyer_reservation(reservation: Decimal, t: Trade, extra: int) -> Decimal:
    """The highest price a buyer accepts for a delivery `extra` weeks later than the reference: the longer wait must be paid for by a lower price."""
    if not t.enabled or extra <= 0:
        return reservation
    return (reservation / (1 + t.lead_pct * extra / 100)).quantize(Q4)


def supplier_reservation(reservation: Decimal, floor: Decimal, t: Trade, days: int | None) -> Decimal:
    """The lowest price a supplier accepts when the buyer pays in `days` rather than the standard term: cash arriving sooner is worth its cost of
    money, so the price it accepts falls by that. Never below the floor."""
    r = reservation
    if t.enabled and days is not None and days < t.base_days:
        r = r * (1 - t.rate_pct * (t.base_days - days) / 36500)
    return max(floor, r.quantize(Q4))


def lead_trade_price(steady: Decimal, floor: Decimal, buyer_price: Decimal, last: Decimal, t: Trade, extra: int) -> Decimal | None:
    """The price a supplier puts with `extra` more weeks of delivery time: below its steady counter by what those weeks save it, never below the floor, always above what
    the buyer already offers (otherwise it would accept) and under its own previous price. None when that leaves no move."""
    if not t.enabled or extra <= 0:
        return None
    p = max(floor, (steady * (1 - t.lead_pct * extra / 100)).quantize(Q4))
    return p if buyer_price < p < last else None   # at or under the buyer's price the supplier should accept it, not counter


def early_pay_price(steady: Decimal, firm: Decimal) -> Decimal:
    """The price a buyer asks when it offers to pay sooner: between its planned counter and its firmest one (it moves less on price because it moves on payment)."""
    return ((steady + firm) / 2).quantize(Q4)
