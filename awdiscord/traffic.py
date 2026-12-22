"""Unified Traffic Meter, Adaptive Allowance & Playground Queue gate for awdiscord bots.

Connects any deployed ``awdiscord`` bot (main Aither bot, sovereign agent bots
``awdiscord@<agent>``, webhook persona pack, and council pack) to
AitherGenesis's live ``/api/v1/traffic/*`` plane:

- **Operators / owners bypass untouched** (``is_owner=True``).
- **External members** record live rolling traffic (``surface="discord:<bot>"``),
  receive adaptive ``max_tokens`` ceilings based on live RTX 5090 + DGX Spark +
  host headroom, and automatically enter the shared FIFO Playground waiting room
  whenever Playground Mode is engaged (manually via ``/playground on`` / Veil
  ``/admin/controls`` or automatically during a viral surge).
- **Zero external dependencies** (Python stdlib only). When no Genesis/Traffic
  URL is configured (third-party self-hosted installs or bare unit tests), the
  gate cleanly acts as an enabled=False no-op.
"""
from __future__ import annotations

import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("awdiscord.traffic")

PUBLIC_QUEUE_URL = "https://app.aitherium.com/queue"
PUBLIC_RELAY_URL = "https://relay.aitherium.com"
PUBLIC_FORUMS_URL = "https://forums.aitherium.com"

#: Marker verified by deploy gates inside running awdiscord containers.
AWDISCORD_TRAFFIC_GATE_MARKER = "AWDISCORD_TRAFFIC_GATE_V1"

#: Floor for adaptive Traffic Meter max_tokens ceilings so MicroScheduler's
#: THINKING_FLOOR never flips think=False on Discord turns under busy load.
MIN_THINKING_MAX_TOKENS = 2048


@dataclass(frozen=True)
class TrafficDecision:
    allowed: bool
    queued: bool = False
    bypass: bool = False
    reason: str = ""
    mode: str = "auto_surge"
    band: str = "abundant"
    max_tokens: int | None = None
    ticket: dict[str, Any] | None = None
    hardware: dict[str, Any] | None = None
    reply_text: str = ""
    raw: dict[str, Any] | None = None


def _build_ssl_context(ca_bundle: str) -> ssl.SSLContext:
    bundle = (ca_bundle or "").strip()
    if bundle and os.path.isfile(bundle):
        try:
            return ssl.create_default_context(cafile=bundle)
        except Exception as exc:  # noqa: BLE001
            log.debug("traffic gate CA bundle load failed (%s): %s", bundle, exc)
    ctx = ssl.create_default_context()
    # Internal cluster services (https://aitheros-genesis:8001) may use the
    # platform CA; only skip verification if explicitly opted out or no bundle.
    if os.getenv("AWDISCORD_TRAFFIC_INSECURE_TLS", "").strip() == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def format_hardware_brief(hardware: dict[str, Any] | None) -> str:
    """Format a compact 1-line RTX 5090 / DGX Spark + host telemetry line."""
    if not isinstance(hardware, dict):
        return ""
    parts: list[str] = []
    for n in hardware.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "gpu")
        label = "RTX 5090" if "5090" in nid else ("DGX Spark" if "spark" in nid or "dgx" in nid else nid)
        if not n.get("online"):
            parts.append(f"{label} offline")
            continue
        act = n.get("active_slots", 0)
        tot = n.get("total_slots", 0)
        tps = n.get("batch1_decode_tps") or 0
        tps_s = f", {tps:.0f} tok/s b=1" if tps else ""
        parts.append(f"{label} ({act}/{tot} slots{tps_s})")
    if not parts:
        cpu = hardware.get("host_cpu_pct")
        ram = hardware.get("host_ram_pct")
        if cpu is not None and ram is not None:
            parts.append(f"Host {cpu:.0f}% CPU · {ram:.0f}% RAM")
    return " · ".join(parts)


