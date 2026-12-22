"""Discord Trace Cards — compact, transparent work receipts for Aither turns.

Shows the served model, elapsed time, thinking indicator, tool calls (with args,
timing, or error), and a click-to-reveal spoiler of Aither's reasoning — all
redacted through ``turn_context._SECRET_RE`` so secrets never leak to Discord.

Gated by ``AWDISCORD_TRACE_CARDS`` (default ON: ``"1"``; disabled when set to
``"0"``, ``"false"``, ``"off"``, or ``"no"``).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from awdiscord.turn_context import _SECRET_RE

# Obsidian / Aitherium palette
COLOR_WARN = 0xF59E0B    # amber: tool failure or cross-model substitution
COLOR_OK = 0x22C55E      # green: >=1 tool succeeded cleanly
COLOR_THINK = 0x06B6D4   # cyan: pure reasoning / text-only turn

MAX_TOOL_LINES = 6
MAX_ARGS_CHARS = 60
MAX_DETAIL_CHARS = 80
MAX_THOUGHT_CHARS = 320
MAX_AUTHOR_CHARS = 256
MAX_FIELD_CHARS = 1024

_OFF_VALUES = frozenset({"0", "false", "off", "no"})
_WS_RE = re.compile(r"\s+")


def trace_cards_enabled() -> bool:
    """Return True unless ``AWDISCORD_TRACE_CARDS`` is explicitly disabled."""
    raw = str(os.getenv("AWDISCORD_TRACE_CARDS", "1") or "1").strip().lower()
    return raw not in _OFF_VALUES


def _sanitize(text: Any, limit: int) -> str:
    """Redact secrets, collapse whitespace, and truncate cleanly to ``limit``."""
    raw = str(text or "")
    redacted = _SECRET_RE.sub("[redacted]", raw)
    collapsed = _WS_RE.sub(" ", redacted).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _format_args(args: Any) -> str:
    if isinstance(args, dict):
        try:
            raw = json.dumps(args, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            raw = str(args)
    elif args is None or args == "":
        raw = "{}"
    else:
        raw = str(args)
    return _sanitize(raw, MAX_ARGS_CHARS).replace("`", "'")


def _format_tool_line(call: dict[str, Any]) -> str:
    ok = bool(call.get("ok", True))
    icon = "✅" if ok else "❌"
    name = _sanitize(call.get("tool") or "tool", 40).replace("`", "'")
    args_s = _format_args(call.get("args"))
    if not ok:
        err = _sanitize(call.get("error") or "failed", MAX_DETAIL_CHARS)
        return f"{icon} `{name}({args_s})` · {err}"
    ms = int(call.get("ms") or 0)
    preview = _sanitize(call.get("preview") or "", MAX_DETAIL_CHARS)
    if preview:
        return f"{icon} `{name}({args_s})` · {ms}ms · {preview}"
    return f"{icon} `{name}({args_s})` · {ms}ms"


def _reasoning_tokens(usage: dict[str, Any]) -> int:
    if not isinstance(usage, dict):
        return 0
    details = usage.get("completion_tokens_details")
    if isinstance(details, dict):
        val = details.get("reasoning_tokens")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    val = usage.get("reasoning_tokens")
    if isinstance(val, (int, float)) and val > 0:
        return int(val)
    return 0


def _format_thought(reasoning: str) -> str:
    excerpt = _sanitize(reasoning, MAX_THOUGHT_CHARS)
    if not excerpt:
        return ""
    # Prevent inner double-pipes from prematurely closing the Discord spoiler.
    safe = excerpt.replace("||", "| |")
    return f"||{safe}||"


def _cost_label(route: dict[str, Any], usage: dict[str, Any]) -> str:
    for src in (route, usage):
        if isinstance(src, dict):
            raw = src.get("cost_usd")
            if isinstance(raw, (int, float)) and raw > 0:
                return f"${raw:.4f}"
    return "local $0.00"


def build_trace_embed(
    turn: dict[str, Any] | None,
    *,
    read_count: int = 0,
    where: str = "",
) -> dict[str, Any] | None:
    """Build a compact Discord embed dict summarizing a turn's work, or ``None``.

    Returns ``None`` when trace cards are disabled or when ``turn`` carries no
    model/route, tool calls, or reasoning (preserving exact payloads in minimal
    unit-test mocks).
    """
    if not trace_cards_enabled():
        return None
    if not isinstance(turn, dict) or not turn:
        return None

    route = turn.get("route") if isinstance(turn.get("route"), dict) else {}
    served_model = str(
        route.get("served_by") or route.get("requested") or turn.get("model") or ""
    ).strip()
    tools = [t for t in (turn.get("tools") or []) if isinstance(t, dict)]
    reasoning = str(turn.get("reasoning") or "").strip()
    usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
    elapsed_ms = int(turn.get("elapsed_ms") or 0)
    turn_id = str(turn.get("turn_id") or "").strip()
    cross_model = bool(route.get("cross_model"))

    if not served_model and not tools and not reasoning:
        return None

    any_failed = any(t.get("ok") is False for t in tools)
    if any_failed or cross_model:
        color = COLOR_WARN
    elif tools:
        color = COLOR_OK
    else:
        color = COLOR_THINK

    model_label = _sanitize(served_model or turn.get("agent") or "aither", 64)
    elapsed_s = f"{max(0, elapsed_ms) / 1000.0:.1f}s"
    author_parts = [f"⚡ Aither Trace · {model_label}", elapsed_s]
    think_toks = _reasoning_tokens(usage)
    if think_toks > 0:
        author_parts.append(f"think: {think_toks} tok")
    elif reasoning:
        author_parts.append("think: on")
    author_name = " · ".join(author_parts)[:MAX_AUTHOR_CHARS]

    fields: list[dict[str, Any]] = []
    if tools:
        lines = [_format_tool_line(t) for t in tools[:MAX_TOOL_LINES]]
        if len(tools) > MAX_TOOL_LINES:
            lines.append(f"… +{len(tools) - MAX_TOOL_LINES} more")
        val = "\n".join(lines)
        if len(val) > MAX_FIELD_CHARS:
            val = val[: MAX_FIELD_CHARS - 1].rstrip() + "…"
        fields.append({"name": "Tools", "value": val, "inline": False})

    thought_val = _format_thought(reasoning)
    if thought_val:
        fields.append({"name": "Thought", "value": thought_val, "inline": False})

    footer_parts: list[str] = []
    if turn_id:
        footer_parts.append(f"turn {turn_id}")
    if read_count > 0:
        noun = "msg" if read_count == 1 else "msgs"
        where_s = f" {where.strip()}" if where and where.strip() else ""
        footer_parts.append(f"read {read_count} {noun}{where_s}")
    footer_parts.append(_cost_label(route, usage))

    embed: dict[str, Any] = {
        "color": color,
        "author": {"name": author_name},
        "footer": {"text": " · ".join(footer_parts)},
    }
    if fields:
        embed["fields"] = fields
    return embed
