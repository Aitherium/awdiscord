"""A long answer in a public channel posts a short summary; the full text goes by DM.

Reproduces OccupySaaS #general, 2026-11-08: the bot posted two messages of memory
research into a public channel and a member asked for long content to go to DM.
"""
from __future__ import annotations

from awdiscord import gateway
from awdiscord.dispatch import (
    PUBLIC_REPLY_CHARS,
    SUMMARY_PROMPT_PREFIX,
    Dispatcher,
    first_sentences,
    is_long,
    is_meta_summary,
    strip_thinking,
    summarize,
    wants_full,
)
from awdiscord.rest import Rest, RestError

TOKEN = "a" * 24 + "." + "G" * 6 + "." + "x" * 38  # fake, bot-token shaped

LONG = ("Memory is stored in three tiers. The hot tier lives in process. "
        "The warm tier is a vector index. " + "Detail sentence about recall. " * 80)
SHORT = "Memory is stored in three tiers."


class _Agent:
    """Answers the question with ``answer``; a summary request gets ``summary``."""
    name = "bonsai"
    personas: dict = {}

    def __init__(self, answer, summary=None):
        self.answer, self.summary, self.prompts = answer, summary, []

    def ask(self, prompt, **kw):
        self.prompts.append(prompt)
        if prompt.startswith(SUMMARY_PROMPT_PREFIX):
            if isinstance(self.summary, Exception):
                raise self.summary
            return self.summary if self.summary is not None else self.answer
        return self.answer


class _Rest:
    def __init__(self, dm_closed=False):
        self.dm_closed = dm_closed
        self.calls: list = []

    def request(self, method, path, body=None, auth=True):
        self.calls.append((method, path, body))
        if path.endswith("/threads"):
            return {"id": "t1"}
        return {}

    def dm_channel(self, user_id):
        if self.dm_closed:
            raise RestError(403, "Cannot send messages to this user")
        return {"id": "dm-" + user_id}

    def create_message(self, channel, payload):
        self.calls.append(("POST", channel, payload))
        return {"id": "posted", "channel_id": channel}

    def posts(self, channel):
        return [c[2]["content"] for c in self.calls if c[0] == "POST" and c[1] == channel]


def _bot(agent, rest):
    bot = gateway.Bot(TOKEN, agent, app_id="app")
    bot.rest = rest
    return bot


def _mention(text, guild="g1"):
    return {"user": "u1", "guild_id": guild, "channel_id": "c1", "id": "m1",
            "content": text, "bot_id": "1"}


# -- dispatcher policy ------------------------------------------------------------

def test_short_public_stays_inline():
    out = Dispatcher(_Agent(SHORT)).chat("u1", "g1", "where is memory?")
    assert out["content"] == SHORT and "long_form" not in out


def test_long_public_is_summarised_with_the_full_text_attached():
    agent = _Agent(LONG, summary="Memory has a hot, warm and cold tier.")
    out = Dispatcher(agent).chat("u1", "g1", "where is memory?")
    assert out["content"] == "Memory has a hot, warm and cold tier."
    assert out["long_form"]["how"] == "agent" and out["long_form"]["user"] == "u1"
    assert "".join(out["long_form"]["parts"]).count("Detail sentence") == 80
    assert len(agent.prompts) == 2                 # the answer, then the same agent summarises


def test_summary_falls_back_to_first_sentences_when_the_agent_fails():
    out = Dispatcher(_Agent(LONG, summary=RuntimeError("down"))).chat("u1", "g1", "q")
    assert out["long_form"]["how"] == "first_sentences"
    assert out["content"] == ("Memory is stored in three tiers. The hot tier lives in "
                              "process. The warm tier is a vector index.")


def test_dm_conversation_stays_full():
    out = Dispatcher(_Agent(LONG)).chat("u1", None, "where is memory?")
    assert "long_form" not in out and out["content"].startswith("Memory is stored")
    assert len(out["content"]) > 700


def test_explicit_full_stays_full():
    for ask in ("give me the full answer", "details please", "in more DETAIL"):
        out = Dispatcher(_Agent(LONG)).chat("u1", "g1", ask)
        assert "long_form" not in out, ask
        assert len(out["content"]) > 700


def test_limit_is_configurable_and_zero_turns_it_off(monkeypatch):
    medium = "A sentence. " * 30                    # 360 chars
    assert "long_form" not in Dispatcher(_Agent(medium)).chat("u1", "g1", "q")
    assert "long_form" in Dispatcher(_Agent(medium), public_reply_chars=200).chat("u1", "g1", "q")
    monkeypatch.setenv("AWDISCORD_PUBLIC_REPLY_CHARS", "200")
    assert "long_form" in Dispatcher(_Agent(medium)).chat("u1", "g1", "q")
    assert "long_form" not in Dispatcher(_Agent(LONG), public_reply_chars=0).chat("u1", "g1", "q")


