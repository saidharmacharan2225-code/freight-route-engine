from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from engine import __version__
from engine.agent.models import IncidentReport
from engine.api.schemas import (
    AutopilotRequest,
    DisruptionRequest,
    HealthResponse,
    IncidentSummary,
    NetworkResponse,
    PlanResponse,
    ReplanRequest,
    ScenarioSummary,
    TelemetryResponse,
)
from engine.config import Settings, get_settings
from engine.domain.models import HubDisruption
from engine.domain.reference import DEFAULT_FLEET, HUBS, LANES
from engine.ingestion.scenarios import SCENARIOS
from engine.persistence.incidents import MemoryIncidentRepository
from engine.runtime import Runtime, build_runtime

logger = logging.getLogger(__name__)


def get_runtime(request: Request) -> Runtime:
    runtime: Runtime = request.app.state.runtime
    return runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
router = APIRouter(prefix="/api")


def _summary(report: IncidentReport) -> IncidentSummary:
    comparison = report.comparison
    return IncidentSummary(
        incident_id=report.incident_id,
        created_at=report.created_at,
        decision=report.decision,
        severity=report.severity.level,
        severity_score=report.severity.score,
        hubs=sorted({d.hub for d in report.disruptions}),
        cost_delta_usd=comparison.cost_delta_usd if comparison else None,
        time_saved_minutes=comparison.time_saved_minutes if comparison else None,
        solver_execution_ms=comparison.solver_execution_ms if comparison else None,
        headline=report.brief.headline,
    )


@router.get("/network", response_model=NetworkResponse)
async def network() -> NetworkResponse:
    return NetworkResponse(hubs=list(HUBS.values()), lanes=list(LANES), fleet=list(DEFAULT_FLEET))


@router.get("/plan", response_model=PlanResponse)
async def current_plan(runtime: RuntimeDep) -> PlanResponse:
    snapshot = runtime.orchestrator.snapshot
    if snapshot is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "plan not built yet")
    evaluation = await asyncio.to_thread(
        runtime.service.evaluate,
        snapshot.baseline,
        snapshot.shipments,
        snapshot.fleet,
        snapshot.nominal,
    )
    return PlanResponse(
        epoch=snapshot.nominal.clock.epoch,
        horizon_minutes=snapshot.nominal.clock.horizon_minutes,
        status=snapshot.baseline.status,
        solver_execution_ms=snapshot.baseline.solver_execution_ms,
        evaluation=evaluation,
        manifest=list(snapshot.shipments),
    )


@router.post("/plan/rebuild", status_code=status.HTTP_202_ACCEPTED)
async def rebuild_plan(body: ReplanRequest, runtime: RuntimeDep) -> dict[str, str]:
    await runtime.replan(body.shipments, body.seed)
    return {"epoch": runtime.epoch.isoformat()}


@router.get("/scenarios", response_model=list[ScenarioSummary])
async def scenarios() -> list[ScenarioSummary]:
    return [
        ScenarioSummary(
            key=s.key,
            title=s.title,
            hub=s.hub,
            kind=s.kind,
            start_offset_hours=s.start_offset_hours,
            duration_hours=s.duration_hours,
            narrative=s.narrative,
        )
        for s in SCENARIOS.values()
    ]


@router.post("/scenarios/{key}/inject", response_model=IncidentReport)
async def inject_scenario(key: str, runtime: RuntimeDep) -> IncidentReport:
    scenario = SCENARIOS.get(key)
    if scenario is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown scenario '{key}'")
    return await runtime.triage([scenario.materialise(runtime.epoch)])


@router.post("/disruptions", response_model=IncidentReport)
async def inject_disruption(body: DisruptionRequest, runtime: RuntimeDep) -> IncidentReport:
    if body.hub not in HUBS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown hub {body.hub}")
    start = runtime.epoch + timedelta(hours=body.start_offset_hours)
    disruption = HubDisruption(
        disruption_id=f"OPS-{body.hub}-{start:%m%d%H%M}-MN",
        hub=body.hub,
        kind=body.kind,
        starts_at=start,
        ends_at=start + timedelta(hours=body.duration_hours),
        closes_hub=body.closes_hub,
        added_dwell_minutes=body.added_dwell_minutes,
        clearance_delay_minutes=body.clearance_delay_minutes,
        source="operator",
        narrative=body.narrative,
    )
    return await runtime.triage([disruption])


