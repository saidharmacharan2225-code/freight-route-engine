"""LangGraph workflow for disruption triage.

    assess -> (reroute | hold)
    reroute -> verify -> (repair -> reroute | brief)
    hold -> brief -> END

Routing arithmetic stays in OR-Tools and the plan simulator. The graph only sequences
deterministic steps, and the single model-backed step (the brief) is optional.
"""

from __future__ import annotations

import asyncio
import operator
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from engine.agent.brief import BriefFacts, BriefWriter
from engine.agent.models import (
    Decision,
    DispatchBrief,
    IncidentReport,
    SeverityAssessment,
    TraceEntry,
    VerificationReport,
)
from engine.agent.policy import requires_reroute, score_severity
from engine.agent.verification import verify_plan
from engine.domain.models import FleetUnit, HubDisruption, RouteComparison, Shipment
from engine.domain.network import NetworkConditions
from engine.solver.plan import DispatchPlan
from engine.solver.service import ImpactAssessment, ReroutingService

EventSink = Callable[[str, dict[str, Any]], Awaitable[None]]
MAX_REPAIR_ATTEMPTS = 1


class TriageState(TypedDict, total=False):
    incident_id: str
    disruptions: list[HubDisruption]
    impact: ImpactAssessment
    severity: SeverityAssessment
    decision: Decision
    comparison: RouteComparison | None
    rerouted_plan: DispatchPlan | None
    verification: VerificationReport | None
    customs_enforced: frozenset[str]
    repair_attempts: int
    brief: DispatchBrief
    trace: Annotated[list[TraceEntry], operator.add]


@dataclass(frozen=True, slots=True)
class NetworkSnapshot:
    """The plan in execution and the data it was built from."""

    shipments: tuple[Shipment, ...]
    fleet: tuple[FleetUnit, ...]
    nominal: NetworkConditions
    baseline: DispatchPlan


async def _no_events(_event: str, _payload: dict[str, Any]) -> None:
    return None


