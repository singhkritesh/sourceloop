"""Model-backed narrator (trusted side): a small local model writes what an agent says about the move the code already chose.

It only describes; it cannot change the move or any price. The prompt carries just the public facts the caller computed (never the agent's own limits),
the answer is a typed object, and `clean_note` refuses any text with a number it was not given, a link or markup. If the model is unavailable or its
text is refused, the plain template sentence is used, so a message always exists and is always true to the move."""
from __future__ import annotations

from collections.abc import Sequence

import structlog
from pydantic import BaseModel, ConfigDict, Field

from sourceloop.agents.common.deliberate import Move
from sourceloop.agents.common.narrate import (
    ACCEPT_WORD,
    clean_note,
    note_problem,
    number_forms,
    numbers_in,
    template,
)
from sourceloop.llm.client import LLMClient
from sourceloop.llm.prompt_builder import build
from sourceloop.llm.prompts_default import NOTE_BUYER, NOTE_SUPPLIER, NOTE_VARS

log = structlog.get_logger()


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(max_length=600)


class LLMNarrator:
    def __init__(self, llm: LLMClient, project_id: str) -> None:
        self.llm, self.project_id = llm, project_id
        self.stats = {"model": 0, "template": 0}

    async def say(self, agent: str, rnd: int, move: Move, facts: Sequence[str], allowed: frozenset[str]) -> str:
        key, body = ("negotiation_buyer", NOTE_BUYER) if agent == "buyer" else ("negotiation_supplier", NOTE_SUPPLIER)
        text: str | None = None
        try:
            p = build(body, NOTE_VARS, {}, Note)
            # the round's facts go in the USER message: the client's cache key is the template plus the user message, so facts in the system message
            # would make every later call in the project answer with the first one's text (the facts are code-computed, never external text)
            r = await self.llm.complete_json(project_id=self.project_id, agent_key=key, role="fast", template_hash=p.template_hash, system=p.system,
                                             user="Facts for this round:\n" + "\n".join(facts) + "\n\nWrite the message now.", schema=Note)
            must = number_forms(move.price) if (move.price is not None and move.kind in ("counter", "offer", "accept")) else None
            allow = allowed | numbers_in(facts)
            forbid = ACCEPT_WORD if move.kind in ("counter", "offer") else None   # a counter must not claim to be an acceptance
            why = note_problem(r.data.message, allow, must, forbid)
            text = None if why else clean_note(r.data.message, allow, must, forbid)
            if why:
                log.info("narration.refused", agent=agent, round=rnd, reason=why)   # a code only, never the text
        except Exception as e:  # noqa: BLE001 - advisory path: the plain sentence stands
            text = None
            log.info("narration.unavailable", agent=agent, round=rnd, reason=type(e).__name__)
        self.stats["model" if text else "template"] += 1
        return text or template(agent, rnd, move)