def test_helpers():
    assert wants_full("FULL please") and not wants_full("fully agree")
    assert is_long("x" * 701, 700) and not is_long("x" * 700, 700)
    assert first_sentences("x" * 900, 700).endswith("…")
    assert first_sentences("```\ncode\n```\nPlain words. More.", 700) == "Plain words. More."


# -- gateway delivery -------------------------------------------------------------

def test_long_public_posts_summary_in_channel_and_dms_the_full_answer():
    rest = _Rest()
    _bot(_Agent(LONG, summary="Memory has three tiers."), rest).handle_message(
        _mention("<@1> where is memory?"))
    channel = rest.posts("c1")
    assert len(channel) == 1 and channel[0].startswith("Memory has three tiers.")
    assert "sent to you by DM" in channel[0]
    dms = rest.posts("dm-u1")
    # 2026-11-22: a raw <#c1> in a DM rendered as a server+channel mash
    # ("... in Occupy SaaSbot:"). The head is a jump link to the exact ask.
    assert "https://discord.com/channels/g1/c1/m1" in dms[0]
    assert "<#c1>" not in dms[0]
    assert "".join(dms[1:]).count("Detail sentence") == 80
    assert not [c for c in rest.calls if str(c[1]).endswith("/threads")]


def test_dm_closed_falls_back_to_a_thread_on_the_summary():
    rest = _Rest(dm_closed=True)
    _bot(_Agent(LONG, summary="Memory has three tiers."), rest).handle_message(
        _mention("<@1> where is memory?"))
    channel = rest.posts("c1")
    assert len(channel) == 1 and "thread" in channel[0]
    assert ("POST", "/channels/c1/messages/posted/threads",
            {"name": "Full answer", "auto_archive_duration": 1440}) in rest.calls
    assert "".join(rest.posts("t1")).count("Detail sentence") == 80


def test_thread_refused_posts_the_full_answer_inline():
    rest = _Rest(dm_closed=True)

    def no_threads(method, path, body=None, auth=True):
        rest.calls.append((method, path, body))
        if path.endswith("/threads"):
            raise RestError(400, "cannot thread here")
        return {}
    rest.request = no_threads
    _bot(_Agent(LONG, summary="Memory has three tiers."), rest).handle_message(
        _mention("<@1> where is memory?"))
    assert "".join(rest.posts("c1")[1:]).count("Detail sentence") == 80


def test_dm_conversation_is_delivered_in_full_with_no_dm_hop():
    rest = _Rest()
    _bot(_Agent(LONG), rest).handle_message(_mention("where is memory?", guild=None))
    assert "".join(rest.posts("c1")).count("Detail sentence") == 80
    assert rest.posts("dm-u1") == []


# -- thinking-leak stripping & threshold regressions ------------------------------

def test_normal_single_message_reply_stays_inline():
    assert PUBLIC_REPLY_CHARS >= 1200
    clarifying = (
        "Got it — I'll draft the short update for zeroauthy v1.0.0-rc.3.2 and the "
        "public signxline note. One quick check before I post: do you want me to "
        "post it to #announcements directly, or drop the draft here for you to "
        "eyeball first?"
    )
    out = Dispatcher(_Agent(clarifying)).chat("u1", "g1", "sure")
    assert out["content"] == clarifying
    assert "long_form" not in out

    medium_helpful = "Here's a quick breakdown of how the two options work. " * 20  # ~1060 chars
    out_med = Dispatcher(_Agent(medium_helpful)).chat("u1", "g1", "compare those two")
    assert "long_form" not in out_med
    assert out_med["content"] == medium_helpful.strip()


def test_leaked_think_tags_and_orphan_close_never_trigger_dm_overflow():
    reply = (
        "Got it — I'll draft the update. Want me to post to #announcements "
        "directly or drop a draft here first?"
    )
    tagged = f"<think>{'internal reasoning step. ' * 140}</think>\n{reply}"
    orphan = f"{'internal reasoning step. ' * 140}</think>\n{reply}"

    for raw in (tagged, orphan):
        assert strip_thinking(raw) == reply
        assert not is_long(raw, PUBLIC_REPLY_CHARS)
        out = Dispatcher(_Agent(raw)).chat("u1", "g1", "sure")
        assert out["content"] == reply
        assert "long_form" not in out
        assert "<think>" not in out["content"] and "</think>" not in out["content"]


