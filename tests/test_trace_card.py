"""Tests for Discord Trace Cards, agent telemetry capture, local time prompt, and unknown-tool hints."""
from __future__ import annotations

import json

import pytest

from awdiscord.agent import OpenAICompatAgent
from awdiscord.plugins import Tool
from awdiscord.trace_card import (
    COLOR_OK,
    COLOR_THINK,
    COLOR_WARN,
    build_trace_embed,
    trace_cards_enabled,
)


def test_trace_cards_env_gating(monkeypatch):
    monkeypatch.delenv("AWDISCORD_TRACE_CARDS", raising=False)
    assert trace_cards_enabled() is True

    for off in ("0", "false", "FALSE", "off", "no"):
        monkeypatch.setenv("AWDISCORD_TRACE_CARDS", off)
        assert trace_cards_enabled() is False
        assert build_trace_embed({"route": {"served_by": "aitherzeal-35b"}}) is None

    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")
    assert trace_cards_enabled() is True


def test_empty_or_mock_turn_returns_none(monkeypatch):
    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")
    assert build_trace_embed(None) is None
    assert build_trace_embed({}) is None
    # Minimal mock turn without model/route, tools, or reasoning
    assert build_trace_embed({"prompt": "hi", "reply": "hello", "agent": "fake"}) is None


def test_pure_reasoning_embed_cyan_and_spoiler(monkeypatch):
    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")
    embed = build_trace_embed(
        {
            "turn_id": "abc123def456",
            "route": {"requested": "aitherzeal-35b", "served_by": "aitherzeal-35b"},
            "elapsed_ms": 1420,
            "reasoning": "First check the channel state || inner pipes || and api_key=sk-1234567890abcdefghijklmnop.",
            "usage": {"completion_tokens_details": {"reasoning_tokens": 184}},
            "tools": [],
        },
        read_count=3,
    )
    assert embed is not None
    assert embed["color"] == COLOR_THINK
    assert embed["author"]["name"] == "⚡ Aither Trace · aitherzeal-35b · 1.4s · think: 184 tok"
    assert embed["footer"]["text"] == "turn abc123def456 · read 3 msgs · local $0.00"
    assert len(embed["fields"]) == 1
    thought = embed["fields"][0]
    assert thought["name"] == "Thought"
    assert thought["value"].startswith("||") and thought["value"].endswith("||")
    # Inner || defused and secret redacted
    inner = thought["value"][2:-2]
    assert "||" not in inner
    assert "sk-1234567890" not in inner
    assert "[redacted]" in inner


def test_tool_success_embed_green_and_cap(monkeypatch):
    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")
    tools = [
        {"tool": "guild_info", "args": "{}", "ok": True, "ms": 672, "preview": "12 channels, 3 configured"},
        {"tool": "web_search", "args": '{"q": "aitheros " + "x" * 100}', "ok": True, "ms": 410},
    ] + [{"tool": f"t{i}", "args": "{}", "ok": True, "ms": 10} for i in range(6)]
    embed = build_trace_embed(
        {
            "turn_id": "t1",
            "route": {"served_by": "aitherzeal-35b"},
            "elapsed_ms": 2350,
            "reasoning": "Looking up guild info.",
            "tools": tools,
        },
        read_count=0,
    )
    assert embed is not None
    assert embed["color"] == COLOR_OK
    assert "think: on" in embed["author"]["name"]
    assert "read " not in embed["footer"]["text"]
    assert embed["footer"]["text"] == "turn t1 · local $0.00"
    fields_by_name = {f["name"]: f["value"] for f in embed["fields"]}
    assert "Tools" in fields_by_name
    assert "Thought" in fields_by_name
    assert "✅ `guild_info({})` · 672ms · 12 channels, 3 configured" in fields_by_name["Tools"]
    assert "… +2 more" in fields_by_name["Tools"]


def test_tool_failure_and_cross_model_amber(monkeypatch):
    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")
    embed_fail = build_trace_embed(
        {
            "turn_id": "t2",
            "route": {"served_by": "aitherzeal-35b"},
            "elapsed_ms": 900,
            "tools": [
                {
                    "tool": "awrun",
                    "args": '{"command": "date", "token": "aither_sk_supersecret123"}',
                    "ok": False,
                    "error": "no tool named 'awrun'. Available tools: guild_info",
                    "ms": 1,
                }
            ],
        }
    )
    assert embed_fail is not None
    assert embed_fail["color"] == COLOR_WARN
    tools_val = embed_fail["fields"][0]["value"]
    assert "❌ `awrun(" in tools_val
    assert "no tool named 'awrun'" in tools_val
    assert "aither_sk_supersecret123" not in tools_val

    embed_sub = build_trace_embed(
        {
            "turn_id": "t3",
            "route": {"requested": "aitherzeal-35b", "served_by": "fallback-7b", "cross_model": True},
            "elapsed_ms": 500,
        }
    )
    assert embed_sub is not None
    assert embed_sub["color"] == COLOR_WARN


