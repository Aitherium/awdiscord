"""Unit tests for ``awdiscord.harness_bridge`` (Aither / Hermes thin-orchestrator bridge)."""
from __future__ import annotations

import pytest

from awdiscord.harness_bridge import (
    HarnessAwareAgent,
    HarnessBridge,
    HarnessBridgeConfig,
    HarnessBridgeError,
    build_turn_prompt,
    classify_turn,
    extract_last_reply,
)


# -- Fake helpers ------------------------------------------------------------


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeFallbackAgent:
    name = "direct-aitherzeal-35b"
    model = "aitherzeal-35b"
    sees_images = True
    runs_bot_tools = True

    def __init__(self, reply: str = "direct-reply") -> None:
        self.reply = reply
        self.calls: list[dict] = []

    def health(self) -> str:
        return "ok:aitherzeal-35b"

    def ask(
        self,
        prompt: str,
        *,
        persona: str | None = None,
        user: str = "",
        context: str = "",
        tools: list | None = None,
        history: list | None = None,
        images: list[str] | None = None,
        max_tokens: int | None = None,
    ) -> str:
        self.calls.append({
            "prompt": prompt,
            "persona": persona,
            "user": user,
            "context": context,
            "tools": tools,
            "history": history,
            "images": images,
            "max_tokens": max_tokens,
        })
        return self.reply


