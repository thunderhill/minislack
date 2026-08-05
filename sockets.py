"""
Socket.IO handlers — the browser UI's half of the app.

These no longer store or broadcast anything themselves. They validate who is
speaking and hand off to bus.post_message(), so a browser message and an agent
message travel exactly the same path.
"""

from flask import request
from flask_socketio import emit, join_room, leave_room

import bus
import store

MAX_HISTORY = 200
MAX_USERNAME_LEN = 32

# Who is on the other end of each socket. This is the single source of truth
# for browser identity: Flask-SocketIO hands socket handlers a per-connection
# *copy* of the Flask session, so a username written there never reaches the
# browser cookie and is invisible to HTTP routes.
online_users = {}  # sid -> username
current_channel = {}  # sid -> the channel this socket is joined to


def broadcast_user_list(socketio):
    socketio.emit("user_list", {"users": sorted(set(online_users.values()))})


def register(socketio):
    """Attach every Socket.IO handler to the given server."""

    @socketio.on("login")
    def handle_login(data):
        """Fake authentication: any non-empty username, password ignored."""
        username = (data.get("username") or "").strip()
        if not username:
            emit("login_response", {"ok": False, "error": "Username is required"})
            return
        if len(username) > MAX_USERNAME_LEN:
            emit("login_response", {"ok": False, "error": "Username is too long"})
            return

        online_users[request.sid] = username
        emit(
            "login_response",
            {"ok": True, "username": username, "channels": store.list_channels()},
        )
        broadcast_user_list(socketio)

    @socketio.on("join_channel")
    def handle_join(data):
        if request.sid not in online_users:
            return
        channel = data.get("channel")
        if not store.channel_exists(channel):
            return

        # Leave the previous room first. Without this a socket accumulates
        # every channel it has ever opened and keeps receiving their traffic.
        previous = current_channel.get(request.sid)
        if previous and previous != channel:
            leave_room(previous)

        join_room(channel)
        current_channel[request.sid] = channel
        emit(
            "channel_history",
            {"channel": channel, "messages": store.get_recent(channel, MAX_HISTORY)},
        )

    @socketio.on("send_message")
    def handle_message(data):
        username = online_users.get(request.sid)
        if not username:
            return
        try:
            bus.post_message(
                channel=data.get("channel"),
                user=username,
                text=data.get("text"),
                attachment=data.get("attachment"),
                user_type="human",
            )
        except bus.BusError:
            # A browser cannot usefully act on these (bad channel, empty body),
            # and the old handler silently ignored them too.
            return

    @socketio.on("disconnect")
    def handle_disconnect(*_args):
        # *_args absorbs the disconnect reason Flask-SocketIO >= 5.5 passes.
        current_channel.pop(request.sid, None)
        if online_users.pop(request.sid, None):
            broadcast_user_list(socketio)
