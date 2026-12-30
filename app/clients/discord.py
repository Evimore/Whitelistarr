"""Discord messages: an embed with the poster, a Plex link and the key facts.

Apprise parses the webhook URL, but its embeds only have a title, text and a
color, so Discord messages are built and posted here instead. The sentence above
the embed carries the whole message, because phone notifications show only that.

Posters are uploaded with the message. Plex isn't reachable from Discord, and a
poster link would contain the Plex token.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import apprise
import requests
from apprise.plugins.discord import NotifyDiscord

from app.core.events import ChannelTest, Event, LabelsChanged, Stale, Watched

log = logging.getLogger(__name__)

GREEN, ORANGE, BLUE, YELLOW = 0x57F287, 0xE67E22, 0x3498DB, 0xFEE75C

# Up to this many items get an embed each; more become one list.
MAX_CARDS = 4

# Discord's limits (https://discord.com/developers/docs/resources/message).
_MAX_CONTENT = 2000
_MAX_TITLE = 256
_MAX_FIELD = 1024
_MAX_LIST = 3900  # 4096, less room for the "and N more" line
_MAX_SUMMARY = 200

_TIMEOUT = 15
_MAX_RETRY_WAIT = 30.0

# URL options that ask for something other than our embed. Apprise handles those.
_APPRISE_OPTIONS = ("template", "ping")

_MARKDOWN = re.compile(r"([\\*_~`|\[\]])")


def wants_embed(url: str) -> bool:
    """Whether a Discord URL leaves the look to us, rather than setting its own."""
    options = parse_qs(urlsplit(url).query)
    if any(options.get(name) for name in _APPRISE_OPTIONS):
        return False
    return options.get("format", ["markdown"])[-1].lower() == "markdown"


def discord_target(url: str) -> NotifyDiscord | None:
    """Parse a Discord webhook URL we should render embeds for, else None."""
    target = apprise.Apprise.instantiate(url, suppress_exceptions=True)
    if isinstance(target, NotifyDiscord) and wants_embed(url):
        return target
    return None


# --- Rendering ----------------------------------------------------------------


def _escape(text: str) -> str:
    return _MARKDOWN.sub(r"\\\1", text)


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"


def _read(item: Any, name: str) -> Any:
    """An item's attribute, or None. Reading one can make plexapi call Plex, and a
    missing detail must never cost the notification."""
    try:
        return getattr(item, name, None)
    except Exception as exc:  # noqa: BLE001
        log.debug("No %s for the notification (%s)", name, type(exc).__name__)
        return None


def _name(item: Any) -> str:
    year = _read(item, "year")
    return f"{item.title} ({year})" if year else str(item.title)


def _length(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    return " ".join(p for p in (f"{hours}h" if hours else "", f"{rest}m" if rest else "") if p)


def _field(name: str, value: Any) -> dict[str, Any]:
    return {"name": name, "value": str(value)[:_MAX_FIELD], "inline": True}


def _facts(item: Any) -> list[dict[str, Any]]:
    fields = []
    if rating := _read(item, "content_rating"):
        fields.append(_field("Rated", _escape(str(rating))))
    if _read(item, "media_type") == "show":
        if seasons := _read(item, "season_count"):
            fields.append(_field("Seasons", seasons))
    elif minutes := _read(item, "minutes"):
        fields.append(_field("Length", _length(minutes)))
    return fields


def _card(item: Any, heading: str, color: int, fields: list[dict[str, Any]]) -> dict[str, Any]:
    embed: dict[str, Any] = {
        "author": {"name": heading},
        "title": _shorten(_escape(_name(item)), _MAX_TITLE),
        "color": color,
        "fields": fields,
    }
    if url := _read(item, "web_url"):
        embed["url"] = url
    if summary := _read(item, "summary"):
        embed["description"] = _escape(_shorten(str(summary), _MAX_SUMMARY))
    return embed


def _code(labels: list[str]) -> str:
    return " ".join(f"`{label.replace('`', '')}`" for label in labels)


def _by_item(changes: list[tuple[Any, str]]) -> list[tuple[Any, list[str]]]:
    grouped: dict[int, tuple[Any, list[str]]] = {}
    for item, label in changes:
        grouped.setdefault(id(item), (item, []))[1].append(label)
    return [(item, sorted(labels)) for item, labels in grouped.values()]


def _list_text(changes: list[tuple[Any, str]]) -> str:
    """Every title under its type and label, cut to fit with an "and N more" line."""
    groups: dict[tuple[str, str], list[Any]] = {}
    for item, label in changes:
        groups.setdefault((_read(item, "media_type") or "movie", label), []).append(item)

    def lines(links: bool) -> list[tuple[str, bool]]:
        out: list[tuple[str, bool]] = []
        for media_type, label in sorted(groups):
            heading = "TV Shows" if media_type == "show" else "Movies"
            out.append((f"**{heading}** {_code([label])}", False))
            for item in groups[media_type, label]:
                name = _escape(_shorten(_name(item), _MAX_TITLE))
                url = _read(item, "web_url") if links else None
                out.append((f"- [{name}]({url})" if url else f"- {name}", True))
        return out

    # Links are long. Without them a big list still names far more titles.
    rows = lines(links=True)
    if sum(len(text) + 1 for text, _ in rows) > _MAX_LIST:
        rows = lines(links=False)
    kept: list[str] = []
    size = 0
    for i, (text, _) in enumerate(rows):
        size += len(text) + 1
        if size > _MAX_LIST:
            more = sum(is_title for _, is_title in rows[i:])
            kept.append(f"…and {more} more")
            break
        kept.append(text)
    return "\n".join(kept)


def _render_labels(event: LabelsChanged) -> tuple[str, list[dict[str, Any]], list[Any]]:
    items = _by_item(event.changes)
    emoji, color = ("✅", GREEN) if event.added else ("🚫", ORANGE)
    heading = "Label added" if event.added else "Label removed"

    if len(items) == 1:
        item, labels = items[0]
        verb = "is now whitelisted" if event.added else "is no longer whitelisted"
        names = ", ".join(_escape(label) for label in labels)
        content = f"{emoji} {_escape(_name(item))} {verb} for {names}"
    else:
        shown = ", ".join(_escape(_name(item)) for item, _ in items[:3])
        rest = f" and {len(items) - 3} more" if len(items) > 3 else ""
        verb = "whitelisted" if event.added else "no longer whitelisted"
        content = f"{emoji} {len(items)} titles {verb}: {shown}{rest}"

    if len(items) > MAX_CARDS:
        embed = {
            "title": f"{heading}: {len(items)} titles",
            "description": _list_text(event.changes),
            "color": color,
        }
        return content, [embed], []

    embeds = [
        _card(
            item,
            heading,
            color,
            [_field("Labels" if len(labels) > 1 else "Label", _code(labels)), *_facts(item)],
        )
        for item, labels in items
    ]
    return content, embeds, [item for item, _ in items]


def _render_watched(event: Watched) -> tuple[str, list[dict[str, Any]], list[Any]]:
    who = _escape(event.who)
    embed = _card(
        event.item, "Finished watching", BLUE, [_field("Watched by", who), *_facts(event.item)]
    )
    return f"🎬 {who} finished watching {_escape(_name(event.item))}", [embed], [event.item]


def _render_stale(event: Stale) -> tuple[str, list[dict[str, Any]], list[Any]]:
    who, name = _escape(event.who), _escape(_name(event.item))
    fields = [_field("Requested by", who)]
    if added := _read(event.item, "added_at"):
        fields.append(_field("Added", f"<t:{int(added.timestamp())}:D>"))
    if event.last_watched:
        content = f"⏳ {who} hasn't watched {name} in a while"
        fields.append(_field("Last watched", f"<t:{int(event.last_watched.timestamp())}:R>"))
    else:
        content = f"⏳ {who} hasn't watched {name} yet"
        fields.append(_field("Last watched", "Never"))
    return content, [_card(event.item, "Stale request", YELLOW, fields)], [event.item]


def _render_test(event: ChannelTest) -> tuple[str, list[dict[str, Any]], list[Any]]:
    embed = {
        "title": "Test notification",
        "description": "Whitelistarr can post here. Real messages also have a poster and a Plex link.",
        "color": BLUE,
        "fields": [_field("Version", event.version)],
    }
    return "👋 Test notification from Whitelistarr", [embed], []


_RENDERERS: dict[type, Callable[[Any], tuple[str, list[dict[str, Any]], list[Any]]]] = {
    LabelsChanged: _render_labels,
    Watched: _render_watched,
    Stale: _render_stale,
    ChannelTest: _render_test,
}


def render(event: Event) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Build the webhook payload and its poster files, ``{file name: JPEG bytes}``."""
    content, embeds, items = _RENDERERS[type(event)](event)
    files: dict[str, bytes] = {}
    for i, item in enumerate(items):
        fetch = _read(item, "poster")
        try:
            poster = fetch() if callable(fetch) else None
        except Exception as exc:  # noqa: BLE001 - its text can hold the Plex token
            log.debug("No poster for the notification (%s)", type(exc).__name__)
            poster = None
        if poster:
            files[f"poster{i}.jpg"] = poster
            embeds[i]["thumbnail"] = {"url": f"attachment://poster{i}.jpg"}
    now = datetime.now(UTC).isoformat()
    for embed in embeds:
        embed["footer"] = {"text": "Whitelistarr"}
        embed["timestamp"] = now
    payload = {
        "content": content if len(content) <= _MAX_CONTENT else content[: _MAX_CONTENT - 1] + "…",
        "embeds": embeds,
        # A title or a name must never ping anyone.
        "allowed_mentions": {"parse": []},
    }
    return payload, files


