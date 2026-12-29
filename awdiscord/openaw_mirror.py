"""openaw_mirror -- opt-in Discord -> openAW.org Live Knowledge Mirror.

Mirrors allowlisted Discord guild messages and thread posts into the tenant
control plane (``POST /api/tenants/mirror-discord``) so configured tenant
workspaces publish real-time knowledge updates onto ``openaw.org``.

Design invariants (fail-closed):
- **Default opt-in only**: unset, missing, disabled, or malformed config mirrors
  nothing. Private DMs, unconfigured guilds, disabled guilds, and non-allowlisted
  channels are strictly refused.
- **Non-blocking**: gateway handlers call :func:`feed_message` / :func:`feed_thread`
  which validate, dedup, rate-limit, and enqueue in O(1) without touching the
  network on the asyncio event loop. Delivery runs on a background worker thread
  or offloaded via ``asyncio.to_thread`` in :meth:`OpenAWMirror.amirror_event`.
- **Secrets hygiene**: ``X-Aither-Platform-Key`` is loaded exclusively from the
  secrets lane (``AWDISCORD_OPENAW_PLATFORM_KEY_FILE``,
  ``AWDISCORD_OPENAW_PLATFORM_KEY``, ``<state>/cf-platform-key``,
  ``/run/secrets/cf-platform-key``, ``/root/.aither/workspaces/cf/.platform-key``,
  or optional ``AitherSecrets``), never hardcoded, never logged, and never
  returned by :func:`stats`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("awdiscord.openaw_mirror")

#: Canonical Cloudflare tenant platform ingress for Discord -> openAW mirrors.
DEFAULT_ENDPOINT = "https://aither-tenant-platform.aithernet.workers.dev/api/tenants/mirror-discord"

#: Environment variable pointing to the JSON guild->workspace mirror config file.
CONFIG_ENV = "AWDISCORD_OPENAW_MIRROR_MAP"

#: Optional override for the target mirror-discord HTTP endpoint.
ENDPOINT_ENV = "AWDISCORD_OPENAW_MIRROR_URL"

#: Secrets-lane env vars (file path preferred over raw env var).
KEY_FILE_ENV = "AWDISCORD_OPENAW_PLATFORM_KEY_FILE"
KEY_ENV = "AWDISCORD_OPENAW_PLATFORM_KEY"

#: Default secret file locations checked when KEY_FILE_ENV is unset.
DEFAULT_KEY_PATHS = (
    "/run/secrets/cf-platform-key",
    "/root/.aither/workspaces/cf/.platform-key",
)

#: Valid tenant workspace slug syntax (matches aither-tenant-platform SLUG_RE).
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$")

#: Operational caps.
DEFAULT_MAX_PER_MINUTE = 30
DEFAULT_DEDUP_TTL_S = 3600.0
DEFAULT_DEDUP_MAX_ENTRIES = 4096
DEFAULT_QUEUE_MAX = 1000
DEFAULT_TIMEOUT_S = 15.0
MAX_CONTENT_CHARS = 8000
USER_AGENT = "awdiscord-openaw-mirror/1.0"
PLATFORM_KEY_HEADER = "X-Aither-Platform-Key"


@dataclass(frozen=True)
class GuildMirrorRule:
    """Opt-in mirror policy for a single Discord guild."""

    guild_id: str
    slug: str
    channels: frozenset[str]
    enabled: bool = True
    include_threads: bool = True
    include_bots: bool = False
    max_per_minute: int = 0


@dataclass(frozen=True)
class MirrorConfig:
    """Parsed openAW mirror configuration (fail-closed defaults)."""

    enabled: bool = False
    endpoint: str = DEFAULT_ENDPOINT
    max_per_minute: int = DEFAULT_MAX_PER_MINUTE
    dedup_ttl_s: float = DEFAULT_DEDUP_TTL_S
    dedup_max_entries: int = DEFAULT_DEDUP_MAX_ENTRIES
    guilds: dict[str, GuildMirrorRule] = field(default_factory=dict)
    source_path: str = ""


@dataclass(frozen=True)
class MirrorDecision:
    """Outcome of opt-in filtering, dedup, rate-limiting, and payload shaping."""

    allowed: bool
    reason: str
    payload: dict[str, str] | None = None
    endpoint: str = DEFAULT_ENDPOINT


def _g(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _sid(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _valid_endpoint(url: str) -> str:
    """Accept only https:// URLs (plus localhost http:// for local tests)."""
    cleaned = (url or "").strip()
    if not cleaned:
        return DEFAULT_ENDPOINT
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme == "https" and host:
        return cleaned
    if scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return cleaned
    log.warning("openaw_mirror: refusing non-HTTPS endpoint scheme=%s", scheme or "empty")
    return ""


