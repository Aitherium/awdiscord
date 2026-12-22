"""Unit tests for HarnessAwareAgent CLI wiring, Trace Card forwarding, TrafficGate floor, and specialist drop-in."""
from __future__ import annotations

import types
from pathlib import Path

import pytest

from awdiscord.cli import _wrap_harness_agent, cmd_run
from awdiscord.harness_bridge import (
    HarnessAwareAgent,
    HarnessBridge,
    HarnessBridgeConfig,
    HarnessBridgeError,
)
from awdiscord.traffic import MIN_THINKING_MAX_TOKENS, TrafficGate


class _StubDirectAgent:
    name = "openai:aitherzeal-35b"
    model = "aitherzeal-35b"
    sees_images = True
    runs_bot_tools = True

    def __init__(self, *, with_stream: bool = True) -> None:
        self.last_route: dict = {}
        self.last_reasoning: str = ""
        self.last_usage: dict = {}
        self.last_elapsed_ms: int = 0
        self.calls: list[dict] = []
        if not with_stream:
            # Remove ask_stream from instance lookup via a subclass without it.
            pass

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
        self.calls.append({"prompt": prompt, "user": user, "max_tokens": max_tokens})
        self.last_route = {"model": "aitherzeal-35b", "served_by": "rtx5090"}
        self.last_reasoning = "checked cluster health step-by-step"
        self.last_usage = {"prompt_tokens": 120, "completion_tokens": 80}
        self.last_elapsed_ms = 412
        return f"direct:{prompt}"

    def ask_stream(self, prompt: str, **kwargs):
        self.last_route = {"model": "aitherzeal-35b", "served_by": "rtx5090-stream"}
        self.last_reasoning = "streamed reasoning"
        self.last_usage = {"prompt_tokens": 50, "completion_tokens": 30}
        self.last_elapsed_ms = 210
        yield "stream:"
        yield prompt


class _StubNoStreamAgent:
    name = "nostream"
    model = "aitherzeal-35b"

    def ask(self, prompt: str, **kwargs) -> str:
        return f"nostream:{prompt}"


def _make_harness_http(*, healthy: bool = True, reply: str = "harness-reply"):
    def _http(method: str, url: str, body=None, timeout=None):
        if url.endswith("/health"):
            if not healthy:
                raise HarnessBridgeError("connection refused")
            return 200, {
                "ok": True,
                "service": "aithershell-harness",
                "sessions": 1,
                "harnesses_installed": ["hermes", "aither", "awdk"],
            }
        if method == "POST" and url.endswith("/sessions"):
            return 200, {"id": "sess-1"}
        if method == "POST" and url.endswith("/submit"):
            return 200, {"ok": True}
        if method == "GET" and "/wait?" in url:
            if "until=busy" in url:
                return 200, {"matched": "busy"}
            return 200, {"matched": "idle"}
        if method == "GET" and url.endswith("/transcript"):
            return 200, {"events": [{"kind": "text.delta", "text": reply}]}
        return 404, {}

    return _http


# -- Gap 1: CLI harness wiring & attribute forwarding ------------------------


def test_wrap_harness_agent_enabled_and_disabled_envs():
    base = _StubDirectAgent()

    # Unset AWDISCORD_HARNESS_URL -> returns primary agent untouched
    assert _wrap_harness_agent(base, env={}) is base

    # Explicitly disabled via AWDISCORD_HARNESS_AUTOROUTE=0 / false
    for off in ("0", "false", "False", "no", "off"):
        out = _wrap_harness_agent(
            base,
            env={
                "AWDISCORD_HARNESS_URL": "http://host.docker.internal:8362",
                "AWDISCORD_HARNESS_AUTOROUTE": off,
            },
        )
        assert out is base

    # Enabled when AWDISCORD_HARNESS_URL is set and autoroute not disabled
    wrapped = _wrap_harness_agent(
        base,
        env={
            "AWDISCORD_HARNESS_URL": "http://host.docker.internal:8362",
            "AWDISCORD_OWNERS": "111, 222",
        },
    )
    assert isinstance(wrapped, HarnessAwareAgent)
    assert wrapped.fallback is base
    assert wrapped.owners == frozenset({"111", "222"})
    assert wrapped.model == "aitherzeal-35b"
    assert "hermes-bridge+" in wrapped.name
    # Idempotent: never double-wraps
    assert _wrap_harness_agent(
        wrapped,
        env={"AWDISCORD_HARNESS_URL": "http://host.docker.internal:8362"},
    ) is wrapped


