"""Packs: install a plugin, or an awdk agent pack, into this bot with one command.

    awdiscord pack install ./my-pack            a directory
    awdiscord pack install https://github.com/org/repo[#subdir]
    awdiscord pack list
    awdiscord pack remove my-pack

Two kinds of pack are understood:

* **plugin pack** - a ``.py`` file or a package directory defining
  ``PLUGIN = Plugin(...)``. Copied as is.
* **agent pack** (awdk / awpack shape) - a directory with ``brain_pack.yaml``
  and/or ``agent.yaml`` and optional ``skills/*.md``. It becomes a plugin named
  after the pack: its system prompt rides along on ``/ask`` wherever the plugin
  is on, its skills are listed to the agent, and ``/<name> ask`` talks to the
  agent in that pack's voice. Reading YAML needs PyYAML (``pip install pyyaml``).

Installed packs live in the plugin dir (``~/.awdiscord/plugins``), so
``awdiscord plugins`` lists them and ``/plugins enable <name>`` turns them on.
"""
from __future__ import annotations

import ast
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from awdiscord.plugins import Command, Option, Plugin, PluginError, plugin_dirs

AGENT_PACK_FILES = ("brain_pack.yaml", "agent.yaml")
TOOLPACK_FILES = (".toolpack.yaml", "pack.yaml")
_NAME = re.compile(r"[^a-z0-9_-]+")


def pack_home() -> Path:
    return plugin_dirs()[-1]


def is_agent_pack(path: Path) -> bool:
    return path.is_dir() and not (path / "__init__.py").exists() and \
        any((path / f).exists() for f in AGENT_PACK_FILES)


def _declares_discord_plugin(path: Path) -> bool:
    """True when *path* is a Python Discord plugin package exporting ``PLUGIN``.

    Matches both direct definitions (``PLUGIN = Plugin(...)``) and re-exports
    (``from .plugin import PLUGIN``) in ``__init__.py`` — first-party
    ``aitherium_*`` packs ship both a ``pack.yaml`` manifest and a Python
    Discord plugin re-exported through ``__init__.py``.
    """
    init = path / "__init__.py"
    if not init.is_file():
        return False
    try:
        text = init.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    try:
        tree = ast.parse(text, filename=str(init))
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "PLUGIN":
                        return True
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == "PLUGIN":
                    return True
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if (alias.asname or alias.name) == "PLUGIN":
                        return True
                    if alias.name == "*":
                        plugin_py = path / "plugin.py"
                        if plugin_py.is_file():
                            try:
                                ptext = plugin_py.read_text(encoding="utf-8", errors="replace")
                            except OSError:
                                continue
                            if re.search(r"^\s*PLUGIN\s*(?::[^=]+)?=", ptext, re.MULTILINE):
                                return True
        return False
    return bool(
        re.search(r"^\s*PLUGIN\s*(?::[^=]+)?=", text, re.MULTILINE)
        or re.search(r"^\s*from\s+\S+\s+import\b[\s\S]*?\bPLUGIN\b", text, re.MULTILINE)
    )


def is_toolpack(path: Path) -> bool:
    """True for awpack / awdk toolpack directories (pack.yaml or .toolpack.yaml)."""
    if not path.is_dir():
        return False
    if is_agent_pack(path) or _declares_discord_plugin(path):
        return False
    return any((path / f).is_file() for f in TOOLPACK_FILES)


def _yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        import yaml
    except ImportError as exc:
        raise PluginError("agent packs need PyYAML: pip install pyyaml") from exc
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def command_name(raw: str) -> str:
    name = _NAME.sub("-", raw.lower()).strip("-_")[:32]
    if len(name) < 2:
        raise PluginError(f"cannot make a command name from {raw!r}")
    return name


