"""Deterministic severity scoring and the reroute trigger.

Every number here is computed from simulator output; nothing is estimated by a
language model.
"""

from __future__ import annotations

from collections.abc import Sequence

from engine.agent.models import SeverityAssessment, SeverityLevel
from engine.domain.models import DisruptionKind, HubDisruption, ServiceLevel, Shipment
from engine.solver.service import ImpactAssessment

_KIND_WEIGHT = {
    DisruptionKind.GROUND_STOP: 25.0,
    DisruptionKind.FOG: 18.0,
    DisruptionKind.HUB_CONGESTION: 12.0,
    DisruptionKind.CUSTOMS_HOLD: 12.0,
}
_EXPRESS = {ServiceLevel.PRIORITY_EXPRESS, ServiceLevel.TIME_DEFINITE}


def score_severity(
    impact: ImpactAssessment,
    shipments: Sequence[Shipment],
    disruptions: Sequence[HubDisruption],
) -> SeverityAssessment:
    """Score 0-100 from three bounded components.

    * disruption class (max 25): ground stops outrank visibility and congestion events;
    * share of express revenue whose SLA newly breaches (max 45, linear in the ratio);
    * incremental penalty exposure (max 30, saturating at USD 60k).
    """
    by_awb = {s.awb: s for s in shipments}
    before = {o.awb: o for o in impact.nominal.shipments}
    after = {o.awb: o for o in impact.disrupted.shipments}

    express_total = sum(s.freight_charge_usd for s in shipments if s.service_level in _EXPRESS)
    newly_breached = [
        awb
        for awb in impact.affected_awbs
        if after[awb].lateness_minutes > before[awb].lateness_minutes or not after[awb].served
    ]
    express_at_risk = sum(
        by_awb[awb].freight_charge_usd
        for awb in newly_breached
        if by_awb[awb].service_level in _EXPRESS
    )
    ratio = express_at_risk / express_total if express_total else 0.0
    penalty_delta = (
        impact.disrupted.sla_penalty_usd
        + impact.disrupted.unserved_cost_usd
        - impact.nominal.sla_penalty_usd
        - impact.nominal.unserved_cost_usd
    )
    lateness_delta = impact.disrupted.total_lateness_minutes - impact.nominal.total_lateness_minutes
    newly_unserved = [
        awb for awb in impact.affected_awbs if not after[awb].served and before[awb].served
    ]

    kind_component = max((_KIND_WEIGHT[d.kind] for d in disruptions), default=0.0)
    ratio_component = 45.0 * min(1.0, ratio)
    penalty_component = 30.0 * min(1.0, max(0.0, penalty_delta) / 60_000.0)
    score = round(kind_component + ratio_component + penalty_component, 1)

    if score >= 70:
        level = SeverityLevel.CRITICAL
    elif score >= 45:
        level = SeverityLevel.HIGH
    elif score >= 25:
        level = SeverityLevel.MODERATE
    else:
        level = SeverityLevel.LOW

    rationale = [
        f"disruption class contributes {kind_component:.1f}",
        f"{len(newly_breached)} waybill(s) newly late; express revenue at risk "
        f"USD {express_at_risk:,.0f} of {express_total:,.0f} ({ratio:.1%})",
        f"projected penalty exposure change USD {penalty_delta:,.0f}",
    ]
    if newly_unserved:
        rationale.append(f"{len(newly_unserved)} waybill(s) exceed maximum lateness and fail")

    return SeverityAssessment(
        score=min(100.0, score),
        level=level,
        affected_awbs=list(impact.affected_awbs),
        express_revenue_at_risk_usd=round(express_at_risk, 2),
        express_revenue_total_usd=round(express_total, 2),
        sla_risk_ratio=round(min(1.0, ratio), 4),
        projected_penalty_delta_usd=round(penalty_delta, 2),
        projected_lateness_delta_minutes=lateness_delta,
        newly_unserved_awbs=newly_unserved,
        rationale=rationale,
    )


def requires_reroute(severity: SeverityAssessment, threshold: float) -> bool:
    """Re-solve when express revenue at risk crosses the SLA threshold, when any
    waybill would fail outright, or when penalty exposure alone makes the incident
    HIGH or CRITICAL. Below that, the incumbent plan is held and monitored."""
    return (
        severity.sla_risk_ratio >= threshold
        or bool(severity.newly_unserved_awbs)
        or severity.level in {SeverityLevel.HIGH, SeverityLevel.CRITICAL}
    )
