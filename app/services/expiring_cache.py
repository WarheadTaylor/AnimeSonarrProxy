"""In-memory cache that survives failed refreshes, for Sonarr and Radarr data."""

import asyncio
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any, Awaitable, Callable, Dict, Hashable, Optional

from app.config import settings

logger = logging.getLogger(__name__)

# Seconds to keep using old data after a failed refresh before trying again.
FAILED_REFRESH_DELAY = 60.0


@dataclass
class _Entry:
    """A cached value and when it was fetched."""

    value: Any
    fetched_at: float
    retry_at: float = 0.0  # Set after a failed refresh


class ExpiringCache:
    """Cache whose entries expire after CACHE_TTL seconds.

    Concurrent callers share one fetch per key. A failed fetch is never cached:
    the old value stays in use if there is one.
    """

    def __init__(self, name: str):
        self._name = name
        self._entries: Dict[Hashable, _Entry] = {}
        self._in_flight: Dict[Hashable, asyncio.Task] = {}

    async def get(
        self,
        key: Hashable,
        fetch: Callable[[], Awaitable[Any]],
        newer_than: Optional[float] = None,
    ) -> Any:
        """
        Return the cached value, fetching it when missing or too old.

        Args:
            key: Cache key
            fetch: Returns the value, or None if it does not exist. Must raise on
                failure so that an outage is not mistaken for a missing value.
            newer_than: Accept only a value fetched at or after this monotonic
                time, instead of applying CACHE_TTL

        Returns:
            The value, or None if it does not exist or could not be fetched
        """
        entry = self._entries.get(key)
        if entry:
            now = monotonic()
            if newer_than is None:
                usable = now - entry.fetched_at < settings.CACHE_TTL
            else:
                usable = entry.fetched_at >= newer_than
            if usable or now < entry.retry_at:
                return entry.value

        task = self._in_flight.get(key)
        if task is None:
            task = asyncio.create_task(self._refresh(key, fetch))
            self._in_flight[key] = task
            task.add_done_callback(lambda _: self._in_flight.pop(key, None))
        # One cancelled caller must not cancel the fetch for the others.
        return await asyncio.shield(task)

    def put(self, key: Hashable, value: Any) -> None:
        """Store a value that was just fetched."""
        self._entries[key] = _Entry(value, monotonic())

    def clear(self) -> None:
        """Remove all entries."""
        self._entries.clear()

    async def _refresh(self, key: Hashable, fetch: Callable[[], Awaitable[Any]]) -> Any:
        """Fetch and store a value, falling back to the old one on failure."""
        try:
            value = await fetch()
        except Exception as e:
            entry = self._entries.get(key)
            logger.error(
                f"Failed to fetch {self._name} {key}"
                f"{', using old data' if entry else ''}: {e!r}"
            )
            if entry is None:
                return None
            entry.retry_at = monotonic() + FAILED_REFRESH_DELAY
            return entry.value

        if value is None:
            self._entries.pop(key, None)
        else:
            self.put(key, value)
        return value
