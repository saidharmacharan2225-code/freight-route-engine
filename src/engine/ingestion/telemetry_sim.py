"""Hub telemetry simulation: polls every hub, publishes observations and, on
autopilot, turns weather-derived restrictions into triage incidents."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from engine.domain.models import Hub, HubDisruption
from engine.ingestion.weather import HubTelemetry, WeatherClient, disruption_from_telemetry

logger = logging.getLogger(__name__)

Publisher = Callable[[str, dict[str, Any]], Awaitable[None]]
DisruptionHandler = Callable[[list[HubDisruption]], Awaitable[object]]


class TelemetrySimulator:
    """Polls every hub on a fixed cadence and publishes observations.

    The simulated clock advances ``minutes_per_tick`` per tick so climatology walks
    through night-time fog windows within a short demo. When ``autopilot`` is on,
    restrictions derived from telemetry are handed to the triage workflow once each.
    """

    def __init__(
        self,
        weather: WeatherClient,
        hubs: Mapping[str, Hub],
        publish: Publisher,
        on_disruption: DisruptionHandler,
        epoch: datetime,
        tick_seconds: float,
        minutes_per_tick: int = 30,
        autopilot: bool = False,
    ) -> None:
        self._weather = weather
        self._hubs = hubs
        self._publish = publish
        self._on_disruption = on_disruption
        self._epoch = epoch
        self._tick_seconds = tick_seconds
        self._minutes_per_tick = minutes_per_tick
        self.autopilot = autopilot
        self._seen: set[str] = set()
        self._tick = 0
        self.latest: dict[str, HubTelemetry] = {}

    @property
    def sim_time(self) -> datetime:
        return self._epoch + timedelta(minutes=self._tick * self._minutes_per_tick)

    async def step(self) -> list[HubDisruption]:
        now = self.sim_time
        observations = await asyncio.gather(
            *(self._weather.observe(hub, now) for hub in self._hubs.values())
        )
        self.latest = {o.hub: o for o in observations}
        detected = [d for d in map(disruption_from_telemetry, observations) if d is not None]
        await self._publish(
            "telemetry.tick",
            {
                "sim_time": now.isoformat(),
                "observations": [o.model_dump(mode="json") for o in observations],
                "restrictions": [d.model_dump(mode="json") for d in detected],
            },
        )
        fresh = [d for d in detected if d.disruption_id not in self._seen]
        self._seen.update(d.disruption_id for d in fresh)
        if fresh and self.autopilot:
            await self._on_disruption(fresh)
        self._tick += 1
        return fresh

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.step()
            except Exception:
                logger.exception("telemetry tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._tick_seconds)
            except TimeoutError:
                continue
