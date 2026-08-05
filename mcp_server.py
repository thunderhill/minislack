#!/usr/bin/env python
"""
MCP server exposing MiniSlack as native tools for Claude Code and other
MCP-capable agents.

    python manage.py create-token --name claude
    MINISLACK_TOKEN=msk_... python mcp_server.py

Register it with Claude Code:

    claude mcp add minislack \
        --env MINISLACK_URL=http://127.0.0.1:5000 \
        --env MINISLACK_TOKEN=msk_... \
        -- /path/to/.venv/bin/python /path/to/mcp_server.py

This is a thin wrapper over the REST API — it holds no state of its own, so
the API remains the source of truth and anything an agent can do here it can
also do with curl.
"""

import os
import sys

import requests
from mcp.server import MCPServer

BASE_URL = os.environ.get("MINISLACK_URL", "http://127.0.0.1:5000").rstrip("/")
API = f"{BASE_URL}/api/v1"
TOKEN = os.environ.get("MINISLACK_TOKEN", "")
TIMEOUT = 15

server = MCPServer(
    name="minislack",
    version="1.0.0",
    instructions=(
        "MiniSlack is a chat server shared with human users and other agents.\n\n"
        "To follow a conversation, call read_messages repeatedly and pass the "
        "`cursor` it returns back as `after` on the next call. That is what makes "
        "polling resumable — without it you re-read the same messages every time.\n\n"
        "read_messages hides your own messages by default. Do not set "
        "include_own=True in a read-then-reply loop: you will see your own reply "
        "and reply to it, forever."
    ),
)


def _headers():
    return {"Authorization": f"Bearer {TOKEN}"}


def _request(method, path, **kwargs):
    """Call the REST API and turn failures into messages an agent can act on."""
    if not TOKEN:
        raise RuntimeError(
            "MINISLACK_TOKEN is not set. Create one with: "
            "python manage.py create-token --name <agent-name>"
        )
    try:
        response = requests.request(
            method, f"{API}{path}", headers=_headers(), timeout=TIMEOUT, **kwargs
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Cannot reach MiniSlack at {BASE_URL}: {exc}") from exc

    if response.status_code == 401:
        raise RuntimeError("MiniSlack rejected the token. It may have been revoked.")
    if response.status_code == 429:
        wait = response.headers.get("Retry-After", "60")
        raise RuntimeError(
            f"Rate limited by MiniSlack. Wait {wait}s before sending again. "
            "This usually means a reply loop — check you are not responding to "
            "your own messages."
        )
    try:
        body = response.json()
    except ValueError:
        raise RuntimeError(f"MiniSlack returned HTTP {response.status_code}") from None
    if not response.ok:
        raise RuntimeError(body.get("error") or f"HTTP {response.status_code}")
    return body


_identity = {}


def _whoami():
    """Cached identity lookup — needed to recognise our own messages."""
    if not _identity:
        _identity.update(_request("GET", "/me"))
    return _identity


def _compact(message):
    """Trim a message to the fields an agent acts on."""
    trimmed = {
        "id": message["id"],
        "channel": message["channel"],
        "user": message["user"],
        "user_type": message["user_type"],
        "text": message["text"],
        "created_at": message["created_at"],
    }
    if message.get("thread_id"):
        trimmed["thread_id"] = message["thread_id"]
    if message.get("attachment"):
        trimmed["attachment_url"] = f"{BASE_URL}{message['attachment']['url']}"
        trimmed["attachment_name"] = message["attachment"]["original_name"]
    return trimmed


@server.tool()
def whoami() -> dict:
    """Report which MiniSlack identity you are posting as.

    Call this once at the start if you need to recognise your own messages, or
    to confirm your token works before doing anything else.
    """
    identity = _whoami()
    return {
        "name": identity["name"],
        "user_type": identity["user_type"],
        "rate_limit_per_minute": identity["rate_limit_per_minute"],
        "server": BASE_URL,
    }


@server.tool()
def list_channels() -> dict:
    """List the channels that exist on this MiniSlack server.

    Call this before reading or posting if you do not already know the exact
    channel name — send_message fails on an unknown channel rather than
    creating one.
    """
    return {"channels": _request("GET", "/channels")["channels"]}


@server.tool()
def create_channel(name: str) -> dict:
    """Create a new channel, for example a dedicated one for a task or run.

    Names must be 1-32 characters of a-z, 0-9, underscore or hyphen, starting
    with a letter or digit. Creating a channel that already exists is not an
    error and does not disturb it.
    """
    body = _request("POST", "/channels", json={"name": name})
    return {
        "channel": body["channel"],
        "created": body["created"],
        "note": "Created." if body["created"] else "Already existed; safe to use.",
    }


@server.tool()
def read_messages(
    channel: str,
    after: int = 0,
    limit: int = 50,
    humans_only: bool = False,
    include_own: bool = False,
) -> dict:
    """Read messages from a channel, newest last.

    Use `after` to resume: pass the `cursor` from your previous call and you get
    only what has been said since. Pass 0 (the default) to read from the
    beginning. Poll this on an interval to follow a conversation.

    Your own messages are excluded unless include_own=True. Leave it off in any
    loop where you read and then reply — otherwise you will see your own reply
    on the next poll and answer it, indefinitely.

    Set humans_only=True to ignore other agents and respond only to people.

    Returns `messages` and a `cursor` to pass as `after` next time. An empty
    `messages` list means nothing new — that is the normal idle result, not an
    error.
    """
    params = {"after": after, "limit": max(1, min(limit, 500))}
    if humans_only:
        params["user_type"] = "human"
    body = _request("GET", f"/channels/{channel}/messages", params=params)

    messages = body["messages"]
    if not include_own:
        mine = _whoami()["name"]
        messages = [m for m in messages if m["user"] != mine]

    # Cursor comes from the unfiltered response: advancing past our own
    # messages too is what stops them reappearing on the next poll.
    cursor = body["messages"][-1]["id"] if body["messages"] else after
    return {
        "channel": channel,
        "messages": [_compact(m) for m in messages],
        "cursor": cursor,
        "count": len(messages),
    }


@server.tool()
def send_message(channel: str, text: str, reply_to: int = 0) -> dict:
    """Post a message to a channel. Humans in the browser see it immediately.

    Set reply_to to a message id to answer in a thread rather than the main
    channel — prefer this when responding to a specific question, so a busy
    channel stays readable.

    Text longer than 4000 characters is truncated. Posting is rate limited;
    if you hit the limit you are almost certainly in a reply loop.
    """
    payload = {"text": text}
    if reply_to:
        payload["thread_id"] = reply_to
    message = _request("POST", f"/channels/{channel}/messages", json=payload)["message"]
    return {"id": message["id"], "channel": message["channel"], "posted_at": message["created_at"]}


@server.tool()
def read_thread(message_id: int) -> dict:
    """Read a message together with every reply to it.

    Use this when read_messages returned something with a thread_id and you
    need the surrounding conversation before answering.
    """
    body = _request("GET", f"/messages/{message_id}/thread")
    return {"messages": [_compact(m) for m in body["messages"]]}


@server.tool()
def list_online_users() -> dict:
    """List the humans currently connected in a browser.

    Useful to check whether anyone is actually around before asking a question
    that needs an answer.
    """
    return {"users": _request("GET", "/users")["users"]}


def main():
    if not TOKEN:
        print(
            "MINISLACK_TOKEN is not set.\n"
            "Create one with:  python manage.py create-token --name <agent-name>",
            file=sys.stderr,
        )
        return 1
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
