"""Application entrypoint: wires clients, the labeler, scheduler and webhook."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

from app import __version__
from app.config import Settings, load_settings
from app.runtime import Runtime
from app.scheduler import Scheduler, build_scheduler

log = logging.getLogger(__name__)

# Credentials that travel in a query string, e.g. Tautulli's ``?apikey=``, which
# httpx prints in its "HTTP Request: GET <url>" lines.
_SECRET_QUERY_PARAM = re.compile(
    r"([?&](?:apikey|api_key|x-plex-token|token)=)[^&#\s\"']+", re.IGNORECASE
)


def _redact(text: str) -> str:
    return _SECRET_QUERY_PARAM.sub(r"\1<redacted>", text)


class RedactSecretsFilter(logging.Filter):
    """Mask credential query parameters before a line reaches any log output.

    Covers the message and any attached traceback: httpx's HTTPStatusError puts
    the full request URL, query string included, in its text.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - leave a broken record to the handler
            return True
        if _redact(message) != message:
            self._redact_message(record, message)
        if record.exc_info and not record.exc_text:
            # Formatters reuse a cached exc_text, so every handler prints this one.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _redact(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact(record.stack_info)
        return True

    @staticmethod
    def _redact_message(record: logging.LogRecord, message: str) -> None:
        if isinstance(record.args, tuple) and isinstance(record.msg, str):
            # Redact the string arguments in place, keeping their shape: uvicorn's
            # access formatter unpacks record.args (client, method, path, ...).
            record.msg = _redact(record.msg)
            record.args = tuple(_redact(a) if isinstance(a, str) else a for a in record.args)
            result = record.getMessage()
            if _redact(result) == result:
                return
        # A secret in a non-string argument, e.g. an httpx.URL: flatten the message.
        record.msg, record.args = _redact(message), None


