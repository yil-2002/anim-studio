import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from telethon import errors
from telethon.crypto import aes
from telethon.tl import types
from telethon.tl.functions.messages import SendMessageRequest

import fast_telethon
import progress as progress_module
import retry
import sync

REAL_SLEEP = asyncio.sleep


def flood(seconds):
    return errors.FloodWaitError(request=None, capture=seconds)


def server_error():
    return errors.ServerError(request=None, message="boom", code=500)


def message(i, text="secret text"):
    return types.Message(id=i, peer_id=types.PeerChannel(1), date=None, message=text)


class NoSleep(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.slept = []

        async def fake_sleep(seconds, *args):
            self.slept.append(seconds)
            await REAL_SLEEP(0)

        patcher = mock.patch("asyncio.sleep", fake_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: setattr(retry.hooks, "flood", None))


class RetryTests(NoSleep):
    async def flaky(self, failures, **kwargs):
        calls = []

        async def call():
            calls.append(1)
            if failures:
                raise failures.pop(0)
            return "ok"

        return await retry.retry_call(call, **kwargs), len(calls)

    async def test_network_errors_back_off_exponentially(self):
        result = await self.flaky([ConnectionError(), TimeoutError(), server_error()])
        self.assertEqual(result, ("ok", 4))
        self.assertEqual(self.slept, [2.0, 4.0, 8.0])

    async def test_gives_up_after_the_attempts(self):
        with self.assertRaises(ConnectionError):
            await self.flaky([ConnectionError()] * 10, attempts=3)
        self.assertEqual(len(self.slept), 2)

    async def test_flood_wait_is_reported_and_awaited(self):
        seen = []

        async def hook(seconds):
            seen.append(seconds)

        retry.hooks.flood = hook
        self.assertEqual(await self.flaky([flood(42)]), ("ok", 2))
        self.assertEqual((seen, self.slept), ([42, None], [43]))

    async def test_very_long_flood_and_permanent_errors_are_not_retried(self):
        for error in (flood(3600), errors.ChatForwardsRestrictedError(request=None), errors.AuthKeyUnregisteredError(request=None)):
            with self.assertRaises(type(error)):
                await self.flaky([error, error])
        self.assertEqual(self.slept, [])


class FakeState:
    def __init__(self, failed=None, keeps_failed=True):
        self.failed = failed or {}
        self.keeps_failed = keeps_failed
        self.saved = []

    async def save(self, source, last_id, add=None, remove=None):
        self.saved.append((last_id, add, remove))


class FakeClient:
    """Posts are text messages; ``broken[id]`` is a list of errors raised by successive sends."""

    def __init__(self, ids, broken=None):
        self.ids = ids
        self.broken = broken or {}
        self.sent = []
        self.requests = []

    async def get_input_entity(self, value):
        return types.InputPeerSelf()

    def iter_messages(self, source, min_id, reverse):
        async def generate():
            for i in self.ids:
                if i > min_id:
                    yield message(i, f"post {i}")

        return generate()

    async def get_messages(self, source, ids=None, **kwargs):
        return [message(i, f"post {i}") for i in ids]

    async def __call__(self, request):
        post = int(request.message.split()[1])
        self.requests.append((post, request.random_id))
        if self.broken.get(post):
            raise self.broken[post].pop(0)
        self.sent.append(post)


class ChannelTests(NoSleep):
    async def run_channel(self, client, state, last_id=10):
        with tempfile.TemporaryDirectory() as workdir:
            progress = progress_module.Progress()
            result = await sync.sync_channel(client, None, state, workdir, -100, "me", last_id, progress=progress)
            self.assertEqual(os.listdir(workdir), [])
        return result, progress

    async def test_one_broken_post_does_not_stop_the_job(self):
        client = FakeClient([11, 12, 13], {12: [ConnectionError()] * 20})
        state = FakeState()
        result, progress = await self.run_channel(client, state)
        self.assertEqual(client.sent, [11, 13])
        self.assertEqual((result.synced, result.failed, result.error), (2, 1, None))
        self.assertEqual((progress.done, progress.total, progress.failed), (2, 3, 1))
        self.assertEqual(state.saved, [(11, None, None), (12, [12], None), (13, None, None)])

    async def test_retried_send_keeps_the_same_random_id(self):
        client = FakeClient([11], {11: [TimeoutError(), flood(5)]})
        result, _ = await self.run_channel(client, FakeState())
        self.assertEqual((result.synced, client.sent), (1, [11]))
        self.assertEqual(len({random_id for _, random_id in client.requests}), 1)

    async def test_duplicate_random_id_counts_as_sent(self):
        client = FakeClient([11], {11: [TimeoutError(), errors.RandomIdDuplicateError(request=None)]})
        result, _ = await self.run_channel(client, FakeState())
        self.assertEqual((result.synced, result.failed), (1, 0))

    async def test_three_failures_in_a_row_stop_the_channel(self):
        client = FakeClient([11, 12, 13, 14], {i: [ConnectionError()] * 20 for i in (11, 12, 13)})
        result, _ = await self.run_channel(client, FakeState())
        self.assertEqual((result.failed, client.sent, result.error), (3, [], "RuntimeError"))

    async def test_failed_posts_are_retried_first_without_moving_the_checkpoint_back(self):
        client = FakeClient([11])
        state = FakeState(failed={"-100": [7]})
        await self.run_channel(client, state)
        self.assertEqual(client.sent, [7, 11])
        self.assertEqual(state.saved, [(10, None, [7]), (11, None, None)])

    async def test_without_a_retry_list_the_checkpoint_stays_before_the_failure(self):
        client = FakeClient([11, 12], {11: [ConnectionError()] * 20})
        state = FakeState(keeps_failed=False)
        result, _ = await self.run_channel(client, state)
        self.assertEqual((state.saved, client.sent), ([], []))
        self.assertIsNotNone(result.error)


def photo(i, caption=""):
    media = types.MessageMediaPhoto(photo=types.Photo(id=i, access_hash=1, file_reference=b"r", date=None, sizes=[], dc_id=2))
    return types.Message(id=i, peer_id=types.PeerChannel(1), date=None, message=caption, media=media, grouped_id=99)


class AlbumClient:
    """A 3-photo album whose album send is refused; ``bad`` items are refused alone too."""

    def __init__(self, protected=False, bad=(), broken=()):
        self.protected, self.bad, self.broken = protected, set(bad), set(broken)
        self.log = []

    async def get_input_entity(self, value):
        return types.InputPeerSelf()

    def iter_messages(self, source, min_id, reverse):
        async def generate():
            for i in (11, 12, 13):
                yield photo(i, f"caption {i}")

        return generate()

    async def download_media(self, msg, file, **kwargs):
        with open(file, "wb") as f:
            f.write(str(msg.id).encode())
        return file

    async def __call__(self, request):
        name = type(request).__name__
        if name == "UploadMediaRequest":
            return photo(1).media
        if name == "SendMultiMediaRequest":
            raise errors.MediaEmptyError(request=None)
        if name == "ForwardMessagesRequest":
            if self.protected:
                raise errors.ChatForwardsRestrictedError(request=None)
            self.log.append(("copy", request.id))
        elif name == "SendMediaRequest":
            post = int(request.message.split()[1])
            if post in self.bad:
                raise errors.MediaEmptyError(request=None)
            if post in self.broken:
                raise ConnectionError()
            self.log.append(("media", post))
        else:
            self.log.append(("text", request.message))


class FakeFast:
    async def upload(self, path, name="file"):
        return types.InputFile(id=1, parts=1, name=name, md5_checksum="")


class RejectedAlbumTests(NoSleep):
    async def run_album(self, client, state=None):
        state = state or FakeState()
        progress = progress_module.Progress()
        with tempfile.TemporaryDirectory() as workdir:
            result = await sync.sync_channel(client, FakeFast(), state, workdir, -100, "me", 10, progress=progress)
            self.assertEqual(os.listdir(workdir), [])
        return result, progress, state

    async def test_the_album_is_copied_whole(self):
        client = AlbumClient()
        result, progress, state = await self.run_album(client)
        self.assertEqual(client.log, [("copy", [11, 12, 13])])
        self.assertEqual((result.synced, result.failed, result.relayed, progress.done), (3, 0, 0, 1))
        self.assertEqual(state.saved, [(13, None, None)])
        self.assertEqual(progress.note, "media_rejected at=send_album kinds=photo,photo,photo fix=copy")

    async def test_protected_source_sends_the_rest_and_keeps_the_refused_text(self):
        client = AlbumClient(protected=True, bad=[12])
        result, _, state = await self.run_album(client)
        self.assertEqual(client.log, [("media", 11), ("media", 13), ("text", "caption 12")])
        self.assertEqual((result.synced, result.rejected, result.failed), (2, 1, 0))
        self.assertEqual(state.saved, [(13, None, None)])

    async def test_nothing_accepted_keeps_the_whole_post_for_later(self):
        result, _, state = await self.run_album(AlbumClient(protected=True, bad=[11, 12, 13]))
        self.assertEqual((result.synced, result.failed), (0, 1))
        self.assertEqual(state.saved, [(13, [11, 12, 13], None)])

    async def test_a_network_failure_midway_does_not_repeat_sent_items(self):
        client = AlbumClient(protected=True, broken=[13])
        client_state = FakeState(failed={})
        result, _, state = await self.run_album(client, client_state)
        self.assertEqual(client.log, [("media", 11), ("media", 12)])
        self.assertEqual(state.saved, [(13, [13], None)])
        self.assertEqual(result.failed, 1)


class ProgressTests(NoSleep):
    def make(self):
        sent = []

        def handle(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.now = 0.0
        return progress_module.Progress(http, "https://w.test", "s", clock=lambda: self.now), sent

    async def test_payload_has_counters_only(self):
        progress, sent = self.make()
        progress.start_pair(1, 2)
        progress.total, progress.done = 50, 24
        progress.add_bytes(30_000_000)
        self.now = 10.0
        await progress.send(force=True)
        self.assertEqual((sent[0]["percent"], sent[0]["speed_mbps"], sent[0]["eta_sec"]), (48, 3.0, 10))
        self.assertTrue(all(v is None or isinstance(v, (int, float)) or v == "idle" for v in sent[0].values()))

    async def test_an_empty_later_pair_keeps_the_run_totals(self):
        progress, _ = self.make()
        progress.start_pair(1, 2)
        progress.total, progress.done, progress.failed = 9, 8, 1
        progress.start_pair(2, 2)
        payload = progress.payload()
        self.assertEqual((payload["done"], payload["total"], payload["percent"], payload["eta_sec"]), (8, 9, 88, None))

    async def test_bursts_are_throttled_and_flood_is_immediate(self):
        progress, sent = self.make()
        await progress.send()
        await progress.send()
        await progress.flood(42)
        await progress.flood(None)
        self.assertEqual([(p["state"], p["flood_wait_sec"]) for p in sent], [("idle", None), ("flood_wait", 42), ("running", None)])

    async def test_a_dead_endpoint_never_breaks_the_job(self):
        def handle(request):
            raise httpx.ConnectError("down")

        progress = progress_module.Progress(httpx.AsyncClient(transport=httpx.MockTransport(handle)), "https://w.test", "s")
        await progress.send(force=True)


class FakeSender:
    def __init__(self, data, fail=False):
        self.data, self.fail, self.parts = data, fail, []


class FakePool:
    def __init__(self, senders):
        self.senders, self.dropped = senders, False

    async def get(self, dc_id):
        return self.senders

    async def drop(self, dc_id):
        self.dropped = True


class ParallelClient:
    def __init__(self, data):
        self.data = data

    async def _call(self, sender, request):
        if sender.fail:
            raise ValueError("no extra connections")
        sender.parts.append(request.offset)
        return mock.Mock(bytes=self.data[request.offset : request.offset + request.limit])

    def iter_download(self, location, offset, limit, request_size, **kwargs):
        async def generate():
            for i in range(limit):
                yield self.data[offset + i * request_size : offset + (i + 1) * request_size]

        return generate()


class ParallelDownloadTests(NoSleep):
    async def download(self, fail):
        data = os.urandom(11 * 1024 * 1024 + 5)
        senders = [FakeSender(data, fail) for _ in range(4)]
        pool = FakePool(senders)
        counted = []
        fast = fast_telethon.FastTelethon(ParallelClient(data), on_bytes=counted.append, pool=pool)
        doc = types.Document(id=1, access_hash=2, file_reference=b"r", date=None, mime_type="video/mp4", size=len(data), dc_id=2, attributes=[])
        with tempfile.TemporaryDirectory() as tmp:
            path = await fast.download(doc, os.path.join(tmp, "f"), len(data))
            with open(path, "rb") as f:
                self.assertTrue(f.read() == data)
        return pool, senders, sum(counted), len(data)

    async def test_parts_are_spread_over_the_extra_connections(self):
        pool, senders, counted, size = await self.download(fail=False)
        self.assertTrue(all(s.parts for s in senders))
        self.assertEqual((counted, pool.dropped), (size, False))

    async def test_falls_back_to_the_main_connection(self):
        pool, _, counted, size = await self.download(fail=True)
        self.assertEqual((counted, pool.dropped), (size, True))


class WholeJobTests(NoSleep):
    async def test_run_reports_progress_prints_nothing_and_leaves_no_files(self):
        posted = []

        def handle(request):
            if request.url.path.endswith("/progress"):
                posted.append(json.loads(request.content))
                return httpx.Response(200, json={"ok": True})
            if request.method == "GET":
                return httpx.Response(200, headers={"x-sync-features": "failed"},
                                      json={"map": [{"source": -100, "target": "me"}], "last_message_id": {"-100": 10}})
            return httpx.Response(200, json={"ok": True})

        class Job(FakeClient):
            options = None

            def __init__(self, session, api_id, api_hash, **options):
                super().__init__([11, 12])
                Job.options = options

            async def connect(self): pass
            async def disconnect(self): pass
            async def is_user_authorized(self): return True
            async def get_dialogs(self): return []
            async def get_me(self): return mock.Mock(premium=False)

        real = httpx.AsyncClient
        cfg = sync.Config(1, "hash", "", [], "https://w.test", "s")
        out = io.StringIO()
        with mock.patch.object(sync, "TelegramClient", Job), mock.patch.object(sync, "_OUT", out), \
                mock.patch.object(sync.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle))):
            self.assertEqual(await sync.run(cfg), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(Job.options, sync.CLIENT_OPTIONS)
        self.assertEqual((posted[0]["state"], posted[-1]["state"], posted[-1]["done"], posted[-1]["total"]), ("running", "done", 2, 2))
        self.assertIsNone(retry.hooks.flood)


class TelethonInternalsTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_private_attributes_the_sender_pool_needs_exist(self):
        client = sync.TelegramClient(sync.StringSession(), 1, "x", **sync.CLIENT_OPTIONS)
        for name in ("_get_dc", "_log", "_connection", "_proxy", "_local_addr", "_create_exported_sender", "_call"):
            self.assertTrue(hasattr(client, name), name)
        fast_telethon.MTProtoSender(client.session.auth_key, loggers=client._log)


class ParallelUploadTests(NoSleep):
    async def test_a_failing_extra_connection_falls_back_with_a_fresh_file_id(self):
        class Client:
            def __init__(self):
                self.main = []

            async def _call(self, sender, request):
                raise ValueError("no extra connections")

            async def __call__(self, request):
                self.main.append(request)
                return True

        client, pool = Client(), FakePool([object()] * 4)
        fast = fast_telethon.FastTelethon(client, pool=pool)
        with tempfile.NamedTemporaryFile() as f:
            f.write(os.urandom(11 * 1024 * 1024))
            f.flush()
            uploaded = await fast.upload(f.name)
        self.assertTrue(pool.dropped)
        self.assertEqual(len(client.main), uploaded.parts)
        self.assertEqual({r.file_id for r in client.main}, {uploaded.id})


class ZeroLeakTests(unittest.TestCase):
    def test_cryptg_is_active_and_connection_settings(self):
        self.assertIsNotNone(aes.cryptg)
        self.assertEqual({k: sync.CLIENT_OPTIONS[k] for k in ("connection_retries", "retry_delay", "auto_reconnect")},
                         {"connection_retries": 10, "retry_delay": 3, "auto_reconnect": True})

    def test_successful_job_prints_exactly_two_lines(self):
        out = io.StringIO()

        async def run(cfg):
            return 0

        with mock.patch.object(sync, "silence"), mock.patch.object(sync, "_OUT", out), \
                mock.patch.object(sync, "load_config", lambda: None), mock.patch.object(sync, "run", run):
            sync.main()
        self.assertEqual(out.getvalue().splitlines(), ["Job started", "Job finished: OK"])


if __name__ == "__main__":
    unittest.main()
