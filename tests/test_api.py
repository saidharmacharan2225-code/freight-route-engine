from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from engine.api.app import create_app
from engine.config import Settings
from engine.events import EventBus
from engine.runtime import build_runtime
from tests.conftest import EPOCH


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        anthropic_api_key=None,
        openweather_api_key=None,
        redis_url=None,
        database_url=None,
        telemetry_tick_seconds=0.2,
    )
    runtime = asyncio.run(
        build_runtime(settings, epoch=EPOCH, shipments=24, seed=5, time_limit_seconds=0.5)
    )
    with TestClient(create_app(settings, runtime)) as test_client:
        yield test_client


def test_health_reports_degraded_adapters(client: TestClient) -> None:
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["brief_writer"] == "rule-engine"
    assert body["weather_source"] == "climatology"
    assert body["incident_store"] == "memory"


def test_network_and_plan(client: TestClient) -> None:
    network = client.get("/api/network").json()
    assert {h["iata"] for h in network["hubs"]} >= {"LEJ", "FRA", "DXB", "BOM", "BLR", "SIN"}
    plan = client.get("/api/plan").json()
    assert len(plan["manifest"]) == 24
    assert plan["evaluation"]["routes"]
    assert plan["evaluation"]["total_cost_usd"] > 0


def test_scenario_injection_produces_comparison(client: TestClient) -> None:
    scenarios = {s["key"] for s in client.get("/api/scenarios").json()}
    assert "dxb-airspace-closure" in scenarios

    response = client.post("/api/scenarios/dxb-airspace-closure/inject")
    assert response.status_code == 200
    report = response.json()
    assert report["incident_id"].startswith("INC-")
    assert report["decision"] in {"REROUTE", "ESCALATE", "HOLD"}
    if report["decision"] != "HOLD":
        comparison = report["comparison"]
        for key in (
            "original_route",
            "rerouted_path",
            "cost_delta_usd",
            "time_saved_minutes",
            "solver_execution_ms",
        ):
            assert key in comparison

    listed = client.get("/api/incidents").json()
    assert listed[0]["incident_id"] == report["incident_id"]
    fetched = client.get(f"/api/incidents/{report['incident_id']}").json()
    assert fetched["brief"] == report["brief"]

    accept = client.post(f"/api/incidents/{report['incident_id']}/accept")
    assert accept.status_code == (200 if report["decision"] == "REROUTE" else 409)


def test_custom_disruption_validation(client: TestClient) -> None:
    bad_hub = client.post(
        "/api/disruptions",
        json={
            "hub": "ZZZ",
            "kind": "FOG",
            "duration_hours": 2,
        },
    )
    assert bad_hub.status_code == 422
    bad_code = client.post(
        "/api/disruptions",
        json={
            "hub": "lej",
            "kind": "FOG",
            "duration_hours": 2,
        },
    )
    assert bad_code.status_code == 422
    extra = client.post(
        "/api/disruptions",
        json={
            "hub": "LEJ",
            "kind": "FOG",
            "duration_hours": 2,
            "severity": "high",
        },
    )
    assert extra.status_code == 422


def test_custom_disruption_runs_triage(client: TestClient) -> None:
    response = client.post(
        "/api/disruptions",
        json={
            "hub": "BOM",
            "kind": "CUSTOMS_HOLD",
            "duration_hours": 30,
            "clearance_delay_minutes": 600,
            "narrative": "EDI outage",
        },
    )
    assert response.status_code == 200
    assert response.json()["disruptions"][0]["hub"] == "BOM"


def test_unknown_resources(client: TestClient) -> None:
    assert client.post("/api/scenarios/nope/inject").status_code == 404
    assert client.get("/api/incidents/INC-NOPE").status_code == 404
    assert client.post("/api/incidents/INC-NOPE/accept").status_code == 409


def test_telemetry_feed_and_autopilot_toggle(client: TestClient) -> None:
    client.post("/api/telemetry/autopilot", json={"enabled": False})
    body = client.get("/api/telemetry").json()
    assert body["autopilot"] is False
    toggled = client.post("/api/telemetry/autopilot", json={"enabled": True}).json()
    assert toggled["autopilot"] is True
    client.post("/api/telemetry/autopilot", json={"enabled": False})


async def _collect(bus: EventBus, count: int, after: int = 0) -> list[str]:
    names: list[str] = []
    stream: AsyncIterator[object] = bus.subscribe(after)
    async for event in stream:
        names.append(event.name)  # type: ignore[attr-defined]
        if len(names) == count:
            break
    return names


async def test_event_bus_replays_and_streams() -> None:
    bus = EventBus(replay=10)
    await bus.publish("a", {})
    await bus.publish("b", {})
    consumer = asyncio.create_task(_collect(bus, 3))
    await asyncio.sleep(0)
    await bus.publish("c", {})
    assert await asyncio.wait_for(consumer, timeout=1) == ["a", "b", "c"]
    assert [e.name for e in bus.history(after=1)] == ["b", "c"]


async def test_sse_stream_over_live_server() -> None:
    settings = Settings(_env_file=None, telemetry_tick_seconds=0.1)  # type: ignore[call-arg]
    runtime = await build_runtime(
        settings, epoch=EPOCH, shipments=8, seed=2, time_limit_seconds=0.3
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings, runtime), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    serving = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        received: list[str] = []
        async with (
            httpx.AsyncClient(trust_env=False, timeout=10) as http,
            http.stream("GET", f"http://127.0.0.1:{port}/api/events") as response,
        ):
            assert response.headers["content-type"].startswith("text/event-stream")
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    received.append(line.removeprefix("event:").strip())
                if len(received) == 2:
                    break
        assert received == ["telemetry.tick", "telemetry.tick"]
    finally:
        server.should_exit = True
        await serving
