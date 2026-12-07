from __future__ import annotations

import asyncio
import itertools
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class Event:
    sequence: int
    name: str
    emitted_at: datetime
    payload: dict[str, Any]


class EventBus:
    """In-process fan-out with a replay buffer for late SSE subscribers.

    Slow consumers are dropped rather than allowed to apply back-pressure to the
    triage workflow: a dispatch console that cannot keep up reconnects and replays.
    """

    def __init__(self, replay: int = 200, queue_size: int = 500) -> None:
        self._subscribers: set[asyncio.Queue[Event | None]] = set()
        self._history: deque[Event] = deque(maxlen=replay)
        self._sequence = itertools.count(1)
        self._queue_size = queue_size

    async def publish(self, name: str, payload: dict[str, Any]) -> None:
        event = Event(next(self._sequence), name, datetime.now(UTC), payload)
        self._history.append(event)
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self._subscribers.discard(queue)
                _terminate(queue)

    def history(self, after: int = 0) -> list[Event]:
        return [e for e in self._history if e.sequence > after]

    async def subscribe(self, after: int = 0) -> AsyncIterator[Event]:
        queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)
        try:
            for event in self.history(after):
                yield event
            while True:
                pending = await queue.get()
                if pending is None:
                    return
                yield pending
        finally:
            self._subscribers.discard(queue)

    async def close(self) -> None:
        for queue in list(self._subscribers):
            _terminate(queue)
        self._subscribers.clear()


def _terminate(queue: asyncio.Queue[Event | None]) -> None:
    while not queue.empty():
        queue.get_nowait()
    queue.put_nowait(None)