def test_cmd_run_wires_harness_aware_agent(monkeypatch):
    captured = {}

    class _FakeBot:
        def __init__(self, agent):
            self.agent = agent

        @classmethod
        def from_env(cls, agent=None):
            captured["agent"] = agent
            return cls(agent)

        def run(self):
            captured["ran"] = True

    import awdiscord.agent as agent_mod
    import awdiscord.gateway as gw_mod

    monkeypatch.setenv("AWDISCORD_HARNESS_URL", "http://host.docker.internal:8362")
    monkeypatch.delenv("AWDISCORD_HARNESS_AUTOROUTE", raising=False)
    monkeypatch.delenv("AWDISCORD_HERMES_ENABLED", raising=False)
    monkeypatch.setattr(agent_mod.A2AAgent, "from_env", classmethod(lambda cls: None))
    monkeypatch.setattr(agent_mod.OpenAICompatAgent, "from_env", classmethod(lambda cls: _StubDirectAgent()))
    monkeypatch.setattr(gw_mod, "Bot", _FakeBot)

    rc = cmd_run(types.SimpleNamespace(echo=False, inbox_port=0))
    assert rc == 0
    assert captured.get("ran") is True
    assert isinstance(captured["agent"], HarnessAwareAgent)

    # --echo bypasses harness wrapping
    captured.clear()
    rc_echo = cmd_run(types.SimpleNamespace(echo=True, inbox_port=0))
    assert rc_echo == 0
    assert not isinstance(captured["agent"], HarnessAwareAgent)


def test_harness_aware_agent_forwards_trace_card_attrs_and_fails_open():
    fb = _StubDirectAgent()
    cfg = HarnessBridgeConfig(harness_url="http://127.0.0.1:8362")
    bridge = HarnessBridge(cfg, http=_make_harness_http(healthy=True, reply="from-hermes"), sleep=lambda _: None)
    agent = HarnessAwareAgent(fb, bridge, owners={"owner-1"})

    # 1. Trivial turn routes direct -> Trace Card attrs come from fallback
    r1 = agent.ask("hey", user="guest-1")
    assert r1 == "direct:hey"
    assert agent.last_route == {"model": "aitherzeal-35b", "served_by": "rtx5090"}
    assert agent.last_reasoning == "checked cluster health step-by-step"
    assert agent.last_usage == {"prompt_tokens": 120, "completion_tokens": 80}
    assert agent.last_elapsed_ms == 412

    # 2. Non-owner complex turn NEVER reaches host harness -> stays on direct lane
    r_guest = agent.ask("Architect and implement a podman quadlet refactor and then verify pytest", user="guest-1")
    assert r_guest.startswith("direct:")
    assert agent.last_route["served_by"] == "rtx5090"

    # 2b. Owner complex turn routes through harness -> does NOT leak stale direct reasoning/usage
    r2 = agent.ask("Architect and implement a podman quadlet refactor and then verify pytest", user="owner-1")
    assert r2 == "from-hermes"
    assert agent.last_route["served_by"] == "harness:hermes"
    assert agent.last_reasoning == ""
    assert agent.last_usage == {}
    assert agent.last_elapsed_ms >= 0

    # 3. ask_stream delegates to fallback and restores fallback trace attrs
    chunks = list(agent.ask_stream("stream-me"))
    assert "".join(chunks) == "stream:stream-me"
    assert agent.last_route["served_by"] == "rtx5090-stream"
    assert agent.last_reasoning == "streamed reasoning"
    assert agent.last_elapsed_ms == 210

    # 4. Unhealthy harness fails open to direct aitherzeal-35b with Trace Card attrs intact
    fb2 = _StubDirectAgent()
    down_bridge = HarnessBridge(cfg, http=_make_harness_http(healthy=False), sleep=lambda _: None)
    agent_down = HarnessAwareAgent(fb2, down_bridge, owners={"owner-1"})
    r3 = agent_down.ask("Investigate and refactor the podman quadlet pipeline", user="owner-1")
    assert r3.startswith("direct:")
    assert agent_down.last_route["served_by"] == "rtx5090"
    assert agent_down.last_reasoning == "checked cluster health step-by-step"
    assert "harness:fallback" in agent_down.health()

    # 5. Wrapped agent without ask_stream preserves AttributeError / getattr(..., None)
    no_stream = HarnessAwareAgent(_StubNoStreamAgent(), bridge)
    assert getattr(no_stream, "ask_stream", None) is None


