"""Tests for per-guild, per-bot role-based command scoping (awdiscord.command_roles)."""
from __future__ import annotations

import pytest
from awdiscord import command_roles
from awdiscord.dispatch import COMMAND, COMMAND_ROLE_CMD, MANAGE_GUILD, Dispatcher
from awdiscord.store import GuildStore


class _StubAgent:
    name = "demiurge"

    def ask(self, prompt, user="", **kwargs):
        return f"answered:{prompt}"

    def health(self):
        return {"ok": True}


def _slash(name: str, *, guild: str = "100001", user: str = "u1",
           roles=(), role_names=(), perms: str = "0", options=None) -> dict:
    return {
        "type": COMMAND,
        "guild_id": guild,
        "channel_id": "c1",
        "member": {
            "user": {"id": user, "username": user},
            "roles": list(roles),
            "role_names": list(role_names),
            "permissions": perms,
        },
        "data": {"type": 1, "name": name, "options": list(options or [])},
    }


def test_static_policy_blocks_without_role_and_allows_matching_role(tmp_path):
    policy = {
        "guilds": {
            "default": {
                "demiurge": {
                    "*": ["Contributor", "999001"],
                    "status": ["@everyone"],
                }
            }
        }
    }
    store = GuildStore(tmp_path / "g.sqlite")
    d = Dispatcher(_StubAgent(), store=store, command_role_policy=policy, bot_name="demiurge")

    # Regular member without Contributor role is blocked on /ask
    denied = d.handle(_slash("ask", options=[{"name": "question", "value": "hi"}]))
    assert denied.deferred is None
    assert "Contributor" in denied.response["data"]["content"]
    assert denied.response["data"]["flags"] == 64

    # /status is explicitly @everyone so regular member succeeds
    ok_status = d.handle(_slash("status"))
    assert "Only members with" not in ok_status.response["data"]["content"]

    # Member with matching role NAME passes
    ok_name = d.handle(_slash("ask", role_names=["contributor"],
                              options=[{"name": "question", "value": "review PR"}]))
    assert ok_name.deferred is not None

    # Member with matching role ID passes
    ok_id = d.handle(_slash("ask", roles=["999001"],
                            options=[{"name": "question", "value": "review PR"}]))
    assert ok_id.deferred is not None


def test_admin_and_operator_always_bypass_and_manage_live_overrides(tmp_path):
    store = GuildStore(tmp_path / "g.sqlite")
    d = Dispatcher(_StubAgent(), store=store, owners=("op1",), bot_name="aither")

    # Non-admin cannot run /command-role set
    refused = d.handle(_slash(
        COMMAND_ROLE_CMD,
        user="rando",
        options=[{"type": 1, "name": "set", "options": [
            {"name": "command", "value": "ask"},
            {"name": "roles", "value": "Maintainer"},
        ]}],
    ))
    assert "Only server managers" in refused.response["data"]["content"]

    # Server manager restricts /ask to role ID 555123456789
    saved = d.handle(_slash(
        COMMAND_ROLE_CMD,
        user="mgr1",
        perms=str(MANAGE_GUILD),
        options=[{"type": 1, "name": "set", "options": [
            {"name": "command", "value": "ask"},
            {"name": "role", "value": "555123456789"},
        ]}],
    ))
    assert "<@&555123456789>" in saved.response["data"]["content"]

    # Member without role is blocked in guild 100001, unaffected in guild 200002
    blocked = d.handle(_slash("ask", guild="100001", options=[{"name": "question", "value": "yo"}]))
    assert blocked.deferred is None
    assert "<@&555123456789>" in blocked.response["data"]["content"]

    other_guild = d.handle(_slash("ask", guild="200002", options=[{"name": "question", "value": "yo"}]))
    assert other_guild.deferred is not None

    # Operator bypasses role gate even without guild role
    op_ok = d.handle(_slash("ask", guild="100001", user="op1",
                            options=[{"name": "question", "value": "yo"}]))
    assert op_ok.deferred is not None

    # List shows the live override
    listed = d.handle(_slash(
        COMMAND_ROLE_CMD, user="mgr1", perms=str(MANAGE_GUILD),
        options=[{"type": 1, "name": "list"}],
    ))
    assert "`/ask`" in listed.response["data"]["content"]

    # Clear removes restriction so normal member passes again
    cleared = d.handle(_slash(
        COMMAND_ROLE_CMD, user="mgr1", perms=str(MANAGE_GUILD),
        options=[{"type": 1, "name": "clear", "options": [{"name": "command", "value": "ask"}]}],
    ))
    assert "Cleared" in cleared.response["data"]["content"]
    reopened = d.handle(_slash("ask", guild="100001", options=[{"name": "question", "value": "yo"}]))
    assert reopened.deferred is not None


