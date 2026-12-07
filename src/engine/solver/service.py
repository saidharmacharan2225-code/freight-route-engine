from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from engine.domain.models import (
    FleetUnit,
    HubDisruption,
    PlanEvaluation,
    RouteComparison,
    Shipment,
    ShipmentReroute,
)
from engine.domain.network import LaneGraph, NetworkConditions
from engine.solver.cvrptw import CvrptwSolver, SolverOptions
from engine.solver.plan import DispatchPlan
from engine.solver.simulation import simulate_plan


@dataclass(frozen=True, slots=True)
class ImpactAssessment:
    """Effect of disruptions on the current plan, before any re-optimisation."""

    baseline_plan: DispatchPlan
    nominal: PlanEvaluation
    disrupted: PlanEvaluation
    affected_awbs: tuple[str, ...]


class ReroutingService:
    """Plans the nominal network, replays it under disruption, and re-optimises.

    The comparison is always simulator-on-simulator: the original dispatch is
    replayed against the disrupted network exactly as flight-planned, and the
    re-optimised dispatch is replayed against the same conditions, so cost and
    lateness deltas are like-for-like.
    """

    def __init__(self, graph: LaneGraph, gateway: str, options: SolverOptions) -> None:
        self._solver = CvrptwSolver(graph, gateway)
        self._gateway = gateway
        self._options = options

    @property
    def options(self) -> SolverOptions:
        return self._options

    def plan(
        self,
        shipments: Sequence[Shipment],
        fleet: Sequence[FleetUnit],
        conditions: NetworkConditions,
        options: SolverOptions | None = None,
        incumbent: DispatchPlan | None = None,
    ) -> DispatchPlan:
        plan, _ = self._solver.solve(
            shipments, fleet, conditions, options or self._options, incumbent
        )
        return plan

    def evaluate(
        self,
        plan: DispatchPlan,
        shipments: Sequence[Shipment],
        fleet: Sequence[FleetUnit],
        conditions: NetworkConditions,
    ) -> PlanEvaluation:
        return simulate_plan(plan, shipments, fleet, conditions, self._gateway)

    def assess(
        self,
        shipments: Sequence[Shipment],
        fleet: Sequence[FleetUnit],
        nominal: NetworkConditions,
        disruptions: Sequence[HubDisruption],
        baseline: DispatchPlan | None = None,
    ) -> ImpactAssessment:
        plan = baseline or self.plan(shipments, fleet, nominal)
        disrupted_conditions = nominal.with_disruptions(disruptions)
        nominal_eval = self.evaluate(plan, shipments, fleet, nominal)
        disrupted_eval = self.evaluate(plan, shipments, fleet, disrupted_conditions)
        before = {o.awb: o for o in nominal_eval.shipments}
        affected = tuple(
            o.awb
            for o in disrupted_eval.shipments
            if o.released_at != before[o.awb].released_at or o.served != before[o.awb].served
        )
        return ImpactAssessment(plan, nominal_eval, disrupted_eval, affected)

    def reroute(
        self,
        shipments: Sequence[Shipment],
        fleet: Sequence[FleetUnit],
        assessment: ImpactAssessment,
        disrupted: NetworkConditions,
        options: SolverOptions | None = None,
    ) -> tuple[RouteComparison, DispatchPlan]:
        """Re-optimise under ``disrupted`` and return the comparison with the plan to
        dispatch (the incumbent when re-optimisation does not beat it)."""
        plan = self.plan(shipments, fleet, disrupted, options, assessment.baseline_plan)
        rerouted = self.evaluate(plan, shipments, fleet, disrupted)
        original = assessment.disrupted
        status = plan.status
        if rerouted.total_cost_usd > original.total_cost_usd:
            # Local search is time-boxed; never recommend a plan worse than holding.
            rerouted = original
            status = "BASELINE_RETAINED"
            comparison = build_comparison(original, rerouted, plan, status)
            return comparison, assessment.baseline_plan
        return build_comparison(original, rerouted, plan, status), plan


def build_comparison(
    original: PlanEvaluation, rerouted: PlanEvaluation, plan: DispatchPlan, status: str
) -> RouteComparison:
    rerouted_by_awb = {o.awb: o for o in rerouted.shipments}
    rows: list[ShipmentReroute] = []
    for before in original.shipments:
        after = rerouted_by_awb[before.awb]
        rows.append(
            ShipmentReroute(
                awb=before.awb,
                service_level=before.service_level,
                original_path=before.path,
                rerouted_path=after.path,
                original_lateness_minutes=before.lateness_minutes,
                rerouted_lateness_minutes=after.lateness_minutes,
                original_penalty_usd=before.penalty_usd,
                rerouted_penalty_usd=after.penalty_usd,
                changed=before.path != after.path or before.unit_id != after.unit_id,
            )
        )
    return RouteComparison(
        original_route=original,
        rerouted_path=rerouted,
        cost_delta_usd=round(rerouted.total_cost_usd - original.total_cost_usd, 2),
        time_saved_minutes=original.total_lateness_minutes - rerouted.total_lateness_minutes,
        solver_execution_ms=plan.solver_execution_ms,
        solver_status=status,
        objective_value=plan.objective_value,
        shipments=rows,
        unroutable={awb: reason.value for awb, reason in plan.unroutable.items()},
    )
