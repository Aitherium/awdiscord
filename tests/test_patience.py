"""A busy model queue is waited out; the member never has to ask again.

Owner, 2026-11-11: "why not just let it wait until it can do it??" after /ask answered
"That is taking longer than the bot waits right now - the model queue is busy. Ask
again and I will pick it back up."
"""
from __future__ import annotations

import pathlib

from awdiscord.agent import AgentError, AgentTimeoutError, EchoAgent
from awdiscord.dispatch import COMMAND, DEFERRED, STILL_WORKING_TEXT, Dispatcher
from awdiscord.ratelimit import RateLimiter


class SlowThenAnswers(EchoAgent):
    """Times out (or gets "lane is full") ``fails`` times, then answers."""

    def __init__(self, fails=2, error=None):
        super().__init__()
        self.fails, self.calls = fails, 0
        self.error = error or AgentTimeoutError("the agent is taking longer than expected")

    def ask(self, prompt, *, persona=None, user="", context=""):
        self.calls += 1
        if self.calls <= self.fails:
            raise self.error
        return "the real answer"


def _disp(agent):
    d = Dispatcher(agent, RateLimiter(per_user=(100, 60.0), per_guild=(100, 60.0),
                                      global_=(100, 60.0)))
    d.retry_pause_s = 0.01
    return d


def _ask_interaction():
    return {"type": COMMAND, "guild_id": "g1", "channel_id": "c1",
            "member": {"user": {"id": "7"}},
            "data": {"name": "ask", "options": [{"name": "question", "value": "why?"}]}}


def test_slow_ask_is_deferred_publicly_then_answered_after_a_still_working_edit():
    # MUTATION: give up on the first AgentTimeoutError (the old _timeout_text path).
    agent = SlowThenAnswers(fails=2)
    d = _disp(agent)
    res = d.handle(_ask_interaction())
    assert res.response["type"] == DEFERRED
    assert not (res.response.get("data") or {}).get("flags")      # public, not ephemeral
    edits = []
    res.progress["fn"] = lambda: edits.append(STILL_WORKING_TEXT)
    out = res.deferred()
    assert out["content"] == "the real answer"
    assert agent.calls == 3 and edits == [STILL_WORKING_TEXT]     # one visible notice


def test_a_full_lane_refusal_is_waited_out_on_a_mention():
    # MUTATION: treat "lane is full; retry after 30s" as a final failure.
    agent = SlowThenAnswers(fails=1, error=AgentError(
        "Request expired after 120s in queue: lane llamacpp_local is full (3 of 3); "
        "retry after 30s"))
    out = _disp(agent).chat("7", "g1", "hello", channel="c1")
    assert out["content"] == "the real answer"


def test_a_real_failure_is_not_retried():
    agent = SlowThenAnswers(fails=5, error=AgentError("model refused: bad request"))
    out = _disp(agent).chat("7", "g1", "hello", channel="c1")
    assert agent.calls == 1 and "could not answer" in out["content"]


def test_no_member_facing_text_tells_anyone_to_ask_again():
    # MUTATION: bring back the retry wording anywhere in the brick.
    src = pathlib.Path(__file__).resolve().parents[1] / "awdiscord"
    for f in src.rglob("*.py"):
        text = f.read_text(encoding="utf-8").lower()
        assert "ask again and i will pick it back up" not in text, f
        assert "taking longer than the bot waits" not in text, f


def test_a_busy_wait_reports_the_lanes_real_position_and_eta():
    """A member waiting sees the queue's own numbers, not "ask again"."""
    agent = SlowThenAnswers(fails=2)
    agent.queue_status = lambda tools=False: {
        "model": "m", "ahead": 3, "position": 4, "oldest_s": 90.0,
        "inflight_s": 12.0, "eta_s": 135.0}
    seen: list[str] = []
    d = _disp(agent)
    out = d._patient_ask(lambda: agent.ask("hi"), progress=lambda: seen.append(
        d._queue_line(agent)))
    assert out == "the real answer"
    assert seen and "3 request(s) ahead" in seen[0] and "about 135 s" in seen[0]
    assert "ask again" not in seen[0].lower()


def test_the_weaker_model_hop_is_off_unless_opted_in(monkeypatch):
    """Owner rule 2026-11-20: never fall back to a weaker model on a busy lane."""
    from awdiscord.agent import OpenAICompatAgent

    monkeypatch.delenv("AWDISCORD_ALLOW_MODEL_FALLBACK", raising=False)
    monkeypatch.setenv("AWDISCORD_BUSY_MODEL", "small-4b")
    monkeypatch.setenv("AWDISCORD_BUSY_LANE_MODELS", "big-27b")
    agent = OpenAICompatAgent("https://lane/v1", model="big-27b", tool_model="big-27b")
    agent._lane_wait = lambda lane: 999.0
    assert agent._turn_model([]) == "big-27b"
    monkeypatch.setenv("AWDISCORD_ALLOW_MODEL_FALLBACK", "1")
    assert agent._turn_model([]) == "small-4b"


