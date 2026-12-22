import io
import json
import socket
import types
import urllib.error
import urllib.request

import pytest
from awdiscord import cli
from awdiscord.agent import AgentError, CallableAgent, EchoAgent, OpenAICompatAgent, load_personas
from awdiscord.approvals import ApprovalDesk, ApprovalError
from awdiscord.dispatch import (
    DEFERRED,
    EPHEMERAL,
    MESSAGE,
    MESSAGE_COMMAND,
    PONG,
    UPDATE,
    Dispatcher,
    commands,
)
from awdiscord.guard import TokenRefusedError, check_bot_token, require_bot_identity
from awdiscord.install import FORBIDDEN_PERMISSIONS, MINIMAL_PERMISSIONS, install_url
from awdiscord.ratelimit import RateLimiter
from awdiscord.rest import Rest
from awdiscord.webhook import WebhookError, post_webhook

FAKE = "A" * 24 + "." + "B" * 6 + "." + "C" * 27   # bot-token shaped, not a token


def _ask(question="hi", user="42", guild="g1", **extra):
    opts = [{"name": "question", "value": question}]
    opts += [{"name": k, "value": v} for k, v in extra.items()]
    return {"type": 2, "id": "1", "token": "t", "guild_id": guild,
            "member": {"user": {"id": user}}, "data": {"name": "ask", "options": opts}}


def test_self_test_passes():
    assert cli.main(["--self-test"]) == 0


# -- install link -----------------------------------------------------------------
def test_install_url_minimal_and_scoped():
    url = install_url(123456789012345678)
    assert url.startswith("https://discord.com/oauth2/authorize?")
    assert "client_id=123456789012345678" in url
    assert "scope=bot+applications.commands" in url
    assert f"permissions={MINIMAL_PERMISSIONS}" in url


@pytest.mark.parametrize("name", sorted(FORBIDDEN_PERMISSIONS))
def test_install_url_refuses_dangerous_bits(name):
    with pytest.raises(ValueError):
        install_url("1", permissions=MINIMAL_PERMISSIONS | FORBIDDEN_PERMISSIONS[name])


def test_install_url_rejects_non_numeric_id():
    with pytest.raises(ValueError):
        install_url("abc")


# -- bot tokens only ---------------------------------------------------------------
@pytest.mark.parametrize("bad", ["", None, "mfa." + "x" * 80, "Bearer " + FAKE, "short.token"])
def test_non_bot_tokens_refused(bad):
    with pytest.raises(TokenRefusedError):
        check_bot_token(bad)


def test_bot_prefix_stripped_and_value_never_echoed():
    assert check_bot_token("Bot " + FAKE) == FAKE
    with pytest.raises(TokenRefusedError) as exc:
        check_bot_token("mfa." + "secretvalue" * 8)
    assert "secretvalue" not in str(exc.value)


def test_user_account_refused_after_whoami():
    with pytest.raises(TokenRefusedError):
        require_bot_identity({"id": "1", "username": "someone"})
    assert require_bot_identity({"id": "1", "bot": True})["id"] == "1"


def test_rest_always_sends_bot_authorization():
    seen = {}

    class Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        seen["auth"] = req.get_header("Authorization")
        return Resp(json.dumps({"id": "9", "bot": True}).encode())

    me = Rest(FAKE, opener=opener).me()
    assert me["bot"] is True and seen["auth"] == "Bot " + FAKE


def test_rest_refuses_user_identity():
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    rest = Rest(FAKE, opener=lambda req, timeout: Resp(b'{"id": "9", "bot": false}'))
    with pytest.raises(TokenRefusedError):
        rest.me()


# -- rate limits -------------------------------------------------------------------
def test_rate_limit_scopes():
    now = [0.0]
    lim = RateLimiter(per_user=(2, 10.0), per_guild=(3, 10.0), global_=(100, 10.0),
                      clock=lambda: now[0])
    assert lim.check("a", "g").allowed and lim.check("a", "g").allowed
    v = lim.check("a", "g")
    assert not v.allowed and v.scope == "user" and v.retry_after > 0
    assert lim.check("b", "g").allowed
    v = lim.check("c", "g")
    assert not v.allowed and v.scope == "guild"
    now[0] += 10
    assert lim.check("a", "g").allowed


