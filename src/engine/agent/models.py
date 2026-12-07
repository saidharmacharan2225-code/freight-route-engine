from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from engine.domain.models import HubDisruption, RouteComparison


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SeverityLevel(StrEnum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class Decision(StrEnum):
    REROUTE = "REROUTE"
    HOLD = "HOLD"
    ESCALATE = "ESCALATE"


class SeverityAssessment(_Frozen):
    score: float = Field(ge=0, le=100)
    level: SeverityLevel
    affected_awbs: list[str]
    express_revenue_at_risk_usd: float
    express_revenue_total_usd: float
    sla_risk_ratio: float = Field(ge=0, le=1)
    projected_penalty_delta_usd: float
    projected_lateness_delta_minutes: int
    newly_unserved_awbs: list[str]
    rationale: list[str]


class ViolationSeverity(StrEnum):
    BLOCKING = "BLOCKING"
    ADVISORY = "ADVISORY"


class ComplianceViolation(_Frozen):
    code: str
    severity: ViolationSeverity
    hub: str | None
    unit_id: str | None
    awb: str | None
    detail: str


class VerificationReport(_Frozen):
    passed: bool
    violations: list[ComplianceViolation]
    checked_legs: int
    checked_waybills: int
    customs_repair_hubs: list[str] = Field(default_factory=list)


class DispatchBrief(_Frozen):
    headline: str
    body: str
    actions: list[str]
    generated_by: str


class TraceEntry(_Frozen):
    node: str
    started_at: datetime
    duration_ms: float
    summary: str


class IncidentReport(_Frozen):
    incident_id: str
    created_at: datetime
    disruptions: list[HubDisruption]
    severity: SeverityAssessment
    decision: Decision
    comparison: RouteComparison | None
    verification: VerificationReport | None
    brief: DispatchBrief
    trace: list[TraceEntry]
