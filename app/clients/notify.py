"""Notifier: rich embeds for Discord, Apprise text for every other service."""

from __future__ import annotations

import logging

import apprise

from app.clients import discord
from app.core.events import Event

log = logging.getLogger(__name__)


def ensure_discord_markdown(url: str) -> str:
    """Tune Discord URLs for clean embeds.

    - ``format=markdown`` makes Apprise render an embed (it only does so in
      markdown output mode; ``body_format`` at notify time doesn't control this).
    - ``fields=no`` keeps our markdown in the embed description instead of letting
      Apprise force every section into a code-block field.
    - ``avatar=no`` stops Apprise from overriding the webhook avatar with its own
      notify-type icon (the generic megaphone), so Discord shows the bot icon the
      user configured on the webhook — matching how other apps appear.

    Each is only added when the user hasn't set it. Other services are untouched.
    """
    if not url.startswith("discord://"):
        return url
    extra = []
    if "format=" not in url:
        extra.append("format=markdown")
    if "fields=" not in url:
        extra.append("fields=no")
    if "avatar=" not in url:
        extra.append("avatar=no")
    if not extra:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{'&'.join(extra)}"


class Notifier:
    def __init__(
        self,
        urls: list[str],
        *,
        dry_run: bool = False,
        apprise_obj: object | None = None,
    ) -> None:
        self._dry_run = dry_run
        # Discord webhooks we render embeds for: (target, URL for the Apprise fallback).
        self._discord: list[tuple[discord.NotifyDiscord, str]] = []
        if apprise_obj is not None:
            self._apprise = apprise_obj
        else:
            # Empty app_id => no "author" line in Discord embeds (the title now
            # carries the event name instead).
            self._asset = apprise.AppriseAsset(app_id="", app_desc="Whitelistarr")
            self._apprise = apprise.Apprise(asset=self._asset)
            for url in urls:
                target = discord.discord_target(url)
                if target is not None:
                    self._discord.append((target, url))
                elif not self._apprise.add(ensure_discord_markdown(url)):
                    # The rest of the URL can hold a token.
                    log.warning("Apprise rejected a %s:// URL", url.partition("://")[0][:20])

    def server_count(self) -> int:
        return len(self._apprise) + len(self._discord)

    def notify(
        self,
        title: str,
        body: str,
        body_format: str | None = None,
        notify_type: str | None = None,
        event: Event | None = None,
    ) -> bool:
        """Send to every channel. True when all of them took it.

        ``event`` is what Discord's embed is built from. Without it, Discord gets
        the plain title and body like every other service.
        """
        if self._dry_run:
            log.info("[DRY_RUN] notify title=%r body=%r", title, body)
            return True
        kwargs: dict[str, str] = {}
        if body_format:
            kwargs["body_format"] = body_format
        if notify_type:
            kwargs["notify_type"] = notify_type
        delivered = True
        if self._discord:
            delivered = self._notify_discord(title, body, kwargs, event)
            if not len(self._apprise):  # Apprise reports "nothing to send to" as a failure
                return delivered
        return bool(self._apprise.notify(title=title, body=body, **kwargs)) and delivered

    def _notify_discord(
        self, title: str, body: str, kwargs: dict[str, str], event: Event | None
    ) -> bool:
        rendered = None
        if event is not None:
            try:
                rendered = discord.render(event)
            except Exception:  # noqa: BLE001 - a plain message beats none
                log.exception("Couldn't build the Discord embed; sending plain text")
        delivered = True
        for target, url in self._discord:
            sent = discord.send(target, *rendered) if rendered else None
            if sent is None:
                plain = apprise.Apprise(asset=self._asset)
                plain.add(ensure_discord_markdown(url))
                sent = bool(plain.notify(title=title, body=body, **kwargs))
            delivered = delivered and sent
        return delivered
