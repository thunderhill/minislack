#!/usr/bin/env python
"""
Admin CLI for MiniSlack.

    python manage.py create-token --name ci-bot
    python manage.py list-tokens
    python manage.py revoke-token --name ci-bot

Token creation is deliberately CLI-only. An HTTP endpoint that mints tokens
would be a hole straight through the auth it is meant to provide.
"""

import argparse
import sys

import auth
import store


def cmd_create_token(args):
    token = auth.create_token(args.name)
    print(f"Token for {args.name!r} created. This is shown once — save it now:\n")
    print(f"  {token}\n")
    print("Use it as:")
    print(f'  curl -H "Authorization: Bearer {token}" \\')
    print("       http://localhost:5000/api/v1/channels")
    return 0


def cmd_list_tokens(_args):
    tokens = store.list_tokens()
    if not tokens:
        print("No tokens. Create one with: python manage.py create-token --name my-agent")
        return 0
    print(f"{'NAME':<24} {'CREATED':<22} LAST USED")
    for row in tokens:
        print(f"{row['name']:<24} {row['created_at']:<22} {row['last_used_at'] or 'never'}")
    return 0


def cmd_revoke_token(args):
    removed = store.revoke_token(args.name)
    if removed:
        print(f"Revoked {removed} token(s) for {args.name!r}.")
        return 0
    print(f"No tokens found for {args.name!r}.")
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-token", help="Mint a token for an agent")
    create.add_argument("--name", required=True, help="Agent name; becomes the message author")
    create.set_defaults(func=cmd_create_token)

    listing = sub.add_parser("list-tokens", help="Show issued tokens (never the secrets)")
    listing.set_defaults(func=cmd_list_tokens)

    revoke = sub.add_parser("revoke-token", help="Delete every token for a name")
    revoke.add_argument("--name", required=True)
    revoke.set_defaults(func=cmd_revoke_token)

    args = parser.parse_args()
    store.init_db()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