def _parse_int(value: Any, default: int, *, minimum: int = 1, maximum: int = 100000) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _parse_float(value: Any, default: float, *, minimum: float = 1.0, maximum: float = 86400.0 * 7) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def parse_config(raw: Any, *, source_path: str = "") -> MirrorConfig:
    """Parse raw JSON dict into a fail-closed :class:`MirrorConfig`."""
    if not isinstance(raw, dict):
        return MirrorConfig(enabled=False, source_path=source_path)

    if not bool(raw.get("enabled", False)):
        return MirrorConfig(enabled=False, source_path=source_path)

    env_endpoint = (os.getenv(ENDPOINT_ENV) or "").strip()
    endpoint = _valid_endpoint(env_endpoint or str(raw.get("endpoint") or DEFAULT_ENDPOINT))
    if not endpoint:
        return MirrorConfig(enabled=False, source_path=source_path)

    rl = raw.get("rate_limit") if isinstance(raw.get("rate_limit"), dict) else {}
    max_per_min = _parse_int(rl.get("max_per_minute"), DEFAULT_MAX_PER_MINUTE, minimum=1, maximum=6000)
    dedup_ttl_s = _parse_float(rl.get("dedup_ttl_s"), DEFAULT_DEDUP_TTL_S, minimum=1.0)
    dedup_max = _parse_int(rl.get("dedup_max_entries"), DEFAULT_DEDUP_MAX_ENTRIES, minimum=16, maximum=100000)

    raw_guilds = raw.get("guilds")
    guilds: dict[str, GuildMirrorRule] = {}
    if isinstance(raw_guilds, dict):
        for raw_gid, entry in raw_guilds.items():
            gid = _sid(raw_gid)
            if not gid or not isinstance(entry, dict):
                continue
            if not bool(entry.get("enabled", True)):
                continue
            slug = _sid(entry.get("slug")).lower()
            if not SLUG_RE.match(slug):
                log.warning("openaw_mirror: skipping guild %s with invalid slug", gid)
                continue
            raw_channels = entry.get("channels")
            if not isinstance(raw_channels, list):
                continue
            channels = frozenset(
                cid for cid in (_sid(c) for c in raw_channels)
                if cid and cid != "*"
            )
            if not channels:
                # Fail-closed: an explicit non-empty channel allowlist is mandatory.
                continue
            per_guild_rpm = _parse_int(entry.get("max_per_minute"), 0, minimum=0, maximum=6000)
            guilds[gid] = GuildMirrorRule(
                guild_id=gid,
                slug=slug,
                channels=channels,
                enabled=True,
                include_threads=bool(entry.get("include_threads", True)),
                include_bots=bool(entry.get("include_bots", False)),
                max_per_minute=per_guild_rpm,
            )

    return MirrorConfig(
        enabled=bool(guilds),
        endpoint=endpoint,
        max_per_minute=max_per_min,
        dedup_ttl_s=dedup_ttl_s,
        dedup_max_entries=dedup_max,
        guilds=guilds,
        source_path=source_path,
    )


