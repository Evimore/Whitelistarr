"""Plex client + item adapter.

``PlexItem`` wraps a plexapi video and exposes the shape ``LabelSync`` expects
(``media_type``, ``tmdb_id``, ``tvdb_id``, ``labels``/``add_labels``/``remove_labels``).
``PlexClient`` connects to the server and yields/looks up items.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy

from app.core.matching import extract_guids, guid_key, parse_legacy_guid

log = logging.getLogger(__name__)

# Plex section type -> our media_type domain.
_SECTION_TYPE = {"movie": "movie", "show": "show"}

# After a failed connect, callers within this window get the same error straight
# away instead of starting another attempt. Keeps a dead Plex (each attempt can
# take plexapi's 30s timeout) from piling up blocked probe/job threads.
_CONNECT_RETRY_SECONDS = 15.0

# Plex's secure URLs encode the server's IPv4 address in the hostname, e.g.
# ``10-0-0-11.<hash>.plex.direct`` -> 10.0.0.11.
_PLEX_DIRECT_IPV4 = re.compile(r"^(\d{1,3})-(\d{1,3})-(\d{1,3})-(\d{1,3})\.[^.]+\.plex\.direct$")


class PlexUnavailableError(Exception):
    """Plex can't be connected to right now. ``str()`` is a log-friendly hint.

    ``reason`` is a short, fixed code (``dns`` / ``unauthorized`` / ``unreachable``)
    that is safe to show in the UI; the message itself is for the logs only.
    """

    def __init__(self, message: str, reason: str = "unreachable") -> None:
        super().__init__(message)
        self.reason = reason


def _is_dns_failure(exc: BaseException) -> bool:
    """Whether a connection error was caused by a hostname that doesn't resolve."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror) or type(cur).__name__ == "NameResolutionError":
            return True
        # requests/urllib3 wrap the original error in args as well as the chain.
        nested = next((a for a in getattr(cur, "args", ()) if isinstance(a, BaseException)), None)
        cur = cur.__cause__ or cur.__context__ or nested
    return False


def plex_direct_ip(base_url: str) -> str | None:
    """The IPv4 address a ``*.plex.direct`` URL's hostname encodes, else None."""
    match = _PLEX_DIRECT_IPV4.match(urlsplit(base_url).hostname or "")
    if not match:
        return None
    try:
        return str(ipaddress.IPv4Address(".".join(match.groups())))
    except ValueError:
        return None


class _PlexDirectAdapter(HTTPAdapter):
    """Send requests for one ``*.plex.direct`` host straight to the IP in its name.

    A plex.direct name is a fixed encoding of the address it resolves to
    (``10-0-0-11.<id>.plex.direct`` is always 10.0.0.11), so skipping DNS doesn't
    change where a request goes. It only keeps resolvers with DNS-rebinding
    protection (routers, Pi-hole, AdGuard Home, Unbound) from breaking the
    connection: they drop public names that answer with a private IP.

    TLS is unchanged. SNI, the Host header and certificate verification all still
    use the plex.direct name. A request that goes through a configured proxy is
    left alone, because the proxy resolves the name.
    """

    def __init__(self, hostname: str, ip: str) -> None:
        # Set before super().__init__, which calls init_poolmanager.
        self._hostname = hostname
        self._ip = ip
        super().__init__()

    def init_poolmanager(self, *args: Any, **pool_kwargs: Any) -> None:
        pool_kwargs.update(server_hostname=self._hostname, assert_hostname=self._hostname)
        super().init_poolmanager(*args, **pool_kwargs)

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        url = request.url or ""
        parts = urlsplit(url)
        if parts.hostname != self._hostname or select_proxy(url, kwargs.get("proxies")):
            return super().send(request, **kwargs)
        pinned = request.copy()
        port = f":{parts.port}" if parts.port else ""
        pinned.url = urlunsplit(parts._replace(netloc=f"{self._ip}{port}"))
        pinned.headers["Host"] = parts.netloc
        response = super().send(pinned, **kwargs)
        # Hand back the URL the caller asked for, so a redirect resolves against the
        # plex.direct name and comes back through this adapter.
        response.url, response.request = url, request
        return response


def plex_session(base_url: str) -> requests.Session | None:
    """A requests session that reaches a ``*.plex.direct`` URL without DNS.

    None for any other URL, so plexapi uses its default session.
    """
    ip = plex_direct_ip(base_url)
    if ip is None:
        return None
    parts = urlsplit(base_url)
    session = requests.Session()
    session.mount(f"{parts.scheme}://{parts.netloc}", _PlexDirectAdapter(parts.hostname, ip))
    return session


