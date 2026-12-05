"""Telegram channel synchronizer (GitHub Actions runner).

Copies new posts from source channels to target channels as fresh messages,
keeping their original order. Progress checkpoints live behind a private HTTP
endpoint, so the runner itself is stateless.

PUBLIC REPO: this script must never print channel IDs, message text, captions,
usernames or file names. All output goes through ``report()``: only ``Job started`` /
``Job finished: OK|ERR``. Temp files get random uuid4 names and are always deleted.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import uuid
import warnings
from dataclasses import dataclass, field

import httpx
import uvloop
from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession
from telethon.tl import types
from telethon.tl.functions.messages import (
    ForwardMessagesRequest,
    SendMediaRequest,
    SendMessageRequest,
    SendMultiMediaRequest,
    UploadMediaRequest,
)

from fast_telethon import CHUNK_SIZE, FastTelethon, SenderPool
from progress import Progress
from retry import FATAL, hooks, retry_call

# Third-party loggers/warnings may include identifiers — silence them all.
logging.disable(logging.CRITICAL)
warnings.simplefilter("ignore")

QUEUE_SIZE = 2
INITIAL_POSTS = 5
HTTP_TIMEOUT = 30.0
# Telegram upload limit in 512 KB parts: 2 GB (4000) normally, 4 GB (8000) with Premium.
MAX_PARTS = 4000
MAX_PARTS_PREMIUM = 8000
# One-off recovery (workflow input): re-check this many latest already-checkpointed posts for oversized videos.
RECOVER_POSTS = 10
AUDIO_KBPS = 128
# This many posts failing in a row means something is broken: stop the channel, keep the checkpoint.
MAX_CONSECUTIVE_FAILURES = 3
# Telegram refuses to re-publish this media from an upload: copy it another way.
MEDIA_REJECTED = (errors.MediaEmptyError, errors.MediaInvalidError)
CLIENT_OPTIONS = {
    "connection_retries": 10,
    "retry_delay": 3,
    "auto_reconnect": True,
    "raise_last_call_error": True,  # surface the real RPC error, so it can be retried by class
    "flood_sleep_threshold": 0,  # every FloodWait reaches retry_call, so it can be shown in /status
}


_OUT = sys.stdout


def report(line: str) -> None:
    """The ONLY output channel. Callers pass fixed, anonymous strings."""
    try:
        _OUT.write(line + "\n")
        _OUT.flush()
    except Exception:  # noqa: BLE001
        pass


def silence() -> None:
    """Route every other output path (stderr, hooks, stray prints) to /dev/null."""
    global _OUT
    _OUT = os.fdopen(os.dup(1), "w", buffering=1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)  # stray print() from any library
    os.dup2(devnull, 2)  # tracebacks, warnings, C-level stderr
    sys.excepthook = lambda *a: None
    sys.unraisablehook = lambda *a: None
    threading.excepthook = lambda *a: None


class ConfigError(Exception):
    """``str(e)`` is a fixed, anonymous reason code — safe to print."""


# Fixed stage names only — reported on failure so the cause is visible without identifiers.
_stage = "config"


def stage(name: str) -> None:
    global _stage
    _stage = name


def describe_error(exc: BaseException) -> str:
    """Anonymous summary: stage + exception class (+ HTTP status / config reason). Never messages or IDs."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    detail = type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        detail += f" {exc.response.status_code}"
    elif isinstance(exc, ConfigError):
        detail += f" {exc}"
    return f"stage={_stage} error={detail}"


def normalize_worker_url(raw: str) -> str:
    """Trim quotes/spaces, add ``https://`` when the scheme is missing, drop trailing slashes."""
    value = raw.strip().strip("'\"").strip()
    if "://" not in value:
        value = "https://" + value.lstrip("/")
    parsed = httpx.URL(value)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ConfigError("worker_url_invalid")
    return value.rstrip("/")


# --------------------------------------------------------------------------- config


