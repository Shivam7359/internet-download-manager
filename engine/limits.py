"""Per-host adaptive concurrency policy; persistence delegated to core."""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class HostPolicy:
    host: str
    max_connections: int
    cooldown_until: float = 0.0  # Epoch seconds; persist in core's host_limits


class HostLimiter:
    def __init__(self, policy: HostPolicy, *, cap: int = 16) -> None:
        self.host = policy.host
        self.cap = max(1, cap)
        self.limit = min(self.cap, max(1, policy.max_connections))
        self.cooldown_until = policy.cooldown_until
        self._active = 0
        self._lock = asyncio.Condition()
        self._successes = 0

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                delay = self.cooldown_until - time.time()
                if delay <= 0 and self._active < self.limit:
                    self._active += 1
                    return
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._lock.wait(), timeout=min(delay, 1))
                    except TimeoutError:
                        pass
                else:
                    await self._lock.wait()

    async def release(self) -> None:
        async with self._lock:
            self._active -= 1
            self._lock.notify_all()

    async def penalize(self, *, retry_after: float | None = None) -> HostPolicy:
        async with self._lock:
            self.limit = max(1, self.limit // 2)
            self._successes = 0
            wait = max(1.0, min(120.0, retry_after or 2.0))
            self.cooldown_until = max(self.cooldown_until, time.time() + wait)
            self._lock.notify_all()
            return self.snapshot()

    async def reward(self) -> HostPolicy | None:
        async with self._lock:
            self._successes += 1
            if self._successes < 8 or self.limit == self.cap:
                return None
            self.limit += 1
            self._successes = 0
            self._lock.notify_all()
            return self.snapshot()

    def snapshot(self) -> HostPolicy:
        return HostPolicy(self.host, self.limit, self.cooldown_until)


def host_key(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("HTTP(S) URL required")
    return f"{parsed.scheme}://{parsed.hostname.lower()}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"


def retry_delay(attempt: int, *, retry_after: float | None = None) -> float:
    if retry_after is not None:
        return min(120.0, max(0.0, retry_after))
    return min(30.0, 0.4 * (2 ** attempt)) + random.uniform(0, 0.2)
