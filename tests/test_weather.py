from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import respx

from engine.domain.models import DisruptionKind
from engine.domain.reference import HUBS
from engine.ingestion.cache import MemoryTtlCache
from engine.ingestion.weather import (
    HubTelemetry,
    TelemetrySource,
    WeatherClient,
    climatology_sample,
    disruption_from_telemetry,
)

BASE = "https://owm.test/data/2.5"
NOW = datetime(2026, 12, 8, 3, 0, tzinfo=UTC)


def _owm(
    visibility: int, code: int = 741, main: str = "Fog", wind: float = 3.0
) -> dict[str, object]:
    return {
        "weather": [{"id": code, "main": main, "description": main.lower()}],
        "main": {"temp": 1.5},
        "wind": {"speed": wind},
        "visibility": visibility,
        "dt": int(NOW.timestamp()),
    }


def _client(cache: MemoryTtlCache, key: str | None = "k") -> WeatherClient:
    return WeatherClient(cache, key, BASE, ttl_seconds=600, timeout_seconds=1.0)


@respx.mock
async def test_live_observation_is_cached() -> None:
    route = respx.get(f"{BASE}/weather").mock(return_value=httpx.Response(200, json=_owm(120)))
    client = _client(MemoryTtlCache())
    first = await client.observe(HUBS["LEJ"], NOW)
    second = await client.observe(HUBS["LEJ"], NOW)
    await client.close()

    assert route.call_count == 1
    assert first == second
    assert first.source is TelemetrySource.OPENWEATHERMAP
    assert first.visibility_m == 120
    assert route.calls[0].request.url.params["units"] == "metric"


@respx.mock
@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(200, json={"unexpected": True})],
)
async def test_degrades_to_climatology(response: httpx.Response) -> None:
    respx.get(f"{BASE}/weather").mock(return_value=response)
    client = _client(MemoryTtlCache())
    observation = await client.observe(HUBS["FRA"], NOW)
    await client.close()
    assert observation.source is TelemetrySource.CLIMATOLOGY


@respx.mock
async def test_degrades_on_transport_error() -> None:
    respx.get(f"{BASE}/weather").mock(side_effect=httpx.ConnectError("offline"))
    client = _client(MemoryTtlCache())
    observation = await client.observe(HUBS["DEL"], NOW)
    await client.close()
    assert observation.source is TelemetrySource.CLIMATOLOGY


async def test_without_key_never_calls_network() -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{BASE}/weather")
        client = _client(MemoryTtlCache(), key=None)
        observation = await client.observe(HUBS["SIN"], NOW)
        await client.close()
    assert not route.called
    assert observation.source is TelemetrySource.CLIMATOLOGY


async def test_memory_cache_expiry() -> None:
    cache = MemoryTtlCache()
    await cache.set("a", "1", ttl_seconds=0)
    await cache.set("b", "2", ttl_seconds=60)
    assert await cache.get("a") is None
    assert await cache.get("b") == "2"


def test_climatology_is_deterministic() -> None:
    assert climatology_sample(HUBS["LEJ"], NOW) == climatology_sample(HUBS["LEJ"], NOW)
    samples = {climatology_sample(HUBS["DEL"], NOW.replace(day=d)).condition for d in range(1, 29)}
    assert "Fog" in samples


def _telemetry(visibility: int, code: int = 800, wind: float = 3.0) -> HubTelemetry:
    return HubTelemetry(
        hub="LEJ",
        observed_at=NOW,
        visibility_m=visibility,
        wind_speed_mps=wind,
        temperature_c=1.0,
        condition_code=code,
        condition="x",
        source=TelemetrySource.OPENWEATHERMAP,
    )


@pytest.mark.parametrize(
    ("telemetry", "kind", "closes"),
    [
        (_telemetry(100), DisruptionKind.FOG, True),
        (_telemetry(400), DisruptionKind.FOG, False),
        (_telemetry(8000, code=211), DisruptionKind.GROUND_STOP, True),
        (_telemetry(9999, wind=21.0), DisruptionKind.HUB_CONGESTION, False),
    ],
)
def test_telemetry_thresholds(telemetry: HubTelemetry, kind: DisruptionKind, closes: bool) -> None:
    disruption = disruption_from_telemetry(telemetry)
    assert disruption is not None
    assert disruption.kind is kind
    assert disruption.closes_hub is closes


def test_benign_weather_produces_no_restriction() -> None:
    assert disruption_from_telemetry(_telemetry(9999)) is None


def test_lvp_dwell_scales_with_visibility() -> None:
    thick = disruption_from_telemetry(_telemetry(200))
    thin = disruption_from_telemetry(_telemetry(500))
    assert thick is not None
    assert thin is not None
    assert thick.added_dwell_minutes > thin.added_dwell_minutes