def toolpack_plugin(path: Path) -> Plugin:
    """Bridge a signed awpack / awdk toolpack directory into an awdiscord Plugin."""
    tp = _yaml(path / ".toolpack.yaml")
    pm = _yaml(path / "pack.yaml")
    raw_id = str(tp.get("id") or pm.get("id") or path.name)
    name = command_name(raw_id)
    version = str(tp.get("version") or pm.get("version") or "0.1.0")
    title = str(tp.get("name") or pm.get("name") or name)
    summary = " ".join(str(tp.get("description") or pm.get("summary") or title).split())
    tools = [str(t) for t in (pm.get("tools") or []) if t]
    license_id = str(pm.get("licence") or pm.get("license") or tp.get("license") or "Apache-2.0")

    persona_lines = [f"Pack {title} ({name} v{version}, {license_id}): {summary}"]
    if tools:
        persona_lines.append("Available pack tools: " + ", ".join(tools))
    persona = "\n".join(persona_lines)

    def ask(ctx):
        question = str(ctx.opt("question"))
        context = ctx.plugin.persona

        def work() -> str:
            if ctx.agent is None:
                return "No agent is configured."
            return ctx.agent.ask(question, user=ctx.user, context=context)
        return ctx.defer(work)

    def info(ctx):
        lines = [f"**{title}** (`{name}` v{version}, {license_id})", summary]
        if tools:
            lines.append("Tools: " + ", ".join(f"`{t}`" for t in tools))
        return ctx.reply("\n".join(lines)[:1900], private=True)

    return Plugin(
        name=name,
        version=version,
        description=summary[:100] or f"{title} pack",
        persona=persona,
        commands=[Command(name, f"{title} (pack)", subcommands=[
            Command("ask", f"Ask {title}", ask, options=[
                Option("question", "Your question", required=True, max_length=1500)]),
            Command("info", "Show pack metadata and tools", info),
        ])],
    )


def agent_pack_plugin(path: Path) -> Plugin:
    """Bridge an awdk agent pack directory into a Plugin."""
    brain, agent = _yaml(path / "brain_pack.yaml"), _yaml(path / "agent.yaml")
    name = command_name(str(agent.get("name") or brain.get("identity") or path.name))
    prompt = str(brain.get("system_prompt") or agent.get("system_prompt") or "").strip()
    title = str(brain.get("app_name") or agent.get("name") or name)
    skills = {}
    sdir = path / "skills"
    if sdir.is_dir():
        for f in sorted(sdir.rglob("*.md")):
            key = f.parent.name if f.name.upper() == "SKILL.MD" else f.stem
            skills[key] = f.read_text(encoding="utf-8")
    description = " ".join(str(agent.get("description") or title).split())[:100]

    def ask(ctx):
        question = str(ctx.opt("question"))
        context = ctx.plugin.persona

        def work() -> str:
            if ctx.agent is None:
                return "No agent is configured."
            return ctx.agent.ask(question, user=ctx.user, context=context)
        return ctx.defer(work)

    def skill(ctx):
        want = str(ctx.opt("name") or "").strip()
        if not want:
            return ctx.reply("Skills: " + (", ".join(sorted(skills)) or "none"),
                             private=True)
        body = skills.get(want)
        if body is None:
            return ctx.reply(f"No skill {want!r}.", private=True)
        return ctx.reply(body[:1900], private=True)

    plugin = Plugin(
        name=name, version=str(agent.get("version") or "0.0.0"),
        description=description or f"{title} agent pack",
        persona=prompt, skills=skills,
        commands=[Command(name, f"{title} (agent pack)", subcommands=[
            Command("ask", f"Ask {title}", ask, options=[
                Option("question", "Your question", required=True, max_length=1500)]),
            Command("skills", "What this pack knows how to do", skill, options=[
                Option("name", "Show one skill", max_length=60)]),
        ])])
    return plugin


# ── install / remove ──────────────────────────────────────────────────────────

