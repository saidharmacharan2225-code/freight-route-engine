from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from engine.domain.models import (
    DisruptionKind,
    HubDisruption,
    Incoterm,
    ServiceLevel,
    TransportMode,
)
from engine.domain.network import NetworkConditions
from engine.domain.reference import DEFAULT_FLEET
from engine.ingestion.manifest import build_manifest
from engine.solver.cvrptw import CvrptwSolver, InfeasiblePlanError
from engine.solver.instance import UnroutableReason
from engine.solver.service import ReroutingService
from engine.solver.simulation import simulate_plan
from tests.conftest import EPOCH, FAST, ShipmentFactory, freighter, truck

STRICT = replace(FAST, allow_drop=False)


def test_serves_multi_stop_rotation(
    solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
) -> None:
    shipments = [make_shipment(d, due_in_hours=36) for d in ("DXB", "BOM", "BLR")]
    plan, _ = solver.solve(shipments, [freighter()], nominal, FAST)

    assert plan.dropped == ()
    assert plan.unroutable == {}
    assert len(plan.routes) == 1
    assert sorted(plan.routes[0].awbs) == sorted(s.awb for s in shipments)
    evaluation = simulate_plan(plan, shipments, [freighter()], nominal, "LEJ")
    assert evaluation.breached_awbs == []
    assert evaluation.routes[0].stops[0] == "LEJ"


def test_empty_manifest(solver: CvrptwSolver, nominal: NetworkConditions) -> None:
    plan, _ = solver.solve([], [freighter()], nominal, FAST)
    assert plan.status == "NO_ROUTABLE_SHIPMENTS"
    assert plan.routes == ()


