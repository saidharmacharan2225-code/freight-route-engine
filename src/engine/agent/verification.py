"""Independent post-solve checks against hub operating hours, customs and capacity.

The solver encodes most of these as constraints already. Verification re-derives
them from the simulated plan so a modelling error, a stale static matrix or a
time-boxed search cannot reach dispatch unnoticed.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from engine.agent.models import ComplianceViolation, VerificationReport, ViolationSeverity
from engine.domain.models import PlanEvaluation, Shipment
from engine.domain.network import NetworkConditions


def _inside(blocks: Sequence[tuple[int, int]], minute: int) -> bool:
    return any(start <= minute < end for start, end in blocks)


def verify_plan(
    evaluation: PlanEvaluation,
    shipments: Sequence[Shipment],
    conditions: NetworkConditions,
    customs_enforced: frozenset[str] = frozenset(),
) -> VerificationReport:
    violations: list[ComplianceViolation] = []
    legs_checked = 0

    for route in evaluation.routes:
        if route.load_kg > route.capacity_kg:
            violations.append(
                ComplianceViolation(
                    code="CAPACITY_EXCEEDED",
                    severity=ViolationSeverity.BLOCKING,
                    hub=None,
                    unit_id=route.unit_id,
                    awb=None,
                    detail=f"payload {route.load_kg} kg exceeds {route.capacity_kg} kg",
                )
            )
        for leg in route.legs:
            legs_checked += 1
            if _inside(conditions.arrival_blocks(leg.destination, leg.mode), leg.arrives_minute):
                violations.append(
                    ComplianceViolation(
                        code="HUB_CLOSED_ON_ARRIVAL",
                        severity=ViolationSeverity.ADVISORY,
                        hub=leg.destination,
                        unit_id=route.unit_id,
                        awb=None,
                        detail=(
                            f"{leg.origin}-{leg.destination} arrives inside a curfew or "
                            "closure window; unit holds until reopening"
                        ),
                    )
                )

    assignments = Counter(awb for route in evaluation.routes for awb in route.awbs)
    for awb, count in assignments.items():
        if count > 1:
            violations.append(
                ComplianceViolation(
                    code="DUPLICATE_ASSIGNMENT",
                    severity=ViolationSeverity.BLOCKING,
                    hub=None,
                    unit_id=None,
                    awb=awb,
                    detail=f"waybill loaded on {count} units",
                )
            )

    known = {s.awb for s in shipments}
    reported = {o.awb for o in evaluation.shipments}
    for awb in sorted(known - reported):
        violations.append(
            ComplianceViolation(
                code="WAYBILL_UNACCOUNTED",
                severity=ViolationSeverity.BLOCKING,
                hub=None,
                unit_id=None,
                awb=awb,
                detail="waybill missing from plan evaluation",
            )
        )

    repair_hubs: set[str] = set()
    for outcome in evaluation.shipments:
        if outcome.customs_wait_minutes <= 0:
            continue
        breaching = outcome.lateness_minutes > 0
        repairable = breaching and outcome.destination not in customs_enforced
        if repairable:
            repair_hubs.add(outcome.destination)
        violations.append(
            ComplianceViolation(
                code="CUSTOMS_CLOSED",
                severity=ViolationSeverity.BLOCKING if repairable else ViolationSeverity.ADVISORY,
                hub=outcome.destination,
                unit_id=outcome.unit_id,
                awb=outcome.awb,
                detail=(
                    f"import clearance waits {outcome.customs_wait_minutes} min for brokerage "
                    f"hours{'; causes SLA breach' if breaching else ''}"
                ),
            )
        )

    return VerificationReport(
        passed=not any(v.severity is ViolationSeverity.BLOCKING for v in violations),
        violations=violations,
        checked_legs=legs_checked,
        checked_waybills=len(evaluation.shipments),
        customs_repair_hubs=sorted(repair_hubs),
    )
