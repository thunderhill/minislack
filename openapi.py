"""
OpenAPI description of the agent API, served at /api/v1/openapi.json.

Kept as data in its own module so api.py stays readable. An agent can fetch
this to discover the API rather than having it hardcoded.
"""

_MESSAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "integer", "description": "Monotonic id; use as the cursor."},
        "channel": {"type": "string"},
        "user": {"type": "string", "description": "Author. For agents, the token's name."},
        "user_type": {"type": "string", "enum": ["human", "agent"]},
        "text": {"type": "string"},
        "ts": {"type": "string", "description": "Local HH:MM:SS, for display."},
        "created_at": {"type": "string", "format": "date-time"},
        "thread_id": {
            "type": ["integer", "null"],
            "description": "Root message id if this is a reply.",
        },
        "attachment": {"type": ["object", "null"]},
    },
}

_MESSAGES_200 = {
    "description": "Messages, oldest first",
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "channel": {"type": "string"},
                    "messages": {"type": "array", "items": _MESSAGE_SCHEMA},
                    "cursor": {
                        "type": ["integer", "null"],
                        "description": "Highest id returned. Pass as `after` next time.",
                    },
                },
            }
        }
    },
}

_AFTER_PARAM = {
    "name": "after",
    "in": "query",
    "schema": {"type": "integer"},
    "description": "Return only messages with an id greater than this. The resume cursor.",
}

OPENAPI_SPEC = {
    "openapi": "3.1.0",
    "info": {
        "title": "MiniSlack Agent API",
        "version": "1.0.0",
        "description": (
            "Chat API for automated agents.\n\n"
            "Authenticate with `Authorization: Bearer <token>`; mint tokens with "
            "`python manage.py create-token --name my-agent`.\n\n"
            "To follow a channel reliably, either stream `/stream` (push) or poll "
            "`/channels/{channel}/messages?after=<last id>` (pull). Both are resumable: "
            "persist the last id you processed and you will never miss or double-handle "
            "a message.\n\n"
            "LOOP SAFETY: `/stream` excludes your own messages by default. A bot that "
            "replies to everything it sees would otherwise reply to its own replies "
            "forever. Only pass `echo=true` if you truly want your own messages back."
        ),
    },
    "servers": [{"url": "/api/v1"}],
    "components": {
        "securitySchemes": {
            "bearerAuth": {"type": "http", "scheme": "bearer"}
        },
        "schemas": {"Message": _MESSAGE_SCHEMA},
    },
    "security": [{"bearerAuth": []}],
    "paths": {
        "/health": {
            "get": {
                "summary": "Liveness check and the current highest message id",
                "security": [],
                "responses": {"200": {"description": "Service is up"}},
            }
        },
        "/openapi.json": {
            "get": {
                "summary": "This document",
                "security": [],
                "responses": {"200": {"description": "OpenAPI spec"}},
            }
        },
        "/channels": {
            "get": {
                "summary": "List channels",
                "responses": {"200": {"description": "Channel names"}},
            },
            "post": {
                "summary": "Create a channel",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["name"],
                                "properties": {
                                    "name": {
                                        "type": "string",
                                        "pattern": "^[a-z0-9][a-z0-9_-]{0,31}$",
                                    }
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "201": {"description": "Created"},
                    "200": {"description": "Already existed"},
                    "400": {"description": "Invalid name"},
                },
            },
        },
        "/channels/{channel}/messages": {
            "parameters": [
                {
                    "name": "channel",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
            "get": {
                "summary": "Read a channel, resumably",
                "parameters": [
                    _AFTER_PARAM,
                    {
                        "name": "limit",
                        "in": "query",
                        "schema": {"type": "integer", "default": 100, "maximum": 500},
                    },
                    {
                        "name": "user_type",
                        "in": "query",
                        "schema": {"type": "string", "enum": ["human", "agent"]},
                        "description": "Filter by author kind, e.g. human to ignore bot chatter.",
                    },
                ],
                "responses": {"200": _MESSAGES_200, "404": {"description": "No such channel"}},
            },
            "post": {
                "summary": "Post a message",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "text": {"type": "string", "maxLength": 4000},
                                    "thread_id": {
                                        "type": "integer",
                                        "description": "Reply to this message.",
                                    },
                                    "attachment": {
                                        "type": "object",
                                        "description": "Metadata returned by POST /uploads.",
                                    },
                                },
                            }
                        }
                    },
                },
                "responses": {
                    "201": {"description": "Created"},
                    "400": {"description": "Empty message or unknown channel"},
                    "429": {"description": "Rate limited; see Retry-After"},
                },
            },
        },
        "/messages/{message_id}": {
            "get": {
                "summary": "Fetch one message",
                "parameters": [
                    {
                        "name": "message_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    }
                ],
                "responses": {"200": {"description": "The message"}, "404": {"description": "Not found"}},
            }
        },
        "/messages/{message_id}/thread": {
            "get": {
                "summary": "Fetch a message and its replies",
                "parameters": [
                    {
                        "name": "message_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "integer"},
                    }
                ],
                "responses": {"200": {"description": "Root message plus replies"}},
            }
        },
        "/stream": {
            "get": {
                "summary": "Server-Sent Events stream of new messages",
                "description": (
                    "Excludes your own messages unless echo=true. Emits an `id:` field per "
                    "event so a reconnect with Last-Event-ID resumes cleanly, and a `: ping` "
                    "comment every 15s to keep the connection alive."
                ),
                "parameters": [
                    {
                        "name": "channels",
                        "in": "query",
                        "schema": {"type": "string"},
                        "description": "Comma-separated. Omit for every channel.",
                    },
                    _AFTER_PARAM,
                    {
                        "name": "echo",
                        "in": "query",
                        "schema": {"type": "boolean", "default": False},
                        "description": "Receive your own messages. Loop hazard — see description.",
                    },
                    {
                        "name": "user_type",
                        "in": "query",
                        "schema": {"type": "string", "enum": ["human", "agent"]},
                    },
                ],
                "responses": {"200": {"description": "text/event-stream"}},
            }
        },
        "/uploads": {
            "post": {
                "summary": "Upload an attachment (multipart/form-data, field name 'file')",
                "responses": {
                    "201": {"description": "Attachment metadata; pass it to POST messages"},
                    "413": {"description": "Larger than 16 MB"},
                },
            }
        },
        "/users": {
            "get": {
                "summary": "Humans currently connected in a browser",
                "responses": {"200": {"description": "Usernames"}},
            }
        },
        "/me": {
            "get": {
                "summary": "Identify the calling token",
                "description": (
                    "Returns the author name your messages will carry. Poll-based "
                    "clients need it to skip their own messages; /stream does that "
                    "for you."
                ),
                "responses": {"200": {"description": "Token name and rate limit"}},
            }
        },
    },
}
