"""Deterministic build of a gateway outbound manifest for simulation and tests."""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import TypeVar
from zoneinfo import ZoneInfo

from engine.domain.models import (
    Hub,
    Incoterm,
    ServiceLevel,
    Shipment,
    TransportMode,
    awb_with_check_digit,
)
from engine.domain.network import LaneGraph, NetworkConditions, PlanningClock
from engine.domain.reference import HUBS, LANES

AWB_PREFIX = "615"

_SERVICE_BUFFER_MINUTES = {
    ServiceLevel.PRIORITY_EXPRESS: 120,
    ServiceLevel.TIME_DEFINITE: 360,
    ServiceLevel.DEFERRED: 1_200,
}
_SERVICE_MIX = (
    (ServiceLevel.PRIORITY_EXPRESS, 0.35),
    (ServiceLevel.TIME_DEFINITE, 0.45),
    (ServiceLevel.DEFERRED, 0.20),
)
_INCOTERM_MIX = (
    (Incoterm.DAP, 0.40),
    (Incoterm.DDP, 0.20),
    (Incoterm.FCA, 0.20),
    (Incoterm.CPT, 0.10),
    (Incoterm.EXW, 0.10),
)
_RATE_USD_PER_KG = {
    ServiceLevel.PRIORITY_EXPRESS: 7.8,
    ServiceLevel.TIME_DEFINITE: 4.6,
    ServiceLevel.DEFERRED: 2.4,
}
_DESTINATION_WEIGHTS = {
    "FRA": 0.10,
    "CGN": 0.07,
    "DXB": 0.15,
    "BOM": 0.16,
    "DEL": 0.12,
    "BLR": 0.16,
    "SIN": 0.14,
    "HKG": 0.10,
}


T = TypeVar("T")


def _pick(rng: random.Random, options: tuple[tuple[T, float], ...]) -> T:
    values = [value for value, _ in options]
    weights = [weight for _, weight in options]
    return rng.choices(values, weights=weights, k=1)[0]


def committed_cutoff(hub: Hub, not_before: datetime) -> datetime:
    """First sort cutoff at ``hub`` (local time) at or after ``not_before``."""
    tz = ZoneInfo(hub.timezone)
    local = not_before.astimezone(tz)
    candidate = datetime.combine(local.date(), hub.sort_cutoff_local, tzinfo=tz)
    while candidate < local:
        candidate += timedelta(days=1)
    return candidate.astimezone(ZoneInfo("UTC"))


def build_manifest(
    epoch: datetime,
    count: int = 24,
    seed: int = 7,
    gateway: str = "LEJ",
    horizon_minutes: int = 72 * 60,
) -> list[Shipment]:
    rng = random.Random(seed)
    graph = LaneGraph(LANES)
    conditions = NetworkConditions(HUBS, PlanningClock(epoch, horizon_minutes))
    destinations = tuple(_DESTINATION_WEIGHTS.items())
    shipments: list[Shipment] = []
    serial = 4_812_000 + rng.randrange(0, 90_000)
    for _ in range(count):
        destination = _pick(rng, destinations)
        level = _pick(rng, _SERVICE_MIX)
        path = graph.shortest_path(gateway, destination, TransportMode.AIR, conditions)
        if path is None:
            raise ValueError(f"no air lane from {gateway} to {destination}")
        hub = HUBS[destination]
        earliest = epoch + timedelta(
            minutes=path.minutes + hub.nominal_clearance_minutes + _SERVICE_BUFFER_MINUTES[level]
        )
        actual = round(rng.lognormvariate(6.6, 1.0), 1)
        density = rng.uniform(110, 260)
        volume = int(actual / density * 1_000_000)
        pieces = max(1, int(actual // rng.uniform(25, 180)))
        rate = _RATE_USD_PER_KG[level]
        serial += rng.randrange(3, 40)
        shipments.append(
            Shipment(
                awb=awb_with_check_digit(AWB_PREFIX, serial),
                origin=gateway,
                destination=destination,
                service_level=level,
                incoterm=_pick(rng, _INCOTERM_MIX),
                pieces=pieces,
                actual_weight_kg=min(actual, 18_000.0),
                volume_cm3=volume,
                freight_charge_usd=round(max(actual, volume / 6000) * rate, 2),
                committed_by=committed_cutoff(hub, earliest),
            )
        )
    return shipments
