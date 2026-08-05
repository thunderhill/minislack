"""
Unit tests for the SQLite layer. No server required:

    .venv/bin/python test_store.py

Covers the two properties the agent API depends on — messages survive a
process restart, and ids form a usable resume cursor.
"""

import os
import subprocess
import sys
import tempfile

# store reads MINISLACK_DB at import time, so point it at a scratch file first.
_TMPDIR = tempfile.mkdtemp(prefix="minislack-test-")
DB_PATH = os.path.join(_TMPDIR, "test.db")
os.environ["MINISLACK_DB"] = DB_PATH

import store  # noqa: E402

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
        failures.append(name)


def main():
    store.init_db()

    print("\nSchema and seeding")
    channels = store.list_channels()
    check("default channels are seeded", channels == ["general", "random", "dev"], f"got {channels}")
    check("channel_exists finds a seeded channel", store.channel_exists("general"))
    check("channel_exists rejects an unknown channel", not store.channel_exists("nope"))
    store.init_db()  # must be idempotent — the server calls it on every boot
    check("init_db is idempotent", store.list_channels() == channels)

    print("\nChannel creation")
    check("creating a new channel returns True", store.create_channel("ops", "tester") is True)
    check("creating it again returns False", store.create_channel("ops", "tester") is False)
    check("the new channel is listed", "ops" in store.list_channels())

    print("\nInsert and read back")
    first = store.insert_message("general", "alice", "hello")
    check("insert returns an id", isinstance(first["id"], int) and first["id"] > 0)
    check("insert preserves the text", first["text"] == "hello")
    check("default user_type is human", first["user_type"] == "human")
    check("created_at is ISO 8601 UTC", first["created_at"].endswith("Z"))
    check("ts is derived for display", len(first["ts"]) == 8 and first["ts"][2] == ":")
    check("get_message round-trips", store.get_message(first["id"])["text"] == "hello")
    check("get_message returns None when absent", store.get_message(999999) is None)

    second = store.insert_message("general", "ci-bot", "build passed", user_type="agent")
    check("ids increase monotonically", second["id"] > first["id"])
    check("agent messages record user_type", second["user_type"] == "agent")

    print("\nAttachments")
    att = {"filename": "x_notes.txt", "original_name": "notes.txt", "url": "/uploads/x", "size": 12}
    with_att = store.insert_message("general", "alice", "see this", attachment=att)
    fetched = store.get_message(with_att["id"])
    check("attachment survives the JSON round-trip", fetched["attachment"] == att)
    check("messages without an attachment read back as None", first["attachment"] is None)

    print("\nCursors")
    after_first = store.get_messages("general", after=first["id"])
    check("after=<id> excludes that id", all(m["id"] > first["id"] for m in after_first))
    check("after=<id> includes later messages", second["id"] in [m["id"] for m in after_first])
    caught_up = store.get_messages("general", after=with_att["id"])
    check("caught up returns empty", caught_up == [])
    check("results are ordered by id", [m["id"] for m in after_first] == sorted(m["id"] for m in after_first))

    limited = store.get_messages("general", limit=2)
    check("limit is honoured", len(limited) == 2)
    humans = store.get_messages("general", user_type="human")
    check("user_type filters out agents", all(m["user_type"] == "human" for m in humans))
    check("user_type filter is not empty", len(humans) > 0)

    print("\nChannel isolation")
    store.insert_message("dev", "bob", "in dev only")
    general_texts = [m["text"] for m in store.get_messages("general", limit=500)]
    check("other channels do not leak in", "in dev only" not in general_texts)

    print("\nCross-channel reads (used by the SSE backlog)")
    across = store.get_messages_across(["general", "dev"], after=0, limit=500)
    check("spans multiple channels", {m["channel"] for m in across} == {"general", "dev"})
    check("globally ordered by id", [m["id"] for m in across] == sorted(m["id"] for m in across))
    only_dev = store.get_messages_across(["dev"], after=0, limit=500)
    check("restricting channels works", all(m["channel"] == "dev" for m in only_dev))

    print("\nThreads")
    root = store.insert_message("general", "alice", "question?")
    reply = store.insert_message("general", "helper-bot", "answer", user_type="agent", thread_id=root["id"])
    thread = store.get_thread(root["id"])
    check("thread contains root and reply", [m["id"] for m in thread] == [root["id"], reply["id"]])
    check("reply records its thread_id", reply["thread_id"] == root["id"])
    check("root has no thread_id", root["thread_id"] is None)

    print("\nRecent history (browser replay)")
    recent = store.get_recent("general", limit=3)
    check("returns at most the limit", len(recent) == 3)
    check("returns the newest messages", recent[-1]["id"] == reply["id"])
    check("but ordered oldest-first for display", [m["id"] for m in recent] == sorted(m["id"] for m in recent))

    print("\nTokens")
    store.add_token("hash-abc", "ci-bot")
    row = store.lookup_token("hash-abc")
    check("token lookup finds the name", row is not None and row["name"] == "ci-bot")
    check("unknown token hash returns None", store.lookup_token("hash-nope") is None)
    check("lookup records last_used_at", store.lookup_token("hash-abc")["last_used_at"] is not None)
    check("revoke removes the token", store.revoke_token("ci-bot") == 1)
    check("revoked token no longer resolves", store.lookup_token("hash-abc") is None)

    print("\nForeign keys")
    try:
        store.insert_message("no-such-channel", "alice", "should fail")
        check("posting to a missing channel is rejected", False, "insert succeeded")
    except Exception:
        check("posting to a missing channel is rejected", True)

    print("\nPersistence across a real process restart")
    expected_max = store.max_message_id()
    store.close()
    probe = subprocess.run(
        [sys.executable, "-c",
         "import store; print(store.max_message_id()); "
         "print(store.get_message(1)['text']); print(len(store.list_channels()))"],
        capture_output=True, text=True,
        env={**os.environ, "MINISLACK_DB": DB_PATH},
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    lines = probe.stdout.strip().splitlines()
    check("a fresh process sees the same messages",
          len(lines) == 3 and int(lines[0]) == expected_max,
          f"stdout={probe.stdout!r} stderr={probe.stderr[-300:]!r}")
    check("message content survives the restart", len(lines) == 3 and lines[1] == "hello")
    check("channels survive the restart", len(lines) == 3 and int(lines[2]) == 4)

    print()
    if failures:
        print(f"STORE TESTS FAILED — {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("STORE TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