def test_refused_request_takes_no_tokens():
    lim = RateLimiter(per_user=(1, 100.0), per_guild=(1, 100.0), clock=lambda: 0.0)
    assert lim.check("a", "g").allowed
    assert not lim.check("b", "g").allowed      # guild empty
    assert lim.check("b", "other").allowed      # b's own bucket was not charged


# -- approvals ---------------------------------------------------------------------
def test_approval_round_trip_and_callback(tmp_path):
    hits = []

    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers["Content-Length"])
            hits.append((json.loads(self.rfile.read(n)), self.headers["X-Awdiscord-Signature"]))
            self.send_response(204)
            self.end_headers()

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    desk = ApprovalDesk(tmp_path, "k", ["42"])
    rec = desk.raise_card("Publish post", "body", callback_url=f"http://127.0.0.1:{srv.server_port}/cb",
                          meta={"campaign": "c1"})
    card = desk.card(rec)
    ids = [b["custom_id"] for b in card["components"][0]["components"]]
    assert all(len(i) <= 100 for i in ids)
    assert card["allowed_mentions"] == {"parse": []}
    d = desk.resolve(ids[0], "42")
    srv.shutdown()
    assert d.verdict == "approved" and d.callback == "delivered"
    assert hits[0][0]["approval_id"] == rec["id"] and hits[0][0]["meta"] == {"campaign": "c1"}
    decided = desk.decided_card(desk.get(rec["id"]))
    assert all(b["disabled"] for b in decided["components"][0]["components"])


def test_approval_forgery_and_operator(tmp_path):
    desk = ApprovalDesk(tmp_path, "k", ["42"])
    rec = desk.raise_card("t", "b")
    other = ApprovalDesk(tmp_path / "x", "different-secret", ["42"])
    with pytest.raises(ApprovalError):
        desk.resolve(other.custom_id(rec["id"], "approve"), "42")
    with pytest.raises(ApprovalError):
        desk.resolve(desk.custom_id(rec["id"], "approve"), "43")
    with pytest.raises(ApprovalError):
        desk.resolve(desk.custom_id("nope", "approve"), "42")
    assert desk.get(rec["id"])["status"] == "pending"


def test_approval_requires_secret_and_operator(tmp_path):
    with pytest.raises(ValueError):
        ApprovalDesk(tmp_path, "", ["1"])
    with pytest.raises(ValueError):
        ApprovalDesk(tmp_path, "k", [])


def test_approval_decided_once(tmp_path):
    desk = ApprovalDesk(tmp_path, "k", ["1", "2"])
    rec = desk.raise_card("t", "b")
    first = desk.resolve(desk.custom_id(rec["id"], "deny"), "1")
    second = desk.resolve(desk.custom_id(rec["id"], "approve"), "2")
    assert first.verdict == second.verdict == "denied" and second.already


# -- dispatcher --------------------------------------------------------------------
def test_ping():
    assert Dispatcher(EchoAgent()).handle({"type": 1}).response == {"type": PONG}


def test_ask_private_is_ephemeral_and_mentions_off():
    res = Dispatcher(EchoAgent()).handle(_ask(private=True))
    assert res.response == {"type": DEFERRED, "data": {"flags": EPHEMERAL}}
    out = res.deferred()
    assert out["allowed_mentions"] == {"parse": []} and out["content"] == "echo: hi"


def test_ask_clips_long_answers():
    res = Dispatcher(CallableAgent(lambda p: "x" * 5000)).handle(_ask())
    assert len(res.deferred()["content"]) <= 2000


def test_ask_agent_error_is_shown_not_raised():
    def boom(prompt):
        raise AgentError("model rejected the request (HTTP 400)")
    res = Dispatcher(CallableAgent(boom)).handle(_ask())
    assert "could not answer" in res.deferred()["content"]


def test_ask_rate_limited():
    d = Dispatcher(EchoAgent(), RateLimiter(per_user=(1, 600.0)))
    assert d.handle(_ask()).response["type"] == DEFERRED
    limited = d.handle(_ask())
    assert limited.response["type"] == MESSAGE and limited.response["data"]["flags"] == EPHEMERAL


