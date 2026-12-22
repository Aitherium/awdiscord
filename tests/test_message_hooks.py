"""Plugin message hooks: dispatched only to active plugins, only for human non-mention
server messages, and only when some active plugin registered a hook."""
from __future__ import annotations

from types import SimpleNamespace

from awdiscord.gateway import CHAT, HOOK, IGNORE, Bot, build_intents, mentions_bot, message_route
from awdiscord.plugins import Plugin, PluginHost
from awdiscord.store import GuildStore

TOKEN = "a" * 24 + "." + "G" * 6 + "." + "x" * 38  # fake, bot-token shaped


def _host(tmp_path, *plugins):
    return PluginHost(GuildStore(tmp_path / "g.db"), plugins=list(plugins))


def _msg(content="hello", guild="g1"):
    return {"id": "m1", "channel_id": "c1", "guild_id": guild, "user": "u1",
            "content": content}


def test_dispatch_reaches_only_active_plugins(tmp_path):
    seen = []
    on = Plugin("on", "0.1", "on", default_enabled=True,
                on_message=[lambda e: seen.append(("on", e.content, e.channel)) or True])
    off = Plugin("off", "0.1", "off", default_enabled=False,
                 on_message=[lambda e: seen.append(("off", e.content)) or True])
    host = _host(tmp_path, off, on)
    assert host.has_message_hooks("g1")
    assert host.dispatch_message(_msg("hi")) is True
    assert seen == [("on", "hi", "c1")]


def test_disabled_plugin_hook_is_not_counted(tmp_path):
    off = Plugin("off", "0.1", "off", on_message=[lambda e: True])
    host = _host(tmp_path, off)
    assert host.has_message_hooks("g1") is False
    assert host.dispatch_message(_msg()) is False
    host.set_enabled("g1", "off", True)
    assert host.has_message_hooks("g1") is True


def test_no_hook_and_dm_are_not_dispatched(tmp_path):
    host = _host(tmp_path, Plugin("plain", "0.1", "p", default_enabled=True))
    assert host.has_message_hooks("g1") is False
    assert host.has_message_hooks(None) is False
    assert host.dispatch_message(_msg(guild=None)) is False


def test_raising_hook_does_not_stop_the_next(tmp_path):
    def boom(e):
        raise RuntimeError("bug")
    got = []
    a = Plugin("a", "0.1", "a", default_enabled=True, on_message=[boom])
    b = Plugin("b", "0.1", "b", default_enabled=True,
               on_message=[lambda e: got.append(e.user) or True])
    host = _host(tmp_path, a, b)
    assert host.dispatch_message(_msg()) is True
    assert got == ["u1"]


def test_false_hook_means_not_handled(tmp_path):
    host = _host(tmp_path, Plugin("a", "0.1", "a", default_enabled=True,
                                  on_message=[lambda e: False]))
    assert host.dispatch_message(_msg()) is False


def test_route_skips_non_mention_without_hooks():
    assert message_route(own=False, author_bot=False, is_dm=False, mentioned=False,
                         hooks=False) == IGNORE
    assert message_route(own=False, author_bot=False, is_dm=False, mentioned=False,
                         hooks=True) == HOOK


def test_route_keeps_mention_and_dm_behaviour():
    for hooks in (False, True):
        assert message_route(own=False, author_bot=False, is_dm=False, mentioned=True,
                             hooks=hooks) == CHAT
        assert message_route(own=False, author_bot=False, is_dm=True, mentioned=False,
                             hooks=hooks) == CHAT


def test_route_drops_bot_and_webhook_authors():
    for mentioned in (False, True):
        assert message_route(own=False, author_bot=True, is_dm=False,
                             mentioned=mentioned, hooks=True) == IGNORE
        assert message_route(own=True, author_bot=False, is_dm=False,
                             mentioned=mentioned, hooks=True) == IGNORE


class _Agent:
    name = "a"
    personas: dict = {}

    def ask(self, *a, **k):
        return "x"


