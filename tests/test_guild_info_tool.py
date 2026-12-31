"""Unit tests for the read-only ``guild_info`` built-in tool and dispatch wiring."""
from __future__ import annotations

import json
from pathlib import Path

from awdiscord.builtin import BUILTIN_MODULES
from awdiscord.builtin import guild_info as gi_mod
from awdiscord.dispatch import Dispatcher
from awdiscord.plugins import PluginHost
from awdiscord.rest import RestError
from awdiscord.served import ServedGuilds
from awdiscord.store import GuildStore

GUILD_ID = "1561399233846972457"
OTHER_GUILD_ID = "1470279244113510466"
VIEW_CHANNEL = 1 << 10


class FakeRest:
    """Minimal read-only Discord REST stub for guild_info tests."""

    def __init__(self, guild_meta=None, channels=None, fail_channels: Exception | None = None):
        self.guild_meta = guild_meta
        self.channels = channels if channels is not None else []
        self.fail_channels = fail_channels
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, body=None, auth: bool = True):
        self.calls.append((method, path))
        if path.endswith("/channels"):
            if self.fail_channels is not None:
                raise self.fail_channels
            return self.channels
        if "?with_counts=true" in path:
            if isinstance(self.guild_meta, Exception):
                raise self.guild_meta
            return self.guild_meta
        raise AssertionError(f"unexpected REST call: {method} {path}")


def _sample_channels() -> list[dict]:
    return [
        {"id": "100", "type": 4, "name": "Community", "position": 0, "permission_overwrites": []},
        {"id": "101", "type": 0, "name": "general", "position": 0, "parent_id": "100", "permission_overwrites": []},
        {"id": "102", "type": 0, "name": "announcements", "position": 1, "parent_id": "100", "permission_overwrites": []},
        {"id": "103", "type": 5, "name": "releases", "position": 2, "parent_id": "100", "permission_overwrites": []},
        {"id": "104", "type": 2, "name": "Lounge", "position": 3, "parent_id": "100", "permission_overwrites": []},
        # Private category + child inheriting VIEW_CHANNEL deny for @everyone
        {
            "id": "200", "type": 4, "name": "Staff", "position": 1,
            "permission_overwrites": [{"id": GUILD_ID, "type": 0, "allow": "0", "deny": str(VIEW_CHANNEL)}],
        },
        {"id": "201", "type": 0, "name": "secret-ops", "position": 0, "parent_id": "200", "permission_overwrites": []},
        # Channel in public category with explicit @everyone deny
        {
            "id": "105", "type": 0, "name": "mod-audit", "position": 4, "parent_id": "100",
            "permission_overwrites": [{"id": GUILD_ID, "type": 0, "allow": "0", "deny": str(VIEW_CHANNEL)}],
        },
        # Uncategorized public forum channel
        {"id": "301", "type": 15, "name": "showcase", "position": 0, "parent_id": None, "permission_overwrites": []},
    ]


def test_registered_in_builtin_modules_and_always_on():
    assert "awdiscord.builtin.guild_info" in BUILTIN_MODULES
    assert gi_mod.PLUGIN.name == "guild_info"
    assert gi_mod.PLUGIN.always_on is True
    assert gi_mod.PLUGIN.default_enabled is True
    assert [t.name for t in gi_mod.PLUGIN.tools] == ["guild_info"]


def test_guild_info_public_scoping_hides_private_staff_channels(tmp_path: Path):
    film_file = tmp_path / "film.json"
    film_file.write_text(json.dumps({
        "channels": {
            "101": {"tenant": "t1", "instance": "i1", "url": "https://example.com", "project": "p1", "members": ["1"]},
            "999999": {"tenant": "t2", "instance": "i2", "url": "https://example.com", "project": "p2", "members": ["1"]},
        }
    }), encoding="utf-8")
    mirror_file = tmp_path / "mirror.json"
    mirror_file.write_text(json.dumps({
        "enabled": True,
        "guilds": {
            GUILD_ID: {"slug": "demo", "channels": ["103", "201"]},
            OTHER_GUILD_ID: {"slug": "other", "channels": ["888888"]},
        },
    }), encoding="utf-8")

    env = {
        "AWDISCORD_WATCH_CHANNELS": "101,201",
        "AWDISCORD_OPS_CHANNEL": "201",
        "AWDISCORD_FILM_MAP": str(film_file),
        "AWDISCORD_OPENAW_MIRROR_MAP": str(mirror_file),
        "AWDISCORD_VOICE_JOIN": "104,777777",
        "DISCORD_BOT_TOKEN": "MTIzNDU2Nzg5MDEyMzQ1Njc4.XXXXXX.super_secret_token_never_leak",
    }
    rest = FakeRest(
        guild_meta={"id": GUILD_ID, "name": "Test Guild", "approximate_member_count": 420, "approximate_presence_count": 37},
        channels=_sample_channels(),
    )

    out = gi_mod.guild_info(
        caller={"guild": GUILD_ID, "operator": False, "user": "999"},
        rest=rest,
        env=env,
    )

    assert "Server: Test Guild" in out
    assert "Scope: public channels visible to @everyone" in out
    assert "Members: ~420 total (~37 online)" in out
    # Public non-category channels: general, announcements, releases, Lounge, showcase = 5 (4 text, 1 voice)
    assert "Channels: 5 total (4 text, 1 voice) across 1 categories" in out
    assert "Bot-configured channels in this server: 3 of 5 (2 normal human channels)" in out
    assert "#general [film, watch]" in out
    assert "#releases (announcement) [openaw-mirror]" in out
    assert "voice:Lounge [voice-join]" in out
    assert "#showcase (forum)" in out
    # Private channels, other-guild IDs, and tokens MUST NOT leak
    assert "secret-ops" not in out
    assert "mod-audit" not in out
    assert "Staff" not in out
    assert "999999" not in out
    assert "888888" not in out
    assert "777777" not in out
    assert "super_secret_token" not in out


