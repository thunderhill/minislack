"""
End-to-end test for the MCP server. Start MiniSlack first, then run this.

    MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python app.py       # terminal 1
    MINISLACK_DB=/tmp/t.db PORT=5050 .venv/bin/python test_mcp.py  # terminal 2

Spawns mcp_server.py as a real subprocess and talks to it over stdio as an
MCP client would, so the transport and tool schemas are exercised, not just
the underlying functions.
"""

import asyncio
import json
import os
import sys
import uuid

import requests
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import auth
import store

BASE_URL = os.environ.get("BASE_URL", f"http://127.0.0.1:{os.environ.get('PORT', '5000')}")
API = f"{BASE_URL}/api/v1"
HERE = os.path.dirname(os.path.abspath(__file__))

failures = []


def check(name, condition, detail=""):
    if condition:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f" — {detail}" if detail else ""))
        failures.append(name)


def result_data(result):
    """Pull the payload out of a CallToolResult, structured or text."""
    structured = getattr(result, "structured_content", None)
    if structured:
        # MCPServer wraps a non-model return value under "result".
        return structured.get("result", structured)
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                return json.loads(block.text)
            except ValueError:
                return block.text
    return None


def is_error(result):
    return bool(getattr(result, "is_error", False))


def server_params(token):
    return StdioServerParameters(
        command=sys.executable,
        args=[os.path.join(HERE, "mcp_server.py")],
        env={**os.environ, "MINISLACK_URL": BASE_URL, "MINISLACK_TOKEN": token},
        cwd=HERE,
    )


async def main():
    try:
        requests.get(f"{API}/health", timeout=5)
    except requests.RequestException as exc:
        print(f"Cannot reach {API} — is the server running?  ({exc})")
        return 1

    run = uuid.uuid4().hex[:6]
    store.init_db()
    my_name = f"mcp-agent-{run}"
    token = auth.create_token(my_name)
    other_token = auth.create_token(f"other-agent-{run}")
    other_headers = {"Authorization": f"Bearer {other_token}"}
    channel = f"mcp{run}"

    requests.post(f"{API}/channels", headers=other_headers, json={"name": channel}, timeout=5)

    async with stdio_client(server_params(token)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            print("\nTool discovery")
            listing = await session.list_tools()
            names = sorted(t.name for t in listing.tools)
            expected = sorted([
                "whoami", "list_channels", "create_channel", "read_messages",
                "send_message", "read_thread", "list_online_users",
            ])
            check("all tools are exposed", names == expected, f"got {names}")
            check("every tool has a description",
                  all((t.description or "").strip() for t in listing.tools))
            read_tool = next(t for t in listing.tools if t.name == "read_messages")
            check("read_messages documents the cursor",
                  "cursor" in (read_tool.description or "").lower())
            check("read_messages warns about reply loops",
                  "loop" in (read_tool.description or "").lower())
            check("read_messages exposes the after parameter",
                  "after" in read_tool.input_schema.get("properties", {}))

            print("\nIdentity")
            me = result_data(await session.call_tool("whoami", {}))
            check("whoami returns the token name", me["name"] == my_name, f"got {me}")
            check("whoami reports the rate limit", me["rate_limit_per_minute"] > 0)

            print("\nChannels")
            channels = result_data(await session.call_tool("list_channels", {}))
            check("list_channels includes the defaults", "general" in channels["channels"])
            check("list_channels includes our test channel", channel in channels["channels"])
            made = result_data(await session.call_tool("create_channel", {"name": f"new{run}"}))
            check("create_channel creates", made["created"] is True, f"got {made}")
            again = result_data(await session.call_tool("create_channel", {"name": f"new{run}"}))
            check("creating an existing channel is not an error", again["created"] is False)
            bad = await session.call_tool("create_channel", {"name": "Bad Name!"})
            check("an invalid channel name is a tool error", is_error(bad))

            print("\nSending")
            sent = result_data(await session.call_tool(
                "send_message", {"channel": channel, "text": "hello from mcp"}))
            check("send_message returns the new id", isinstance(sent["id"], int))
            over_rest = requests.get(f"{API}/channels/{channel}/messages",
                                     headers=other_headers, timeout=5).json()["messages"]
            check("the message is visible over REST",
                  any(m["text"] == "hello from mcp" for m in over_rest))
            check("it is attributed to this token",
                  any(m["user"] == my_name for m in over_rest))
            missing = await session.call_tool(
                "send_message", {"channel": "no-such-channel", "text": "x"})
            check("posting to an unknown channel is a tool error", is_error(missing))

            print("\nLoop protection")
            default_read = result_data(await session.call_tool(
                "read_messages", {"channel": channel}))
            texts = [m["text"] for m in default_read["messages"]]
            check("own messages are hidden by default", "hello from mcp" not in texts,
                  f"got {texts}")
            with_own = result_data(await session.call_tool(
                "read_messages", {"channel": channel, "include_own": True}))
            check("include_own=True reveals them",
                  "hello from mcp" in [m["text"] for m in with_own["messages"]])
            check("the cursor advances past our own messages",
                  default_read["cursor"] >= sent["id"],
                  f"cursor={default_read['cursor']} own id={sent['id']}")

            print("\nReading and cursors")
            requests.post(f"{API}/channels/{channel}/messages", headers=other_headers,
                          json={"text": "from the other agent"}, timeout=5)
            after_own = result_data(await session.call_tool(
                "read_messages", {"channel": channel, "after": default_read["cursor"]}))
            check("reading after the cursor finds the new message",
                  [m["text"] for m in after_own["messages"]] == ["from the other agent"],
                  f"got {[m['text'] for m in after_own['messages']]}")
            caught_up = result_data(await session.call_tool(
                "read_messages", {"channel": channel, "after": after_own["cursor"]}))
            check("polling when caught up returns nothing", caught_up["messages"] == [])
            check("an idle poll is not an error", caught_up["count"] == 0)

            print("\nFiltering")
            humans = result_data(await session.call_tool(
                "read_messages", {"channel": channel, "humans_only": True}))
            check("humans_only excludes agent traffic",
                  all(m["user_type"] == "human" for m in humans["messages"]))
            unknown = await session.call_tool("read_messages", {"channel": "nope"})
            check("reading an unknown channel is a tool error", is_error(unknown))

            print("\nThreads")
            root = requests.post(f"{API}/channels/{channel}/messages", headers=other_headers,
                                 json={"text": "what is the status?"}, timeout=5).json()["message"]
            reply = result_data(await session.call_tool(
                "send_message", {"channel": channel, "text": "all green", "reply_to": root["id"]}))
            thread = result_data(await session.call_tool(
                "read_thread", {"message_id": root["id"]}))
            check("read_thread returns root and reply",
                  [m["id"] for m in thread["messages"]] == [root["id"], reply["id"]],
                  f"got {[m['id'] for m in thread['messages']]}")

            print("\nPresence")
            online = result_data(await session.call_tool("list_online_users", {}))
            check("list_online_users returns a list", isinstance(online["users"], list))

    print("\nBad credentials")
    async with stdio_client(server_params("msk_not_a_real_token")) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            denied = await session.call_tool("list_channels", {})
            check("an invalid token surfaces as a tool error", is_error(denied))

    print()
    if failures:
        print(f"MCP TESTS FAILED — {len(failures)} check(s): {', '.join(failures)}")
        return 1
    print("MCP TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