class TestCapacity:
    def test_overflow_drops_lowest_value_waybill(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        express = make_shipment("DXB", weight_kg=1_500, level=ServiceLevel.PRIORITY_EXPRESS)
        deferred = make_shipment("DXB", weight_kg=1_500, level=ServiceLevel.DEFERRED)
        plan, _ = solver.solve([deferred, express], [freighter(capacity_kg=2_000)], nominal, FAST)

        assert plan.dropped == (deferred.awb,)
        assert plan.routes[0].awbs == (express.awb,)

    def test_load_never_exceeds_capacity(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        shipments = [make_shipment(d, weight_kg=900) for d in ("DXB", "BOM", "DEL", "BLR")]
        fleet = [freighter("D-ALEF", 2_000), freighter("D-ALEG", 1_000)]
        plan, _ = solver.solve(shipments, fleet, nominal, FAST)
        evaluation = simulate_plan(plan, shipments, fleet, nominal, "LEJ")

        assert len(plan.dropped) == 1
        for route in evaluation.routes:
            assert route.load_kg <= route.capacity_kg

    def test_overflow_is_infeasible_when_drops_forbidden(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        shipments = [make_shipment("DXB", weight_kg=1_500) for _ in range(2)]
        with pytest.raises(InfeasiblePlanError):
            solver.solve(shipments, [freighter(capacity_kg=2_000)], nominal, STRICT)

    def test_waybill_heavier_than_any_unit_is_unroutable(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        heavy = make_shipment("BOM", weight_kg=70_000)
        light = make_shipment("BOM")
        plan, _ = solver.solve([heavy, light], [freighter()], nominal, FAST)

        assert plan.unroutable == {heavy.awb: UnroutableReason.CAPACITY}
        assert plan.routes[0].awbs == (light.awb,)

    def test_unroutable_raises_in_strict_mode(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        heavy = make_shipment("BOM", weight_kg=70_000)
        with pytest.raises(InfeasiblePlanError) as excinfo:
            solver.solve([heavy], [freighter()], nominal, STRICT)
        assert excinfo.value.unroutable == {heavy.awb: UnroutableReason.CAPACITY}


class TestTimeWindows:
    def test_deadline_beyond_max_lateness_is_infeasible(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        stale = make_shipment("SIN", due_in_hours=-20, level=ServiceLevel.PRIORITY_EXPRESS)
        plan, _ = solver.solve([stale], [freighter()], nominal, FAST)
        assert plan.unroutable == {stale.awb: UnroutableReason.TIME_WINDOW}

    def test_late_but_within_tolerance_is_routed_with_penalty(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        tight = make_shipment("DXB", due_in_hours=4, level=ServiceLevel.PRIORITY_EXPRESS)
        plan, _ = solver.solve([tight], [freighter()], nominal, FAST)
        evaluation = simulate_plan(plan, [tight], [freighter()], nominal, "LEJ")

        assert plan.unroutable == {}
        outcome = evaluation.shipments[0]
        assert outcome.served
        assert outcome.lateness_minutes > 0
        assert outcome.penalty_usd > 0

    def test_infeasible_windows_raise_in_strict_mode(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        stale = make_shipment("HKG", due_in_hours=-40, level=ServiceLevel.PRIORITY_EXPRESS)
        with pytest.raises(InfeasiblePlanError):
            solver.solve([stale], [freighter()], nominal, STRICT)

    def test_no_road_lane_to_gulf(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        shipment = make_shipment("DXB")
        plan, _ = solver.solve([shipment], [truck()], nominal, FAST)
        assert plan.unroutable == {shipment.awb: UnroutableReason.NO_LANE}

    def test_freighter_arrival_respects_fra_curfew(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        late_tail = freighter().model_copy(update={"available_from_minute": 375})
        shipment = make_shipment("FRA", due_in_hours=20)
        plan, _ = solver.solve([shipment], [late_tail], nominal, FAST)

        arrival = plan.routes[0].stops[0].planned_arrival_minute
        assert not any(
            s <= arrival < e for s, e in nominal.arrival_blocks("FRA", TransportMode.AIR)
        )
        # Curfew ends 05:00 CET (04:00Z), 720 minutes after the 16:00Z epoch.
        assert arrival >= 720

    def test_customs_windows_enforced_on_request(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        shipment = make_shipment("BLR", due_in_hours=40, incoterm=Incoterm.DDP)
        options = replace(FAST, enforce_customs_windows=True, customs_hubs=frozenset({"BLR"}))
        plan, _ = solver.solve([shipment], [freighter()], nominal, options)
        evaluation = simulate_plan(plan, [shipment], [freighter()], nominal, "LEJ")
        assert evaluation.shipments[0].customs_wait_minutes == 0


class TestDisruptionResponse:
    def test_gateway_fog_moves_european_freight_to_trucks(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        urgent = make_shipment(
            "FRA", due_in_hours=5, level=ServiceLevel.PRIORITY_EXPRESS, charge_usd=150_000
        )
        fleet = [freighter(), truck()]
        fog = HubDisruption(
            disruption_id="WX-LEJ",
            hub="LEJ",
            kind=DisruptionKind.FOG,
            starts_at=EPOCH,
            ends_at=EPOCH + timedelta(hours=5),
            closes_hub=True,
        )
        before, _ = solver.solve([urgent], fleet, nominal, FAST)
        after, _ = solver.solve([urgent], fleet, nominal.with_disruptions([fog]), FAST)

        assert before.routes[0].unit_id == "D-ALEF"
        assert after.routes[0].unit_id == "RFS-LEJ-0412"

    def test_closed_hub_is_not_used_for_transfers(
        self, solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
    ) -> None:
        shipment = make_shipment("SIN", due_in_hours=40)
        closure = HubDisruption(
            disruption_id="X",
            hub="DXB",
            kind=DisruptionKind.GROUND_STOP,
            starts_at=EPOCH,
            ends_at=EPOCH + timedelta(hours=12),
            closes_hub=True,
        )
        plan, _ = solver.solve([shipment], [freighter()], nominal.with_disruptions([closure]), FAST)
        assert "DXB" not in plan.routes[0].stops[0].path.hubs

    def test_reroute_never_worse_than_holding(
        self, service: ReroutingService, nominal: NetworkConditions
    ) -> None:
        shipments = build_manifest(EPOCH, count=25, seed=11)
        closure = HubDisruption(
            disruption_id="X",
            hub="DXB",
            kind=DisruptionKind.GROUND_STOP,
            starts_at=EPOCH,
            ends_at=EPOCH + timedelta(hours=14),
            closes_hub=True,
        )
        impact = service.assess(shipments, DEFAULT_FLEET, nominal, [closure])
        comparison, plan = service.reroute(
            shipments, DEFAULT_FLEET, impact, nominal.with_disruptions([closure])
        )

        assert comparison.cost_delta_usd <= 0
        assert comparison.solver_execution_ms > 0
        assert comparison.original_route.total_cost_usd == impact.disrupted.total_cost_usd
        assert {row.awb for row in comparison.shipments} == {s.awb for s in shipments}
        assert plan.routes
