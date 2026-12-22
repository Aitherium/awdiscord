"""/plugins - list, enable and disable plugins in this server. Always on."""
from __future__ import annotations

from awdiscord.plugins import Command, Option, Plugin, PluginError


def _list(ctx):
    from awdiscord import access

    host = ctx.host
    lines = []
    for p in sorted(host.plugins.values(), key=lambda p: p.name):
        on = host.enabled(ctx.guild, p.name)
        tier = str(getattr(p, "requires_tier", "") or "")
        if tier and not access.has(host.store, ctx.guild or "", tier):
            # A gated plugin with no grant is not merely "off": say how to get it.
            mark = f"needs {tier}"
        else:
            mark = "on " if on else "off"
        cmds = " ".join(f"/{c.name}" for c in p.commands)
        lines.append(f"`{mark}` **{p.name}** {p.version} - {p.description}"
                     + (f"\n      {cmds}" if cmds else ""))
    if host.errors and ctx.is_admin:
        lines.append("\nFailed to load:")
        lines += [f"- {src}: {err}" for src, err in sorted(host.errors.items())]
    return ctx.reply("\n".join(lines) or "No plugins installed.", private=True)


def _toggle(on: bool):
    def handler(ctx):
        name = str(ctx.opt("name", "")).strip()
        try:
            ctx.host.set_enabled(ctx.guild, name, on)
        except PluginError as exc:
            return ctx.reply(str(exc), private=True)
        verb = "on" if on else "off"
        return ctx.reply(f"**{name}** is {verb} in this server.", private=True)
    return handler


def _info(ctx):
    name = str(ctx.opt("name", "")).strip()
    p = ctx.host.plugins.get(name)
    if p is None:
        return ctx.reply(f"No plugin named {name!r}.", private=True)
    lines = [f"**{p.name}** {p.version} ({p.source})", p.description]
    for c in p.commands:
        subs = ", ".join(s.name for s in c.subcommands)
        lines.append(f"- /{c.name}{' [' + subs + ']' if subs else ''} - {c.description}"
                     + (" (managers)" if c.admin else ""))
    if p.skills:
        lines.append("skills: " + ", ".join(sorted(p.skills)))
    if p.homepage:
        lines.append(p.homepage)
    return ctx.reply("\n".join(lines), private=True)


def _install(ctx):
    from awdiscord import access, packs
    from awdiscord.registry import is_remote_slug

    slug = str(ctx.opt("pack", "")).strip()
    if not is_remote_slug(slug):
        return ctx.reply(
            f"Expected a signed registry slug like `aitherium/smb-invoicing` (got `{slug}`).",
            private=True,
        )
    gid = str(ctx.guild or "").strip()
    if not gid or (gid not in access.served_guilds() and not access.tiers_for(ctx.host.store, gid)):
        return ctx.reply(
            "This server needs guild approval before installing signed remote packs. "
            "Apply at https://www.openaw.org/discord.",
            private=True,
        )

    def work() -> str:
        try:
            out = packs.install(slug, force=True, guild_id=gid, store=ctx.host.store)
        except PluginError as exc:
            return f"Install refused: {exc}"
        return (
            f"Installed **{out['name']}** `{out['version']}` from `{out.get('slug', slug)}` "
            f"(awseal verified, sha256 `{str(out.get('sha256', ''))[:16]}...`).\n"
            f"Commands: `/{' /'.join(out['commands'])}`. "
            f"Run `awdiscord register --guild {gid}` and `/plugins enable {out['name']}`."
        )

    return ctx.defer(work)


_name = Option("name", "Plugin name", required=True)
_pack = Option("pack", "Signed registry slug (e.g. aitherium/smb-invoicing)", required=True)

PLUGIN = Plugin(
    name="plugins",
    version="0.1.0",
    description="Turn plugins on and off in this server",
    always_on=True,
    commands=[Command("plugins", "Manage this server's plugins", subcommands=[
        Command("list", "What is installed and what is on here", _list),
        Command("info", "What a plugin does", _info, options=[_name]),
        Command("enable", "Turn a plugin on in this server", _toggle(True),
                options=[_name], admin=True),
        Command("disable", "Turn a plugin off in this server", _toggle(False),
                options=[_name], admin=True),
        Command("install", "Install a signed pack from the Aitherium registry", _install,
                options=[_pack], admin=True),
    ])],
)
