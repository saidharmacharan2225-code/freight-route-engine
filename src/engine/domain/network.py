from __future__ import annotations

import heapq
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from engine.domain.models import Hub, HubDisruption, Lane, LocalWindow, TransportMode

Interval = tuple[int, int]


@dataclass(frozen=True, slots=True)
class PlanningClock:
    """Maps wall-clock instants onto the integer minute axis used by the solver."""

    epoch: datetime
    horizon_minutes: int

    def __post_init__(self) -> None:
        if self.epoch.tzinfo is None:
            raise ValueError("planning epoch must be timezone-aware")

    def minute(self, instant: datetime) -> int:
        return int((instant - self.epoch).total_seconds() // 60)

    def instant(self, minute: int) -> datetime:
        return (self.epoch + timedelta(minutes=minute)).astimezone(UTC)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[Interval] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def next_open_minute(blocked: Sequence[Interval], minute: int) -> int:
    """Earliest minute >= ``minute`` outside every blocked interval (intervals merged)."""
    for start, end in blocked:
        if start <= minute < end:
            minute = end
        elif start > minute:
            break
    return minute


def local_window_intervals(
    window: LocalWindow, tz_name: str, clock: PlanningClock
) -> list[Interval]:
    """Expand a recurring local-time window into horizon minutes, DST-aware."""
    tz = ZoneInfo(tz_name)
    local_epoch = clock.epoch.astimezone(tz)
    first_day = local_epoch.date() - timedelta(days=1)
    days = clock.horizon_minutes // 1440 + 3
    intervals: list[Interval] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        start_local = datetime.combine(day, window.start, tzinfo=tz)
        end_day = day if window.start < window.end else day + timedelta(days=1)
        end_local = datetime.combine(end_day, window.end, tzinfo=tz)
        start = max(0, clock.minute(start_local))
        end = min(clock.horizon_minutes, clock.minute(end_local))
        if end > start:
            intervals.append((start, end))
    return merge_intervals(intervals)


@dataclass(slots=True)
class NetworkConditions:
    """Operating state of every hub over the planning horizon, per transport mode.

    ``static_*`` accessors collapse time-varying disruptions to their worst value
    over the horizon; they feed the solver's transit matrices. ``*_at`` accessors are
    exact and feed the plan simulator, which is the source of truth for reported
    metrics. Night-flight curfews and fog restrict air movements only.
    """

    hubs: dict[str, Hub]
    clock: PlanningClock
    disruptions: tuple[HubDisruption, ...] = ()
    _arrival_blocks: dict[tuple[str, TransportMode], list[Interval]] = field(
        default_factory=dict, init=False
    )
    _customs_blocks: dict[str, list[Interval]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        for disruption in self.disruptions:
            if disruption.hub not in self.hubs:
                raise ValueError(f"disruption {disruption.disruption_id} targets unknown hub")
        for iata, hub in self.hubs.items():
            for mode in TransportMode:
                blocks: list[Interval] = []
                if hub.curfew is not None and mode is TransportMode.AIR:
                    blocks.extend(local_window_intervals(hub.curfew, hub.timezone, self.clock))
                blocks.extend(
                    self._window(d)
                    for d in self.disruptions
                    if d.hub == iata and d.closes_hub and mode in d.affected_modes
                )
                self._arrival_blocks[(iata, mode)] = merge_intervals(blocks)
            self._customs_blocks[iata] = (
                local_window_intervals(hub.customs_closed, hub.timezone, self.clock)
                if hub.customs_closed
                else []
            )

    def _window(self, disruption: HubDisruption) -> Interval:
        start = max(0, self.clock.minute(disruption.starts_at))
        end = min(self.clock.horizon_minutes, self.clock.minute(disruption.ends_at))
        return (start, max(start, end))

    def _overlapping(self, iata: str, mode: TransportMode | None) -> list[HubDisruption]:
        result = []
        for disruption in self.disruptions:
            if disruption.hub != iata or (
                mode is not None and mode not in disruption.affected_modes
            ):
                continue
            start, end = self._window(disruption)
            if end > start:
                result.append(disruption)
        return result

    def _active(self, iata: str, minute: int, mode: TransportMode | None) -> list[HubDisruption]:
        return [
            d
            for d in self._overlapping(iata, mode)
            if self._window(d)[0] <= minute < self._window(d)[1]
        ]

    def with_disruptions(self, disruptions: Iterable[HubDisruption]) -> NetworkConditions:
        return NetworkConditions(self.hubs, self.clock, tuple(disruptions))

    def arrival_blocks(self, iata: str, mode: TransportMode) -> list[Interval]:
        return self._arrival_blocks[(iata, mode)]

    def customs_blocks(self, iata: str) -> list[Interval]:
        return self._customs_blocks[iata]

    def is_closed_within_horizon(self, iata: str, mode: TransportMode) -> bool:
        return any(d.closes_hub for d in self._overlapping(iata, mode))

    def static_dwell(self, iata: str, mode: TransportMode) -> int:
        return max((d.added_dwell_minutes for d in self._overlapping(iata, mode)), default=0)

    def static_clearance_delay(self, iata: str) -> int:
        return max((d.clearance_delay_minutes for d in self._overlapping(iata, None)), default=0)

    def dwell_at(self, iata: str, minute: int, mode: TransportMode) -> int:
        return max((d.added_dwell_minutes for d in self._active(iata, minute, mode)), default=0)

    def clearance_delay_at(self, iata: str, minute: int) -> int:
        return max((d.clearance_delay_minutes for d in self._active(iata, minute, None)), default=0)


@dataclass(frozen=True, slots=True)
class Path:
    hubs: tuple[str, ...]
    lanes: tuple[Lane, ...]
    minutes: int

    @property
    def intermediates(self) -> tuple[str, ...]:
        return self.hubs[1:-1]


class LaneGraph:
    """Mode-specific lane adjacency with disruption-aware shortest paths."""

    def __init__(self, lanes: Iterable[Lane]) -> None:
        self._adjacency: dict[TransportMode, dict[str, list[Lane]]] = {m: {} for m in TransportMode}
        for lane in lanes:
            self._adjacency[lane.mode].setdefault(lane.origin, []).append(lane)

    def shortest_path(
        self,
        origin: str,
        destination: str,
        mode: TransportMode,
        conditions: NetworkConditions,
    ) -> Path | None:
        """Dijkstra on block time plus transfer dwell.

        Every intermediate hub costs its minimum connection time plus any disruption
        dwell. Hubs that close at any point in the horizon are excluded as transfer
        points: a routing decision taken before departure cannot rely on a closure
        clearing in time. Arrival dwell at the destination is charged by the caller.
        """
        if origin == destination:
            return Path(hubs=(origin,), lanes=(), minutes=0)
        adjacency = self._adjacency[mode]
        best: dict[str, int] = {origin: 0}
        previous: dict[str, Lane] = {}
        queue: list[tuple[int, str]] = [(0, origin)]
        while queue:
            cost, hub = heapq.heappop(queue)
            if hub == destination:
                break
            if cost > best.get(hub, cost):
                continue
            if hub != origin:
                if conditions.is_closed_within_horizon(hub, mode):
                    continue
                cost += conditions.hubs[hub].min_connect_minutes
                cost += conditions.static_dwell(hub, mode)
            for lane in adjacency.get(hub, ()):
                candidate = cost + lane.block_minutes
                if candidate < best.get(lane.destination, candidate + 1):
                    best[lane.destination] = candidate
                    previous[lane.destination] = lane
                    heapq.heappush(queue, (candidate, lane.destination))
        if destination not in previous:
            return None
        lanes: list[Lane] = []
        cursor = destination
        while cursor != origin:
            lane = previous[cursor]
            lanes.append(lane)
            cursor = lane.origin
        lanes.reverse()
        hubs = (origin, *(lane.destination for lane in lanes))
        return Path(hubs=hubs, lanes=tuple(lanes), minutes=best[destination])