class DisruptionOrchestrator:
    def __init__(
        self,
        service: ReroutingService,
        writer: BriefWriter,
        sla_risk_threshold: float,
        events: EventSink | None = None,
    ) -> None:
        self._service = service
        self._writer = writer
        self._threshold = sla_risk_threshold
        self._events = events or _no_events
        self._snapshot: NetworkSnapshot | None = None
        self._pending: dict[str, DispatchPlan] = {}
        self._graph = self._build()

    @property
    def snapshot(self) -> NetworkSnapshot | None:
        return self._snapshot

    def load(self, snapshot: NetworkSnapshot) -> None:
        self._snapshot = snapshot

    def accept(self, incident_id: str) -> DispatchPlan:
        """Make an incident's reroute the incumbent plan for subsequent incidents."""
        if self._snapshot is None:
            raise RuntimeError("no network snapshot loaded")
        plan = self._pending.pop(incident_id, None)
        if plan is None:
            raise KeyError(incident_id)
        self._snapshot = replace(self._snapshot, baseline=plan)
        self._pending.clear()
        return plan

    async def handle(self, disruptions: Sequence[HubDisruption]) -> IncidentReport:
        if self._snapshot is None:
            raise RuntimeError("no network snapshot loaded")
        incident_id = f"INC-{datetime.now(UTC):%y%m%d}-{uuid.uuid4().hex[:6].upper()}"
        initial: TriageState = {
            "incident_id": incident_id,
            "disruptions": list(disruptions),
            "repair_attempts": 0,
            "customs_enforced": frozenset(),
            "comparison": None,
            "rerouted_plan": None,
            "verification": None,
            "trace": [],
        }
        await self._events(
            "incident.opened",
            {
                "incident_id": incident_id,
                "disruptions": [d.model_dump(mode="json") for d in disruptions],
            },
        )
        final: TriageState = await self._graph.ainvoke(initial)  # type: ignore[assignment]
        report = IncidentReport(
            incident_id=incident_id,
            created_at=datetime.now(UTC),
            disruptions=list(disruptions),
            severity=final["severity"],
            decision=final["decision"],
            comparison=final.get("comparison"),
            verification=final.get("verification"),
            brief=final["brief"],
            trace=final["trace"],
        )
        plan = final.get("rerouted_plan")
        if plan is not None and report.decision is Decision.REROUTE:
            self._pending[incident_id] = plan
        await self._events("incident.closed", report.model_dump(mode="json"))
        return report

    def _build(self) -> CompiledStateGraph[TriageState, None, TriageState, TriageState]:
        graph = StateGraph(TriageState)
        graph.add_node("assess", self._assess)
        graph.add_node("reroute", self._reroute)
        graph.add_node("hold", self._hold)
        graph.add_node("verify", self._verify)
        graph.add_node("repair", self._repair)
        graph.add_node("brief", self._brief)
        graph.add_edge(START, "assess")
        graph.add_conditional_edges(
            "assess", self._route_after_assess, {"reroute": "reroute", "hold": "hold"}
        )
        graph.add_edge("reroute", "verify")
        graph.add_conditional_edges(
            "verify", self._route_after_verify, {"repair": "repair", "brief": "brief"}
        )
        graph.add_edge("repair", "reroute")
        graph.add_edge("hold", "brief")
        graph.add_edge("brief", END)
        return graph.compile()

    def _require_snapshot(self) -> NetworkSnapshot:
        if self._snapshot is None:
            raise RuntimeError("no network snapshot loaded")
        return self._snapshot

    async def _trace(
        self, node: str, started: float, at: datetime, summary: str, payload: dict[str, Any]
    ) -> list[TraceEntry]:
        entry = TraceEntry(
            node=node,
            started_at=at,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
            summary=summary,
        )
        await self._events(f"triage.{node}", {**payload, "trace": entry.model_dump(mode="json")})
        return [entry]

    async def _assess(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        snap = self._require_snapshot()
        impact = await asyncio.to_thread(
            self._service.assess,
            snap.shipments,
            snap.fleet,
            snap.nominal,
            state["disruptions"],
            snap.baseline,
        )
        severity = score_severity(impact, snap.shipments, state["disruptions"])
        decision = (
            Decision.REROUTE if requires_reroute(severity, self._threshold) else Decision.HOLD
        )
        summary = (
            f"severity {severity.level.value} ({severity.score}); "
            f"{len(severity.affected_awbs)} affected; SLA risk {severity.sla_risk_ratio:.1%}"
        )
        trace = await self._trace(
            "assess",
            started,
            at,
            summary,
            {
                "incident_id": state["incident_id"],
                "severity": severity.model_dump(mode="json"),
                "decision": decision.value,
            },
        )
        return {"impact": impact, "severity": severity, "decision": decision, "trace": trace}

    @staticmethod
    def _route_after_assess(state: TriageState) -> str:
        return "reroute" if state["decision"] is Decision.REROUTE else "hold"

    async def _reroute(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        snap = self._require_snapshot()
        disrupted = snap.nominal.with_disruptions(state["disruptions"])
        enforced = state.get("customs_enforced", frozenset())
        options = replace(
            self._service.options,
            enforce_customs_windows=bool(enforced),
            customs_hubs=enforced,
        )
        comparison, plan = await asyncio.to_thread(
            self._service.reroute,
            snap.shipments,
            snap.fleet,
            state["impact"],
            disrupted,
            options,
        )
        summary = (
            f"{comparison.solver_status} in {comparison.solver_execution_ms:.0f} ms; "
            f"cost delta USD {comparison.cost_delta_usd:,.0f}; "
            f"{comparison.time_saved_minutes} min recovered"
        )
        trace = await self._trace(
            "reroute",
            started,
            at,
            summary,
            {
                "incident_id": state["incident_id"],
                "comparison": comparison.model_dump(mode="json"),
            },
        )
        return {"comparison": comparison, "rerouted_plan": plan, "trace": trace}

    async def _verify(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        snap = self._require_snapshot()
        comparison = state.get("comparison")
        if comparison is None:
            raise RuntimeError("verify reached without a solver result")
        disrupted = snap.nominal.with_disruptions(state["disruptions"])
        report = verify_plan(
            comparison.rerouted_path,
            snap.shipments,
            disrupted,
            state.get("customs_enforced", frozenset()),
        )
        decision = state["decision"]
        if not report.passed and (
            not report.customs_repair_hubs or state["repair_attempts"] >= MAX_REPAIR_ATTEMPTS
        ):
            decision = Decision.ESCALATE
        summary = (
            f"{'passed' if report.passed else 'failed'}: {len(report.violations)} finding(s) "
            f"across {report.checked_legs} legs"
        )
        trace = await self._trace(
            "verify",
            started,
            at,
            summary,
            {
                "incident_id": state["incident_id"],
                "verification": report.model_dump(mode="json"),
            },
        )
        return {"verification": report, "decision": decision, "trace": trace}

    @staticmethod
    def _route_after_verify(state: TriageState) -> str:
        report = state.get("verification")
        if (
            report is not None
            and not report.passed
            and report.customs_repair_hubs
            and state["repair_attempts"] < MAX_REPAIR_ATTEMPTS
        ):
            return "repair"
        return "brief"

    async def _repair(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        report = state.get("verification")
        hubs = frozenset(report.customs_repair_hubs if report else ())
        enforced = state.get("customs_enforced", frozenset()) | hubs
        trace = await self._trace(
            "repair",
            started,
            at,
            f"re-solving with brokerage hours enforced at {', '.join(sorted(enforced))}",
            {"incident_id": state["incident_id"], "customs_hubs": sorted(enforced)},
        )
        return {
            "customs_enforced": enforced,
            "repair_attempts": state["repair_attempts"] + 1,
            "trace": trace,
        }

    async def _hold(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        trace = await self._trace(
            "hold",
            started,
            at,
            "SLA exposure below threshold; incumbent plan retained",
            {"incident_id": state["incident_id"]},
        )
        return {"trace": trace}

    async def _brief(self, state: TriageState) -> dict[str, Any]:
        started, at = time.perf_counter(), datetime.now(UTC)
        facts = BriefFacts.build(
            state["incident_id"],
            state["disruptions"],
            state["severity"],
            state["decision"],
            state.get("comparison"),
            state.get("verification"),
        )
        brief = await self._writer.write(facts)
        trace = await self._trace(
            "brief",
            started,
            at,
            f"brief by {brief.generated_by}",
            {
                "incident_id": state["incident_id"],
                "brief": brief.model_dump(mode="json"),
            },
        )
        return {"brief": brief, "trace": trace}
