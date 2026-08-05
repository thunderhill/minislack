"""
The agent-facing REST API, mounted at /api/v1.

Everything here is token-authenticated except /health and /openapi.json.
Writes go through bus.post_message() — the same path the browser uses — so a
message posted here is indistinguishable from one typed into the UI apart from
its user_type.
"""

import json
import queue
import re

from flask import Blueprint, Response, g, jsonify, make_response, request

import auth
import bus
import files
import sockets
import store
from openapi import OPENAPI_SPEC

api_bp = Blueprint("api", __name__, url_prefix="/api/v1")

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
# Long enough to be quiet, short enough that dead connections and idle proxies
# both notice. Sent as an SSE comment, which clients ignore.
SSE_HEARTBEAT_SECONDS = 15
SSE_BACKLOG_LIMIT = 500

CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _limit_arg():
    limit = request.args.get("limit", default=DEFAULT_LIMIT, type=int) or DEFAULT_LIMIT
    return max(1, min(limit, MAX_LIMIT))


def _bad_request(message):
    return jsonify(ok=False, error=message), 400


# --------------------------------------------------------------------------
# Unauthenticated
# --------------------------------------------------------------------------


@api_bp.route("/health")
def health():
    return jsonify(
        ok=True,
        service="minislack",
        api_version="v1",
        time=store.utcnow(),
        latest_message_id=store.max_message_id(),
    )


@api_bp.route("/openapi.json")
def openapi():
    """Machine-readable API description, so an agent can discover the API."""
    return jsonify(OPENAPI_SPEC)


# --------------------------------------------------------------------------
# Channels
# --------------------------------------------------------------------------


@api_bp.route("/channels", methods=["GET"])
@auth.require_token
def list_channels():
    return jsonify(ok=True, channels=store.list_channels())


@api_bp.route("/channels", methods=["POST"])
@auth.require_token
def create_channel():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip().lower()
    if not CHANNEL_NAME_RE.match(name):
        return _bad_request(
            "Channel name must be 1-32 chars of a-z, 0-9, _ or -, starting alphanumeric"
        )
    created = store.create_channel(name, g.agent_name)
    return jsonify(ok=True, channel=name, created=created), (201 if created else 200)


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


@api_bp.route("/channels/<channel>/messages", methods=["GET"])
@auth.require_token
def get_messages(channel):
    """Read a channel.

    `after` is the resume cursor: pass the last id you processed and you get
    only what followed. An empty list means you are caught up.
    """
    if not store.channel_exists(channel):
        return jsonify(ok=False, error=f"No such channel: {channel}"), 404

    messages = store.get_messages(
        channel=channel,
        after=request.args.get("after", type=int),
        limit=_limit_arg(),
        user_type=request.args.get("user_type"),
    )
    return jsonify(
        ok=True,
        channel=channel,
        messages=messages,
        cursor=messages[-1]["id"] if messages else request.args.get("after", type=int),
    )


@api_bp.route("/channels/<channel>/messages", methods=["POST"])
@auth.require_token
def post_message(channel):
    wait = auth.check_rate_limit(g.agent_name)
    if wait:
        response = make_response(
            jsonify(
                ok=False,
                error=f"Rate limit exceeded ({auth.RATE_LIMIT_PER_MINUTE}/min)",
            ),
            429,
        )
        response.headers["Retry-After"] = str(wait)
        return response

    data = request.get_json(silent=True) or {}
    try:
        message = bus.post_message(
            channel=channel,
            user=g.agent_name,
            text=data.get("text"),
            attachment=data.get("attachment"),
            user_type="agent",
            thread_id=data.get("thread_id"),
        )
    except bus.BusError as exc:
        return _bad_request(str(exc))
    return jsonify(ok=True, message=message), 201


@api_bp.route("/messages/<int:message_id>", methods=["GET"])
@auth.require_token
def get_message(message_id):
    message = store.get_message(message_id)
    if message is None:
        return jsonify(ok=False, error="No such message"), 404
    return jsonify(ok=True, message=message)


