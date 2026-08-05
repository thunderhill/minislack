"""
API token authentication and per-token rate limiting for agents.

Tokens are random 256-bit strings. Only their SHA-256 hash is stored, so the
database never contains anything that can be replayed if it leaks — the
plaintext is shown once at creation and never again.

Browser login remains deliberately fake; this applies only to /api/v1.
"""

import functools
import hashlib
import os
import secrets
import threading
import time

from flask import g, jsonify, request

import store

TOKEN_PREFIX = "msk_"

# A looping agent is the expected failure mode, not a malicious one. The limit
# is here so a runaway reply loop gets throttled instead of flooding every
# browser on the LAN.
RATE_LIMIT_PER_MINUTE = int(os.environ.get("MINISLACK_RATE_LIMIT", "30"))

_rate_lock = threading.Lock()
_rate_window = {}  # token name -> [timestamps within the last 60s]


def generate_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_token(name):
    """Mint a token for `name` and return the plaintext. Shown once."""
    token = generate_token()
    store.add_token(hash_token(token), name)
    return token


def token_from_request():
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[len("Bearer "):].strip()
    return None


def require_token(view):
    """Reject the request unless it carries a valid bearer token.

    On success sets g.agent_name to the token's name, which becomes the
    message author and the identity the SSE loop guard filters on.
    """

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        token = token_from_request()
        if not token:
            return jsonify(ok=False, error="Missing bearer token"), 401
        row = store.lookup_token(hash_token(token))
        if row is None:
            return jsonify(ok=False, error="Invalid or revoked token"), 401
        g.agent_name = row["name"]
        return view(*args, **kwargs)

    return wrapper


def check_rate_limit(name):
    """Record a send for `name`. Returns seconds to wait, or 0 if allowed.

    Sliding 60-second window rather than a fixed bucket, so an agent cannot
    burst double the limit across a boundary.
    """
    now = time.monotonic()
    with _rate_lock:
        window = [t for t in _rate_window.get(name, []) if now - t < 60]
        if len(window) >= RATE_LIMIT_PER_MINUTE:
            _rate_window[name] = window
            return max(1, int(60 - (now - window[0]) + 1))
        window.append(now)
        _rate_window[name] = window
        return 0


def reset_rate_limits():
    """Clear all rate-limit state (used by tests)."""
    with _rate_lock:
        _rate_window.clear()
