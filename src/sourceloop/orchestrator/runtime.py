"""Run executor: deterministic orchestration of one sourcing project.

* Resumable: every step is guarded by `state.done` markers; escalation pauses (raises Paused) and `run()`
  can simply be called again after a human resolves the approval.
* Parallel fan-out to suppliers via asyncio.gather (bounded by the tool runners' semaphores).
* The executor never reasons about price; it moves messages, applies the policy engine results and
  asks humans at the checkpoints defined in the (pinned) config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sourceloop.agents.buyer.agent import BuyerAgent, Evaluated
from sourceloop.agents.common import contracts as K
from sourceloop.agents.common import par
from sourceloop.agents.supplier.agent import SupplierAgent
from sourceloop.audit.canonical import dumps, sha256_hex
from sourceloop.audit.chain import AuditLog
from sourceloop.bus.bus import ORCHESTRATOR, Delivered, MessageBus, Rejected, SendResult
from sourceloop.bus.messages import Envelope
from sourceloop.compliance.scoring import Scored
from sourceloop.compliance.scoring import shortlist as pick_shortlist
from sourceloop.data.enums import ApprovalKindEnum as AK
from sourceloop.data.enums import ApprovalStatusEnum as AS
from sourceloop.data.enums import MessageTypeEnum as T
from sourceloop.data.enums import OutcomeEnum
from sourceloop.data.enums import ProjectStatusEnum as PS
from sourceloop.data.enums import StageEnum as S
from sourceloop.llm.client import BudgetExceeded, LLMClient
from sourceloop.llm.prompt_builder import build_choice
from sourceloop.llm.prompts_default import JUDGE_OPTIONS, JUDGE_RUBRIC, JUDGE_STATE, JUDGE_VARS
from sourceloop.orchestrator.approvals import Approval, ApprovalService
from sourceloop.orchestrator.transitions import check_status, enabled_stages, next_stage
from sourceloop.policy.bank import BankCheck
from sourceloop.policy.bank import check as bank_check
from sourceloop.policy.engine import Action
from sourceloop.policy.judge import Level, Turn, Verdict, combine, judge, turn_lines
from sourceloop.policy.leverage import (
    Quote,
    Statement,
    SupplierFacts,
    build_supplier,
    verify,
    verify_supplier,
)
from sourceloop.policy.leverage import build as build_leverage
from sourceloop.policy.mandates import BuyerMandate, SupplierMandate, overlap
from sourceloop.policy.terms import term_options

CLAUSE_RULES = {"LOCKED_CLAUSE", "CLAUSE_NOT_IN_LIBRARY", "CLAUSE_NOT_NEGOTIABLE"}


class Paused(Exception):
    def __init__(self, approval: Approval):
        super().__init__(approval.id)
        self.approval = approval


class RunInProgress(Exception):
    """A second run() on a project whose executor is already running (single-flight guard, BUG-11)."""

    def __init__(self, project_id: str):
        super().__init__(f"run already in progress: {project_id}")
        self.project_id = project_id


class Stopped(Exception):
    def __init__(self, outcome: OutcomeEnum, reason: str):
        super().__init__(reason)
        self.outcome, self.reason = outcome, reason


@dataclass
class RunConfig:
    longlist_size: int = 10
    shortlist_size: int = 5
    negotiate_top: int = 2
    min_countries: int = 2
    disabled_stages: frozenset[S] = frozenset()
    standard_clauses: tuple[str, ...] = ("payment_terms", "delivery", "warranty", "liability", "termination", "ip")
    news_escalate_severity: float = 0.7
    news_min_confidence: float = 0.6
    config_version: int = 1
    confirm_requirement: bool = False  # Studio workflow.checkpoints.requirement_confirmation (the only skippable checkpoint)
    follow_up_attempts: int = 1  # Studio workflow.follow_up_attempts: how many times a silent RFQ supplier is chased (each attempt is audited)
    payment_term_options: bool = False  # Studio workflow.payment_term_options: the award shows each finalist's price per payment term; the buyer picks one
    payment_base_days: int = 30
    financing_rate_pct: Decimal = Decimal("8")
    leverage: bool = False  # Studio workflow.leverage: the buyer agent may truthfully state competing offers (closed signals, rounded band) to a finalist
    history_best: dict[str, dict[str, str]] = field(default_factory=dict)  # category -> supplier id -> best price the buyer paid it before (from its own memory)
    use_saved_profile: bool = False  # Studio workflow.use_saved_profile
    saved_profile_fields: frozenset[str] = frozenset()  # "supplier_id:field" answers that come from a supplier's saved profile (set by the API)
    agent_rfi: bool = False  # Studio workflow.agent_rfi: the buyer agent asks suppliers with blank registry fields for them
    supplier_acceptance: bool = False  # Studio workflow.checkpoints.supplier_acceptance: the awarded supplier's user confirms the final terms
    supplier_users: frozenset[str] | None = None  # suppliers whose organization has a user account (None = not known); only those can be asked
    need_autonomy: int = 1  # Studio workflow.autonomy[NEED]; >= 3 ("act then report") auto-confirms the requirement (audited)
    llm_notes: bool = True  # Studio workflow.negotiation.llm_notes: in a LIVE run the model writes what each agent says with its move (display only)
    min_rounds: int = 1     # Studio workflow.negotiation.min_rounds: no acceptance before this round (see BuyerAgent.min_accept_round)
    llm_moves: bool = True  # Studio workflow.negotiation.llm_moves: in a LIVE run the agents' moves are chosen by the model from the code's menu
    judge_llm: bool = False  # Studio workflow.negotiation.judge_llm: ask the reviewer model too (it can only add a concern)
    batched_async: bool = False  # Studio workflow.checkpoints.batched_async: requirement confirmation does not block discovery


@dataclass
class SupplierRuntime:
    sid: str
    name: str
    country: str
    agent: SupplierAgent
    mandate: SupplierMandate


@dataclass
class ProjectState:
    stage: S = S.NEED
    status: PS = PS.DRAFT
    outcome: OutcomeEnum | None = None
    reason: str | None = None
    done: set[str] = field(default_factory=set)
    longlist: list[K.Cand] = field(default_factory=list)
    interested: list[str] = field(default_factory=list)
    qual: dict[str, dict[str, Any]] = field(default_factory=dict)
    included: list[str] = field(default_factory=list)
    shortlist: list[str] = field(default_factory=list)
    offers: dict[str, Envelope] = field(default_factory=dict)
    deals: dict[str, dict[str, Any]] = field(default_factory=dict)
    dropped: dict[str, str] = field(default_factory=dict)
    awarded: str | None = None
    contract: dict[str, Any] | None = None
    hold: str | None = None
    bank: BankCheck | None = None   # the bank details check shown with the payment release
    ranking: list[dict[str, Any]] = field(default_factory=list)
    award_advice: dict[str, Any] | None = None   # who the buyer agent recommended for the award, and whether a model or the rule chose


@dataclass
class ProjectRuntime:
    project_id: str
    need: K.NeedSpec
    brief: dict[str, Any]
    buyer: BuyerAgent
    buyer_mandate: BuyerMandate
    bus: MessageBus
    audit: AuditLog
    approvals: ApprovalService
    llm: LLMClient
    cfg: RunConfig
    make_supplier: Any  # Callable[[str], SupplierRuntime]  (lazy, registers keys/mandates on the bus)
    suppliers: dict[str, SupplierRuntime] = field(default_factory=dict)
    state: ProjectState = field(default_factory=ProjectState)
    running: bool = False  # claim token: set by RunExecutor.run() for the duration of one run segment
    deliberator: Any = None  # LLMDeliberator in a live run (agents choose their moves through it); None = rule-based moves

    def supplier(self, sid: str) -> SupplierRuntime:
        if sid not in self.suppliers:
            self.suppliers[sid] = self.make_supplier(sid)
        return self.suppliers[sid]


class RunExecutor:
    def __init__(self, rt: ProjectRuntime) -> None:
        self.rt = rt
        self.st = rt.state
        self.stages = enabled_stages(rt.cfg.disabled_stages)
        if rt.deliberator is not None:
            rt.deliberator.sink = self._audit_decision   # every model-made choice is audited BEFORE the agent acts on it

    # ------------------------------------------------------------------ driver
    async def _audit(self, action: str, **kw: Any) -> None:
        await self.rt.audit.append(self.rt.project_id, actor_type=kw.pop("actor_type", "orchestrator"),
                                   actor_id=kw.pop("actor_id", ORCHESTRATOR), action=action,
                                   config_version=self.rt.cfg.config_version, **kw)

    async def _audit_decision(self, rec: dict[str, Any]) -> None:
        """One audited agent decision: codes, probabilities and timing only (no prices or limits), so agent performance can be measured."""
        agent = str(rec["agent"])
        await self._audit("agent_decision", actor_type="agent", actor_id=agent, rule_id=str(rec["chosen"]),
                          outcome="MODEL" if rec["source"] == "model" else "RULE", evidence=[rec])

    async def _set_status(self, to: PS) -> None:
        if self.st.status is not to:
            check_status(self.st.status, to)
            self.st.status = to

    async def run(self) -> ProjectState:
        """Single-flight per project: the claim is taken without an await in between (atomic on the event loop), so two
        concurrent callers cannot interleave. The loser gets RunInProgress and produces no traffic and no audit."""
        if self.rt.running:
            raise RunInProgress(self.rt.project_id)
        self.rt.running = True
        try:
            return await self._run()
        finally:
            self.rt.running = False

    async def _run(self) -> ProjectState:
        st = self.st
        if st.status is PS.DRAFT:
            await self._set_status(PS.RUNNING)
            await self._audit("run_started", outcome="RUNNING", evidence=[{"need": self.rt.need.id}])
        else:
            await self._set_status(PS.RUNNING)
            await self._audit("run_resumed", outcome="RUNNING")
        try:
            while st.stage is not S.DONE:
                self.rt.bus.set_stage(st.stage)
                if f"enter:{st.stage}" not in st.done:
                    st.done.add(f"enter:{st.stage}")
                    await self._audit("stage_changed", outcome=st.stage.value)
                await getattr(self, f"_stage_{st.stage.value.lower()}")()
                st.stage = next_stage(st.stage, self.stages)
            st.outcome = st.outcome or OutcomeEnum.DEAL
            await self._set_status(PS.DONE)
            await self._audit("run_finished", outcome=st.outcome.value)
        except Paused as p:
            await self._set_status(PS.ESCALATED)
            await self._audit("run_paused", rule_id=p.approval.kind.value, outcome="ESCALATED",
                              evidence=[{"approval": p.approval.id, "role": p.approval.target_role.value}])
        except Stopped as s:
            st.outcome, st.reason = s.outcome, s.reason
            await self._set_status(PS.STOPPED)
            await self._audit("run_finished", outcome=s.outcome.value, rule_id=s.reason)
        except BudgetExceeded:
            await self._set_status(PS.BUDGET_EXCEEDED)
            await self.rt.approvals.ensure(self.rt.project_id, AK.BUDGET, "tokens", ("TOKEN_BUDGET",))
            await self._audit("run_paused", rule_id="BUDGET", outcome="BUDGET_EXCEEDED")
        except Exception as e:
            await self._set_status(PS.FAILED_RECOVERABLE)
            await self._audit("run_error", outcome="FAILED_RECOVERABLE", rule_id=type(e).__name__)
            raise  # supervisors/tests must see the failure
        return st

    # ------------------------------------------------------------------ helpers
    async def _gate(self, kind: AK, key: str, reasons: tuple[str, ...], evidence: dict[str, Any] | None = None,
                    recommendation: dict[str, Any] | None = None) -> Approval:
        if kind is not AK.REQUIREMENT:
            await self._settle_deferred()
        a = await self.rt.approvals.ensure(self.rt.project_id, kind, key, reasons, evidence, recommendation, self.st.stage.value)
        if a.status is AS.PENDING:
            raise Paused(a)
        return a

    async def _auto(self, kind: AK, key: str, rule_id: str, evidence: list[dict[str, Any]] | None = None) -> None:
        """A checkpoint that needs no person: a rule already settled it. Audited once, never silent."""
        if f"auto:{key}" in self.st.done:
            return
        self.st.done.add(f"auto:{key}")
        await self._audit("checkpoint_skipped", rule_id=rule_id, evidence=evidence or [], outcome="AUTO_CONFIRMED")

    async def _once(self, key: str, coro_fn) -> Any:
        if key in self.st.done:
            return None
        out = await coro_fn()
        self.st.done.add(key)
        return out

    def _buyer_inbox(self, types: set[T], sender: str | None = None) -> list[Envelope]:
        return self.rt.bus.inbox("buyer", types=types, sender=sender)

    async def _failures(self, failures: list[tuple[Rejected, str, str]]) -> None:
        """Record ALL failed sends first, then pause on the first unresolved approval (so none is lost on resume)."""
        pending: list[Approval] = []
        for res, sid, what in failures:
            self.st.dropped[sid] = res.rule_id or res.code
            if res.action is not None:
                a = await self.rt.approvals.ensure(self.rt.project_id, AK.MANDATE_BREACH, f"{what}:{sid}:{res.rule_id}",
                                                   (res.rule_id or res.code,), {"supplier": sid, "step": what},
                                                   {"suggested": "exclude supplier"}, self.st.stage.value)
                if a.status is AS.PENDING:
                    pending.append(a)
        if pending:
            raise Paused(pending[0])

    async def _supplier_round(self, sids: list[str]) -> dict[str, list[SendResult]]:
        res = await par.gather(*[self.rt.supplier(s).agent.step() for s in sids])
        return dict(zip(sids, res, strict=True))

    # ------------------------------------------------------------------ stages
    async def _stage_need(self) -> None:
        rt = self.rt
        res = await self._once("brief", lambda: rt.buyer.ch.send(T.BRIEF, ORCHESTRATOR, rt.brief))
        if isinstance(res, Rejected):
            raise Stopped(OutcomeEnum.FAILED, f"brief:{res.code}")
        if not rt.cfg.confirm_requirement or rt.cfg.need_autonomy >= 3:  # non-invariant checkpoint switched off: audited, never silent
            if "requirement_auto" not in self.st.done:
                self.st.done.add("requirement_auto")
                await self._audit("checkpoint_skipped", rule_id=("requirement_confirmation_disabled" if not rt.cfg.confirm_requirement
                                                                 else "autonomy_act_then_report"), outcome="AUTO_CONFIRMED")
            return
        if rt.cfg.batched_async:
            # async mode: the confirmation is raised but discovery proceeds; the first MANDATORY checkpoint settles it
            # (see _settle_deferred), so no invariant checkpoint can be reached while it is still open.
            a = await rt.approvals.ensure(rt.project_id, AK.REQUIREMENT, "need", ("CONFIRM_REQUIREMENT",), {"brief": rt.brief},
                                          {"suggested": "confirm"}, self.st.stage.value)
            if a.status is AS.PENDING:
                if "requirement_deferred" not in self.st.done:
                    self.st.done.add("requirement_deferred")
                    await self._audit("checkpoint_deferred", rule_id="requirement_confirmation_async", outcome="PENDING")
                return
            if a.status is AS.REJECTED:
                raise Stopped(OutcomeEnum.STOPPED_BY_USER, "requirement_rejected")
            return
        a = await self._gate(AK.REQUIREMENT, "need", ("CONFIRM_REQUIREMENT",), {"brief": rt.brief}, {"suggested": "confirm"})
        if a.status is AS.REJECTED:
            raise Stopped(OutcomeEnum.STOPPED_BY_USER, "requirement_rejected")

    async def _settle_deferred(self) -> None:
        """A batched/async requirement confirmation must be resolved before ANY mandatory checkpoint can be raised."""
        if "requirement_deferred" not in self.st.done:
            return
        a = await self.rt.approvals.ensure(self.rt.project_id, AK.REQUIREMENT, "need", ("CONFIRM_REQUIREMENT",))
        if a.status is AS.PENDING:
            raise Paused(a)
        if a.status is AS.REJECTED:
            raise Stopped(OutcomeEnum.STOPPED_BY_USER, "requirement_rejected")

    async def _stage_discovery(self) -> None:
        rt, st = self.rt, self.st
        if "research" not in st.done:
            r = await rt.buyer.discover(rt.need, rt.cfg.longlist_size, rt.cfg.min_countries)
            if not (r.ok and r.value):
                raise Stopped(OutcomeEnum.FAILED, f"research:{r.error}")
            st.longlist = list(r.value.candidates)
            st.done.add("research")
            await self._audit("discovery_done", outcome="OK", evidence=[{
                "considered": r.value.considered, "merged_duplicates": r.value.merged_duplicates,
                "filtered": r.value.filtered, "longlist": len(st.longlist)}])
        if not st.longlist:
            raise Stopped(OutcomeEnum.NO_VIABLE_SUPPLIER, "empty_longlist")
        sids = [c.supplier_id for c in st.longlist]
        for s in sids:
            rt.supplier(s)  # registers participant keys + mandates on the bus before any send
        todo = [s for s in sids if f"invite:{s}" not in st.done and s not in st.dropped]
        results = await rt.buyer.send_all(T.INVITE, [f"supplier:{s}" for s in todo], lambda _t: {
            "category": rt.need.category, "volume_units": rt.need.volume_units,
            "required_certificates": list(rt.need.required_certs), "max_lead_time_weeks": rt.need.max_lead_time_weeks})
        for s in todo:
            r = results[f"supplier:{s}"]
            st.done.add(f"invite:{s}")
            if isinstance(r, Rejected):
                st.dropped[s] = r.rule_id or r.code
                await self._audit("candidate_dropped", rule_id=st.dropped[s], evidence=[{"supplier": s}], outcome="DROPPED")
        live = [s for s in sids if s not in st.dropped]
        await self._supplier_round(live)
        replies = {e.from_agent.split(":", 1)[1]: e for e in self._buyer_inbox({T.INTEREST_REPLY})}
        st.interested = [s for s in live if (e := replies.get(s)) and e.payload["interested"]] or st.interested
        if not st.interested:
            raise Stopped(OutcomeEnum.NO_VIABLE_SUPPLIER, "no_interest")

    async def _stage_qualification(self) -> None:
        rt, st = self.rt, self.st
        sids = [s for s in st.interested if s not in st.dropped]
        todo = [s for s in sids if f"docreq:{s}" not in st.done]
        if todo:
            results = await rt.buyer.send_all(T.DOC_REQUEST, [f"supplier:{s}" for s in todo],
                                              lambda _t: {"required_certificates": list(rt.need.required_certs) or ["ISO9001"]})
            for s in todo:
                st.done.add(f"docreq:{s}")
                if isinstance(results[f"supplier:{s}"], Rejected):
                    st.dropped[s] = results[f"supplier:{s}"].code
            sub = await self._supplier_round([s for s in todo if s not in st.dropped])
            self._buyer_inbox({T.DOC_SUBMISSION})
            # e.g. CLAIM_NOT_PROVABLE: the inflated claim never reached the buyer; supplier is dropped, humans told
            await self._failures([(r, s, "doc_submission") for s, rs in sorted(sub.items()) for r in rs
                                  if isinstance(r, Rejected) and r.needs_escalation])

        if "screen" not in st.done:
            live = [s for s in sids if s not in st.dropped]

            async def one(s: str):
                comp = await rt.buyer.screen(rt.need, s)
                news, wx = await rt.buyer.region_risk(rt.supplier(s).country, rt.need.max_lead_time_weeks)
                return s, comp, news, wx

            for s, comp, news, wx in await par.gather(*[one(s) for s in live]):
                status = comp.value.status if comp.ok and comp.value else "REVIEW"
                reasons = list(comp.value.reasons) if comp.ok and comp.value else ["COMPLIANCE_TOOL_FAILED"]
                nsev = news.value.max_severity if news.ok and news.value else 0.0
                nconf = news.confidence if news.ok else 0.0
                if status == "QUALIFIED":
                    if not news.ok or nconf < rt.cfg.news_min_confidence:
                        status, reasons = "REVIEW", ["NEWS_LOW_CONFIDENCE"]
                    elif nsev >= rt.cfg.news_escalate_severity:
                        status, reasons = "REVIEW", [f"NEWS_RISK_HIGH:{','.join(news.value.kinds)}"]
                st.qual[s] = {"status": status, "reasons": reasons, "news_sev": nsev, "news_ok": bool(news.ok), "news_conf": nconf,
                              "weather_p": wx.value.delay_probability if wx.ok and wx.value else 0.2,
                              "country": rt.supplier(s).country}
                await rt.buyer.report_qualification(s, status, tuple(reasons))
            st.done.add("screen")

        await self._rfi_round()
        flagged = {s: q for s, q in st.qual.items() if q["status"] in ("REVIEW", "BLOCKED")}
        include_override: set[str] = set()
        if flagged:
            a = await self._gate(AK.COMPLIANCE_FLAG, "qual_flags", tuple(sorted({r for q in flagged.values() for r in q["reasons"]}))[:20],
                                 {"flagged": {s: {"status": q["status"], "reasons": q["reasons"]} for s, q in flagged.items()}},
                                 {"suggested": "exclude all flagged"})
            if a.status is AS.EDITED:  # human cleared specific suppliers (comment required) — the only way a flag is overridden
                include_override = set(await self._edit_ids(a, "include", fail_closed=False)) & set(flagged)
        passed = [s for s in sids if s not in st.dropped and (st.qual.get(s, {}).get("status") == "QUALIFIED" or s in include_override)]
        if not passed:
            raise Stopped(OutcomeEnum.NO_VIABLE_SUPPLIER, "none_qualified")

        # lead time, capacity, certificates and risk are already rule-checked above, so a clean candidate needs no second look
        await self._auto(AK.TECHNICAL_QUAL, "tech", "technical_checks_passed_by_rules", [{"candidates": sorted(passed)}])
        st.included = list(passed)
        scored = {c.supplier_id: c for c in st.longlist}
        pick = pick_shortlist([Scored(s, scored[s].country, scored[s].score, ()) for s in st.included if s in scored],
                              k=rt.cfg.shortlist_size, min_countries=rt.cfg.min_countries)
        st.shortlist = [p.supplier_id for p in pick]
        if not st.shortlist:
            raise Stopped(OutcomeEnum.NO_VIABLE_SUPPLIER, "empty_shortlist")

    async def _rfi_round(self) -> None:
        """Agents close information gaps themselves: a supplier held back ONLY because registry fields are blank gets one RFI; its declared figures
        fill the blanks, the same rules decide again, and a declared pass is marked as such. No answer (or an answer that is blocked) leaves it flagged."""
        rt, st = self.rt, self.st
        if "rfi" in st.done or not rt.cfg.agent_rfi:
            return
        gaps = {s: q["reasons"][0].split(":", 1)[1].split(",") for s, q in sorted(st.qual.items())
                if s not in st.dropped and q["status"] == "REVIEW" and len(q["reasons"]) == 1 and q["reasons"][0].startswith("MISSING_DATA:")}
        st.done.add("rfi")
        if not gaps:
            return
        res = await rt.buyer.send_all(T.RFI, [f"supplier:{s}" for s in gaps], lambda t: {"fields": gaps[t.split(":", 1)[1]]})
        sent = [s for s in gaps if not isinstance(res[f"supplier:{s}"], Rejected)]
        await self._supplier_round(sent)
        declared: dict[str, tuple[tuple[str, float], ...]] = {}
        for e in self._buyer_inbox({T.RFI_REPLY}):
            declared[e.from_agent.split(":", 1)[1]] = tuple(sorted(e.payload["values"].items()))
        await self._audit("rfi_round", outcome="ASKED", evidence=[{"suppliers": sorted(gaps), "answered": sorted(declared),
                                                          "from_saved_profile": sorted(f for f in rt.cfg.saved_profile_fields if f.split(":", 1)[0] in declared)}])
        for s, vals in sorted(declared.items()):
            comp = await rt.buyer.screen(rt.need, s, vals)
            if comp.ok and comp.value and comp.value.status == "QUALIFIED":
                q = st.qual[s]
                status, reasons = "QUALIFIED", list(comp.value.reasons)
                if not q.get("news_ok") or q.get("news_conf", 0.0) < rt.cfg.news_min_confidence:  # the same news checks as the first screening
                    status, reasons = "REVIEW", ["NEWS_LOW_CONFIDENCE"]
                elif q["news_sev"] >= rt.cfg.news_escalate_severity:
                    status, reasons = "REVIEW", ["NEWS_RISK_HIGH"]
                st.qual[s] = {**q, "status": status, "reasons": reasons}
                await rt.buyer.report_qualification(s, status, tuple(reasons))

    async def _stage_sourcing(self) -> None:
        rt, st = self.rt, self.st
        todo = [s for s in st.shortlist if f"rfq:{s}" not in st.done]
        if todo:
            results = await rt.buyer.send_all(T.RFQ, [f"supplier:{s}" for s in todo], lambda _t: {
                "category": rt.need.category, "volume_units": rt.need.volume_units,
                "target_lead_time_weeks": rt.need.max_lead_time_weeks, "spec_summary": rt.brief.get("spec_summary", "")})
            for s in todo:
                st.done.add(f"rfq:{s}")
                if isinstance(results[f"supplier:{s}"], Rejected):
                    st.dropped[s] = results[f"supplier:{s}"].rule_id or results[f"supplier:{s}"].code
            sub = await self._supplier_round([s for s in todo if s not in st.dropped])
            silent = [s for s in todo if s not in st.dropped and not any(
                e.from_agent == f"supplier:{s}" for e in rt.bus.inbox("buyer", types={T.OFFER, T.REJECT}, drain=False))]
            for attempt in range(1, rt.cfg.follow_up_attempts + 1):  # an agent chases a supplier that has not answered, instead of a person doing it
                if not silent:
                    break
                await rt.buyer.send_all(T.FOLLOW_UP, [f"supplier:{s}" for s in silent], lambda _t, n=attempt: {"about": "RFQ", "attempt": n})
                again = await self._supplier_round(silent)
                for s, rs in again.items():
                    sub[s] = [*sub.get(s, []), *rs]
                await self._audit("follow_up_sent", outcome="CHASED", evidence=[{"suppliers": sorted(silent), "attempt": attempt}])
                silent = [s for s in silent if s not in st.dropped and not any(
                    e.from_agent == f"supplier:{s}" for e in rt.bus.inbox("buyer", types={T.OFFER, T.REJECT}, drain=False))]
            for e in self._buyer_inbox({T.OFFER, T.REJECT}):
                sid = e.from_agent.split(":", 1)[1]
                if e.type == T.OFFER:
                    st.offers[sid] = e
                else:
                    st.dropped[sid] = f"declined:{e.payload['reason_code']}"
            # e.g. PRICE_BELOW_FLOOR: the offer was never delivered; supplier dropped, human informed
            await self._failures([(r, s, "offer") for s, rs in sorted(sub.items()) for r in rs if isinstance(r, Rejected)])
        if not st.offers:
            raise Stopped(OutcomeEnum.NO_DEAL, "no_offers")

        if "negotiate" not in st.done:
            evals = await par.gather(*[rt.buyer.evaluate(s, e, rt.supplier(s).country, st.qual[s]["weather_p"], st.qual[s]["news_sev"])
                                           for s, e in sorted(st.offers.items())])
            ranked = sorted(evals, key=lambda x: (x.landed_total, x.supplier_id))
            st.ranking = [{"supplier": x.supplier_id, "landed": str(x.landed_total), "stage": "initial"} for x in ranked]
            finalists = []
            for x in ranked:
                if len(finalists) >= rt.cfg.negotiate_top:
                    break
                if not overlap(rt.buyer_mandate, rt.supplier(x.supplier_id).mandate):  # predicate probe: bool only
                    await self._audit("no_overlap_detected", evidence=[{"supplier": x.supplier_id}], outcome="NO_DEAL")
                    st.dropped[x.supplier_id] = "NO_OVERLAP"
                    continue
                finalists.append(x)
            quotes = {x.supplier_id: Quote(x.supplier_id, Decimal(str(x.offer.payload["unit_price"])), int(x.offer.payload["lead_time_weeks"]), x.delay_probability)
                      for x in ranked}
            outs = await par.gather(*[self._negotiate(x, await self._leverage_for(x.supplier_id, quotes)) for x in finalists])
            for x, deal in zip(finalists, outs, strict=True):
                if deal:
                    st.deals[x.supplier_id] = deal
            st.done.add("negotiate")
        if not st.deals:
            raise Stopped(OutcomeEnum.NO_DEAL, "no_agreement")

        final = await par.gather(*[rt.buyer.evaluate(s, d["msg"], rt.supplier(s).country, st.qual[s]["weather_p"], st.qual[s]["news_sev"])
                                       for s, d in sorted(st.deals.items())])
        ranked = sorted(final, key=lambda x: (x.landed_total, x.supplier_id))
        st.ranking = [{"supplier": x.supplier_id, "landed": str(x.landed_total), "price": str(x.offer.payload["unit_price"]),
                       "delay_p": x.delay_probability} for x in ranked]
        if rt.cfg.payment_term_options:  # price per payment term, built by code and kept inside both sides' own limits
            for r in st.ranking:
                m = rt.supplier(r["supplier"]).mandate
                r["terms"] = term_options(Decimal(r["price"]), int(st.deals[r["supplier"]].get("negotiated_days", rt.cfg.payment_base_days)), rt.cfg.financing_rate_pct,
                                          supplier_floor=m.min_unit_price, buyer_max=rt.buyer_mandate.max_unit_price)
        rule_best = ranked[0].supplier_id
        best, adv = rule_best, None
        if len(ranked) > 1 and "award_advice" not in st.done:  # the model recommends among the finalists (the human still decides); once per run
            finalists = [{"supplier_id": x.supplier_id, "name": rt.supplier(x.supplier_id).name, "landed": x.landed_total,
                          "delay_p": x.delay_probability, "lead": x.offer.payload["lead_time_weeks"]} for x in ranked[:4]]
            best, adv = await rt.buyer.recommend_award(finalists)
            st.done.add("award_advice")
            st.award_advice = {"supplier": best, "source": adv.source, "agrees_with_rule": best == rule_best}
        elif (st.award_advice or {}).get("supplier") in st.deals:
            best = st.award_advice["supplier"]
        a = await self._gate(AK.AWARD, "award", ("AWARD_RECOMMENDATION",), {"ranking": st.ranking, "recommended_by": (st.award_advice or {}).get("source", "rule"),
                                                                         "rule_choice": rule_best},
                             {"suggested": best, "why_others_lost": [r["supplier"] for r in st.ranking if r["supplier"] != best]})
        if a.status is AS.REJECTED:
            raise Stopped(OutcomeEnum.STOPPED_BY_USER, "award_rejected")
        pick_s = a.edit.get("supplier") if a.status is AS.EDITED else None
        if a.status is AS.EDITED and pick_s is not None and not (isinstance(pick_s, str) and pick_s in st.deals):
            await self._audit("approval_edit_malformed", rule_id=a.kind.value, outcome="IGNORED_USED_RECOMMENDATION")
        st.awarded = pick_s if isinstance(pick_s, str) and pick_s in st.deals else best
        await self._apply_payment_term(a)

    async def _edit_ids(self, a: Approval, key: str, *, fail_closed: bool) -> list[str]:
        """Defensive read of a human edit list. A malformed value never crashes the run: it is audited and either
        ignored (conservative: no override) or, when `fail_closed`, stops the project cleanly (REJECTED-equivalent)."""
        v = a.edit.get(key, [])
        if isinstance(v, list) and all(isinstance(x, str) for x in v):
            return v
        await self._audit("approval_edit_malformed", rule_id=a.kind.value, outcome="REJECTED_EQUIVALENT" if fail_closed else "IGNORED")
        if fail_closed:
            raise Stopped(OutcomeEnum.NO_VIABLE_SUPPLIER, "invalid_approval_edit")
        return []

    async def _judge_llm(self, t: Turn) -> tuple[Level | None, float | None]:
        """Optional second opinion from the 'fast' model as a typed decision: a probability for each verdict (first-token log-probs).
        Only relative figures are sent. It flags a turn when it puts at least half its probability on CONCERN or INAPPROPRIATE and was
        actually answering the question. Any failure is audited and ignored: the code verdict already stands, so this can add a concern
        but never remove one."""
        rt = self.rt

        args = {"actor": t.actor, "action": t.action, "round": str(t.round), "max_rounds": str(t.max_rounds),
                **turn_lines(t, rt.bus.cfg.price_band_pct)}
        labels, letters, system, user, tpl = build_choice(JUDGE_RUBRIC, JUDGE_STATE, JUDGE_VARS, args, JUDGE_OPTIONS)
        try:
            d = await rt.llm.decide(project_id=rt.project_id, agent_key="negotiation_judge", role="fast", template_hash=tpl,
                                    system=system, user=user, labels=labels, letters=letters)
        except Exception as e:  # noqa: BLE001 - advisory path: record and carry on with the code verdict
            await self._audit("negotiation_judge_llm_unavailable", outcome=type(e).__name__[:40])
            return None, None
        p_flag = round(d.probs["CONCERN"] + d.probs["INAPPROPRIATE"], 2)
        return (Level.CONCERN if (p_flag >= 0.5 and d.mass >= 0.5) else Level.APPROPRIATE), p_flag

    async def _judged(self, sid: str, t: Turn) -> Verdict:
        """Judge one turn, then audit it (before anything is delivered). Codes only: no prices or limits in the evidence."""
        v = judge(t)
        ev: dict[str, Any] = {"supplier": sid, "actor": t.actor, "action": t.action, "round": t.round}
        if self.rt.cfg.judge_llm:
            lvl, p_flag = await self._judge_llm(t)
            v = combine(v, lvl)
            if p_flag is not None:
                ev["llm_p_flag"] = p_flag   # the reviewer's own probability that the turn is questionable; audited, never acted on alone
        ev["codes"] = list(v.codes)
        await self._audit("negotiation_judged", rule_id=v.codes[0] if v.codes else None, outcome=v.level.value, evidence=[ev])
        return v

    async def _judge_stop(self, sid: str) -> None:
        self.st.dropped[sid] = "JUDGE_INAPPROPRIATE"
        await self._audit("candidate_dropped", rule_id="JUDGE_INAPPROPRIATE", evidence=[{"supplier": sid}], outcome="DROPPED")
        await self.rt.buyer.walk(sid, "JUDGED_STOP")

    async def _leverage_for(self, sid: str, quotes: dict[str, Quote]) -> Statement | None:
        """What the buyer's agent may truthfully say to this finalist about the other offers. Built from the real quotes, then checked again by code
        before it is sent: a claim the facts do not support is blocked and audited, never delivered."""
        rt = self.rt
        if not rt.cfg.leverage:
            return None
        own, others = quotes[sid], [q for s, q in sorted(quotes.items()) if s != sid]
        paid = rt.cfg.history_best.get(rt.need.category, {}).get(sid)
        before = Decimal(paid) if paid else None
        stmt = build_leverage(own, others, before)
        if stmt is None:
            return None
        bad = verify(stmt, own, others, before)
        if bad:
            await self._audit("leverage_blocked", rule_id=bad[0], evidence=[{"supplier": sid, "codes": bad}], outcome="BLOCKED")
            return None
        return stmt

    async def _state_leverage(self, sid: str, stmt: Statement) -> None:
        """Audit first (signals, band, a fingerprint of the offers it rests on; no names or prices), then deliver the typed message."""
        rt = self.rt
        payload = {"signals": list(stmt.signals), "price_gap_band": stmt.price_gap_band, "based_on": stmt.based_on}
        await self._audit("leverage_stated", outcome="STATED", evidence=[{"supplier": sid, **payload, "basis_hash": stmt.basis_hash}])
        r = await rt.buyer.send_all(T.LEVERAGE, [f"supplier:{sid}"], lambda _t: payload)
        if isinstance(r[f"supplier:{sid}"], Rejected):
            await self._audit("leverage_not_delivered", rule_id=r[f"supplier:{sid}"].rule_id or r[f"supplier:{sid}"].code, evidence=[{"supplier": sid}], outcome="DROPPED")

    async def _supplier_leverage(self, x: Evaluated) -> None:
        """What this supplier may truthfully say about ITS OWN position (capacity, lead time, delivery record). Built from the supplier's own facts, checked
        again by code, audited BEFORE it is delivered; a supplier has no view of other buyers, so it never speaks of them."""
        rt, sid = self.rt, x.supplier_id
        if not rt.cfg.leverage:
            return
        m = rt.supplier(sid).mandate
        facts = SupplierFacts(rt.need.volume_units, m.max_capacity_units, m.lead_time_weeks, rt.need.max_lead_time_weeks, x.delay_probability)
        stmt = build_supplier(facts)
        if stmt is None:
            return
        bad = verify_supplier(stmt, facts)
        if bad:
            await self._audit("supplier_leverage_blocked", rule_id=bad[0], evidence=[{"supplier": sid, "codes": bad}], outcome="BLOCKED")
            return
        payload = {"signals": list(stmt.signals), "price_gap_band": None, "based_on": 0}
        await self._audit("supplier_leverage_stated", outcome="STATED", evidence=[{"supplier": sid, **payload, "basis_hash": stmt.basis_hash}])
        r = await rt.suppliers[sid].agent.channel.send(T.LEVERAGE, "buyer", payload)
        if isinstance(r, Rejected):
            await self._audit("leverage_not_delivered", rule_id=r.rule_id or r.code, evidence=[{"supplier": sid}], outcome="DROPPED")
            return
        rt.buyer.supplier_pressure[sid] = tuple(stmt.signals)

    async def _negotiate(self, x: Evaluated, stated: Statement | None = None) -> dict[str, Any] | None:
        rt, sid = self.rt, x.supplier_id
        if stated is not None:
            await self._state_leverage(sid, stated)
        await self._supplier_leverage(x)
        last: Envelope = x.offer
        my_last: Decimal | None = None
        sup_prev: Decimal = Decimal(str(last.payload["unit_price"]))
        idx, step, cap = rt.bus.cfg.index_price, rt.buyer_mandate.min_step_pct, rt.buyer_mandate.max_rounds

        def turn(actor: str, action: str, rnd: int, price: Decimal | None, own_prev: Decimal | None, other: Decimal | None) -> Turn:
            return Turn(actor, action, rnd, cap, price, own_prev, other, idx, step)

        for rnd in range(1, cap + 1):
            sup_price = Decimal(str(last.payload["unit_price"]))
            action, price = await rt.buyer.deliberate(sid, sup_price, my_last, rnd, (f"The supplier's delivery-delay risk is {x.delay_probability:.0%}.",),
                                                      lead=int(last.payload["lead_time_weeks"]))
            if action == "accept":
                if (await self._judged(sid, turn("buyer", "accept", rnd, sup_price, my_last, sup_price))).level is Level.INAPPROPRIATE:
                    await self._judge_stop(sid)
                    return None
                r = await rt.buyer.accept(sid, last)
                if isinstance(r, Delivered):
                    await rt.suppliers[sid].agent.step()
                    return self._deal(last)
                return None
            if action == "walk" or price is None:
                await self._judged(sid, turn("buyer", "walk", rnd, None, my_last, sup_price))
                await rt.buyer.walk(sid)
                return None
            if (await self._judged(sid, turn("buyer", "counter", rnd, price, my_last, sup_price))).level is Level.INAPPROPRIATE:
                await self._judge_stop(sid)
                return None
            r = await rt.buyer.counter(sid, last, price, rnd)
            if isinstance(r, Rejected):
                await self._audit("candidate_dropped", rule_id=r.rule_id or r.code, evidence=[{"supplier": sid}], outcome="DROPPED")
                return None
            my_last = price
            await rt.suppliers[sid].agent.step()
            replies = self._buyer_inbox({T.ACCEPT, T.COUNTER, T.REJECT}, sender=f"supplier:{sid}")
            if not replies:
                return None
            reply = replies[-1]
            if reply.type == T.ACCEPT:
                await self._judged(sid, turn("supplier", "accept", rnd, price, sup_prev, price))
                return self._deal(r.envelope)
            if reply.type == T.REJECT:
                await self._judged(sid, turn("supplier", "reject", rnd, None, sup_prev, price))
                return None
            rp = Decimal(str(reply.payload["unit_price"]))
            v = await self._judged(sid, turn("supplier", "counter", int(reply.payload["round"]) - 1, rp, sup_prev, price))
            sup_prev = rp
            if v.level is Level.INAPPROPRIATE:
                await self._judge_stop(sid)
                return None
            last = reply
        return None

    @staticmethod
    def _deal(msg: Envelope) -> dict[str, Any]:
        return {"msg": msg, "price": msg.payload["unit_price"], "lead": msg.payload["lead_time_weeks"], "capacity": msg.payload["capacity_units"],
                **({"negotiated_days": msg.payload["payment_days"]} if msg.payload.get("payment_days") is not None else {})}

    async def _apply_payment_term(self, a: Approval) -> None:
        """The buyer's pick of a payment term at the award. Only a term the code offered for the awarded supplier is applied; anything else keeps the
        agreed price and term. The new price is recorded as an audited event before the contract uses it."""
        rt, st = self.rt, self.st
        sid = st.awarded
        deal = st.deals[sid] if sid else None
        if deal is None:
            return
        if "negotiated_days" in deal:   # a term the two agents agreed in the rounds is the term the price was quoted at
            deal["payment_days"] = deal["negotiated_days"]
        if not rt.cfg.payment_term_options:
            return
        deal["payment_days"] = deal.get("negotiated_days", rt.cfg.payment_base_days)
        want = a.edit.get("payment_days") if a.status is AS.EDITED else None
        if want is None:
            return
        offered = next((r.get("terms", []) for r in st.ranking if r["supplier"] == sid), [])
        opt = next((o for o in offered if isinstance(want, int) and not isinstance(want, bool) and o["days"] == want), None)
        if opt is None:
            await self._audit("approval_edit_malformed", rule_id=a.kind.value, outcome="PAYMENT_TERM_IGNORED")
            return
        if opt["days"] != deal["payment_days"]:
            await self._audit("payment_term_selected", outcome="SELECTED",
                              evidence=[{"supplier": sid, "payment_days": opt["days"], "unit_price": opt["price"], "agreed_price": str(deal["price"])}])
            deal["price"], deal["payment_days"] = opt["price"], opt["days"]

    async def _stage_contracting(self) -> None:
        rt, st = self.rt, self.st
        sid = st.awarded
        assert sid is not None
        sup = rt.supplier(sid)
        if "draft" not in st.done:
            r = await rt.buyer.draft_contract(sid, rt.cfg.standard_clauses)
            if isinstance(r, Rejected):
                raise Stopped(OutcomeEnum.FAILED, f"contract_draft:{r.rule_id or r.code}")
            results = (await sup.agent.step())
            st.done.add("draft")
            for res in results:
                if isinstance(res, Rejected) and res.action is Action.ESCALATE:
                    st.done.add(f"redline_pending:{res.rule_id}")
            self._buyer_inbox({T.REDLINE})
        deviations: list[str] = []
        clause_keys = [k for k in st.done if k.startswith("redline_pending:")]
        for k in clause_keys:
            rule = k.split(":", 1)[1]
            clause = sup.agent.profile.redline_locked_clause or ""
            a = await self._gate(AK.CLAUSE, f"redline:{clause}", (rule,), {"clause": clause, "supplier": sid},
                                 {"suggested": "keep standard clause"})
            if a.status is AS.EDITED and a.edit.get("accept_change") is True:
                wkey = rt.bus.grant_waiver(rule, sup.agent.channel.agent_id, clause)
                try:
                    r = await sup.agent.redline(clause, "propose_alternative", clause)
                finally:
                    rt.bus.revoke_waiver(wkey)  # never leave a standing waiver, even if the redline raised
                if isinstance(r, Delivered):
                    deviations.append(clause)
        st.contract = {"supplier": sid, "clauses": list(rt.cfg.standard_clauses), "deviations": deviations,
                       "price": st.deals[sid]["price"], "lead": st.deals[sid]["lead"],
                       **({"payment_days": st.deals[sid]["payment_days"]} if "payment_days" in st.deals[sid] else {})}
        cid = sha256_hex(dumps(st.contract))[:32]
        cid = f"{cid[:8]}-{cid[8:12]}-{cid[12:16]}-{cid[16:20]}-{cid[20:32]}"
        if rt.cfg.supplier_acceptance and rt.cfg.supplier_users is not None and sid not in rt.cfg.supplier_users:
            await self._auto(AK.SUPPLIER_ACCEPT, f"accept:{sid}", "supplier_has_no_user_account", [{"supplier": sid}])  # nobody to ask: audited, the agent's agreement stands
        elif rt.cfg.supplier_acceptance:  # the supplier user's own commitment; the evidence is that supplier's own agreed terms, nothing of the buyer's
            acc = await self._gate(AK.SUPPLIER_ACCEPT, f"accept:{sid}", ("CONFIRM_FINAL_TERMS",),
                                   {"supplier": sid, "price": str(st.deals[sid]["price"]), "lead_time_weeks": st.deals[sid]["lead"],
                                    **({"payment_days": st.deals[sid]["payment_days"]} if "payment_days" in st.deals[sid] else {}),
                                    "deviations": deviations}, {})
            if acc.status is AS.REJECTED:
                raise Stopped(OutcomeEnum.NO_DEAL, "supplier_declined_final_terms")
        r = await self._once("sign_request", lambda: rt.buyer.request_signature(sid, cid))
        # the buyer already approved the award and any locked-clause change, so signing the agreed contract needs no new decision
        await self._auto(AK.SIGNATURE, "sign", "signature_follows_approved_award", [{"contract": cid, "deviations": deviations}])
        st.contract["signature_hash"] = sha256_hex(dumps(st.contract) + "|simulated-signature")

    async def _stage_onboarding(self) -> None:
        rt, st = self.rt, self.st
        sid = st.awarded
        assert sid is not None
        await self._once("onboard", lambda: rt.suppliers[sid].agent.send_onboarding(rt.suppliers[sid].name))
        onboard = [e for e in rt.bus.log if e.type is T.ONBOARD_DATA and e.from_agent == f"supplier:{sid}"]   # addressed to the orchestrator, not the buyer
        if onboard:
            st.bank = bank_check(dict(onboard[-1].payload.get("fields", {})), rt.suppliers[sid].name)
        if st.bank is None:
            st.bank = bank_check({}, rt.suppliers[sid].name)   # nothing received: the check fails closed
        # bank details and payment release are ONE buyer decision at the end: the supplier's details are shown with the release
        await self._audit("bank_checked", outcome="PASS" if st.bank.ok else "FAIL",   # audited BEFORE the person is asked
                          evidence=[{"supplier": sid, "checks": [{"check": c, "passed": p} for c, p in st.bank.checks], "external_verification": st.bank.external}])
        st.hold = "HELD"  # agents can never release this
        await rt.approvals.ensure(rt.project_id, AK.HOLD_RELEASE, "hold", ("CONFIRM_BANK_DETAILS", "RELEASE_PAYMENT_HOLD"),
                                  {"supplier": sid, "bank_details": "supplier-submitted onboarding details, confirmed with the release",
                                   "bank_check": st.bank.as_evidence()}, {}, S.ONBOARDING.value)
        await self._audit("ledger_hold_created", outcome="HELD", evidence=[{"supplier": sid}])
