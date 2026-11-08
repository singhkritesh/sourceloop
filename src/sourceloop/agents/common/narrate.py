"""What an agent SAYS: a short, plain-spoken message with its reasoning, sent along with the move the code chose.

The move and every price come from the code's menu (see `deliberate.py`); the words are only a description of that move, so a model that writes them
can never change what is agreed. Two safeguards keep the words safe: the writer is given only facts that are public between the two sides (never its
own limits), and `clean_note` refuses any text that contains a number it was not given, a link or markup. A refused or missing message becomes the
plain template sentence, so a note is always present and always true to the move. Notes are display-only: the other agent's model never reads them."""
from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol

from sourceloop.agents.common.deliberate import Move

MAX_NOTE = 280
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_BAD = re.compile(r"https?:|www\.|[<>{}\[\]`]|\bignore\b.*\binstruction", re.I)   # no markup and no links
_CURRENCY = re.compile(r"[$€£¥]")                                                          # the currency is not given: a symbol is dropped, the rest of the text stands


def number_forms(*values: Decimal | int | float | str | None) -> frozenset[str]:
    """Every way a given figure may be written in a sentence: as given, to 2, 1 and 0 decimals."""
    out: set[str] = set()
    for v in values:
        if v is None:
            continue
        try:
            d = Decimal(str(v))
        except ArithmeticError:
            d = None
        if d is None:
            continue
        out.update({format(d.normalize(), "f"), format(d.quantize(Decimal("0.01")), "f"), format(d.quantize(Decimal("0.1")), "f"), format(d.quantize(Decimal("1")), "f")})
    return frozenset(out)


def numbers_in(lines: Sequence[str]) -> frozenset[str]:
    """Every number that appears in the facts handed to the writer, in each of its written forms: those facts are public between the two sides."""
    return number_forms(*(n.replace(",", ".") for line in lines for n in _NUM.findall(line)))


def note_problem(text: str, allowed: frozenset[str], must_include: frozenset[str] | None = None, forbid: re.Pattern[str] | None = None) -> str | None:
    """Why a text may not be shown, as a code (None = fine). EMPTY, TOO_LONG, MARKUP, NUMBER_NOT_GIVEN:<n>, FIGURE_MISSING."""
    t = " ".join(_CURRENCY.sub("", text or "").split())
    if not t:
        return "EMPTY"
    if len(t) > MAX_NOTE:
        return "TOO_LONG"
    if _BAD.search(t):
        return "MARKUP"
    found = {n.replace(",", ".") for n in _NUM.findall(t)}
    for norm in sorted(found):
        if norm not in allowed and norm.rstrip("0").rstrip(".") not in allowed:
            return f"NUMBER_NOT_GIVEN:{norm}"
    if forbid is not None and forbid.search(t):
        return "CONTRADICTS_MOVE"
    if must_include and not (found & must_include or {f.rstrip("0").rstrip(".") for f in found} & must_include):
        return "FIGURE_MISSING"
    return None


def clean_note(text: str, allowed: frozenset[str], must_include: frozenset[str] | None = None, forbid: re.Pattern[str] | None = None) -> str | None:
    """The text if it is safe to show and to send, else None. Safe = one short paragraph, no link, markup or currency symbol, every number in it one we gave,
    and (when `must_include` is given) it states the figure the move is about, so a text cannot talk about some other price than the one being proposed."""
    return None if note_problem(text, allowed, must_include, forbid) else " ".join(_CURRENCY.sub("", text).split())


ACCEPT_WORD = re.compile(r"\baccept", re.I)   # a counter must not say it accepts


class Narrator(Protocol):
    async def say(self, agent: str, rnd: int, move: Move, facts: Sequence[str], allowed: frozenset[str]) -> str: ...


class TemplateNarrator:
    """The plain sentence for a move. Deterministic: used when no model is available and whenever a model's text is refused."""

    async def say(self, agent: str, rnd: int, move: Move, facts: Sequence[str], allowed: frozenset[str]) -> str:
        return template(agent, rnd, move)


def template(agent: str, rnd: int, move: Move) -> str:
    me = "buyer" if agent == "buyer" else "supplier"
    other = "supplier" if me == "buyer" else "buyer"
    if move.kind == "accept":
        return f"We accept the {other}'s price of {move.price} for this round."[:MAX_NOTE]
    if move.kind == "walk" or move.price is None:
        return f"We cannot find agreement with the {other} and will end the discussion here."
    terms = (f", paying in {move.payment_days} days" if move.payment_days else "") + (f", with delivery in {move.lead_weeks} weeks" if move.lead_weeks else "")
    return f"For round {rnd} we propose {move.price} per unit{terms}, a step towards the {other}."