@api_bp.route("/messages/<int:message_id>/thread", methods=["GET"])
@auth.require_token
def get_thread(message_id):
    if store.get_message(message_id) is None:
        return jsonify(ok=False, error="No such message"), 404
    return jsonify(ok=True, messages=store.get_thread(message_id, _limit_arg()))


# --------------------------------------------------------------------------
# Uploads and presence
# --------------------------------------------------------------------------


@api_bp.route("/uploads", methods=["POST"])
@auth.require_token
def upload():
    """Agent equivalent of the browser's /upload, authenticated by token.

    Returns attachment metadata to pass straight back as the `attachment`
    field when posting a message.
    """
    if "file" not in request.files:
        return _bad_request("No file part")
    file = request.files["file"]
    if not file or not file.filename:
        return _bad_request("No file selected")
    return jsonify(ok=True, attachment=files.save_upload(file)), 201


@api_bp.route("/users", methods=["GET"])
@auth.require_token
def users():
    return jsonify(ok=True, users=sorted(set(sockets.online_users.values())))


@api_bp.route("/me", methods=["GET"])
@auth.require_token
def me():
    """Identify the calling token.

    An agent needs its own author name to recognise (and skip) its own
    messages when polling. The SSE stream does that server-side; a polling
    client has to do it itself, and cannot without knowing who it is.
    """
    return jsonify(
        ok=True,
        name=g.agent_name,
        user_type="agent",
        rate_limit_per_minute=auth.RATE_LIMIT_PER_MINUTE,
    )


# --------------------------------------------------------------------------
# SSE stream
# --------------------------------------------------------------------------


def _sse_event(message):
    # The id: field lets a client reconnect with Last-Event-ID and resume.
    return f"id: {message['id']}\nevent: message\ndata: {json.dumps(message)}\n\n"


@api_bp.route("/stream")
@auth.require_token
def stream():
    """Live message stream as Server-Sent Events.

    By default you do NOT receive your own messages. An agent that replies to
    everything it sees would otherwise reply to its own replies forever. Pass
    ?echo=true only if you genuinely want them back.
    """
    raw_channels = request.args.get("channels")
    channels = [c.strip() for c in raw_channels.split(",") if c.strip()] if raw_channels else None
    user_type = request.args.get("user_type")
    echo = request.args.get("echo", "false").lower() in ("1", "true", "yes")

    after = request.args.get("after", type=int)
    if after is None and request.headers.get("Last-Event-ID", "").isdigit():
        after = int(request.headers["Last-Event-ID"])

    if channels:
        unknown = [c for c in channels if not store.channel_exists(c)]
        if unknown:
            return jsonify(ok=False, error=f"No such channel: {unknown[0]}"), 404

    agent_name = g.agent_name
    exclude_user = None if echo else agent_name

    # Register BEFORE reading the backlog. If we read history first and
    # subscribed after, any message posted in between would fall in the gap
    # and never be delivered.
    subscriber = bus.subscribe(channels, exclude_user=exclude_user, user_type=user_type)

    def generate():
        try:
            highest_sent = 0
            if after is not None:
                for message in store.get_messages_across(
                    channels, after, SSE_BACKLOG_LIMIT, user_type
                ):
                    if exclude_user is not None and message["user"] == exclude_user:
                        continue
                    highest_sent = message["id"]
                    yield _sse_event(message)

            yield ": connected\n\n"

            while True:
                try:
                    message = subscriber.queue.get(timeout=SSE_HEARTBEAT_SECONDS)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                # Skip anything the backlog replay already covered.
                if message["id"] <= highest_sent:
                    continue
                highest_sent = message["id"]
                yield _sse_event(message)
        finally:
            bus.unsubscribe(subscriber)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # stop nginx buffering the stream
        },
    )