def describe_connect_error(base_url: str, exc: BaseException) -> PlexUnavailableError:
    """Turn a raw connect failure into a one-line, actionable error."""
    from plexapi.exceptions import Unauthorized

    if isinstance(exc, Unauthorized):
        return PlexUnavailableError(
            f"Plex at {base_url} rejected the token (Unauthorized). "
            "Sign in with Plex again or update PLEX_TOKEN.",
            reason="unauthorized",
        )
    if _is_dns_failure(exc):
        host = urlsplit(base_url).hostname or base_url
        message = f"Can't reach Plex at {base_url}: the hostname {host} doesn't resolve."
        if host.lower().endswith(".plex.direct"):
            # IPv4 plex.direct names are connected to without DNS (plex_session), so
            # this is a name that encodes no IPv4 address, e.g. an IPv6 one.
            message += (
                " *.plex.direct names are commonly blocked by DNS-rebinding protection"
                " (router, Pi-hole, AdGuard Home, Unbound). Allow plex.direct there, or set"
                " the Plex URL to the server's address directly, e.g. http://<plex-ip>:32400."
            )
        return PlexUnavailableError(message, reason="dns")
    return PlexUnavailableError(
        f"Can't reach Plex at {base_url} ({type(exc).__name__}). "
        "Check the Plex URL and that the server is running.",
    )


def configure_plex_identity(product: str, device_name: str, identifier: str) -> dict:
    """Set the X-Plex-* identity headers plexapi sends, so this app shows up as a
    clearly-named, stable device in Plex (instead of the container hostname).

    A stable ``identifier`` keeps Plex from registering a new device each restart.
    Returns the rebuilt base headers (handy for tests).
    """
    import plexapi

    plexapi.X_PLEX_PRODUCT = product
    plexapi.X_PLEX_DEVICE_NAME = device_name
    plexapi.X_PLEX_IDENTIFIER = identifier
    plexapi.BASE_HEADERS = plexapi.reset_base_headers()
    return plexapi.BASE_HEADERS


class PlexItem:
    """Adapter over a plexapi video object."""

    def __init__(self, video: object, media_type: str) -> None:
        self._v = video
        self.media_type = media_type
        self.title = getattr(video, "title", "?")
        self._guid_map: dict[str, str] | None = None

    def _read_current_guids(self) -> dict[str, str]:
        """Extract ``{source: id}`` from the video's current in-memory metadata.

        Prefers the modern ``guids`` list; falls back to the single legacy ``guid``
        (e.g. ``com.plexapp.agents.thetvdb://383203?lang=en``) that legacy Plex
        agents populate when no ``Guid[]`` is present.
        """
        ids = [g.id for g in (getattr(self._v, "guids", None) or [])]
        guid_map = extract_guids(ids)
        if guid_map:
            return guid_map
        legacy = parse_legacy_guid(getattr(self._v, "guid", None) or "")
        return {legacy[0]: legacy[1]} if legacy else {}

    def _guids(self) -> dict[str, str]:
        if self._guid_map is None:
            guid_map = self._read_current_guids()
            # A modern item may need a reload before Guid[] is populated; legacy
            # items resolve from ``guid`` above, so only reload if we found nothing.
            if not guid_map and hasattr(self._v, "reload"):
                self._v.reload()
                guid_map = self._read_current_guids()
            self._guid_map = guid_map
        return self._guid_map

    def _int_guid(self, source: str) -> int | None:
        value = self._guids().get(source)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @property
    def tmdb_id(self) -> int | None:
        return self._int_guid("tmdb")

    @property
    def tvdb_id(self) -> int | None:
        return self._int_guid("tvdb")

    @property
    def rating_key(self) -> str:
        return str(self._v.ratingKey)

    @property
    def added_at(self) -> datetime | None:
        return getattr(self._v, "addedAt", None)

    # --- Details for notifications. Reading one that Plex left out of a list
    # response makes plexapi fetch the full item.

    @property
    def year(self) -> int | None:
        return getattr(self._v, "year", None)

    @property
    def summary(self) -> str | None:
        return getattr(self._v, "summary", None)

    @property
    def content_rating(self) -> str | None:
        return getattr(self._v, "contentRating", None)

    @property
    def minutes(self) -> int | None:
        return round((getattr(self._v, "duration", None) or 0) / 60_000) or None

    @property
    def season_count(self) -> int | None:
        return getattr(self._v, "seasonCount", None)

    @property
    def web_url(self) -> str | None:
        """Link to the item in Plex Web. Holds the server's id, never the token."""
        return self._v.getWebURL() if hasattr(self._v, "getWebURL") else None

    def poster(self) -> bytes | None:
        """The poster as a small JPEG, scaled by Plex."""
        thumb = getattr(self._v, "thumb", None)
        if not thumb:
            return None
        server = self._v._server
        url = server.transcodeImage(thumb, height=450, width=300, imageFormat="jpeg")
        response = server._session.get(url, timeout=10)
        response.raise_for_status()
        if not response.headers.get("Content-Type", "").startswith("image/jpeg"):
            return None
        return response.content

    def guid_keys(self) -> set[str]:
        return {guid_key(src, val) for src, val in self._guids().items()}

    def labels(self) -> set[str]:
        return {label.tag for label in getattr(self._v, "labels", [])}

    def add_labels(self, labels: list[str]) -> None:
        self._v.addLabel(list(labels))

    def remove_labels(self, labels: list[str]) -> None:
        self._v.removeLabel(list(labels))


