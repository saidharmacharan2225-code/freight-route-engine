from __future__ import annotations

import itertools
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from engine.domain.models import (
    FleetUnit,
    Incoterm,
    ServiceLevel,
    Shipment,
    TransportMode,
    awb_with_check_digit,
)
from engine.domain.network import LaneGraph, NetworkConditions, PlanningClock
from engine.domain.reference import HUBS, LANES
from engine.solver.cvrptw import CvrptwSolver, SolverOptions
from engine.solver.service import ReroutingService

EPOCH = datetime(2026, 12, 8, 16, 0, tzinfo=UTC)
HORIZON = 72 * 60
FAST = SolverOptions(time_limit_seconds=0.6)

ShipmentFactory = Callable[..., Shipment]


@pytest.fixture
def epoch() -> datetime:
    return EPOCH


@pytest.fixture
def clock() -> PlanningClock:
    return PlanningClock(EPOCH, HORIZON)


@pytest.fixture
def nominal(clock: PlanningClock) -> NetworkConditions:
    return NetworkConditions(HUBS, clock)


@pytest.fixture
def graph() -> LaneGraph:
    return LaneGraph(LANES)


@pytest.fixture
def solver(graph: LaneGraph) -> CvrptwSolver:
    return CvrptwSolver(graph, "LEJ")


@pytest.fixture
def service(graph: LaneGraph) -> ReroutingService:
    return ReroutingService(graph, "LEJ", FAST)


def freighter(unit_id: str = "D-ALEF", capacity_kg: int = 61_000) -> FleetUnit:
    return FleetUnit(
        unit_id=unit_id,
        equipment="A330-300P2F",
        mode=TransportMode.AIR,
        capacity_kg=capacity_kg,
        fixed_cost_usd=9_500.0,
        cost_per_block_minute_usd=86.0,
    )


def truck(unit_id: str = "RFS-LEJ-0412", capacity_kg: int = 24_000) -> FleetUnit:
    return FleetUnit(
        unit_id=unit_id,
        equipment="Mega trailer 13.6m",
        mode=TransportMode.ROAD,
        capacity_kg=capacity_kg,
        fixed_cost_usd=420.0,
        cost_per_block_minute_usd=1.9,
    )


@pytest.fixture
def make_shipment() -> ShipmentFactory:
    serials = itertools.count(5_100_000, 17)

    def factory(
        destination: str,
        *,
        due_in_hours: float = 30.0,
        weight_kg: float = 800.0,
        level: ServiceLevel = ServiceLevel.TIME_DEFINITE,
        incoterm: Incoterm = Incoterm.FCA,
        charge_usd: float | None = None,
    ) -> Shipment:
        return Shipment(
            awb=awb_with_check_digit("615", next(serials)),
            origin="LEJ",
            destination=destination,
            service_level=level,
            incoterm=incoterm,
            pieces=max(1, int(weight_kg // 100)),
            actual_weight_kg=weight_kg,
            volume_cm3=int(weight_kg * 4_000),
            freight_charge_usd=charge_usd if charge_usd is not None else weight_kg * 5.0,
            committed_by=EPOCH + timedelta(hours=due_in_hours),
        )

    return factory