Target = int | str  # chat ID or "me" (Saved Messages)
Pair = tuple[int, Target]


def parse_pairs(raw: object) -> list[Pair]:
    """``[{source, target}]`` → pairs. ``target`` may be ``"me"``. Raises ValueError/TypeError/KeyError."""
    if not isinstance(raw, list):
        raise TypeError("expected a list")
    pairs: list[Pair] = []
    for item in raw:
        target = item["target"]
        pairs.append((int(item["source"]), "me" if target == "me" else int(target)))
    return pairs


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    session: str
    pairs: list[Pair]  # SYNC_MAP fallback; the Worker's list takes priority
    worker_url: str
    secret: str
    recover: bool = False


def load_config() -> Config:
    missing = [k for k in ("TG_API_ID", "TG_API_HASH", "TG_SESSION", "WORKER_URL", "INTERNAL_API_SECRET") if not os.environ.get(k)]
    if missing:
        raise ConfigError("missing_env:" + ",".join(missing))
    pairs: list[Pair] = []
    if os.environ.get("SYNC_MAP", "").strip():
        try:
            pairs = parse_pairs(json.loads(os.environ["SYNC_MAP"]))
        except (ValueError, TypeError, KeyError) as e:
            raise ConfigError("sync_map_invalid") from e
    try:
        api_id = int(os.environ["TG_API_ID"])
    except ValueError as e:
        raise ConfigError("tg_api_id_not_int") from e
    return Config(
        api_id=api_id,
        api_hash=os.environ["TG_API_HASH"],
        session=os.environ["TG_SESSION"],
        pairs=pairs,
        worker_url=normalize_worker_url(os.environ["WORKER_URL"]),
        secret=os.environ["INTERNAL_API_SECRET"],
        recover=os.environ.get("RECOVER_OVERSIZE", "").lower() == "true",
    )


# --------------------------------------------------------------------------- state API


class StateApi:
    def __init__(self, http: httpx.AsyncClient, base: str, secret: str) -> None:
        self.http = http
        self.url = f"{base}/internal/sync/state"
        self.headers = {"Authorization": f"Bearer {secret}"}
        self.keeps_failed = False  # the Worker can store a retry list
        self.failed: dict[str, list[int]] = {}

    async def load(self) -> tuple[dict[str, int], list[Pair]]:
        """Returns (checkpoints, channel pairs configured via the bot's /channels menu)."""
        res = await self.http.get(self.url, headers=self.headers)
        res.raise_for_status()
        data = res.json()
        if not isinstance(data, dict):
            return {}, []
        self.keeps_failed = "failed" in res.headers.get("x-sync-features", "")
        failed = data.get("failed")
        self.failed = {str(k): sorted(int(i) for i in v) for k, v in failed.items()} if isinstance(failed, dict) else {}
        ids = data.get("last_message_id")
        checkpoints = {str(k): int(v) for k, v in ids.items() if isinstance(v, int)} if isinstance(ids, dict) else {}
        try:
            pairs = parse_pairs(data.get("map") or [])
        except (ValueError, TypeError, KeyError):
            pairs = []
        return checkpoints, pairs

    async def save(self, source: int, last_id: int, add: list[int] | None = None, remove: list[int] | None = None) -> None:
        body: dict = {"last_message_id": {str(source): last_id}}
        change = {key: ids for key, ids in (("add", add), ("remove", remove)) if ids}
        if change and self.keeps_failed:
            body["failed"] = {str(source): change}
        for attempt in range(5):
            try:
                res = await self.http.post(self.url, headers=self.headers, json=body)
                res.raise_for_status()
                return
            except httpx.HTTPError:
                if attempt == 4:
                    raise
                await asyncio.sleep(2 * (attempt + 1))


# --------------------------------------------------------------------------- units


