"""Unit tests for awdiscord TrafficGate, Playground Queue gating, and /playground operator command."""
from __future__ import annotations

import unittest

from awdiscord.agent import CallableAgent
from awdiscord.brain import Brain
from awdiscord.dispatch import Dispatcher, commands
from awdiscord.traffic import TrafficGate, format_queue_reply, format_status_lines


def _fake_queued_payload():
    return {
        "ok": True,
        "allowed": False,
        "queued": True,
        "reason": "playground_queue",
        "bypass": False,
        "mode": "playground",
        "band": "viral",
        "public_queue_url": "https://app.aitherium.com/queue",
        "chat_room": "#commons",
        "lobby_room": "#lobby",
        "forums_url": "https://forums.aitherium.com",
        "message": "Okay, sure — you're in line! Hang out in live chat while your turn comes up.",
        "allowance": {"band": "viral", "max_tokens": 768, "rpm_per_visitor": 2},
        "ticket": {
            "ticket_id": "q_1796836000_abcd1234.sig",
            "status": "queued",
            "position": 3,
            "ahead": 2,
            "eta_s": 45,
            "active_seats": 2,
            "max_seats": 2,
        },
        "hardware": {
            "overall_pressure": 88.5,
            "nodes": [
                {"id": "rtx5090", "online": True, "active_slots": 6, "total_slots": 8, "batch1_decode_tps": 250.0},
                {"id": "dgx-spark", "online": True, "active_slots": 14, "total_slots": 16, "batch1_decode_tps": 120.0},
            ],
        },
    }


def _fake_meter_snapshot(mode: str = "auto_surge", pg: bool = False):
    return {
        "ok": True,
        "mode": mode,
        "band": "viral" if pg else "steady",
        "playground_active": pg,
        "overall_pressure": 86.0 if pg else 31.2,
        "queue": {"active_seats": 2 if pg else 0, "max_seats": 2 if pg else 12, "waiting_count": 4 if pg else 0},
        "traffic": {"rpm_1m": 42, "rps_10s": 0.9, "by_surface": {"discord:aither:mention": {"rpm_1m": 18, "hits_15m": 120}}},
        "host": {"cpu_pct": 44.0, "cpu_cores": 16, "load_1m": 3.2, "ram_used_gb": 48.0, "ram_total_gb": 78.5, "ram_pct": 61.1},
        "llm": {
            "scheduler_queued": 1,
            "nodes": [
                {"id": "rtx5090", "online": True, "active_slots": 2, "total_slots": 8, "batch1_decode_tps": 295.0, "gpu_util_pct": 72},
                {"id": "dgx-spark", "online": True, "active_slots": 1, "total_slots": 16, "batch1_decode_tps": 130.0, "gpu_util_pct": 40},
            ],
        },
    }


