"""awdiscord on the command line.

    awdiscord setup                                token -> app profile, model, commands, link
    awdiscord install-url --app-id 123             the link a server admin clicks
    awdiscord manage-link --guild ID               the elevated (never admin) setup grant
    awdiscord whoami                               prove the token is a bot
    awdiscord register [--guild ID]                publish core + plugin commands
    awdiscord run [--echo]                         the bot (needs awdiscord[gateway])
    awdiscord plugins                              what loads here, and what failed
    awdiscord new-plugin NAME                      scaffold a plugin
    awdiscord pack install|list|remove ...         plugin packs and awdk agent packs
    awdiscord post --channel ID "text"             post as the bot
    awdiscord post --channel ID --file msg.md      ... the text from a file ("-" = stdin)
    awdiscord artifact page.html [--channel ID]    an HTML page as a native Discord embed
    awdiscord webhook URL "text"                   post through a channel webhook
    awdiscord approval "title" "body"              raise a card via a running bot's inbox
    awdiscord doctor
    awdiscord --self-test                          prove the rails hold, offline

Configuration is environment: DISCORD_BOT_TOKEN (or AWDISCORD_TOKEN),
AWDISCORD_AGENT_URL, AWDISCORD_OPERATORS, AWDISCORD_APPROVAL_SECRET, ...
`setup` saves them to ~/.awdiscord/awdiscord.env; a real env var always wins.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.request


def _token() -> str:
    return os.getenv("AWDISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or ""


def cmd_install_url(args) -> int:
    from awdiscord.install import install_url
    app_id = args.app_id or os.getenv("AWDISCORD_APP_ID") or os.getenv("DISCORD_APP_ID")
    if not app_id and _token():
        from awdiscord.rest import Rest
        app_id = Rest(_token()).application()["id"]
    if not app_id:
        print("give --app-id, or set DISCORD_APP_ID / DISCORD_BOT_TOKEN")
        return 1
    try:
        print(install_url(app_id, guild_id=args.guild))
    except ValueError as exc:
        print(f"refused: {exc}")
        return 1
    return 0


def cmd_manage_link(args) -> int:
    """The second OAuth link: layout-building bits, bound to one known guild."""
    from awdiscord.install import manage_url
    app_id = args.app_id or os.getenv("AWDISCORD_APP_ID") or os.getenv("DISCORD_APP_ID")
    if not app_id and _token():
        from awdiscord.rest import Rest
        app_id = Rest(_token()).application()["id"]
    if not app_id:
        print("give --app-id, or set DISCORD_APP_ID / DISCORD_BOT_TOKEN")
        return 1
    try:
        print(manage_url(app_id, args.guild))
    except ValueError as exc:
        print(f"refused: {exc}")
        return 1
    return 0


def cmd_setup_link(args) -> int:
    """The elevated link that works for ANY server: what a public page offers."""
    from awdiscord.install import setup_install_url
    app_id = args.app_id or os.getenv("AWDISCORD_APP_ID") or os.getenv("DISCORD_APP_ID")
    if not app_id and _token():
        from awdiscord.rest import Rest
        app_id = Rest(_token()).application()["id"]
    if not app_id:
        print("give --app-id, or set DISCORD_APP_ID / DISCORD_BOT_TOKEN")
        return 1
    try:
        print(setup_install_url(app_id))
    except ValueError as exc:
        print(f"refused: {exc}")
        return 1
    return 0


def cmd_whoami(args) -> int:
    from awdiscord.guard import TokenRefusedError
    from awdiscord.rest import Rest, RestError
    try:
        rest = Rest(_token())
        me = rest.me()
        guilds = rest.guilds()
    except (TokenRefusedError, RestError) as exc:
        print(f"refused: {exc}")
        return 1
    print(json.dumps({"bot": True, "username": me.get("username"), "id": me["id"],
                      "guilds": len(guilds)}, indent=2))
    return 0


def cmd_register(args) -> int:
    from awdiscord.agent import load_personas
    from awdiscord.dispatch import commands
    from awdiscord.rest import Rest
    rest = Rest(_token())
    rest.me()
    app_id = os.getenv("AWDISCORD_APP_ID") or os.getenv("DISCORD_APP_ID") \
        or rest.application()["id"]
    personas = sorted(load_personas(os.getenv("AWDISCORD_PERSONAS_DIR", "")))
    # Same set `run` registers: a register without the plugins would delete
    # their commands from Discord until the next restart.
    host = None if os.getenv("AWDISCORD_NO_PLUGINS") in ("1", "true", "yes") else _host()
    out = rest.put_commands(app_id, commands(personas, host=host), guild_id=args.guild)
    print("registered: " + ", ".join(c["name"] for c in out))
    return 0


def _host():
    from awdiscord.plugins import build_host
    from awdiscord.store import GuildStore
    only = [p for p in os.getenv("AWDISCORD_PLUGINS", "").replace(" ", "").split(",") if p]
    return build_host(GuildStore(":memory:"), only=only or None)


def cmd_plugins(args) -> int:
    """List loaded plugins, or install/search/remove packs from the signed registry."""
    action = getattr(args, "plugins_action", None)
    if action == "install":
        from awdiscord import packs
        from awdiscord.plugins import PluginError
        target = getattr(args, "target", None)
        if not target:
            print("plugins install needs <org>/<pack> or a local path")
            return 2
        store = None
        if getattr(args, "guild", None):
            from awdiscord.store import GuildStore
            store = GuildStore()
        try:
            out = packs.install(
                target,
                force=bool(getattr(args, "force", False)),
                registry_url=getattr(args, "registry_url", None),
                public_key_hex=getattr(args, "public_key", None),
                allow_community=bool(getattr(args, "allow_community", False)),
                guild_id=getattr(args, "guild", None),
                store=store,
            )
        except PluginError as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"FAIL  {exc}")
            return 1
        if getattr(args, "json", False):
            print(json.dumps({"ok": True, **out}, indent=2))
            return 0
        sig_note = f", awseal verified ({out['sha256'][:16]}...)" if out.get("signature") == "verified" else ""
        print(f"installed {out['name']} {out['version']} ({out['kind']}{sig_note}) -> {out['path']}")
        print(f"commands: /{' /'.join(out['commands'])}")
        print(f"next: restart the bot (or `awdiscord register`), "
              f"then /plugins enable {out['name']}")
        return 0
    if action == "search":
        from awdiscord.registry import RegistryError, search_registry
        query = getattr(args, "target", None) or ""
        try:
            hits = search_registry(
                query,
                url=getattr(args, "registry_url", None),
                public_key_hex=getattr(args, "public_key", None),
            )
        except RegistryError as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": exc.message, "code": exc.code}, indent=2))
            else:
                print(f"FAIL  {exc.message}")
            return 1
        if getattr(args, "json", False):
            print(json.dumps({"ok": True, "query": query, "count": len(hits), "packs": hits}, indent=2))
            return 0
        for p in hits:
            print(f"{p['slug']:<32} {p.get('version', '?'):<8} {p.get('license', '?'):<12} {p.get('summary', '')[:60]}")
        return 0
    if action == "remove":
        from awdiscord import packs
        from awdiscord.plugins import PluginError
        target = getattr(args, "target", None)
        if not target:
            print("plugins remove needs a plugin name")
            return 2
        try:
            removed = packs.remove(target)
        except PluginError as exc:
            print(f"FAIL  {exc}")
            return 1
        print(f"removed {removed}")
        return 0

    host = _host()
    rows = [{"name": p.name, "version": p.version, "source": p.source,
             "default": "always" if p.always_on else ("on" if p.default_enabled else "off"),
             "commands": [c.name for c in p.commands]} for p in host.plugins.values()]
    if args.json:
        print(json.dumps({"plugins": rows, "errors": host.errors}, indent=2))
    else:
        for row in rows:
            print(f"{row['name']:<14} {row['version']:<8} {row['default']:<7} "
                  f"/{' /'.join(row['commands'])}   ({row['source']})")
        for src, err in sorted(host.errors.items()):
            print(f"FAILED  {src}: {err}")
    return 1 if host.errors else 0


_PLUGIN_TEMPLATE = '''"""{name} - an awdiscord plugin."""
from awdiscord.plugins import Command, Option, Plugin


def hello(ctx):
    count = int(ctx.store.get("count", 0)) + 1
    ctx.store.set("count", count)
    return ctx.reply(f"hello <@{{ctx.user}}> - said {{count}} time(s) in this server")


def ask(ctx):
    question = ctx.opt("question")
    return ctx.defer(lambda: ctx.agent.ask(question, user=ctx.user))


PLUGIN = Plugin(
    name="{name}",
    version="0.1.0",
    description="Describe what {name} does",
    persona="",          # added to the agent's system prompt where this plugin is on
    commands=[
        Command("{name}", "{name} commands", subcommands=[
            Command("hello", "Say hello", hello),
            Command("ask", "Ask the agent", ask,
                    options=[Option("question", "Your question", required=True)]),
        ]),
    ],
)
'''


def cmd_new_plugin(args) -> int:
    import re
    from pathlib import Path

    from awdiscord.plugins import plugin_dirs
    name = args.name.lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", name):
        print("name: lowercase letters, digits, - or _, 2-31 chars")
        return 1
    target = Path(args.dir) if args.dir else plugin_dirs()[-1]
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{name.replace('-', '_')}.py"
    if path.exists():
        print(f"exists: {path}")
        return 1
    path.write_text(_PLUGIN_TEMPLATE.format(name=name), encoding="utf-8")
    print(f"wrote {path}")
    print("next: awdiscord plugins   (check it loads)")
    print(f"      awdiscord register  (publish its commands), then /plugins enable {name}")
    return 0


def _wrap_harness_agent(agent, env=None):
    """Wrap the primary agent in ``HarnessAwareAgent`` when harness routing is enabled.

    Active when ``AWDISCORD_HARNESS_URL`` is set and ``AWDISCORD_HARNESS_AUTOROUTE``
    is not explicitly disabled (``0``/``false``/``no``/``off``). Fails open to the
    direct primary agent on missing config or any construction error.
    """
    if agent is None:
        return None
    e = os.environ if env is None else env
    if not str(e.get("AWDISCORD_HARNESS_URL") or "").strip():
        return agent
    autoroute = str(e.get("AWDISCORD_HARNESS_AUTOROUTE", "1") or "").strip().lower()
    if autoroute in ("0", "false", "no", "off"):
        return agent
    try:
        from awdiscord.harness_bridge import HarnessAwareAgent, HarnessBridge

        if isinstance(agent, HarnessAwareAgent):
            return agent
        bridge = HarnessBridge.from_env(e)
        if bridge is None:
            return agent
        raw_owners = str(e.get("AWDISCORD_OWNERS") or e.get("AWDISCORD_OPERATORS") or "")
        owners = {o for o in raw_owners.replace(" ", "").split(",") if o}
        return HarnessAwareAgent(agent, bridge, owners=owners)
    except Exception:  # noqa: BLE001 - fail open to direct primary agent
        return agent


def cmd_run(args) -> int:
    from awdiscord.agent import A2AAgent, EchoAgent, OpenAICompatAgent
    from awdiscord.gateway import Bot
    if args.inbox_port:
        # Started by a supervisor (adk addon, awsh): it health-checks GET /health on
        # this port. The inbox needs a bearer; mint one once and keep it in the env file.
        os.environ["AWDISCORD_INBOX_PORT"] = str(args.inbox_port)
        if not os.getenv("AWDISCORD_INBOX_TOKEN"):
            import secrets

            from awdiscord.setup import write_env
            tok = secrets.token_hex(24)
            write_env({"AWDISCORD_INBOX_TOKEN": tok})
            os.environ["AWDISCORD_INBOX_TOKEN"] = tok
    if args.echo:
        agent = EchoAgent()
    else:
        agent = _wrap_harness_agent(A2AAgent.from_env() or OpenAICompatAgent.from_env())
    Bot.from_env(agent=agent).run()
    return 0


def post_text(text: str | None, file: str | None, stdin=None) -> str:
    """The message for ``post``: the argument, or ``--file PATH`` (``-`` = stdin; a
    bare ``-`` argument reads stdin too). A file or stdin passes markdown verbatim:
    through ``podman exec sh -c "... \"text\""`` a shell runs every backtick span
    as a command and drops it (2026-11-15: `*-plan` and `/roadmap` vanished from a
    live post). Raises ValueError when there is no text, or both are given."""
    if file and text not in (None, ""):
        raise ValueError("give the text OR --file, not both")
    src = file or (text if text == "-" else None)
    if src == "-":
        body = (stdin or sys.stdin).read()
    elif src:
        with open(src, encoding="utf-8") as fh:
            body = fh.read()
    else:
        body = text or ""
    body = body.rstrip("\n")
    if not body.strip():
        raise ValueError("nothing to post")
    return body


#: Discord's per-message limits for a bot in a guild without boosts: 10 files, 10 MiB total.
ATTACH_MAX_FILES = 10
ATTACH_MAX_BYTES = 10 * 1024 * 1024


def attach_files(paths: list[str] | None) -> list[tuple[str, bytes, str]]:
    """Read ``--attach`` paths into ``(filename, data, content_type)`` for a multipart post.

    Raises ValueError on too many files, a missing file, or more bytes than Discord takes,
    BEFORE anything is sent: a half-posted share is worse than a refused one."""
    import mimetypes
    paths = [p for p in (paths or []) if p]
    if len(paths) > ATTACH_MAX_FILES:
        raise ValueError(f"at most {ATTACH_MAX_FILES} attachments (got {len(paths)})")
    out: list[tuple[str, bytes, str]] = []
    total = 0
    for p in paths:
        if not os.path.isfile(p):
            raise ValueError(f"attachment not found: {p}")
        total += os.path.getsize(p)
    # Sized from the filesystem first, so a huge file is refused without being read.
    if total > ATTACH_MAX_BYTES:
        raise ValueError(f"attachments total {total} bytes; Discord takes {ATTACH_MAX_BYTES}")
    for p in paths:
        with open(p, "rb") as fh:
            data = fh.read()
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        out.append((os.path.basename(p), data, ctype))
    return out


def cmd_post(args) -> int:
    from awdiscord.rest import Rest
    try:
        text = post_text(args.text, args.file)
        files = attach_files(getattr(args, "attach", None))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rest = Rest(_token())
    if files:
        payload = {"content": text[:2000],
                   "attachments": [{"id": i, "filename": f[0]} for i, f in enumerate(files)]}
        msg = rest.request_files("POST", f"/channels/{args.channel}/messages", payload, files)
    else:
        msg = rest.create_message(args.channel, {"content": text[:2000]})
    print(json.dumps({"id": msg["id"], "channel_id": args.channel,
                      "attachments": [a.get("filename") for a in msg.get("attachments") or []]}))
    return 0


def cmd_wrapup(args) -> int:
    """A wrap-up DRY RUN: read the channel as the bot, ask the model, print it.

    Nothing is posted and nothing is tracked; the same engine as
    ``/aither wrapup now preview:True``.
    """
    from awdiscord import wrapup
    from awdiscord.agent import A2AAgent, OpenAICompatAgent
    from awdiscord.builtin.wrapup import make
    from awdiscord.rest import Rest
    rest = Rest(_token())
    chan = rest.request("GET", f"/channels/{args.channel}") or {}
    agent = None if args.no_model else (A2AAgent.from_env() or OpenAICompatAgent.from_env())
    try:
        w = make(rest, agent, guild=str(chan.get("guild_id") or ""), channel=args.channel,
                 user=args.user or "", since_text=args.since or "",
                 bot_id=str(rest.me().get("id") or ""), patience_s=args.patience,
                 on_read=lambda n: print(f"(read {n} messages)", file=sys.stderr),
                 on_wait=lambda: print("(model queue busy, waiting)", file=sys.stderr))
    except wrapup.WrapupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(w.to_dict(), indent=2) if args.json else wrapup.plain(w))
    return 0


def cmd_artifact(args) -> int:
    from awdiscord.artifact import (
        TITLE_MAX,
        ArtifactError,
        embed_size,
        parse_file,
        to_embed,
        to_markdown,
    )
    from awdiscord.artifacts import ArtifactIndex, ArtifactIndexError, record_for

    index = ArtifactIndex()

    if args.list or args.search is not None:
        try:
            records = index.find(args.search or "")
        except ArtifactIndexError as exc:
            print(f"error: {exc}")
            return 2
        if args.json:
            print(json.dumps([r.to_dict() for r in records], indent=2))
        else:
            for record in records:
                print(record.name)
        return 0

    if args.open:
        try:
            saved = index.get(args.open)
        except ArtifactIndexError as exc:
            print(f"error: {exc}")
            return 2
        if saved is None:
            print(f"error: no artifact named {args.open!r} in {index.path}")
            return 2
        args.path = args.path or saved.path

    if not args.path:
        print("error: give a path, or use --open, --list or --search")
        return 2

    try:
        art = parse_file(args.path)
    except ArtifactError as exc:
        print(f"error: {exc}")
        return 2

    embed = to_embed(art, source=os.path.basename(args.path))
    if args.title:
        embed["title"] = args.title[:TITLE_MAX]

    if args.save:
        try:
            record = record_for(args.path, title=embed["title"], name=args.name or "")
            index.save(record)
        except ArtifactIndexError as exc:
            print(f"error: {exc}")
            return 2
        if not args.channel:
            print(json.dumps({"saved": record.to_dict()}, indent=2))
            return 0

    if args.markdown:
        print(to_markdown(art))
        return 0
    if args.json or not args.channel:
        print(json.dumps({"embeds": [embed]}, indent=2))
        return 0
    from awdiscord.rest import Rest
    msg = Rest(_token()).create_message(args.channel, {"embeds": [embed]})
    print(json.dumps({"id": msg["id"], "channel_id": args.channel,
                      "embed_chars": embed_size(embed)}))
    return 0


def cmd_webhook(args) -> int:
    from awdiscord.webhook import WebhookError, post_webhook
    try:
        msg = post_webhook(args.url, args.text, username=args.username)
    except WebhookError as exc:
        print(f"error: {exc}")
        return 1
    print(json.dumps({"id": msg.get("id")}))
    return 0


def cmd_approval(args) -> int:
    url = os.getenv("AWDISCORD_INBOX_URL", "http://127.0.0.1:8371").rstrip("/")
    body = {"title": args.title, "body": args.body}
    if args.channel:
        body["channel_id"] = args.channel
    if args.callback:
        body["callback_url"] = args.callback
    req = urllib.request.Request(url + "/approvals", data=json.dumps(body).encode(),
                                 method="POST", headers={
                                     "Content-Type": "application/json",
                                     "Authorization": "Bearer " + os.getenv(
                                         "AWDISCORD_INBOX_TOKEN", "")})
    with urllib.request.urlopen(req, timeout=20) as resp:
        print(resp.read().decode())
    return 0


def cmd_doctor(args) -> int:
    from awdiscord import _doctor
    return _doctor.report()


def self_test() -> int:
    """Prove each rail can fail. Offline; exit 0 only if every check held."""
    from awdiscord.agent import EchoAgent
    from awdiscord.approvals import ApprovalDesk, ApprovalError
    from awdiscord.dispatch import DEFERRED, MESSAGE, UPDATE, Dispatcher
    from awdiscord.guard import TokenRefusedError, check_bot_token, require_bot_identity
    from awdiscord.install import (
        FORBIDDEN_PERMISSIONS,
        MANAGE_FORBIDDEN,
        MANAGE_PERMISSIONS,
        MINIMAL_PERMISSIONS,
        install_url,
        setup_install_url,
    )
    from awdiscord.ratelimit import RateLimiter

    failures = []

    def check(name, cond):
        print(("ok    " if cond else "FAIL  ") + name)
        if not cond:
            failures.append(name)

    def raises(exc, fn):
        try:
            fn()
        except exc:
            return True
        return False

    url = install_url("123456789012345678")
    check("install link asks bot + applications.commands",
          "scope=bot+applications.commands" in url)
    check("install link asks minimal permissions", f"permissions={MINIMAL_PERMISSIONS}" in url)
    admin = FORBIDDEN_PERMISSIONS["ADMINISTRATOR"]
    check("install link refuses administrator",
          raises(ValueError, lambda: install_url("1", permissions=admin)))
    check("install link refuses a non-numeric guild id",
          raises(ValueError, lambda: install_url("1", guild_id="abc")))
    setup = setup_install_url("123456789012345678")
    check("setup link asks the elevated set", f"permissions={MANAGE_PERMISSIONS}" in setup)
    check("setup link lets Discord pick the server", "guild_id=" not in setup)
    check("setup link refuses administrator",
          raises(ValueError, lambda: setup_install_url("1", permissions=admin)))
    check("setup link refuses manage-server",
          raises(ValueError, lambda: setup_install_url(
              "1", permissions=MANAGE_PERMISSIONS | MANAGE_FORBIDDEN["MANAGE_GUILD"])))
    check("user mfa token refused",
          raises(TokenRefusedError, lambda: check_bot_token("mfa." + "x" * 60)))
    check("Bearer grant refused", raises(TokenRefusedError, lambda: check_bot_token("Bearer abc")))
    check("user account refused", raises(TokenRefusedError,
                                         lambda: require_bot_identity({"id": "1", "bot": False})))

    clock = [0.0]
    lim = RateLimiter(per_user=(2, 60.0), clock=lambda: clock[0])
    check("rate limit allows a burst", lim.check("u").allowed and lim.check("u").allowed)
    check("rate limit refuses past the burst", not lim.check("u").allowed)
    clock[0] += 31
    check("rate limit refills", lim.check("u").allowed)

    with tempfile.TemporaryDirectory() as tmp:
        desk = ApprovalDesk(tmp, "s3cret", ["42"])
        rec = desk.raise_card("deploy", "ship it?")
        cid = desk.custom_id(rec["id"], "approve")
        forged = cid[:-1] + ("0" if cid[-1] != "0" else "1")
        check("forged button refused", raises(ApprovalError, lambda: desk.resolve(forged, "42")))
        check("non-operator refused", raises(ApprovalError, lambda: desk.resolve(cid, "7")))
        d1 = desk.resolve(cid, "42")
        d2 = desk.resolve(desk.custom_id(rec["id"], "deny"), "42")
        check("operator approves", d1.verdict == "approved" and not d1.already)
        check("second press cannot flip it", d2.verdict == "approved" and d2.already)

        disp = Dispatcher(EchoAgent(), RateLimiter(), desk)
        ask = {"type": 2, "id": "1", "token": "t", "guild_id": "g",
               "member": {"user": {"id": "42"}},
               "data": {"name": "ask", "options": [{"name": "question", "value": "hi"}]}}
        res = disp.handle(ask)
        check("/ask defers then answers", res.response["type"] == DEFERRED
              and res.deferred()["content"] == "echo: hi")
        share = disp.handle({**ask, "data": {"name": "share"}})
        check("/share re-posts the answer", share.response["type"] == MESSAGE
              and "echo: hi" in share.response["data"]["content"])
        rec2 = desk.raise_card("x", "y")
        press = disp.handle({"type": 3, "member": {"user": {"id": "42"}},
                             "data": {"custom_id": desk.custom_id(rec2["id"], "deny")}})
        check("button press updates the card", press.response["type"] == UPDATE
              and press.log.get("approval") == "denied")

    from awdiscord.plugins import build_host
    from awdiscord.store import GuildStore
    host = build_host(GuildStore(":memory:"), agent=EchoAgent())
    pdisp = Dispatcher(EchoAgent(), RateLimiter(), None, host=host)

    def sub(cmd, verb, **opts):
        return {"type": 2, "id": "2", "token": "t", "guild_id": "g",
                "member": {"user": {"id": "7"}, "permissions": "0"},
                "data": {"name": cmd, "options": [{"type": 1, "name": verb, "options": [
                    {"name": k, "value": v} for k, v in opts.items()]}]}}
    check("a plugin that is off in a server refuses", "is off in this server"
          in pdisp.handle(sub("task", "add", title="x")).response["data"]["content"])
    check("a non-manager cannot enable a plugin", "Only server managers"
          in pdisp.handle(sub("plugins", "enable", name="projects")).response["data"]["content"])

    print(f"\n{'PASS' if not failures else 'FAIL'}: {len(failures)} failing check(s)")
    return 0 if not failures else 1


def main(argv=None) -> int:
    # GENERATED repo-state intercept (gen_aw_doctor.py) -- do not edit
    try:
        from awgit import state as _aw_state
    except Exception:
        _aw_state = None
    if _aw_state is not None:
        _sv = locals().get("argv")
        if _aw_state.cli_banner(_sv if _sv is not None else __import__("sys").argv[1:]):
            return 0
    p = argparse.ArgumentParser(prog="awdiscord", description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("install-url")
    s.add_argument("--app-id")
    s.add_argument("--guild")
    s.set_defaults(fn=cmd_install_url)
    s = sub.add_parser("manage-link", help="the elevated (never admin) setup grant")
    s.add_argument("--guild", required=True, help="the server this link is bound to")
    s.add_argument("--app-id")
    s.set_defaults(fn=cmd_manage_link)
    s = sub.add_parser("setup-link",
                       help="the elevated grant for ANY server (the link a site offers)")
    s.add_argument("--app-id")
    s.set_defaults(fn=cmd_setup_link)
    sub.add_parser("whoami").set_defaults(fn=cmd_whoami)
    s = sub.add_parser("register")
    s.add_argument("--guild")
    s.set_defaults(fn=cmd_register)
    s = sub.add_parser("run")
    s.add_argument("--echo", action="store_true", help="answer with an echo agent")
    s.add_argument("--inbox-port", type=int, default=0,
                   help="open the local inbox (GET /health) on this port")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("post")
    s.add_argument("--channel", required=True)
    s.add_argument("text", nargs="?", help='the message; "-" reads stdin')
    s.add_argument("--file", help='read the message from this file ("-" = stdin), verbatim')
    s.add_argument("--attach", action="append", metavar="PATH",
                   help="attach a file (repeat; up to 10 files, 10 MiB total)")
    s.set_defaults(fn=cmd_post)
    s = sub.add_parser("wrapup", help="dry-run a conversation wrap-up (prints, never posts)")
    s.add_argument("--channel", required=True)
    s.add_argument("--since", help="a message link or a duration (3h, 90m, 1d)")
    s.add_argument("--user", help="the Discord user id the model call is made for")
    s.add_argument("--patience", type=float, default=780.0,
                   help="seconds to wait out a busy model queue")
    s.add_argument("--no-model", action="store_true", help="the grounded floor only")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_wrapup)
    s = sub.add_parser("artifact", help="render an HTML page as a native Discord embed")
    s.add_argument("path", nargs="?", help="the .html file to render")
    s.add_argument("--channel", help="post it as the bot; omit to print the embed JSON")
    s.add_argument("--title", help="override the page's own title")
    s.add_argument("--json", action="store_true", help="print the embed JSON even with --channel")
    s.add_argument("--markdown", action="store_true", help="print plain text instead of an embed")
    s.add_argument("--save", action="store_true", help="add the page to the local index")
    s.add_argument("--name", help="the index name to save under (default: a slug of the title)")
    s.add_argument("--open", metavar="NAME", help="render a page from the index by name")
    s.add_argument("--list", action="store_true", help="list indexed pages, newest first")
    s.add_argument("--search", metavar="QUERY", help="find indexed pages by name or title")
    s.set_defaults(fn=cmd_artifact)
    s = sub.add_parser("webhook")
    s.add_argument("url")
    s.add_argument("text")
    s.add_argument("--username")
    s.set_defaults(fn=cmd_webhook)
    s = sub.add_parser("approval")
    s.add_argument("title")
    s.add_argument("body")
    s.add_argument("--channel")
    s.add_argument("--callback")
    s.set_defaults(fn=cmd_approval)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    s = sub.add_parser("plugins", help="list plugins, or install/search/remove signed packs")
    s.add_argument("plugins_action", nargs="?", choices=["list", "install", "search", "remove"],
                   default=None, help="optional action: list, install, search, remove")
    s.add_argument("target", nargs="?", help="<org>/<pack>, local path, search query, or plugin name")
    s.add_argument("--force", action="store_true", help="overwrite an existing plugin/pack")
    s.add_argument("--registry-url", dest="registry_url", default=None,
                   help="signed registry.json URL (default: AITHER_PACK_REGISTRY_URL)")
    s.add_argument("--public-key", dest="public_key", default=None,
                   help="expected awseal Ed25519 public key hex")
    s.add_argument("--allow-community", dest="allow_community", action="store_true",
                   help="allow community packs from non-first-party orgs")
    s.add_argument("--guild", default=None, help="verify approval for this Discord guild id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_plugins)
    s = sub.add_parser("new-plugin", help="scaffold a plugin into the plugin dir")
    s.add_argument("name")
    s.add_argument("--dir")
    s.set_defaults(fn=cmd_new_plugin)
    s = sub.add_parser("setup", help="token -> configured app, model, commands, install link")
    s.add_argument("--agent-url", help="OpenAI-compatible /v1 URL (default: detect locally)")
    s.add_argument("--model")
    s.add_argument("--description")
    s.add_argument("--tags", help="comma-separated, at most 5")
    s.add_argument("--icon", help="PNG/JPG/GIF/WEBP, 1024x1024")
    s.add_argument("--cover", help="rich presence cover image, 1024x576")
    s.add_argument("--terms-url")
    s.add_argument("--privacy-url")
    s.add_argument("--guild", help="register commands in this server only (instant)")
    s.add_argument("--no-register", action="store_true")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("pack", help="install, list or remove packs")
    s.add_argument("action", choices=["install", "list", "remove"])
    s.add_argument("target", nargs="?", help="<org>/<pack>, dir, .py file or git URL[#subdir]; or a name")
    s.add_argument("--force", action="store_true")
    s.add_argument("--registry-url", dest="registry_url", default=None,
                   help="signed registry.json URL (default: AITHER_PACK_REGISTRY_URL)")
    s.add_argument("--public-key", dest="public_key", default=None,
                   help="expected awseal Ed25519 public key hex")
    s.add_argument("--allow-community", dest="allow_community", action="store_true",
                   help="allow community packs from non-first-party orgs")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_pack)
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not getattr(args, "fn", None):
        p.print_help()
        return 2
    if args.fn is not cmd_setup:
        # Settings `setup` saved; a real environment variable always wins.
        from awdiscord.setup import load_env_file
        load_env_file()
    return args.fn(args)


def cmd_pack(args) -> int:
    from awdiscord import packs
    from awdiscord.plugins import PluginError
    try:
        if args.action == "list":
            home = packs.pack_home()
            names = sorted(p.name for p in home.iterdir()
                           if not p.name.startswith(("_", "."))) if home.is_dir() else []
            print("\n".join(names) if names else f"no packs in {home}")
            return 0
        if not args.target:
            print(f"pack {args.action} needs a target")
            return 2
        if args.action == "install":
            out = packs.install(
                args.target,
                force=args.force,
                registry_url=getattr(args, "registry_url", None),
                public_key_hex=getattr(args, "public_key", None),
                allow_community=bool(getattr(args, "allow_community", False)),
            )
            if getattr(args, "json", False):
                print(json.dumps({"ok": True, **out}, indent=2))
                return 0
            sig_note = f", awseal verified ({out['sha256'][:16]}...)" if out.get("signature") == "verified" else ""
            print(f"installed {out['name']} {out['version']} ({out['kind']}{sig_note}) -> {out['path']}")
            print(f"commands: /{' /'.join(out['commands'])}")
            print(f"next: restart the bot (or `awdiscord register`), "
                  f"then /plugins enable {out['name']}")
            return 0
        print(f"removed {packs.remove(args.target)}")
        return 0
    except PluginError as exc:
        print(f"FAIL  {exc}")
        return 1


def cmd_setup(args) -> int:
    import getpass

    from awdiscord.guard import TokenRefusedError
    from awdiscord.rest import RestError
    from awdiscord.setup import read_env, run_setup
    token = _token() or read_env().get("DISCORD_BOT_TOKEN", "")
    if not token:
        print("Create an app at https://discord.com/developers/applications, open Bot,\n"
              "press Reset Token and paste it here (it is not shown or logged).")
        token = getpass.getpass("bot token: ").strip()
    try:
        run_setup(token, agent_url=args.agent_url, model=args.model,
                  description=args.description,
                  tags=args.tags.split(",") if args.tags else None,
                  icon=args.icon, cover=args.cover, terms_url=args.terms_url,
                  privacy_url=args.privacy_url, guild=args.guild,
                  register=not args.no_register)
    except (TokenRefusedError, RestError, ValueError, OSError) as exc:
        print(f"FAIL  {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