@dataclass
class Unit:
    """One post (single message) or one album; ``checkpoint`` also covers skipped messages before it."""

    messages: list[types.Message]
    checkpoint: int
    files: list[str | None] = field(default_factory=list)
    thumbs: list[str | None] = field(default_factory=list)
    workdir: str | None = None  # per-unit random temp dir, removed as a whole
    oversize: bool = False  # a file exceeds the account's upload limit — relayed without re-upload
    retry: bool = False  # failed in an earlier run, tried again before new posts
    error: str | None = None  # could not be downloaded


def is_supported(msg: types.Message) -> bool:
    if isinstance(msg, types.MessageService):
        return False
    media = msg.media
    if media is None or isinstance(media, types.MessageMediaWebPage):
        return bool(msg.message)
    if isinstance(media, types.MessageMediaPhoto):
        return isinstance(media.photo, types.Photo) and not media.ttl_seconds
    if isinstance(media, types.MessageMediaDocument):
        return isinstance(media.document, types.Document) and not media.ttl_seconds
    return False  # polls, geo, contacts, dice, stories, ...


def group_units(messages: list[types.Message]) -> tuple[list[Unit], int]:
    """Group ascending messages into posts/albums. Returns (units, skipped_count)."""
    units: list[Unit] = []
    skipped = 0
    pending_skip = 0
    for msg in messages:
        if not is_supported(msg):
            skipped += 1
            pending_skip = msg.id
            continue
        last = units[-1] if units else None
        if (
            msg.grouped_id
            and last is not None
            and last.messages[-1].grouped_id == msg.grouped_id
            and len(last.messages) < 10
            and pending_skip < last.checkpoint
        ):
            last.messages.append(msg)
            last.checkpoint = msg.id
        else:
            units.append(Unit(messages=[msg], checkpoint=msg.id))
    if pending_skip and (not units or pending_skip > units[-1].checkpoint):
        units.append(Unit(messages=[], checkpoint=pending_skip))  # checkpoint-only
    return units, skipped


async def fetch_new(client: TelegramClient, source: types.TypeInputPeer, last_id: int | None) -> list[types.Message]:
    if last_id is not None:
        return [m async for m in client.iter_messages(source, min_id=last_id, reverse=True)]
    # First run: start with the latest INITIAL_POSTS posts (albums count as one).
    recent = list(reversed(await client.get_messages(source, limit=INITIAL_POSTS * 10)))
    units, _ = group_units(recent)
    posts = [u for u in units if u.messages][-INITIAL_POSTS:]
    if not posts:
        return []
    start = posts[0].messages[0].id
    return [m for m in recent if m.id >= start]


# --------------------------------------------------------------------------- media


def document_size(doc: types.Document) -> int:
    return int(doc.size or 0)


def exceeds_upload_limit(unit: Unit, max_parts: int) -> bool:
    """True when any document is too big to re-upload (Telegram answers FILE_PARTS_INVALID)."""
    for msg in unit.messages:
        media = msg.media
        if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
            if -(-document_size(media.document) // CHUNK_SIZE) > max_parts:
                return True
    return False


def video_attr(doc: types.Document) -> types.DocumentAttributeVideo | None:
    return next((a for a in doc.attributes if isinstance(a, types.DocumentAttributeVideo)), None)


def shrinkable(unit: Unit, max_parts: int) -> bool:
    """Every oversized file in the unit is a video (can be re-encoded below the limit)."""
    for msg in unit.messages:
        media = msg.media
        if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
            doc = media.document
            if -(-document_size(doc) // CHUNK_SIZE) > max_parts and video_attr(doc) is None:
                return False
    return True


async def _run_quiet(*args: str) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out


async def media_duration(path: str, fallback: float) -> float:
    code, out = await _run_quiet(
        "ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path
    )
    try:
        value = float(out.strip()) if code == 0 else 0.0
    except ValueError:
        value = 0.0
    return value if value > 0 else fallback


async def shrink_video(src: str, workdir: str, duration: float, limit_bytes: int) -> str:
    """Re-encode ``src`` (H.264/AAC, single pass, bitrate fitted to the limit). Returns the new path."""
    duration = await media_duration(src, duration)
    if duration <= 0:
        raise RuntimeError("unknown duration")
    budget = limit_bytes * 0.9
    for _ in range(3):
        video_kbps = max(150, int(budget * 8 / duration / 1000) - AUDIO_KBPS)
        height = 1080 if video_kbps >= 3500 else 720 if video_kbps >= 1500 else 480
        dst = os.path.join(workdir, uuid.uuid4().hex + ".mp4")
        code, _ = await _run_quiet(
            "ffmpeg", "-nostdin", "-v", "quiet", "-y", "-i", src,
            "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", f"scale=-2:'min({height},ih)'",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.3)}k", "-bufsize", f"{video_kbps * 2}k",
            "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
            "-movflags", "+faststart", dst,
        )
        if code == 0 and 0 < os.path.getsize(dst) <= limit_bytes:
            return dst
        if os.path.exists(dst):
            os.remove(dst)
        budget *= 0.8
    raise RuntimeError("transcode failed")