class TestDiscordTrafficGate(unittest.TestCase):
    def test_playground_queues_external_ask_and_mention_without_calling_llm(self):
        calls = []
        agent = CallableAgent(lambda prompt, **kw: (calls.append(prompt), "SHOULD_NOT_RUN")[1])
        transport_log = []

        def fake_transport(method, url, headers, body, timeout):
            transport_log.append((method, url, body))
            assert headers.get("X-Internal-Key") == "sec123"
            if body.get("is_privileged"):
                return {"ok": True, "allowed": True, "bypass": True, "reason": "privileged_bypass", "mode": "playground", "band": "viral"}
            return _fake_queued_payload()

        gate = TrafficGate("https://aitheros-genesis:8001", internal_secret="sec123", bot_name="aither", transport=fake_transport)
        disp = Dispatcher(agent, owners=("178326506513235968",), bot_name="aither", traffic=gate)

        # 1. External /ask -> queued immediately, LLM NOT called
        res = disp.handle({
            "type": 2,
            "guild_id": "1470279244113510466",
            "channel_id": "999",
            "member": {"user": {"id": "555555", "username": "viral_guest"}},
            "data": {"name": "ask", "options": [{"name": "question", "value": "hi aither"}]},
        })
        self.assertIsNone(res.deferred)
        content = res.response["data"]["content"]
        self.assertIn("you're in line", content)
        self.assertIn("#3", content)
        self.assertIn("https://app.aitherium.com/queue", content)
        self.assertIn("https://forums.aitherium.com", content)
        self.assertIn("RTX 5090", content)
        self.assertEqual(calls, [])

        # 2. External @mention -> queued immediately, LLM NOT called
        m_res = disp.chat(
            "555555", "1470279244113510466", "<@1> hey!", bot_id="1", channel="999", author_name="viral_guest",
        )
        self.assertIn("you're in line", m_res["content"])
        self.assertEqual(calls, [])

        # 3. Operator @mention -> bypasses queue and calls LLM directly!
        op_res = disp.chat(
            "178326506513235968", "1470279244113510466", "<@1> status check", bot_id="1", channel="999", author_name="david",
        )
        self.assertIn("SHOULD_NOT_RUN", op_res["content"])
        self.assertEqual(len(calls), 1)
        self.assertTrue(transport_log[-1][2]["is_privileged"])

    def test_byo_guild_model_bypasses_platform_queue(self):
        calls = []
        agent = CallableAgent(lambda prompt, **kw: (calls.append(prompt), "BYO_ANSWER")[1])
        byo_gate = TrafficGate(
            "https://aitheros-genesis:8001",
            transport=lambda *a, **kw: _fake_queued_payload(),
        )

        class _ByoResolver:
            def resolve(self, guild, user):
                return Brain("byo", agent, reason="guild_byo")

        disp = Dispatcher(agent, brains=_ByoResolver(), traffic=byo_gate)
        out = disp.chat("555555", "88888", "<@1> hello", bot_id="1", channel="999")
        self.assertEqual(out["content"], "BYO_ANSWER")
        self.assertEqual(len(calls), 1)

    def test_playground_slash_command_operator_only_and_status_lines(self):
        agent = CallableAgent(lambda prompt, **kw: "ok")
        state = {"pg": False}

        def fake_transport(method, url, headers, body, timeout):
            if url.endswith("/playground/on"):
                state["pg"] = True
                return {"ok": True, "playground_mode": True}
            if url.endswith("/playground/off"):
                state["pg"] = False
                return {"ok": True, "playground_mode": False}
            if url.endswith("/meter"):
                return _fake_meter_snapshot("playground" if state["pg"] else "auto_surge", state["pg"])
            return {"ok": True, "allowed": True}

        gate = TrafficGate("https://aitheros-genesis:8001", internal_secret="sec", transport=fake_transport)
        disp = Dispatcher(agent, owners=("178326506513235968",), traffic=gate)

        # Registered in slash command defs
        cmd_names = {c["name"] for c in commands()}
        self.assertIn("playground", cmd_names)

        # Non-operator refused fail-closed
        r_deny = disp.handle({
            "type": 2,
            "guild_id": "1470279244113510466",
            "member": {"user": {"id": "999999", "username": "stranger"}},
            "data": {"name": "playground", "options": [{"name": "action", "value": "on"}]},
        })
        self.assertIn("Only platform operators", r_deny.response["data"]["content"])
        self.assertFalse(state["pg"])

        # Operator toggles ON
        r_on = disp.handle({
            "type": 2,
            "guild_id": "1470279244113510466",
            "member": {"user": {"id": "178326506513235968", "username": "david"}},
            "data": {"name": "playground", "options": [{"name": "action", "value": "on"}]},
        })
        self.assertTrue(state["pg"])
        self.assertIn("ENGAGED", r_on.response["data"]["content"])
        self.assertIn("5090=2/8slots", r_on.response["data"]["content"])

        # /status includes live traffic + GPU lines
        r_st = disp.handle({
            "type": 2,
            "guild_id": "1470279244113510466",
            "member": {"user": {"id": "555555", "username": "guest"}},
            "data": {"name": "status"},
        })
        self.assertIn("mode=`playground`", r_st.response["data"]["content"])
        self.assertIn("5090=2/8slots 295t/s(b1)", r_st.response["data"]["content"])

        # Operator toggles OFF
        r_off = disp.handle({
            "type": 2,
            "guild_id": "1470279244113510466",
            "member": {"user": {"id": "178326506513235968", "username": "david"}},
            "data": {"name": "playground", "options": [{"name": "action", "value": "off"}]},
        })
        self.assertFalse(state["pg"])
        self.assertIn("auto_surge", r_off.response["data"]["content"])

    def test_fail_open_when_genesis_unreachable(self):
        def boom(*a, **kw):
            raise TimeoutError("simulated timeout")

        gate = TrafficGate("https://aitheros-genesis:8001", transport=boom)
        dec = gate.check("555555")
        self.assertTrue(dec.allowed)
        self.assertEqual(dec.reason, "traffic_gate_unreachable")

    def test_push_watcher_pings_queued_user_when_promoted(self):
        state = {"status": "queued"}
        sent = []

        def fake_transport(method, url, headers, body, timeout):
            if "/queue/ticket/" in url:
                return {
                    "ok": True,
                    "ticket": {
                        "ticket_id": "q_1796836000_push1234.sig",
                        "status": state["status"],
                        "lease_remaining_s": 180,
                    },
                }
            return {"ok": True, "allowed": True}

        gate = TrafficGate("https://aitheros-genesis:8001", internal_secret="sec", transport=fake_transport)
        ok = gate.watch_ticket(
            "q_1796836000_push1234.sig",
            "555555",
            "999888",
            lambda ch, uid, msg: sent.append((ch, uid, msg)),
            poll_interval_s=30.0,
        )
        self.assertTrue(ok)
        # Still queued -> no ping yet
        self.assertEqual(gate._poll_watched_once(), 0)
        self.assertEqual(sent, [])
        # Promoted to admitted -> proactive ping fires once and removes waiter
        state["status"] = "admitted"
        self.assertEqual(gate._poll_watched_once(), 1)
        self.assertEqual(len(sent), 1)
        ch, uid, msg = sent[0]
        self.assertEqual(ch, "999888")
        self.assertEqual(uid, "555555")
        self.assertIn("<@555555>", msg)
        self.assertIn("You're up!", msg)
        # Second sweep must NOT double-ping
        self.assertEqual(gate._poll_watched_once(), 0)
        self.assertEqual(len(sent), 1)

    def test_format_helpers(self):
        txt = format_queue_reply(_fake_queued_payload())
        self.assertIn("DGX Spark", txt)
        lines = format_status_lines(_fake_meter_snapshot("playground", True))
        self.assertTrue(any("surfaces: discord:aither:mention=18/m" in l for l in lines))


if __name__ == "__main__":
    unittest.main()