def test_agent_captures_reasoning_usage_elapsed_and_unknown_tool_hint(monkeypatch):
    monkeypatch.setenv("AWDISCORD_TIMEZONE", "America/Los_Angeles")
    monkeypatch.setenv("AWDISCORD_TRACE_CARDS", "1")

    responses = [
        {
            "model": "aitherzeal-35b",
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 40,
                "total_tokens": 140,
                "completion_tokens_details": {"reasoning_tokens": 25},
            },
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "Round 1: try calling awrun first.",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "awrun", "arguments": '{"command": "date"}'},
                            }
                        ],
                    },
                }
            ],
        },
        {
            "model": "aitherzeal-35b",
            "usage": {
                "prompt_tokens": 180,
                "completion_tokens": 50,
                "total_tokens": 230,
                "completion_tokens_details": {"reasoning_tokens": 35},
            },
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "reasoning_content": "Round 2: self-correct to guild_info.",
                        "tool_calls": [
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "guild_info", "arguments": "{}"},
                            }
                        ],
                    },
                }
            ],
        },
        {
            "model": "aitherzeal-35b",
            "usage": {
                "prompt_tokens": 250,
                "completion_tokens": 30,
                "total_tokens": 280,
                "completion_tokens_details": {"reasoning_tokens": 15},
            },
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "Occupy SaaS has 12 channels.",
                        "reasoning_content": "Round 3: answer concisely.",
                    },
                }
            ],
        },
    ]
    seen_payloads: list[dict] = []

    class FakeTransport:
        def post(self, path, headers, body, timeout):
            seen_payloads.append(json.loads(body.decode("utf-8")))
            resp = responses.pop(0)
            return 200, json.dumps(resp).encode("utf-8")

    guild_tool = Tool(
        name="guild_info",
        description="Inspect guild channels.",
        parameters={"type": "object", "properties": {}},
        fn=lambda **_: "12 channels, 3 configured",
    )
    agent = OpenAICompatAgent("http://127.0.0.1:8150/v1", model="aitherzeal-35b", transport=FakeTransport())
    answer = agent.ask("How many channels?", tools=[guild_tool])

    assert "12 channels" in answer
    # Bonus #44: system prompt includes Today is ... (UTC) AND local time + timezone
    sys_prompt = seen_payloads[0]["messages"][0]["content"]
    assert "Today is " in sys_prompt
    assert "Current local time:" in sys_prompt
    # Bonus #46: unknown tool error listed offered tools so the model self-corrected
    tool_msgs = [m for m in seen_payloads[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert "no tool named 'awrun'. Available tools:" in tool_msgs[0]["content"]
    assert "guild_info" in tool_msgs[0]["content"]
    assert "Do not list internal tool names" in tool_msgs[0]["content"]

    # Reasoning concatenated across rounds, usage accumulated, elapsed_ms captured
    assert "Round 1:" in agent.last_reasoning
    assert "Round 2:" in agent.last_reasoning
    assert "Round 3:" in agent.last_reasoning
    assert agent.last_usage["completion_tokens_details"]["reasoning_tokens"] == 75
    assert agent.last_usage["total_tokens"] == 650
    assert isinstance(agent.last_elapsed_ms, int) and agent.last_elapsed_ms >= 0
    assert len(agent.last_tools) == 2
    assert agent.last_tools[0]["ok"] is False
    assert agent.last_tools[1]["ok"] is True
    assert agent.last_tools[1]["preview"] == "12 channels, 3 configured"

    embed = build_trace_embed(
        {
            "turn_id": agent.last_turn_id,
            "route": agent.last_route,
            "tools": agent.last_tools,
            "reasoning": agent.last_reasoning,
            "usage": agent.last_usage,
            "elapsed_ms": agent.last_elapsed_ms,
        },
        read_count=2,
    )
    assert embed is not None
    assert embed["color"] == COLOR_WARN  # because round 1 had ok=False
    assert "aitherzeal-35b" in embed["author"]["name"]
    assert "think: 75 tok" in embed["author"]["name"]
    assert "read 2 msgs" in embed["footer"]["text"]


def test_apply_engine_hints_maps_reasoning_budget_to_microscheduler_effort(monkeypatch):
    from awdiscord.agent import OpenAICompatAgent, _effort_for_reasoning_budget

    assert _effort_for_reasoning_budget(128) == 1
    assert _effort_for_reasoning_budget(512) == 3
    assert _effort_for_reasoning_budget(1024) == 4
    assert _effort_for_reasoning_budget(2048) == 5

    monkeypatch.setenv("AWDISCORD_REASONING_BUDGET", "1024")
    agent = OpenAICompatAgent("http://127.0.0.1:8150/v1", model="aitherzeal-35b", priority="critical")
    payload: dict = {"model": "aitherzeal-35b", "messages": []}
    agent._apply_engine_hints(payload, stream=False)
    assert payload["reasoning_budget"] == 1024
    assert payload["reasoning_budget_tokens"] == 1024
    assert payload["metadata"]["effort"] == 4
    assert payload["metadata"]["priority"] == "critical"

    monkeypatch.setenv("AWDISCORD_STREAM_REASONING_BUDGET", "0")
    stream_payload: dict = {"model": "aitherzeal-35b", "messages": []}
    agent._apply_engine_hints(stream_payload, stream=True)
    assert stream_payload["reasoning_budget"] == 0
    assert stream_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert stream_payload["metadata"]["enable_thinking"] is False
