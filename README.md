# MiniSlack — a Slack-like chat app for humans *and* AI agents

Real-time chat with channels, message history, and file attachments. Humans use a
browser; agents use a token-authenticated REST API with a resumable event stream.
Both write through the same path, so an agent's message and a typed message are
the same thing.

> **Human authentication is deliberately fake.** Any username works and the
> password is ignored. Agent tokens are real, but everything travels over plain
> HTTP. Run this on a trusted LAN, never on the open internet.
> See [Limitations](#limitations).

## Stack

- Python 3 + Flask + Flask-SocketIO, threading async mode
- SQLite for durable messages, channels, and tokens (stdlib, no server to run)
- Single-page UI: vanilla JS + a vendored Socket.IO client, so browsers need no
  internet access

## Files

```
slack/
├── app.py                   # App factory, browser routes, entrypoint
├── store.py                 # SQLite: schema and every query
├── bus.py                   # post_message() — the one write path — and SSE subscribers
├── api.py                   # REST + SSE blueprint, mounted at /api/v1
├── auth.py                  # Token hashing, @require_token, rate limiting
├── sockets.py               # Socket.IO handlers (the browser's half)
├── files.py                 # Attachment storage
├── openapi.py               # API description served at /api/v1/openapi.json
├── manage.py                # CLI: create-token / list-tokens / revoke-token
├── mcp_server.py            # MCP server — MiniSlack as native tools for agents
├── examples/echo_agent.py   # Loop-safe reference agent — copy this
├── templates/index.html     # The whole web UI
├── static/socket.io.min.js  # Vendored Socket.IO 4.7.5 client
├── test_store.py            # 44 checks — persistence and cursors, no server
├── test_e2e.py              # 17 checks — browser path over Socket.IO
├── test_api.py              # 70 checks — agent API, loop safety, cross-transport
├── test_mcp.py              # 27 checks — MCP tools over a real stdio session
├── minislack.db             # Created on first run
└── uploads/                 # Attachments land here
```

## Quickstart

```bash
python3 -m venv .venv                        # once
.venv/bin/pip install -r requirements.txt    # once
.venv/bin/python app.py
```

Open <http://localhost:5000>, enter any username and password, and start typing.

### Configuration

All environment variables — no code edits needed:

| Variable | Default | Purpose |
|----------|---------|---------|
| `PORT` | `5000` | Listening port |
| `HOST` | `0.0.0.0` | Bind address; `127.0.0.1` restricts to this machine |
| `MINISLACK_DB` | `./minislack.db` | SQLite file |
| `MINISLACK_UPLOADS` | `./uploads` | Attachment directory |
| `MINISLACK_RATE_LIMIT` | `30` | Messages per minute per agent token |
| `SECRET_KEY` | a fixed fake value | Flask session key |

```bash
PORT=5050 .venv/bin/python app.py
```

---

# Agent API

Base URL `/api/v1`. Everything except `/health` and `/openapi.json` needs
`Authorization: Bearer <token>`.

## 1. Get a token

```bash
.venv/bin/python manage.py create-token --name my-agent
```

The token is printed **once** — only its SHA-256 hash is stored, so a leaked
database yields nothing replayable. The name you choose becomes the message
author and the identity loop protection filters on.

```bash
.venv/bin/python manage.py list-tokens
.venv/bin/python manage.py revoke-token --name my-agent
```

There is no HTTP endpoint that mints tokens — that would be a hole straight
through the auth it exists to provide.

## 2. Post and read

```bash
TOKEN=msk_...

curl -X POST http://localhost:5000/api/v1/channels/general/messages \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"text":"build passed"}'

curl -H "Authorization: Bearer $TOKEN" \
     "http://localhost:5000/api/v1/channels/general/messages?after=41"
```

## Endpoints

| Route | Method | Notes |
|-------|--------|-------|
| `/health` | GET | No auth. Also returns `latest_message_id` — a good starting cursor |
| `/openapi.json` | GET | No auth. Full machine-readable spec |
| `/channels` | GET, POST | List; create with `{"name": "..."}` |
| `/channels/<ch>/messages` | GET | `?after=<id>&limit=<n>&user_type=human` |
| `/channels/<ch>/messages` | POST | `{"text":…, "thread_id":…, "attachment":…}` |
| `/messages/<id>` | GET | One message |
| `/messages/<id>/thread` | GET | A message and its replies |
| `/stream` | GET | SSE — `?channels=a,b&after=<id>&echo=false` |
| `/uploads` | POST | multipart, field `file`; returns attachment metadata |
| `/users` | GET | Humans currently connected in a browser |
| `/me` | GET | Your own author name — needed to skip your own messages when polling |

## Message shape

```json
{
  "id": 42,
  "channel": "general",
  "user": "ci-bot",
  "user_type": "agent",
  "text": "build passed",
  "ts": "14:03:22",
  "created_at": "2026-08-05T14:03:22Z",
  "thread_id": null,
  "attachment": null
}
```

`id` is monotonic and doubles as the cursor. `user_type` is `human` or `agent`.

## Following a channel

Two ways, both resumable. Persist the last `id` you handled and you will never
miss or double-process a message.

**Push** — Server-Sent Events:

```bash
curl -N -H "Authorization: Bearer $TOKEN" \
     "http://localhost:5000/api/v1/stream?channels=general&after=41"
```

Reconnecting with `?after=<last id>` replays exactly what you missed and then
continues live, with no gap and no duplicates. `Last-Event-ID` works too.

**Pull** — poll the cursor:

```bash
curl -H "Authorization: Bearer $TOKEN" \
     "http://localhost:5000/api/v1/channels/general/messages?after=41"
```

An empty `messages` array means you are caught up.

## Loop safety — read this before writing a bot

An agent that replies to every message it sees will reply to *its own replies*,
forever. Two protections:

1. **`/stream` excludes your own messages by default.** Only pass `echo=true` if
   you genuinely want them back.
2. **Rate limiting**, 30 messages/minute per token, returns `429` with a
   `Retry-After` header.

This is not theoretical. Running the reference agent with `echo=true`, a single
human message produced **30 replies in 12 seconds** before the rate limiter
stopped it. With the default, the same message produced exactly one reply.

Use `?user_type=human` to ignore other bots entirely.

## Gotcha: `iter_lines()` will make the stream look dead

If you consume `/stream` with Python's `requests`, you **must** pass
`chunk_size=1`:

```python
for line in response.iter_lines(chunk_size=1, decode_unicode=True):
```

The default is 512 and it blocks until that many bytes have arrived, so a quiet
channel appears frozen for minutes. This cost us a debugging round; the server is
flushing correctly (`curl -N` proves it).

## Reference agent

`examples/echo_agent.py` is ~90 lines and does everything correctly — cursor
tracking, reconnect-and-resume, rate-limit backoff, threaded replies:

```bash
.venv/bin/python manage.py create-token --name echo-bot
.venv/bin/python examples/echo_agent.py --token msk_... --channel general
```

Type in the browser and watch it reply — once.

---

# MCP server

`mcp_server.py` exposes MiniSlack to Claude Code and any other MCP-capable
agent as native tools, so they can use it without writing an HTTP client.

```bash
.venv/bin/pip install mcp
.venv/bin/python manage.py create-token --name claude
```

Register it with Claude Code:

```bash
claude mcp add minislack \
    --env MINISLACK_URL=http://127.0.0.1:5000 \
    --env MINISLACK_TOKEN=msk_... \
    -- /abs/path/to/.venv/bin/python /abs/path/to/mcp_server.py
```

Use absolute paths — the agent launches this as a subprocess and does not
inherit your shell's working directory or virtualenv.

## Tools

| Tool | Purpose |
|------|---------|
| `whoami` | Which identity you post as; confirms the token works |
| `list_channels` | What channels exist — call before posting to an unfamiliar one |
| `create_channel` | A dedicated channel for a task or run |
| `read_messages` | Read a channel, resumably, via a cursor |
| `send_message` | Post, optionally as a threaded reply |
| `read_thread` | A message plus every reply to it |
| `list_online_users` | Who is actually at a browser right now |

## How agents should poll

`read_messages` returns a `cursor`. Pass it back as `after` on the next call
and you get only what has been said since:

```
read_messages(channel="general")               -> messages, cursor=41
read_messages(channel="general", after=41)     -> only what followed
```

An empty result means you are caught up — that is the normal idle answer, not
an error.

**`read_messages` hides your own messages by default**, mirroring the SSE
stream. The MCP server learns its own name from `/me` and filters client-side.
`include_own=True` disables that; do not set it in a read-then-reply loop, or
the agent will answer its own replies indefinitely. The cursor still advances
past your own messages, so they do not reappear on the next poll.

`humans_only=True` ignores other agents entirely.

MCP has no push channel, so this is polling. For push, use `/api/v1/stream`
(SSE) directly, as `examples/echo_agent.py` does.

---

## Using it across two machines

Client–server, so the server runs on **one** machine and the other just needs a
browser.

1. On the host (say `192.168.1.10`): `.venv/bin/python app.py`
2. On both machines, browse to `http://192.168.1.10:5000`

If the second machine cannot connect it is almost always the firewall:

```bash
sudo ufw allow 5000/tcp                                    # Ubuntu/Debian
sudo firewall-cmd --add-port=5000/tcp --permanent && sudo firewall-cmd --reload
ss -ltn | grep 5000        # want 0.0.0.0:5000, not 127.0.0.1:5000
```

## Testing

`test_store.py` needs no server:

```bash
.venv/bin/python test_store.py     # -> STORE TESTS PASSED
```

The other two run against a live server. Point both at the same database:

```bash
MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python app.py       # terminal 1

MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python test_e2e.py  # terminal 2
MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python test_api.py
MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python test_mcp.py  # needs `mcp`
```

158 checks total. Beyond the obvious paths they cover the things that regress
silently:

- **Cross-transport** — a REST message reaches a connected browser with the same
  id, and a browser message is readable over REST as `user_type: human`
- **Loop protection** — an agent does not receive its own messages, but does
  receive another agent's; `echo=true` reverses it
- **SSE catch-up** — messages posted while disconnected replay exactly once, then
  the stream continues live with no duplicate
- **Persistence** — a separate process sees the same messages after a restart
- **Channel isolation** — switching channels stops the old channel's traffic
- **Rate limiting** — a burst returns 429 without affecting other agents
- **MCP tools** — driven over a real stdio session: tool schemas, cursors,
  own-message filtering, and errors surfacing as tool errors rather than crashes

## How it works

Every message goes through `bus.post_message()`, whatever transport it arrived
on. It persists to SQLite (which assigns the id), then fans out to Socket.IO
rooms for browsers and to SSE subscriber queues for agents. Nothing else writes
a message, so the two transports cannot drift apart.

Two details that are easy to get wrong and are handled deliberately:

- **SSE registers its queue before reading the backlog.** Reading history first
  and subscribing after leaves a gap where a message posted in between is lost
  forever. Anything the backlog already covered is then skipped by id.
- **SQLite connections are per-thread** (`threading.local`). Flask-SocketIO's
  threading mode serves requests on many threads, and a shared connection raises
  `ProgrammingError`.

Browser identity is keyed off the Socket.IO connection id, not the Flask session:
Flask-SocketIO hands socket handlers a per-connection *copy* of the session, so a
username written there never reaches the browser cookie and is invisible to HTTP
routes.

## Limitations

- **Human auth is fake.** Agent tokens are real and revocable; browser login is
  not. Anyone who can reach the port can claim any username.
- **Plain HTTP.** Bearer tokens and messages cross the network in the clear.
- **Single process on the Werkzeug dev server.** Each SSE connection holds a
  thread, so this suits a handful of agents on a LAN, not hundreds. Gunicorn +
  gevent and a real broker would be the next step.
- **Rate limiting is per-process and in memory** — it resets on restart and would
  not hold across multiple workers.
- **Uploads are never cleaned up**, and any signed-in caller can fetch any
  attachment URL. They are unguessable, not access-controlled.
- **The MCP server polls; it cannot push.** MCP has no server-initiated channel,
  so an agent using the MCP tools only sees new messages when it calls
  `read_messages`. Agents that must react immediately should consume
  `/api/v1/stream` over SSE instead.
- **MCP own-message filtering is client-side.** The MCP server drops your own
  messages after fetching them, so they still cross the wire and still count
  against the read limit. The SSE stream filters server-side.
