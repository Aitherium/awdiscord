"""Tests for Aither's soul self-identity/anti-sycophancy rules, recency placement,
max_tokens default (3072), per-model-family sampling defaults, and guild_info in STREAM_TOOLS.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from awdiscord.agent import (
    DEFAULT_MAX_TOKENS,
    GROUND_RULES,
    STREAM_TOOLS,
    OpenAICompatAgent,
    default_sampling_params,
    select_turn_tools,
    stream_tools,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
SOUL_FILES = [
    REPO_ROOT / "AitherOS" / "config" / "souls" / "aither.md",
    REPO_ROOT / "AitherOS" / "Library" / "packs" / "aitherium" / "agents" / "aither" / "SOUL.md",
]


@pytest.mark.parametrize("soul_path", SOUL_FILES, ids=["config/souls/aither.md", "packs/aither/SOUL.md"])
def test_soul_files_define_realist_zero_sycophancy_and_discord_identity(soul_path: Path):
    if not soul_path.is_file():
        pytest.skip(f"monorepo soul file {soul_path.name} not present in standalone checkout")
    raw = soul_path.read_text(encoding="utf-8")
    text = " ".join(raw.split())
    assert "## Realist / Zero-Sycophancy + Discord Self-Identity" in raw
    assert "waizns" in text
    assert 'NEVER refer to "the bot"' in text
    assert "draft a note to the bot owner" in text
    for forbidden_opener in ("You're right", "Fair enough", "That's a fair point"):
        assert forbidden_opener in text
    assert "em-dash" in text.lower()
    assert "No unsolicited welcome menus or disclaimers" in text
    assert "NEVER parrot corporate welcome scripts" in text


def test_pack_soul_preserves_frontmatter():
    if not SOUL_FILES[1].is_file():
        pytest.skip("monorepo packs/aither/SOUL.md not present in standalone checkout")
    text = SOUL_FILES[1].read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "persona_id: aither" in text


def test_default_max_tokens_is_3072(monkeypatch):
    monkeypatch.delenv("AWDISCORD_MAX_TOKENS", raising=False)
    monkeypatch.setenv("AWDISCORD_AGENT_URL", "https://127.0.0.1:8150/v1")
    assert DEFAULT_MAX_TOKENS == 3072

    direct = OpenAICompatAgent("https://127.0.0.1:8150/v1", model="aitherzeal-35b")
    assert direct._max_tokens == 3072

    env_agent = OpenAICompatAgent.from_env()
    sent = []
    env_agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    env_agent.ask("hi")
    assert sent[-1]["max_tokens"] == 3072


def test_persona_placed_after_ground_rules_and_context():
    persona_marker = "UNIQUE_AITHER_SOUL_MARKER_9911"
    context_marker = "SERVER_PLUGIN_BOILERPLATE_CONTEXT_4422"
    agent = OpenAICompatAgent(
        "https://127.0.0.1:8150/v1",
        model="aitherzeal-35b",
        personas={"aither": persona_marker},
        default_persona="aither",
    )
    msgs = agent._messages("check this", "aither", context_marker, None, None, model="aitherzeal-35b")
    sys_content = msgs[0]["content"]
    idx_rules = sys_content.index(GROUND_RULES)
    idx_ctx = sys_content.index(context_marker)
    idx_persona = sys_content.index(persona_marker)
    assert idx_rules < idx_ctx < idx_persona


@pytest.mark.parametrize("model", [
    "aitherzeal-35b",
    "aitherzeal-35b-v2",
    "aither-zeal-27b-5090",
    "qwen3-32b",
    "Qwen/Qwen3-32B-Instruct",
    "bonsai2-27b",
    "bonsai2.5-27b-5090",
    "aither-bonsai",
])
def test_zeal_qwen_bonsai_sampling_defaults(model: str):
    assert default_sampling_params(model) == {"temperature": 0.25, "presence_penalty": 1.0}
    agent = OpenAICompatAgent("https://127.0.0.1:8150/v1", model=model)
    sent = []
    agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    agent.ask("hi")
    assert sent[-1]["temperature"] == 0.25
    assert sent[-1]["presence_penalty"] == 1.0


@pytest.mark.parametrize("model", [
    "aitherapex-v1",
    "aither-apex-70b",
    "deepseek-r1",
    "deepseek-chat",
    "deepseek/deepseek-v3",
])
def test_apex_deepseek_sampling_defaults_never_penalize_presence(model: str):
    assert default_sampling_params(model) == {"temperature": 0.6, "presence_penalty": 0.0}
    agent = OpenAICompatAgent("https://127.0.0.1:8150/v1", model=model)
    sent = []
    agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    agent.ask("hi")
    assert sent[-1]["temperature"] == 0.6
    assert sent[-1]["presence_penalty"] == 0.0


@pytest.mark.parametrize("model", ["gemma4-12b", "default", "claude-sonnet-4"])
def test_other_models_get_no_forced_sampling_params(model: str):
    assert default_sampling_params(model) == {}
    agent = OpenAICompatAgent("https://127.0.0.1:8150/v1", model=model)
    sent = []
    agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    agent.ask("hi")
    assert "temperature" not in sent[-1]
    assert "presence_penalty" not in sent[-1]


def test_explicit_caller_sampling_overrides_defaults(monkeypatch):
    agent = OpenAICompatAgent(
        "https://127.0.0.1:8150/v1",
        model="aitherzeal-35b",
        temperature=0.8,
        presence_penalty=0.2,
    )
    sent = []
    agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    agent.ask("hi")
    assert sent[-1]["temperature"] == 0.8
    assert sent[-1]["presence_penalty"] == 0.2

    # Payload-level explicit values are also preserved by _apply_engine_hints
    payload = {"model": "aitherzeal-35b", "temperature": 0.0, "presence_penalty": 0.0}
    agent._apply_engine_hints(payload)
    assert payload["temperature"] == 0.0
    assert payload["presence_penalty"] == 0.0

    # Env overrides via from_env
    monkeypatch.setenv("AWDISCORD_AGENT_URL", "https://127.0.0.1:8150/v1")
    monkeypatch.setenv("AWDISCORD_AGENT_MODEL", "deepseek-r1")
    monkeypatch.setenv("AWDISCORD_TEMPERATURE", "0.4")
    monkeypatch.setenv("AWDISCORD_PRESENCE_PENALTY", "0.1")
    env_agent = OpenAICompatAgent.from_env()
    sent2 = []
    env_agent._complete = lambda p: sent2.append(p) or {"content": "ok"}
    env_agent.ask("hi")
    assert sent2[-1]["temperature"] == 0.4
    assert sent2[-1]["presence_penalty"] == 0.1


def test_guild_info_retained_in_stream_and_lean_tools(monkeypatch):
    assert "guild_info" in STREAM_TOOLS
    monkeypatch.delenv("AWDISCORD_STREAM_TOOLS", raising=False)
    monkeypatch.setenv("AWDISCORD_LEAN_TOOLS", "1")
    tools = [SimpleNamespace(name=f"extra_tool_{i}", description="unrelated") for i in range(15)]
    tools.append(SimpleNamespace(name="guild_info", description="Inspect live guild stats"))
    assert any(t.name == "guild_info" for t in stream_tools(tools))
    assert any(t.name == "guild_info" for t in select_turn_tools(tools, "unrelated prompt"))
