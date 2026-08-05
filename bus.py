"""
The one path a message takes, whatever transport it arrived on.

A message posted by a browser over Socket.IO and one posted by an agent over
REST must end up identical and reach everyone. Both call post_message(), which
persists first (assigning the id) and then fans out to Socket.IO rooms and SSE
subscribers. Nothing else is allowed to write a message.
"""

import queue
import threading

import store

MAX_MESSAGE_LEN = 4000
# Bounded so one stalled agent cannot grow a queue until the process dies.
SUBSCRIBER_QUEUE_SIZE = 1000

_socketio = None
_subscribers = []
_lock = threading.Lock()


class BusError(Exception):
    """A message was rejected. The text is safe to show to the caller."""


def init(socketio):
    """Give the bus the SocketIO instance to broadcast browser events on."""
    global _socketio
    _socketio = socketio


# --------------------------------------------------------------------------
# SSE subscribers
# --------------------------------------------------------------------------


class Subscriber:
    """One live SSE connection's view of the firehose.

    `exclude_user` is the loop guard: an agent streaming its own channel would
    otherwise see its own replies and reply to them forever.
    """

    def __init__(self, channels=None, exclude_user=None, user_type=None):
        self.queue = queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        self.channels = set(channels) if channels else None  # None = every channel
        self.exclude_user = exclude_user
        self.user_type = user_type
        self.dropped = 0

    def matches(self, msg):
        if self.channels is not None and msg["channel"] not in self.channels:
            return False
        if self.exclude_user is not None and msg["user"] == self.exclude_user:
            return False
        if self.user_type is not None and msg["user_type"] != self.user_type:
            return False
        return True

    def deliver(self, msg):
        try:
            self.queue.put_nowait(msg)
        except queue.Full:
            # The consumer has fallen behind. Drop rather than block the
            # poster; the agent can catch up with ?after=<last id it saw>.
            self.dropped += 1


def subscribe(channels=None, exclude_user=None, user_type=None):
    sub = Subscriber(channels, exclude_user, user_type)
    with _lock:
        _subscribers.append(sub)
    return sub


def unsubscribe(sub):
    with _lock:
        if sub in _subscribers:
            _subscribers.remove(sub)


def subscriber_count():
    with _lock:
        return len(_subscribers)


# --------------------------------------------------------------------------
# Posting
# --------------------------------------------------------------------------


def _normalise_attachment(attachment):
    if not attachment or not isinstance(attachment, dict):
        return None
    return {
        "filename": attachment.get("filename", ""),
        "original_name": attachment.get("original_name", ""),
        "url": attachment.get("url", ""),
        "size": attachment.get("size", 0),
    }


def post_message(channel, user, text, attachment=None, user_type="human", thread_id=None):
    """Validate, persist, and broadcast a message. Returns the stored message.

    Raises BusError with a caller-safe message when the input is rejected.
    """
    if not store.channel_exists(channel):
        raise BusError(f"No such channel: {channel}")

    text = (text or "").strip()[:MAX_MESSAGE_LEN]
    attachment = _normalise_attachment(attachment)
    if not text and not attachment:
        raise BusError("Message must have text or an attachment")

    if thread_id is not None:
        parent = store.get_message(thread_id)
        if parent is None:
            raise BusError(f"No such message to reply to: {thread_id}")
        if parent["channel"] != channel:
            raise BusError("Cannot reply across channels")
        # Replying to a reply attaches to the same root, so threads stay flat
        # and an agent never has to walk a chain to find the conversation.
        thread_id = parent["thread_id"] or parent["id"]

    msg = store.insert_message(
        channel=channel,
        user=user,
        text=text,
        user_type=user_type,
        thread_id=thread_id,
        attachment=attachment,
    )

    # Browsers.
    if _socketio is not None:
        _socketio.emit("new_message", msg, room=channel)

    # Agents. Snapshot under the lock, deliver outside it, so a slow consumer
    # never holds up another poster.
    with _lock:
        targets = list(_subscribers)
    for sub in targets:
        if sub.matches(msg):
            sub.deliver(msg)

    return msg