def test_share_needs_an_answer_first():
    d = Dispatcher(EchoAgent())
    share = {**_ask(), "data": {"name": "share"}}
    assert "Nothing to share" in d.handle(share).response["data"]["content"]
    d.handle(_ask("what is up")).deferred()
    out = d.handle(share).response
    assert "flags" not in out["data"] and "echo: what is up" in out["data"]["content"]


def test_status_is_private():
    out = Dispatcher(EchoAgent()).handle({"type": 2, "user": {"id": "1"},
                                          "data": {"name": "status"}}).response
    assert out["data"]["flags"] == EPHEMERAL and "echo - ok" in out["data"]["content"]


def test_foreign_button_ignored(tmp_path):
    d = Dispatcher(EchoAgent(), desk=ApprovalDesk(tmp_path, "k", ["1"]))
    res = d.handle({"type": 3, "user": {"id": "1"}, "data": {"custom_id": "other:thing"}})
    assert res.response["data"]["flags"] == EPHEMERAL


def test_button_press_updates_card(tmp_path):
    desk = ApprovalDesk(tmp_path, "k", ["1"])
    rec = desk.raise_card("t", "b")
    d = Dispatcher(EchoAgent(), desk=desk)
    res = d.handle({"type": 3, "member": {"user": {"id": "1"}},
                    "data": {"custom_id": desk.custom_id(rec["id"], "approve")}})
    assert res.response["type"] == UPDATE and res.log["approval"] == "approved"
    refused = d.handle({"type": 3, "member": {"user": {"id": "2"}},
                        "data": {"custom_id": desk.custom_id(rec["id"], "deny")}})
    assert refused.response["type"] == MESSAGE and desk.get(rec["id"])["status"] == "approved"


def test_commands_shape():
    cmds = commands(["aither", "lyra"])
    assert [c["name"] for c in cmds] == ["ask", "share", "settings", "command-role", "status",
                                         "playground", "model", "selfhost", "artifact",
                                         "aither-ignore", "aither-unignore",
                                         "Ask Aither about this",
                                         "Aither: investigate", "Aither: fix this",
                                         "aitherium", "link"]
    persona = [o for o in cmds[0]["options"] if o["name"] == "persona"][0]
    assert [c["value"] for c in persona["choices"]] == ["aither", "lyra"]
    # A message context-menu command takes a name and a type ONLY: Discord
    # rejects a description or options on type 3.
    for cmd in cmds[11:14]:
        assert cmd["type"] == MESSAGE_COMMAND
        assert set(cmd) == {"name", "type"}


# -- agents ------------------------------------------------------------------------
def test_personas_loaded_from_both_layouts(tmp_path):
    (tmp_path / "Lyra").mkdir()
    (tmp_path / "Lyra" / "SOUL.md").write_text("I am Lyra.")
    (tmp_path / "vera.md").write_text("I am Vera.")
    (tmp_path / "empty.md").write_text("  ")
    assert load_personas(tmp_path) == {"lyra": "I am Lyra.", "vera": "I am Vera."}
    assert load_personas(tmp_path / "missing") == {}


