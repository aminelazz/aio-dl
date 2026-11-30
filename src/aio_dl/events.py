"""Async event bus for progress updates and lifecycle notifications."""

from __future__ import annotations

import asyncio
import inspect
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

EventCallback = Callable[[str, Any], Awaitable[None] | None]


class EventBus:
    """Lightweight async publish-subscribe event dispatcher."""

    def __init__(self) -> None:
        self._subscribers: dict[str, list[EventCallback]] = defaultdict(list)
        self._wildcard_subscribers: list[EventCallback] = []

    def subscribe(self, event_type: str, callback: EventCallback) -> None:
        """Subscribe a callback to a specific event name (e.g. 'dl.on_progress')."""
        if callback not in self._subscribers[event_type]:
            self._subscribers[event_type].append(callback)

    def subscribe_all(self, callback: EventCallback) -> None:
        """Subscribe a callback to receive every event emitted on the bus."""
        if callback not in self._wildcard_subscribers:
            self._wildcard_subscribers.append(callback)

    def unsubscribe(self, callback: EventCallback, event_type: str | None = None) -> None:
        """Remove a callback from a specific event or all events."""
        if event_type is None:
            if callback in self._wildcard_subscribers:
                self._wildcard_subscribers.remove(callback)
            for listeners in self._subscribers.values():
                if callback in listeners:
                    listeners.remove(callback)
        else:
            listeners = self._subscribers.get(event_type, [])
            if callback in listeners:
                listeners.remove(callback)

    async def emit(self, event_type: str, payload: Any) -> None:
        """Dispatch an event to all matching and wildcard subscribers."""
        targets = list(self._subscribers.get(event_type, [])) + list(self._wildcard_subscribers)
        if not targets:
            return

        async def _invoke(cb: EventCallback) -> None:
            try:
                result = cb(event_type, payload)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                # Subscriber errors must never crash download workers.
                return

        await asyncio.gather(*(_invoke(cb) for cb in targets))
