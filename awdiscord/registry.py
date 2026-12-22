"""Signed remote Pack Registry client for awdiscord.

Shares the exact ``awseal`` Ed25519 + SHA-256 verification contract as
``adk.remote_pack_registry``. Delegates to ``adk.remote_pack_registry`` when
``awdk`` is installed in the environment, and provides an identical standalone
fail-closed Ed25519 verifier when ``awdiscord`` runs without ``awdk``.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

__all__ = [
    "AITHERIUM_AWSEAL_PUBLIC_KEY",
    "DEFAULT_REGISTRY_URL",
    "REGISTRY_PUBLIC_KEY_ENV",
    "REGISTRY_URL_ENV",
    "RegistryError",
    "download_and_verify_pack",
    "fetch_registry",
    "get_registry_public_key",
    "get_registry_url",
    "is_remote_slug",
    "parse_slug",
    "search_registry",
    "verify_extracted_pack",
    "verify_pack_archive",
    "verify_registry_document",
]

DEFAULT_REGISTRY_URL = "https://developer.aitherium.com/api/packs/registry.json"
REGISTRY_URL_ENV = "AITHER_PACK_REGISTRY_URL"
REGISTRY_PUBLIC_KEY_ENV = "AITHER_PACK_REGISTRY_PUBLIC_KEY"
AITHERIUM_AWSEAL_PUBLIC_KEY = (
    "0805de8b51c7dc0af15c695d04076b775b4e6abe8e41e2ade4da667c0be7571c"
)
FIRST_PARTY_ORGS = frozenset({"aitherium"})

_ORG_SEG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_PACK_SEG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
_VERSION_SEG = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")
_AWSEAL_EXCLUDES = frozenset({
    "__pycache__",
    ".git",
    ".ruff_cache",
    ".pytest_cache",
    ".DS_Store",
    ".mypy_cache",
    "awseal.json",
})
_MAX_REGISTRY_BYTES = 10 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
_MAX_ARCHIVE_FILES = 2000
_MAX_EXTRACTED_BYTES = 100 * 1024 * 1024

Fetcher = Callable[[str], bytes]


class RegistryError(ValueError):
    """Fail-closed error on signed pack registry fetch or verification failure."""

    def __init__(self, message: str, *, code: str = "registry_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def get_registry_url(explicit: str | None = None) -> str:
    raw = (explicit or os.environ.get(REGISTRY_URL_ENV) or "").strip()
    return raw or DEFAULT_REGISTRY_URL


def _load_public_key(pub_hex: str):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise RegistryError(
            "cryptography package is required to verify signed packs",
            code="missing_crypto",
        ) from exc
    if not isinstance(pub_hex, str) or not pub_hex.strip():
        raise RegistryError("trusted public key must be non-empty hex", code="invalid_key")
    try:
        raw = bytes.fromhex(pub_hex.strip())
    except ValueError as exc:
        raise RegistryError(f"trusted public key is not valid hex: {exc}", code="invalid_key") from exc
    if len(raw) != 32:
        raise RegistryError(f"Ed25519 public key must be 32 bytes, got {len(raw)}", code="invalid_key")
    try:
        return Ed25519PublicKey.from_public_bytes(raw)
    except Exception as exc:  # noqa: BLE001
        raise RegistryError(f"invalid Ed25519 public key: {exc}", code="invalid_key") from exc


def get_registry_public_key(explicit: str | None = None) -> str:
    raw = (
        explicit
        or os.environ.get(REGISTRY_PUBLIC_KEY_ENV)
        or os.environ.get("AITHER_PACK_PUBLIC_KEY")
        or AITHERIUM_AWSEAL_PUBLIC_KEY
    ).strip().lower()
    _load_public_key(raw)
    return raw


def is_remote_slug(ref: str) -> bool:
    s = (ref or "").strip()
    if not s or "/" not in s:
        return False
    if s.startswith((".", "/", "~")) or ":" in s or "\\" in s:
        return False
    if s.endswith((".tar.gz", ".tgz", ".zip")):
        return False
    if s.count("/") != 1:
        return False
    try:
        parse_slug(s)
    except RegistryError:
        return False
    return True


def parse_slug(ref: str) -> tuple[str, str, str]:
    s = (ref or "").strip()
    if s.count("/") != 1:
        raise RegistryError(f"invalid pack slug {ref!r}: expected <org>/<pack>", code="invalid_slug")
    org_raw, rest = s.split("/", 1)
    pack_raw, _, ver_raw = rest.partition("@")
    org = org_raw.strip().lower()
    pack_id = pack_raw.strip().lower()
    version = ver_raw.strip()
    if not _ORG_SEG.match(org):
        raise RegistryError(f"invalid org {org_raw!r}", code="invalid_slug")
    if not _PACK_SEG.match(pack_id) or ".." in pack_id:
        raise RegistryError(f"invalid pack id {pack_raw!r}", code="invalid_slug")
    if version and not _VERSION_SEG.match(version):
        raise RegistryError(f"invalid version {ver_raw!r}", code="invalid_slug")
    return org, pack_id, version


def _verify_ed25519(message: bytes, signature_hex: str, public_key_hex: str) -> None:
    if not isinstance(signature_hex, str) or not signature_hex.strip():
        raise RegistryError("missing Ed25519 signature", code="missing_signature")
    pub = _load_public_key(public_key_hex)
    try:
        sig = bytes.fromhex(signature_hex.strip())
    except ValueError as exc:
        raise RegistryError(f"malformed signature hex: {exc}", code="invalid_signature") from exc
    if len(sig) != 64:
        raise RegistryError(f"Ed25519 signature must be 64 bytes, got {len(sig)}", code="invalid_signature")
    try:
        pub.verify(sig, message)
    except Exception as exc:  # noqa: BLE001
        raise RegistryError(f"Ed25519 signature verification failed: {exc}", code="invalid_signature") from exc


def _try_adk_registry():
    try:
        from adk import remote_pack_registry as adk_reg
        return adk_reg
    except ImportError:
        return None


def verify_registry_document(
    doc: Mapping[str, Any],
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    adk_reg = _try_adk_registry()
    if adk_reg is not None:
        try:
            return adk_reg.verify_registry_document(doc, public_key_hex=public_key_hex)
        except adk_reg.RegistryError as exc:
            raise RegistryError(exc.message, code=exc.code) from exc

    if not isinstance(doc, Mapping) or doc.get("schema_version") != 1 or not isinstance(doc.get("packs"), list):
        raise RegistryError("malformed registry document", code="invalid_registry")
    seal = doc.get("awseal")
    if not isinstance(seal, Mapping) or seal.get("version") != 1:
        raise RegistryError("registry missing valid awseal envelope", code="missing_signature")
    trusted = get_registry_public_key(public_key_hex)
    declared_key = str(seal.get("public_key") or "").strip().lower()
    if not declared_key or not hmac.compare_digest(declared_key, trusted):
        raise RegistryError(f"untrusted registry signing key {declared_key[:16]}...", code="untrusted_key")
    payload = {
        "schema_version": doc.get("schema_version"),
        "registry": doc.get("registry"),
        "generated_at": doc.get("generated_at"),
        "base_url": doc.get("base_url"),
        "packs": doc.get("packs"),
    }
    computed_sha = hashlib.sha256(_canonical_json(payload)).hexdigest()
    declared_sha = str(seal.get("payload_sha256") or "").strip().lower()
    if not declared_sha or not hmac.compare_digest(computed_sha, declared_sha):
        raise RegistryError("registry payload_sha256 mismatch", code="digest_mismatch")
    signed_obj = {
        "version": seal.get("version"),
        "subject": seal.get("subject", ""),
        "created": seal.get("created", ""),
        "payload_sha256": declared_sha,
    }
    _verify_ed25519(_canonical_json(signed_obj), str(seal.get("signature") or ""), trusted)
    return {"ok": True, "public_key": trusted, "payload_sha256": computed_sha, "pack_count": len(doc["packs"])}


def verify_pack_archive(
    archive_bytes: bytes,
    entry: Mapping[str, Any],
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    adk_reg = _try_adk_registry()
    if adk_reg is not None:
        try:
            return adk_reg.verify_pack_archive(archive_bytes, entry, public_key_hex=public_key_hex)
        except adk_reg.RegistryError as exc:
            raise RegistryError(exc.message, code=exc.code) from exc

    if not archive_bytes or len(archive_bytes) > _MAX_ARCHIVE_BYTES:
        raise RegistryError("invalid archive size", code="invalid_archive")
    expected_sha = str(entry.get("sha256") or "").strip().lower()
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()
    if len(expected_sha) != 64 or not hmac.compare_digest(actual_sha, expected_sha):
        raise RegistryError("pack archive sha256 mismatch", code="digest_mismatch")
    trusted = get_registry_public_key(public_key_hex)
    _verify_ed25519(archive_bytes, str(entry.get("signature") or ""), trusted)
    return {"ok": True, "sha256": actual_sha, "public_key": trusted}


def verify_extracted_pack(
    pack_dir: Path,
    entry: Mapping[str, Any] | None = None,
    *,
    public_key_hex: str | None = None,
) -> dict[str, Any]:
    adk_reg = _try_adk_registry()
    if adk_reg is not None:
        try:
            return adk_reg.verify_extracted_pack(pack_dir, entry, public_key_hex=public_key_hex)
        except adk_reg.RegistryError as exc:
            raise RegistryError(exc.message, code=exc.code) from exc

    trusted = get_registry_public_key(public_key_hex)
    seal_path = pack_dir / "awseal.json"
    if not seal_path.is_file():
        raise RegistryError("extracted pack missing awseal.json", code="missing_seal")
    seal = json.loads(seal_path.read_text(encoding="utf-8"))
    declared_key = str(seal.get("public_key") or "").strip().lower()
    if not hmac.compare_digest(declared_key, trusted):
        raise RegistryError("awseal.json signed by untrusted key", code="untrusted_key")
    payload = {
        "version": seal["version"],
        "tree_digest": seal["tree_digest"],
        "files": seal["files"],
        "created": seal["created"],
        "subject": seal.get("subject", ""),
        "meta": seal.get("meta") or {},
    }
    _verify_ed25519(_canonical_json(payload), str(seal["signature"]), trusted)

    files: dict[str, str] = {}
    for p in sorted(pack_dir.rglob("*"), key=lambda x: x.relative_to(pack_dir).as_posix()):
        if p.is_symlink():
            raise RegistryError("pack contains symlink", code="unsafe_pack")
        if not p.is_file():
            continue
        rel = p.relative_to(pack_dir)
        if any(part in _AWSEAL_EXCLUDES for part in rel.parts) or rel.name.endswith(".pyc"):
            continue
        files[rel.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    actual_tree = hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual_tree, str(seal["tree_digest"]).lower()):
        raise RegistryError("extracted pack tree_digest mismatch", code="content_mismatch")
    return {"ok": True, "tree_digest": actual_tree, "public_key": trusted, "files": len(files)}


def _default_fetch(url: str, *, max_bytes: int = _MAX_ARCHIVE_BYTES) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "file":
        local_path = Path(urllib.request.url2pathname(parsed.path))
        if not local_path.is_file():
            raise RegistryError(f"local file not found: {local_path}", code="not_found")
        data = local_path.read_bytes()
        if len(data) > max_bytes:
            raise RegistryError(f"resource {url} exceeds size limit", code="too_large")
        return data
    if parsed.scheme not in ("https", "http"):
        raise RegistryError(f"unsupported URL scheme {parsed.scheme!r}", code="invalid_url")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; awdiscord-pack-registry/1.0)",
            "Accept": "application/json, application/gzip, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            data = resp.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise RegistryError(f"HTTP {exc.code} fetching {url}", code=f"http_{exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RegistryError(f"network error fetching {url}: {exc}", code="network_error") from exc
    if len(data) > max_bytes:
        raise RegistryError(f"resource {url} exceeds size limit", code="too_large")
    return data


def _resolve_download_url(registry_url: str, entry: Mapping[str, Any]) -> str:
    dl = str(entry.get("download_url") or "").strip()
    archive = str(entry.get("archive") or "").strip()
    if dl:
        if registry_url.startswith("file://") and dl.startswith(("http://", "https://")) and archive:
            mirror_base = Path(urllib.request.url2pathname(urllib.parse.urlparse(registry_url).path)).parent
            candidate = mirror_base / "bundles" / archive
            if candidate.is_file():
                return candidate.as_uri()
        return urllib.parse.urljoin(registry_url, dl)
    if archive:
        return urllib.parse.urljoin(registry_url, f"bundles/{archive}")
    raise RegistryError("registry entry missing download_url", code="invalid_entry")


def _safe_extract(archive_bytes: bytes, dest_dir: Path) -> Path:
    dest_root = dest_dir.resolve()
    total = 0
    count = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            if not members:
                raise RegistryError("pack archive is empty", code="empty_archive")
            for m in members:
                if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                    raise RegistryError(f"unsafe archive member {m.name!r}", code="unsafe_archive")
                if m.name.startswith(("/", "\\")) or ".." in Path(m.name).parts:
                    raise RegistryError(f"unsafe archive path {m.name!r}", code="unsafe_archive")
                target = (dest_root / m.name).resolve()
                if target != dest_root and dest_root not in target.parents:
                    raise RegistryError(f"archive member escapes root: {m.name!r}", code="unsafe_archive")
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not m.isfile():
                    raise RegistryError(f"unsupported archive member: {m.name!r}", code="unsafe_archive")
                count += 1
                total += m.size
                if count > _MAX_ARCHIVE_FILES or total > _MAX_EXTRACTED_BYTES:
                    raise RegistryError("archive exceeds safety limits", code="unsafe_archive")
                fh = tf.extractfile(m)
                if fh is None:
                    raise RegistryError(f"cannot read {m.name!r}", code="corrupt_archive")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(fh.read())
    except RegistryError:
        raise
    except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError) as exc:
        raise RegistryError(f"cannot extract archive: {exc}", code="corrupt_archive") from exc

    entries = [p for p in dest_root.iterdir() if not p.name.startswith(".")]
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else dest_root


def fetch_registry(
    url: str | None = None,
    *,
    public_key_hex: str | None = None,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    target_url = get_registry_url(url)
    fetch_fn = fetcher or (lambda u: _default_fetch(u, max_bytes=_MAX_REGISTRY_BYTES))
    raw = fetch_fn(target_url)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RegistryError(f"registry at {target_url} is not valid JSON: {exc}", code="invalid_json") from exc
    verify_registry_document(doc, public_key_hex=public_key_hex)
    return doc


def search_registry(
    query: str = "",
    *,
    url: str | None = None,
    public_key_hex: str | None = None,
    fetcher: Fetcher | None = None,
) -> list[dict[str, Any]]:
    doc = fetch_registry(url=url, public_key_hex=public_key_hex, fetcher=fetcher)
    q = (query or "").strip().lower()
    hits: list[dict[str, Any]] = []
    for entry in doc.get("packs") or []:
        if not isinstance(entry, dict):
            continue
        if not q:
            hits.append(entry)
            continue
        hay = [
            str(entry.get("slug") or ""),
            str(entry.get("id") or ""),
            str(entry.get("name") or ""),
            str(entry.get("summary") or ""),
            *(str(t) for t in (entry.get("tags") or [])),
            *(str(t) for t in (entry.get("tools") or [])),
        ]
        if any(q in h.lower() for h in hay):
            hits.append(entry)
    return hits


def download_and_verify_pack(
    slug: str,
    stage_dir: Path,
    *,
    url: str | None = None,
    public_key_hex: str | None = None,
    allow_community: bool = False,
    fetcher: Fetcher | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Fetch, verify (awseal Ed25519 + SHA-256), and safely extract ``<org>/<pack>`` into *stage_dir*."""
    org, pack_id, version = parse_slug(slug)
    registry_url = get_registry_url(url)
    doc = fetch_registry(url=registry_url, public_key_hex=public_key_hex, fetcher=fetcher)

    want_slug = f"{org}/{pack_id}"
    entry = next(
        (
            p for p in (doc.get("packs") or [])
            if isinstance(p, dict)
            and str(p.get("slug") or "").lower() == want_slug
            and (not version or str(p.get("version") or "") == version)
        ),
        None,
    )
    if entry is None:
        raise RegistryError(f"pack {slug!r} not found in signed registry", code="not_found")

    trust = str(entry.get("trust") or ("official" if org in FIRST_PARTY_ORGS else "community"))
    if (org not in FIRST_PARTY_ORGS or trust != "official") and not allow_community:
        raise RegistryError(
            f"{entry['slug']!r} is a community pack; pass --allow-community to install",
            code="community_consent_required",
        )

    download_url = _resolve_download_url(registry_url, entry)
    fetch_fn = fetcher or (lambda u: _default_fetch(u, max_bytes=_MAX_ARCHIVE_BYTES))
    try:
        archive_bytes = fetch_fn(download_url)
    except RegistryError as exc:
        inline_b64 = str(entry.get("archive_b64") or "").strip()
        if exc.code in ("http_401", "http_403", "http_404") and inline_b64:
            try:
                archive_bytes = base64.b64decode(inline_b64, validate=True)
            except Exception as b64_exc:  # noqa: BLE001
                raise RegistryError(f"corrupt inline archive_b64: {b64_exc}", code="corrupt_archive") from b64_exc
        else:
            raise

    archive_verdict = verify_pack_archive(archive_bytes, entry, public_key_hex=public_key_hex)
    extracted = _safe_extract(archive_bytes, stage_dir)
    seal_verdict = verify_extracted_pack(extracted, entry, public_key_hex=public_key_hex)

    return extracted, {
        "slug": entry["slug"],
        "org": org,
        "id": pack_id,
        "version": str(entry.get("version") or ""),
        "license": str(entry.get("license") or ""),
        "sha256": archive_verdict["sha256"],
        "tree_digest": seal_verdict["tree_digest"],
        "public_key": archive_verdict["public_key"],
        "registry_url": registry_url,
        "download_url": download_url,
        "signature": "verified",
    }