def test_http_400_context_overflow_shrinks_prompt_and_recovers():
    """HTTP 400 exceed_context_size_error must trim older context and retry, not dead-end."""
    from awdiscord.agent import OpenAICompatAgent, _http_error

    calls: list[int] = []

    class _FakeTransport:
        def post(self, path, headers, body, timeout):
            import json as _json
            payload = _json.loads(body.decode("utf-8"))
            size = sum(len(str(m.get("content") or "")) for m in payload["messages"])
            calls.append(size)
            if size > 18_000:
                err = ('{"error":{"code":400,"message":"request (21000 tokens) exceeds the '
                       'available context size (16384 tokens)","type":"exceed_context_size_error",'
                       '"n_prompt_tokens":21000,"n_ctx":16384}}')
                return 400, err.encode("utf-8")
            # The actual question at the end of the prompt must survive trimming.
            assert "ACTUAL_FINAL_QUESTION" in str(payload["messages"][-1]["content"])
            return 200, b'{"choices":[{"message":{"content":"recovered cleanly"},"finish_reason":"stop"}]}'

    agent = OpenAICompatAgent("https://lane/v1", model="aither-orchestrator",
                              transport=_FakeTransport())
    huge_history = "old chat line\n" * 2500 + "\nACTUAL_FINAL_QUESTION"
    answer = agent.ask(huge_history, user="u1")
    assert answer == "recovered cleanly"
    assert len(calls) >= 2 and calls[-1] < calls[0]
    # Unrelated 400 with small prompt still raises immediately.
    exc = _http_error("the agent", 400, body='{"error":"invalid_param"}')
    assert exc.status == 400 and "invalid_param" in exc.body


def test_slow_mention_posts_only_one_notice_and_edits_in_place():
    """Waiting on a busy queue edits ONE progress message instead of spamming 10 posts."""
    import types

    created: list[str] = []
    edited: list[tuple[str, str]] = []

    class _FakeRest:
        def create_message(self, ch, payload):
            created.append(payload["content"])
            return {"id": f"m{len(created)}"}

        def edit_message(self, ch, mid, payload):
            edited.append((mid, payload["content"]))
            return {"id": mid}

    agent = SlowThenAnswers(fails=3)
    d = _disp(agent)
    d.host = types.SimpleNamespace(
        rest=_FakeRest(),
        persona_for=lambda *a, **kw: "",
        org_for=lambda *a, **kw: None,
        plugins_for=lambda *a, **kw: [],
        turn_context_for=lambda *a, **kw: "",
        tools_for=lambda *a, **kw: [],
        prompt_context_for=lambda *a, **kw: "",
        context_for=lambda *a, **kw: "",
        persona_context_for=lambda *a, **kw: "",
    )
    out = d.chat("7", "g1", "hello", channel="c1")
    assert out["content"] == "the real answer"
    # on_slow creates ONE message; progress never double-posts immediately on retry 1.
    assert len(created) == 1
    assert created[0] == STILL_WORKING_TEXT
    # Subsequent progress updates edit the SAME message in place, never creating new posts.
    d._edit_or_say("c1", "m1", "Still working - 1 request ahead.")
    assert len(created) == 1 and edited == [("m1", "Still working - 1 request ahead.")]


def test_unreachable_and_502_during_backend_restart_are_waited_out():
    """A brief awzeal/MicroScheduler restart ('unreachable' / HTTP 502) must be retried
    under the patience budget instead of aborting with 'the agent is unreachable right now'."""
    for err in (
        AgentError("the agent is unreachable right now"),
        AgentError("the agent answered HTTP 502"),
        AgentError("the agent answered HTTP 504"),
    ):
        agent = SlowThenAnswers(fails=2, error=err)
        out = _disp(agent).chat("7", "g1", "hello", channel="c1")
        assert out["content"] == "the real answer"
        assert agent.calls == 3


