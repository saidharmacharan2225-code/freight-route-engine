from __future__ import annotations

import re
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from engine.agent.models import Decision, DispatchBrief, SeverityAssessment, VerificationReport
from engine.domain.models import HubDisruption, RouteComparison


class WaybillChange(BaseModel):
    model_config = ConfigDict(frozen=True)

    awb: str
    service_level: str
    original_path: str
    rerouted_path: str
    original_lateness_minutes: int
    rerouted_lateness_minutes: int


class BriefFacts(BaseModel):
    """Everything a brief may state. Writers narrate these facts; they compute nothing."""

    model_config = ConfigDict(frozen=True)

    incident_id: str
    disruptions: list[str]
    severity_level: str
    severity_score: float
    sla_risk_ratio_pct: float
    decision: str
    cost_delta_usd: float | None
    time_saved_minutes: int | None
    solver_execution_ms: float | None
    solver_status: str | None
    units: list[str]
    retimed_units: list[str]
    changed_waybills: list[WaybillChange]
    changed_waybill_count: int
    breached_after: int | None
    unroutable: dict[str, str]
    violations: list[str]

    @classmethod
    def build(
        cls,
        incident_id: str,
        disruptions: list[HubDisruption],
        severity: SeverityAssessment,
        decision: Decision,
        comparison: RouteComparison | None,
        verification: VerificationReport | None,
        max_listed: int = 6,
    ) -> BriefFacts:
        changed = [row for row in comparison.shipments if row.changed] if comparison else []
        changed.sort(
            key=lambda r: r.original_lateness_minutes - r.rerouted_lateness_minutes, reverse=True
        )
        return cls(
            incident_id=incident_id,
            disruptions=[
                f"{d.kind.value} at {d.hub} {d.starts_at:%d %b %H:%MZ}-{d.ends_at:%d %b %H:%MZ}"
                + (f" ({d.narrative})" if d.narrative else "")
                for d in disruptions
            ],
            severity_level=severity.level.value,
            severity_score=severity.score,
            sla_risk_ratio_pct=round(severity.sla_risk_ratio * 100, 1),
            decision=decision.value,
            cost_delta_usd=comparison.cost_delta_usd if comparison else None,
            time_saved_minutes=comparison.time_saved_minutes if comparison else None,
            solver_execution_ms=comparison.solver_execution_ms if comparison else None,
            solver_status=comparison.solver_status if comparison else None,
            units=[
                f"{r.unit_id} ({r.equipment}): {' > '.join(r.stops)}"
                for r in (comparison.rerouted_path.routes if comparison else [])
            ],
            retimed_units=_retimed(comparison) if comparison else [],
            changed_waybills=[
                WaybillChange(
                    awb=r.awb,
                    service_level=r.service_level.value,
                    original_path=" > ".join(r.original_path) or "unassigned",
                    rerouted_path=" > ".join(r.rerouted_path) or "unassigned",
                    original_lateness_minutes=r.original_lateness_minutes,
                    rerouted_lateness_minutes=r.rerouted_lateness_minutes,
                )
                for r in changed[:max_listed]
            ],
            changed_waybill_count=len(changed),
            breached_after=len(comparison.rerouted_path.breached_awbs) if comparison else None,
            unroutable=comparison.unroutable if comparison else {},
            violations=[
                f"{v.severity.value} {v.code} {v.hub or ''} {v.awb or v.unit_id or ''}".strip()
                for v in (verification.violations if verification else [])
            ],
        )


def _retimed(comparison: RouteComparison) -> list[str]:
    before = {r.unit_id: r.departs_at for r in comparison.original_route.routes}
    result = []
    for route in comparison.rerouted_path.routes:
        original = before.get(route.unit_id)
        if original and route.departs_at and original != route.departs_at:
            moved = f"{original:%d %b %H:%MZ} -> {route.departs_at:%d %b %H:%MZ}"
            result.append(f"{route.unit_id} departure {moved}")
    return result


class BriefWriter(Protocol):
    name: str

    async def write(self, facts: BriefFacts) -> DispatchBrief: ...


_NUMBER = re.compile(r"(?<![A-Za-z])-?\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    values = set()
    for token in _NUMBER.findall(text):
        cleaned = token.replace(",", "").lstrip("-")
        if cleaned.endswith(".0"):
            cleaned = cleaned[:-2]
        values.add(cleaned)
    return values


def ungrounded_numbers(text: str, facts: BriefFacts) -> set[str]:
    """Numeric tokens in ``text`` that never occur in the facts payload.

    Applied to model-written briefs: any figure the model introduced on its own is
    grounds for discarding the draft in favour of the rule-based brief.
    """
    allowed = _numbers(facts.model_dump_json())
    for value in list(allowed):
        if "." in value:
            allowed.add(value.split(".")[0])
    return {n for n in _numbers(text) if n not in allowed}