def test_bot_wires_rest_into_host_and_hands_messages_over(tmp_path):
    got = []
    p = Plugin("a", "0.1", "a", default_enabled=True,
               on_message=[lambda e: got.append(e.rest) or True])
    host = _host(tmp_path, p)
    bot = Bot(TOKEN, _Agent(), host=host)
    assert host.rest is bot.rest
    assert bot.handle_guild_message(_msg()) is True
    assert got == [bot.rest]


def test_bot_without_host_handles_nothing():
    bot = Bot(TOKEN, _Agent())
    assert bot.handle_guild_message(_msg()) is False


def test_plugin_on_ready_starts_a_daemon_at_boot_and_survives_one_failing(tmp_path):
    started = []

    def boom(host):
        raise RuntimeError("no store")

    host = _host(tmp_path,
                 Plugin("good", "0.1", "g", default_enabled=True,
                        on_ready=[lambda h: started.append(h)]),
                 Plugin("bad", "0.1", "b", on_ready=[boom]))
    bot = Bot(TOKEN, _Agent(), host=host)
    out = bot.start_plugin_daemons()
    assert started == [host]
    assert out["good"] == "ok"
    assert out["bad"].startswith("RuntimeError")
    assert bot.start_plugin_daemons()["good"] == "ok"     # never disabled by a peer


def test_a_bot_with_no_host_starts_no_daemon():
    assert Bot(TOKEN, _Agent()).start_plugin_daemons() == {}


def test_message_content_intent_is_opt_in(monkeypatch):
    class Intents:
        @staticmethod
        def none():
            return Intents()

    class D:
        pass
    D.Intents = Intents
    monkeypatch.delenv("AWDISCORD_MESSAGE_CONTENT", raising=False)
    intents, chat, _ = build_intents(D)
    assert chat and intents.message_content is False
    monkeypatch.setenv("AWDISCORD_MESSAGE_CONTENT", "1")
    intents, _, _ = build_intents(D)
    assert intents.message_content is True


def _role(bot_id=None, role_id=None):
    return SimpleNamespace(
        id=role_id,
        tags=SimpleNamespace(bot_id=bot_id) if bot_id is not None else None,
    )


def test_a_mention_of_the_bots_own_managed_role_counts_as_a_mention():
    me = SimpleNamespace(id=1470)
    by_user = SimpleNamespace(mentions=[me], role_mentions=[])
    by_own_role = SimpleNamespace(mentions=[], role_mentions=[_role(bot_id=1470)])
    assert mentions_bot(by_user, me)
    assert mentions_bot(by_own_role, me)


def test_unmentionable_managed_role_in_raw_content_counts_as_a_mention():
    """Regular members without MENTION_EVERYONE get empty role_mentions from Discord."""
    me = SimpleNamespace(id=1470273764708057120)
    guild = SimpleNamespace(roles=[
        _role(bot_id=1470273764708057120, role_id=1568496000929234977),
        _role(bot_id=99, role_id=222222),
        _role(role_id=333333),
    ])
    msg = SimpleNamespace(
        mentions=[],
        role_mentions=[],
        content="<@&1568496000929234977> what is zero-authy and how do I run it?",
        guild=guild,
    )
    assert mentions_bot(msg, me)
    other_bot = SimpleNamespace(mentions=[], role_mentions=[], content="<@&222222> hi", guild=guild)
    other_role = SimpleNamespace(mentions=[], role_mentions=[], content="<@&333333> hi", guild=guild)
    assert not mentions_bot(other_bot, me)
    assert not mentions_bot(other_role, me)


def test_another_role_or_another_bots_role_is_not_a_mention():
    me = SimpleNamespace(id=1470)
    assert not mentions_bot(SimpleNamespace(mentions=[], role_mentions=[_role()]), me)
    assert not mentions_bot(SimpleNamespace(mentions=[], role_mentions=[_role(bot_id=99)]), me)
    assert not mentions_bot(SimpleNamespace(mentions=[], role_mentions=[]), me)
    assert not mentions_bot(SimpleNamespace(), me)