def test_yaml_policy_file_loads_cleanly():
    from pathlib import Path
    cfg = Path(__file__).resolve().parents[3] / "config" / "discord_command_roles.yaml"
    if not cfg.is_file():
        pytest.skip("monorepo config/discord_command_roles.yaml not present in standalone checkout")
    pol = command_roles.load_static_policy(cfg)
    assert pol.get("version") == 1
    assert "demiurge" in pol["guilds"]["default"]
    assert command_roles.denial(
        None, "12345", "review", bot_name="demiurge",
        member_role_names=["Guest"], static_policy=pol,
    ) != ""
    assert command_roles.denial(
        None, "12345", "review", bot_name="demiurge",
        member_role_names=["Contributor"], static_policy=pol,
    ) == ""


def test_stdlib_yaml_fallback_without_pyyaml(monkeypatch, tmp_path):
    import sys
    from pathlib import Path

    cfg = Path(__file__).resolve().parents[3] / "config" / "discord_command_roles.yaml"
    if not cfg.is_file():
        cfg = tmp_path / "discord_command_roles.yaml"
        cfg.write_text(
            'version: 1\n'
            'guilds:\n'
            '  default:\n'
            '    aither:\n'
            '      ask: ["@everyone"]\n'
            '    demiurge:\n'
            '      "*": ["Contributor", "Maintainer"]\n',
            encoding="utf-8",
        )
    with_yaml = command_roles.load_static_policy(cfg)
    monkeypatch.setitem(sys.modules, "yaml", None)
    without_yaml = command_roles.load_static_policy(cfg)
    assert without_yaml == with_yaml
    assert without_yaml["guilds"]["default"]["aither"]["ask"] == ["@everyone"]
    assert "Contributor" in without_yaml["guilds"]["default"]["demiurge"]["*"]


def test_load_static_policy_default_fallback_and_opt_out(tmp_path, monkeypatch):
    pol_file = tmp_path / "discord_command_roles.yaml"
    pol_file.write_text(
        'version: 1\nguilds:\n  default:\n    aither:\n      artifact: ["Verified"]\n',
        encoding="utf-8",
    )
    monkeypatch.delenv(command_roles.ENV_FILE, raising=False)
    monkeypatch.setattr(command_roles, "DEFAULT_POLICY_PATHS", (str(pol_file),))
    loaded = command_roles.load_static_policy()
    assert loaded["guilds"]["default"]["aither"]["artifact"] == ["Verified"]

    # Explicit empty env disables default fallback
    monkeypatch.setenv(command_roles.ENV_FILE, "")
    assert command_roles.load_static_policy() == {}


def test_dispatcher_derives_bot_name_from_default_persona(tmp_path, monkeypatch):
    monkeypatch.delenv("AWDISCORD_BOT_NAME", raising=False)
    monkeypatch.delenv("AITHER_DISCORD_AGENT", raising=False)
    monkeypatch.setenv("AWDISCORD_DEFAULT_PERSONA", "lyra")

    class _NamelessAgent:
        def ask(self, prompt, user="", **kwargs):
            return prompt

    d = Dispatcher(_NamelessAgent(), store=GuildStore(tmp_path / "g.sqlite"))
    assert d.bot_name == "lyra"