def format_queue_reply(decision: dict[str, Any]) -> str:
    """Turn a Genesis ``/api/v1/traffic/admit`` queued payload into a friendly Discord reply."""
    ticket = decision.get("ticket") if isinstance(decision.get("ticket"), dict) else {}
    hardware = decision.get("hardware") if isinstance(decision.get("hardware"), dict) else {}
    headline = str(
        decision.get("message")
        or "Okay, sure — you're in line! Hang out in live chat while your turn comes up."
    ).strip()
    queue_url = str(decision.get("public_queue_url") or PUBLIC_QUEUE_URL).strip()
    forums_url = str(decision.get("forums_url") or PUBLIC_FORUMS_URL).strip()
    chat_room = str(decision.get("chat_room") or "#commons").strip()
    lobby_room = str(decision.get("lobby_room") or "#lobby").strip()
    band = str(decision.get("band") or "viral").strip()
    mode = str(decision.get("mode") or "playground").strip()

    pos = int(ticket.get("position") or 0)
    ahead = int(ticket.get("ahead") or 0)
    eta_s = int(ticket.get("eta_s") or 0)
    active_seats = int(ticket.get("active_seats") or 0)
    max_seats = int(ticket.get("max_seats") or 0)
    t_status = str(ticket.get("status") or "queued")
    tid = str(ticket.get("ticket_id") or "")
    short_tid = tid.split(".")[0][-10:] if tid else ""

    lines = [f"⏳ **{headline}**"]
    if t_status == "admitted":
        seat_note = (
            f"Ticket `{short_tid}` is **ready to claim** "
            f"({active_seats}/{max_seats} active seats · mode `{mode}`)."
            if short_tid
            else f"Your seat is **ready to claim** ({active_seats}/{max_seats} active seats)."
        )
        lines.append(f"• **Queue:** {seat_note} Send your message again to take your turn!")
    else:
        eta_str = f"~{eta_s}s est" if eta_s > 0 else "updating"
        pos_str = f"**#{pos}** in line" if pos > 0 else "in line"
        ahead_str = f"{ahead} ahead · " if ahead > 0 else ""
        id_str = f" (`{short_tid}`)" if short_tid else ""
        lines.append(
            f"• **Queue:** {pos_str}{id_str} · {ahead_str}{eta_str} · "
            f"{active_seats}/{max_seats} active seats"
        )

    hw_brief = format_hardware_brief(hardware)
    if hw_brief:
        lines.append(f"• **Live hardware (`{band}`):** {hw_brief}")

    lines.append(
        f"• **Hang out while you wait:** Live queue & AitherRelay `{chat_room}` / `{lobby_room}` → "
        f"<{queue_url}> · Community Forums → <{forums_url}>"
    )
    if t_status != "admitted":
        lines.append(
            "• Your place in line is held automatically — I'll ping you right here the instant your seat opens (or watch live on `/queue`)."
        )
    return "\n".join(lines)


def format_status_lines(snapshot: dict[str, Any] | None) -> list[str]:
    """Render concise Traffic Meter + Hardware + Queue lines for Discord ``/status`` & ``/playground``."""
    if not isinstance(snapshot, dict) or not snapshot.get("ok"):
        return []
    mode = str(snapshot.get("mode") or "auto_surge")
    band = str(snapshot.get("band") or "unknown")
    pg = bool(snapshot.get("playground_active"))
    pressure = float(snapshot.get("overall_pressure") or 0.0)
    q = snapshot.get("queue") or {}
    t = snapshot.get("traffic") or {}
    h = snapshot.get("host") or {}
    l = snapshot.get("llm") or {}

    pg_tag = "ACTIVE (queueing external)" if pg else "standby"
    lines = [
        f"traffic: mode=`{mode}` · band=`{band}` · pressure={pressure:.1f}% · playground={pg_tag}",
        (
            f"queue: {q.get('active_seats', 0)}/{q.get('max_seats', 0)} active seats · "
            f"{q.get('waiting_count', 0)} waiting · "
            f"traffic={t.get('rpm_1m', 0)} rpm ({t.get('rps_10s', 0)} rps)"
        ),
    ]
    node_parts: list[str] = []
    for n in l.get("nodes") or []:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "gpu")
        label = "5090" if "5090" in nid else ("Spark" if "spark" in nid or "dgx" in nid else nid)
        if not n.get("online"):
            node_parts.append(f"{label}=offline")
        else:
            tps = n.get("batch1_decode_tps") or 0
            gpu = n.get("gpu_util_pct")
            gpu_s = f" {gpu:.0f}%gpu" if isinstance(gpu, (int, float)) else ""
            node_parts.append(
                f"{label}={n.get('active_slots', 0)}/{n.get('total_slots', 0)}slots "
                f"{tps:.0f}t/s(b1){gpu_s}"
            )
    if node_parts:
        lines.append(f"llm: {' | '.join(node_parts)} | sched_q={l.get('scheduler_queued', 0)}")
    if h:
        lines.append(
            f"host: cpu={h.get('cpu_pct', 0)}% ({h.get('cpu_cores', 0)}c, load={h.get('load_1m', 0)}) "
            f"· ram={h.get('ram_used_gb', 0)}/{h.get('ram_total_gb', 0)}GB ({h.get('ram_pct', 0)}%)"
        )
    by_surf = t.get("by_surface") or {}
    if by_surf:
        top = sorted(by_surf.items(), key=lambda kv: int((kv[1] or {}).get("hits_15m") or 0), reverse=True)[:5]
        surf_str = ", ".join(f"{k}={int((v or {}).get('rpm_1m') or 0)}/m" for k, v in top)
        lines.append(f"surfaces: {surf_str}")
    lines.append(f"waiting room: <{PUBLIC_QUEUE_URL}> · forums: <{PUBLIC_FORUMS_URL}>")
    return lines


