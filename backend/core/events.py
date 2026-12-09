"""In-process async event bus for SSE streaming and internal listeners."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

SSE_EVENT_TYPES: tuple[str, ...] = (
    "probe.completed",
    "product.stock_changed",
    "browser.health_changed",
    "order.updated",
    "event.created",
    "heartbeat",
)

ListenerCallback = Callable[["SSEEvent"], Awaitable[None] | None]


@dataclass(slots=True, frozen=True)
class SSEEvent:
    """Single broadcast event delivered to SSE subscribers and internal listeners."""

    event: str
    data: dict[str, Any]
    id: str
    ts: int

    def format_sse(self) -> str:
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        return f"id: {self.id}\nevent: {self.event}\ndata: {payload}\n\n"


@dataclass(slots=True, eq=False)
class _Subscriber:
    queue: asyncio.Queue[SSEEvent]
    event_types: set[str] | None = None


class AsyncEventBus:
    """Fan-out async event bus supporting multiple SSE subscriber queues + callbacks."""

    def __init__(self, *, max_queue_size: int = 256) -> None:
        self._max_queue_size = max(1, max_queue_size)
        self._seq = 0
        self._subscribers: set[_Subscriber] = set()
        self._listeners: dict[str, list[ListenerCallback]] = defaultdict(list)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _next_id(self) -> str:
        self._seq += 1
        return str(self._seq)

    def on(self, event_type: str, callback: ListenerCallback) -> Callable[[], None]:
        """Register an internal listener for a specific event_type or '*' wildcard."""
        self._listeners[event_type].append(callback)

        def _unsubscribe() -> None:
            self.off(event_type, callback)

        return _unsubscribe

    def off(self, event_type: str, callback: ListenerCallback) -> None:
        callbacks = self._listeners.get(event_type)
        if callbacks and callback in callbacks:
            callbacks.remove(callback)

    async def publish(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
    ) -> SSEEvent:
        """Broadcast an event to all matching SSE subscriber queues and listeners."""
        now_ts = int(time.time())
        payload = dict(data) if data is not None else {}
        payload.setdefault("ts", now_ts)
        evt = SSEEvent(
            event=event_type,
            data=payload,
            id=self._next_id(),
            ts=now_ts,
        )

        # 1. Push non-blockingly into SSE subscriber queues (drop oldest on overflow)
        for sub in list(self._subscribers):
            if sub.event_types is not None and event_type not in sub.event_types:
                continue
            if sub.queue.full():
                try:
                    sub.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                sub.queue.put_nowait(evt)
            except asyncio.QueueFull:
                pass

        # 2. Invoke internal listeners (exact match + '*' wildcard)
        callbacks = [
            *self._listeners.get(event_type, ()),
            *self._listeners.get("*", ()),
        ]
        for cb in callbacks:
            try:
                res = cb(evt)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("Unhandled error in event listener for %s", event_type)

        return evt

    # Alias for convenience
    emit = publish

    @asynccontextmanager
    async def subscribe(
        self,
        event_types: set[str] | None = None,
    ) -> AsyncIterator[asyncio.Queue[SSEEvent]]:
        """Context manager yielding an asyncio.Queue for a single SSE subscriber."""
        queue: asyncio.Queue[SSEEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        sub = _Subscriber(
            queue=queue,
            event_types=set(event_types) if event_types is not None else None,
        )
        self._subscribers.add(sub)
        try:
            yield queue
        finally:
            self._subscribers.discard(sub)

    async def stream(
        self,
        *,
        heartbeat_interval_s: float = 15.0,
        event_types: set[str] | None = None,
    ) -> AsyncIterator[SSEEvent]:
        """Async generator yielding SSEEvents and automatic periodic heartbeats."""
        async with self.subscribe(event_types=event_types) as queue:
            while True:
                try:
                    evt = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval_s)
                    yield evt
                except TimeoutError:
                    now_ts = int(time.time())
                    yield SSEEvent(
                        event="heartbeat",
                        data={"ts": now_ts},
                        id=self._next_id(),
                        ts=now_ts,
                    )
