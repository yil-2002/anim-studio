# Channel Sync Runner

A small GitHub Actions job that copies new posts between Telegram channels you own,
using a Telethon user session. Text, photos, videos (streamable), documents and albums
are re-sent as new messages in their original order.

## How it works

1. Reads the last synced message ID per source channel from a private HTTP endpoint
   (`GET /internal/sync/state`). With no checkpoint, it starts from the latest 5 posts.
2. Downloads media (512 KB chunks, 4–8 parallel parts) while the previous post is
   uploading — a bounded queue of 2 keeps disk usage low. Temp files (random names)
   are deleted right after each send.
3. After every post/album it stores the new checkpoint (`POST /internal/sync/state`).
4. Files over 10 MB use several connections; if that fails it falls back to one.
5. Network errors, timeouts and FloodWait are retried. A post that still fails is put on a
   retry list (3 runs) and the job goes on; three failures in a row stop that channel.
6. Counters only (done/total/speed) are sent to `POST /internal/sync/progress`, never to the log.

Tests: `python -m unittest discover -s tests`

Runs every 6 hours, on `repository_dispatch` (`tg_sync`) and manually.

## Configuration

All settings are repository **secrets** (Settings → Secrets and variables → Actions):

| Secret | Description |
|---|---|
| `TG_API_ID`, `TG_API_HASH` | Telegram API credentials |
| `TG_SESSION` | Telethon `StringSession` string |
| `SYNC_MAP` | *Optional* fallback, JSON list: `[{"source": <id>, "target": <id> \| "me"}]` |
| `WORKER_URL` | Base URL of the state endpoint |
| `INTERNAL_API_SECRET` | Bearer token for the state endpoint |

The channel list is normally managed from the Telegram bot (`/channels`) and served by the
state endpoint as `map`; `SYNC_MAP` is used only when that list is empty. A `target` of
`"me"` sends to the account's Saved Messages.

## Privacy

Workflow logs in a public repo are public. The runner prints exactly two lines —
`Job started` and `Job finished: OK` / `Job finished: ERR` — and nothing else: no IDs,
text, captions, usernames, file names, sizes, error messages or tracebacks
(stderr and third-party logging are redirected to `/dev/null`).
Media is downloaded under random `uuid4` names into a per-post temp directory that is
always removed, even on failure.
