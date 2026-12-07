from __future__ import annotations

from dataclasses import dataclass, field

from engine.domain.network import Path
from engine.solver.instance import UnroutableReason


@dataclass(frozen=True, slots=True)
class PlannedStop:
    hub: str
    path: Path
    awbs: tuple[str, ...]
    planned_arrival_minute: int


@dataclass(frozen=True, slots=True)
class PlannedRoute:
    unit_id: str
    departs_minute: int
    stops: tuple[PlannedStop, ...]

    @property
    def awbs(self) -> tuple[str, ...]:
        return tuple(awb for stop in self.stops for awb in stop.awbs)


@dataclass(frozen=True, slots=True)
class DispatchPlan:
    routes: tuple[PlannedRoute, ...]
    dropped: tuple[str, ...]
    unroutable: dict[str, UnroutableReason] = field(default_factory=dict)
    status: str = "UNSOLVED"
    objective_value: int = 0
    solver_execution_ms: float = 0.0

    def route_of(self, awb: str) -> PlannedRoute | None:
        for route in self.routes:
            if awb in route.awbs:
                return route
        return None
