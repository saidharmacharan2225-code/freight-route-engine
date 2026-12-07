from __future__ import annotations

import hashlib
import logging
import math
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from engine.domain.models import DisruptionKind, Hub, HubDisruption
from engine.ingestion.cache import TtlCache

logger = logging.getLogger(__name__)


class TelemetrySource(StrEnum):
    OPENWEATHERMAP = "openweathermap"
    CLIMATOLOGY = "climatology"


class HubTelemetry(BaseModel):
    model_config = ConfigDict(frozen=True)

    hub: str
    observed_at: datetime
    visibility_m: int = Field(ge=0)
    wind_speed_mps: float = Field(ge=0)
    wind_gust_mps: float | None = None
    temperature_c: float
    condition_code: int
    condition: str
    source: TelemetrySource


class _OwmWeather(BaseModel):
    id: int
    main: str


class _OwmMain(BaseModel):
    temp: float


class _OwmWind(BaseModel):
    speed: float = 0.0
    gust: float | None = None


class _OwmCurrent(BaseModel):
    weather: list[_OwmWeather]
    main: _OwmMain
    wind: _OwmWind = _OwmWind()
    visibility: int = 10_000
    dt: int


# Monthly radiation/advection fog frequency (share of night hours below 1000 m) and
# convective activity, from long-run METAR climatology at each station.
_FOG_FREQUENCY: dict[str, tuple[float, ...]] = {
    "LEJ": (0.16, 0.12, 0.08, 0.04, 0.03, 0.03, 0.03, 0.05, 0.09, 0.15, 0.19, 0.18),
    "FRA": (0.12, 0.09, 0.06, 0.03, 0.02, 0.02, 0.02, 0.03, 0.07, 0.12, 0.15, 0.14),
    "CGN": (0.11, 0.09, 0.06, 0.03, 0.02, 0.02, 0.02, 0.03, 0.06, 0.11, 0.13, 0.13),
    "DXB": (0.06, 0.05, 0.03, 0.02, 0.01, 0.01, 0.01, 0.02, 0.04, 0.05, 0.06, 0.07),
    "DEL": (0.30, 0.15, 0.04, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.03, 0.12, 0.28),
    "BOM": (0.02, 0.02, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.02, 0.02),
    "BLR": (0.05, 0.03, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.02, 0.03, 0.05, 0.06),
    "SIN": (0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00),
    "HKG": (0.03, 0.06, 0.08, 0.07, 0.02, 0.01, 0.01, 0.01, 0.01, 0.01, 0.01, 0.02),
}
_THUNDERSTORM_FREQUENCY: dict[str, tuple[float, ...]] = {
    "SIN": (0.06, 0.05, 0.08, 0.12, 0.12, 0.08, 0.08, 0.08, 0.09, 0.11, 0.13, 0.09),
    "BOM": (0.00, 0.00, 0.00, 0.01, 0.04, 0.10, 0.06, 0.05, 0.07, 0.04, 0.01, 0.00),
    "HKG": (0.00, 0.01, 0.02, 0.05, 0.08, 0.10, 0.10, 0.10, 0.06, 0.02, 0.00, 0.00),
}

LVP_VISIBILITY_M = 550
CLOSURE_VISIBILITY_M = 150
CROSSWIND_LIMIT_MPS = 17.0


