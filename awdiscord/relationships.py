"""Persistent Discord relationship memory for awdiscord bots (leaf-safe stdlib).

Stores per-user conversation memory under ``/state/discord_relationships.json``
(env ``AWDISCORD_RELATIONSHIPS_PATH``) so all 8 Discord bots remember who they
are talking to across restarts, inject compact relationship context into the
system prompt, and mirror interactions fail-soft to Genesis
``POST /social/x/relationships/record`` (feeding the unified cross-platform
Social Graph, Knowledge Graph, and LearnedWorldModel).
"""

from __future__ import annotations

import json
import os
import re
import ssl
import tempfile
import threading
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_STOPWORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "just",
    "your", "about", "what", "when", "where", "will", "into", "more", "than",
    "they", "them", "their", "there", "been", "being", "some", "very", "also",
    "only", "like", "make", "much", "over", "such", "here", "does", "dont",
    "aither", "please", "thanks", "thank", "http", "https",
})

_LOCK = threading.RLock()


def _default_path() -> Path:
    env = os.environ.get("AWDISCORD_RELATIONSHIPS_PATH")
    if env:
        return Path(env)
    if Path("/state").is_dir():
        return Path("/state/discord_relationships.json")
    return Path.home() / ".aither" / "discord_relationships.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_user(user: str) -> str:
    s = str(user or "").strip().lstrip("@").lower()
    s = re.sub(r"\s+", "_", s)
    return s[:128]


def _extract_topics(text: str, limit: int = 5) -> List[str]:
    words = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,24}", (text or "").lower())
    filtered = [w for w in words if w not in _STOPWORDS and not w.startswith("http")]
    if not filtered:
        return []
    return [w for w, _ in Counter(filtered).most_common(limit)]


def _stage(turns: int) -> str:
    if turns >= 25:
        return "ally"
    if turns >= 10:
        return "collaborator"
    if turns >= 3:
        return "peer"
    if turns >= 1:
        return "acquainted"
    return "stranger"


def _load(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "people": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("people"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "people": {}}


def _save(path: Path, data: Dict[str, Any]) -> None:
    data["updated_at"] = _now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".disc_rel_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def relationship_prompt_line(user: str, path: Optional[Path] = None) -> str:
    """Return a compact 1-line relationship memory cue for the system prompt."""
    key = _norm_user(user)
    if not key:
        return ""
    p = path or _default_path()
    with _LOCK:
        rec = (_load(p).get("people") or {}).get(key)
    if not isinstance(rec, dict):
        return ""
    turns = int(rec.get("turns", 0))
    if turns <= 0:
        return ""
    topics = [
        k for k, _ in sorted((rec.get("topics") or {}).items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]
    topic_str = ",".join(topics) if topics else "-"
    last_snippet = ""
    recent = rec.get("recent") or []
    if recent:
        last_snippet = f" last_topic={str(recent[-1].get('prompt') or '')[:70]!r}"
    return (
        f"[RELATIONSHIP MEMORY] You are talking to `{rec.get('display_name') or user}` "
        f"(Discord stage={rec.get('stage', _stage(turns))}, turns={turns}, "
        f"topics=[{topic_str}]{last_snippet}). Remember past context naturally without reciting metadata."
    )


def _mirror_to_genesis(user: str, prompt: str, reply: str, persona: str) -> None:
    """Fire-and-forget sync to Genesis unified relationship graph + World Model."""
    url = os.environ.get(
        "AWDISCORD_RELATIONSHIP_SYNC_URL",
        "https://aitheros-genesis-lb:8001/social/x/relationships/record",
    ).strip()
    if not url:
        return
    try:
        payload = {
            "platform": "discord",
            "handle": user,
            "display_name": user,
            "action": "message",
            "text": str(prompt or "")[:180],
            "reply_text": str(reply or "")[:200],
            "channel": persona or "aither",
        }
        hdrs = {"Content-Type": "application/json", "X-Caller-Type": "platform"}
        key = os.environ.get("AITHER_INTERNAL_KEY") or os.environ.get("INTERNAL_API_KEY") or ""
        if key:
            hdrs["X-Internal-Key"] = key
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req, context=ssl._create_unverified_context(), timeout=1.5):
            pass
    except Exception:
        pass


def record_discord_turn(
    user: str,
    prompt: str,
    reply: str,
    *,
    persona: str = "aither",
    path: Optional[Path] = None,
    sync_genesis: bool = True,
) -> Optional[Dict[str, Any]]:
    """Persist one Discord conversation turn into durable relationship memory."""
    key = _norm_user(user)
    if not key:
        return None
    p = path or _default_path()
    now = _now_iso()
    with _LOCK:
        data = _load(p)
        people = data.setdefault("people", {})
        rec = people.get(key)
        if not isinstance(rec, dict):
            rec = {
                "handle": key,
                "display_name": str(user).strip(),
                "first_seen": now,
                "last_seen": now,
                "turns": 0,
                "stage": "stranger",
                "topics": {},
                "recent": [],
            }
            people[key] = rec
        rec["last_seen"] = now
        rec["turns"] = int(rec.get("turns", 0)) + 1
        rec["stage"] = _stage(rec["turns"])
        tmap = rec.setdefault("topics", {})
        for t in _extract_topics(f"{prompt} {reply}"):
            tmap[t] = int(tmap.get(t, 0)) + 1
        if len(tmap) > 24:
            rec["topics"] = dict(sorted(tmap.items(), key=lambda kv: kv[1], reverse=True)[:24])
        recent = rec.setdefault("recent", [])
        recent.append({
            "at": now,
            "persona": persona,
            "prompt": str(prompt or "")[:160],
            "reply": str(reply or "")[:180],
        })
        del recent[:-10]
        _save(p, data)

    if sync_genesis:
        threading.Thread(
            target=_mirror_to_genesis,
            args=(str(user).strip(), prompt, reply, persona),
            daemon=True,
        ).start()
    return rec
