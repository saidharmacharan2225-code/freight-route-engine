"""Deterministic execution of a dispatch plan against time-varying hub conditions.

The solver works on static matrices. Every figure reported to operators comes from
this simulator instead, which replays each route minute by minute: it holds aircraft
and trucks for curfews and closures, applies disruption dwell only while a
disruption is active, and waits for customs to open before clearance starts.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from engine.domain.models import (
    FleetUnit,
    LegSegment,
    PlanEvaluation,
    Shipment,
    ShipmentOutcome,
    VehicleRoute,
)
from engine.domain.network import NetworkConditions, next_open_minute
from engine.domain.penalties import SLA_TERMS
from engine.solver.instance import requires_carrier_clearance, unload_minutes
from engine.solver.plan import DispatchPlan


def simulate_plan(
    plan: DispatchPlan,
    shipments: Sequence[Shipment],
    fleet: Iterable[FleetUnit],
    conditions: NetworkConditions,
    gateway: str,
) -> PlanEvaluation:
    by_awb = {s.awb: s for s in shipments}
    units = {u.unit_id: u for u in fleet}
    clock = conditions.clock
    outcomes: dict[str, ShipmentOutcome] = {}
    vehicle_routes: list[VehicleRoute] = []
    operating_cost = 0.0

    for route in plan.routes:
        unit = units[route.unit_id]
        mode = unit.mode
        t = next_open_minute(conditions.arrival_blocks(gateway, mode), route.departs_minute)
        t += conditions.dwell_at(gateway, t, mode)
        departs = t
        legs: list[LegSegment] = []
        travelled = [gateway]
        for stop in route.stops:
            for position, lane in enumerate(stop.path.lanes):
                leg_start = t
                t += lane.block_minutes
                legs.append(
                    LegSegment(
                        origin=lane.origin,
                        destination=lane.destination,
                        mode=lane.mode,
                        departs_minute=leg_start,
                        arrives_minute=t,
                    )
                )
                t = next_open_minute(conditions.arrival_blocks(lane.destination, mode), t)
                t += conditions.dwell_at(lane.destination, t, mode)
                if position < len(stop.path.lanes) - 1:
                    t += conditions.hubs[lane.destination].min_connect_minutes
                travelled.append(lane.destination)
            for awb in stop.awbs:
                shipment = by_awb[awb]
                t += unload_minutes(shipment.chargeable_weight_kg)
                outcomes[awb] = _release(shipment, unit, t, list(travelled), conditions)
        route_cost = unit.fixed_cost_usd + unit.cost_per_block_minute_usd * (t - departs)
        operating_cost += route_cost
        load = sum(by_awb[a].chargeable_weight_kg for a in route.awbs)
        vehicle_routes.append(
            VehicleRoute(
                unit_id=unit.unit_id,
                equipment=unit.equipment,
                mode=unit.mode,
                stops=[gateway, *(s.hub for s in route.stops)],
                awbs=list(route.awbs),
                load_kg=load,
                capacity_kg=unit.capacity_kg,
                departs_at=clock.instant(departs),
                last_arrival_at=clock.instant(t),
                legs=legs,
                operating_cost_usd=round(route_cost, 2),
            )
        )

    for shipment in shipments:
        if shipment.awb not in outcomes:
            outcomes[shipment.awb] = ShipmentOutcome(
                awb=shipment.awb,
                service_level=shipment.service_level,
                destination=shipment.destination,
                unit_id=None,
                path=[],
                released_at=None,
                committed_by=shipment.committed_by,
                lateness_minutes=SLA_TERMS[shipment.service_level].max_lateness_minutes,
                penalty_usd=0.0,
                served=False,
            )

    ordered = [outcomes[s.awb] for s in shipments]
    penalty = sum(o.penalty_usd for o in ordered)
    unserved = sum(
        SLA_TERMS[by_awb[o.awb].service_level].unserved_cost(
            by_awb[o.awb].freight_charge_usd, by_awb[o.awb].chargeable_weight_kg
        )
        for o in ordered
        if not o.served
    )
    return PlanEvaluation(
        routes=vehicle_routes,
        shipments=ordered,
        operating_cost_usd=round(operating_cost, 2),
        sla_penalty_usd=round(penalty, 2),
        unserved_cost_usd=round(unserved, 2),
        total_lateness_minutes=sum(o.lateness_minutes for o in ordered),
        breached_awbs=[o.awb for o in ordered if o.lateness_minutes > 0],
    )


def _release(
    shipment: Shipment,
    unit: FleetUnit,
    unloaded_at: int,
    path: list[str],
    conditions: NetworkConditions,
) -> ShipmentOutcome:
    clock = conditions.clock
    released = unloaded_at
    customs_wait = 0
    if requires_carrier_clearance(shipment, conditions):
        hub = conditions.hubs[shipment.destination]
        start = next_open_minute(conditions.customs_blocks(hub.iata), unloaded_at)
        customs_wait = start - unloaded_at
        released = (
            start + hub.nominal_clearance_minutes + conditions.clearance_delay_at(hub.iata, start)
        )
    terms = SLA_TERMS[shipment.service_level]
    lateness = max(0, released - clock.minute(shipment.committed_by))
    failed = lateness > terms.max_lateness_minutes
    penalty = 0.0 if failed else terms.penalty(lateness, shipment.freight_charge_usd)
    return ShipmentOutcome(
        awb=shipment.awb,
        service_level=shipment.service_level,
        destination=shipment.destination,
        unit_id=unit.unit_id,
        path=path,
        released_at=clock.instant(released),
        committed_by=shipment.committed_by,
        lateness_minutes=min(lateness, terms.max_lateness_minutes) if failed else lateness,
        penalty_usd=round(penalty, 2),
        served=not failed,
        customs_wait_minutes=customs_wait,
    )