def _unit_noise(*parts: str) -> float:
    digest = hashlib.blake2b("|".join(parts).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def climatology_sample(hub: Hub, at: datetime) -> HubTelemetry:
    """Deterministic synthetic observation for ``hub`` at the top of the hour of ``at``.

    Fog only forms in local night hours (21:00-09:00 approximated from longitude);
    the same hub and hour always yield the same observation so replays are stable.
    """
    hour = at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    local_hour = (hour.hour + round(hub.longitude / 15)) % 24
    month = hour.month - 1
    key = (hub.iata, hour.isoformat())
    night = local_hour >= 21 or local_hour < 9
    fog_p = _FOG_FREQUENCY.get(hub.iata, (0.02,) * 12)[month] * (2.0 if night else 0.2)
    storm_p = _THUNDERSTORM_FREQUENCY.get(hub.iata, (0.01,) * 12)[month]
    roll = _unit_noise(*key, "weather")
    wind = 2.0 + 9.0 * _unit_noise(*key, "wind")
    seasonal = math.cos((month - 6) / 12 * 2 * math.pi)
    temperature = round(12 + 14 * seasonal - abs(hub.latitude) * 0.2, 1)
    if roll < fog_p:
        visibility = int(80 + 900 * (roll / fog_p))
        code, condition = 741, "Fog"
    elif roll < fog_p + storm_p:
        visibility = 4_000
        wind += 8.0
        code, condition = 211, "Thunderstorm"
    else:
        visibility = 10_000
        code, condition = 800, "Clear"
    return HubTelemetry(
        hub=hub.iata,
        observed_at=hour,
        visibility_m=visibility,
        wind_speed_mps=round(wind, 1),
        wind_gust_mps=round(wind * 1.4, 1),
        temperature_c=temperature,
        condition_code=code,
        condition=condition,
        source=TelemetrySource.CLIMATOLOGY,
    )


class WeatherClient:
    """OpenWeatherMap current conditions with TTL caching and climatology fallback.

    Without an API key, on transport errors, non-2xx responses or malformed payloads
    the client degrades to deterministic climatology rather than failing triage.
    """

    def __init__(
        self,
        cache: TtlCache,
        api_key: str | None,
        base_url: str,
        ttl_seconds: int,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cache = cache
        self._api_key = api_key
        self._ttl = ttl_seconds
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_seconds, transport=transport
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def observe(self, hub: Hub, now: datetime | None = None) -> HubTelemetry:
        moment = now or datetime.now(UTC)
        if self._api_key is None:
            return climatology_sample(hub, moment)
        cache_key = f"wx:{hub.iata}"
        cached = await self._cache.get(cache_key)
        if cached is not None:
            try:
                return HubTelemetry.model_validate_json(cached)
            except ValidationError:
                logger.warning("discarding malformed cache entry for %s", hub.iata)
        try:
            response = await self._http.get(
                "/weather",
                params={
                    "lat": hub.latitude,
                    "lon": hub.longitude,
                    "appid": self._api_key,
                    "units": "metric",
                },
            )
            response.raise_for_status()
            payload = _OwmCurrent.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as exc:
            logger.warning(
                "weather feed unavailable for %s (%s); using climatology",
                hub.iata,
                type(exc).__name__,
            )
            return climatology_sample(hub, moment)
        primary = payload.weather[0] if payload.weather else _OwmWeather(id=800, main="Clear")
        telemetry = HubTelemetry(
            hub=hub.iata,
            observed_at=datetime.fromtimestamp(payload.dt, UTC),
            visibility_m=payload.visibility,
            wind_speed_mps=payload.wind.speed,
            wind_gust_mps=payload.wind.gust,
            temperature_c=payload.main.temp,
            condition_code=primary.id,
            condition=primary.main,
            source=TelemetrySource.OPENWEATHERMAP,
        )
        await self._cache.set(cache_key, telemetry.model_dump_json(), self._ttl)
        return telemetry


def disruption_from_telemetry(
    telemetry: HubTelemetry, window_hours: int = 4
) -> HubDisruption | None:
    """Translate an observation into an operational restriction.

    * visibility below 150 m: below CAT IIIb minima for the freighter fleet, so flight
      operations close for the window;
    * visibility below 550 m: low-visibility procedures, reduced arrival rate modelled
      as dwell that scales with how far below the LVP threshold the RVR sits;
    * thunderstorm codes (2xx): ramp closure for lightning, a ground stop for all modes;
    * sustained wind or gusts above the crosswind limit: holding and spacing delays.
    """
    start = telemetry.observed_at
    end = start + timedelta(hours=window_hours)
    tag = f"WX-{telemetry.hub}-{start:%Y%m%d%H}"
    if telemetry.visibility_m < CLOSURE_VISIBILITY_M:
        return HubDisruption(
            disruption_id=tag,
            hub=telemetry.hub,
            kind=DisruptionKind.FOG,
            starts_at=start,
            ends_at=end,
            closes_hub=True,
            added_dwell_minutes=45,
            visibility_m=telemetry.visibility_m,
            source=telemetry.source.value,
            narrative=f"RVR {telemetry.visibility_m} m below CAT IIIb minima",
        )
    if telemetry.visibility_m < LVP_VISIBILITY_M:
        severity = 1 - telemetry.visibility_m / LVP_VISIBILITY_M
        return HubDisruption(
            disruption_id=tag,
            hub=telemetry.hub,
            kind=DisruptionKind.FOG,
            starts_at=start,
            ends_at=end,
            added_dwell_minutes=round(30 + 150 * severity),
            visibility_m=telemetry.visibility_m,
            source=telemetry.source.value,
            narrative=f"low-visibility procedures, RVR {telemetry.visibility_m} m",
        )
    if 200 <= telemetry.condition_code < 300:
        return HubDisruption(
            disruption_id=tag,
            hub=telemetry.hub,
            kind=DisruptionKind.GROUND_STOP,
            starts_at=start,
            ends_at=start + timedelta(hours=2),
            closes_hub=True,
            source=telemetry.source.value,
            narrative="lightning within 5 NM, ramp closed",
        )
    wind = max(telemetry.wind_speed_mps, telemetry.wind_gust_mps or 0.0)
    if wind > CROSSWIND_LIMIT_MPS:
        return HubDisruption(
            disruption_id=tag,
            hub=telemetry.hub,
            kind=DisruptionKind.HUB_CONGESTION,
            starts_at=start,
            ends_at=end,
            added_dwell_minutes=60,
            source=telemetry.source.value,
            narrative=f"wind {wind:.0f} m/s, increased spacing",
        )
    return None