def test_untagged_cot_splice_regression_stays_inline_and_first_person():
    real_reply = (
        "Got it — I'll draft the short update for zeroauthy v1.0.0-rc.3.2 and the "
        "public signxline note. One quick check before I post: do you want me to "
        "post it to #announcements directly, or drop the draft here for you to "
        "eyeball first?"
    )
    leaked = (
        'The message you\'re answering is: "sure"\n\n'
        "This is a very short, ambiguous message. Let me think about what's being "
        "asked here. " + ("Checking the conversation context carefully. " * 70)
        + "Given the strong ambiguity, and" + real_reply
    )
    assert len(leaked) > 3000
    assert strip_thinking(leaked) == real_reply
    assert not is_long(leaked, PUBLIC_REPLY_CHARS)

    rest = _Rest()
    agent = _Agent(
        leaked,
        summary=(
            'The message "sure" was too ambiguous to act on, so the response '
            "asked one clarifying question."
        ),
    )
    _bot(agent, rest).handle_message(_mention("<@1> sure"))
    channel = rest.posts("c1")
    assert len(channel) == 1
    assert channel[0] == real_reply
    assert "Full answer sent to you by DM" not in channel[0]
    assert rest.posts("dm-u1") == []
    assert len(agent.prompts) == 1          # summarizer never even called


def test_strip_thinking_handles_explicit_label_and_preserves_normal_text():
    labeled = (
        "Thinking Process:\n\n"
        "The user replied \"sure\" which is ambiguous. Let me think.\n\n"
        "Final response:\nWant me to post directly or share a draft first?"
    )
    assert strip_thinking(labeled) == "Want me to post directly or share a draft first?"

    normal_emdash = "Got it—I'll draft that now and share it right here."
    assert strip_thinking(normal_emdash) == normal_emdash
    assert strip_thinking("The answer is 42.") == "The answer is 42."


# -- first-person summary & third-person meta-reportese guard ---------------------

def test_summary_prompt_enforces_first_person_and_rejects_meta_summaries():
    assert "first person" in SUMMARY_PROMPT_PREFIX.lower()
    assert "third-person" in SUMMARY_PROMPT_PREFIX.lower()

    meta_bad_samples = (
        'The message "sure" was too ambiguous to act on, so the response asked '
        "one clarifying question: whether to post the v1.0.0-rc.3.2 update "
        "directly or drop a draft for review first.",
        "The answer presents two Haskell list-reversal implementations and "
        "compares their time complexity.",
        "The answer reassures you that the current slow, quiet phase is normal "
        "for an early open-source project.",
        "The response clarifies that we can ship both changes today.",
        "This reply outlines three options for deploying the container.",
        "Aither explains that memory lives in three tiers.",
        "Here's a short summary: memory has three tiers.",
        "TL;DR: It works.",
        "TLDR: It works.",
        "Summary: Memory has three tiers.",
        "In summary: we can ship today.",
        "In summary, memory has three tiers.",
    )
    for bad in meta_bad_samples:
        assert is_meta_summary(bad), f"expected meta-summary rejection for: {bad}"
        out = Dispatcher(_Agent(LONG, summary=bad)).chat("u1", "g1", "where is memory?")
        assert out["long_form"]["how"] == "first_sentences"
        assert out["content"].startswith("Memory is stored in three tiers.")
        assert not is_meta_summary(out["content"])

    direct_good_samples = (
        "Memory has a hot, warm and cold tier.",
        "I can post the update directly or drop a draft here for you first.",
        "Here are two ways to reverse a list in Haskell — foldl is O(n).",
        "The answer is 42.",
        "The message queue is backed up right now, so I'm retrying.",
    )
    for good in direct_good_samples:
        assert not is_meta_summary(good), f"unexpected rejection for: {good}"


def test_long_answer_with_leaked_thinking_strips_cot_from_summary_and_dm():
    long_body = (
        "I've mapped out all three storage tiers for you. The hot tier lives in "
        "process. The warm tier is a vector index. "
        + "Additional architecture note. " * 70
    )
    raw = f"<think>secret scratchpad thought</think>\n{long_body}"
    summary, how = summarize(raw, _Agent(raw, summary="The answer explains three tiers."), "u1", 700)
    assert how == "first_sentences"
    assert summary.startswith("I've mapped out all three storage tiers")
    assert "secret scratchpad" not in summary

    out = Dispatcher(_Agent(raw, summary="The answer explains three tiers.")).chat(
        "u1", "g1", "explain storage")
    assert "secret scratchpad" not in out["content"]
    assert "secret scratchpad" not in "".join(out["long_form"]["parts"])