def streaming_attributes(attrs: list[types.TypeDocumentAttribute]) -> list[types.TypeDocumentAttribute]:
    out: list[types.TypeDocumentAttribute] = []
    for attr in attrs:
        if isinstance(attr, types.DocumentAttributeVideo):
            attr = copy.copy(attr)  # keeps duration, w, h, round_message, ...
            attr.supports_streaming = True
        out.append(attr)
    return out


def is_plain_file(attrs: list[types.TypeDocumentAttribute]) -> bool:
    special = (
        types.DocumentAttributeVideo,
        types.DocumentAttributeAudio,
        types.DocumentAttributeAnimated,
        types.DocumentAttributeSticker,
    )
    return not any(isinstance(a, special) for a in attrs)


class Downloader:
    def __init__(self, client: TelegramClient, fast: FastTelethon, workdir: str) -> None:
        self.client = client
        self.fast = fast
        self.workdir = workdir

    def _path(self, unit: Unit) -> str:
        """Random name only — the original Telegram file name is never used on disk."""
        return os.path.join(unit.workdir, uuid.uuid4().hex)

    async def prepare(self, unit: Unit) -> None:
        unit.workdir = os.path.join(self.workdir, uuid.uuid4().hex)
        os.mkdir(unit.workdir, 0o700)
        for msg in unit.messages:
            media = msg.media
            if isinstance(media, types.MessageMediaPhoto):
                path = await retry_call(lambda: self.client.download_media(msg, file=self._path(unit)))
                unit.files.append(path)
                unit.thumbs.append(None)
            elif isinstance(media, types.MessageMediaDocument):
                doc = media.document
                unit.files.append(await self.fast.download(doc, self._path(unit), document_size(doc)))
                thumb = None
                if doc.thumbs and not is_plain_file(doc.attributes):
                    thumb = await retry_call(lambda: self.client.download_media(msg, file=self._path(unit), thumb=-1))
                unit.thumbs.append(thumb)
            else:
                unit.files.append(None)
                unit.thumbs.append(None)


def cleanup(unit: Unit) -> None:
    """Remove the unit's temp dir, including partial downloads that never returned a path."""
    if unit.workdir:
        shutil.rmtree(unit.workdir, ignore_errors=True)
        unit.workdir = None


# --------------------------------------------------------------------------- sending


def media_kind(msg: types.Message) -> str:
    """Generic type name for private diagnostics — never anything from the post itself."""
    media = msg.media
    if isinstance(media, types.MessageMediaPhoto):
        return "photo"
    if not isinstance(media, types.MessageMediaDocument):
        return "text"
    attrs = media.document.attributes
    for cls, name in (
        (types.DocumentAttributeSticker, "sticker"),
        (types.DocumentAttributeAnimated, "gif"),
        (types.DocumentAttributeVideo, "video"),
        (types.DocumentAttributeAudio, "audio"),
    ):
        if any(isinstance(a, cls) for a in attrs):
            return name
    return "file"