def _fetch(src: str, workdir: Path) -> Path:
    """A local path, or a git URL (optionally ``#subdir``) cloned shallowly."""
    if re.match(r"^(https://|git@)", src):
        url, _, sub = src.partition("#")
        dest = workdir / "clone"
        try:
            subprocess.run(["git", "clone", "--depth", "1", "-q", url, str(dest)],
                           check=True, timeout=120, capture_output=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise PluginError(f"could not clone {url}: {exc}") from exc
        target = dest / sub if sub else dest
        shutil.rmtree(dest / ".git", ignore_errors=True)
        return target
    path = Path(src).expanduser()
    if not path.exists():
        raise PluginError(f"no such pack: {src}")
    return path


def _validate(path: Path) -> Plugin:
    """Load the pack the way the bot will, so a broken pack fails at install time."""
    if is_agent_pack(path):
        return agent_pack_plugin(path)
    if is_toolpack(path):
        return toolpack_plugin(path)
    import importlib.util
    target = path / "__init__.py" if path.is_dir() else path
    if target.suffix != ".py" or not target.exists():
        raise PluginError(f"{path.name}: not a plugin (.py / package), toolpack "
                          f"({' / '.join(TOOLPACK_FILES)}), or agent pack "
                          f"({' / '.join(AGENT_PACK_FILES)})")
    spec = importlib.util.spec_from_file_location(
        f"awdiscord_validate_{path.stem}", target,
        submodule_search_locations=[str(path)] if path.is_dir() else None)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    plugin = getattr(mod, "PLUGIN", None)
    if not isinstance(plugin, Plugin):
        raise PluginError(f"{path.name}: no PLUGIN = Plugin(...) defined")
    return plugin


def _check_guild_approved(guild_id: str | None, store) -> None:
    """Ensure *guild_id* is an approved Discord guild before installing remote packs."""
    if not guild_id or store is None:
        return
    from awdiscord import access
    gid = str(guild_id).strip()
    if gid in access.served_guilds() or bool(access.tiers_for(store, gid)):
        return
    raise PluginError(
        f"guild {gid} is not approved for signed remote pack installs "
        "(request approval at https://www.openaw.org/discord)"
    )


def install(
    src: str,
    force: bool = False,
    *,
    registry_url: str | None = None,
    public_key_hex: str | None = None,
    allow_community: bool = False,
    fetcher=None,
    guild_id: str | None = None,
    store=None,
) -> dict:
    from awdiscord.registry import RegistryError, download_and_verify_pack, is_remote_slug

    remote_meta: dict | None = None
    with tempfile.TemporaryDirectory() as tmp:
        if is_remote_slug(src):
            _check_guild_approved(guild_id, store)
            try:
                path, remote_meta = download_and_verify_pack(
                    src,
                    Path(tmp) / "registry",
                    url=registry_url,
                    public_key_hex=public_key_hex,
                    allow_community=allow_community,
                    fetcher=fetcher,
                )
            except RegistryError as exc:
                raise PluginError(f"registry install failed ({exc.code}): {exc.message}") from exc
        else:
            path = _fetch(src, Path(tmp))
        plugin = _validate(path)
        home = pack_home()
        home.mkdir(parents=True, exist_ok=True)
        dest = home / (plugin.name.replace("-", "_") + (".py" if path.is_file() else ""))
        if dest.exists():
            if not force:
                raise PluginError(f"{plugin.name} is already installed (use --force)")
            remove(plugin.name)
        if path.is_file():
            shutil.copy2(path, dest)
        else:
            shutil.copytree(path, dest, ignore=shutil.ignore_patterns(
                ".git", "__pycache__", "*.pyc", ".venv", "node_modules"))
    kind = "agent-pack" if is_agent_pack(dest) else ("toolpack" if is_toolpack(dest) else "plugin")
    out = {
        "name": plugin.name,
        "version": plugin.version,
        "path": str(dest),
        "kind": kind,
        "commands": [c.name for c in plugin.commands],
    }
    if remote_meta is not None:
        out.update({
            "slug": remote_meta["slug"],
            "sha256": remote_meta["sha256"],
            "tree_digest": remote_meta["tree_digest"],
            "public_key": remote_meta["public_key"],
            "signature": remote_meta["signature"],
            "registry_url": remote_meta["registry_url"],
            "license": remote_meta["license"],
        })
    return out


def remove(name: str) -> Path:
    home = pack_home()
    for cand in (home / name, home / name.replace("-", "_"),
                 home / f"{name.replace('-', '_')}.py"):
        if cand.exists():
            if cand.is_dir():
                shutil.rmtree(cand)
            else:
                cand.unlink()
            return cand
    raise PluginError(f"{name} is not installed in {home}")