class _FakeHarnessServer:
    """In-memory stub of the ``awsh`` (:8362) harness daemon HTTP API."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        harnesses: list[str] | None = None,
        reply_text: str = "Hermes orchestrated answer.",
        fail_submit: bool = False,
        gone_once: bool = False,
        session_state: str = "idle",
    ) -> None:
        self.healthy = healthy
        self.harnesses = (
            ["antigravity", "aither", "awdk", "group", "hermes", "hermes-ultra"]
            if harnesses is None
            else harnesses
        )
        self.reply_text = reply_text
        self.fail_submit = fail_submit
        self.gone_once = gone_once
        self.session_state = session_state
        self.requests: list[tuple[str, str, dict | None]] = []
        self._seq = 0
        self._gone_triggered = False

    def __call__(self, method: str, url: str, body=None, timeout=None):
        self.requests.append((method, url, body))
        if url.endswith("/health"):
            if not self.healthy:
                raise HarnessBridgeError("connection refused")
            return 200, {
                "ok": True,
                "service": "aithershell-harness",
                "sessions": 3,
                "harnesses_installed": self.harnesses,
            }
        if method == "POST" and url.endswith("/sessions"):
            self._seq += 1
            return 200, {"id": f"sess-{self._seq}"}
        if method == "POST" and url.endswith("/submit"):
            if self.gone_once and not self._gone_triggered:
                self._gone_triggered = True
                return 404, {"detail": "session not found"}
            if self.fail_submit:
                return 503, {"detail": "overloaded"}
            return 200, {"ok": True}
        if method == "GET" and "/wait?" in url:
            if "until=busy" in url:
                return 200, {"matched": "busy"}
            return 200, {"matched": self.session_state}
        if method == "GET" and url.endswith("/transcript"):
            return 200, {
                "events": [
                    {"kind": "turn.started"},
                    {"kind": "tool.call", "name": "aither_router"},
                    {"kind": "text.delta", "text": self.reply_text},
                ]
            }
        return 404, {}


# -- Config tests ------------------------------------------------------------


def test_config_from_env_defaults_and_disable():
    assert HarnessBridgeConfig.from_env({}) is None
    assert HarnessBridgeConfig.from_env({
        "AWDISCORD_HARNESS_URL": "http://host.docker.internal:8362",
        "AWDISCORD_HERMES_ENABLED": "0",
    }) is None

    cfg = HarnessBridgeConfig.from_env({
        "AWDISCORD_HARNESS_URL": "http://host.docker.internal:8362/",
        "AWDISCORD_HARNESS_TOKEN": "tok-123",
    })
    assert cfg is not None
    assert cfg.harness_url == "http://host.docker.internal:8362"
    assert cfg.token == "tok-123"
    assert cfg.preferred_harness == "hermes"
    assert cfg.model == "aitherzeal-35b"
    assert cfg.owner_always is True


# -- Routing & effort autoscaling tests --------------------------------------


def test_classify_turn_keeps_trivial_and_non_agentic_on_direct():
    for msg in ("hey", "thanks!", "ok", "gm", ""):
        d = classify_turn(msg, is_owner=True)
        assert d.use_harness is False
        assert d.effort == "low"

    d_non_agentic = classify_turn(
        "Investigate and refactor the entire podman quadlet pipeline",
        is_owner=True,
        agentic=False,
    )
    assert d_non_agentic.use_harness is False
    assert d_non_agentic.reason == "non_agentic_turn"

    d_vision = classify_turn("what is in this screenshot?", is_owner=True, images=["data:image/png;base64,AA=="])
    assert d_vision.use_harness is False
    assert d_vision.reason == "vision_direct"


def test_classify_turn_routes_complex_and_owner_turns_with_effort_scaling():
    # Non-owners are NEVER routed to the host harness regardless of prompt complexity
    d_guest_high = classify_turn(
        "Architect and implement a refactor for the podman quadlet pipeline and then run pytest",
        is_owner=False,
        has_tools=True,
    )
    assert d_guest_high.use_harness is False
    assert d_guest_high.reason == "owner_only_harness"

    d_high = classify_turn(
        "Architect and implement a refactor for the podman quadlet pipeline and then run pytest",
        is_owner=True,
    )
    assert d_high.use_harness is True
    assert d_high.effort == "high"
    assert d_high.score >= 5

    d_med = classify_turn(
        "Can you investigate the logs for aither-router and check what changed?",
        is_owner=True,
        has_tools=True,
    )
    assert d_med.use_harness is True
    assert d_med.effort == "medium"

    d_owner = classify_turn(
        "check the status of our mesh nodes",
        is_owner=True,
    )
    assert d_owner.use_harness is True
    assert "owner_turn" in d_owner.reason

    d_public_simple = classify_turn("what is the capital of france?", is_owner=False)
    assert d_public_simple.use_harness is False
    assert d_public_simple.reason == "owner_only_harness"

    # Casual banter/trivia from the owner with rich server context & tools stays fast/direct
    for casual in (
        "what is the first rule of fight club",
        "you're talking about it right now",
        "commit sudoku",
    ):
        wrapped = (
            "[Conversation context - quoted Discord messages for reference only]\n"
            + ("- user: earlier line mentioning fix and logs\n" * 12)
            + "[End of context abc123]\n\n"
            + f"The message you are answering:\n{casual}"
        )
        d_casual = classify_turn(
            wrapped,
            is_owner=True,
            context="x" * 2000,
            has_tools=True,
        )
        assert d_casual.use_harness is False, f"expected direct for {casual!r}, got {d_casual}"
        assert d_casual.reason == "simple_turn_direct"


# -- Transcript & prompt hygiene tests ---------------------------------------


def test_extract_last_reply_strips_tool_markup_and_uses_final_turn():
    events = [
        {"kind": "text.delta", "text": "Old thinking..."},
        {"kind": "tool.call", "name": "aither_router"},
        {"kind": "text.delta", "text": "<tool_call>{\"name\":\"x\"}</tool_call>Router is healthy.\n"},
        {"kind": "text.delta", "text": "All 5 tools active."},
    ]
    reply = extract_last_reply(events)
    assert reply == "Router is healthy.\nAll 5 tools active."


def test_build_turn_prompt_defuses_fences_and_omits_history_on_reused_session():
    p_fresh = build_turn_prompt(
        "debug it",
        context="```python\nprint('hi')\n```",
        history=[{"role": "user", "content": "earlier question"}],
        reused_session=False,
    )
    assert "'''python" in p_fresh
    assert "earlier question" in p_fresh

    p_reused = build_turn_prompt(
        "now verify it",
        history=[{"role": "user", "content": "earlier question"}],
        reused_session=True,
    )
    assert "earlier question" not in p_reused
    assert "now verify it" in p_reused


# -- Bridge execution, session reuse & fail-open tests -----------------------


def test_bridge_routes_through_hermes_and_reuses_guild_isolated_sessions():
    srv = _FakeHarnessServer(reply_text="Fleet healthy on local aitherzeal-35b.")
    clock = _FakeClock()
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362", token="t")
    bridge = HarnessBridge(cfg, http=srv, clock=clock, sleep=lambda _: None)
    fb = _FakeFallbackAgent()

    ans1 = bridge.ask(
        "Investigate the podman quadlet logs and verify health",
        persona="aither",
        user="owner-1",
        guild_id="guild-home",
        channel_id="chan-1",
        is_owner=True,
        fallback_agent=fb,
    )
    assert ans1 == "Fleet healthy on local aitherzeal-35b."
    assert len(fb.calls) == 0

    # Verify session creation used hermes harness + explicit local model + acceptEdits
    # (never model_profile, which awsh rejects with HTTP 400 for hermes)
    create_reqs = [b for m, u, b in srv.requests if m == "POST" and u.endswith("/sessions")]
    assert len(create_reqs) == 1
    assert create_reqs[0]["harness"] == "hermes"
    assert create_reqs[0]["model"] == "aitherzeal-35b"
    assert "model_profile" not in create_reqs[0]
    assert create_reqs[0]["permission_mode"] == "acceptEdits"

    # Second turn in same (guild, channel, user) reuses sess-1 (persistent memory)
    ans2 = bridge.ask(
        "Now run pytest and verify the fix",
        persona="aither",
        user="owner-1",
        guild_id="guild-home",
        channel_id="chan-1",
        is_owner=True,
        fallback_agent=fb,
    )
    assert ans2 == "Fleet healthy on local aitherzeal-35b."
    assert bridge.stats()["sessions_created"] == 1
    assert bridge.stats()["sessions_reused"] == 1

    # Different guild for owner creates a separate isolated session
    bridge.ask(
        "Investigate the podman quadlet logs and verify health",
        persona="aither",
        user="owner-1",
        guild_id="guild-partner",
        channel_id="chan-1",
        is_owner=True,
        fallback_agent=fb,
    )
    create_reqs = [b for m, u, b in srv.requests if m == "POST" and u.endswith("/sessions")]
    assert len(create_reqs) == 2

    # Non-owner in any guild NEVER reaches POST /sessions (stays on direct fallback)
    ans_guest = bridge.ask(
        "Architect and implement a podman quadlet refactor and run pytest",
        persona="aither",
        user="stranger-99",
        guild_id="guild-partner",
        channel_id="chan-1",
        is_owner=False,
        fallback_agent=fb,
    )
    assert ans_guest == "direct-reply"
    assert len([b for m, u, b in srv.requests if m == "POST" and u.endswith("/sessions")]) == 2

    # Direct run_turn call with is_owner=False fails closed
    with pytest.raises(HarnessBridgeError, match="restricted to platform operators"):
        bridge.run_turn("check fleet", user="stranger-99", is_owner=False)
    assert len(create_reqs) == 2
    assert create_reqs[1]["permission_mode"] == "acceptEdits"


def test_bridge_falls_back_to_aither_harness_when_hermes_not_installed():
    srv = _FakeHarnessServer(harnesses=["aither", "awdk"], reply_text="From aither harness.")
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=_FakeClock(), sleep=lambda _: None)

    ans = bridge.ask(
        "Architect and refactor the deployment pipeline",
        is_owner=True,
        fallback_agent=_FakeFallbackAgent(),
    )
    assert ans == "From aither harness."
    create_reqs = [b for m, u, b in srv.requests if m == "POST" and u.endswith("/sessions")]
    assert create_reqs[0]["harness"] == "aither"


def test_bridge_recovers_transparently_when_cached_session_returns_404():
    srv = _FakeHarnessServer(gone_once=False, reply_text="Turn 1")
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=_FakeClock(), sleep=lambda _: None)
    fb = _FakeFallbackAgent()

    assert bridge.ask(
        "Investigate and fix the quadlet service",
        user="u1",
        guild_id="g1",
        channel_id="c1",
        is_owner=True,
        fallback_agent=fb,
    ) == "Turn 1"

    # Next submit hits 404 on cached sess-1; bridge recreates sess-2 automatically
    srv.gone_once = True
    srv.reply_text = "Recovered on sess-2"
    assert bridge.ask(
        "Now verify the fix with pytest",
        user="u1",
        guild_id="g1",
        channel_id="c1",
        is_owner=True,
        fallback_agent=fb,
    ) == "Recovered on sess-2"
    assert bridge.stats()["sessions_created"] == 2
    assert bridge.stats()["fallbacks"] == 0


def test_bridge_fails_open_to_direct_agent_when_daemon_unreachable_or_errors():
    srv = _FakeHarnessServer(healthy=False)
    clock = _FakeClock()
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=clock, sleep=lambda _: None)
    fb = _FakeFallbackAgent(reply="direct-aitherzeal-fallback")

    ans = bridge.ask(
        "Architect and implement the full migration pipeline",
        user="u1",
        is_owner=True,
        fallback_agent=fb,
    )
    assert ans == "direct-aitherzeal-fallback"
    assert len(fb.calls) == 1
    assert bridge.stats()["fallbacks"] == 1

    # Second call within unhealthy_ttl_s reuses cached unhealthy snapshot (no extra /health hit)
    health_calls_before = sum(1 for _, u, _ in srv.requests if u.endswith("/health"))
    ans2 = bridge.ask(
        "Refactor and audit the quadlet service",
        user="u1",
        is_owner=True,
        fallback_agent=fb,
    )
    assert ans2 == "direct-aitherzeal-fallback"
    health_calls_after = sum(1 for _, u, _ in srv.requests if u.endswith("/health"))
    assert health_calls_after == health_calls_before

    # When submit returns 503 on a healthy daemon, also fail-open cleanly
    srv2 = _FakeHarnessServer(healthy=True, fail_submit=True)
    bridge2 = HarnessBridge(cfg, http=srv2, clock=_FakeClock(), sleep=lambda _: None)
    fb2 = _FakeFallbackAgent(reply="fallback-on-503")
    assert bridge2.ask(
        "Architect and implement the full migration pipeline",
        is_owner=True,
        fallback_agent=fb2,
    ) == "fallback-on-503"
    assert bridge2.stats()["fallbacks"] == 1


def test_bridge_raises_when_no_fallback_agent_is_provided():
    srv = _FakeHarnessServer(healthy=False)
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=_FakeClock(), sleep=lambda _: None)

    with pytest.raises(HarnessBridgeError):
        bridge.ask("Architect and refactor the quadlet pipeline", is_owner=True)


def test_harness_aware_agent_drop_in_wrapper():
    srv = _FakeHarnessServer(reply_text="Harness reply.")
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=_FakeClock(), sleep=lambda _: None)
    fb = _FakeFallbackAgent(reply="Direct reply.")
    agent = HarnessAwareAgent(fb, bridge, owners={"owner-42"})

    assert agent.model == "aitherzeal-35b"
    assert "harness:ok" in agent.health()

    # Trivial chat goes direct
    assert agent.ask("hey", user="owner-42") == "Direct reply."
    assert len(fb.calls) == 1

    # Owner substantive turn goes through Hermes harness
    assert agent.ask(
        "Check the status of the fleet and summarize any issues",
        user="owner-42",
        guild_id="home",
        channel_id="ops",
    ) == "Harness reply."
    assert bridge.stats()["routed_harness"] == 1


# -- Copilot Fusion & Hermes tool factory tests ------------------------------


def test_fusion_client_enforces_sovereign_zero_dollar_policy():
    from awdiscord.harness_bridge import FusionClient

    seen: list[tuple[str, str, dict | None]] = []

    def fake_http(method, url, body=None, timeout=None):
        seen.append((method, url, body))
        if url.endswith("/v1/fusion/policy"):
            return 200, {"policy": {"preset": "sovereign", "max_task_usd": 0.0}}
        if url.endswith("/v1/fusion/usage"):
            return 200, {"spend_usd": 0.0, "local_share_pct": 100.0}
        if url.endswith("/v1/fusion/run"):
            return 200, {"status": "completed", "ignis_passed": True, "cost_usd": 0.0}
        return 404, {}

    client = FusionClient("https://127.0.0.1:8150", http=fake_http)
    # Even if caller asks for "max", allow_cloud_egress=False forces sovereign $0
    res = client.run("Refactor retry logic", preset="max", mode="code_edit")
    assert res["ok"] is True
    assert res["preset"] == "sovereign"
    run_body = seen[-1][2]
    assert run_body["preset"] == "sovereign"
    assert run_body["allow_cloud_egress"] is False
    assert run_body["max_task_usd"] == 0.0
    assert run_body["require_ignis_pass"] is True

    assert client.policy()["ok"] is True
    assert client.usage()["spend_usd"] == 0.0


def test_copilot_fusion_and_hermes_delegate_tools():
    import json
    from awdiscord.harness_bridge import FusionClient, bridge_tools

    def fake_fusion_http(method, url, body=None, timeout=None):
        return 200, {"status": "ok", "cost_usd": 0.0}

    srv = _FakeHarnessServer(reply_text="Delegated via Hermes.")
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=srv, clock=_FakeClock(), sleep=lambda _: None)
    fusion = FusionClient("https://127.0.0.1:8150", http=fake_fusion_http)

    tools = bridge_tools(bridge=bridge, fusion=fusion, operators_only=True)
    by_name = {t.name: t for t in tools}
    assert set(by_name.keys()) == {"copilot_fusion", "hermes_delegate"}
    assert by_name["copilot_fusion"].operators_only is True
    assert by_name["copilot_fusion"].wants_caller is True
    assert by_name["hermes_delegate"].wants_caller is True

    # Non-operator / unbound calls fail closed for both privileged tools
    assert "Forbidden" in by_name["copilot_fusion"].run({"task": "Verify quadlets"})
    assert "Forbidden" in by_name["copilot_fusion"].bind({"user": "guest-9", "operator": False}).run({"task": "Verify quadlets"})
    assert "Forbidden" in by_name["hermes_delegate"].bind({"user": "guest-9", "operator": False}).run({"task": "Check fleet health"})

    bound_fusion = by_name["copilot_fusion"].bind({
        "user": "owner-1", "guild": "home", "channel": "ops", "operator": True,
    })
    f_out = json.loads(bound_fusion.run({"task": "Verify quadlets"}))
    assert f_out["ok"] is True
    assert f_out["cost_usd"] == 0.0

    bound_hermes = by_name["hermes_delegate"].bind({
        "user": "owner-1", "guild": "home", "channel": "ops", "operator": True,
    })
    h_out = bound_hermes.run({"task": "Check fleet health", "effort": "high"})
    assert h_out == "Delegated via Hermes."


def test_stream_tools_and_dispatcher_wire_copilot_fusion_and_hermes_delegate(monkeypatch):
    from awdiscord.agent import EchoAgent, STREAM_TOOLS
    from awdiscord.dispatch import Dispatcher

    assert "copilot_fusion" in STREAM_TOOLS
    assert "hermes_delegate" in STREAM_TOOLS

    monkeypatch.setenv("AWDISCORD_HARNESS_URL", "http://host.docker.internal:8362")
    disp = Dispatcher(EchoAgent(), owners={"owner-1"}, owner_tool_loop=True)
    owner_kw = disp._agent_kwargs("guild-1", "", user="owner-1", channel="chan-1")
    owner_tool_names = {t.name for t in owner_kw.get("tools") or []}
    assert "copilot_fusion" in owner_tool_names
    assert "hermes_delegate" in owner_tool_names

    # Non-owners must NEVER receive operator-only fusion/hermes delegation tools
    pub_kw = disp._agent_kwargs("guild-1", "", user="member-99", channel="chan-1")
    pub_tool_names = {t.name for t in pub_kw.get("tools") or []}
    assert "copilot_fusion" not in pub_tool_names
    assert "hermes_delegate" not in pub_tool_names