class Sender:
    def __init__(self, client: TelegramClient, fast: FastTelethon) -> None:
        self.client = client
        self.fast = fast

    async def _input_media(self, msg: types.Message, path: str, thumb: str | None) -> types.TypeInputMedia:
        media = msg.media
        is_photo = isinstance(media, types.MessageMediaPhoto)
        uploaded = await self.fast.upload(path, name="photo.jpg" if is_photo else "file")
        if is_photo:
            return types.InputMediaUploadedPhoto(file=uploaded, spoiler=bool(media.spoiler))
        doc = media.document
        thumb_file = await retry_call(lambda: self.client.upload_file(thumb, file_name="thumb.jpg")) if thumb else None
        attrs = list(doc.attributes)
        transcoded = path.endswith(".mp4") and video_attr(doc) is not None
        if transcoded:  # new resolution — let Telegram read w/h from the file; keep duration
            attrs = [
                types.DocumentAttributeVideo(duration=a.duration, w=0, h=0, supports_streaming=True)
                if isinstance(a, types.DocumentAttributeVideo)
                else a
                for a in attrs
            ]
        return types.InputMediaUploadedDocument(
            file=uploaded,
            mime_type="video/mp4" if transcoded else (doc.mime_type or "application/octet-stream"),
            attributes=streaming_attributes(attrs),
            thumb=thumb_file,
            force_file=is_plain_file(attrs) or None,
            spoiler=bool(media.spoiler),
            nosound_video=bool(getattr(media, "nosound", False)) or None,
        )

    async def _build(self, target: types.TypeInputPeer, unit: Unit):
        """Upload everything and return the one request that publishes the post."""
        msgs = unit.messages
        if len(msgs) == 1 and unit.files[0] is None:
            msg = msgs[0]
            return SendMessageRequest(
                peer=target,
                message=msg.message,
                entities=msg.entities,
                no_webpage=not isinstance(msg.media, types.MessageMediaWebPage),
            )

        if len(msgs) == 1:
            msg = msgs[0]
            media = await self._input_media(msg, unit.files[0], unit.thumbs[0])
            return SendMediaRequest(peer=target, media=media, message=msg.message or "", entities=msg.entities)

        self.at = "upload_media"
        # Album: upload each item, convert to a reusable InputMedia, then send in one request.
        items: list[types.InputSingleMedia] = []
        for msg, path, thumb in zip(msgs, unit.files, unit.thumbs):
            uploaded = await self._input_media(msg, path, thumb)
            stored = await retry_call(lambda: self.client(UploadMediaRequest(peer=target, media=uploaded)))
            input_media = utils.get_input_media(stored)
            if isinstance(input_media, types.InputMediaDocument) and isinstance(uploaded, types.InputMediaUploadedDocument):
                input_media.spoiler = uploaded.spoiler
            items.append(
                types.InputSingleMedia(media=input_media, message=msg.message or "", entities=msg.entities)
            )
        self.at = "send_album"
        return SendMultiMediaRequest(peer=target, multi_media=items)

    async def publish(self, request) -> None:
        """Retries reuse the same request (same ``random_id``), so Telegram rejects a second copy."""
        try:
            await retry_call(lambda: self.client(request))
        except errors.RandomIdDuplicateError:
            pass  # an earlier attempt did arrive

    async def send(self, target: types.TypeInputPeer, unit: Unit) -> None:
        self.at = "send_media"  # which request was refused, for diagnostics
        try:
            await self.publish(await self._build(target, unit))
        except errors.FilePartMissingError:  # nothing was published: upload again once
            await self.publish(await self._build(target, unit))


# --------------------------------------------------------------------------- pipeline


@dataclass
class ChannelResult:
    synced: int = 0
    skipped: int = 0
    relayed: int = 0  # too big to re-upload → forwarded without author
    dropped: int = 0  # too big, not a video, and the source forbids forwarding → skipped
    shrunk: int = 0  # too big video re-encoded below the limit
    recovered: int = 0  # oversized posts found again by the one-off recovery scan
    failed: int = 0  # posts that still failed after every retry
    fallback: int = 0  # media refused on re-upload, copied another way
    rejected: int = 0  # single items Telegram refuses in every way (their text is still sent)
    error: str | None = None


