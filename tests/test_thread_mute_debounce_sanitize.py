"""Regression tests for thread drop/mute, burst coalescing, unmentioned engage, and output sanitization."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from awdiscord.agent import _has_repetition_loop, clean_answer
from awdiscord.gateway import (
    Bot,
    is_drop_thread_request,
    should_engage_unmentioned,
)


def _msg(content: str, *, author_id: str = "318192892193800203", mentions=None):
    return SimpleNamespace(
        content=content,
        author=SimpleNamespace(id=author_id, bot=False, name="kyle"),
        mentions=mentions or [],
    )


def _bot(bot_id: str = "1470273764708057120", name: str = "Aither"):
    return SimpleNamespace(id=bot_id, name=name)


def test_should_engage_unmentioned_disabled_outside_bot_channels(monkeypatch):
    monkeypatch.delenv("AWDISCORD_UNMENTIONED_NON_BOT", raising=False)
    bot = _bot()
    # In #general / normal channels, never auto-reply without an explicit @mention.
    assert not should_engage_unmentioned(
        _msg("Any concerns about how many channels this discord has and the amount of slop this Aither bot fills them with?"),
        bot,
        in_bot_channel=False,
    )
    assert not should_engage_unmentioned(
        _msg('I took the screenshots because you asked for data. My initial comment was literally "Any concerns about how many channels this discord has and the amount of slop this Aither bot fills them with?". 36 channels is a lot.'),
        bot,
        in_bot_channel=False,
    )
    assert not should_engage_unmentioned(
        _msg("Hey Aither, what is awgit?"),
        bot,
        in_bot_channel=False,
    )
    # Inside a dedicated #bot channel or active unmuted work thread -> still engages.
    assert should_engage_unmentioned(
        _msg("Hey Aither, what is awgit?"),
        bot,
        in_bot_channel=True,
    )


def test_is_drop_thread_request():
    assert is_drop_thread_request("@Aither you can drop this thread", mentioned=True, in_thread=True)
    assert is_drop_thread_request("drop this thread", mentioned=False, in_thread=True)
    assert is_drop_thread_request("please stop replying", mentioned=False, in_thread=True)
    assert not is_drop_thread_request("drop this thread", mentioned=False, in_thread=False)
    assert not is_drop_thread_request("can you check the logs for me?", mentioned=True, in_thread=True)


def test_clean_answer_strips_context_fence_and_pillar_loop():
    leaked_fence = "We are glad to help. If you want anything else, just ask.\n\n[End of context 023a204c782c]"
    assert clean_answer(leaked_fence) == "We are glad to help. If you want anything else, just ask."

    leaked_pillars = (
        "We save money by treating every dollar as a line item with a return.\n\n"
        "[INTENT] Save money by tracking spend\n"
        "[CONTEXT] measured: foo | assumed: bar\n"
        "[PLAN+PREDICT] 1) do x\n"
        "[ORCHESTRATE] use aws\n"
        "[CREATE] Document the savings and any remaining risks or next steps.\n"
        "[CREATE] Document the savings and any remaining risks or next steps.\n"
        "[CREATE] Document the savings and any remaining risks or next steps.\n"
    )
    assert clean_answer(leaked_pillars) == "We save money by treating every dollar as a line item with a return."
    assert _has_repetition_loop(leaked_pillars)


def test_clean_answer_breaks_generic_repetition_loop():
    loop = "\n".join([
        "First useful line of the answer.",
        "Repeated filler sentence that should not loop forever.",
        "Repeated filler sentence that should not loop forever.",
        "Repeated filler sentence that should not loop forever.",
        "Repeated filler sentence that should not loop forever.",
    ])
    cleaned = clean_answer(loop)
    assert cleaned.count("Repeated filler sentence") == 2


def _make_thread_msg(msg_id: str, content: str, *, author_name: str = "kyle",
                     author_id: str = "318192892193800203", channel_id: str = "99001"):
    bot_user = _bot()
    guild = SimpleNamespace(
        id="111",
        default_role=SimpleNamespace(id="111"),
        roles=[],
    )
    channel = SimpleNamespace(
        id=channel_id,
        name="work-thread",
        parent_id="88001",
        starter_message=object(),
        guild=guild,
        permissions_for=lambda _role: SimpleNamespace(view_channel=True),
    )
    author = SimpleNamespace(
        id=author_id,
        bot=False,
        name=author_name,
        display_name=author_name,
        roles=[],
    )
    return SimpleNamespace(
        id=msg_id,
        content=content,
        author=author,
        channel=channel,
        guild=guild,
        mentions=[bot_user],
        role_mentions=[],
        reference=None,
        attachments=[],
        message_snapshots=[],
    )


def _make_test_bot(on_handle):
    bot = Bot.__new__(Bot)
    bot._debounce_s = 0.04
    bot._channels = set()
    bot.host = None
    bot.forwarder = None
    bot.solver = None
    bot.watch = SimpleNamespace(is_candidate=lambda _cid: False)
    bot.agent_channel_ids = set()
    bot.observe = None
    bot.config = SimpleNamespace(bot_channel_ids=set())
    bot.handle_message = on_handle
    return bot


def test_burst_coalesce_combines_rapid_messages_in_thread():
    received: list[dict] = []
    bot = _make_test_bot(lambda payload: received.append(payload))
    client_user = _bot()

    async def _run():
        m1 = _make_thread_msg("1", "<@1470273764708057120> check the latency")
        m2 = _make_thread_msg("2", "<@1470273764708057120> also check VRAM usage")
        m3 = _make_thread_msg("3", "<@1470273764708057120> and skip spark for now")
        t1 = asyncio.create_task(bot.dispatch_message(m1, client_user, True))
        await asyncio.sleep(0.01)
        t2 = asyncio.create_task(bot.dispatch_message(m2, client_user, True))
        await asyncio.sleep(0.01)
        t3 = asyncio.create_task(bot.dispatch_message(m3, client_user, True))
        await asyncio.gather(t1, t2, t3)

    asyncio.run(_run())
    assert len(received) == 1
    body = received[0]["content"]
    assert body.startswith("Address all of these follow-up messages together:\n")
    assert "check the latency" in body
    assert "also check VRAM usage" in body
    assert "and skip spark for now" in body


def test_mid_conversation_steering_while_turn_running_drains_all_followups():
    import threading

    turn1_started = threading.Event()
    release_turn1 = threading.Event()
    received: list[dict] = []

    def _handle(payload: dict) -> None:
        received.append(payload)
        if len(received) == 1:
            turn1_started.set()
            release_turn1.wait(timeout=2.0)

    bot = _make_test_bot(_handle)
    client_user = _bot()

    async def _run():
        m1 = _make_thread_msg("10", "<@1470273764708057120> start the audit")
        t1 = asyncio.create_task(bot.dispatch_message(m1, client_user, True))
        # Wait until turn 1 holds the per-channel lock
        for _ in range(50):
            if turn1_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert turn1_started.is_set()

        # Two steering follow-ups arrive while turn 1 is still running
        m2 = _make_thread_msg("11", "<@1470273764708057120> focus on awdiscord only")
        m3 = _make_thread_msg("12", "<@1470273764708057120> include unit test count", author_name="alex")
        t2 = asyncio.create_task(bot.dispatch_message(m2, client_user, True))
        await asyncio.sleep(0.06)  # m2 passes debounce and blocks on channel lock
        t3 = asyncio.create_task(bot.dispatch_message(m3, client_user, True))
        await asyncio.sleep(0.06)  # m3 passes debounce and also blocks on channel lock
        release_turn1.set()
        await asyncio.gather(t1, t2, t3)

    asyncio.run(_run())
    assert len(received) == 2
    assert "start the audit" in received[0]["content"]
    assert not received[0]["content"].startswith("Address all of these follow-up messages together:")
    second = received[1]["content"]
    assert second.startswith("Address all of these follow-up messages together:\n")
    assert "- kyle: focus on awdiscord only" in second or "focus on awdiscord only" in second
    assert "- alex: include unit test count" in second or "include unit test count" in second
