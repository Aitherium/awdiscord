"""Hardening tests for awdiscord REST, approvals, webhooks, rate limits, brain, and gateway."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from awdiscord.approvals import ApprovalDesk
from awdiscord.brain import GenesisInferenceClient, HostedLookupError
from awdiscord.gateway import Bot
from awdiscord.ratelimit import RateLimiter
from awdiscord.rest import Rest, RestError
from awdiscord.webhook import WebhookError, post_webhook

BOT_TOKEN = "a" * 24 + "." + "G" * 6 + "." + "x" * 38


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_rest_429_parses_long_json_body_and_clamps_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr("awdiscord.rest.time.sleep", sleeps.append)
    calls = {"n": 0}
    long_429 = json.dumps({
        "message": "rate limited " + ("x" * 400),
        "retry_after": 0.25,
    }).encode("utf-8")

    def fake_open(req, timeout=20.0):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {}, io.BytesIO(long_429)
            )
        return _Resp(b'{"id": "ok"}')

    r = Rest(BOT_TOKEN, opener=fake_open)
    assert r.request("GET", "/users/@me") == {"id": "ok"}
    assert sleeps == [0.25]


def test_rest_invalid_json_raises_rest_error_and_upload_sanitizes_ctype():
    seen = []

    def fake_open(req, timeout=20.0):
        seen.append(req.data)
        if req.method == "GET":
            return _Resp(b"<html>not json</html>")
        return _Resp(b'{"id": "m1"}')

    r = Rest(BOT_TOKEN, opener=fake_open)
    with pytest.raises(RestError, match="invalid JSON"):
        r.request("GET", "/users/@me")

    r.upload("123", "a.txt", b"hi", content_type="text/plain\r\nX-Injected: yes")
    assert b"\r\nX-Injected: yes" not in seen[-1]


def test_approval_desk_refuses_non_http_callback_url(tmp_path):
    desk = ApprovalDesk(tmp_path, secret="secret-key-1234", operators={"42"})
    with pytest.raises(ValueError, match="http:// or https://"):
        desk.raise_card("t", "b", callback_url="file:///etc/passwd")

    rec = desk.raise_card("t", "b")
    rec["callback_url"] = "file:///etc/passwd"
    assert desk._deliver(rec, SimpleNamespace()) == "failed: callback_url must use http:// or https://"


def test_webhook_strips_fragment_retries_429_and_wraps_bad_json(monkeypatch):
    sleeps = []
    monkeypatch.setattr("awdiscord.webhook.time.sleep", sleeps.append)
    seen_urls = []

    def fake_urlopen(req, timeout=15.0):
        seen_urls.append(req.full_url)
        if len(seen_urls) == 1:
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many", {"Retry-After": "0.1"}, io.BytesIO(b"")
            )
        return _Resp(b'{"id": "wh1"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = post_webhook("https://discord.com/api/webhooks/1/tok#frag", "hello")
    assert out == {"id": "wh1"}
    assert seen_urls[0] == "https://discord.com/api/webhooks/1/tok?wait=true"
    assert sleeps == [0.1]

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=15.0: _Resp(b"not-json"))
    with pytest.raises(WebhookError, match="invalid JSON"):
        post_webhook("https://discord.com/api/webhooks/1/tok", "hello")


def test_ratelimit_validates_positive_limits_and_prunes_stale_buckets():
    with pytest.raises(ValueError, match="positive"):
        RateLimiter(per_user=(0, 60.0))

    now = [0.0]
    rl = RateLimiter(per_user=(5, 10.0), per_guild=(5000, 10.0), global_=(10000, 10.0),
                     clock=lambda: now[0])
    for i in range(4100):
        assert rl.check(f"u{i}").allowed
    assert len(rl._buckets) > 4096
    now[0] = 20.0
    assert rl.check("fresh").allowed
    assert len(rl._buckets) <= 4


def test_genesis_inference_client_rejects_non_http_scheme():
    with pytest.raises(HostedLookupError, match="http"):
        GenesisInferenceClient("file:///etc/passwd")


def test_sync_guild_commands_is_safe_when_host_lacks_command_defs():
    bot = Bot.__new__(Bot)
    bot.host = SimpleNamespace()
    bot.app_id = "999"
    assert bot.sync_guild_commands("12345") == 0