async def failed_units(client: TelegramClient, source, state: StateApi, source_id: int, last_id: int) -> list[Unit]:
    """Posts that failed in earlier runs, fetched again (deleted ones leave the list)."""
    ids = state.failed.get(str(source_id)) or []
    if not ids:
        return []
    found = await retry_call(lambda: client.get_messages(source, ids=ids))
    units = [u for u in group_units([m for m in found if m is not None])[0] if u.messages]
    gone = sorted(set(ids) - {m.id for u in units for m in u.messages})  # deleted or uncopyable
    if gone:
        await state.save(source_id, last_id, remove=gone)
    for unit in units:
        unit.retry = True
        unit.checkpoint = last_id  # never move the checkpoint backwards
    return units


async def sync_channel(
    client: TelegramClient,
    fast: FastTelethon,
    state: StateApi,
    workdir: str,
    source_id: int,
    target_id: Target,
    last_id: int | None,
    max_parts: int = MAX_PARTS,
    recover: bool = False,
    progress: Progress | None = None,
) -> ChannelResult:
    progress = progress or Progress()
    result = ChannelResult()
    source = await retry_call(lambda: client.get_input_entity(source_id))
    target = await retry_call(lambda: client.get_input_entity(target_id))
    messages = await retry_call(lambda: fetch_new(client, source, last_id))
    units, result.skipped = group_units(messages)
    if recover and last_id is not None:
        # Oversized posts dropped by earlier runs: they were never sent (re-upload always failed).
        older = list(reversed(await retry_call(lambda: client.get_messages(source, limit=RECOVER_POSTS * 10, max_id=last_id + 1))))
        old_units = [u for u in group_units(older)[0] if u.messages][-RECOVER_POSTS:]
        found = [u for u in old_units if exceeds_upload_limit(u, max_parts)]
        for u in found:
            u.checkpoint = last_id  # never move the checkpoint backwards
        result.recovered = len(found)
        units = found + units
    if last_id is not None:
        units = await failed_units(client, source, state, source_id, last_id) + units
    progress.total += sum(1 for u in units if u.messages)
    await progress.send(force=True)
    if not units:
        return result

    downloader = Downloader(client, fast, workdir)
    sender = Sender(client, fast)
    queue: asyncio.Queue[Unit | None] = asyncio.Queue(maxsize=QUEUE_SIZE)

    async def prepare(unit: Unit) -> None:
        """Download with retries; each attempt starts from an empty temp dir."""

        async def attempt() -> None:
            cleanup(unit)
            unit.files, unit.thumbs = [], []
            try:
                await downloader.prepare(unit)
            except errors.FileReferenceExpiredError:
                fresh = await client.get_messages(source, ids=[m.id for m in unit.messages])
                if any(m is None for m in fresh):
                    raise
                unit.messages = list(fresh)
                raise ConnectionError("file reference refreshed") from None

        await retry_call(attempt, attempts=3)

    async def relay(unit: Unit) -> None:
        """Oversized post: copy server-side (no download/upload, no "forwarded from" header)."""
        try:
            await sender.publish(
                ForwardMessagesRequest(from_peer=source, id=[m.id for m in unit.messages], to_peer=target, drop_author=True)
            )
            result.relayed += len(unit.messages)
            return
        except (errors.BadRequestError, errors.ForbiddenError):
            pass  # protected source (no forwarding)
        if not shrinkable(unit, max_parts):
            result.dropped += len(unit.messages)  # not a video: impossible to copy, move on
            return
        limit_bytes = max_parts * CHUNK_SIZE
        await prepare(unit)
        for i, msg in enumerate(unit.messages):
            path = unit.files[i]
            if path and os.path.getsize(path) > limit_bytes:
                attr = video_attr(msg.media.document)
                new_path = await shrink_video(path, unit.workdir, float(attr.duration or 0), limit_bytes)
                os.remove(path)
                unit.files[i] = new_path
        await sender.send(target, unit)
        result.shrunk += len(unit.messages)

    async def media_fallback(unit: Unit) -> list[int]:
        """Telegram refused the re-upload. Returns the IDs still unsent (empty = post complete).

        1. Server-side copy without author: keeps the album whole.
        2. Protected source: send the items one by one and leave out only the refused ones.
        """
        refused_at = sender.at
        kinds = ",".join(media_kind(m) for m in unit.messages)
        result.fallback += 1
        try:
            await sender.publish(
                ForwardMessagesRequest(from_peer=source, id=[m.id for m in unit.messages], to_peer=target, drop_author=True)
            )
            result.synced += len(unit.messages)
            progress.note = f"media_rejected at={refused_at} kinds={kinds} fix=copy"
            return []
        except (errors.BadRequestError, errors.ForbiddenError):
            pass

        sent, unsent, refused = 0, [], []
        for msg, path, thumb in zip(unit.messages, unit.files, unit.thumbs):
            try:
                await sender.send(target, Unit(messages=[msg], checkpoint=msg.id, files=[path], thumbs=[thumb]))
                sent += 1
            except FATAL:
                raise
            except MEDIA_REJECTED:
                refused.append(msg)
            except Exception:  # noqa: BLE001 — retried next run, without repeating the sent ones
                unsent.append(msg.id)
        progress.note = f"media_rejected at={refused_at} kinds={kinds} fix=split refused={len(refused)}"
        if not sent:
            raise errors.MediaEmptyError(request=None)  # nothing got through: keep the whole post
        for msg in refused:
            if msg.message:  # the media cannot be copied, but its text must not be lost
                await sender.publish(SendMessageRequest(peer=target, message=msg.message, entities=msg.entities))
        result.synced += sent
        result.rejected += len(refused)
        return unsent

    async def producer() -> None:
        for unit in units:
            if exceeds_upload_limit(unit, max_parts):
                unit.oversize = True
                await queue.put(unit)
                continue
            try:
                await prepare(unit)
            except FATAL:
                cleanup(unit)
                raise
            except Exception as e:  # noqa: BLE001 — this post only
                cleanup(unit)
                unit.error = type(e).__name__
            except BaseException:
                cleanup(unit)
                raise
            await queue.put(unit)
        await queue.put(None)

    async def consumer() -> None:
        in_a_row = 0
        checkpoint = last_id or 0
        while (unit := await queue.get()) is not None:
            error = unit.error
            unsent: list[int] = []
            try:
                if error is None and unit.oversize:
                    await relay(unit)
                elif error is None and unit.messages:
                    try:
                        await sender.send(target, unit)
                        result.synced += len(unit.messages)
                    except errors.FilePartsInvalidError:
                        await relay(unit)
                    except MEDIA_REJECTED:
                        unsent = await media_fallback(unit)
                        if unsent:
                            error = "PartialAlbum"
            except FATAL:
                raise
            except Exception as e:  # noqa: BLE001 — recorded, then the next post
                error = type(e).__name__
            finally:
                cleanup(unit)  # temp files leave the disk right after sending

            ids = [m.id for m in unit.messages]
            if error is None:
                if ids:
                    progress.done += 1
                    in_a_row = 0
                checkpoint = max(checkpoint, unit.checkpoint)
                await state.save(source_id, checkpoint, remove=ids if unit.retry else None)
            else:
                result.failed += 1
                progress.failed += 1
                if not state.keeps_failed:
                    raise RuntimeError(error)  # nowhere to remember it: stop here, resume next run
                checkpoint = max(checkpoint, unit.checkpoint)
                done_ids = [i for i in ids if unsent and i not in unsent]
                await state.save(source_id, checkpoint, add=unsent or ids, remove=done_ids if unit.retry else None)
                if not unit.retry:
                    in_a_row += 1
                    if in_a_row >= MAX_CONSECUTIVE_FAILURES:
                        raise RuntimeError(error)
            await progress.send()

    try:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(producer())
            tg.create_task(consumer())
    except* Exception as group:
        result.error = type(group.exceptions[0]).__name__
    finally:
        while not queue.empty():
            leftover = queue.get_nowait()
            if leftover is not None:
                cleanup(leftover)
    return result


