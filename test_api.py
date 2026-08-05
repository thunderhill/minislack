"""
End-to-end tests for the agent API. Start the server first, then run this.

    MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python app.py    # terminal 1
    MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python test_api.py

The test mints its own tokens by writing to the same SQLite file the server
reads, so MINISLACK_DB must match in both terminals.
"""

import json
import os
import sys
import threading
import time
import uuid

import requests
import socketio as socketio_client

import auth
import store

BASE_URL = os.environ.get("BASE_URL", f"http://127.0.0.1:{os.environ.get('PORT', '5000')}")
API = f"{BASE_URL}/api/v1"
TIMEOUT = 5.0
QUIET_PERIOD = 2.0

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
        failures.append(name)


def hdr(token):
    return {"Authorization": f"Bearer {token}"}


class SSEClient:
    """Reads an SSE stream on a background thread and collects the messages."""

    def __init__(self, token, **params):
        self.messages = []
        self.connected = threading.Event()
        # A consumed-index under a condition, not an Event. post() does not
        # return until the server has already queued the message, so an
        # Event-based waiter routinely clears the very signal it is about to
        # wait on and then blocks forever.
        self._cond = threading.Condition()
        self._consumed = 0
        self.response = requests.get(
            f"{API}/stream", headers=hdr(token), params=params, stream=True, timeout=30
        )
        self.response.raise_for_status()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            # chunk_size=1 is essential. iter_lines() defaults to 512 and
            # blocks until that many bytes arrive, so a low-traffic SSE stream
            # appears dead until half a kilobyte has accumulated. Any agent
            # using requests to consume /stream needs this too.
            for line in self.response.iter_lines(chunk_size=1, decode_unicode=True):
                if line is None:
                    continue
                if line.startswith(": connected"):
                    self.connected.set()
                elif line.startswith("data: "):
                    with self._cond:
                        self.messages.append(json.loads(line[len("data: "):]))
                        self._cond.notify_all()
        except Exception:
            pass  # closed from another thread while blocked on read

    def wait_connected(self):
        return self.connected.wait(TIMEOUT)

    def wait_for_message(self, timeout=TIMEOUT):
        """Return the next unconsumed message, or None if none arrives in time."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._consumed >= len(self.messages):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)
            message = self.messages[self._consumed]
            self._consumed += 1
            return message

    def drain(self):
        """Mark everything received so far as consumed."""
        with self._cond:
            self._consumed = len(self.messages)

    def expect_nothing(self, timeout=QUIET_PERIOD):
        time.sleep(timeout)
        with self._cond:
            return self._consumed >= len(self.messages)

    def close(self):
        try:
            self.response.close()
        except Exception:
            pass


def post(token, channel, **body):
    return requests.post(
        f"{API}/channels/{channel}/messages", headers=hdr(token), json=body, timeout=TIMEOUT
    )


def send_as_human(username, channel, text):
    """Send one message over Socket.IO as a browser would, then disconnect.

    Used to produce genuine user_type=human traffic, which the REST API
    cannot create — every API message is by definition an agent message.
    """
    client = socketio_client.Client()
    joined = threading.Event()
    client.on("channel_history", lambda _data: joined.set())
    client.connect(BASE_URL, wait_timeout=TIMEOUT)
    client.emit("login", {"username": username, "password": "x"})
    time.sleep(0.3)
    client.emit("join_channel", {"channel": channel})
    joined.wait(TIMEOUT)
    client.emit("send_message", {"channel": channel, "text": text})
    time.sleep(0.4)
    client.disconnect()


def main():
    try:
        requests.get(f"{API}/health", timeout=TIMEOUT)
    except requests.RequestException as exc:
        print(f"Cannot reach {API} — is the server running?  ({exc})")
        return 1

    # Unique names so repeated runs never collide on rate-limit state.
    run = uuid.uuid4().hex[:6]
    store.init_db()
    token_one = auth.create_token(f"agent-one-{run}")
    token_two = auth.create_token(f"agent-two-{run}")
    doomed = auth.create_token(f"doomed-{run}")
    name_one = f"agent-one-{run}"

    print("\nUnauthenticated endpoints")
    health = requests.get(f"{API}/health", timeout=TIMEOUT)
    check("GET /health needs no token", health.status_code == 200 and health.json()["ok"])
    check("health reports the latest message id", "latest_message_id" in health.json())
    spec = requests.get(f"{API}/openapi.json", timeout=TIMEOUT)
    check("GET /openapi.json needs no token", spec.status_code == 200)
    check("the spec describes /stream", "/stream" in spec.json().get("paths", {}))

    print("\nAuthentication")
    check("no token is 401", requests.get(f"{API}/channels", timeout=TIMEOUT).status_code == 401)
    check("garbage token is 401",
          requests.get(f"{API}/channels", headers=hdr("msk_nonsense"), timeout=TIMEOUT).status_code == 401)
    check("wrong scheme is 401",
          requests.get(f"{API}/channels", headers={"Authorization": token_one}, timeout=TIMEOUT).status_code == 401)
    ok = requests.get(f"{API}/channels", headers=hdr(token_one), timeout=TIMEOUT)
    check("valid token is 200", ok.status_code == 200)
    check("channels come back in creation order",
          ok.json()["channels"][:3] == ["general", "random", "dev"], f"got {ok.json()['channels'][:3]}")

    store.revoke_token(f"doomed-{run}")
    check("revoked token is 401",
          requests.get(f"{API}/channels", headers=hdr(doomed), timeout=TIMEOUT).status_code == 401)

    identity = requests.get(f"{API}/me", headers=hdr(token_one), timeout=TIMEOUT)
    check("GET /me reports the caller's name",
          identity.status_code == 200 and identity.json()["name"] == name_one,
          f"HTTP {identity.status_code}: {identity.text[:120]}")
    check("GET /me reports the rate limit", identity.json()["rate_limit_per_minute"] > 0)
    check("GET /me needs a token",
          requests.get(f"{API}/me", timeout=TIMEOUT).status_code == 401)

    print("\nPosting and reading")
    created = post(token_one, "general", text="hello from the api")
    check("POST returns 201", created.status_code == 201, f"HTTP {created.status_code}: {created.text[:200]}")
    message = created.json()["message"]
    check("the message has an id", isinstance(message.get("id"), int))
    check("the author is the token name", message["user"] == name_one)
    check("user_type is agent", message["user_type"] == "agent")
    check("created_at is present", message["created_at"].endswith("Z"))

    listing = requests.get(f"{API}/channels/general/messages", headers=hdr(token_one), timeout=TIMEOUT)
    check("GET lists the message", message["id"] in [m["id"] for m in listing.json()["messages"]])
    check("GET returns a cursor", listing.json()["cursor"] is not None)

    single = requests.get(f"{API}/messages/{message['id']}", headers=hdr(token_one), timeout=TIMEOUT)
    check("GET /messages/<id> works", single.status_code == 200 and single.json()["message"]["id"] == message["id"])
    check("unknown message is 404",
          requests.get(f"{API}/messages/99999999", headers=hdr(token_one), timeout=TIMEOUT).status_code == 404)

    print("\nCursors")
    second = post(token_one, "general", text="second").json()["message"]
    after = requests.get(f"{API}/channels/general/messages", headers=hdr(token_one),
                         params={"after": message["id"]}, timeout=TIMEOUT).json()["messages"]
    check("after=<id> excludes that id", all(m["id"] > message["id"] for m in after))
    check("after=<id> includes what followed", second["id"] in [m["id"] for m in after])
    caught_up = requests.get(f"{API}/channels/general/messages", headers=hdr(token_one),
                             params={"after": second["id"]}, timeout=TIMEOUT).json()["messages"]
    check("caught up returns an empty list", caught_up == [])

    print("\nValidation")
    check("empty message is 400", post(token_one, "general", text="   ").status_code == 400)
    check("unknown channel on POST is 400", post(token_one, "nope", text="hi").status_code == 400)
    check("unknown channel on GET is 404",
          requests.get(f"{API}/channels/nope/messages", headers=hdr(token_one), timeout=TIMEOUT).status_code == 404)
    long_text = "x" * 5000
    clamped = post(token_one, "general", text=long_text).json()["message"]
    check("over-long text is clamped to 4000", len(clamped["text"]) == 4000, f"got {len(clamped['text'])}")

    print("\nChannels")
    new_channel = f"run-{run}"
    first_create = requests.post(f"{API}/channels", headers=hdr(token_one), json={"name": new_channel}, timeout=TIMEOUT)
    check("creating a channel is 201", first_create.status_code == 201 and first_create.json()["created"])
    again = requests.post(f"{API}/channels", headers=hdr(token_one), json={"name": new_channel}, timeout=TIMEOUT)
    check("creating it again is 200 with created=false", again.status_code == 200 and not again.json()["created"])
    check("invalid channel name is 400",
          requests.post(f"{API}/channels", headers=hdr(token_one), json={"name": "Bad Name!"},
                        timeout=TIMEOUT).status_code == 400)
    check("agents can post to a channel they created",
          post(token_one, new_channel, text="fresh channel").status_code == 201)

    print("\nThreads")
    root = post(token_one, "general", text="question?").json()["message"]
    reply = post(token_two, "general", text="answer", thread_id=root["id"]).json()["message"]
    check("the reply records thread_id", reply["thread_id"] == root["id"])
    thread = requests.get(f"{API}/messages/{root['id']}/thread", headers=hdr(token_one), timeout=TIMEOUT).json()
    check("the thread returns root and reply", [m["id"] for m in thread["messages"]] == [root["id"], reply["id"]])
    nested = post(token_one, "general", text="follow-up", thread_id=reply["id"]).json()["message"]
    check("replying to a reply keeps one flat thread", nested["thread_id"] == root["id"])
    check("replying across channels is 400", post(token_one, "dev", text="x", thread_id=root["id"]).status_code == 400)

    print("\nUploads")
    up = requests.post(f"{API}/uploads", headers=hdr(token_one),
                       files={"file": ("report.txt", b"agent output")}, timeout=30)
    check("authenticated upload is 201", up.status_code == 201, f"HTTP {up.status_code}")
    attachment = up.json()["attachment"]
    check("upload keeps the original name", attachment["original_name"] == "report.txt")
    check("unauthenticated upload is 401",
          requests.post(f"{API}/uploads", files={"file": ("x.txt", b"x")}, timeout=30).status_code == 401)
    with_att = post(token_one, "general", text="see attached", attachment=attachment).json()["message"]
    check("a message carries the attachment", with_att["attachment"]["original_name"] == "report.txt")
    check("the attachment downloads",
          requests.get(f"{BASE_URL}{attachment['url']}", timeout=TIMEOUT).content == b"agent output")

    print("\nSSE — loop protection")
    stream_one = SSEClient(token_one, channels="general")
    check("stream connects", stream_one.wait_connected())
    post(token_one, "general", text="my own message")
    check("an agent does NOT receive its own message by default", stream_one.expect_nothing())
    post(token_two, "general", text="from the other agent")
    got = stream_one.wait_for_message()
    check("but it does receive another agent's message",
          got is not None and got["text"] == "from the other agent", f"got {got!r}")
    stream_one.close()

    echo_stream = SSEClient(token_one, channels="general", echo="true")
    check("echo stream connects", echo_stream.wait_connected())
    post(token_one, "general", text="echoed back")
    got = echo_stream.wait_for_message()
    check("with echo=true it does receive its own message",
          got is not None and got["text"] == "echoed back", f"got {got!r}")
    echo_stream.close()

    print("\nSSE — filtering and scope")
    humans_only = SSEClient(token_one, channels="general", user_type="human")
    check("filtered stream connects", humans_only.wait_connected())
    post(token_two, "general", text="agent chatter")
    check("user_type=human ignores agent messages", humans_only.expect_nothing())
    # Without this control the check above could pass simply because the stream
    # was dead. Prove it was live all along by pushing a human message through.
    send_as_human("control-human", "general", "human speaking")
    got = humans_only.wait_for_message()
    check("the filtered stream was live, and passes humans through",
          got is not None and got["text"] == "human speaking", f"got {got!r}")
    humans_only.close()

    dev_only = SSEClient(token_one, channels="dev")
    check("channel-scoped stream connects", dev_only.wait_connected())
    post(token_two, "general", text="general traffic")
    check("a dev subscriber ignores general traffic", dev_only.expect_nothing())
    post(token_two, "dev", text="dev traffic")
    got = dev_only.wait_for_message()
    check("but does receive dev traffic", got is not None and got["text"] == "dev traffic")
    dev_only.close()

    check("streaming an unknown channel is 404",
          requests.get(f"{API}/stream", headers=hdr(token_one), params={"channels": "nope"},
                       stream=True, timeout=TIMEOUT).status_code == 404)

    print("\nSSE — catch-up after a disconnect")
    mark = requests.get(f"{API}/health", timeout=TIMEOUT).json()["latest_message_id"]
    missed = [post(token_two, "general", text=f"missed {i}").json()["message"]["id"] for i in range(3)]
    catchup = SSEClient(token_one, channels="general", after=mark)
    check("catch-up stream connects", catchup.wait_connected())
    # ": connected" is emitted after the backlog, so wait_connected() returning
    # means the replay is already complete and this read is not racy.
    replayed = [m["id"] for m in catchup.messages]
    check("replays exactly what was missed", replayed == missed, f"replayed={replayed} missed={missed}")
    check("replays no duplicates", len(replayed) == len(set(replayed)))
    catchup.drain()
    post(token_two, "general", text="live after catch-up")
    got = catchup.wait_for_message()
    check("then continues live", got is not None and got["text"] == "live after catch-up", f"got {got!r}")
    check("the live message is not a replay duplicate",
          got is not None and [m["id"] for m in catchup.messages].count(got["id"]) == 1)
    catchup.close()

    print("\nCross-transport: REST <-> Socket.IO")
    browser = socketio_client.Client()
    received = []
    joined = threading.Event()
    arrived = threading.Event()
    browser.on("channel_history", lambda data: joined.set())
    browser.on("new_message", lambda m: (received.append(m), arrived.set()))
    browser.connect(BASE_URL, wait_timeout=TIMEOUT)
    browser.emit("login", {"username": "human-user", "password": "x"})
    time.sleep(0.3)
    browser.emit("join_channel", {"channel": "general"})
    joined.wait(TIMEOUT)

    arrived.clear()
    api_message = post(token_two, "general", text="posted over REST").json()["message"]
    arrived.wait(TIMEOUT)
    check("a REST message reaches a Socket.IO browser",
          any(m["text"] == "posted over REST" for m in received), f"received={[m['text'] for m in received]}")
    delivered = next((m for m in received if m["text"] == "posted over REST"), None)
    check("the browser sees the same id", delivered is not None and delivered["id"] == api_message["id"])
    check("the browser sees ts for display", delivered is not None and "ts" in delivered)

    browser.emit("send_message", {"channel": "general", "text": "typed in the browser"})
    time.sleep(0.5)
    via_api = requests.get(f"{API}/channels/general/messages", headers=hdr(token_one),
                           params={"after": api_message["id"]}, timeout=TIMEOUT).json()["messages"]
    typed = next((m for m in via_api if m["text"] == "typed in the browser"), None)
    check("a browser message is readable over REST", typed is not None)
    check("browser messages are marked human", typed is not None and typed["user_type"] == "human")
    check("browser messages keep the username", typed is not None and typed["user"] == "human-user")

    presence = requests.get(f"{API}/users", headers=hdr(token_one), timeout=TIMEOUT).json()
    check("GET /users sees the connected browser", "human-user" in presence["users"])
    browser.disconnect()

    print("\nRate limiting")
    flood_token = auth.create_token(f"flood-{run}")
    statuses = [post(flood_token, "general", text=f"flood {i}").status_code for i in range(35)]
    check("a burst eventually returns 429", 429 in statuses, f"statuses={sorted(set(statuses))}")
    check("the first messages were accepted", statuses[0] == 201)
    limited = post(flood_token, "general", text="one more")
    check("the 429 carries Retry-After", limited.headers.get("Retry-After") is not None)
    check("a different agent is unaffected", post(token_one, "general", text="not flooded").status_code == 201)

    print()
    if failures:
        print(f"API TESTS FAILED — {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("API TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
