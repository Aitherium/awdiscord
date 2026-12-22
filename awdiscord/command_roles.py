"""Per-guild, per-bot role-based scoping for Discord slash commands.

Enforced centrally in ``awdiscord.dispatch.Dispatcher`` so Aither AND every
sovereign agent bot (atlas, demiurge, hera, iris, lyra, saga, vera) share one
fail-closed role gate:

1. **Operators and server managers are never locked out.** Anyone in
   ``Dispatcher.owners`` or holding ``ADMINISTRATOR`` / ``MANAGE_GUILD`` always
   passes, including ``/command-role`` administration.
2. **Two layers, deterministic precedence:**
   - Live per-guild ``GuildStore`` overrides (slot ``_cmd_roles``, key ``rules``),
     edited in Discord via ``/command-role set|clear|list``.
   - Optional static YAML/JSON baseline (``AWDISCORD_COMMAND_ROLES_FILE``),
     keyed by guild (``default`` or ``<guild_id>``) -> bot (``*`` or agent name)
     -> command (``*`` or slash command name) -> list of allowed role IDs, role
     names (case-insensitive), or ``"admin"`` / ``"operator"``.
3. **Exact command beats wildcard ``*``.** A server can lock an entire bot
   (``*`` -> ``["Contributor"]``) while still opening ``status`` to everyone
   (``status`` -> ``["@everyone"]``), or leave the bot open and gate specific
   commands (``review`` -> ``["Maintainer", "Contributor"]``).
4. **Fail-closed on unreadable rules.** If a command has a restriction rule and
   the caller does not match any allowed role ID or role name, the command is
   refused with a clean ephemeral explanation naming the required role(s).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

SLOT = "_cmd_roles"
KEY = "rules"
ENV_FILE = "AWDISCORD_COMMAND_ROLES_FILE"
ANYONE = "@everyone"
DEFAULT_POLICY_PATHS = (
    "/etc/aither/discord_command_roles.yaml",
    "/cfg/discord_command_roles.yaml",
)


def _norm_cmd(name: Any) -> str:
    s = str(name or "").strip().lstrip("/").lower()
    return s


def _norm_bot(name: Any) -> str:
    s = str(name or "").strip().lower()
    return s or "*"


def _norm_roles(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, Iterable):
        items = [str(x).strip() for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        k = item.casefold()
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def _strip_yaml_comment(line: str) -> str:
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
            return line[:i]
    return line


def _unquote_yaml_scalar(val: str) -> Any:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        if s[0] == '"':
            try:
                return json.loads(s)
            except Exception:
                return s[1:-1]
        return s[1:-1]
    if s.isdigit():
        return int(s)
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return s


def _parse_yaml_inline_list(val: str) -> list[Any]:
    try:
        parsed = json.loads(val)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    inner = val.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[Any] = []
    buf: list[str] = []
    quote = ""
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ",":
            tok = "".join(buf).strip()
            if tok:
                items.append(_unquote_yaml_scalar(tok))
            buf = []
        else:
            buf.append(ch)
    tok = "".join(buf).strip()
    if tok:
        items.append(_unquote_yaml_scalar(tok))
    return items


def _parse_simple_yaml(raw: str) -> dict[str, Any]:
    """Stdlib-only YAML subset parser for ``discord_command_roles.yaml``.

    Supports nested indentation mappings, quoted/unquoted keys, inline lists
    (``["@everyone"]``), and block lists (``- Role``) so ``awdiscord`` stays
    stdlib-only inside containers built without PyYAML.
    """
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]
    pending_key: tuple[int, dict[str, Any], str] | None = None

    for raw_line in raw.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")

        if stripped.startswith("- "):
            item_val = _unquote_yaml_scalar(stripped[2:])
            if pending_key is not None and indent >= pending_key[0]:
                parent_indent, parent_dict, key_name = pending_key
                lst: list[Any] = []
                parent_dict[key_name] = lst
                stack.append((indent, lst))
                pending_key = None
            while len(stack) > 1 and stack[-1][0] > indent:
                stack.pop()
            if isinstance(stack[-1][1], list):
                stack[-1][1].append(item_val)
            continue

        if pending_key is not None:
            parent_indent, parent_dict, key_name = pending_key
            if indent > parent_indent:
                child: dict[str, Any] = {}
                parent_dict[key_name] = child
                stack.append((parent_indent, child))
            else:
                parent_dict[key_name] = {}
            pending_key = None

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()

        container = stack[-1][1]
        if not isinstance(container, dict):
            continue

        # Split on first ":" outside quotes.
        quote = ""
        colon = -1
        for i, ch in enumerate(stripped):
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
            elif ch == ":":
                colon = i
                break
        if colon < 0:
            continue

        key_raw = stripped[:colon].strip()
        val_raw = stripped[colon + 1:].strip()
        key = str(_unquote_yaml_scalar(key_raw))
        if not val_raw:
            pending_key = (indent, container, key)
        elif val_raw.startswith("[") and val_raw.endswith("]"):
            container[key] = _parse_yaml_inline_list(val_raw)
        else:
            container[key] = _unquote_yaml_scalar(val_raw)

    if pending_key is not None:
        _, parent_dict, key_name = pending_key
        parent_dict[key_name] = {}

    return root


def _parse_policy_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    try:
        data = _parse_simple_yaml(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_static_policy(path: Optional[str | Path] = None) -> dict[str, Any]:
    """Load optional static role-scoping policy from path, AWDISCORD_COMMAND_ROLES_FILE, or default container path."""
    if path is not None:
        p = Path(path)
        return _parse_policy_file(p) if p.is_file() else {}
    if ENV_FILE in os.environ:
        target = os.environ.get(ENV_FILE, "").strip()
        if not target:
            return {}
        p = Path(target)
        return _parse_policy_file(p) if p.is_file() else {}
    for candidate in DEFAULT_POLICY_PATHS:
        p = Path(candidate)
        if p.is_file():
            return _parse_policy_file(p)
    return {}


def guild_rules(store: Any, guild: Optional[str]) -> dict[str, list[str]]:
    """Return live per-guild command->roles map stored in GuildStore."""
    if store is None or not guild:
        return {}
    try:
        raw = store.get(str(guild), SLOT, KEY, {})
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for cmd, roles in raw.items():
        nc = _norm_cmd(cmd)
        nr = _norm_roles(roles)
        if nc and nr:
            out[nc] = nr
    return out


def set_rule(store: Any, guild: str, command: str, roles: Iterable[str]) -> list[str]:
    """Persist allowed roles for one command (or ``*``) in ``guild``."""
    g = str(guild or "").strip()
    nc = _norm_cmd(command)
    nr = _norm_roles(roles)
    if not g:
        raise ValueError("command_roles.set_rule needs a guild id")
    if not nc:
        raise ValueError("command_roles.set_rule needs a command name or '*'")
    if not nr:
        raise ValueError("command_roles.set_rule needs at least one role")

    def put(cur: Any):
        cur = dict(cur) if isinstance(cur, dict) else {}
        cur[nc] = nr
        return cur, nr

    return store.update(g, SLOT, KEY, put, {})


def clear_rule(store: Any, guild: str, command: str) -> bool:
    """Remove a per-guild role rule for ``command``."""
    g = str(guild or "").strip()
    nc = _norm_cmd(command)
    if not g or not nc:
        return False

    def drop(cur: Any):
        cur = dict(cur) if isinstance(cur, dict) else {}
        if nc not in cur:
            return cur, False
        del cur[nc]
        return cur, True

    return bool(store.update(g, SLOT, KEY, drop, {}))


def _lookup_static(policy: Mapping[str, Any], guild: str, bot_name: str,
                   command: str) -> Optional[list[str]]:
    if not isinstance(policy, Mapping):
        return None
    guilds_map = policy.get("guilds")
    if not isinstance(guilds_map, Mapping):
        guilds_map = policy
    bot = _norm_bot(bot_name)
    cmd = _norm_cmd(command)
    # Precedence: specific guild -> default; specific bot -> '*'; specific command -> '*'
    guild_keys = [str(guild), "default"] if guild else ["default"]
    bot_keys = [bot, "*"] if bot != "*" else ["*"]
    cmd_keys = [cmd, "*"] if cmd != "*" else ["*"]
    for gk in guild_keys:
        g_entry = guilds_map.get(gk)
        if not isinstance(g_entry, Mapping):
            continue
        for bk in bot_keys:
            b_entry = g_entry.get(bk)
            if not isinstance(b_entry, Mapping):
                continue
            for ck in cmd_keys:
                if ck in b_entry:
                    return _norm_roles(b_entry[ck])
    return None


def effective_roles(store: Any, guild: Optional[str], command: str, *,
                    bot_name: str = "*",
                    static_policy: Optional[Mapping[str, Any]] = None) -> Optional[list[str]]:
    """Resolve the active allowed-role list for ``(guild, bot_name, command)`` or None if open."""
    cmd = _norm_cmd(command)
    if not cmd:
        return None
    live = guild_rules(store, guild)
    if cmd in live:
        return live[cmd]
    if "*" in live:
        return live["*"]
    if static_policy:
        return _lookup_static(static_policy, str(guild or ""), bot_name, cmd)
    return None


def denial(store: Any, guild: Optional[str], command: str, *,
           bot_name: str = "*",
           member_role_ids: Iterable[str] = (),
           member_role_names: Iterable[str] = (),
           is_admin: bool = False,
           is_operator: bool = False,
           static_policy: Optional[Mapping[str, Any]] = None) -> str:
    """Return an ephemeral refusal reason when blocked by role scope, else ``""``."""
    if is_operator or is_admin:
        return ""
    if not guild:
        return ""
    allowed = effective_roles(store, guild, command, bot_name=bot_name,
                              static_policy=static_policy)
    if not allowed:
        return ""
    norm_allowed = [r.casefold() for r in allowed]
    if ANYONE in norm_allowed or "everyone" in norm_allowed:
        return ""
    if norm_allowed == ["operator"]:
        return f"Only a bot operator can run `/{_norm_cmd(command)}`."
    if norm_allowed == ["admin"] or set(norm_allowed) <= {"admin", "operator"}:
        return f"Only a server manager can run `/{_norm_cmd(command)}`."

    have_ids = {str(r).strip() for r in (member_role_ids or ()) if str(r).strip()}
    have_names = {str(r).strip().casefold() for r in (member_role_names or ()) if str(r).strip()}
    for req in allowed:
        rl = req.casefold()
        if rl in ("admin", "operator"):
            continue
        # Strip Discord mention syntax <@&12345> if stored that way.
        clean = req.strip()
        if clean.startswith("<@&") and clean.endswith(">"):
            clean = clean[3:-1]
        if clean in have_ids or clean.casefold() in have_names:
            return ""

    shown = []
    for req in allowed:
        if req.casefold() in ("admin", "operator"):
            continue
        if req.isdigit():
            shown.append(f"<@&{req}>")
        elif req.startswith("<@&") and req.endswith(">"):
            shown.append(req)
        else:
            shown.append(f"**{req}**")
    role_desc = ", ".join(shown) if shown else "an authorized role"
    return (f"Only members with {role_desc} (or a server manager) can run "
            f"`/{_norm_cmd(command)}` here.")


def format_rules(store: Any, guild: Optional[str], *, bot_name: str = "*",
                 static_policy: Optional[Mapping[str, Any]] = None) -> str:
    """Human-readable summary for ``/command-role list``."""
    live = guild_rules(store, guild)
    lines: list[str] = []
    if live:
        lines.append("**Server overrides (`/command-role`):**")
        for cmd in sorted(live):
            vals = ", ".join(f"<@&{r}>" if r.isdigit() else f"**{r}**" for r in live[cmd])
            label = "all commands (`*`)" if cmd == "*" else f"`/{cmd}`"
            lines.append(f"- {label}: {vals}")
    if static_policy and isinstance(static_policy, Mapping):
        guilds_map = static_policy.get("guilds")
        if not isinstance(guilds_map, Mapping):
            guilds_map = static_policy
        static_merged: dict[str, list[str]] = {}
        for gk in ("default", str(guild or "")):
            g_entry = guilds_map.get(gk)
            if not isinstance(g_entry, Mapping):
                continue
            for bk in ("*", _norm_bot(bot_name)):
                b_entry = g_entry.get(bk)
                if not isinstance(b_entry, Mapping):
                    continue
                for ck, rv in b_entry.items():
                    nc = _norm_cmd(ck)
                    nr = _norm_roles(rv)
                    if nc and nr:
                        static_merged[nc] = nr
        if static_merged:
            lines.append("**Policy baseline (`discord_command_roles.yaml`):**")
            for cmd in sorted(static_merged):
                vals = ", ".join(f"<@&{r}>" if r.isdigit() else f"**{r}**" for r in static_merged[cmd])
                label = "all commands (`*`)" if cmd == "*" else f"`/{cmd}`"
                lines.append(f"- {label}: {vals}")
    if not lines:
        return ("No command role restrictions are set for this server yet — "
                "all non-admin commands are open to members. Use `/command-role set` "
                "to scope any command (or `*` for the whole bot) to specific roles.")
    return "\n".join(lines)