@router.get("/incidents", response_model=list[IncidentSummary])
async def incidents(
    runtime: RuntimeDep, limit: Annotated[int, Query(ge=1, le=200)] = 25
) -> list[IncidentSummary]:
    return [_summary(r) for r in await runtime.incidents.recent(limit)]


@router.get("/incidents/{incident_id}", response_model=IncidentReport)
async def incident(incident_id: str, runtime: RuntimeDep) -> IncidentReport:
    report = await runtime.incidents.get(incident_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown incident '{incident_id}'")
    return report


@router.post("/incidents/{incident_id}/accept")
async def accept_incident(incident_id: str, runtime: RuntimeDep) -> dict[str, Any]:
    try:
        plan = runtime.orchestrator.accept(incident_id)
    except KeyError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"incident '{incident_id}' has no pending reroute (held, escalated or superseded)",
        ) from exc
    await runtime.events.publish(
        "plan.adopted",
        {
            "incident_id": incident_id,
            "units": [r.unit_id for r in plan.routes],
        },
    )
    return {"incident_id": incident_id, "adopted": True, "units": len(plan.routes)}


@router.get("/telemetry", response_model=TelemetryResponse)
async def telemetry(runtime: RuntimeDep) -> TelemetryResponse:
    simulator = runtime.simulator
    return TelemetryResponse(
        sim_time=simulator.sim_time,
        autopilot=simulator.autopilot,
        observations=list(simulator.latest.values()),
    )


@router.post("/telemetry/autopilot", response_model=TelemetryResponse)
async def set_autopilot(body: AutopilotRequest, runtime: RuntimeDep) -> TelemetryResponse:
    runtime.simulator.autopilot = body.enabled
    return await telemetry(runtime)


@router.get("/events")
async def events(
    request: Request,
    runtime: RuntimeDep,
    after: Annotated[int, Query(ge=0)] = 0,
) -> EventSourceResponse:
    last_id = request.headers.get("last-event-id")
    start = int(last_id) if last_id and last_id.isdigit() else after

    async def stream() -> AsyncIterator[dict[str, str]]:
        async for event in runtime.events.subscribe(start):
            if await request.is_disconnected():
                return
            yield {
                "id": str(event.sequence),
                "event": event.name,
                "data": json.dumps(
                    {"emitted_at": event.emitted_at.isoformat(), **event.payload}, default=str
                ),
            }

    return EventSourceResponse(stream(), ping=15)


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active = runtime or await build_runtime(cfg)
        app.state.runtime = active
        stop = asyncio.Event()
        feed = asyncio.create_task(active.simulator.run(stop), name="telemetry-feed")
        try:
            yield
        finally:
            stop.set()
            await feed
            await active.close()

    app = FastAPI(
        title="freight-route-engine",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @app.get("/healthz", response_model=HealthResponse)
    async def health(runtime: RuntimeDep) -> HealthResponse:
        return HealthResponse(
            status="ok" if runtime.orchestrator.snapshot else "starting",
            version=__version__,
            gateway=cfg.gateway_hub,
            brief_writer=runtime.brief_writer,
            weather_source="openweathermap" if cfg.openweather_api_key else "climatology",
            incident_store=(
                "memory" if isinstance(runtime.incidents, MemoryIncidentRepository) else "postgres"
            ),
            cache="redis" if cfg.redis_url else "memory",
        )

    app.include_router(router)
    if cfg.frontend_dir and Path(cfg.frontend_dir).is_dir():
        app.mount("/", StaticFiles(directory=cfg.frontend_dir, html=True), name="console")
    return app
