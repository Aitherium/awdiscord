"""Post to a Discord channel webhook. Mentions are off unless you ask for them."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlunparse

ALLOWED_HOSTS = {"discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com"}
USER_AGENT = "DiscordBot (https://github.com/Aitherium/awdiscord, 0.1)"


class WebhookError(Exception):
    pass


def post_webhook(url: str, content: str, username: str | None = None,
                 allow_mentions: bool = False, timeout: float = 15.0,
                 avatar_url: str | None = None) -> dict:
    """Send one message. Returns Discord's message object (wait=true)."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS \
            or not parsed.path.startswith("/api/webhooks/"):
        raise WebhookError("not a Discord webhook URL")
    if not content or len(content) > 2000:
        raise WebhookError("content must be 1..2000 characters")
    body = {"content": content,
            "allowed_mentions": {"parse": ["users"] if allow_mentions else []}}
    if username:
        body["username"] = username[:80]
    if avatar_url:
        if urlparse(avatar_url).scheme != "https":
            raise WebhookError("avatar_url must be https://")
        body["avatar_url"] = avatar_url
    clean_url = urlunparse(parsed._replace(fragment=""))
    sep = "&" if parsed.query else "?"
    target_url = clean_url + sep + "wait=true"
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    for attempt in range(2):
        req = urllib.request.Request(target_url, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8") or "{}"
                try:
                    return json.loads(raw)
                except ValueError as exc:
                    raise WebhookError("Discord returned invalid JSON") from exc
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = max(0.0, min(float(ra), 10.0)) if ra is not None else 1.0
                except ValueError:
                    wait = 1.0
                time.sleep(wait)
                continue
            raise WebhookError(f"Discord answered HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise WebhookError("Discord is unreachable") from exc
    raise WebhookError("Discord rate limited")
