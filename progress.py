"""Live progress, sent only to the private Worker endpoint — never to the Actions log.

The payload holds counters only: no IDs, names or text. Every send is best-effort.
"""

from __future__ import annotations

import asyncio
import time

import httpx

HEARTBEAT_SEC = 8.0
MIN_GAP_SEC = 3.0  # bursts of small posts must not hammer the endpoint
SEND_TIMEOUT = 10.0


class Progress:
    def __init__(self, http: httpx.AsyncClient | None = None, base: str = "", secret: str = "", clock=time.monotonic) -> None:
        self.http = http
        self.url = f"{base}/internal/sync/progress"
        self.headers = {"Authorization": f"Bearer {secret}"}
        self.clock = clock
        self.state = "idle"
        self.pair_index = self.pair_total = 0
        self.done = self.total = self.failed = 0
        self.flood_wait_sec: int | None = None
        self.note: str | None = None
        self.bytes = 0
        self.started = clock()
        self.pair_started = clock()
        self._last_sent = float("-inf")
        self._floods = 0
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- counters

    def start_pair(self, index: int, count: int) -> None:
        self.pair_index, self.pair_total = index, count
        self.done = self.total = 0
        self.pair_started = self.clock()

    def add_bytes(self, count: int) -> None:
        self.bytes += count

    def payload(self) -> dict:
        elapsed = max(self.clock() - self.started, 1e-3)
        eta = None
        if self.done and self.total > self.done:
            eta = int((self.clock() - self.pair_started) / self.done * (self.total - self.done))
        return {
            "state": self.state,
            "done": self.done,
            "total": self.total,
            "failed": self.failed,
            "percent": min(100, self.done * 100 // self.total) if self.total else 0,
            "speed_mbps": round(self.bytes / elapsed / 1_000_000, 2),  # megabytes per second
            "eta_sec": eta,
            "pair_index": self.pair_index,
            "pair_total": self.pair_total,
            "flood_wait_sec": self.flood_wait_sec,
            "note": self.note,
        }

    # ---------------------------------------------------------------- sending

    async def send(self, force: bool = False) -> None:
        if self.http is None:
            return
        async with self._lock:  # keeps updates in order
            if not force and self.clock() - self._last_sent < MIN_GAP_SEC:
                return
            self._last_sent = self.clock()
            try:
                await self.http.post(self.url, headers=self.headers, json=self.payload(), timeout=SEND_TIMEOUT)
            except Exception:  # noqa: BLE001 — status must never break or delay the sync
                pass

    async def flood(self, seconds: int | None) -> None:
        """Counts concurrent waits (download and upload workers may be waiting together)."""
        self._floods = max(0, self._floods + (1 if seconds is not None else -1))
        if seconds is not None:
            self.state, self.flood_wait_sec = "flood_wait", int(seconds)
            await self.send(force=True)
        elif not self._floods:
            self.state, self.flood_wait_sec = "running", None
            await self.send(force=True)

    async def begin(self) -> None:
        self.state = "running"
        self.started = self.clock()
        await self.send(force=True)
        if self.http is not None:
            self._task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SEC)
            await self.send()

    async def finish(self, state: str, note: str | None = None) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self.state, self.note, self.flood_wait_sec = state, note, None
        await self.send(force=True)
