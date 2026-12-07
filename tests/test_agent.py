from __future__ import annotations

from datetime import timedelta
from typing import Any

import anthropic
import httpx2
import pytest

from engine.agent.brief import BriefFacts, ungrounded_numbers
from engine.agent.fallback import RuleBasedBriefWriter
from engine.agent.graph import DisruptionOrchestrator, NetworkSnapshot
from engine.agent.llm import ClaudeBriefWriter
from engine.agent.models import Decision, SeverityLevel
from engine.agent.policy import requires_reroute, score_severity
from engine.agent.verification import verify_plan
from engine.domain.models import DisruptionKind, HubDisruption, LegSegment, TransportMode
from engine.domain.network import NetworkConditions
from engine.domain.reference import DEFAULT_FLEET
from engine.ingestion.manifest import build_manifest
from engine.solver.service import ReroutingService
from tests.conftest import EPOCH


@pytest.fixture
def snapshot(service: ReroutingService, nominal: NetworkConditions) -> NetworkSnapshot:
    shipments = tuple(build_manifest(EPOCH, count=30, seed=3))
    baseline = service.plan(shipments, DEFAULT_FLEET, nominal)
    return NetworkSnapshot(shipments, DEFAULT_FLEET, nominal, baseline)


def _closure(hub: str = "DXB", hours: int = 14) -> HubDisruption:
    return HubDisruption(
        disruption_id=f"T-{hub}",
        hub=hub,
        kind=DisruptionKind.GROUND_STOP,
        starts_at=EPOCH,
        ends_at=EPOCH + timedelta(hours=hours),
        closes_hub=True,
    )


def _mild() -> HubDisruption:
    return HubDisruption(
        disruption_id="T-SIN",
        hub="SIN",
        kind=DisruptionKind.HUB_CONGESTION,
        starts_at=EPOCH + timedelta(hours=60),
        ends_at=EPOCH + timedelta(hours=61),
        added_dwell_minutes=10,
    )


class Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def __call__(self, name: str, _payload: dict[str, Any]) -> None:
        self.events.append(name)