def load_config(path: str | Path | None = None) -> MirrorConfig:
    """Load mirror config from ``path`` or ``AWDISCORD_OPENAW_MIRROR_MAP``.

    Missing, unset, disabled, or invalid files return an inactive config.
    """
    raw_path = str(path).strip() if path is not None else (os.getenv(CONFIG_ENV) or "").strip()
    if not raw_path or raw_path.lower() in ("0", "off", "none", "false"):
        return MirrorConfig(enabled=False)
    p = Path(raw_path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        log.warning("openaw_mirror: config unreadable (%s); mirror disabled", type(exc).__name__)
        return MirrorConfig(enabled=False, source_path=str(p))
    return parse_config(data, source_path=str(p))


def load_platform_key(*, key_file: str | Path | None = None) -> str:
    """Resolve ``X-Aither-Platform-Key`` from the secrets lane. Never logs values."""
    candidates: list[Path] = []
    if key_file is not None and str(key_file).strip():
        candidates.append(Path(str(key_file).strip()))
    env_file = (os.getenv(KEY_FILE_ENV) or "").strip()
    if env_file:
        candidates.append(Path(env_file))

    for candidate in candidates:
        try:
            if candidate.is_file():
                secret = candidate.read_text(encoding="utf-8").strip()
                if secret:
                    return secret
        except OSError:
            continue

    env_val = (os.getenv(KEY_ENV) or "").strip()
    if env_val:
        return env_val

    state_dir = (os.getenv("AWDISCORD_STATE_DIR") or "").strip()
    fallback_paths: list[Path] = []
    if state_dir:
        fallback_paths.append(Path(state_dir) / "cf-platform-key")
    fallback_paths.extend(Path(p) for p in DEFAULT_KEY_PATHS)

    for candidate in fallback_paths:
        try:
            if candidate.is_file():
                secret = candidate.read_text(encoding="utf-8").strip()
                if secret:
                    return secret
        except OSError:
            continue

    # Optional AitherSecrets lane when running inside full AitherOS runtime.
    try:
        from lib.core.AitherSecrets import get_secret  # type: ignore[import-not-found]

        for secret_name in ("AITHER_PLATFORM_KEY", "CF_PLATFORM_KEY"):
            val = (get_secret(secret_name) or "").strip()
            if val:
                return val
    except Exception:  # noqa: BLE001 - optional integration only
        pass

    return ""


def _extract_author(obj: Any) -> tuple[str, bool]:
    """Return ``(author_display_name, is_bot)`` for a Discord message or thread."""
    author = _g(obj, "author")
    if author is None:
        author = _g(obj, "owner")
    if isinstance(author, str):
        return (author.strip() or "member", bool(_g(obj, "author_bot", False)))
    if author is None:
        owner_id = _sid(_g(obj, "owner_id"))
        return (f"user:{owner_id}" if owner_id else "member", False)
    is_bot = bool(_g(author, "bot", False))
    for attr in ("global_name", "display_name", "name", "username"):
        val = _sid(_g(author, attr))
        if val:
            return (val, is_bot)
    aid = _sid(_g(author, "id"))
    return (f"user:{aid}" if aid else "member", is_bot)


def _extract_content(kind: str, obj: Any) -> str:
    """Shape clean text content for openAW mirror storage."""
    if kind == "thread_create":
        title = _sid(_g(obj, "name"))
        starter = _g(obj, "starter_message")
        body = _sid(_g(starter, "content")) if starter is not None else _sid(_g(obj, "content"))
        if title and body:
            text = f"[Thread] {title}\n\n{body}"
        elif title:
            text = f"[Thread] {title}"
        else:
            text = body
        return text[:MAX_CONTENT_CHARS]

    text = _sid(_g(obj, "content"))
    raw_attachments = _g(obj, "attachments") or []
    names: list[str] = []
    for att in raw_attachments:
        fname = _sid(_g(att, "filename") or _g(att, "url"))
        if fname:
            names.append(fname)
    if names:
        suffix = f"[attachments: {', '.join(names[:8])}]"
        text = f"{text}\n{suffix}".strip() if text else suffix
    return text[:MAX_CONTENT_CHARS]


def _extract_ids(kind: str, obj: Any) -> tuple[str, str, str, str]:
    """Return ``(guild_id, channel_id, parent_id, message_id)``."""
    guild = _g(obj, "guild")
    guild_id = _sid(_g(guild, "id")) or _sid(_g(obj, "guild_id"))

    if kind == "thread_create":
        thread_id = _sid(_g(obj, "id") or _g(obj, "channel_id"))
        parent_id = _sid(_g(obj, "parent_id"))
        starter = _g(obj, "starter_message")
        starter_id = _sid(_g(starter, "id")) if starter is not None else ""
        explicit_mid = _sid(_g(obj, "message_id") or _g(obj, "messageId"))
        message_id = explicit_mid or starter_id or (f"thread-{thread_id}" if thread_id else "")
        return (guild_id, thread_id, parent_id, message_id)

    channel = _g(obj, "channel")
    channel_id = _sid(_g(channel, "id")) or _sid(_g(obj, "channel_id"))
    parent_id = _sid(_g(channel, "parent_id")) or _sid(_g(obj, "parent_id"))
    message_id = _sid(_g(obj, "id") or _g(obj, "message_id") or _g(obj, "messageId"))
    return (guild_id, channel_id, parent_id, message_id)


def _default_http_post(
    endpoint: str,
    payload: dict[str, str],
    platform_key: str,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> tuple[int, str]:
    """Send JSON POST with ``X-Aither-Platform-Key`` via stdlib urllib."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        PLATFORM_KEY_HEADER: platform_key,
    }
    req = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
    ctx = None
    if endpoint.startswith("https://"):
        ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            raw = resp.read().decode("utf-8", errors="replace")[:1024]
            return status, raw
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:512]
        except Exception:  # noqa: BLE001
            pass
        return int(exc.code), err_body


class OpenAWMirror:
    """Opt-in, deduplicated, rate-limited, non-blocking Discord -> openAW mirror."""

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        config: MirrorConfig | None = None,
        key_file: str | Path | None = None,
        post_fn: Callable[[str, dict[str, str], str, float], tuple[int, str]] | None = None,
        clock: Callable[[], float] | None = None,
        queue_max: int = DEFAULT_QUEUE_MAX,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._explicit_config = config
        self._config_path = str(config_path).strip() if config_path is not None else None
        self._key_file = str(key_file).strip() if key_file is not None else None
        self._post_fn = post_fn or _default_http_post
        self._clock = clock or time.monotonic
        self._timeout_s = float(timeout_s)

        self._lock = threading.Lock()
        self._cfg_cache: tuple[str, int, int, MirrorConfig] | None = None
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._rate_windows: dict[str, deque[float]] = {}
        self._queue: queue.Queue[tuple[str, dict[str, str]] | None] = queue.Queue(maxsize=max(1, queue_max))
        self._worker_started = False
        self._warned_no_key = False

        # Safe observability counters (never store secrets or message bodies).
        self._counts: dict[str, int] = {
            "enqueued": 0,
            "delivered": 0,
            "failed": 0,
            "dropped_queue_full": 0,
            "deduped": 0,
            "rate_limited": 0,
            "refused_dm": 0,
            "refused_unconfigured_guild": 0,
            "refused_channel": 0,
            "ignored_bot": 0,
            "ignored_empty": 0,
            "missing_platform_key": 0,
        }
        self._last_status: int = 0
        self._last_delivered_at: float = 0.0
        self._last_error: str = ""

    def _overrides_path(self) -> Path | None:
        state_dir = (os.getenv("AWDISCORD_STATE_DIR") or "").strip()
        if not state_dir:
            return None
        return Path(state_dir) / "openaw_mirror_overrides.json"

    def _apply_overrides(self, cfg: MirrorConfig) -> MirrorConfig:
        ov_path = self._overrides_path()
        if ov_path is None or not ov_path.is_file():
            return cfg
        try:
            raw = json.loads(ov_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg
        raw_guilds = raw.get("guilds")
        if not isinstance(raw_guilds, dict) or not raw_guilds:
            return cfg
        merged = dict(cfg.guilds)
        for gid_raw, entry in raw_guilds.items():
            gid = _sid(gid_raw)
            if not gid or not isinstance(entry, dict):
                continue
            if not bool(entry.get("enabled", True)):
                merged.pop(gid, None)
                continue
            slug = str(entry.get("slug") or "").strip()
            if not slug and gid in merged:
                slug = merged[gid].slug
            raw_chs = entry.get("channels")
            channels = frozenset(
                cid for cid in (_sid(c) for c in (raw_chs or ()))
                if cid and cid != "*"
            )
            if not slug or not channels:
                continue
            prev = merged.get(gid)
            merged[gid] = GuildMirrorRule(
                guild_id=gid,
                slug=slug,
                channels=channels,
                enabled=True,
                include_threads=bool(entry.get(
                    "include_threads", prev.include_threads if prev else True,
                )),
                include_bots=bool(entry.get(
                    "include_bots", prev.include_bots if prev else False,
                )),
                max_per_minute=_parse_int(
                    entry.get("max_per_minute"),
                    prev.max_per_minute if prev else 0,
                    minimum=0,
                    maximum=6000,
                ),
            )
        return MirrorConfig(
            enabled=bool(merged),
            endpoint=cfg.endpoint,
            max_per_minute=cfg.max_per_minute,
            dedup_ttl_s=cfg.dedup_ttl_s,
            dedup_max_entries=cfg.dedup_max_entries,
            guilds=merged,
            source_path=cfg.source_path,
        )

    def set_guild_channels(
        self,
        guild_id: str,
        slug: str,
        channels: list[str],
        *,
        enabled: bool = True,
        include_threads: bool = True,
        include_bots: bool = False,
    ) -> dict[str, Any]:
        """Persist a live per-guild channel mirror override in state dir and invalidate cache."""
        gid = _sid(guild_id)
        if not gid:
            raise ValueError("guild_id is required")
        cleaned = sorted({cid for cid in (_sid(c) for c in (channels or [])) if cid and cid != "*"})
        ov_path = self._overrides_path()
        if ov_path is None:
            raise RuntimeError("AWDISCORD_STATE_DIR is not configured")
        data: dict[str, Any] = {"version": 1, "guilds": {}}
        if ov_path.is_file():
            try:
                loaded = json.loads(ov_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("guilds"), dict):
                    data = loaded
            except (OSError, ValueError) as exc:
                log.warning("openaw_mirror: existing overrides unreadable: %s", type(exc).__name__)
        data.setdefault("guilds", {})[gid] = {
            "slug": str(slug or "").strip(),
            "enabled": bool(enabled),
            "channels": cleaned,
            "include_threads": bool(include_threads),
            "include_bots": bool(include_bots),
        }
        ov_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = ov_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(ov_path)
        with self._lock:
            self._cfg_cache = None
        return self.stats()

    def config(self) -> MirrorConfig:
        """Return active config, reloading automatically if the config or override file changed."""
        if self._explicit_config is not None:
            return self._explicit_config
        raw_path = (
            self._config_path
            if self._config_path is not None
            else (os.getenv(CONFIG_ENV) or "").strip()
        )
        disabled_cfg = raw_path.lower() in ("0", "off", "none", "false")
        p = Path(raw_path) if (raw_path and not disabled_cfg) else None
        ov_path = self._overrides_path()
        base_sig: tuple[str, int, int] = ("", 0, 0)
        if p is not None:
            try:
                st = p.stat()
                base_sig = (str(p), st.st_mtime_ns, st.st_size)
            except OSError:
                base_sig = (str(p), -1, -1)
        ov_sig: tuple[int, int] = (0, 0)
        if ov_path is not None:
            try:
                ost = ov_path.stat()
                ov_sig = (ost.st_mtime_ns, ost.st_size)
            except OSError:
                ov_sig = (0, 0)
        sig_key = f"{base_sig[0]}|{ov_sig[0]}|{ov_sig[1]}"
        sig = (sig_key, base_sig[1], base_sig[2])
        with self._lock:
            if self._cfg_cache is not None and self._cfg_cache[:3] == sig:
                return self._cfg_cache[3]
        has_base = p is not None and base_sig[1] >= 0
        loaded = load_config(p) if has_base else MirrorConfig(enabled=False)
        loaded = self._apply_overrides(loaded)
        with self._lock:
            self._cfg_cache = (sig[0], sig[1], sig[2], loaded)
        return loaded

    def _bump(self, key: str) -> None:
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1

    def _check_dedup_and_rate(
        self,
        *,
        guild_id: str,
        message_id: str,
        max_per_minute: int,
        dedup_ttl_s: float,
        dedup_max: int,
    ) -> str:
        """Atomically enforce dedup by messageId and per-guild rate limit.

        Returns ``""`` when admitted, or ``"duplicate_message"`` / ``"rate_limited"``.
        """
        now = self._clock()
        with self._lock:
            # Prune expired dedup entries from oldest end.
            while self._seen:
                oldest_id, oldest_ts = next(iter(self._seen.items()))
                if now - oldest_ts >= dedup_ttl_s:
                    self._seen.pop(oldest_id, None)
                else:
                    break
            if message_id in self._seen:
                self._counts["deduped"] += 1
                return "duplicate_message"

            # Sliding 60-second window per guild.
            win = self._rate_windows.setdefault(guild_id, deque())
            cutoff = now - 60.0
            while win and win[0] <= cutoff:
                win.popleft()
            if len(win) >= max_per_minute:
                self._counts["rate_limited"] += 1
                return "rate_limited"

            # Admit: record both message_id and rate-limit timestamp.
            win.append(now)
            self._seen[message_id] = now
            while len(self._seen) > dedup_max:
                self._seen.popitem(last=False)
            return ""

    def evaluate(self, kind: str, obj: Any) -> MirrorDecision:
        """Apply opt-in guild/channel filtering, dedup, rate-limiting, and payload shaping."""
        if kind not in ("message", "thread_create") or obj is None:
            return MirrorDecision(False, "unsupported_kind")

        cfg = self.config()
        if not cfg.enabled or not cfg.guilds:
            return MirrorDecision(False, "disabled")

        guild_id, channel_id, parent_id, message_id = _extract_ids(kind, obj)
        if not guild_id:
            self._bump("refused_dm")
            return MirrorDecision(False, "dm_refused")

        rule = cfg.guilds.get(guild_id)
        if rule is None or not rule.enabled:
            self._bump("refused_unconfigured_guild")
            return MirrorDecision(False, "unconfigured_guild")

        in_direct_channel = bool(channel_id and channel_id in rule.channels)
        in_allowlisted_thread = bool(
            rule.include_threads and parent_id and parent_id in rule.channels
        )
        if kind == "thread_create":
            if not rule.include_threads or not (in_direct_channel or in_allowlisted_thread):
                self._bump("refused_channel")
                return MirrorDecision(False, "channel_not_allowlisted")
        elif not (in_direct_channel or in_allowlisted_thread):
            self._bump("refused_channel")
            return MirrorDecision(False, "channel_not_allowlisted")

        author, is_bot = _extract_author(obj)
        if is_bot and not rule.include_bots:
            self._bump("ignored_bot")
            return MirrorDecision(False, "bot_ignored")

        if not message_id:
            return MirrorDecision(False, "missing_message_id")

        content = _extract_content(kind, obj)
        if not content:
            self._bump("ignored_empty")
            return MirrorDecision(False, "empty_content")

        rpm = rule.max_per_minute if rule.max_per_minute > 0 else cfg.max_per_minute
        rejection = self._check_dedup_and_rate(
            guild_id=guild_id,
            message_id=message_id,
            max_per_minute=rpm,
            dedup_ttl_s=cfg.dedup_ttl_s,
            dedup_max=cfg.dedup_max_entries,
        )
        if rejection:
            return MirrorDecision(False, rejection)

        payload = {
            "slug": rule.slug,
            "guildId": guild_id,
            "channelId": channel_id or parent_id,
            "author": author,
            "content": content,
            "messageId": message_id,
        }
        return MirrorDecision(True, "ok", payload=payload, endpoint=cfg.endpoint)

    def _deliver(self, endpoint: str, payload: dict[str, str]) -> dict[str, Any]:
        """Execute a single POST with secrets-lane authentication. Never logs key or body."""
        key = load_platform_key(key_file=self._key_file)
        if not key:
            with self._lock:
                self._counts["missing_platform_key"] += 1
                self._last_error = "missing_platform_key"
                should_warn = not self._warned_no_key
                self._warned_no_key = True
            if should_warn:
                log.warning("openaw_mirror: platform key not configured; skipping delivery")
            return {"ok": False, "mirrored": False, "reason": "missing_platform_key", "status_code": 0}

        try:
            status, body = self._post_fn(endpoint, payload, key, self._timeout_s)
        except Exception as exc:  # noqa: BLE001 - mirror must never crash the gateway
            err_name = type(exc).__name__
            with self._lock:
                self._counts["failed"] += 1
                self._last_error = err_name
            log.warning("openaw_mirror: post failed (%s) slug=%s", err_name, payload.get("slug", ""))
            return {
                "ok": False,
                "mirrored": False,
                "reason": "http_error",
                "error": err_name,
                "status_code": 0,
            }

        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = body[:256]

        ok = 200 <= status < 300
        with self._lock:
            self._last_status = status
            if ok:
                self._counts["delivered"] += 1
                self._last_delivered_at = time.time()
                self._last_error = ""
            else:
                self._counts["failed"] += 1
                self._last_error = f"http_{status}"
        if not ok:
            log.warning("openaw_mirror: upstream rejected status=%d slug=%s", status, payload.get("slug", ""))
        return {
            "ok": ok,
            "mirrored": ok,
            "reason": "delivered" if ok else f"http_{status}",
            "status_code": status,
            "slug": payload["slug"],
            "messageId": payload["messageId"],
            "response": parsed,
        }

    def _drain(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            endpoint, payload = item
            try:
                self._deliver(endpoint, payload)
            except Exception as exc:  # noqa: BLE001
                log.warning("openaw_mirror: worker error %s", type(exc).__name__)
            finally:
                self._queue.task_done()

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker_started:
                return
            t = threading.Thread(target=self._drain, name="awdiscord-openaw-mirror", daemon=True)
            t.start()
            self._worker_started = True

    def feed(self, kind: str, obj: Any) -> bool:
        """Fire-and-forget gateway hook. Never raises, never blocks the event loop."""
        try:
            decision = self.evaluate(kind, obj)
        except Exception as exc:  # noqa: BLE001
            log.warning("openaw_mirror: evaluate error %s", type(exc).__name__)
            return False
        if not decision.allowed or decision.payload is None:
            return False
        self._ensure_worker()
        try:
            self._queue.put_nowait((decision.endpoint, decision.payload))
            self._bump("enqueued")
            return True
        except queue.Full:
            self._bump("dropped_queue_full")
            return False

    def feed_message(self, message: Any) -> bool:
        """Queue an allowlisted Discord guild message (or thread message) for mirroring."""
        return self.feed("message", message)

    def feed_thread(self, thread: Any) -> bool:
        """Queue an allowlisted Discord thread creation event for mirroring."""
        return self.feed("thread_create", thread)

    def dispatch_sync(self, kind: str, obj: Any) -> dict[str, Any]:
        """Synchronously evaluate and POST one event (for admin/inbox calls and tests)."""
        decision = self.evaluate(kind, obj)
        if not decision.allowed or decision.payload is None:
            return {
                "ok": True,
                "mirrored": False,
                "reason": decision.reason,
                "status_code": 0,
            }
        return self._deliver(decision.endpoint, decision.payload)

    async def amirror_event(self, kind: str, obj: Any) -> dict[str, Any]:
        """Async non-blocking evaluation and HTTP POST (offloads I/O off the event loop)."""
        decision = self.evaluate(kind, obj)
        if not decision.allowed or decision.payload is None:
            return {
                "ok": True,
                "mirrored": False,
                "reason": decision.reason,
                "status_code": 0,
            }
        return await asyncio.to_thread(self._deliver, decision.endpoint, decision.payload)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued background items finish (testing helper)."""
        done = threading.Event()

        def _wait() -> None:
            self._queue.join()
            done.set()

        t = threading.Thread(target=_wait, daemon=True)
        t.start()
        return done.wait(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        """Return safe operational telemetry (never includes secrets or message bodies)."""
        cfg = self.config()
        key_present = bool(load_platform_key(key_file=self._key_file))
        with self._lock:
            counts = dict(self._counts)
            last_status = self._last_status
            last_delivered_at = self._last_delivered_at
            last_error = self._last_error
            dedup_size = len(self._seen)
        return {
            "enabled": cfg.enabled,
            "endpoint": cfg.endpoint,
            "config_path": cfg.source_path,
            "platform_key_configured": key_present,
            "guilds": {
                gid: {
                    "slug": rule.slug,
                    "channels": sorted(rule.channels),
                    "include_threads": rule.include_threads,
                    "include_bots": rule.include_bots,
                    "max_per_minute": rule.max_per_minute or cfg.max_per_minute,
                }
                for gid, rule in sorted(cfg.guilds.items())
            },
            "queued": self._queue.qsize(),
            "dedup_cache_size": dedup_size,
            "counts": counts,
            "last_status": last_status,
            "last_delivered_at": last_delivered_at,
            "last_error": last_error,
        }


# --------------------------------------------------------------------------- default singleton

_default_lock = threading.Lock()
_default_instance: OpenAWMirror | None = None


def get_mirror() -> OpenAWMirror:
    global _default_instance
    with _default_lock:
        if _default_instance is None:
            _default_instance = OpenAWMirror()
        return _default_instance


def reset_default_mirror(instance: OpenAWMirror | None = None) -> None:
    """Replace or clear the process-wide default mirror (used by tests)."""
    global _default_instance
    with _default_lock:
        _default_instance = instance


def feed_message(message: Any) -> bool:
    return get_mirror().feed_message(message)


def feed_thread(thread: Any) -> bool:
    return get_mirror().feed_thread(thread)


def dispatch_sync(kind: str, obj: Any) -> dict[str, Any]:
    return get_mirror().dispatch_sync(kind, obj)


def stats() -> dict[str, Any]:
    return get_mirror().stats()


def set_guild_channels(
    guild_id: str,
    slug: str,
    channels: list[str],
    *,
    enabled: bool = True,
    include_threads: bool = True,
    include_bots: bool = False,
) -> dict[str, Any]:
    return get_mirror().set_guild_channels(
        guild_id,
        slug,
        channels,
        enabled=enabled,
        include_threads=include_threads,
        include_bots=include_bots,
    )


DEFAULT_OPENAW_INBOUND_URL = "https://www.openaw.org/api/bridge/discord/inbound"


def post_discord_dm_to_openaw(
    *,
    author_name: str,
    content: str,
    target_login: str = "",
    target_discord_handle: str = "",
    sender_discord_handle: str = "",
    endpoint: str = "",
    bridge_secret: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Opt-in Discord DM -> openAW DM bridge delivery (fail-closed without secret)."""
    secret = (bridge_secret or os.getenv("OPENAW_BRIDGE_SECRET") or load_platform_key() or "").strip()
    if not secret:
        return {"ok": False, "error": "bridge_secret_missing"}
    if not (target_login or target_discord_handle):
        return {"ok": False, "error": "target_required"}
    body_text = (content or "").strip()[:MAX_CONTENT_CHARS]
    if not body_text:
        return {"ok": False, "error": "empty_content"}
    url = (endpoint or os.getenv("AWDISCORD_OPENAW_INBOUND_URL") or DEFAULT_OPENAW_INBOUND_URL).strip()
    payload = json.dumps({
        "mode": "dm",
        "author": (author_name or "Discord User")[:80],
        "body": body_text,
        "target_login": target_login.strip().lower(),
        "target_discord_handle": target_discord_handle.strip(),
        "sender_discord_handle": sender_discord_handle.strip(),
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-OpenAW-Bridge-Secret": secret,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return {"ok": 200 <= resp.status < 300, "status": resp.status, "response": json.loads(raw) if raw else {}}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": exc.read().decode("utf-8", "replace")[:300]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def post_openaw_to_discord_webhook(
    *,
    webhook_url: str,
    project_slug: str,
    channel_key: str,
    author: str,
    body: str,
    title: str = "",
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Outbound openAW -> Discord webhook mirror helper (validates https Discord webhook URL)."""
    hook = (webhook_url or "").strip()
    if not re.match(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$", hook):
        return {"ok": False, "error": "invalid_discord_webhook_url"}
    text = f"[s/{project_slug} #{channel_key}] " + (f"**{title}**\n{body}" if title else body)
    payload = json.dumps({
        "username": f"{author} · s/{project_slug}"[:80],
        "content": text[:1950],
        "allowed_mentions": {"parse": []},
    }).encode("utf-8")
    req = urllib.request.Request(
        hook,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return {"ok": 200 <= resp.status < 300, "status": resp.status}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "status": exc.code, "error": exc.read().decode("utf-8", "replace")[:300]}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


__all__ = [
    "CONFIG_ENV",
    "DEFAULT_ENDPOINT",
    "DEFAULT_OPENAW_INBOUND_URL",
    "ENDPOINT_ENV",
    "GuildMirrorRule",
    "KEY_ENV",
    "KEY_FILE_ENV",
    "MirrorConfig",
    "MirrorDecision",
    "OpenAWMirror",
    "PLATFORM_KEY_HEADER",
    "SLUG_RE",
    "dispatch_sync",
    "feed_message",
    "feed_thread",
    "get_mirror",
    "load_config",
    "load_platform_key",
    "parse_config",
    "post_discord_dm_to_openaw",
    "post_openaw_to_discord_webhook",
    "reset_default_mirror",
    "stats",
]