class PlexClient:
    """Plex server wrapper that connects lazily and reconnects on demand.

    Nothing touches the network in ``__init__``: the first call that needs the
    server connects, and a failed connect is retried on a later call. So an
    unreachable Plex (wrong URL, DNS, server down) never prevents the app from
    starting — the UI stays up to fix it and the jobs recover on their own.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        sections: list[str] | None = None,
        device_name: str = "Whitelistarr",
        client_id: str = "whitelistarr",
    ) -> None:
        configure_plex_identity(
            product="Whitelistarr", device_name=device_name, identifier=client_id
        )
        self._base_url = base_url
        self._token = token
        self._server: Any = None
        self._connect_lock = threading.Lock()
        self._last_error: PlexUnavailableError | None = None
        self._last_error_at = 0.0
        self._section_filter = set(sections or [])
        # Lazily-built {media_type: {guid_key: ratingKey}} index, used only as the
        # legacy/cross-id fallback in find_item_by_keys (getGuid can't resolve
        # legacy-agent items). Cached so a batch of lookups — e.g. one watch
        # scan over every Overseerr request — costs a single library scan, not
        # one per lookup. It holds rating keys, not plexapi objects: a hit is
        # fetched fresh, so its labels are current when we edit them.
        self._resolve_index: dict[str, dict[str, str]] | None = None
        self._resolve_index_at = 0.0
        self._resolve_ttl = 300.0

    def connect(self) -> Any:
        """Return the connected ``PlexServer``, connecting first if needed.

        Raises ``PlexUnavailableError`` (with a readable message) when Plex can't
        be reached; the next call after a short back-off tries again.
        """
        server = self._server
        if server is not None:
            return server
        with self._connect_lock:
            if self._server is not None:  # another thread connected meanwhile
                return self._server
            if (
                self._last_error is not None
                and time.monotonic() - self._last_error_at < _CONNECT_RETRY_SECONDS
            ):
                # Fresh traceback each time so a long outage can't grow it unbounded.
                raise self._last_error.with_traceback(None)
            from plexapi.server import PlexServer

            session = plex_session(self._base_url)
            try:
                server = PlexServer(self._base_url, self._token, session=session)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a clear error
                error = describe_connect_error(self._base_url, exc)
                log.debug("Plex connect failed", exc_info=True)
                self._last_error, self._last_error_at = error, time.monotonic()
                raise error from exc
            log.info(
                "Connected to Plex server %r at %s%s",
                getattr(server, "friendlyName", "?"),
                self._base_url,
                f" (via {plex_direct_ip(self._base_url)}, no DNS lookup)" if session else "",
            )
            self._last_error = None
            self._server = server
            return server

    def check(self) -> dict:
        try:
            name = self.connect().friendlyName
        except PlexUnavailableError as exc:
            log.warning("Plex connection probe failed: %s", exc)
            # Only the fixed reason code reaches the UI, never the message/URL.
            detail = "DNS lookup failed" if exc.reason == "dns" else exc.reason
            return {"ok": False, "detail": detail}
        except Exception:  # noqa: BLE001 - generic detail; full error logged, never sent to UI
            log.warning("Plex connection probe failed", exc_info=True)
            return {"ok": False, "detail": "unreachable"}
        return {"ok": True, "detail": str(name)}

    def list_libraries(self) -> list[dict[str, str]]:
        """List every labelable Plex library (movie/show) for the picker.

        Ignores the configured section filter — the UI needs the full set of
        pickable libraries so the user can choose which ones to include.
        """
        libs = []
        for section in self.connect().library.sections():
            if section.type in _SECTION_TYPE:
                libs.append({"title": section.title, "type": section.type})
        return libs

    def _sections(self) -> list[object]:
        result = []
        for section in self.connect().library.sections():
            if section.type not in _SECTION_TYPE:
                continue
            if self._section_filter and section.title not in self._section_filter:
                continue
            result.append(section)
        return result

    def iter_items(self) -> Iterator[PlexItem]:
        for section in self._sections():
            media_type = _SECTION_TYPE[section.type]
            for video in section.all():
                yield PlexItem(video, media_type)

    def recently_added(self, since: datetime | None, cap: int = 100) -> list[PlexItem]:
        """Return items added after ``since`` (newest first), across matching sections.

        Each section is searched ``addedAt`` descending; because the list is sorted
        we can stop at the first item at/older than the watermark. ``since=None``
        returns the most-recent ``cap`` items per section (used to baseline).
        """
        items: list[PlexItem] = []
        for section in self._sections():
            media_type = _SECTION_TYPE[section.type]
            for video in section.search(sort="addedAt:desc", maxresults=cap):
                item = PlexItem(video, media_type)
                if since is not None:
                    added_at = item.added_at
                    if added_at is None or added_at <= since:
                        break  # sorted desc -> everything after is older too
                items.append(item)
        return items

    def fetch_labelable(self, rating_key: str | int) -> PlexItem | None:
        """Fetch the labelable item for a Plex ratingKey.

        Movies/shows map directly; seasons/episodes are walked up to their show
        (labels must sit on the show for share-label filtering to apply).
        """
        from plexapi.exceptions import NotFound

        try:
            item = self.connect().fetchItem(int(rating_key))
        except (NotFound, ValueError, TypeError):
            return None

        item_type = getattr(item, "type", None)
        if item_type == "movie":
            return PlexItem(item, "movie")
        if item_type == "show":
            return PlexItem(item, "show")
        if item_type in ("season", "episode"):
            show = item.show() if hasattr(item, "show") else None
            return PlexItem(show, "show") if show is not None else None
        return None

    def find_item(
        self, media_type: str, tmdb_id: int | None = None, tvdb_id: int | None = None
    ) -> PlexItem | None:
        """Find a Plex item by tmdb/tvdb id. Thin wrapper over find_item_by_keys."""
        keys: set[str] = set()
        if tmdb_id is not None:
            keys.add(guid_key("tmdb", tmdb_id))
        if tvdb_id is not None:
            keys.add(guid_key("tvdb", tvdb_id))
        return self.find_item_by_keys(media_type, keys)

    def find_item_by_keys(self, media_type: str, keys: set[str]) -> PlexItem | None:
        """Find a Plex item matching *any* of these ``"<source>:<id>"`` keys.

        Fast path: plexapi's ``getGuid`` for the tmdb/tvdb keys — resolved
        server-side for the modern Plex Movie/TV agents. Fallback: a cached
        ``guid_key -> ratingKey`` index, which is the only way to resolve
        legacy-agent items (no modern ``Guid[]`` for getGuid to match) and
        cross-id requests (e.g. a tmdb request whose legacy Plex item carries
        only an imdb guid — callers pass the sibling ids so this still matches).

        A fallback hit is re-fetched by ratingKey rather than served from the
        cache. plexapi never updates an object's labels after an edit, and
        ``addLabel`` sends the object's labels plus the new one as the complete
        list. A cached object would therefore hide labels we added (so a later
        removal is skipped) and drop labels added in Plex since (manual ones
        included) the next time we add one.
        """
        from plexapi.exceptions import NotFound

        if not keys:
            return None

        sections = [s for s in self._sections() if _SECTION_TYPE[s.type] == media_type]
        candidates = [
            f"{src}://{val}"
            for src, _, val in (key.partition(":") for key in keys)
            if src in ("tmdb", "tvdb") and val
        ]
        for section in sections:
            for guid in candidates:
                try:
                    video = section.getGuid(guid)
                except NotFound:
                    video = None
                if video is not None:
                    return PlexItem(video, media_type)

        # Fallback: consult the cached index (built once per TTL window).
        index = self._resolution_index(media_type)
        for rating_key in dict.fromkeys(index[key] for key in keys if key in index):
            try:
                video = self.connect().fetchItem(int(rating_key))
            except NotFound:
                continue  # deleted since the index was built
            return PlexItem(video, media_type)
        return None

    def _resolution_index(self, media_type: str) -> dict[str, str]:
        """Cached ``{guid_key: ratingKey}`` for one media type, for legacy fallback.

        Rebuilt when older than the TTL. Scans each matching section once and
        keys every video by all of its guid_keys (which include legacy-agent
        ids), so a getGuid miss can still be resolved by any known id.
        """
        now = time.monotonic()
        if self._resolve_index is None or (now - self._resolve_index_at) > self._resolve_ttl:
            self._resolve_index = {}
            self._resolve_index_at = now
        if media_type not in self._resolve_index:
            index: dict[str, str] = {}
            for section in self._sections():
                if _SECTION_TYPE[section.type] != media_type:
                    continue
                for video in section.all():
                    item = PlexItem(video, media_type)
                    for key in item.guid_keys():
                        index.setdefault(key, item.rating_key)
            self._resolve_index[media_type] = index
        return self._resolve_index[media_type]
