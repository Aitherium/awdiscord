"""Unit tests for awdiscord.openaw_mirror (opt-in Discord -> openAW.org mirror)."""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from awdiscord import openaw_mirror
from awdiscord.openaw_mirror import OpenAWMirror, load_config, parse_config


def _cfg_dict(**overrides) -> dict:
    base = {
        "version": 1,
        "enabled": True,
        "endpoint": "https://aither-tenant-platform.aithernet.workers.dev/api/tenants/mirror-discord",
        "rate_limit": {"max_per_minute": 30, "dedup_ttl_s": 3600, "dedup_max_entries": 100},
        "guilds": {
            "g-tenant": {
                "slug": "e2e-u-618618",
                "enabled": True,
                "channels": ["ch-kb", "ch-updates"],
                "include_threads": True,
                "include_bots": False,
            }
        },
    }
    base.update(overrides)
    return base


def _write_cfg(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "openaw_mirror.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def _write_key(tmp_path: Path, value: str = "test-platform-key-value") -> Path:
    p = tmp_path / ".platform-key"
    p.write_text(value + "\n", encoding="utf-8")
    return p


# -- opt-in & fail-closed config parsing --------------------------------------


def test_default_unconfigured_is_disabled(monkeypatch):
    monkeypatch.delenv("AWDISCORD_OPENAW_MIRROR_MAP", raising=False)
    cfg = load_config()
    assert cfg.enabled is False
    assert cfg.guilds == {}


def test_disabled_or_missing_file_fails_closed(tmp_path):
    assert load_config(tmp_path / "does-not-exist.json").enabled is False

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    assert load_config(bad).enabled is False

    off = _write_cfg(tmp_path, _cfg_dict(enabled=False))
    assert load_config(off).enabled is False


def test_empty_channels_wildcard_and_invalid_slug_are_rejected():
    cfg = parse_config({
        "enabled": True,
        "guilds": {
            "g-empty": {"slug": "valid-slug", "channels": []},
            "g-wild": {"slug": "valid-slug", "channels": ["*"]},
            "g-badslug": {"slug": "INVALID_SLUG!", "channels": ["ch1"]},
            "g-disabled": {"slug": "valid-slug", "enabled": False, "channels": ["ch1"]},
        },
    })
    assert cfg.enabled is False
    assert cfg.guilds == {}


def test_non_https_remote_endpoint_is_refused():
    cfg = parse_config(_cfg_dict(endpoint="http://evil.example/api/tenants/mirror-discord"))
    assert cfg.enabled is False


# -- privacy & opt-in filtering -----------------------------------------------


def test_dm_and_unconfigured_guild_and_unlisted_channel_are_refused(tmp_path):
    cfg_path = _write_cfg(tmp_path, _cfg_dict())
    key_path = _write_key(tmp_path)
    sent = []

    m = OpenAWMirror(
        config_path=cfg_path,
        key_file=key_path,
        post_fn=lambda url, payload, key, timeout: (sent.append((url, payload, key)) or (202, '{"ok":true}')),
    )

    # Private DM (guild is None)
    dm = SimpleNamespace(
        id="m-dm", guild=None, channel=SimpleNamespace(id="ch-kb", parent_id=None),
        author=SimpleNamespace(id="u1", display_name="Alice", bot=False),
        content="private dm secret", attachments=[],
    )
    assert m.evaluate("message", dm).reason == "dm_refused"

    # Unconfigured guild
    other_guild = SimpleNamespace(
        id="m-other", guild=SimpleNamespace(id="g-other"),
        channel=SimpleNamespace(id="ch-kb", parent_id=None),
        author=SimpleNamespace(id="u1", display_name="Alice", bot=False),
        content="partner guild msg", attachments=[],
    )
    assert m.evaluate("message", other_guild).reason == "unconfigured_guild"

    # Configured guild, non-allowlisted channel
    other_ch = SimpleNamespace(
        id="m-ch", guild=SimpleNamespace(id="g-tenant"),
        channel=SimpleNamespace(id="ch-private", parent_id=None),
        author=SimpleNamespace(id="u1", display_name="Alice", bot=False),
        content="private channel", attachments=[],
    )
    assert m.evaluate("message", other_ch).reason == "channel_not_allowlisted"

    # Bot message ignored by default
    bot_msg = SimpleNamespace(
        id="m-bot", guild=SimpleNamespace(id="g-tenant"),
        channel=SimpleNamespace(id="ch-kb", parent_id=None),
        author=SimpleNamespace(id="b1", display_name="SomeBot", bot=True),
        content="bot chatter", attachments=[],
    )
    assert m.evaluate("message", bot_msg).reason == "bot_ignored"

    assert sent == []
    st = m.stats()
    assert st["counts"]["refused_dm"] == 1
    assert st["counts"]["refused_unconfigured_guild"] == 1
    assert st["counts"]["refused_channel"] == 1
    assert st["counts"]["ignored_bot"] == 1


# -- payload shaping & threads ------------------------------------------------


def test_message_and_thread_payload_shaping(tmp_path):
    cfg_path = _write_cfg(tmp_path, _cfg_dict())
    key_path = _write_key(tmp_path, "secret-key-xyz")
    captured = []

    def fake_post(url, payload, key, timeout):
        captured.append((url, payload, key))
        return 202, json.dumps({"ok": True, "id": payload["messageId"], "queued_for_openaw": True})

    m = OpenAWMirror(config_path=cfg_path, key_file=key_path, post_fn=fake_post)

    # Regular allowlisted channel message
    msg = SimpleNamespace(
        id="m-101",
        guild=SimpleNamespace(id="g-tenant"),
        channel=SimpleNamespace(id="ch-kb", parent_id=None),
        author=SimpleNamespace(id="u1", global_name="David", name="david_u", bot=False),
        content="Shipped v1 release notes",
        attachments=[SimpleNamespace(filename="notes.md", url="https://cdn.example/notes.md")],
    )
    res = m.dispatch_sync("message", msg)
    assert res["ok"] is True and res["mirrored"] is True and res["status_code"] == 202

    # Message inside a thread whose parent_id is allowlisted
    thread_msg = SimpleNamespace(
        id="m-102",
        guild=SimpleNamespace(id="g-tenant"),
        channel=SimpleNamespace(id="th-55", parent_id="ch-kb"),
        author=SimpleNamespace(id="u2", display_name="Lyra", bot=False),
        content="Thread reply with decision",
        attachments=[],
    )
    res2 = m.dispatch_sync("message", thread_msg)
    assert res2["ok"] is True and res2["mirrored"] is True

    # thread_create event under an allowlisted parent channel
    thread_ev = SimpleNamespace(
        id="th-77",
        parent_id="ch-updates",
        guild=SimpleNamespace(id="g-tenant"),
        name="Release 2.0 Architecture",
        owner=SimpleNamespace(id="u3", display_name="Vera", bot=False),
        starter_message=SimpleNamespace(id="m-770", content="Spec attached."),
    )
    res3 = m.dispatch_sync("thread_create", thread_ev)
    assert res3["ok"] is True and res3["mirrored"] is True

    assert len(captured) == 3
    assert captured[0][1] == {
        "slug": "e2e-u-618618",
        "guildId": "g-tenant",
        "channelId": "ch-kb",
        "author": "David",
        "content": "Shipped v1 release notes\n[attachments: notes.md]",
        "messageId": "m-101",
    }
    assert captured[0][2] == "secret-key-xyz"
    assert captured[1][1]["channelId"] == "th-55"
    assert captured[1][1]["messageId"] == "m-102"
    assert captured[2][1]["channelId"] == "th-77"
    assert captured[2][1]["messageId"] == "m-770"
    assert captured[2][1]["content"] == "[Thread] Release 2.0 Architecture\n\nSpec attached."


def test_threads_excluded_when_include_threads_false(tmp_path):
    data = _cfg_dict()
    data["guilds"]["g-tenant"]["include_threads"] = False
    m = OpenAWMirror(config_path=_write_cfg(tmp_path, data), key_file=_write_key(tmp_path))

    thread_msg = {
        "id": "m-201",
        "guild_id": "g-tenant",
        "channel_id": "th-99",
        "parent_id": "ch-kb",
        "author": {"id": "u1", "name": "alice", "bot": False},
        "content": "reply in thread",
    }
    assert m.evaluate("message", thread_msg).reason == "channel_not_allowlisted"


# -- deduplication & rate-limiting --------------------------------------------


def test_dedup_by_message_id_and_ttl_expiry(tmp_path):
    now = [1000.0]
    data = _cfg_dict(rate_limit={"max_per_minute": 30, "dedup_ttl_s": 60.0, "dedup_max_entries": 16})
    m = OpenAWMirror(
        config_path=_write_cfg(tmp_path, data),
        key_file=_write_key(tmp_path),
        clock=lambda: now[0],
    )
    ev = {
        "id": "dup-1",
        "guild_id": "g-tenant",
        "channel_id": "ch-kb",
        "author": {"id": "u1", "name": "alice"},
        "content": "first delivery",
    }
    assert m.evaluate("message", ev).allowed is True
    assert m.evaluate("message", ev).reason == "duplicate_message"

    # Distinct message passes
    ev2 = {**ev, "id": "dup-2"}
    assert m.evaluate("message", ev2).allowed is True

    # After TTL expires, messageId is evicted and permitted again
    now[0] += 61.0
    assert m.evaluate("message", ev).allowed is True


def test_rate_limiting_per_guild(tmp_path):
    now = [500.0]
    data = _cfg_dict(rate_limit={"max_per_minute": 2, "dedup_ttl_s": 3600.0, "dedup_max_entries": 64})
    m = OpenAWMirror(
        config_path=_write_cfg(tmp_path, data),
        key_file=_write_key(tmp_path),
        clock=lambda: now[0],
    )
    base = {"guild_id": "g-tenant", "channel_id": "ch-kb", "author": "alice", "content": "hi"}
    assert m.evaluate("message", {**base, "id": "r1"}).allowed is True
    assert m.evaluate("message", {**base, "id": "r2"}).allowed is True
    assert m.evaluate("message", {**base, "id": "r3"}).reason == "rate_limited"

    # After 60s window slides, next message is admitted
    now[0] += 60.5
    assert m.evaluate("message", {**base, "id": "r3"}).allowed is True


# -- non-blocking background & async HTTP + secrets hygiene -------------------


def test_feed_message_is_non_blocking_and_delivers_in_background(tmp_path):
    cfg_path = _write_cfg(tmp_path, _cfg_dict())
    key_path = _write_key(tmp_path, "super-secret-platform-key")
    delivered = []

    def slow_post(url, payload, key, timeout):
        time.sleep(0.08)
        delivered.append(payload)
        return 202, '{"ok":true}'

    m = OpenAWMirror(config_path=cfg_path, key_file=key_path, post_fn=slow_post)
    t0 = time.monotonic()
    ok = m.feed_message({
        "id": "nb-1",
        "guild_id": "g-tenant",
        "channel_id": "ch-kb",
        "author": "bob",
        "content": "non-blocking knowledge note",
    })
    elapsed = time.monotonic() - t0
    assert ok is True
    assert elapsed < 0.05  # returned immediately without waiting on 0.08s HTTP
    assert m.flush(timeout=3.0) is True
    assert len(delivered) == 1 and delivered[0]["messageId"] == "nb-1"

    st = m.stats()
    assert st["platform_key_configured"] is True
    assert st["counts"]["delivered"] == 1
    assert "super-secret-platform-key" not in json.dumps(st)
    assert "non-blocking knowledge note" not in json.dumps(st)


def test_amirror_event_does_not_block_asyncio_event_loop(tmp_path):
    cfg_path = _write_cfg(tmp_path, _cfg_dict())
    key_path = _write_key(tmp_path)

    def slow_post(url, payload, key, timeout):
        time.sleep(0.08)
        return 202, '{"ok":true}'

    m = OpenAWMirror(config_path=cfg_path, key_file=key_path, post_fn=slow_post)

    async def run():
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(4):
                await asyncio.sleep(0.015)
                ticks += 1

        ev = {
            "id": "async-1",
            "guild_id": "g-tenant",
            "channel_id": "ch-kb",
            "author": "lyra",
            "content": "async check",
        }
        res, _ = await asyncio.gather(m.amirror_event("message", ev), ticker())
        return res, ticks

    res, ticks = asyncio.run(run())
    assert res["ok"] is True and res["mirrored"] is True
    assert ticks >= 2


def test_missing_platform_key_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("AWDISCORD_OPENAW_PLATFORM_KEY", raising=False)
    monkeypatch.delenv("AWDISCORD_OPENAW_PLATFORM_KEY_FILE", raising=False)
    monkeypatch.delenv("AWDISCORD_STATE_DIR", raising=False)
    monkeypatch.setattr(openaw_mirror, "DEFAULT_KEY_PATHS", ())
    called = []

    m = OpenAWMirror(
        config_path=_write_cfg(tmp_path, _cfg_dict()),
        key_file=tmp_path / "missing-key",
        post_fn=lambda *a: (called.append(a) or (202, "{}")),
    )
    res = m.dispatch_sync("message", {
        "id": "nokey-1",
        "guild_id": "g-tenant",
        "channel_id": "ch-kb",
        "author": "alice",
        "content": "should not send without key",
    })
    assert res["ok"] is False
    assert res["reason"] == "missing_platform_key"
    assert called == []


# -- gateway & inbox integration ----------------------------------------------


def test_gateway_dispatch_message_invokes_openaw_mirror_hook(monkeypatch):
    from awdiscord import mirror
    from awdiscord.gateway import Bot

    monkeypatch.setattr(mirror, "feed_guild", lambda kind, obj, gid: False)
    seen = []
    monkeypatch.setattr(openaw_mirror, "feed_message", lambda msg: seen.append(str(msg.id)) or True)

    class NoHooks:
        def has_message_hooks(self, guild):
            return False

        def has_mention_hooks(self, guild):
            return False

    class NoWatch:
        def is_candidate(self, channel):
            return False

    bot = Bot.__new__(Bot)
    bot.host, bot.watch, bot.brains, bot.served = NoHooks(), NoWatch(), None, None
    bot.forwarder, bot.triage, bot.state, bot.solver, bot.peers = None, None, {}, None, None

    msg = SimpleNamespace(
        id="gw-1",
        guild=SimpleNamespace(id="g-tenant", name="Tenant"),
        channel=SimpleNamespace(id="ch-kb", parent_id=None),
        author=SimpleNamespace(id="u1", bot=False, roles=[], display_name="alice"),
        content="hello openaw",
        mentions=[],
        attachments=[],
        reference=None,
    )
    me = SimpleNamespace(id="bot-self")
    asyncio.run(bot.dispatch_message(msg, me))
    assert seen == ["gw-1"]

    # Bot's own message is never forwarded
    own = SimpleNamespace(**{**msg.__dict__, "id": "gw-2", "author": SimpleNamespace(id="bot-self", bot=True)})
    asyncio.run(bot.dispatch_message(own, me))
    assert seen == ["gw-1"]


def test_inbox_openaw_mirror_endpoints_require_auth_and_dispatch(tmp_path, monkeypatch):
    from awdiscord.agent import EchoAgent
    from awdiscord.gateway import Bot

    cfg_path = _write_cfg(tmp_path, _cfg_dict())
    key_path = _write_key(tmp_path, "inbox-secret-key")
    posted = []
    m = OpenAWMirror(
        config_path=cfg_path,
        key_file=key_path,
        post_fn=lambda url, payload, key, timeout: (
            posted.append(payload) or (202, json.dumps({"ok": True, "id": payload["messageId"]}))
        ),
    )
    monkeypatch.setattr(openaw_mirror, "_default_instance", m)

    bot = Bot(".".join(["a" * 24, "b" * 6, "c" * 27]),
              EchoAgent(), inbox_port=0, inbox_token="test-inbox-tok", inbox_host="127.0.0.1")
    bot._start_inbox()
    base = f"http://127.0.0.1:{bot.inbox_port}"
    try:
        # Unauthenticated status -> 401
        try:
            urllib.request.urlopen(f"{base}/openaw-mirror/status", timeout=3)
            raise AssertionError("expected 401")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        # Authenticated status -> 200 without leaking key
        req = urllib.request.Request(
            f"{base}/openaw-mirror/status",
            headers={"Authorization": "Bearer test-inbox-tok"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            status_body = json.loads(resp.read().decode("utf-8"))
        assert status_body["enabled"] is True
        assert status_body["platform_key_configured"] is True
        assert "inbox-secret-key" not in json.dumps(status_body)

        # Authenticated dispatch -> runs real opt-in filter + POST
        payload = json.dumps({
            "kind": "message",
            "event": {
                "id": "inbox-m1",
                "guild_id": "g-tenant",
                "channel_id": "ch-kb",
                "author": {"id": "u1", "display_name": "Alice", "bot": False},
                "content": "Live inbox mirror check",
            },
        }).encode("utf-8")
        req2 = urllib.request.Request(
            f"{base}/openaw-mirror/dispatch",
            data=payload,
            method="POST",
            headers={
                "Authorization": "Bearer test-inbox-tok",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req2, timeout=3) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        assert out["ok"] is True and out["mirrored"] is True and out["status_code"] == 202
        assert len(posted) == 1 and posted[0]["slug"] == "e2e-u-618618"
    finally:
        bot.inbox_server.shutdown()
        bot.inbox_server.server_close()