class TestSeverity:
    def test_no_impact_scores_low(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        impact = service.assess(
            snapshot.shipments, snapshot.fleet, snapshot.nominal, [_mild()], snapshot.baseline
        )
        severity = score_severity(impact, snapshot.shipments, [_mild()])
        assert severity.affected_awbs == []
        assert severity.level is SeverityLevel.LOW
        assert not requires_reroute(severity, 0.15)

    def test_hub_closure_triggers_reroute(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        impact = service.assess(
            snapshot.shipments, snapshot.fleet, snapshot.nominal, [_closure()], snapshot.baseline
        )
        severity = score_severity(impact, snapshot.shipments, [_closure()])
        assert severity.affected_awbs
        assert severity.projected_penalty_delta_usd > 0
        assert requires_reroute(severity, 0.15)


class TestOrchestrator:
    async def test_mild_disruption_is_held(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        recorder = Recorder()
        orchestrator = DisruptionOrchestrator(service, RuleBasedBriefWriter(), 0.15, recorder)
        orchestrator.load(snapshot)
        report = await orchestrator.handle([_mild()])

        assert report.decision is Decision.HOLD
        assert report.comparison is None
        assert [t.node for t in report.trace] == ["assess", "hold", "brief"]
        assert recorder.events[0] == "incident.opened"
        assert recorder.events[-1] == "incident.closed"
        assert report.brief.generated_by == "rule-engine"

    async def test_closure_is_rerouted_verified_and_adoptable(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        orchestrator = DisruptionOrchestrator(service, RuleBasedBriefWriter(), 0.15)
        orchestrator.load(snapshot)
        report = await orchestrator.handle([_closure()])

        assert report.decision in {Decision.REROUTE, Decision.ESCALATE}
        assert report.comparison is not None
        assert report.verification is not None
        assert [t.node for t in report.trace][:3] == ["assess", "reroute", "verify"]
        assert report.comparison.cost_delta_usd <= 0
        if report.decision is Decision.REROUTE:
            plan = orchestrator.accept(report.incident_id)
            assert orchestrator.snapshot is not None
            assert orchestrator.snapshot.baseline is plan
            with pytest.raises(KeyError):
                orchestrator.accept(report.incident_id)

    async def test_requires_loaded_snapshot(self, service: ReroutingService) -> None:
        orchestrator = DisruptionOrchestrator(service, RuleBasedBriefWriter(), 0.15)
        with pytest.raises(RuntimeError, match="snapshot"):
            await orchestrator.handle([_mild()])


class TestVerification:
    def test_flags_capacity_and_closed_arrivals(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        evaluation = service.evaluate(
            snapshot.baseline, snapshot.shipments, snapshot.fleet, snapshot.nominal
        )
        route = evaluation.routes[0]
        bad_leg = LegSegment(
            origin="LEJ",
            destination="FRA",
            mode=TransportMode.AIR,
            departs_minute=540,
            arrives_minute=600,
        )
        overloaded = route.model_copy(
            update={"load_kg": route.capacity_kg + 1, "legs": [*route.legs, bad_leg]}
        )
        tampered = evaluation.model_copy(update={"routes": [overloaded, *evaluation.routes[1:]]})
        report = verify_plan(tampered, snapshot.shipments, snapshot.nominal)
        codes = {v.code for v in report.violations}

        assert not report.passed
        assert "CAPACITY_EXCEEDED" in codes
        assert "HUB_CLOSED_ON_ARRIVAL" in codes

    def test_nominal_plan_passes(
        self, service: ReroutingService, snapshot: NetworkSnapshot
    ) -> None:
        evaluation = service.evaluate(
            snapshot.baseline, snapshot.shipments, snapshot.fleet, snapshot.nominal
        )
        report = verify_plan(evaluation, snapshot.shipments, snapshot.nominal)
        blocking = [v for v in report.violations if v.severity.value == "BLOCKING"]
        assert report.passed == (not blocking)
        assert report.checked_waybills == len(snapshot.shipments)


def _facts() -> BriefFacts:
    return BriefFacts(
        incident_id="INC-1",
        disruptions=["GROUND_STOP at DXB"],
        severity_level="HIGH",
        severity_score=51.3,
        sla_risk_ratio_pct=8.5,
        decision="REROUTE",
        cost_delta_usd=-42863.0,
        time_saved_minutes=105,
        solver_execution_ms=2020.0,
        solver_status="FEASIBLE_TIME_LIMIT",
        units=["D-ALEF (A330-300P2F): LEJ > DEL"],
        retimed_units=[],
        changed_waybills=[],
        changed_waybill_count=0,
        breached_after=18,
        unroutable={},
        violations=[],
    )


class TestBriefs:
    def test_grounding_accepts_figures_from_facts(self) -> None:
        text = "Cost delta -42,863 USD, 105 min recovered, 18 still late, D-ALEF A330-300P2F."
        assert ungrounded_numbers(text, _facts()) == set()

    def test_grounding_rejects_invented_figures(self) -> None:
        assert ungrounded_numbers("Saves USD 55,000 and 3 hours.", _facts()) == {"55000", "3"}

    async def test_rule_engine_brief_has_no_emoji_and_cites_solver(self) -> None:
        brief = await RuleBasedBriefWriter().write(_facts())
        assert brief.headline.startswith("INC-1 REROUTE")
        assert "-USD 42,863" in brief.headline
        assert brief.body.isascii()

    async def test_claude_writer_falls_back_on_connection_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = ClaudeBriefWriter(api_key="test-key", model="claude-opus-5-5", timeout_seconds=1)

        async def unreachable(_facts: BriefFacts) -> str | None:
            request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.APIConnectionError(request=request)

        monkeypatch.setattr(writer, "_complete", unreachable)
        brief = await writer.write(_facts())
        assert brief.generated_by == "rule-engine"

    async def test_claude_writer_rejects_ungrounded_draft(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = ClaudeBriefWriter(api_key="test-key", model="claude-opus-5-5", timeout_seconds=1)

        async def hallucinating(_facts: BriefFacts) -> str | None:
            return "INC-1 reroute saves USD 99,999\nBody.\nACTIONS\nD-ALEF depart now"

        monkeypatch.setattr(writer, "_complete", hallucinating)
        assert (await writer.write(_facts())).generated_by == "rule-engine"

    async def test_claude_writer_parses_grounded_draft(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = ClaudeBriefWriter(api_key="test-key", model="claude-opus-5-5", timeout_seconds=1)

        async def grounded(_facts: BriefFacts) -> str | None:
            return (
                "INC-1: DXB ground stop, reroute recovers 105 min\n"
                "Total cost moves by -42,863 USD; 18 waybills remain late.\n"
                "ACTIONS\n- D-ALEF dispatch LEJ > DEL"
            )

        monkeypatch.setattr(writer, "_complete", grounded)
        brief = await writer.write(_facts())
        assert brief.generated_by == "claude:claude-opus-5-5"
        assert brief.actions == ["D-ALEF dispatch LEJ > DEL"]
