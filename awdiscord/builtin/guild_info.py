"""Read-only Discord server introspection tool (``guild_info``).

Gives the agent factual visibility into the current Discord server:
- Exact text, voice, and category channel counts + channels grouped by category
- Approximate member / online counts (when Discord returns them)
- Which exact channels this bot is configured to watch, auto-post, film-bridge,
  openAW-mirror, or voice-join in versus normal human channels

Security / privacy:
- Strictly read-only (``GET /guilds/{id}?with_counts=true`` and
  ``GET /guilds/{id}/channels``).
- Never leaks bot tokens, secrets, or raw credentials.
- For non-operators, omits private channels that ``@everyone`` cannot view
  (``VIEW_CHANNEL`` denied on the channel or inherited from its category) and
  never leaks configured channel IDs outside the visible set of this guild.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Callable, Mapping

from awdiscord.plugins import Plugin, Tool
from awdiscord.rest import Rest, RestError

log = logging.getLogger("awdiscord.guild_info")

VIEW_CHANNEL = 1 << 10

CATEGORY_TYPE = 4
TEXT_TYPES = frozenset({0, 5, 15, 16})  # text, announcement, forum, media
VOICE_TYPES = frozenset({2, 13})        # voice, stage
_TYPE_SUFFIX = {
    5: "announcement",
    13: "stage",
    15: "forum",
    16: "media",
}

MAX_OUTPUT_CHARS = 3500
_SNOWFLAKE_RE = re.compile(r"^\d{1,30}$")

TOOL_DESCRIPTION = (
    "Inspect this Discord server's live structure: exact text/voice/category "
    "channel counts, channels grouped by category, approximate member count, "
    "and which exact channels this bot is configured to auto-post, watch, "
    "film-bridge, mirror, or voice-join in versus normal human channels. "
    "Call this BEFORE answering any question or claim about how many channels "
    "this server has or where the bot posts."
)


def _split_ids(raw: str) -> list[str]:
    return [tok for tok in re.split(r"[\s,]+", str(raw or "").strip()) if tok]


def _configured_channels(
    guild_id: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """Map channel_id -> sorted list of bot configuration roles for ``guild_id``."""
    source = os.environ if env is None else env
    tags: dict[str, set[str]] = {}

    def _add(cid: str, label: str) -> None:
        cid = str(cid or "").strip()
        if cid:
            tags.setdefault(cid, set()).add(label)

    # 1. AWDISCORD_WATCH_CHANNELS (triage watched channels)
    raw_watch = str(source.get("AWDISCORD_WATCH_CHANNELS") or "").strip()
    if raw_watch:
        try:
            from awdiscord.triage import MODE_CANDIDATE, parse_watch_spec

            for cid, mode in parse_watch_spec(raw_watch).items():
                if mode == MODE_CANDIDATE:
                    _add(cid, "watch")
        except Exception:  # noqa: BLE001
            for cid in _split_ids(raw_watch):
                if ":" not in cid:
                    _add(cid, "watch")

    # 2. AWDISCORD_OPS_CHANNEL (ops /notify/channel auto-post target)
    raw_ops = str(source.get("AWDISCORD_OPS_CHANNEL") or "").strip()
    for cid in _split_ids(raw_ops):
        _add(cid, "ops/auto-post")

    # 3. AWDISCORD_FILM_MAP (JSON map of channel_id -> film binding)
    raw_film = str(source.get("AWDISCORD_FILM_MAP") or "").strip()
    if raw_film:
        try:
            from awdiscord.builtin.film import load_map

            for cid in load_map(raw_film):
                _add(cid, "film")
        except Exception:  # noqa: BLE001
            pass

    # 4. AWDISCORD_OPENAW_MIRROR_MAP (JSON map of guild_id -> mirrored channels)
    raw_mirror = str(source.get("AWDISCORD_OPENAW_MIRROR_MAP") or "").strip()
    if raw_mirror:
        try:
            from awdiscord.openaw_mirror import load_config

            cfg = load_config(raw_mirror)
            rule = cfg.guilds.get(str(guild_id)) if cfg.enabled else None
            if rule is not None:
                for cid in rule.channels:
                    _add(cid, "openaw-mirror")
        except Exception:  # noqa: BLE001
            pass

    # 5. AWDISCORD_VOICE_JOIN (standing voice channels)
    raw_voice = str(source.get("AWDISCORD_VOICE_JOIN") or "").strip()
    for cid in _split_ids(raw_voice):
        _add(cid, "voice-join")

    return {cid: sorted(labels) for cid, labels in tags.items()}


def _overwrite_bits(channel: dict, role_id: str) -> tuple[int, int] | None:
    """Return ``(allow, deny)`` permission bitmasks for ``role_id``, or None."""
    target = str(role_id)
    for ow in channel.get("permission_overwrites") or ():
        if not isinstance(ow, dict):
            continue
        if str(ow.get("id") or "") != target:
            continue
        ow_type = ow.get("type")
        if ow_type not in (None, 0, "0", "role"):
            continue
        try:
            allow = int(ow.get("allow") or 0)
            deny = int(ow.get("deny") or 0)
        except (TypeError, ValueError):
            allow, deny = 0, 0
        return allow, deny
    return None


def _everyone_can_view(
    channel: dict,
    guild_id: str,
    categories_by_id: Mapping[str, dict],
) -> bool:
    """True when the ``@everyone`` role (id == ``guild_id``) can view ``channel``."""
    own = _overwrite_bits(channel, guild_id)
    if own is not None:
        allow, deny = own
        if deny & VIEW_CHANNEL:
            return False
        if allow & VIEW_CHANNEL:
            return True
    parent_id = str(channel.get("parent_id") or "")
    if parent_id and parent_id in categories_by_id:
        parent_bits = _overwrite_bits(categories_by_id[parent_id], guild_id)
        if parent_bits is not None and (parent_bits[1] & VIEW_CHANNEL):
            return False
    return True


def _default_rest(env: Mapping[str, str] | None = None) -> Rest | None:
    source = os.environ if env is None else env
    token = (
        str(source.get("AWDISCORD_TOKEN") or "").strip()
        or str(source.get("DISCORD_BOT_TOKEN") or "").strip()
    )
    if not token:
        return None
    try:
        return Rest(token)
    except Exception:  # noqa: BLE001 - invalid token must never leak
        return None


def _sort_key(ch: dict) -> tuple[int, str]:
    try:
        pos = int(ch.get("position") or 0)
    except (TypeError, ValueError):
        pos = 0
    return (pos, str(ch.get("id") or ""))


def _format_channel_label(
    ch: dict,
    tags: list[str],
    *,
    is_private: bool = False,
) -> str:
    ctype = ch.get("type")
    name = str(ch.get("name") or ch.get("id") or "unnamed").strip()
    prefix = "voice:" if ctype in VOICE_TYPES else "#"
    parts = [f"{prefix}{name}"]
    suffix = _TYPE_SUFFIX.get(ctype)
    if suffix:
        parts.append(f"({suffix})")
    if is_private:
        parts.append("(private)")
    if tags:
        parts.append(f"[{', '.join(tags)}]")
    return " ".join(parts)


def guild_info(
    guild_id: str = "",
    *,
    caller: dict | None = None,
    rest: Rest | Callable[[], Rest | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Return a concise, factual summary of a Discord server's channels and bot config."""
    is_operator = bool((caller or {}).get("operator"))
    if caller is not None:
        caller_guild = str(caller.get("guild") or "").strip()
        explicit = str(guild_id or "").strip()
        # Non-operators are strictly pinned to the current guild.
        target_guild = explicit if (is_operator and explicit) else caller_guild
    else:
        target_guild = str(guild_id or "").strip()

    if not target_guild or not _SNOWFLAKE_RE.match(target_guild):
        return "No Discord server id is available to inspect on this turn."

    client = rest() if callable(rest) else rest
    if client is None:
        client = _default_rest(env=env)
    if client is None:
        return "Discord REST client is not available to inspect this server."

    # 1. Fetch guild metadata (with approximate member counts)
    guild_meta: dict = {}
    try:
        raw_meta = client.request("GET", f"/guilds/{target_guild}?with_counts=true")
        if isinstance(raw_meta, dict):
            guild_meta = raw_meta
    except RestError as exc:
        log.warning("guild_info: guild metadata HTTP %s for %s", exc.status, target_guild)
    except Exception as exc:  # noqa: BLE001 - never leak secrets in error text
        log.warning("guild_info: guild metadata failed (%s) for %s", type(exc).__name__, target_guild)

    # 2. Fetch guild channels
    try:
        raw_channels = client.request("GET", f"/guilds/{target_guild}/channels")
    except RestError as exc:
        return f"Could not fetch server channels (Discord HTTP {exc.status})."
    except Exception as exc:  # noqa: BLE001
        return f"Could not fetch server channels ({type(exc).__name__})."

    if not isinstance(raw_channels, list):
        return "Discord returned an unexpected channel list format."

    all_channels = [ch for ch in raw_channels if isinstance(ch, dict)]
    categories_by_id = {
        str(ch.get("id") or ""): ch
        for ch in all_channels
        if ch.get("type") == CATEGORY_TYPE and ch.get("id")
    }

    # 3. Visibility scoping: non-operators only see channels @everyone can view.
    visible_by_id: dict[str, bool] = {}
    for ch in all_channels:
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        visible_by_id[cid] = _everyone_can_view(ch, target_guild, categories_by_id)

    text_channels: list[dict] = []
    voice_channels: list[dict] = []
    other_channels: list[dict] = []
    categories: list[dict] = []

    for ch in all_channels:
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        ctype = ch.get("type")
        if ctype == CATEGORY_TYPE:
            categories.append(ch)
            continue
        if not is_operator and not visible_by_id.get(cid, False):
            continue
        if ctype in TEXT_TYPES:
            text_channels.append(ch)
        elif ctype in VOICE_TYPES:
            voice_channels.append(ch)
        elif ctype not in (10, 11, 12):  # exclude threads if ever returned
            other_channels.append(ch)

    visible_non_cat = text_channels + voice_channels + other_channels
    visible_non_cat_ids = {str(ch.get("id") or "") for ch in visible_non_cat}
    visible_parent_ids = {
        str(ch.get("parent_id") or "")
        for ch in visible_non_cat
        if ch.get("parent_id")
    }

    if not is_operator:
        categories = [
            cat for cat in categories
            if visible_by_id.get(str(cat.get("id") or ""), False)
            or str(cat.get("id") or "") in visible_parent_ids
        ]

    categories.sort(key=_sort_key)
    visible_non_cat.sort(key=_sort_key)

    # 4. Configured bot-active channels (strictly intersected with visible channels in THIS guild)
    configured_all = _configured_channels(target_guild, env=env)
    configured_in_guild: list[tuple[dict, list[str]]] = []
    for ch in visible_non_cat:
        cid = str(ch.get("id") or "")
        if cid in configured_all:
            configured_in_guild.append((ch, configured_all[cid]))

    # 5. Build concise, factual output
    guild_name = str(guild_meta.get("name") or f"guild {target_guild}").strip()
    lines: list[str] = [f"Server: {guild_name} (id {target_guild})"]
    if not is_operator:
        lines.append("Scope: public channels visible to @everyone")

    approx_members = guild_meta.get("approximate_member_count")
    approx_online = guild_meta.get("approximate_presence_count")
    if isinstance(approx_members, int):
        member_line = f"Members: ~{approx_members} total"
        if isinstance(approx_online, int):
            member_line += f" (~{approx_online} online)"
        lines.append(member_line)

    total_non_cat = len(visible_non_cat)
    count_parts = [f"{len(text_channels)} text", f"{len(voice_channels)} voice"]
    if other_channels:
        count_parts.append(f"{len(other_channels)} other")
    lines.append(
        f"Channels: {total_non_cat} total ({', '.join(count_parts)}) "
        f"across {len(categories)} categories"
    )

    normal_count = total_non_cat - len(configured_in_guild)
    lines.append(
        f"Bot-configured channels in this server: {len(configured_in_guild)} of "
        f"{total_non_cat} ({normal_count} normal human channels)"
    )
    if configured_in_guild:
        for ch, tags in configured_in_guild:
            cid = str(ch.get("id") or "")
            is_priv = is_operator and not visible_by_id.get(cid, True)
            lines.append(f"  - {_format_channel_label(ch, tags, is_private=is_priv)}")
    else:
        lines.append("  - None (bot only responds when mentioned or via slash commands)")

    # Group channels by category
    by_parent: dict[str, list[dict]] = {}
    for ch in visible_non_cat:
        pid = str(ch.get("parent_id") or "")
        if pid not in categories_by_id:
            pid = ""
        by_parent.setdefault(pid, []).append(ch)

    lines.append("Channels by category:")
    uncategorized = by_parent.get("", [])
    if uncategorized:
        labels = [
            _format_channel_label(
                ch,
                configured_all.get(str(ch.get("id") or ""), []),
                is_private=(is_operator and not visible_by_id.get(str(ch.get("id") or ""), True)),
            )
            for ch in uncategorized
        ]
        lines.append(f"  Uncategorized ({len(uncategorized)}): {', '.join(labels)}")

    for cat in categories:
        cat_id = str(cat.get("id") or "")
        cat_name = str(cat.get("name") or "Category").strip()
        children = by_parent.get(cat_id, [])
        cat_priv = " (private)" if (is_operator and not visible_by_id.get(cat_id, True)) else ""
        if children:
            labels = [
                _format_channel_label(
                    ch,
                    configured_all.get(str(ch.get("id") or ""), []),
                    is_private=(is_operator and not visible_by_id.get(str(ch.get("id") or ""), True)),
                )
                for ch in children
            ]
            lines.append(f"  {cat_name}{cat_priv} ({len(children)}): {', '.join(labels)}")
        else:
            lines.append(f"  {cat_name}{cat_priv} (0): (empty)")

    out = "\n".join(lines)
    if len(out) > MAX_OUTPUT_CHARS:
        out = out[: MAX_OUTPUT_CHARS - 20].rstrip() + "\n... (truncated)"
    return out


