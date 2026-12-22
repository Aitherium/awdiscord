"""Regression tests for Qwen3.5/Qwen4 XML tool-call markup, tool-markup fallback, and stand-in labels."""
from __future__ import annotations

import json
from dataclasses import dataclass

from awdiscord.agent import (
    OpenAICompatAgent,
    has_tool_markup,
    parse_tool_markup,
    strip_tool_markup,
    with_standin_label,
)


@dataclass
class _StubTool:
    name: str
    description: str = "stub"

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        }

    def run(self, args: dict) -> str:
        return f"AitherZeal-35B is Aitherium's 1-bit ternary Qwen4 MoE model (query={args.get('query')})."


def test_qwen_xml_tool_call_parsed_and_stripped():
    raw = (
        "<tool_call>\n"
        "<function=first_party_lookup>\n"
        "<parameter=query>\n"
        "aitherzeal\n"
        "</parameter>\n"
        "</function>\n"
        "</tool_call>"
    )
    assert has_tool_markup(raw) is True
    assert strip_tool_markup(raw) == ""
    parsed = parse_tool_markup(raw, {"first_party_lookup"})
    assert len(parsed) == 1
    assert parsed[0]["function"]["name"] == "first_party_lookup"
    assert json.loads(parsed[0]["function"]["arguments"]) == {"query": "aitherzeal"}


def test_tool_loop_recovers_from_unoffered_tool_markup_without_crashing():
    agent = OpenAICompatAgent("http://127.0.0.1:8098/v1", model="bonsai2.5-27b-5090")
    replies = iter([
        {
            "content": (
                "<tool_call>\n"
                "<function=nonexistent_tool>\n"
                "<parameter=q>aitherzeal vs qwen4</parameter>\n"
                "</function>\n"
                "</tool_call>"
            )
        },
        {"content": "AitherZeal-35B is our ternary MoTE quantization of Qwen4-35B-A3B."},
    ])
    payloads: list[dict] = []

    def fake_complete(payload: dict) -> dict:
        payloads.append(payload)
        agent.last_route = {"requested": payload["model"], "served_by": payload["model"], "cross_model": False}
        return next(replies)

    agent._complete = fake_complete  # type: ignore[method-assign]
    ans = agent.ask("aitherzeal vs qwen4", tools=[_StubTool("first_party_lookup")])
    assert "AitherZeal-35B" in ans
    assert "The big model is busy" not in ans
    # Second call must have stripped tools so the model answers in plain words.
    assert len(payloads) == 2
    assert "tools" not in payloads[1]


def test_standin_label_not_added_for_bonsai25_or_aitherzeal_or_configured_model():
    for model in ("bonsai2.5-27b-5090", "aitherzeal-35b", "aitherzeal-35b-5090"):
        route = {"requested": model, "served_by": model, "cross_model": False}
        assert with_standin_label("Hello!", route) == "Hello!"

    # A genuine busy stand-in (bonsai-4b answering for bonsai2.5-27b-5090) STILL gets labeled!
    standin_route = {"requested": "bonsai-4b-5090", "served_by": "bonsai-4b-5090", "cross_model": False}
    labeled = with_standin_label("Hello!", standin_route, configured={"bonsai2.5-27b-5090"})
    assert "The big model is busy" in labeled
    assert "`bonsai-4b-5090`" in labeled
