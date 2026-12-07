from __future__ import annotations

import re
from datetime import datetime, time
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, computed_field, model_validator

IATA_VOLUMETRIC_DIVISOR_CM3_PER_KG = 6000
_AWB_PATTERN = re.compile(r"^(?P<prefix>\d{3})-(?P<serial>\d{7})(?P<check>\d)$")
_IATA_PATTERN = re.compile(r"^[A-Z]{3}$")


def _validate_awb(value: str) -> str:
    """IATA air waybill: 3-digit airline prefix, 7-digit serial, check digit = serial mod 7."""
    match = _AWB_PATTERN.match(value)
    if match is None:
        raise ValueError(f"AWB '{value}' must match NNN-NNNNNNNC")
    if int(match["serial"]) % 7 != int(match["check"]):
        raise ValueError(f"AWB '{value}' fails the modulus-7 check digit")
    return value


def _validate_iata(value: str) -> str:
    if _IATA_PATTERN.match(value) is None:
        raise ValueError(f"'{value}' is not an IATA location code")
    return value


AirWaybill = Annotated[str, AfterValidator(_validate_awb)]
IataCode = Annotated[str, AfterValidator(_validate_iata)]


def awb_with_check_digit(prefix: str, serial: int) -> str:
    if not 0 <= serial <= 9_999_999:
        raise ValueError("AWB serial must fit in seven digits")
    return f"{prefix}-{serial:07d}{serial % 7}"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _FrozenDerived(BaseModel):
    """Models exposing computed fields accept them back on re-validation, so a
    serialised report (incident ledger, API payload) round-trips unchanged."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class TransportMode(StrEnum):
    AIR = "AIR"
    ROAD = "ROAD"


class ServiceLevel(StrEnum):
    PRIORITY_EXPRESS = "PRIORITY_EXPRESS"
    TIME_DEFINITE = "TIME_DEFINITE"
    DEFERRED = "DEFERRED"


class Incoterm(StrEnum):
    EXW = "EXW"
    FCA = "FCA"
    CPT = "CPT"
    CIP = "CIP"
    DAP = "DAP"
    DPU = "DPU"
    DDP = "DDP"

    @property
    def carrier_clears_import(self) -> bool:
        """Under D-terms the carrier's brokerage files the import entry, so clearance
        sits on the critical path of the delivery commitment."""
        return self in {Incoterm.DAP, Incoterm.DPU, Incoterm.DDP}


class DisruptionKind(StrEnum):
    FOG = "FOG"
    CUSTOMS_HOLD = "CUSTOMS_HOLD"
    HUB_CONGESTION = "HUB_CONGESTION"
    GROUND_STOP = "GROUND_STOP"


class LocalWindow(_Frozen):
    """A daily window in hub-local time. ``start > end`` wraps past midnight."""

    start: time
    end: time

    def contains(self, local: time) -> bool:
        if self.start <= self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


class Hub(_Frozen):
    iata: IataCode
    name: str
    country: str = Field(min_length=2, max_length=2)
    timezone: str
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    min_connect_minutes: int = Field(ge=0)
    sort_cutoff_local: time
    curfew: LocalWindow | None = None
    customs_closed: LocalWindow | None = None
    nominal_clearance_minutes: int = Field(default=90, ge=0)


class Lane(_Frozen):
    origin: IataCode
    destination: IataCode
    mode: TransportMode
    block_minutes: int = Field(gt=0)
    distance_km: int = Field(gt=0)


class FleetUnit(_Frozen):
    unit_id: str = Field(min_length=2, max_length=16)
    equipment: str
    mode: TransportMode
    capacity_kg: int = Field(gt=0)
    fixed_cost_usd: float = Field(ge=0)
    cost_per_block_minute_usd: float = Field(ge=0)
    available_from_minute: int = Field(default=0, ge=0)


class Shipment(_FrozenDerived):
    awb: AirWaybill
    origin: IataCode
    destination: IataCode
    service_level: ServiceLevel
    incoterm: Incoterm
    pieces: int = Field(ge=1)
    actual_weight_kg: float = Field(gt=0)
    volume_cm3: int = Field(ge=0)
    freight_charge_usd: float = Field(ge=0)
    committed_by: datetime = Field(description="UTC instant the consignment must be released.")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def chargeable_weight_kg(self) -> int:
        volumetric = self.volume_cm3 / IATA_VOLUMETRIC_DIVISOR_CM3_PER_KG
        return max(1, round(max(self.actual_weight_kg, volumetric)))

    @model_validator(mode="after")
    def _distinct_endpoints(self) -> Self:
        if self.origin == self.destination:
            raise ValueError(f"{self.awb}: origin and destination are both {self.origin}")
        if self.committed_by.tzinfo is None:
            raise ValueError(f"{self.awb}: committed_by must be timezone-aware")
        return self


class HubDisruption(_Frozen):
    disruption_id: str
    hub: IataCode
    kind: DisruptionKind
    starts_at: datetime
    ends_at: datetime
    added_dwell_minutes: int = Field(default=0, ge=0)
    closes_hub: bool = False
    clearance_delay_minutes: int = Field(default=0, ge=0)
    visibility_m: int | None = Field(default=None, ge=0)
    source: str = "operator"
    narrative: str = ""

    @property
    def affected_modes(self) -> frozenset[TransportMode]:
        """Low-visibility procedures restrict flight operations; road feeder trucks
        keep running. Ground stops, congestion and customs holds hit both."""
        if self.kind is DisruptionKind.FOG:
            return frozenset({TransportMode.AIR})
        return frozenset(TransportMode)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("disruption must end after it starts")
        if self.starts_at.tzinfo is None or self.ends_at.tzinfo is None:
            raise ValueError("disruption window must be timezone-aware")
        return self


class LegSegment(_Frozen):
    origin: IataCode
    destination: IataCode
    mode: TransportMode
    departs_minute: int
    arrives_minute: int


class ShipmentOutcome(_Frozen):
    awb: AirWaybill
    service_level: ServiceLevel
    destination: IataCode
    unit_id: str | None
    path: list[str]
    released_at: datetime | None
    committed_by: datetime
    lateness_minutes: int
    penalty_usd: float
    served: bool
    customs_wait_minutes: int = 0


class VehicleRoute(_FrozenDerived):
    unit_id: str
    equipment: str
    mode: TransportMode
    stops: list[str]
    awbs: list[str]
    load_kg: int
    capacity_kg: int
    departs_at: datetime | None
    last_arrival_at: datetime | None
    legs: list[LegSegment]
    operating_cost_usd: float

    @computed_field  # type: ignore[prop-decorator]
    @property
    def utilisation(self) -> float:
        return round(self.load_kg / self.capacity_kg, 4) if self.capacity_kg else 0.0


class PlanEvaluation(_FrozenDerived):
    routes: list[VehicleRoute]
    shipments: list[ShipmentOutcome]
    operating_cost_usd: float
    sla_penalty_usd: float
    unserved_cost_usd: float
    total_lateness_minutes: int
    breached_awbs: list[str]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total_cost_usd(self) -> float:
        return round(self.operating_cost_usd + self.sla_penalty_usd + self.unserved_cost_usd, 2)


class ShipmentReroute(_Frozen):
    awb: str
    service_level: ServiceLevel
    original_path: list[str]
    rerouted_path: list[str]
    original_lateness_minutes: int
    rerouted_lateness_minutes: int
    original_penalty_usd: float
    rerouted_penalty_usd: float
    changed: bool


class RouteComparison(_Frozen):
    original_route: PlanEvaluation
    rerouted_path: PlanEvaluation
    cost_delta_usd: float = Field(description="Rerouted minus original; negative is a saving.")
    time_saved_minutes: int = Field(description="Reduction in summed SLA lateness.")
    solver_execution_ms: float
    solver_status: str
    objective_value: int
    shipments: list[ShipmentReroute]
    unroutable: dict[str, str] = Field(default_factory=dict)