def make_tool(
    rest_getter: Callable[[], Rest | None] | Rest | None = None,
    *,
    guild: str = "",
    operator: bool = False,
) -> Tool:
    """Build a ``guild_info`` Tool bound to ``rest_getter`` and the turn's guild/operator."""
    bound_caller = {"guild": str(guild or ""), "operator": bool(operator)}

    def _call(caller: dict | None = None) -> str:
        effective = caller if caller is not None else bound_caller
        return guild_info(caller=effective, rest=rest_getter)

    tool = Tool(
        name="guild_info",
        description=TOOL_DESCRIPTION,
        fn=_call,
        parameters={"type": "object", "properties": {}},
        wants_caller=True,
        offered=lambda c: bool((c or {}).get("guild")),
    )
    return tool.bind(bound_caller) if guild else tool


PLUGIN = Plugin(
    name="guild_info",
    version="0.1.0",
    description="Read-only Discord server channel counts, categories, and bot activity config",
    default_enabled=True,
    always_on=True,
    tools=[
        Tool(
            name="guild_info",
            description=TOOL_DESCRIPTION,
            fn=guild_info,
            parameters={"type": "object", "properties": {}},
            wants_caller=True,
            offered=lambda c: bool((c or {}).get("guild")),
        ),
    ],
)