# -- DM failure never falsely claims "Full answer sent to you by DM." ------------

def test_dm_post_403_50007_never_claims_dm_sent():
    """Discord often returns 200 on dm_channel and 403/50007 on create_message."""
    rest = _Rest()
    real_create = rest.create_message

    def fail_dm_post(channel, payload):
        if str(channel).startswith("dm-"):
            raise RestError(403, '{"code": 50007, "message": "Cannot send messages to this user"}')
        return real_create(channel, payload)

    rest.create_message = fail_dm_post
    _bot(_Agent(LONG, summary="Memory has three tiers."), rest).handle_message(
        _mention("<@1> where is memory?"))
    channel = rest.posts("c1")
    assert len(channel) == 1
    assert "Full answer sent to you by DM" not in channel[0]
    assert "thread" in channel[0]
    assert "".join(rest.posts("t1")).count("Detail sentence") == 80


def test_dm_partial_failure_never_claims_dm_sent():
    rest = _Rest()
    real_create = rest.create_message
    dm_calls = 0

    def fail_second_dm(channel, payload):
        nonlocal dm_calls
        if str(channel).startswith("dm-"):
            dm_calls += 1
            if dm_calls >= 2:
                raise RestError(403, '{"code": 50007, "message": "Cannot send messages to this user"}')
        return real_create(channel, payload)

    rest.create_message = fail_second_dm
    _bot(_Agent(LONG, summary="Memory has three tiers."), rest).handle_message(
        _mention("<@1> where is memory?"))
    channel = rest.posts("c1")
    assert len(channel) == 1
    assert "Full answer sent to you by DM" not in channel[0]
    assert "thread" in channel[0]


def test_real_rest_dm_403_missing_id_or_network_error_never_claims_dm_sent():
    import io
    import urllib.error

    class _Resp:
        def __init__(self, status: int, body: bytes):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    # Case 1: dm_channel returns 200, DM message POST returns HTTP 403 / 50007
    def opener_403(req, timeout=20.0):
        if req.full_url.endswith("/users/@me/channels"):
            return _Resp(200, b'{"id": "dm-u1"}')
        if "/channels/dm-u1/messages" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b'{"code": 50007, "message": "Cannot send messages to this user"}'),
            )
        if req.full_url.endswith("/roles"):
            return _Resp(200, b"[]")
        if req.full_url.endswith("/threads"):
            return _Resp(200, b'{"id": "t1"}')
        return _Resp(200, b'{"id": "m-ok"}')

    posted_bodies: list[tuple[str, dict]] = []
    real_rest = Rest(TOKEN, opener=opener_403)
    orig_create = real_rest.create_message

    def spy_create(ch, payload):
        res = orig_create(ch, payload)
        posted_bodies.append((ch, payload))
        return res

    real_rest.create_message = spy_create
    _bot(_Agent(LONG, summary="Memory has three tiers."), real_rest).handle_message(
        _mention("<@1> where is memory?"))
    c1_posts = [p["content"] for ch, p in posted_bodies if ch == "c1"]
    assert len(c1_posts) == 1
    assert "Full answer sent to you by DM" not in c1_posts[0]
    assert "thread" in c1_posts[0]

    # Case 2: DM POST returns 200 with missing id -> treated as failure, not sent
    def opener_no_id(req, timeout=20.0):
        if req.full_url.endswith("/users/@me/channels"):
            return _Resp(200, b'{"id": "dm-u1"}')
        if "/channels/dm-u1/messages" in req.full_url:
            return _Resp(200, b"{}")
        return _Resp(200, b'{"id": "m-ok"}')

    rest_no_id = Rest(TOKEN, opener=opener_no_id)
    bot_no_id = _bot(_Agent(LONG, summary="Memory has three tiers."), rest_no_id)
    assert bot_no_id._dm_long_form(
        _mention("<@1> where is memory?"), {"user": "u1", "parts": ["full text"]},
    ) is False

    # Case 3: Network URLError during DM POST -> treated as failure, not crash or sent
    def opener_neterr(req, timeout=20.0):
        if req.full_url.endswith("/users/@me/channels"):
            return _Resp(200, b'{"id": "dm-u1"}')
        raise urllib.error.URLError("connection reset")

    rest_net = Rest(TOKEN, opener=opener_neterr)
    bot_net = _bot(_Agent(LONG, summary="Memory has three tiers."), rest_net)
    assert bot_net._dm_long_form(
        _mention("<@1> where is memory?"), {"user": "u1", "parts": ["full text"]},
    ) is False