def test_interactive_priority_headers_reasoning_budget_and_lean_tools(monkeypatch):
    """Local/fleet agent sends awzeal Rank 0/1 interactive headers, top-level priority,
    reasoning_budget cap, and trims 69-tool bloat when AWDISCORD_LEAN_TOOLS=1."""
    import types

    from awdiscord.agent import OpenAICompatAgent, select_turn_tools

    monkeypatch.setenv("AWDISCORD_REASONING_BUDGET", "128")
    monkeypatch.setenv("AWDISCORD_LEAN_TOOLS", "1")
    agent = OpenAICompatAgent("https://aitheros-microscheduler:8150/v1",
                              model="bonsai2.5-27b", priority="critical")
    hdrs = agent._headers()
    assert hdrs["X-Priority"] == "critical"
    assert hdrs["X-Caller-Priority"] == "0"
    assert hdrs["X-Caller-Source"].startswith("chat:")
    payload: dict = {}
    agent._apply_engine_hints(payload, stream=False)
    assert payload["priority"] == "critical"
    assert payload["metadata"]["priority"] == "critical"
    assert payload["reasoning_budget"] == 128

    monkeypatch.setenv("AWDISCORD_REASONING_BUDGET", "0")
    payload0: dict = {}
    agent._apply_engine_hints(payload0, stream=True)
    assert payload0["reasoning_budget"] == 0
    assert payload0["chat_template_kwargs"] == {"enable_thinking": False}

    # Lean tool selection keeps core lookup tools + prompt-matched tools, drops unrelated clutter.
    def mk(n, d=""):
        return types.SimpleNamespace(name=n, description=d, schema=lambda: {"name": n})

    catalogue = [mk("web_search"), mk("ask_fleet")] + [
        mk(f"unrelated_tool_{i}", "does something unrelated") for i in range(20)
    ] + [mk("dj_play_track", "play music on the dj booth")]
    casual = [t.name for t in select_turn_tools(catalogue, "hello there")]
    assert "web_search" in casual and "ask_fleet" in casual
    assert "dj_play_track" not in casual and len(casual) == 2
    music = [t.name for t in select_turn_tools(catalogue, "play a track on the dj booth")]
    assert "dj_play_track" in music and len(music) == 3


def test_thread_chat_never_gives_up_when_thread_patience_is_unlimited(monkeypatch):
    """Channel/thread turns default to unlimited patience (0): keep retrying until done."""
    monkeypatch.setenv("AWDISCORD_PATIENCE_S", "0.02")
    monkeypatch.delenv("AWDISCORD_THREAD_PATIENCE_S", raising=False)
    agent = SlowThenAnswers(fails=8, error=AgentError("the agent is unreachable right now"))
    d = _disp(agent)
    out = d.chat("7", "g1", "brief us on PELE", channel="thread_1")
    assert out["content"] == "the real answer"
    assert agent.calls == 9


def test_slow_notice_stays_in_thread_and_edits_shared_ack_in_place():
    """When a slow turn opens a work thread mid-flight, progress stays inside the thread
    (never leaking back into the parent channel) and edits the single ack in place."""
    import threading
    import types

    created: list[tuple[str, str]] = []
    edited: list[tuple[str, str, str]] = []

    class _FakeRest:
        def create_message(self, ch, payload):
            created.append((ch, payload["content"]))
            return {"id": f"m{len(created)}"}

        def edit_message(self, ch, mid, payload):
            edited.append((ch, mid, payload["content"]))
            return {"id": mid}

    agent = SlowThenAnswers(fails=2)
    d = _disp(agent)
    d.host = types.SimpleNamespace(
        rest=_FakeRest(),
        persona_for=lambda *a, **kw: "",
        org_for=lambda *a, **kw: None,
        plugins_for=lambda *a, **kw: [],
        turn_context_for=lambda *a, **kw: "",
        tools_for=lambda *a, **kw: [],
        prompt_context_for=lambda *a, **kw: "",
        context_for=lambda *a, **kw: "",
        persona_context_for=lambda *a, **kw: "",
    )
    ack = {"lock": threading.Lock(), "id": "ack_in_thread"}
    out = d.chat(
        "7", "g1", "I don't hate it", channel="parent_ai_funny",
        resolve_channel=lambda: "thread_999",
        shared_ack=ack,
    )
    assert out["content"] == "the real answer"
    assert created == []
    assert edited and all(ch == "thread_999" and mid == "ack_in_thread" for ch, mid, _ in edited)


def test_own_thread_engages_owning_specialist_without_hijacking_aither():
    """Specialist bots engage unmentioned follow-ups in threads they own, and do not
    trigger on 'hey aither' meant for the main bot."""
    import types

    from awdiscord.gateway import _is_own_thread, should_engage_unmentioned

    atlas = types.SimpleNamespace(id=1566440848521035867, name="Atlas")
    own_thread = types.SimpleNamespace(id=999, type=11, owner_id=1566440848521035867)
    other_thread = types.SimpleNamespace(id=998, type=11, owner_id=1470273764708057120)
    assert _is_own_thread(own_thread, atlas) is True
    assert _is_own_thread(other_thread, atlas) is False

    msg_in_atlas_thread = types.SimpleNamespace(
        content="Give us a brief of where we're at with the Kaggle harness",
        mentions=[],
    )
    assert should_engage_unmentioned(msg_in_atlas_thread, atlas, in_bot_channel=True) is True

    msg_for_aither = types.SimpleNamespace(
        content="hey aither check the build status",
        mentions=[],
    )
    assert should_engage_unmentioned(msg_for_aither, atlas, in_bot_channel=False) is False