def test_guild_info_operator_sees_private_channels_marked():
    env = {"AWDISCORD_OPS_CHANNEL": "201"}
    rest = FakeRest(
        guild_meta={"id": GUILD_ID, "name": "Test Guild", "approximate_member_count": 50},
        channels=_sample_channels(),
    )

    out = gi_mod.guild_info(
        caller={"guild": GUILD_ID, "operator": True, "user": "178326506513235968"},
        rest=rest,
        env=env,
    )

    assert "Scope: public channels" not in out
    # All 7 non-category channels (6 text, 1 voice) across 2 categories
    assert "Channels: 7 total (6 text, 1 voice) across 2 categories" in out
    assert "#secret-ops (private) [ops/auto-post]" in out
    assert "#mod-audit (private)" in out
    assert "Staff (private) (1)" in out


def test_non_operator_cannot_override_guild_id():
    rest = FakeRest(guild_meta={"id": GUILD_ID, "name": "Own Guild"}, channels=[])
    gi_mod.guild_info(
        guild_id=OTHER_GUILD_ID,
        caller={"guild": GUILD_ID, "operator": False, "user": "555"},
        rest=rest,
        env={},
    )
    assert all(GUILD_ID in path and OTHER_GUILD_ID not in path for _, path in rest.calls)


def test_guild_info_handles_rest_error_without_leaking_secrets():
    rest = FakeRest(
        guild_meta={"id": GUILD_ID, "name": "Test Guild"},
        fail_channels=RestError(403, "Missing Access token=secret_should_not_appear"),
    )
    out = gi_mod.guild_info(guild_id=GUILD_ID, rest=rest, env={})
    assert "HTTP 403" in out
    assert "secret_should_not_appear" not in out


def test_dispatcher_always_wires_guild_info_on_guild_turns_not_dms(tmp_path: Path):
    class StubAgent:
        name = "stub"
        runs_bot_tools = True

        def ask(self, prompt, *, user="", context="", tools=None, **kw):
            return "ok"

    store = GuildStore(tmp_path / "guilds.db")
    host = PluginHost(store, operators={"178326506513235968"})
    host.add(gi_mod.PLUGIN)
    rest = FakeRest(
        guild_meta={"id": GUILD_ID, "name": "Wired Guild", "approximate_member_count": 12},
        channels=_sample_channels(),
    )
    host.rest = rest

    disp = Dispatcher(StubAgent(), host=host, owners={"178326506513235968"})

    # Guild turn: guild_info is present and bound to host.rest
    kw_guild = disp._agent_kwargs(GUILD_ID, "", user="999", question="how many channels?")
    tools_by_name = {t.name: t for t in kw_guild.get("tools") or []}
    assert "guild_info" in tools_by_name
    result = tools_by_name["guild_info"].run({})
    assert "Server: Wired Guild" in result
    assert "secret-ops" not in result  # non-operator scoping active

    # DM turn: guild_info is omitted
    kw_dm = disp._agent_kwargs(None, "", user="999", question="hi")
    dm_names = {t.name for t in kw_dm.get("tools") or []}
    assert "guild_info" not in dm_names


def test_owner_tool_loop_routes_owner_guild_turn_to_agent_with_ask_fleet_and_guild_info(tmp_path: Path):
    """Documents intentional owner-agent routing: with owner_tool_loop=True (or on a
    partner guild), owner turns use self.agent so Discord plugin tools + guild_info +
    ask_fleet can run, rather than bypassing directly to GenesisAgent (runs_bot_tools=False)."""
    class StubAgent:
        name = "local-tool-agent"
        runs_bot_tools = True

        def ask(self, prompt, *, user="", context="", tools=None, **kw):
            return "ok"

    class StubOwnerAgent:
        name = "genesis-owner-agent"
        runs_bot_tools = False

        def ask(self, prompt, *, user="", **kw):
            return "fleet-ok"

    store = GuildStore(tmp_path / "guilds.db")
    host = PluginHost(store, operators={"178326506513235968"})
    host.add(gi_mod.PLUGIN)
    host.rest = FakeRest(guild_meta={"id": GUILD_ID, "name": "Partner"}, channels=[])

    served = ServedGuilds(home=OTHER_GUILD_ID, guilds=(GUILD_ID,))
    local_agent = StubAgent()
    owner_agent = StubOwnerAgent()
    disp = Dispatcher(
        local_agent,
        host=host,
        owner_agent=owner_agent,
        owners={"178326506513235968"},
        owner_tool_loop=True,
        served=served,
    )

    brain = disp._brain_for({"guild_id": GUILD_ID, "member": {"user": {"id": "178326506513235968"}}})
    assert brain.agent is local_agent
    assert brain.reason == "partner_operator"

    kw = disp._agent_kwargs(GUILD_ID, "", user="178326506513235968", brain=brain, question="check channels")
    names = {t.name for t in kw.get("tools") or []}
    assert {"guild_info", "ask_fleet"} <= names