class TrafficGate:
    """Client for AitherGenesis's ``/api/v1/traffic/*`` admission & playground control plane."""

    def __init__(
        self,
        base_url: str = "",
        *,
        internal_secret: str = "",
        ca_bundle: str = "",
        bot_name: str = "aither",
        timeout: float = 2.5,
        enabled: bool = True,
        transport=None,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self._secret = (internal_secret or "").strip()
        self.bot_name = (bot_name or "aither").strip().lower()
        self.timeout = max(0.5, float(timeout))
        self.enabled = bool(enabled and self.base_url)
        self._transport = transport
        self._ssl_ctx = _build_ssl_context(ca_bundle) if self.base_url.startswith("https://") else None
        self._last_err_log = 0.0
        self._err_lock = threading.Lock()
        self._watch_lock = threading.Lock()
        self._watched: dict[tuple[str, str], dict[str, Any]] = {}
        self._watcher_started = False
        self._watch_interval_s = 8.0
        self._watch_max_wait_s = 600.0
        self._watch_max_entries = 200

    @classmethod
    def from_env(cls, bot_name: str = "") -> "TrafficGate":
        flag = os.getenv("AWDISCORD_TRAFFIC_ENABLED", "1").strip().lower()
        if flag in ("0", "false", "no", "off"):
            return cls("", enabled=False)
        base = (
            os.getenv("AWDISCORD_TRAFFIC_URL")
            or os.getenv("AWDISCORD_GENESIS_URL")
            or os.getenv("AWDISCORD_OWNER_AGENT_URL")
            or ""
        ).strip()
        secret = (
            os.getenv("AITHER_INTERNAL_SECRET")
            or os.getenv("AWDISCORD_INTERNAL_SECRET")
            or ""
        ).strip()
        ca = (
            os.getenv("AWDISCORD_CA_BUNDLE")
            or os.getenv("REQUESTS_CA_BUNDLE")
            or os.getenv("SSL_CERT_FILE")
            or ""
        ).strip()
        resolved_bot = (
            bot_name
            or os.getenv("AWDISCORD_BOT_NAME")
            or os.getenv("AITHER_DISCORD_AGENT")
            or os.getenv("AWDISCORD_DEFAULT_PERSONA")
            or "aither"
        ).strip().lower()
        try:
            timeout = float(os.getenv("AWDISCORD_TRAFFIC_TIMEOUT") or "2.5")
        except ValueError:
            timeout = 2.5
        return cls(
            base,
            internal_secret=secret,
            ca_bundle=ca,
            bot_name=resolved_bot,
            timeout=timeout,
            enabled=bool(base),
        )

    def _log_err_throttled(self, label: str, exc: Exception) -> None:
        now = time.monotonic()
        with self._err_lock:
            if now - self._last_err_log < 60.0:
                return
            self._last_err_log = now
        log.warning("traffic gate %s failed (%s): %s", label, type(exc).__name__, str(exc)[:180])

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        operator_nick: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json", "User-Agent": f"awdiscord-traffic/{self.bot_name}"}
        if self._secret:
            headers["X-Internal-Key"] = self._secret
            headers["X-Internal-Token"] = self._secret
        if operator_nick:
            headers["X-Operator-Nick"] = operator_nick[:64]
        raw_body = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode("utf-8")

        if self._transport is not None:
            return self._transport(method, url, headers, body, timeout or self.timeout)

        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
        with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=timeout or self.timeout) as resp:
            data = resp.read().decode("utf-8", "replace")
            return json.loads(data) if data.strip() else {}

    def check(
        self,
        user_id: str,
        *,
        display_name: str = "",
        guild_id: str = "",
        channel_id: str = "",
        surface: str = "",
        is_owner: bool = False,
    ) -> TrafficDecision:
        """Evaluate whether this Discord user's turn is admitted or queued in Playground Mode."""
        if not self.enabled:
            return TrafficDecision(allowed=True, reason="traffic_gate_disabled")
        surf = (surface or f"discord:{self.bot_name}").strip().lower()[:40]
        uid = str(user_id or "").strip()
        vid = f"discord:{uid}" if uid else ""
        payload = {
            "surface": surf,
            "visitor_id": vid,
            "nick": (display_name or (f"discord-{uid[-4:]}" if uid else "discord-guest"))[:32],
            "guild_id": str(guild_id or ""),
            "channel_id": str(channel_id or ""),
            "is_privileged": bool(is_owner),
        }
        try:
            got = self._request("POST", "/api/v1/traffic/admit", payload)
        except Exception as exc:  # noqa: BLE001 - fail-open on transient Genesis hiccup
            self._log_err_throttled("admit", exc)
            return TrafficDecision(allowed=True, reason="traffic_gate_unreachable")

        allowed = bool(got.get("allowed", True))
        allowance = got.get("allowance") if isinstance(got.get("allowance"), dict) else {}
        max_tokens = allowance.get("max_tokens")
        if isinstance(max_tokens, (int, float)) and int(max_tokens) > 0:
            max_tokens_int: int | None = max(int(max_tokens), MIN_THINKING_MAX_TOKENS)
        else:
            max_tokens_int = None
        reply_text = "" if allowed else format_queue_reply(got)
        return TrafficDecision(
            allowed=allowed,
            queued=not allowed,
            bypass=bool(got.get("bypass", False)),
            reason=str(got.get("reason") or ""),
            mode=str(got.get("mode") or "auto_surge"),
            band=str(got.get("band") or "abundant"),
            max_tokens=max_tokens_int,
            ticket=got.get("ticket") if isinstance(got.get("ticket"), dict) else None,
            hardware=got.get("hardware") if isinstance(got.get("hardware"), dict) else None,
            reply_text=reply_text,
            raw=got,
        )

    def meter_snapshot(self) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            return self._request("GET", "/api/v1/traffic/meter", timeout=min(self.timeout + 1.5, 5.0))
        except Exception as exc:  # noqa: BLE001
            self._log_err_throttled("meter", exc)
            return None

    def watch_ticket(
        self,
        ticket_id: str,
        user_id: str,
        channel_id: str,
        notify_fn,
        *,
        poll_interval_s: float | None = None,
        max_wait_s: float | None = None,
    ) -> bool:
        """Watch a queued Discord ticket and proactively ping the user once promoted to admitted."""
        if not self.enabled or not ticket_id or not user_id or not channel_id or not callable(notify_fn):
            return False
        key = (str(user_id), str(channel_id))
        now = time.monotonic()
        with self._watch_lock:
            if poll_interval_s is not None and poll_interval_s > 0:
                self._watch_interval_s = float(poll_interval_s)
            if len(self._watched) >= self._watch_max_entries and key not in self._watched:
                oldest = min(self._watched.items(), key=lambda kv: kv[1].get("added_at", 0.0))[0]
                self._watched.pop(oldest, None)
            self._watched[key] = {
                "ticket_id": str(ticket_id),
                "user_id": str(user_id),
                "channel_id": str(channel_id),
                "notify_fn": notify_fn,
                "added_at": now,
                "expires_at": now + float(max_wait_s or self._watch_max_wait_s),
            }
            if not self._watcher_started:
                self._watcher_started = True
                t = threading.Thread(
                    target=self._watch_loop,
                    name=f"awdiscord-queue-watch-{self.bot_name}",
                    daemon=True,
                )
                t.start()
        return True

    def _poll_watched_once(self) -> int:
        """Single synchronous poll sweep over watched tickets (also used by unit tests)."""
        now = time.monotonic()
        with self._watch_lock:
            entries = list(self._watched.items())
        promoted = 0
        for key, item in entries:
            if now >= item["expires_at"]:
                with self._watch_lock:
                    self._watched.pop(key, None)
                continue
            tid = item["ticket_id"]
            try:
                got = self._request("GET", f"/api/v1/traffic/queue/ticket/{tid}", timeout=min(self.timeout, 3.0))
            except Exception:
                continue
            tkt = got.get("ticket") if isinstance(got, dict) else None
            if not isinstance(tkt, dict):
                continue
            status = str(tkt.get("status") or "")
            if status == "admitted":
                with self._watch_lock:
                    cur = self._watched.get(key)
                    if cur is None or cur.get("ticket_id") != tid:
                        continue
                    self._watched.pop(key, None)
                rem = int(tkt.get("lease_remaining_s") or 180)
                uid = item["user_id"]
                ch = item["channel_id"]
                msg = (
                    f"<@{uid}> ✅ **You're up!** Your active Playground seat is live "
                    f"(~{rem}s window) — drop your question now!\n"
                    f"• Live waiting room: <{PUBLIC_QUEUE_URL}>"
                )
                try:
                    item["notify_fn"](ch, uid, msg)
                    promoted += 1
                except Exception as exc:  # noqa: BLE001
                    self._log_err_throttled("push_notify", exc)
            elif status in ("released", "expired"):
                with self._watch_lock:
                    cur = self._watched.get(key)
                    if cur is not None and cur.get("ticket_id") == tid:
                        self._watched.pop(key, None)
        return promoted

    def _watch_loop(self) -> None:
        while True:
            time.sleep(max(0.05, self._watch_interval_s))
            with self._watch_lock:
                if not self._watched:
                    self._watcher_started = False
                    return
            try:
                self._poll_watched_once()
            except Exception as exc:  # noqa: BLE001
                self._log_err_throttled("watch_loop", exc)

    def set_playground(
        self,
        enabled: bool,
        *,
        actor: str = "discord-operator",
        announcement: str | None = None,
        max_external_seats: int | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "error": "Traffic Meter is not configured on this bot."}
        path = "/api/v1/traffic/playground/on" if enabled else "/api/v1/traffic/playground/off"
        body: dict[str, Any] = {}
        if enabled:
            if announcement:
                body["announcement"] = announcement
            if max_external_seats is not None:
                body["max_external_seats"] = int(max_external_seats)
        try:
            return self._request("POST", path, body or None, operator_nick=actor, timeout=5.0)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            return {"ok": False, "error": f"HTTP {exc.code}: {detail}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def set_mode(
        self,
        mode: str,
        *,
        actor: str = "discord-operator",
        max_external_seats: int | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "error": "Traffic Meter is not configured on this bot."}
        body: dict[str, Any] = {"mode": mode}
        if max_external_seats is not None:
            body["max_external_seats_override"] = int(max_external_seats)
        try:
            return self._request("POST", "/api/v1/traffic/mode", body, operator_nick=actor, timeout=5.0)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            return {"ok": False, "error": f"HTTP {exc.code}: {detail}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


_DEFAULT_GATE: TrafficGate | None = None
_DEFAULT_LOCK = threading.Lock()


def get_traffic_gate(bot_name: str = "") -> TrafficGate:
    """Process-wide TrafficGate singleton shared by Dispatcher, agents pack, and council pack."""
    global _DEFAULT_GATE
    with _DEFAULT_LOCK:
        if _DEFAULT_GATE is None:
            _DEFAULT_GATE = TrafficGate.from_env(bot_name=bot_name)
        return _DEFAULT_GATE


def set_default_traffic_gate(gate: TrafficGate | None) -> None:
    """Test/runtime hook to swap the process-wide gate."""
    global _DEFAULT_GATE
    with _DEFAULT_LOCK:
        _DEFAULT_GATE = gate
