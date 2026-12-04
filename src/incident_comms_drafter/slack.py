"""Talk to a live Slack channel. Reading calls only conversations.list,
conversations.history and users.list. The one write, chat.postMessage, is used
only by `offer_drafts`, which the `offer` command runs when given --post."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .channel import InputError, Message, _slack_messages

API = "https://slack.com/api/"
TOKEN_ENV = "SLACK_BOT_TOKEN"
PREFIX = "slack:"
PAGE = 200
MAX_PAGES = 50

# (method, params) -> decoded JSON response
Fetch = Callable[[str, dict], dict]
Post = Callable[[str, dict], dict]

# First line of every message the tool posts. Offered drafts contain lines such as
# "Status: Identified"; reading them back would feed the tool its own output.
OFFER_MARKER = "[incident-comms-drafter] DRAFT - not sent"


def is_slack_ref(value: str) -> bool:
    return value.startswith(PREFIX)


def parse_ref(value: str) -> str:
    """'slack:#inc-2041', 'slack:inc-2041' or 'slack:C0123ABCD' to the bare name or id."""
    ref = value[len(PREFIX):].strip().lstrip("#")
    if not ref:
        raise InputError("empty Slack channel: use slack:#channel-name or slack:C0123ABCD")
    return ref


def _is_channel_id(ref: str) -> bool:
    return ref[:1] in ("C", "G") and ref.isalnum() and ref == ref.upper() and len(ref) >= 9


def http_fetch(token: str, sleep: Callable[[float], None] = time.sleep) -> Fetch:
    """A Fetch that calls the Slack Web API with a bot token; retries a rate limit twice."""
    def fetch(method: str, params: dict) -> dict:
        url = API + method + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    sleep(min(float(exc.headers.get("Retry-After", "1")), 30))
                    continue
                raise InputError(f"Slack {method} failed: HTTP {exc.code}") from None
            except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
                raise InputError(f"Slack {method} failed: {exc}") from None
        raise InputError(f"Slack {method} failed: rate limited")
    return fetch


def _call(fetch: Fetch, method: str, params: dict) -> dict:
    data = fetch(method, params)
    if not data.get("ok"):
        error = data.get("error", "unknown_error")
        hints = {"invalid_auth": "the token is not valid",
                 "not_authed": "no token was sent",
                 "missing_scope": "the token lacks a scope: " + str(data.get("needed", "")),
                 "channel_not_found": "the bot cannot see that channel; invite it first"}
        raise InputError(f"Slack {method}: {error}" + (f" ({hints[error]})" if error in hints else ""))
    return data


def _pages(fetch: Fetch, method: str, params: dict, key: str) -> list:
    items: list = []
    cursor = ""
    for _ in range(MAX_PAGES):
        data = _call(fetch, method, {**params, "limit": PAGE, **({"cursor": cursor} if cursor else {})})
        items.extend(data.get(key) or [])
        cursor = (data.get("response_metadata") or {}).get("next_cursor", "")
        if not cursor:
            return items
    return items


def resolve_channel(fetch: Fetch, ref: str) -> str:
    if _is_channel_id(ref):
        return ref
    channels = _pages(fetch, "conversations.list",
                      {"types": "public_channel,private_channel", "exclude_archived": "true"},
                      "channels")
    for channel in channels:
        if channel.get("name") == ref:
            return channel["id"]
    raise InputError(f"no channel named #{ref} is visible to the bot "
                     "(for a private channel, invite the bot first)")


def fetch_messages(fetch: Fetch, ref: str, since_hours: float = 24,
                   now: float | None = None) -> list[Message]:
    """Messages from the last `since_hours` hours, oldest first."""
    channel_id = resolve_channel(fetch, ref)
    oldest = (time.time() if now is None else now) - since_hours * 3600
    history = _pages(fetch, "conversations.history",
                     {"channel": channel_id, "oldest": f"{oldest:.6f}"}, "messages")
    users = _pages(fetch, "users.list", {}, "members")
    messages = _slack_messages({"users.json": users, "history.json": history}, Path(f"slack:{ref}"))
    messages = [m for m in messages if not m.text.startswith(OFFER_MARKER)]
    return sorted(messages, key=lambda message: message.time)


def _token() -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        raise InputError(f"set {TOKEN_ENV} to a Slack bot token (scopes: channels:read, "
                         "channels:history, users:read; add groups:read and groups:history "
                         "for private channels; chat:write to use `offer --post`)")
    return token


def load_live_channel(value: str, since_hours: float = 24, fetch: Fetch | None = None) -> list[Message]:
    ref = parse_ref(value)
    return fetch_messages(fetch or http_fetch(_token()), ref, since_hours)


def http_post(token: str) -> Post:
    """A Post that calls a Slack write method with a JSON body. Never retried, so a
    timeout cannot produce a duplicate message."""
    def post(method: str, body: dict) -> dict:
        request = urllib.request.Request(
            API + method, data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise InputError(f"Slack {method} failed: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise InputError(f"Slack {method} failed: {exc}") from None
    return post


def offer_text(audience: str, kind: str, stage: str, title: str, body: str,
               notes: list[str], violations: list[str]) -> str:
    """One draft as a channel message: marker line, the draft, then what to fix."""
    lines = [OFFER_MARKER, f"*{audience}: {kind}* (stage: {stage}). Copy, edit and send it "
             "yourself; the tool never sends it.", "", f"*{title}*", "", body]
    review = [f"FIX: {v}" for v in violations] + [n for n in notes]
    if review:
        lines += ["", "_Review notes_"] + [f"- {item}" for item in review]
    return "\n".join(lines)


def offer_drafts(post: Post, channel_id: str, texts: list[str],
                 thread_ts: str | None = None) -> list[str]:
    """Post each draft text to the channel (or into a thread); returns the message
    timestamps. When no thread is given, later drafts go into the first one's thread."""
    stamps: list[str] = []
    for text in texts:
        body = {"channel": channel_id, "text": text, "unfurl_links": False, "unfurl_media": False}
        if thread_ts or stamps:
            body["thread_ts"] = thread_ts or stamps[0]
        data = _call(post, "chat.postMessage", body)
        stamps.append(data["ts"])
    return stamps
