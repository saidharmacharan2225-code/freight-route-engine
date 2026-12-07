from __future__ import annotations

from collections import OrderedDict
from typing import Protocol

import asyncpg

from engine.agent.models import IncidentReport

_SCHEMA = """
CREATE TABLE IF NOT EXISTS incident_report (
    incident_id   TEXT PRIMARY KEY,
    created_at    TIMESTAMPTZ NOT NULL,
    decision      TEXT NOT NULL,
    severity      TEXT NOT NULL,
    cost_delta    NUMERIC(14, 2),
    report        JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS incident_report_created_at_idx
    ON incident_report (created_at DESC);
"""


class IncidentRepository(Protocol):
    async def save(self, report: IncidentReport) -> None: ...

    async def get(self, incident_id: str) -> IncidentReport | None: ...

    async def recent(self, limit: int) -> list[IncidentReport]: ...

    async def close(self) -> None: ...


class MemoryIncidentRepository:
    def __init__(self, capacity: int = 500) -> None:
        self._reports: OrderedDict[str, IncidentReport] = OrderedDict()
        self._capacity = capacity

    async def save(self, report: IncidentReport) -> None:
        self._reports[report.incident_id] = report
        self._reports.move_to_end(report.incident_id)
        while len(self._reports) > self._capacity:
            self._reports.popitem(last=False)

    async def get(self, incident_id: str) -> IncidentReport | None:
        return self._reports.get(incident_id)

    async def recent(self, limit: int) -> list[IncidentReport]:
        return list(reversed(self._reports.values()))[:limit]

    async def close(self) -> None:
        self._reports.clear()


class PostgresIncidentRepository:
    """Append-only incident ledger; the JSONB report is the audit record of record."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> PostgresIncidentRepository:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5)
        async with pool.acquire() as connection:
            await connection.execute(_SCHEMA)
        return cls(pool)

    async def save(self, report: IncidentReport) -> None:
        async with self._pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO incident_report
                    (incident_id, created_at, decision, severity, cost_delta, report)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                ON CONFLICT (incident_id) DO UPDATE SET report = EXCLUDED.report
                """,
                report.incident_id,
                report.created_at,
                report.decision.value,
                report.severity.level.value,
                report.comparison.cost_delta_usd if report.comparison else None,
                report.model_dump_json(),
            )

    async def get(self, incident_id: str) -> IncidentReport | None:
        async with self._pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT report::text AS report FROM incident_report WHERE incident_id = $1",
                incident_id,
            )
        return IncidentReport.model_validate_json(row["report"]) if row else None

    async def recent(self, limit: int) -> list[IncidentReport]:
        async with self._pool.acquire() as connection:
            rows = await connection.fetch(
                "SELECT report::text AS report FROM incident_report "
                "ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [IncidentReport.model_validate_json(r["report"]) for r in rows]

    async def close(self) -> None:
        await self._pool.close()
