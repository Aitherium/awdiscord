"""Tests for awdiscord signed remote Pack Registry installer (`awdiscord plugins install <org>/<pack>`)."""

from __future__ import annotations

import functools
import http.server
import json
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from awdiscord import access, cli, packs, registry
from awdiscord.agent import EchoAgent
from awdiscord.dispatch import Dispatcher
from awdiscord.plugins import MANAGE_GUILD, PluginError, build_host
from awdiscord.store import GuildStore

REPO_ROOT = Path(__file__).resolve().parents[4]
VEIL_REGISTRY = REPO_ROOT / "AitherOS" / "apps" / "AitherVeil" / "public" / "api" / "packs" / "registry.json"


def _make_ed25519_keypair(tmp_path: Path, name: str = "signing.key") -> tuple[Path, str]:
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_path = tmp_path / name
    key_path.write_bytes(pem)
    pub_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return key_path, pub_hex


def _make_sample_toolpack(parent: Path, pack_id: str = "smb-invoicing") -> Path:
    d = parent / pack_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "pack.yaml").write_text(
        f"id: {pack_id}\n"
        f"version: 0.1.0\n"
        f"summary: Local-first SMB invoicing for Discord teams\n"
        f"licence: Apache-2.0\n"
        f"tools:\n"
        f"  - smb_invoice_triage\n"
        f"  - smb_invoice_export\n",
        encoding="utf-8",
    )
    (d / ".toolpack.yaml").write_text(
        f"id: {pack_id}\n"
        f"name: SMB Invoicing\n"
        f"version: 0.1.0\n"
        f"description: Local-first SMB invoicing for Discord teams\n"
        f"category: tool_packs\n"
        f"tier: free\n"
        f"author: Aitherium\n"
        f"tags: [smb, invoicing]\n"
        f"tool_modules: []\n"
        f"entitlements: []\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text("def register(registry) -> int:\n    return 0\n", encoding="utf-8")
    (d / "README.md").write_text(f"# {pack_id}\n", encoding="utf-8")
    return d


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass


def _serve_dir(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AWDISCORD_STATE_DIR", str(tmp_path / "awdiscord_state"))
    monkeypatch.delenv("AWDISCORD_PLUGIN_DIRS", raising=False)
    monkeypatch.delenv("AWDISCORD_SERVED_GUILDS", raising=False)
    monkeypatch.delenv("AITHER_DISCORD_HOME_GUILD_ID", raising=False)
    monkeypatch.delenv("AWDISCORD_HOME_GUILD_ID", raising=False)


def _build_signed_fixture(tmp_path: Path):
    adk_reg = pytest.importorskip("adk.remote_pack_registry")
    key_path, pub_hex = _make_ed25519_keypair(tmp_path)
    shelf = tmp_path / "shelf"
    _make_sample_toolpack(shelf, "smb-invoicing")
    _make_sample_toolpack(shelf, "smb-ops-desk")
    www = tmp_path / "www"
    server, base = _serve_dir(www)
    adk_reg.build_registry(shelf, www, org="aitherium", base_url=f"{base}/bundles", key_path=key_path)
    return server, base, www, pub_hex, key_path


def test_awdiscord_plugins_install_and_search_via_cli(tmp_path, monkeypatch, capsys):
    server, base, _www, pub_hex, _key = _build_signed_fixture(tmp_path)
    try:
        reg_url = f"{base}/registry.json"
        monkeypatch.setenv("AITHER_PACK_REGISTRY_URL", reg_url)
        monkeypatch.setenv("AITHER_PACK_REGISTRY_PUBLIC_KEY", pub_hex)

        # `awdiscord plugins search smb --json`
        rc = cli.main(["plugins", "search", "smb", "--json"])
        assert rc == 0
        search_out = json.loads(capsys.readouterr().out)
        assert search_out["ok"] is True
        assert {p["slug"] for p in search_out["packs"]} == {
            "aitherium/smb-invoicing",
            "aitherium/smb-ops-desk",
        }

        # `awdiscord plugins install aitherium/smb-invoicing --json`
        rc = cli.main(["plugins", "install", "aitherium/smb-invoicing", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["name"] == "smb-invoicing"
        assert out["kind"] == "toolpack"
        assert out["signature"] == "verified"
        assert out["slug"] == "aitherium/smb-invoicing"

        # Discovered by awdiscord PluginHost and responds to slash commands
        host = build_host(GuildStore(":memory:"), agent=EchoAgent())
        assert "smb-invoicing" in host.plugins
        disp = Dispatcher(EchoAgent(), host=host)
        disp.handle({
            "type": 2, "id": "1", "token": "t", "guild_id": "g1",
            "member": {"user": {"id": "7"}, "permissions": str(MANAGE_GUILD)},
            "data": {"name": "plugins", "options": [
                {"type": 1, "name": "enable", "options": [{"name": "name", "value": "smb-invoicing"}]}
            ]},
        })
        info = disp.handle({
            "type": 2, "id": "2", "token": "t", "guild_id": "g1",
            "member": {"user": {"id": "7"}, "permissions": "0"},
            "data": {"name": "smb-invoicing", "options": [{"type": 1, "name": "info", "options": []}]},
        })
        assert "smb_invoice_triage" in info.response["data"]["content"]

        # `awdiscord pack install aitherium/smb-ops-desk` also resolves the same signed registry
        rc = cli.main(["pack", "install", "aitherium/smb-ops-desk", "--json"])
        assert rc == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["name"] == "smb-ops-desk" and out2["signature"] == "verified"
    finally:
        server.shutdown()
        server.server_close()


def test_awdiscord_fails_closed_on_tampered_bundle_and_untrusted_key(tmp_path, monkeypatch):
    server, base, www, pub_hex, _key = _build_signed_fixture(tmp_path)
    try:
        reg_url = f"{base}/registry.json"

        # Standalone verifier path (without adk.remote_pack_registry) must also fail closed
        monkeypatch.setattr(registry, "_try_adk_registry", lambda: None)

        # Wrong public key -> refused
        _, wrong_pub = _make_ed25519_keypair(tmp_path, "other.key")
        with pytest.raises(PluginError, match="untrusted_key"):
            packs.install("aitherium/smb-invoicing", registry_url=reg_url, public_key_hex=wrong_pub)

        # Tampered archive -> refused, nothing installed
        bundle = www / "bundles" / "smb-invoicing-0.1.0.tar.gz"
        orig = bundle.read_bytes()
        bundle.write_bytes(orig + b"tampered")
        with pytest.raises(PluginError, match="digest_mismatch"):
            packs.install("aitherium/smb-invoicing", registry_url=reg_url, public_key_hex=pub_hex)
        assert not (packs.pack_home() / "smb_invoicing").exists()

        # Restored archive verifies cleanly via standalone fallback
        bundle.write_bytes(orig)
        out = packs.install("aitherium/smb-invoicing", registry_url=reg_url, public_key_hex=pub_hex)
        assert out["signature"] == "verified"
    finally:
        server.shutdown()
        server.server_close()


def test_guild_approval_gate_for_discord_remote_install(tmp_path, monkeypatch):
    server, base, _www, pub_hex, _key = _build_signed_fixture(tmp_path)
    try:
        reg_url = f"{base}/registry.json"
        monkeypatch.setenv("AITHER_PACK_REGISTRY_URL", reg_url)
        monkeypatch.setenv("AITHER_PACK_REGISTRY_PUBLIC_KEY", pub_hex)

        store = GuildStore(":memory:")
        host = build_host(store, agent=EchoAgent())
        disp = Dispatcher(EchoAgent(), host=host)

        def slash_install(guild_id: str, slug: str):
            return disp.handle({
                "type": 2, "id": "9", "token": "t", "guild_id": guild_id,
                "member": {"user": {"id": "42"}, "permissions": str(MANAGE_GUILD)},
                "data": {"name": "plugins", "options": [
                    {"type": 1, "name": "install", "options": [{"name": "pack", "value": slug}]}
                ]},
            })

        # Unapproved guild is refused
        res_denied = slash_install("999000", "aitherium/smb-invoicing")
        assert "guild approval" in res_denied.response["data"]["content"]

        # Approved guild succeeds
        access.grant(store, "123456", access.INTEL, source="approval", by="staff-1")
        res_ok = slash_install("123456", "aitherium/smb-invoicing")
        body = res_ok.deferred()["content"]
        assert "Installed **smb-invoicing**" in body
        assert "awseal verified" in body
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not VEIL_REGISTRY.is_file(), reason="Veil signed registry.json artifact not present")
def test_awdiscord_installs_real_shipped_smb_invoicing_pack():
    out = packs.install(
        "aitherium/smb-invoicing",
        registry_url=VEIL_REGISTRY.resolve().as_uri(),
        public_key_hex=registry.AITHERIUM_AWSEAL_PUBLIC_KEY,
    )
    assert out["name"] == "smb-invoicing"
    assert out["signature"] == "verified"
    assert out["license"] == "Apache-2.0"
