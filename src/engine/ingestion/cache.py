from __future__ import annotations

import time
from typing import Protocol

import redis.asyncio as aioredis


class TtlCache(Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...

    async def close(self) -> None: ...


class MemoryTtlCache:
    def __init__(self, max_entries: int = 4096) -> None:
        self._entries: dict[str, tuple[float, str]] = {}
        self._max_entries = max_entries

    async def get(self, key: str) -> str | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires, value = entry
        if expires <= time.monotonic():
            del self._entries[key]
            return None
        return value

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        if len(self._entries) >= self._max_entries:
            now = time.monotonic()
            self._entries = {k: v for k, v in self._entries.items() if v[0] > now}
            if len(self._entries) >= self._max_entries:
                oldest = min(self._entries, key=lambda k: self._entries[k][0])
                del self._entries[oldest]
        self._entries[key] = (time.monotonic() + ttl_seconds, value)

    async def close(self) -> None:
        self._entries.clear()


class RedisTtlCache:
    """Shared cache so horizontally scaled API replicas spend one weather call per hub."""

    def __init__(self, url: str, namespace: str = "fre") -> None:
        self._client: aioredis.Redis = aioredis.from_url(url, decode_responses=True)
        self._namespace = namespace

    async def get(self, key: str) -> str | None:
        value = await self._client.get(f"{self._namespace}:{key}")
        return value if isinstance(value, str) else None

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        await self._client.set(f"{self._namespace}:{key}", value, ex=ttl_seconds)

    async def close(self) -> None:
        await self._client.aclose()
