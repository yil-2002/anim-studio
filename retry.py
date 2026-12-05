"""Retry policy shared by every Telegram call. Nothing here logs.

* ``FloodWaitError``: sleep what Telegram asks (observers are told, so it can be shown as status).
* Network errors, timeouts and transient RPC errors: exponential backoff.
* Errors that cannot change on a second try are raised at once.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, TypeVar

from telethon import errors

ATTEMPTS = 5
BASE_DELAY = 2.0
MAX_DELAY = 60.0
MAX_FLOOD_RETRIES = 10
# Longer waits than this are not worth blocking a CI job for.
MAX_FLOOD_WAIT = 15 * 60

# The session itself is unusable — the whole job must stop.
FATAL: tuple[type[BaseException], ...] = (errors.UnauthorizedError, errors.AuthKeyError)
# Same request, same answer: never retried here (callers may handle them).
PERMANENT: tuple[type[BaseException], ...] = (
    errors.ForbiddenError,
    errors.ChannelPrivateError,
    errors.ChatAdminRequiredError,
    errors.ChatForwardsRestrictedError,
    errors.FilePartMissingError,
    errors.FilePartsInvalidError,
    errors.FileReferenceExpiredError,
    errors.MediaEmptyError,
    errors.PeerIdInvalidError,
    errors.RandomIdDuplicateError,
)
TRANSIENT: tuple[type[BaseException], ...] = (errors.RPCError, ConnectionError, TimeoutError, OSError, asyncio.IncompleteReadError)

T = TypeVar("T")


class Hooks:
    """Set by the job: ``flood(seconds | None)`` for status, ``reconnect()`` before a network retry."""

    flood: Callable[[int | None], Awaitable[None]] | None = None
    reconnect: Callable[[], Awaitable[None]] | None = None


hooks = Hooks()


async def flood_sleep(seconds: int) -> None:
    if hooks.flood:
        await hooks.flood(seconds)
    try:
        await asyncio.sleep(seconds + 1)
    finally:
        if hooks.flood:
            await hooks.flood(None)


async def retry_call(call: Callable[[], Awaitable[T]], attempts: int = ATTEMPTS) -> T:
    """Run ``call()`` until it succeeds, the error is permanent, or the attempts are used up."""
    failures = floods = 0
    while True:
        try:
            return await call()
        except errors.FloodWaitError as e:
            floods += 1
            if floods > MAX_FLOOD_RETRIES or e.seconds > MAX_FLOOD_WAIT:
                raise
            await flood_sleep(e.seconds)
        except (*FATAL, *PERMANENT):
            raise
        except TRANSIENT:
            failures += 1
            if failures >= attempts:
                raise
            await asyncio.sleep(min(MAX_DELAY, BASE_DELAY * 2 ** (failures - 1)))
            if hooks.reconnect:
                try:
                    await hooks.reconnect()
                except Exception:  # noqa: BLE001 — the next attempt reports the real problem
                    pass
