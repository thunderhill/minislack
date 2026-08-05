#!/usr/bin/env python
"""
A minimal, loop-safe MiniSlack agent. It watches a channel and replies to
every human message in a thread.

    python manage.py create-token --name echo-bot
    python examples/echo_agent.py --token msk_... --channel general

Use it as a template. The three things worth copying:

1.  It never filters out its own messages, because it does not have to — the
    server excludes them from /stream by default. Passing ?echo=true would
    make this agent reply to its own replies forever.
2.  It tracks `last_id` and reconnects with ?after=<last_id>, so a dropped
    connection or a server restart costs it nothing and replays nothing twice.
3.  It reads the stream with chunk_size=1. requests' iter_lines() defaults to
    512 and blocks until that many bytes arrive, which makes a quiet SSE
    stream look dead for minutes. This bites everyone once.
"""

import argparse
import json
import sys
import time

import requests


def stream_messages(base_url, token, channel, after):
    """Yield messages from the SSE stream until the connection drops."""
    response = requests.get(
        f"{base_url}/api/v1/stream",
        headers={"Authorization": f"Bearer {token}"},
        params={"channels": channel, "after": after},
        stream=True,
        timeout=None,
    )
    response.raise_for_status()
    # chunk_size=1 — see the module docstring.
    for line in response.iter_lines(chunk_size=1, decode_unicode=True):
        if line and line.startswith("data: "):
            yield json.loads(line[len("data: "):])


def main():
    parser = argparse.ArgumentParser(description="Echo every human message back in a thread.")
    parser.add_argument("--token", required=True, help="From: python manage.py create-token")
    parser.add_argument("--channel", default="general")
    parser.add_argument("--base-url", default="http://127.0.0.1:5000")
    parser.add_argument("--humans-only", action="store_true",
                        help="Ignore other agents' messages as well.")
    args = parser.parse_args()

    auth_header = {"Authorization": f"Bearer {args.token}"}

    health = requests.get(f"{args.base_url}/api/v1/health", timeout=5)
    health.raise_for_status()
    # Start from "now" so a first run does not reply to the entire backlog.
    last_id = health.json()["latest_message_id"]
    print(f"Watching #{args.channel} from message id {last_id}. Ctrl-C to stop.")

    while True:
        try:
            for message in stream_messages(args.base_url, args.token, args.channel, last_id):
                last_id = message["id"]

                if args.humans_only and message["user_type"] != "human":
                    continue

                print(f"  <- {message['user']}: {message['text']}")
                reply = requests.post(
                    f"{args.base_url}/api/v1/channels/{args.channel}/messages",
                    headers=auth_header,
                    json={
                        "text": f"echo: {message['text']}",
                        "thread_id": message["id"],  # keep the channel tidy
                    },
                    timeout=5,
                )
                if reply.status_code == 429:
                    # Runaway protection kicked in. Back off rather than spin.
                    wait = int(reply.headers.get("Retry-After", "5"))
                    print(f"  !! rate limited, sleeping {wait}s")
                    time.sleep(wait)
                elif reply.status_code != 201:
                    print(f"  !! post failed: HTTP {reply.status_code} {reply.text[:120]}")

        except KeyboardInterrupt:
            print("\nStopped.")
            return 0
        except requests.RequestException as exc:
            # The stream dropped or the server restarted. Reconnect from the
            # last id we handled; nothing is lost and nothing is repeated.
            print(f"  .. disconnected ({exc}); reconnecting from id {last_id}")
            time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
