from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from engine.agent.models import Decision, SeverityLevel
from engine.domain.models import (
    DisruptionKind,
    FleetUnit,
    Hub,
    IataCode,
    Lane,
    PlanEvaluation,
    Shipment,
)
from engine.ingestion.weather import HubTelemetry


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HealthResponse(_Schema):
    status: str
    version: str
    gateway: str
    brief_writer: str
    weather_source: str
    incident_store: str
    cache: str


class NetworkResponse(_Schema):
    hubs: list[Hub]
    lanes: list[Lane]
    fleet: list[FleetUnit]


class PlanResponse(_Schema):
    epoch: datetime
    horizon_minutes: int
    status: str
    solver_execution_ms: float
    evaluation: PlanEvaluation
    manifest: list[Shipment]


class ScenarioSummary(_Schema):
    key: str
    title: str
    hub: str
    kind: DisruptionKind
    start_offset_hours: float
    duration_hours: float
    narrative: str


class DisruptionRequest(_Schema):
    hub: IataCode
    kind: DisruptionKind
    start_offset_hours: float = Field(default=0.0, ge=0, le=72)
    duration_hours: float = Field(gt=0, le=72)
    closes_hub: bool = False
    added_dwell_minutes: int = Field(default=0, ge=0, le=24 * 60)
    clearance_delay_minutes: int = Field(default=0, ge=0, le=48 * 60)
    narrative: str = Field(default="", max_length=240)


class IncidentSummary(_Schema):
    incident_id: str
    created_at: datetime
    decision: Decision
    severity: SeverityLevel
    severity_score: float
    hubs: list[str]
    cost_delta_usd: float | None
    time_saved_minutes: int | None
    solver_execution_ms: float | None
    headline: str


class ReplanRequest(_Schema):
    shipments: int = Field(default=60, ge=1, le=200)
    seed: int = Field(default=7, ge=0)


class AutopilotRequest(_Schema):
    enabled: bool


class TelemetryResponse(_Schema):
    sim_time: datetime
    autopilot: bool
    observations: list[HubTelemetry]
