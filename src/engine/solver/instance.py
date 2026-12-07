from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from engine.domain.models import FleetUnit, Shipment, TransportMode
from engine.domain.network import LaneGraph, NetworkConditions, Path, next_open_minute
from engine.domain.penalties import SLA_TERMS


class UnroutableReason(StrEnum):
    UNKNOWN_HUB = "UNKNOWN_HUB"
    ORIGIN_NOT_GATEWAY = "ORIGIN_NOT_GATEWAY"
    NO_LANE = "NO_LANE"
    CAPACITY = "CAPACITY"
    TIME_WINDOW = "TIME_WINDOW"


def unload_minutes(chargeable_kg: int) -> int:
    """ULD breakdown time: a fixed positioning cost plus five minutes per two tonnes."""
    return 15 + (chargeable_kg // 2000) * 5


def requires_carrier_clearance(shipment: Shipment, conditions: NetworkConditions) -> bool:
    origin = conditions.hubs.get(shipment.origin)
    destination = conditions.hubs.get(shipment.destination)
    if origin is None or destination is None:
        return False
    return shipment.incoterm.carrier_clears_import and origin.country != destination.country


@dataclass(slots=True)
class TravelTable:
    """Hub-to-hub transit minutes per transport mode under a fixed set of conditions.

    Transit from ``a`` to ``b`` is the shortest-path block time, transfer dwell at
    intermediates, disruption dwell on arrival at ``b`` and, when departing the
    gateway, gateway departure delay.
    """

    graph: LaneGraph
    conditions: NetworkConditions
    gateway: str
    _cache: dict[tuple[TransportMode, str, str], Path | None] = field(default_factory=dict)

    def path(self, mode: TransportMode, origin: str, destination: str) -> Path | None:
        key = (mode, origin, destination)
        if key not in self._cache:
            self._cache[key] = self.graph.shortest_path(origin, destination, mode, self.conditions)
        return self._cache[key]

    def minutes(self, mode: TransportMode, origin: str, destination: str) -> int | None:
        if origin == destination:
            return 0
        path = self.path(mode, origin, destination)
        if path is None:
            return None
        total = path.minutes + self.conditions.static_dwell(destination, mode)
        if origin == self.gateway:
            total += self.conditions.static_dwell(origin, mode)
        return total


@dataclass(frozen=True, slots=True)
class ShipmentWindow:
    """Arrival-time bounds on the solver's minute axis for one waybill."""

    soft_deadline: int
    hard_deadline: int
    unload: int
    clearance: int


def shipment_window(shipment: Shipment, conditions: NetworkConditions) -> ShipmentWindow:
    terms = SLA_TERMS[shipment.service_level]
    unload = unload_minutes(shipment.chargeable_weight_kg)
    clearance = 0
    if requires_carrier_clearance(shipment, conditions):
        hub = conditions.hubs[shipment.destination]
        clearance = hub.nominal_clearance_minutes + conditions.static_clearance_delay(hub.iata)
    release_deadline = conditions.clock.minute(shipment.committed_by)
    soft = release_deadline - unload - clearance
    return ShipmentWindow(
        soft_deadline=soft,
        hard_deadline=soft + terms.max_lateness_minutes,
        unload=unload,
        clearance=clearance,
    )


def screen_shipment(
    shipment: Shipment,
    fleet: list[FleetUnit],
    table: TravelTable,
) -> tuple[UnroutableReason | None, list[int]]:
    """Return a rejection reason, or the indices of fleet units that can carry the waybill."""
    conditions = table.conditions
    if shipment.destination not in conditions.hubs or shipment.origin not in conditions.hubs:
        return UnroutableReason.UNKNOWN_HUB, []
    if shipment.origin != table.gateway:
        return UnroutableReason.ORIGIN_NOT_GATEWAY, []
    reachable = [
        i
        for i, unit in enumerate(fleet)
        if table.minutes(unit.mode, table.gateway, shipment.destination) is not None
    ]
    if not reachable:
        return UnroutableReason.NO_LANE, []
    eligible = [i for i in reachable if fleet[i].capacity_kg >= shipment.chargeable_weight_kg]
    if not eligible:
        return UnroutableReason.CAPACITY, []
    window = shipment_window(shipment, conditions)
    feasible: list[int] = []
    for i in eligible:
        unit = fleet[i]
        transit = table.minutes(unit.mode, table.gateway, shipment.destination)
        if transit is None:
            continue
        depart = next_open_minute(
            conditions.arrival_blocks(table.gateway, unit.mode), unit.available_from_minute
        )
        arrival = next_open_minute(
            conditions.arrival_blocks(shipment.destination, unit.mode), depart + transit
        )
        if arrival <= window.hard_deadline:
            feasible.append(i)
    if not feasible:
        return UnroutableReason.TIME_WINDOW, []
    return None, feasible
