"""
End-to-end test for MiniSlack. Start the server first, then run this.

    .venv/bin/python app.py          # terminal 1
    .venv/bin/python test_e2e.py     # terminal 2

Drives two real Socket.IO clients against the running server and checks the
behaviours that are easy to regress: message delivery, channel isolation,
attachment round-trips, and upload rejection.
"""

import os
import sys
import threading

import requests
import socketio

# Match whatever PORT the server was started with.
BASE_URL = os.environ.get("BASE_URL", f"http://127.0.0.1:{os.environ.get('PORT', '5000')}")
TIMEOUT = 5.0
# How long to wait before concluding a message legitimately did NOT arrive.
QUIET_PERIOD = 1.5

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
        failures.append(name)


class Client:
    """A signed-in MiniSlack client with a queue of received messages."""

    def __init__(self, username):
        self.username = username
        self.sio = socketio.Client()
        self.messages = []
        self.users = []
        self.history = []
        self._got_message = threading.Event()
        self._logged_in = threading.Event()
        self._got_history = threading.Event()

        self.sio.on("login_response", self._on_login)
        self.sio.on("new_message", self._on_message)
        self.sio.on("channel_history", self._on_history)
        self.sio.on("user_list", self._on_users)

    def _on_login(self, data):
        self.login_ok = data.get("ok")
        self.channels = data.get("channels", [])
        self._logged_in.set()

    def _on_message(self, msg):
        self.messages.append(msg)
        self._got_message.set()

    def _on_history(self, data):
        self.history = data.get("messages", [])
        self._got_history.set()

    def _on_users(self, data):
        self.users = data.get("users", [])

    def connect(self):
        self.sio.connect(BASE_URL, wait_timeout=TIMEOUT)
        return self

    def login(self, password="anything"):
        self._logged_in.clear()
        self.sio.emit("login", {"username": self.username, "password": password})
        self._logged_in.wait(TIMEOUT)
        return self

    def join(self, channel):
        self._got_history.clear()
        self.sio.emit("join_channel", {"channel": channel})
        self._got_history.wait(TIMEOUT)
        return self

    def send(self, channel, text, attachment=None):
        self.sio.emit(
            "send_message", {"channel": channel, "text": text, "attachment": attachment}
        )

    def wait_for_message(self, timeout=TIMEOUT):
        """Block until one more message arrives. Returns it, or None on timeout."""
        self._got_message.clear()
        if self._got_message.wait(timeout):
            return self.messages[-1]
        return None

    def expect_no_message(self, timeout=QUIET_PERIOD):
        """Return True if nothing arrives within the quiet period."""
        self._got_message.clear()
        return not self._got_message.wait(timeout)

    def upload(self, filename, content, authed=True):
        headers = {"X-Socket-Id": self.sio.get_sid()} if authed else {}
        return requests.post(
            f"{BASE_URL}/upload",
            files={"file": (filename, content)},
            headers=headers,
            timeout=30,
        )

    def close(self):
        try:
            self.sio.disconnect()
        except Exception:
            pass


def main():
    try:
        requests.get(BASE_URL, timeout=TIMEOUT)
    except requests.RequestException as exc:
        print(f"Cannot reach {BASE_URL} — is the server running?  ({exc})")
        return 1

    alice = Client("alice").connect().login()
    bob = Client("bob").connect().login()

    print("\nAuthentication")
    check("alice signs in with any password", alice.login_ok is True)
    # Not an exact match: agents can create channels via the API, so assert the
    # three defaults come first rather than that they are the only ones.
    check("server advertises the default channels first",
          alice.channels[:3] == ["general", "random", "dev"], f"got {alice.channels}")

    empty = Client("").connect()
    empty.login()
    check("empty username is rejected", empty.login_ok is False)
    empty.close()

    print("\nMessaging")
    alice.join("general")
    bob.join("general")
    alice.send("general", "hello from alice")
    received = bob.wait_for_message()
    check("bob receives alice's message", received is not None and received.get("text") == "hello from alice",
          f"got {received!r}")
    check("message is attributed to alice", received is not None and received.get("user") == "alice")

    print("\nChannel isolation (regression: join_channel must leave the old room)")
    bob.join("dev")  # bob was in #general a moment ago
    alice.send("general", "alice talking in general only")
    check("bob in #dev does NOT receive #general traffic", bob.expect_no_message())

    print("\nHistory")
    carol = Client("carol").connect().login()
    carol.join("general")
    texts = [m.get("text") for m in carol.history]
    check("a new joiner replays #general history", "hello from alice" in texts, f"history={texts}")
    check("history excludes other channels",
          all(m.get("channel") == "general" for m in carol.history))

    print("\nAttachments")
    bob.join("general")
    resp = alice.upload("notes.txt", b"attachment payload")
    check("authenticated upload succeeds", resp.status_code == 200 and resp.json().get("ok") is True,
          f"HTTP {resp.status_code}")
    attachment = resp.json().get("attachment", {})
    check("upload preserves the original filename", attachment.get("original_name") == "notes.txt")
    check("upload reports the byte size", attachment.get("size") == len(b"attachment payload"))

    alice.send("general", "see attached", attachment=attachment)
    received = bob.wait_for_message()
    check("attachment reaches the other client",
          received is not None and received.get("attachment", {}).get("original_name") == "notes.txt",
          f"got {received!r}")

    fetched = requests.get(f"{BASE_URL}{attachment['url']}", timeout=TIMEOUT)
    check("attachment downloads with its original bytes", fetched.content == b"attachment payload")

    print("\nUpload rejection")
    anon = Client("anon").connect()  # connected but never signed in
    resp = anon.upload("sneaky.txt", b"x", authed=True)
    check("upload from a connected-but-unauthenticated socket is 401", resp.status_code == 401,
          f"HTTP {resp.status_code}")
    anon.close()

    resp = alice.upload("nohdr.txt", b"x", authed=False)
    check("upload with no socket id is 401", resp.status_code == 401, f"HTTP {resp.status_code}")

    resp = requests.get(f"{BASE_URL}/uploads/../app.py", timeout=TIMEOUT)
    check("path traversal on /uploads is refused", resp.status_code == 404, f"HTTP {resp.status_code}")

    print("\nOversized upload (regression: 413 must be JSON, not HTML)")
    oversized = b"x" * (17 * 1024 * 1024)
    try:
        resp = alice.upload("huge.bin", oversized)
        body = resp.json()  # must not raise — the old handler returned HTML
        check("oversized upload returns JSON 413",
              resp.status_code == 413 and body.get("ok") is False, f"HTTP {resp.status_code}: {body}")
    except ValueError as exc:
        check("oversized upload returns JSON 413", False, f"response was not JSON: {exc}")
    except requests.RequestException as exc:
        check("oversized upload returns JSON 413", False, f"request failed: {exc}")

    for client in (alice, bob, carol):
        client.close()

    print()
    if failures:
        print(f"E2E TEST FAILED — {len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("E2E TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
