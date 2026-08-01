"""Outbound webhook alerts for events an operator should hear about promptly.

Alerts are best-effort and fire-and-forget: a broken or slow webhook must never
block or destabilize tuning, recovery, or the web UI.  The webhook URL and
payload format live in config.json (`alert_webhook_url`, `alert_webhook_format`)
and can be edited from Global Settings.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import requests

ALERT_FORMATS = ("json", "discord", "slack", "ntfy")


def build_payload(fmt: str, event: str, message: str, level: str):
    """Return (json_body, data_body, headers) for the configured format."""
    fmt = (fmt or "json").strip().lower()
    title = f"Bitaxe monitor: {event.replace('_', ' ')}"
    if fmt == "discord":
        return {"content": f"**{title}**\n{message}"}, None, {}
    if fmt == "slack":
        return {"text": f"{title}\n{message}"}, None, {}
    if fmt == "ntfy":
        priority = "high" if level in ("error", "success") else "default"
        headers = {
            "Title": title,
            "Priority": priority,
            "Tags": {"error": "rotating_light", "success": "tada"}.get(level, "warning"),
        }
        return None, message.encode("utf-8"), headers
    return (
        {
            "source": "bitaxe-temp-monitor",
            "event": event,
            "level": level,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
        None,
        {},
    )


def send_alert(config, event, message, level="warning", log_callback=None):
    """Send one alert if a webhook is configured. Returns True when dispatched.

    Dispatch happens on a daemon thread; the return value only reports whether
    an attempt was started, never whether the remote accepted it.
    """
    cfg = config if isinstance(config, dict) else {}
    url = str(cfg.get("alert_webhook_url") or "").strip()
    if not url or not cfg.get("alerts_enabled", True):
        return False
    fmt = str(cfg.get("alert_webhook_format") or "json")
    json_body, data_body, headers = build_payload(fmt, event, message, level)

    def _post():
        try:
            response = requests.post(
                url,
                json=json_body,
                data=data_body,
                headers=headers,
                timeout=10,
                allow_redirects=False,
            )
            if response.status_code >= 400 and log_callback:
                log_callback(
                    f"Alert webhook returned HTTP {response.status_code} "
                    f"for event '{event}'.",
                    "warning",
                )
        except requests.exceptions.RequestException as exc:
            if log_callback:
                log_callback(f"Alert webhook failed for event '{event}': {exc}", "warning")

    threading.Thread(
        target=_post,
        name="alert-webhook",
        daemon=True,
    ).start()
    return True
