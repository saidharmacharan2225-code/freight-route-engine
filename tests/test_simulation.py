from __future__ import annotations

from datetime import timedelta

from engine.domain.models import DisruptionKind, HubDisruption, Incoterm, ServiceLevel
from engine.domain.network import NetworkConditions
from engine.solver.cvrptw import CvrptwSolver
from engine.solver.plan import DispatchPlan
from engine.solver.simulation import simulate_plan
from tests.conftest import EPOCH, FAST, ShipmentFactory, freighter


def test_destination_closure_holds_release(
    solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
) -> None:
    shipment = make_shipment("DXB", due_in_hours=10)
    plan, _ = solver.solve([shipment], [freighter()], nominal, FAST)
    closure = HubDisruption(
        disruption_id="X",
        hub="DXB",
        kind=DisruptionKind.GROUND_STOP,
        starts_at=EPOCH,
        ends_at=EPOCH + timedelta(hours=14),
        closes_hub=True,
    )
    before = simulate_plan(plan, [shipment], [freighter()], nominal, "LEJ")
    after = simulate_plan(
        plan, [shipment], [freighter()], nominal.with_disruptions([closure]), "LEJ"
    )

    released = after.shipments[0].released_at
    assert released is not None
    assert released >= EPOCH + timedelta(hours=14)
    assert after.total_lateness_minutes > before.total_lateness_minutes
    assert after.operating_cost_usd > before.operating_cost_usd


def test_customs_hours_delay_carrier_cleared_freight(
    solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
) -> None:
    # Arrival ~05:00Z is 10:30 IST, inside BLR brokerage hours; a later unit lands at night.
    cleared = make_shipment("BLR", due_in_hours=60, incoterm=Incoterm.DAP)
    late_unit = freighter().model_copy(update={"available_from_minute": 900})
    plan, _ = solver.solve([cleared], [late_unit], nominal, FAST)
    outcome = simulate_plan(plan, [cleared], [late_unit], nominal, "LEJ").shipments[0]
    hub = nominal.hubs["BLR"]

    assert outcome.released_at is not None
    assert outcome.customs_wait_minutes > 0
    route = plan.routes[0]
    unloaded = nominal.clock.instant(route.stops[0].planned_arrival_minute)
    assert outcome.released_at >= unloaded + timedelta(minutes=hub.nominal_clearance_minutes)


def test_waybill_beyond_max_lateness_is_failed_and_rebooked(
    solver: CvrptwSolver, nominal: NetworkConditions, make_shipment: ShipmentFactory
) -> None:
    shipment = make_shipment("HKG", due_in_hours=14, level=ServiceLevel.PRIORITY_EXPRESS)
    plan, _ = solver.solve([shipment], [freighter()], nominal, FAST)
    closure = HubDisruption(
        disruption_id="X",
        hub="HKG",
        kind=DisruptionKind.GROUND_STOP,
        starts_at=EPOCH,
        ends_at=EPOCH + timedelta(hours=48),
        closes_hub=True,
    )
    evaluation = simulate_plan(
        plan, [shipment], [freighter()], nominal.with_disruptions([closure]), "LEJ"
    )
    outcome = evaluation.shipments[0]
    assert not outcome.served
    assert outcome.penalty_usd == 0.0
    assert evaluation.unserved_cost_usd > 0


def test_unassigned_waybill_reported_unserved(
    nominal: NetworkConditions, make_shipment: ShipmentFactory
) -> None:
    shipment = make_shipment("BOM")
    evaluation = simulate_plan(
        DispatchPlan(routes=(), dropped=(shipment.awb,)), [shipment], [freighter()], nominal, "LEJ"
    )
    assert evaluation.routes == []
    assert evaluation.shipments[0].served is False
    assert evaluation.total_cost_usd == evaluation.unserved_cost_usd