# -- Gap 2: TrafficGate MIN_THINKING_MAX_TOKENS floor ------------------------


def test_traffic_gate_enforces_min_thinking_max_tokens_floor():
    assert MIN_THINKING_MAX_TOKENS == 2048

    def _gate_returning(allowance: dict):
        return TrafficGate(
            "https://aitheros-genesis:8001",
            transport=lambda *a, **kw: {
                "ok": True,
                "allowed": True,
                "band": "busy",
                "allowance": allowance,
            },
        )

    # Low adaptive ceiling (e.g. 768 under busy/viral load) is floored to 2048
    dec_low = _gate_returning({"band": "viral", "max_tokens": 768}).check("555")
    assert dec_low.allowed is True
    assert dec_low.max_tokens == 2048

    dec_mid = _gate_returning({"band": "busy", "max_tokens": 1024}).check("555")
    assert dec_mid.max_tokens == 2048

    # Ceiling above the floor is preserved untouched
    dec_high = _gate_returning({"band": "abundant", "max_tokens": 3072}).check("555")
    assert dec_high.max_tokens == 3072

    # Missing / zero ceiling stays None
    dec_none = _gate_returning({"band": "abundant"}).check("555")
    assert dec_none.max_tokens is None


# -- Gap 3: Specialist persona drop-in config --------------------------------


_QUADLETS_DIR = Path(__file__).resolve().parents[4] / ".DEPLOYMENT" / "quadlets"


@pytest.mark.skipif(
    not _QUADLETS_DIR.is_dir(),
    reason="monorepo deployment quadlets not present in standalone package",
)
def test_specialist_quadlet_un_nerf_thinking_dropin():
    matches = sorted(_QUADLETS_DIR.glob("*awdiscord@.container.d/999-un-nerf-thinking.conf"))
    assert matches, f"missing specialist drop-in under {_QUADLETS_DIR}"
    dropin = matches[0]
    text = dropin.read_text(encoding="utf-8")
    for required in (
        "Environment=AWDISCORD_MAX_TOKENS=3072",
        "Environment=AWDISCORD_REASONING_BUDGET=1024",
        "Environment=AWDISCORD_AGENT_MODEL=aitherzeal-35b",
        "Environment=AWDISCORD_TOOL_MODEL=aitherzeal-35b",
        "Environment=AWDISCORD_LEAN_TOOLS=1",
        "Environment=AWDISCORD_TRACE_CARDS=1",
    ):
        assert required in text, f"missing {required!r} in {dropin}"
    # Must NOT override per-instance persona identity or mount
    assert "Environment=AWDISCORD_DEFAULT_PERSONA=" not in text
    assert "Environment=AWDISCORD_PERSONAS_DIR=" not in text