_REDACT_SECRETS = RedactSecretsFilter()


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's default logging config, with secrets redacted on its handlers too.

    uvicorn logs through its own handlers (``uvicorn.access`` doesn't propagate to
    the root logger), so a Plex webhook URL's ``?token=<secret>`` would otherwise
    be printed to the console by the access log.
    """
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact_secrets"] = {"()": RedactSecretsFilter}
    for handler in config.get("handlers", {}).values():
        handler.setdefault("filters", []).append("redact_secrets")
    return config


def setup_logging(level: str, log_file: str = "", log_file_lines: int = 10000) -> None:
    from app.logbuffer import LOG_BUFFER

    handlers: list[logging.Handler] = [logging.StreamHandler(), LOG_BUFFER.handler()]
    if log_file:
        from logging.handlers import RotatingFileHandler

        _ensure_parent_dir(log_file)
        # Rotate by size to keep the file bounded (current + 1 backup). ~160 bytes
        # per line is a rough average for our format; the file holds ~log_file_lines
        # of history without ever growing without bound — and it streams to disk, so
        # it costs no extra memory (unlike the in-memory buffer the UI reads).
        handlers.append(
            RotatingFileHandler(
                log_file,
                maxBytes=max(1, log_file_lines) * 160,
                backupCount=1,
                encoding="utf-8",
            )
        )
    # On the handlers, not a logger, so it covers every logger (httpx included)
    # and every output: console, the UI's Logs tab and the log file.
    for handler in handlers:
        handler.addFilter(_REDACT_SECRETS)

    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


@dataclass
class Components:
    settings: Settings
    label_sync: Any
    watch_monitor: Any | None
    scheduler: Scheduler
    plex: Any = None
    radarr: Any = None
    sonarr: Any = None
    seerr: Any = None
    tautulli: Any = None


def _when_plex_reachable(plex: Any, job: str, fn: Any) -> Any:
    """Wrap a scheduled job so it is skipped (one log line) while Plex is down.

    The Plex client connects lazily, so the app starts even when Plex is
    unreachable; each run retries the connection and the job resumes on its own
    once Plex answers. Returning None leaves the job's last status untouched.
    """
    from app.clients.plex import PlexUnavailableError

    def runner() -> Any:
        try:
            plex.connect()
        except PlexUnavailableError as exc:
            log.warning("Skipping %s: %s", job, exc)
            return None
        return fn()

    return runner


def build_components(settings: Settings, tracker: Any | None = None) -> Components:
    """Construct clients and services from settings.

    No network I/O happens here: every client connects lazily on first use, so an
    unreachable service can't stop the app from starting.
    """
    from app.clients.notify import Notifier
    from app.clients.plex import PlexClient
    from app.clients.radarr import RadarrClient
    from app.clients.seerr import SeerrClient
    from app.clients.sonarr import SonarrClient
    from app.clients.tautulli import TautulliClient
    from app.core.reactive import ReactivePoller
    from app.core.sync import LabelSync
    from app.core.watch_monitor import WatchMonitor
    from app.state import StateStore

    plex = PlexClient(
        settings.plex_url,
        settings.plex_token,
        settings.sections,
        device_name=settings.plex_device_name,
        client_id=settings.plex_client_id,
    )
    radarr = RadarrClient(settings.radarr_url, settings.radarr_api_key)
    sonarr = SonarrClient(settings.sonarr_url, settings.sonarr_api_key)

    # Shared notifier + state (used by both label and watched/stale notifications).
    notifier = None
    state = None
    if settings.apprise_url_list:
        notifier = Notifier(settings.apprise_url_list, dry_run=settings.dry_run)
        loaded, configured = notifier.server_count(), len(settings.apprise_url_list)
        log.info(
            "Notifications: %d/%d Apprise channel(s) loaded, events=%s",
            loaded,
            configured,
            settings.notify_events,
        )
        if loaded < configured:
            log.warning(
                "%d Apprise URL(s) were rejected — check the URL format.",
                configured - loaded,
            )
    notify_labeled = "labeled" in settings.notify_events and notifier is not None
    if notify_labeled or settings.feature_notify:
        _ensure_parent_dir(settings.state_db_path)
        state = StateStore(settings.state_db_path)

    label_sync = LabelSync(
        plex=plex,
        radarr=radarr,
        sonarr=sonarr,
        label_map=settings.label_map,
        managed=settings.managed_labels,
        mode=settings.label_removal,
        dry_run=settings.dry_run,
        notifier=notifier,
        state=state,
        notify_labeled=notify_labeled,
    )

    # Build the notification-side clients whenever a URL is configured (not only
    # when feature_notify is on) so the UI can probe them and show their status
    # before notifications are enabled. They connect lazily, so this is cheap.
    seerr = tautulli = None
    if settings.seerr_url or settings.feature_notify:
        seerr = SeerrClient(settings.seerr_url, settings.seerr_api_key)
    if settings.tautulli_url or settings.feature_notify:
        tautulli = TautulliClient(settings.tautulli_url, settings.tautulli_api_key)

    watch_monitor = None
    if settings.feature_notify:
        watch_monitor = WatchMonitor(
            overseerr=seerr,
            tautulli=tautulli,
            plex=plex,
            notifier=notifier,
            state=state,
            events=settings.notify_events,
            watched_percent=settings.watched_percent,
            stale_after_days=settings.stale_after_days,
            unwatched_after_days=settings.unwatched_after_days,
            resolve_item=label_sync.resolve_plex_item,
            dry_run=settings.dry_run,
        )

    reactive = ReactivePoller(plex=plex, label_sync=label_sync, radarr=radarr, sonarr=sonarr)

    sweep_fn = _when_plex_reachable(plex, "sweep", label_sync.sweep)
    watch_fn = (
        _when_plex_reachable(plex, "watch scan", watch_monitor.scan)
        if watch_monitor
        else (lambda: None)
    )
    reactive_fn = _when_plex_reachable(plex, "reactive poll", reactive.poll)
    if tracker is not None:
        sweep_fn = tracker.wrap("sweep", sweep_fn)
        reactive_fn = tracker.wrap("reactive", reactive_fn)
        if watch_monitor is not None:
            watch_fn = tracker.wrap("watch_scan", watch_fn)

    scheduler = build_scheduler(
        settings, sweep_fn=sweep_fn, watch_fn=watch_fn, reactive_fn=reactive_fn
    )
    return Components(
        settings, label_sync, watch_monitor, scheduler,
        plex=plex, radarr=radarr, sonarr=sonarr, seerr=seerr, tautulli=tautulli,
    )


def _ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _ui_enabled(settings: Settings) -> bool:
    if not settings.feature_ui:
        return False
    if not settings.pal_secret_key:
        log.error("FEATURE_UI is on but PAL_SECRET_KEY is unset — UI disabled.")
        return False
    return True


def create_application(settings: Settings) -> Any:
    """Build the FastAPI app: webhooks + scheduler (if configured) + UI (if enabled)."""
    from app.status import StatusTracker
    from app.webhook import create_app

    # One tracker shared by the components (whose scheduled jobs record into it)
    # and the Runtime (which the Status page reads). Building components without
    # it leaves every job unrecorded -> the Status page shows "never run".
    tracker = StatusTracker()

    configured = not settings.runtime_errors()
    # The onboarding gate only applies in UI mode (headless deploys have no wizard).
    # While the wizard is unfinished, stay UI-only so no routines run.
    onboarded = settings.onboarding_complete or not _ui_enabled(settings)
    ready = configured and onboarded
    components = build_components(settings, tracker=tracker) if ready else None
    if not configured:
        log.warning(
            "Not fully configured: %s — starting UI only.",
            "; ".join(settings.runtime_errors()),
        )
    elif not onboarded:
        log.info("Onboarding not finished — starting UI only until completed.")

    runtime = Runtime(settings, components, tracker=tracker)

    webui_router = None
    if _ui_enabled(settings):
        from app.configstore import ConfigStore
        from app.webui import create_webui_router

        webui_router = create_webui_router(
            runtime=runtime,
            store=ConfigStore(settings.config_path, settings.pal_secret_key),
        )

    @contextlib.asynccontextmanager
    async def lifespan(app: Any):
        runtime.start()
        if runtime.components:
            log.info("Scheduler started (%d jobs)", len(runtime.components.scheduler.jobs()))
        try:
            yield
        finally:
            runtime.shutdown()

    return create_app(
        get_sync=lambda: runtime.label_sync,
        webhook_path=settings.webhook_path,
        plex_webhook_path=settings.plex_webhook_path,
        secret=settings.webhook_secret,
        lifespan=lifespan,
        webui_router=webui_router,
    )


def _send_test_notification(settings: Settings) -> bool:
    """Send one real Apprise notification to verify channels (ignores DRY_RUN)."""
    from app.clients.notify import Notifier
    from app.core.events import ChannelTest

    notifier = Notifier(settings.apprise_url_list, dry_run=False)
    log.info("Sending test notification to %d channel(s)...", notifier.server_count())
    ok = notifier.notify(
        "Test Notification",
        f"Whitelistarr v{__version__}",
        notify_type="info",
        event=ChannelTest(f"v{__version__}"),
    )
    log.info("Test notification %s", "sent OK" if ok else "FAILED (check Apprise URLs)")
    return bool(ok)


def run_reverse(settings: Settings) -> dict[str, int]:
    """One-shot: remove all managed labels from every Plex item, then return."""
    from app.clients.plex import PlexClient
    from app.core.sync import LabelSync

    if not settings.label_map:
        raise ValueError(
            "TAG_LABEL_MAP is required for REVERSE (it defines which labels to remove)."
        )
    log.warning(
        "REVERSE mode: removing managed labels %s from all items%s",
        sorted(settings.managed_labels),
        " (DRY_RUN — nothing will change)" if settings.dry_run else "",
    )
    plex = PlexClient(
        settings.plex_url,
        settings.plex_token,
        settings.sections,
        device_name=settings.plex_device_name,
        client_id=settings.plex_client_id,
    )
    sync = LabelSync(
        plex=plex,
        radarr=None,
        sonarr=None,
        label_map=settings.label_map,
        managed=settings.managed_labels,
        mode=settings.label_removal,
        dry_run=settings.dry_run,
    )
    summary = sync.reverse_sweep()
    log.info("REVERSE done: processed=%d removed-from=%d", summary["processed"], summary["changed"])
    return summary


def run() -> None:
    settings = load_settings()
    setup_logging(settings.log_level, settings.log_file, settings.log_file_lines)
    log.info("Whitelistarr v%s starting", __version__)

    if settings.reverse:
        run_reverse(settings)
        return

    ui_enabled = _ui_enabled(settings)

    # Declarative (no-UI) mode fails fast on bad config; UI mode starts anyway so
    # the user can fix config in the browser.
    if not ui_enabled:
        settings.validate_runtime()

    configured = not settings.runtime_errors()
    log.info(
        "Config: ui=%s webhook=%s sweep=%s(%s) notify=%s mode=%s labels=%s configured=%s",
        ui_enabled,
        settings.feature_webhook,
        settings.feature_sweep,
        settings.sweep_cron,
        settings.feature_notify,
        settings.label_removal,
        sorted(settings.managed_labels),
        configured,
    )

    if settings.dry_run:
        log.warning("DRY_RUN enabled: no Plex labels or notifications will be applied.")

    # Serve HTTP if the UI or the webhook receiver is on; otherwise run headless.
    if ui_enabled or settings.feature_webhook:
        import uvicorn

        uvicorn.run(
            create_application(settings),
            host=settings.webhook_host,
            port=settings.webhook_port,
            log_level=settings.log_level,
            log_config=uvicorn_log_config(),
        )
    else:
        components = build_components(settings)
        components.scheduler.start()
        log.info("Scheduler started (%d jobs); webhook disabled.", len(components.scheduler.jobs()))
        try:
            threading.Event().wait()
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            components.scheduler.shutdown()


if __name__ == "__main__":
    run()