async def run(cfg: Config) -> int:
    workdir = tempfile.mkdtemp(prefix="sync-")
    failed = 0
    failed_posts = 0
    relayed = 0
    dropped = 0
    shrunk = 0
    recovered = 0
    last_error = ""
    pairs: list[Pair] = []
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as http:
            state = StateApi(http, cfg.worker_url, cfg.secret)
            progress = Progress(http, cfg.worker_url, cfg.secret)
            try:
                stage("state_load")
                checkpoints, remote_pairs = await state.load()
                pairs = remote_pairs or cfg.pairs

                stage("telegram_connect")
                await progress.begin()
                client = TelegramClient(StringSession(cfg.session), cfg.api_id, cfg.api_hash, **CLIENT_OPTIONS)
                await client.connect()
                pool = SenderPool(client)

                async def reconnect() -> None:
                    if not client.is_connected():
                        await client.connect()

                hooks.flood, hooks.reconnect = progress.flood, reconnect
                try:
                    if not await client.is_user_authorized():
                        raise ConfigError("session_not_authorized")
                    if not pairs:
                        # Nothing to do is not a failure; the session/secrets were still verified above.
                        report("No channels configured (add a pair via the bot menu) — session OK, nothing to sync")
                        await progress.finish("done")
                        return 0
                    stage("get_dialogs")
                    # Fill the entity cache so bare -100... IDs resolve ("me" resolves to Saved Messages).
                    await retry_call(client.get_dialogs)
                    fast = FastTelethon(client, on_bytes=progress.add_bytes, pool=pool)
                    me = await retry_call(client.get_me)
                    max_parts = MAX_PARTS_PREMIUM if getattr(me, "premium", False) else MAX_PARTS

                    stage("channels")
                    for index, (source_id, target_id) in enumerate(pairs, 1):
                        progress.start_pair(index, len(pairs))
                        try:
                            res = await sync_channel(
                                client,
                                fast,
                                state,
                                workdir,
                                source_id,
                                target_id,
                                checkpoints.get(str(source_id)),
                                max_parts,
                                cfg.recover,
                                progress,
                            )
                        except Exception as e:  # noqa: BLE001 — nothing about it is printed
                            res = ChannelResult(error=type(e).__name__)
                        relayed += res.relayed
                        dropped += res.dropped
                        shrunk += res.shrunk
                        recovered += res.recovered
                        failed_posts += res.failed
                        if res.error:
                            failed += 1
                            last_error = res.error
                finally:
                    hooks.flood = hooks.reconnect = None
                    await pool.close()
                    await client.disconnect()
            except BaseException as e:
                await progress.finish("error", describe_error(e))
                raise
            await progress.finish("error" if failed else "done", f"error={last_error}" if failed else None)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if relayed or dropped or shrunk or recovered:
        report(f"oversize: recovered={recovered} relayed={relayed} shrunk={shrunk} skipped={dropped}")
    if failed:
        report(f"stage=channels failed={failed}/{len(pairs)} error={last_error}")
    return 1 if failed or failed_posts else 0


def main() -> int:
    silence()
    report("Job started")
    code = 1
    try:
        code = uvloop.run(run(load_config()))
    except BaseException as e:  # noqa: BLE001 — never print messages/tracebacks (they may contain identifiers)
        code = 1
        report(describe_error(e))
    report("Job finished: OK" if code == 0 else "Job finished: ERR")
    return code


if __name__ == "__main__":
    sys.exit(main())
