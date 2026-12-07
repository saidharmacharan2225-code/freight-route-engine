"""Composition root: wires settings to concrete adapters."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

import asyncpg

from engine.agent.brief import BriefWriter
from engine.agent.fallback import RuleBasedBriefWriter
from engine.agent.graph import DisruptionOrchestrator, NetworkSnapshot
from engine.agent.llm import ClaudeBriefWriter
from engine.agent.models import IncidentReport
from engine.config import Settings, get_settings
from engine.domain.models import HubDisruption
from engine.domain.network import LaneGraph, NetworkConditions, PlanningClock
from engine.domain.reference import DEFAULT_FLEET, HUBS, LANES
from engine.events import EventBus
from engine.ingestion.cache import MemoryTtlCache, RedisTtlCache, TtlCache
from engine.ingestion.manifest import build_manifest
from engine.ingestion.telemetry_sim import TelemetrySimulator
from engine.ingestion.weather import WeatherClient
from engine.persistence.incidents import (
    IncidentRepository,
    MemoryIncidentRepository,
    PostgresIncidentRepository,
)
from engine.solver.cvrptw import SolverOptions
from engine.solver.service import ReroutingService

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Runtime:
    settings: Settings
    epoch: datetime
    events: EventBus
    service: ReroutingService
    orchestrator: DisruptionOrchestrator
    weather: WeatherClient
    cache: TtlCache
    incidents: IncidentRepository
    simulator: TelemetrySimulator
    brief_writer: str
    shipment_count: int
    seed: int
    triage_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def triage(self, disruptions: list[HubDisruption]) -> IncidentReport:
        async with self.triage_lock:
            report = await self.orchestrator.handle(disruptions)
        await self.incidents.save(report)
        return report

    async def replan(self, shipments: int | None = None, seed: int | None = None) -> None:
        """Rebuild the manifest and nominal plan from the current hour."""
        async with self.triage_lock:
            self.epoch = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            self.shipment_count = shipments or self.shipment_count
            self.seed = seed if seed is not None else self.seed
            snapshot = await asyncio.to_thread(
                plan_snapshot,
                self.service,
                self.settings,
                self.epoch,
                self.shipment_count,
                self.seed,
            )
            self.orchestrator.load(snapshot)
        await self.events.publish("plan.rebuilt", {"epoch": self.epoch.isoformat()})

    async def close(self) -> None:
        await self.weather.close()
        await self.cache.close()
        await self.incidents.close()
        await self.events.close()


def plan_snapshot(
    service: ReroutingService,
    settings: Settings,
    epoch: datetime,
    shipments: int,
    seed: int,
) -> NetworkSnapshot:
    manifest = tuple(
        build_manifest(
            epoch,
            count=shipments,
            seed=seed,
            gateway=settings.gateway_hub,
            horizon_minutes=settings.planning_horizon_minutes,
        )
    )
    nominal = NetworkConditions(HUBS, PlanningClock(epoch, settings.planning_horizon_minutes))
    baseline = service.plan(manifest, DEFAULT_FLEET, nominal)
    return NetworkSnapshot(manifest, DEFAULT_FLEET, nominal, baseline)


async def build_runtime(
    settings: Settings | None = None,
    epoch: datetime | None = None,
    shipments: int = 60,
    seed: int = 7,
    time_limit_seconds: float | None = None,
) -> Runtime:
    cfg = settings or get_settings()
    start = epoch or datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    events = EventBus()

    cache: TtlCache = MemoryTtlCache()
    if cfg.redis_url:
        cache = RedisTtlCache(cfg.redis_url)

    incidents: IncidentRepository = MemoryIncidentRepository()
    if cfg.database_url:
        try:
            incidents = await PostgresIncidentRepository.connect(cfg.database_url)
        except (OSError, TimeoutError, asyncpg.PostgresError) as exc:
            logger.warning("incident ledger unavailable (%s); keeping incidents in memory", exc)

    writer: BriefWriter = RuleBasedBriefWriter()
    if cfg.anthropic_api_key is not None:
        writer = ClaudeBriefWriter(
            api_key=cfg.anthropic_api_key.get_secret_value(),
            model=cfg.anthropic_model,
            timeout_seconds=cfg.brief_timeout_seconds,
        )

    options = SolverOptions(
        time_limit_seconds=time_limit_seconds or cfg.solver_time_limit_seconds,
        penalty_tiers=cfg.solver_penalty_tiers,
    )
    service = ReroutingService(LaneGraph(LANES), cfg.gateway_hub, options)
    orchestrator = DisruptionOrchestrator(service, writer, cfg.sla_risk_threshold, events.publish)
    snapshot = await asyncio.to_thread(plan_snapshot, service, cfg, start, shipments, seed)
    orchestrator.load(snapshot)

    weather = WeatherClient(
        cache=cache,
        api_key=cfg.openweather_api_key.get_secret_value() if cfg.openweather_api_key else None,
        base_url=cfg.openweather_base_url,
        ttl_seconds=cfg.weather_cache_ttl_seconds,
        timeout_seconds=cfg.weather_timeout_seconds,
    )

    runtime_ref: list[Runtime] = []

    async def on_disruption(disruptions: list[HubDisruption]) -> IncidentReport:
        return await runtime_ref[0].triage(disruptions)

    simulator = TelemetrySimulator(
        weather=weather,
        hubs=HUBS,
        publish=events.publish,
        on_disruption=on_disruption,
        epoch=start,
        tick_seconds=cfg.telemetry_tick_seconds,
    )
    runtime = Runtime(
        settings=cfg,
        epoch=start,
        events=events,
        service=service,
        orchestrator=orchestrator,
        weather=weather,
        cache=cache,
        incidents=incidents,
        simulator=simulator,
        brief_writer=writer.name,
        shipment_count=shipments,
        seed=seed,
    )
    runtime_ref.append(runtime)
    return runtime