def test_openai_compat_sends_persona_system_prompt(monkeypatch):
    sent = {}

    class Resp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout, context=None):
        sent.update(json.loads(req.data))
        return Resp(json.dumps({"choices": [{"message": {"content": " hello "}}]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    agent = OpenAICompatAgent("http://x/v1", model="m", personas={"lyra": "I am Lyra."})
    assert agent.ask("hi", persona="Lyra") == "hello"
    assert sent["messages"][0]["role"] == "system"
    system = sent["messages"][0]["content"]
    assert system.startswith("Ground rules for this chat:")
    assert "I am Lyra." in system
    assert "Never invent specifics" in system
    assert "Never mark a check as passed" in system
    assert "never offer to" in system
    # 2026-11-02: a customer asked for their own bot by name on a new PC and was asked what
    # that meant; the rules now make searching the FIRST move, asking the second.
    assert "SEARCH BEFORE YOU ASK" in system
    assert system.index("SEARCH BEFORE YOU ASK") < system.index("ask one short question")
    assert "\n\nToday is " in system


def test_openai_compat_unreachable_is_agent_error(monkeypatch):
    import awdiscord.agent as _agent_mod
    monkeypatch.setattr(_agent_mod, "RETRY_DELAYS", ())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    agent = OpenAICompatAgent(f"http://127.0.0.1:{port}/v1", timeout=2)
    with pytest.raises(AgentError):
        agent.ask("hi")


# -- webhook -----------------------------------------------------------------------
@pytest.mark.parametrize("url", ["http://discord.com/api/webhooks/1/x",
                                 "https://evil.example/api/webhooks/1/x",
                                 "https://discord.com/api/channels/1"])
def test_webhook_refuses_non_discord(url):
    with pytest.raises(WebhookError):
        post_webhook(url, "hi")


# -- gateway inbox -----------------------------------------------------------------
def test_inbox_requires_bearer_and_raises_cards(tmp_path):
    from awdiscord.gateway import Bot, _raw_interaction

    desk = ApprovalDesk(tmp_path, "k", ["42"])
    bot = Bot(FAKE, EchoAgent(), app_id="1", desk=desk, approval_channel="c9",
              inbox_port=0, inbox_token="tok")
    posted = []
    bot.rest = types.SimpleNamespace(
        create_message=lambda ch, payload: posted.append((ch, payload)) or {"id": "m1"})
    bot._start_inbox()
    url = f"http://127.0.0.1:{bot.inbox_port}/approvals"
    req = urllib.request.Request(url, data=b'{"title":"t"}', method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    assert exc.value.code == 401
    req = urllib.request.Request(url, data=b'{"title":"t","body":"b"}', method="POST",
                                 headers={"Authorization": "Bearer tok"})
    out = json.loads(urllib.request.urlopen(req, timeout=5).read())
    assert out["messages"] == ["m1"] and posted[0][0] == "c9"
    assert desk.get(out["id"])["status"] == "pending"
    bot.inbox_server.shutdown()

    fake = types.SimpleNamespace(user=types.SimpleNamespace(id=42), id=7, token="tk",
                                 type=types.SimpleNamespace(value=2), data={"name": "ask"},
                                 channel_id=5, guild_id=None)
    raw = _raw_interaction(fake)
    assert raw["user"] == {"id": "42"} and "member" not in raw


# -- attachments: images, video, text ------------------------------------------
class _SeeingAgent:
    name = "seeing"
    sees_images = True

    def __init__(self):
        self.calls = []

    def ask(self, prompt, *, persona=None, user="", images=None):
        self.calls.append((prompt, images))
        return f"saw {len(images or [])}"


def _png_bytes():
    import struct
    import zlib

    def ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    raw = b"".join(b"\x00" + b"\xdc\x14\x14" * 8 for _ in range(8))
    return (b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b""))


def test_attachment_only_message_is_answered_not_greeted():
    from awdiscord.media import prepare
    agent = _SeeingAgent()
    d = Dispatcher(agent)
    d.media_reader = lambda atts: prepare(atts, fetch=lambda url, limit: _png_bytes(),
                                          ffmpeg=None)
    out = d.chat("1", None, "", attachments=[
        {"filename": "shot.png", "url": "https://cdn/x.png", "content_type": "image/png",
         "size": 100}])
    assert out["content"] == "saw 1"                       # not "Hi - ask me anything"
    prompt, images = agent.calls[0]
    assert "What's in this image" in prompt and "shot.png" in prompt
    assert images[0].startswith("data:image/png;base64,")


def test_empty_message_without_attachments_still_greets():
    assert "ask me anything" in Dispatcher(_SeeingAgent()).chat("1", None, "")["content"]


def test_video_without_ffmpeg_uses_first_frame_and_says_so():
    from awdiscord.media import prepare
    seen = []

    def fetch(url, limit):
        seen.append(url)
        return b"\xff\xd8\xff\xe0jpeg"
    m = prepare([{"filename": "clip.mp4", "url": "https://cdn/c.mp4",
                  "proxy_url": "https://media/c.mp4?ex=1", "content_type": "video/mp4",
                  "size": 5_000_000}], fetch=fetch, ffmpeg=None)
    assert seen == ["https://media/c.mp4?ex=1&format=jpeg"]
    assert len(m.images) == 1 and "first frame" in m.notes[0]
    assert "video" in m.default_question().lower()


def test_text_file_inlined_and_unknown_file_named_never_raises():
    from awdiscord.media import prepare

    def fetch(url, limit):
        if "boom" in url:
            raise OSError("cdn down")
        return b"print('hi')"
    m = prepare([{"filename": "a.py", "url": "u1", "content_type": "text/x-python"},
                 {"filename": "b.zip", "url": "u2", "content_type": "application/zip",
                  "size": 2048},
                 {"filename": "c.png", "url": "boom", "content_type": "image/png"}],
                fetch=fetch, ffmpeg=None)
    assert m.images == [] and "print('hi')" in m.prompt("q")
    assert any("b.zip" in n and "not readable" in n for n in m.notes)
    assert any("c.png" in n and "could not be read" in n for n in m.notes)


def test_openai_agent_sends_images_to_vision_models_in_order():
    agent = OpenAICompatAgent("http://x/v1", model="text-only",
                              vision_models=["gemma4-12b", "bonsai2-27b"])
    tried = []

    def complete(payload):
        tried.append(payload["model"])
        if payload["model"] == "gemma4-12b":
            raise AgentError("the agent answered HTTP 502")
        content = payload["messages"][-1]["content"]
        assert content[1]["image_url"]["url"] == "data:image/png;base64,AA"
        return {"content": "red"}
    agent._complete = complete
    assert agent.ask("colour?", images=["data:image/png;base64,AA"]) == "red"
    assert tried == ["gemma4-12b", "bonsai2-27b"]
    tried.clear()
    agent._complete = lambda p: tried.append(p["model"]) or {"content": "ok"}
    agent.ask("plain")
    assert tried == ["text-only"]


def test_openai_agent_sends_priority_only_when_configured(monkeypatch):
    sent = []
    plain = OpenAICompatAgent("http://x/v1", model="m")
    plain._complete = lambda p: sent.append(p) or {"content": "ok"}
    plain.ask("hi")
    assert "metadata" not in sent[-1]  # strict backends never see the field

    monkeypatch.setenv("AWDISCORD_AGENT_URL", "http://x/v1")
    monkeypatch.setenv("AWDISCORD_AGENT_PRIORITY", " USER ")
    agent = OpenAICompatAgent.from_env()
    agent._complete = lambda p: sent.append(p) or {"content": "ok"}
    agent.ask("hi")
    assert sent[-1]["metadata"] == {"priority": "user", "source": "chat:awdiscord"}


def test_ask_command_has_file_option_and_reads_it():
    from awdiscord.media import Media
    opts = {o["name"]: o for o in commands()[0]["options"]}
    assert opts["file"]["type"] == 11
    agent = _SeeingAgent()
    d = Dispatcher(agent)
    d.media_reader = lambda atts: Media(images=["data:image/jpeg;base64,AA"],
                                        notes=[f"image {atts[0]['filename']}"])
    it = {"type": 2, "id": "i", "token": "t", "member": {"user": {"id": "9"}},
          "data": {"name": "ask", "options": [{"name": "question", "value": "what?"},
                                              {"name": "file", "value": "77"}],
                   "resolved": {"attachments": {"77": {"filename": "p.jpg", "url": "u"}}}}}
    res = d.handle(it)
    assert res.deferred()["content"] == "saw 1"
    assert "p.jpg" in agent.calls[0][0]


def test_agent_that_cannot_see_gets_a_vision_description():
    from awdiscord.agent import GenesisAgent
    from awdiscord.media import Media

    class Blind:
        name = "blind"
        sees_images = False

        def __init__(self):
            self.prompts = []

        def ask(self, prompt, *, persona=None, user="", images=None):
            assert images is None
            self.prompts.append(prompt)
            return "ok"
    seer, blind = _SeeingAgent(), Blind()
    d = Dispatcher(seer, owner_agent=blind, owners=["7"])
    d.media_reader = lambda atts: Media(images=["data:image/jpeg;base64,AA"],
                                        notes=["video clip.mp4"])
    assert d.chat("7", None, "", attachments=[{"filename": "clip.mp4"}])["content"] == "ok"
    assert "What happens in this video" in seer.calls[0][0] and seer.calls[0][1]
    assert "described by a vision model:\nsaw 1" in blind.prompts[0]
    assert GenesisAgent.sees_images is False and OpenAICompatAgent.sees_images is True
    assert GenesisAgent.sees_images is False and OpenAICompatAgent.sees_images is True


def test_long_answer_splits_instead_of_truncating():
    from awdiscord.dispatch import reply_parts, split_message
    para = ("word " * 300).strip()
    text = "\n\n".join([para] * 5) + "\n```py\n" + "x = 1\n" * 300 + "```"
    parts = split_message(text)
    assert len(parts) > 1 and all(len(p) <= 2000 for p in parts)
    assert not any("(truncated)" in p for p in parts)
    assert all(p.count("```") % 2 == 0 for p in parts)
    joined = " ".join(parts).replace("```", "")
    assert joined.count("word") == 1500
    out = reply_parts(text)
    assert out["content"] == parts[0] and out["continuation"] == parts[1:]
    assert "continuation" not in reply_parts("short")


def test_replies_never_show_host_paths():
    from awdiscord.dispatch import reply_parts, scrub_host_paths
    text = (r"Saved to C:\Projects\out\logo.png and D:/renders/a b.mp4, "
            "mounted at /mnt/c/Data/Library/x.json and /home/someone/.cache/key; "
            "see https://aitherium.com/mnt/c/page and /root/secret.txt")
    out = scrub_host_paths(text)
    for leak in ("C:\\", "D:/", "/mnt/c/", "/home/someone", "/root/"):
        assert leak not in out.replace("https://aitherium.com/mnt/c/page", "")
    assert "logo.png" in out and "x.json" in out
    assert "https://aitherium.com/mnt/c/page" in out
    assert "C:\\" not in reply_parts(text)["content"]


# A transient backend blip (502/503/504, refused connection) is retried with backoff
# instead of dropping the member's question (2026-11-02: two "could not answer: HTTP
# 502" replies during a rolling Genesis restart).

class _Resp:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def _http_error(code):
    return urllib.error.HTTPError("http://x", code, "bad", {}, None)


def test_urlopen_json_retries_a_502_then_answers(monkeypatch):
    from awdiscord import agent as ag
    calls, slept = [], []

    def fake(req, timeout=None, context=None):
        calls.append(1)
        if len(calls) < 3:
            raise _http_error(502)
        return _Resp(b'{"ok": 1}')
    monkeypatch.setattr(ag.urllib.request, "urlopen", fake)
    out = ag.urlopen_json(object(), timeout=1, context=None, who="the agent",
                          sleep=slept.append)
    assert out == {"ok": 1} and len(calls) == 3 and slept == [3.0, 10.0]


def test_urlopen_json_gives_up_after_the_last_retry(monkeypatch):
    from awdiscord import agent as ag
    calls, slept = [], []

    def fake(req, timeout=None, context=None):
        calls.append(1)
        raise _http_error(503)
    monkeypatch.setattr(ag.urllib.request, "urlopen", fake)
    with pytest.raises(ag.AgentError, match="restarting or busy"):
        ag.urlopen_json(object(), timeout=1, context=None, who="the agent",
                        sleep=slept.append)
    assert len(calls) == 1 + len(ag.RETRY_DELAYS) and slept == list(ag.RETRY_DELAYS)


def test_urlopen_json_never_retries_a_client_error(monkeypatch):
    from awdiscord import agent as ag
    calls = []

    def fake(req, timeout=None, context=None):
        calls.append(1)
        raise _http_error(400)
    monkeypatch.setattr(ag.urllib.request, "urlopen", fake)
    with pytest.raises(ag.AgentError, match="HTTP 400"):
        ag.urlopen_json(object(), timeout=1, context=None, who="the agent",
                        sleep=lambda s: None)
    assert len(calls) == 1


def test_urlopen_json_retries_a_refused_connection(monkeypatch):
    from awdiscord import agent as ag
    calls = []

    def fake(req, timeout=None, context=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        return _Resp(b'{"ok": 2}')
    monkeypatch.setattr(ag.urllib.request, "urlopen", fake)
    assert ag.urlopen_json(object(), timeout=1, context=None, who="the agent",
                           sleep=lambda s: None) == {"ok": 2}


def test_5xx_after_retries_reads_as_words_not_a_status_code():
    from awdiscord.agent import _http_error
    exc = _http_error("the agent", 502)
    assert "HTTP" not in str(exc) and "restarting or busy" in str(exc)
    assert exc.status == 502
    assert "HTTP 401" in str(_http_error("the agent", 401))
