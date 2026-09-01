"""In-process event fan-out used by SSE and audit integration."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class RuntimeEvent(BaseModel):
    """Public runtime event."""

    event_id: UUID = Field(default_factory=uuid4)
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    request_id: UUID | None = None
    action_id: UUID | None = None
    device_id: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class EventBus:
    """Bounded, best-effort broadcast bus for live observers."""

    def __init__(self, queue_size: int = 256) -> None:
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[RuntimeEvent]] = set()
        self._lock = asyncio.Lock()

    async def publish(
        self,
        event_type: str,
        payload: Mapping[str, object] | None = None,
        *,
        request_id: UUID | None = None,
        action_id: UUID | None = None,
        device_id: str | None = None,
    ) -> RuntimeEvent:
        """Publish an event without allowing a slow observer to block control."""

        event = RuntimeEvent(
            event_type=event_type,
            payload=dict(payload or {}),
            request_id=request_id,
            action_id=action_id,
            device_id=device_id,
        )
        async with self._lock:
            subscribers = tuple(self._subscribers)
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)
        return event

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[RuntimeEvent]]:
        """Register and cleanly remove a bounded subscriber queue."""

        queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue(self._queue_size)
        async with self._lock:
            self._subscribers.add(queue)
        try:
            yield queue
        finally:
            async with self._lock:
                self._subscribers.discard(queue)