# --- Sending ------------------------------------------------------------------


def _retry_after(response: requests.Response) -> float:
    try:
        wait = float(response.headers.get("Retry-After", 1))
    except ValueError:
        wait = 1.0
    return min(max(wait, 0.0), _MAX_RETRY_WAIT)


def send(target: NotifyDiscord, payload: dict[str, Any], files: dict[str, bytes]) -> bool | None:
    """Post to one webhook. True = delivered, False = try again later, None =
    Discord refused this message, so sending the same one again won't help.

    Uses requests, not httpx: httpx logs every URL, and this one is a secret. For
    the same reason an error is logged by its type only.
    """
    payload = dict(payload)
    if target.user:
        payload["username"] = target.user
    if target.avatar_url:
        payload["avatar_url"] = target.avatar_url
    if flags := getattr(target, "flags", None):  # e.g. 4096 = silent
        payload["flags"] = flags
    params = {"thread_id": target.thread_id} if target.thread_id else None
    url = f"{target.notify_url}/{target.webhook_id}/{target.webhook_token}"
    body: dict[str, Any] = {"json": payload}
    if files:
        body = {
            "data": {"payload_json": json.dumps(payload)},
            "files": {
                f"files[{i}]": (name, content, "image/jpeg")
                for i, (name, content) in enumerate(files.items())
            },
        }
    try:
        response = requests.post(url, params=params, timeout=_TIMEOUT, **body)
        if response.status_code == 429:
            time.sleep(_retry_after(response))
            response = requests.post(url, params=params, timeout=_TIMEOUT, **body)
    except requests.RequestException as exc:
        log.warning("Couldn't reach Discord (%s)", type(exc).__name__)
        return False
    if response.ok:
        return True
    log.warning("Discord refused the message (HTTP %d)", response.status_code)
    return False if response.status_code == 429 or response.status_code >= 500 else None
