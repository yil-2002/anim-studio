"""Parallel download/upload helpers for Telethon.

* 512 KB chunks (Telegram's maximum part size).
* 4-8 concurrent part requests per file (scaled by file size).
* Large files use several MTProto connections (Telegram throttles each one), with a
  fall back to the single main connection if extra ones cannot be used.
* Every part request goes through ``retry_call``, so one bad part never restarts the file.

Nothing in this module logs; callers decide what (anonymous) output to print.
"""

from __future__ import annotations

import asyncio
import math
import os
from typing import Callable

import aiofiles
from telethon import TelegramClient, errors, helpers, utils
from telethon.tl import types
from telethon.network import MTProtoSender
from telethon.tl.functions.upload import GetFileRequest, SaveBigFilePartRequest, SaveFilePartRequest

from retry import FATAL, MAX_FLOOD_RETRIES, MAX_FLOOD_WAIT, flood_sleep, retry_call

CHUNK_SIZE = 512 * 1024
MIN_CONNECTIONS = 4
MAX_CONNECTIONS = 8
BIG_FILE_THRESHOLD = 10 * 1024 * 1024
# Extra TCP connections per data centre for large files (0 disables).
SENDERS = 4


def pick_connections(size: int) -> int:
    """4 workers for small files, up to 8 for large ones."""
    if size <= 0:
        return MIN_CONNECTIONS
    by_size = MIN_CONNECTIONS + int(size // (100 * 1024 * 1024))
    return max(MIN_CONNECTIONS, min(MAX_CONNECTIONS, by_size))


class SenderPool:
    """Extra connections sharing one auth key per DC. Uses Telethon internals, hence the pinned version."""

    def __init__(self, client: TelegramClient, size: int = SENDERS) -> None:
        self.client = client
        self.size = size
        self._senders: dict[int, list] = {}
        self._retired: list = []
        self._lock = asyncio.Lock()

    async def _connect(self, dc_id: int, auth_key: object) -> MTProtoSender:
        client = self.client
        dc = await client._get_dc(dc_id)
        sender = MTProtoSender(auth_key, loggers=client._log)
        await sender.connect(
            client._connection(dc.ip_address, dc.port, dc.id, loggers=client._log, proxy=client._proxy, local_addr=client._local_addr)
        )
        return sender

    async def get(self, dc_id: int | None) -> list:
        """Connected senders for ``dc_id``; ``[]`` means "use the main connection"."""
        if self.size <= 0:
            return []
        dc_id = dc_id or self.client.session.dc_id
        async with self._lock:
            if dc_id in self._senders:
                return self._senders[dc_id]
            senders: list = []
            try:
                if dc_id == self.client.session.dc_id:
                    auth_key = self.client.session.auth_key
                else:  # export the login once, then reuse its key
                    first = await self.client._create_exported_sender(dc_id)
                    senders.append(first)
                    auth_key = first.auth_key
                while len(senders) < self.size:
                    senders.append(await self._connect(dc_id, auth_key))
            except FATAL:
                raise
            except Exception:  # noqa: BLE001 — slower, but still works
                pass
            self._senders[dc_id] = senders
            return senders

    async def drop(self, dc_id: int | None) -> None:
        """Stop handing out extra connections for this DC. They are closed at job end:
        disconnecting now would cancel another transfer's in-flight requests."""
        dc_id = dc_id or self.client.session.dc_id
        self._retired += self._senders.get(dc_id, [])
        self._senders[dc_id] = []

    async def close(self) -> None:
        senders = self._retired + [s for group in self._senders.values() for s in group]
        self._senders, self._retired = {}, []
        await asyncio.gather(*(s.disconnect() for s in senders), return_exceptions=True)


class FastTelethon:
    def __init__(
        self,
        client: TelegramClient,
        connections: int | None = None,
        on_bytes: Callable[[int], None] | None = None,
        pool: SenderPool | None = None,
    ) -> None:
        self.client = client
        self.on_bytes = on_bytes or (lambda count: None)
        self.pool = pool
        self._fixed = None if connections is None else max(MIN_CONNECTIONS, min(MAX_CONNECTIONS, connections))

    def _workers(self, size: int) -> int:
        return self._fixed or pick_connections(size)

    # ------------------------------------------------------------------ download

    async def download(self, location: object, path: str, size: int, dc_id: int | None = None) -> str:
        """Download ``location`` (Document / InputFileLocation) of ``size`` bytes to ``path``."""
        if self.pool and size > BIG_FILE_THRESHOLD:
            if await self._download_pooled(location, path, size):
                return path
        parts = max(1, math.ceil(size / CHUNK_SIZE))
        workers = min(self._workers(size), parts)
        async with aiofiles.open(path, "wb") as f:
            await f.truncate(size)

        per_worker = math.ceil(parts / workers)
        ranges = [(i * per_worker, min(parts, (i + 1) * per_worker)) for i in range(workers)]
        await asyncio.gather(*(self._download_range(location, path, a, b, size, dc_id) for a, b in ranges if a < b))
        return path

    async def _download_pooled(self, location: object, path: str, size: int) -> bool:
        """Parts spread over the extra connections. False = nothing usable, use the main connection."""
        dc_id = None
        try:
            dc_id, input_location = utils.get_input_location(location)
            senders = await self.pool.get(dc_id)
            if not senders:
                return False
            async with aiofiles.open(path, "wb") as f:
                await f.truncate(size)
            parts: asyncio.Queue[int] = asyncio.Queue()
            for i in range(math.ceil(size / CHUNK_SIZE)):
                parts.put_nowait(i)

            async def worker(sender: object) -> None:
                async with aiofiles.open(path, "r+b") as f:
                    while not parts.empty():
                        part = parts.get_nowait()
                        request = GetFileRequest(input_location, offset=part * CHUNK_SIZE, limit=CHUNK_SIZE)
                        result = await retry_call(lambda: self.client._call(sender, request), attempts=3)
                        data = result.bytes  # a CDN redirect has none → fall back
                        if len(data) != min(CHUNK_SIZE, size - part * CHUNK_SIZE):
                            raise OSError("short part")
                        await f.seek(part * CHUNK_SIZE)
                        await f.write(data)
                        self.on_bytes(len(data))

            async with asyncio.TaskGroup() as tg:
                for i in range(self._workers(size)):
                    tg.create_task(worker(senders[i % len(senders)]))
            return True
        except* FATAL:
            raise
        except* Exception:
            await self.pool.drop(dc_id)
        return False

    async def _download_range(self, location: object, path: str, first: int, last: int, size: int, dc_id: int | None) -> None:
        part = first
        retries = 0
        async with aiofiles.open(path, "r+b") as f:
            while part < last:
                try:
                    async for chunk in self.client.iter_download(
                        location,
                        offset=part * CHUNK_SIZE,
                        limit=last - part,
                        request_size=CHUNK_SIZE,
                        chunk_size=CHUNK_SIZE,
                        file_size=size,
                        dc_id=dc_id,
                    ):
                        await f.seek(part * CHUNK_SIZE)
                        await f.write(chunk)
                        self.on_bytes(len(chunk))
                        part += 1
                        retries = 0
                    break
                except errors.FloodWaitError as e:
                    retries += 1
                    if retries > MAX_FLOOD_RETRIES or e.seconds > MAX_FLOOD_WAIT:
                        raise
                    await flood_sleep(e.seconds)  # resume from the current part
                except (errors.ServerError, ConnectionError, TimeoutError):
                    retries += 1
                    if retries >= 5:
                        raise
                    await asyncio.sleep(min(60, 2**retries))

    # ------------------------------------------------------------------ upload

    async def upload(self, path: str, name: str = "file") -> types.TypeInputFile:
        """Upload a local file in parallel parts and return an ``InputFile``/``InputFileBig``."""
        size = os.path.getsize(path)
        if size == 0:
            raise ValueError("empty file")
        parts = math.ceil(size / CHUNK_SIZE)
        is_big = size > BIG_FILE_THRESHOLD
        senders = await self.pool.get(None) if self.pool and is_big else []
        if senders:
            try:
                return await self._upload_parts(path, name, parts, is_big, size, senders)
            except FATAL:
                raise
            except Exception:  # noqa: BLE001 — start again on the main connection
                await self.pool.drop(None)
        return await self._upload_parts(path, name, parts, is_big, size, [])

    async def _upload_parts(self, path: str, name: str, parts: int, is_big: bool, size: int, senders: list) -> types.TypeInputFile:
        file_id = helpers.generate_random_long()
        workers = min(self._workers(size), parts)
        queue: asyncio.Queue[int] = asyncio.Queue()
        for i in range(parts):
            queue.put_nowait(i)

        async def worker(sender: object) -> None:
            async with aiofiles.open(path, "rb") as f:
                while True:
                    try:
                        idx = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    await f.seek(idx * CHUNK_SIZE)
                    data = await f.read(CHUNK_SIZE)
                    if is_big:
                        request = SaveBigFilePartRequest(file_id, idx, parts, data)
                    else:
                        request = SaveFilePartRequest(file_id, idx, data)
                    send = (lambda: self.client._call(sender, request)) if sender else (lambda: self.client(request))
                    if not await retry_call(send):
                        raise RuntimeError("upload part rejected")
                    self.on_bytes(len(data))

        tasks = [asyncio.create_task(worker(senders[i % len(senders)] if senders else None)) for i in range(workers)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:  # no worker may keep reading the file after we give up
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if is_big:
            return types.InputFileBig(id=file_id, parts=parts, name=name)
        return types.InputFile(id=file_id, parts=parts, name=name, md5_checksum="")
