"""Voice DJ deck and real-time auto-ducking PCM mixer for Discord voice calls.

Discord's ``VoiceClient.play`` accepts one ``AudioSource`` at a time. Playing
music straight into ``vc.play`` would cut Aither's own voice off (and every
spoken answer would kill the music). :class:`AudioMixer` solves that in one
stdlib-only source:

* **Music channel** -- streams 48 kHz stereo int16 PCM from ``ffmpeg`` (fed by
  ``yt-dlp`` or a direct HTTP(S) audio stream, with optional ``-ss`` seek for
  live Now Playing sync), prebuffered on a background thread so network jitter
  never stutters Discord's 20 ms send loop.
* **Speech / SFX channel** -- accepts Aither's TTS clips from :class:`_Player`.
  While Aither speaks, the mixer smoothly ducks the music down to
  ``duck_gain`` (~20%) over ~160 ms, mixes her voice cleanly over the music
  with saturating int16 addition, and smoothly ramps the music back up over
  ~440 ms when she finishes. Barge-in cancels ONLY the speech overlay, leaving
  the music untouched.

No ``discord.py`` import is required here so unit tests run offline and fast.
"""
from __future__ import annotations

import array
import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop
except ImportError:  # pragma: no cover - Python 3.13+ fallback below
    audioop = None


#: Discord voice PCM format: 48 kHz, stereo, signed 16-bit LE, 20 ms frames.
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
FRAME_MS = 20
FRAME_SAMPLES = (SAMPLE_RATE * FRAME_MS) // 1000  # 960 stereo frames
FRAME_BYTES = FRAME_SAMPLES * CHANNELS * SAMPLE_WIDTH  # 3840 bytes
_SILENCE_FRAME = b"\x00" * FRAME_BYTES

#: Comfortable background music level (45%) and ducked level while Aither speaks (20%).
DEFAULT_VOLUME = 0.45
DEFAULT_DUCK_GAIN = 0.20
DUCK_ATTACK_FRAMES = 8     # ~160 ms ramp down
DUCK_RELEASE_FRAMES = 22   # ~440 ms ramp up
FADE_IN_FRAMES = 25        # ~500 ms smooth track start
IDLE_DETACH_FRAMES = 500   # ~10 s silent before detaching mixer
MAX_QUEUE = 50

#: Component custom_id prefix for the interactive Now Playing card & modal.
DJ_CUSTOM_PREFIX = "dj:"
DJ_MODAL_REQUEST = "dj:modal:request"

#: Direct audio stream extensions ffmpeg can read without yt-dlp.
_DIRECT_AUDIO_EXTS = (
    ".mp3", ".ogg", ".opus", ".flac", ".wav", ".m4a", ".aac", ".m3u8", ".pls",
)

#: Phrases starting with "play" that are ordinary speech, not song requests.
_NOT_A_SONG = re.compile(
    r"^(?:along|nice|fair|dumb|dead|around|hard to get|devil'?s advocate|"
    r"it by ear|it safe|it cool|with (?:me|us|fire)|a game|games|chess|dnd|d&d|"
    r"dnd with|tabletop|the role|a role|part|catch|pretend)\b",
    re.IGNORECASE,
)


class TrackResolveError(RuntimeError):
    """Raised when a requested track cannot be resolved to a playable stream."""


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def scale_pcm(pcm: bytes, gain: float) -> bytes:
    """Scale 16-bit little-endian PCM by ``gain`` (0.0..2.0)."""
    if not pcm or gain <= 0.001:
        return b"\x00" * len(pcm)
    if abs(gain - 1.0) <= 0.001:
        return pcm
    if audioop is not None:
        return audioop.mul(pcm, SAMPLE_WIDTH, gain)
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    for i, s in enumerate(samples):
        v = int(s * gain)
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        samples[i] = v
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def mix_pcm(a: bytes, b: bytes) -> bytes:
    """Sum two equal-length int16 LE PCM frames with clamping (no wraparound)."""
    if not a:
        return b
    if not b:
        return a
    if len(a) != len(b):
        n = max(len(a), len(b))
        if len(a) < n:
            a = a + b"\x00" * (n - len(a))
        if len(b) < n:
            b = b + b"\x00" * (n - len(b))
    if audioop is not None:
        return audioop.add(a, b, SAMPLE_WIDTH)
    sa = array.array("h")
    sb = array.array("h")
    sa.frombytes(a)
    sb.frombytes(b)
    if sys.byteorder != "little":
        sa.byteswap()
        sb.byteswap()
    for i in range(len(sa)):
        v = sa[i] + sb[i]
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        sa[i] = v
    if sys.byteorder != "little":
        sa.byteswap()
    return sa.tobytes()


def format_duration(seconds: float) -> str:
    """Format seconds as M:SS or H:MM:SS (or LIVE when <= 0)."""
    s = int(max(0.0, float(seconds or 0.0)))
    if s <= 0:
        return "LIVE"
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def progress_bar(elapsed_s: float, duration_s: float, width: int = 12) -> str:
    """Compact progress bar for Discord embeds."""
    if duration_s <= 0:
        return "🔴 LIVE"
    ratio = _clamp(elapsed_s / duration_s, 0.0, 1.0)
    pos = int(round(ratio * (width - 1)))
    bar = "━" * pos + "●" + "─" * (width - 1 - pos)
    return f"`{format_duration(elapsed_s)}` {bar} `{format_duration(duration_s)}`"


def track_key(title: str, artist: str = "") -> str:
    """Normalized dedupe key for Now Playing sync."""
    clean_t = re.sub(r"\s+", " ", (title or "").strip().lower())
    clean_a = re.sub(r"\s+", " ", (artist or "").strip().lower())
    return f"{clean_a}::{clean_t}" if clean_a else clean_t


# ---------------------------------------------------------------------------
# Spoken DJ command parser
# ---------------------------------------------------------------------------

_DJ_PLAY = re.compile(
    r"^(?:play|put\s+on|spin|throw\s+on|drop\s+on)\s+(?P<query>.+)$",
    re.IGNORECASE,
)
_DJ_QUEUE = re.compile(
    r"^(?:queue(?:\s+up)?|request|add)\s+(?P<query>.+?)(?:\s+to\s+(?:the\s+)?(?:queue|playlist))?$"
    r"|^play\s+(?P<next_query>.+?)\s+next$",
    re.IGNORECASE,
)
_DJ_SKIP = re.compile(
    r"^(?:skip(?:\s+(?:this|the))?(?:\s+(?:song|track|one))?|next\s+(?:song|track))$",
    re.IGNORECASE,
)
_DJ_PAUSE = re.compile(
    r"^pause\s+(?:the\s+)?(?:music|song|track|dj|playback)$",
    re.IGNORECASE,
)
_DJ_RESUME = re.compile(
    r"^(?:resume|unpause|continue)\s+(?:the\s+)?(?:music|song|track|dj|playback)$"
    r"|^unpause$",
    re.IGNORECASE,
)
_DJ_STOP = re.compile(
    r"^(?:stop|kill|shut\s+off|turn\s+off)\s+(?:the\s+)?(?:music|song|track|dj|playback)$",
    re.IGNORECASE,
)
_DJ_VOL_SET = re.compile(
    r"^(?:(?:set\s+)?(?:the\s+)?(?:music\s+)?volume(?:\s+to)?)\s+(?P<pct>\d{1,3})(?:\s*%|\s*percent)?$",
    re.IGNORECASE,
)
_DJ_VOL_UP = re.compile(
    r"^(?:volume\s+up|turn\s+(?:it|the\s+music|the\s+volume)\s+up|louder|pump\s+it\s+up)$",
    re.IGNORECASE,
)
_DJ_VOL_DOWN = re.compile(
    r"^(?:volume\s+down|turn\s+(?:it|the\s+music|the\s+volume)\s+down|quieter|softer|lower\s+(?:the\s+)?volume)$",
    re.IGNORECASE,
)
_DJ_NOW = re.compile(
    r"^(?:what(?:'s|\s+is)\s+(?:playing|this\s+song|this\s+track|on\s+the\s+queue|in\s+the\s+queue)|"
    r"what\s+(?:song|track)\s+is\s+this|who\s+sings\s+this|show\s+(?:the\s+)?queue)$",
    re.IGNORECASE,
)
_DJ_SYNC_ON = re.compile(
    r"^(?:sync(?:\s+(?:up|to|with))?\s+(?:my\s+)?(?:music|spotify|songs?)|"
    r"follow\s+my\s+(?:music|spotify)|listen\s+along(?:\s+with\s+me)?)$",
    re.IGNORECASE,
)
_DJ_SYNC_OFF = re.compile(
    r"^(?:stop\s+sync(?:ing)?(?:\s+(?:my\s+)?music)?|unsync(?:\s+(?:my\s+)?music)?|"
    r"stop\s+following\s+my\s+music)$",
    re.IGNORECASE,
)
_DJ_MODE = re.compile(
    r"^(?:be\s+(?:the|our|my)\s+dj|dj\s+mode(?:\s+(?P<state>on|off))?|"
    r"turn\s+(?P<toggle>on|off)\s+dj\s+mode)$",
    re.IGNORECASE,
)


def parse_dj_command(text: str) -> Tuple[str, str]:
    """Parse a wake-word-stripped spoken utterance into ``(kind, argument)``.

    Returns ``("", "")`` when the utterance is not a DJ command so ordinary
    conversation passes straight through to the agent.
    """
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = re.sub(r"^[\W_]+|[\s.!?,;:]+$", "", t)
    if not t:
        return "", ""

    if _DJ_SKIP.match(t):
        return "dj_skip", ""
    if _DJ_PAUSE.match(t):
        return "dj_pause", ""
    if _DJ_RESUME.match(t):
        return "dj_resume", ""
    if _DJ_STOP.match(t):
        return "dj_stop", ""
    if _DJ_VOL_UP.match(t):
        return "dj_volume", "+15"
    if _DJ_VOL_DOWN.match(t):
        return "dj_volume", "-15"
    m = _DJ_VOL_SET.match(t)
    if m:
        return "dj_volume", m.group("pct")
    if _DJ_NOW.match(t):
        return "dj_now", ""
    if _DJ_SYNC_OFF.match(t):
        return "dj_sync_off", ""
    if _DJ_SYNC_ON.match(t):
        return "dj_sync_on", ""
    m = _DJ_MODE.match(t)
    if m:
        state = (m.group("state") or m.group("toggle") or "on").lower()
        return "dj_mode", state
    m = _DJ_QUEUE.match(t)
    if m:
        q = (m.group("query") or m.group("next_query") or "").strip()
        if q and len(q) <= 180:
            return "dj_queue", q
    m = _DJ_PLAY.match(t)
    if m:
        q = m.group("query").strip()
        if q and len(q) <= 180 and not _NOT_A_SONG.match(q):
            return "dj_play", q
    return "", ""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Track:
    """One playable song or audio stream on the DJ deck."""
    title: str
    artist: str = ""
    url: str = ""
    stream_url: str = ""
    duration_s: float = 0.0
    thumbnail: str = ""
    requested_by: str = ""
    requested_by_id: str = ""
    source: str = "request"  # request | sync | url
    start_at_s: float = 0.0
    started_at: float = 0.0
    paused_elapsed_s: float = 0.0

    def display_title(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} — {self.title}"
        return self.title

    def elapsed_s(self, paused: bool = False, now: Optional[float] = None) -> float:
        if paused:
            return max(0.0, self.paused_elapsed_s)
        if self.started_at <= 0.0:
            return max(0.0, self.start_at_s)
        cur = time.monotonic() if now is None else now
        el = self.paused_elapsed_s + max(0.0, cur - self.started_at)
        if self.duration_s > 0:
            return min(el, self.duration_s)
        return el

    def to_dict(self, paused: bool = False) -> Dict[str, Any]:
        return {
            "title": self.title,
            "artist": self.artist,
            "display": self.display_title(),
            "url": self.url,
            "duration_s": self.duration_s,
            "elapsed_s": round(self.elapsed_s(paused=paused), 1),
            "requested_by": self.requested_by,
            "source": self.source,
        }


@dataclass
class SyncState:
    """Live Now Playing sync state for one guild."""
    enabled: bool = False
    user_id: str = ""
    user_name: str = ""
    source: str = ""          # discord | desktop | ""
    last_key: str = ""
    last_title: str = ""
    last_artist: str = ""
    last_position_s: float = 0.0
    last_playing: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "source": self.source,
            "last_title": self.last_title,
            "last_artist": self.last_artist,
            "last_playing": self.last_playing,
            "updated_at": self.updated_at,
        }


# ---------------------------------------------------------------------------
# Track resolver (yt-dlp / direct HTTP audio streams)
# ---------------------------------------------------------------------------

def _is_http_url(text: str) -> bool:
    try:
        p = urlparse(text.strip())
        return p.scheme in ("http", "https") and bool(p.netloc)
    except ValueError:
        return False


def _is_direct_audio_url(url: str) -> bool:
    try:
        path = (urlparse(url).path or "").lower()
    except ValueError:
        return False
    return any(path.endswith(ext) for ext in _DIRECT_AUDIO_EXTS)


def _score_candidate(entry: Dict[str, Any], want_title: str, want_artist: str,
                     want_duration_s: float = 0.0) -> float:
    """Rank yt-dlp search candidates by title/artist overlap and duration match."""
    cand_title = str(entry.get("track") or entry.get("title") or "").lower()
    cand_artist = str(entry.get("artist") or entry.get("uploader") or "").lower()
    hay = f"{cand_title} {cand_artist}"
    score = 0.0
    t_words = [w for w in re.findall(r"[a-z0-9]+", (want_title or "").lower()) if len(w) > 1]
    a_words = [w for w in re.findall(r"[a-z0-9]+", (want_artist or "").lower()) if len(w) > 1]
    if want_title and want_title.lower() in cand_title:
        score += 6.0
    if t_words:
        score += 5.0 * (sum(1 for w in t_words if w in cand_title) / len(t_words))
    if a_words:
        score += 3.0 * (sum(1 for w in a_words if w in hay) / len(a_words))
    dur = float(entry.get("duration") or 0.0)
    if want_duration_s > 0 and dur > 0:
        diff = abs(dur - want_duration_s)
        if diff <= 8.0:
            score += 4.0
        elif diff <= 25.0:
            score += 2.0
        elif diff > 120.0:
            score -= 3.0
    return score


def resolve_track(
    query: str,
    *,
    requested_by: str = "",
    requested_by_id: str = "",
    source: str = "request",
    start_at_s: float = 0.0,
    timeout: float = 25.0,
    expected_title: str = "",
    expected_artist: str = "",
    expected_duration_s: float = 0.0,
) -> Track:
    """Resolve a song query or URL into a playable :class:`Track`.

    Direct audio stream URLs (``.mp3``, ``.m3u8``, etc.) pass straight to
    ffmpeg. Everything else (song names, YouTube/SoundCloud URLs) is resolved
    via ``yt_dlp`` (Python module if installed, else the ``yt-dlp`` CLI).
    """
    q = (query or "").strip()
    if not q:
        raise TrackResolveError("empty song query")

    if _is_http_url(q) and _is_direct_audio_url(q):
        tail = (urlparse(q).path.rsplit("/", 1)[-1] or q).strip()
        return Track(
            title=tail[:120],
            url=q,
            stream_url=q,
            requested_by=requested_by,
            requested_by_id=requested_by_id,
            source=source if source != "request" else "url",
            start_at_s=max(0.0, float(start_at_s or 0.0)),
        )

    use_multi = bool(not _is_http_url(q) and (expected_title or expected_duration_s > 0))
    target = q if _is_http_url(q) else (f"ytsearch3:{q}" if use_multi else f"ytsearch1:{q}")
    info = _extract_ytdlp(
        target,
        timeout=timeout,
        pick=(lambda entries: max(
            entries,
            key=lambda e: _score_candidate(e, expected_title, expected_artist, expected_duration_s),
        )) if use_multi else None,
    )
    if not info:
        raise TrackResolveError(f"couldn't find anything playable for {q!r}")

    stream_url = str(info.get("url") or "").strip()
    if not stream_url:
        # Pick best audio-only format if top-level url is absent.
        fmts = [f for f in (info.get("formats") or []) if f.get("url")]
        audio_fmts = [
            f for f in fmts
            if (f.get("acodec") or "none") != "none" and (f.get("vcodec") or "none") == "none"
        ]
        chosen = (audio_fmts[-1] if audio_fmts else (fmts[-1] if fmts else {}))
        stream_url = str(chosen.get("url") or "").strip()
    if not stream_url:
        raise TrackResolveError(f"no audio stream found for {q!r}")

    title = str(info.get("track") or info.get("title") or q).strip()[:140]
    artist = str(info.get("artist") or info.get("creator") or info.get("uploader") or "").strip()[:80]
    # Clean common YouTube channel suffix ("Daft Punk - Topic" -> "Daft Punk")
    artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE).strip()
    webpage = str(info.get("webpage_url") or info.get("original_url") or (q if _is_http_url(q) else "")).strip()
    duration = float(info.get("duration") or 0.0)
    thumb = str(info.get("thumbnail") or "").strip()
    return Track(
        title=title,
        artist=artist,
        url=webpage,
        stream_url=stream_url,
        duration_s=duration,
        thumbnail=thumb,
        requested_by=requested_by,
        requested_by_id=requested_by_id,
        source=source,
        start_at_s=max(0.0, float(start_at_s or 0.0)),
    )


def _extract_ytdlp(
    target: str,
    *,
    timeout: float = 25.0,
    pick: Optional[Callable[[List[Dict[str, Any]]], Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Run yt-dlp (in-process module first, CLI fallback) to extract one audio entry."""
    try:
        import yt_dlp  # type: ignore[import-not-found]
    except ImportError:
        yt_dlp = None

    if yt_dlp is not None:
        opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": min(15, max(5, int(timeout))),
            "extract_flat": False,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                data = ydl.extract_info(target, download=False)
        except Exception as exc:  # noqa: BLE001 - wrap cleanly for voice reply
            raise TrackResolveError(f"yt-dlp failed: {str(exc)[:180]}") from exc
        if isinstance(data, dict) and data.get("entries"):
            entries = [e for e in data["entries"] if e]
            if not entries:
                return None
            return pick(entries) if pick is not None else entries[0]
        return data if isinstance(data, dict) else None

    exe = shutil.which("yt-dlp")
    if not exe:
        raise TrackResolveError("yt-dlp is not installed in this bot image")
    cmd = [
        exe, "--no-playlist", "--no-warnings", "-f", "bestaudio/best",
        "-j", "--socket-timeout", "15", target,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise TrackResolveError("song lookup timed out") from exc
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace").strip()[:180]
        raise TrackResolveError(f"yt-dlp failed: {detail or 'no output'}")
    entries = [json.loads(ln) for ln in proc.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]
    if not entries:
        return None
    return pick(entries) if pick is not None else entries[0]


# ---------------------------------------------------------------------------
# PCM stream readers (ffmpeg + memory for tests)
# ---------------------------------------------------------------------------

class BaseTrackStream:
    """Interface for 20 ms 48 kHz stereo PCM frame streams."""

    def read_frame(self) -> Optional[bytes]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class MemoryTrackStream(BaseTrackStream):
    """In-memory PCM stream for fast deterministic unit tests."""

    def __init__(self, pcm: bytes) -> None:
        self._pcm = pcm
        self._pos = 0
        self._closed = False

    def read_frame(self) -> Optional[bytes]:
        if self._closed or self._pos >= len(self._pcm):
            return None
        chunk = self._pcm[self._pos:self._pos + FRAME_BYTES]
        self._pos += len(chunk)
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        return chunk

    def close(self) -> None:
        self._closed = True


class FFmpegTrackStream(BaseTrackStream):
    """Stream an audio URL/file as buffered 20 ms 48 kHz stereo PCM frames."""

    def __init__(self, stream_url: str, *, start_at_s: float = 0.0,
                 buffer_frames: int = 75) -> None:
        self.stream_url = stream_url
        self.start_at_s = max(0.0, float(start_at_s or 0.0))
        self._q: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=max(10, buffer_frames))
        self._closed = threading.Event()
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        if _is_http_url(stream_url):
            cmd += [
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ]
        if self.start_at_s >= 1.0:
            cmd += ["-ss", f"{self.start_at_s:.2f}"]
        cmd += [
            "-i", stream_url,
            "-vn",
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            "-ac", str(CHANNELS),
            "-ar", str(SAMPLE_RATE),
            "pipe:1",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=FRAME_BYTES * 8,
        )
        self._reader = threading.Thread(
            target=self._pump, name="awdiscord-dj-ffmpeg", daemon=True,
        )
        self._reader.start()

    def _pump(self) -> None:
        stdout = self._proc.stdout
        try:
            while not self._closed.is_set() and stdout is not None:
                buf = bytearray()
                while len(buf) < FRAME_BYTES and not self._closed.is_set():
                    chunk = stdout.read(FRAME_BYTES - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                if not buf:
                    break
                if len(buf) < FRAME_BYTES:
                    buf.extend(b"\x00" * (FRAME_BYTES - len(buf)))
                while not self._closed.is_set():
                    try:
                        self._q.put(bytes(buf), timeout=0.1)
                        break
                    except queue.Full:
                        continue
        finally:
            try:
                self._q.put_nowait(None)
            except queue.Full:
                try:
                    self._q.get_nowait()
                    self._q.put_nowait(None)
                except (queue.Empty, queue.Full):
                    pass

    def read_frame(self) -> Optional[bytes]:
        if self._closed.is_set():
            return None
        try:
            item = self._q.get(timeout=0.05)
        except queue.Empty:
            # Underrun while buffering: output silence rather than falsely ending track.
            if self._proc.poll() is not None and self._q.empty():
                return None
            return _SILENCE_FRAME
        return item

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        proc = self._proc
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Real-time 2-channel Auto-Ducking AudioMixer (discord.AudioSource compatible)
# ---------------------------------------------------------------------------

class AudioMixer:
    """Two-channel 48 kHz stereo PCM mixer with smooth auto-ducking.

    Duck-typed as ``discord.AudioSource`` (``read()``, ``is_opus()``,
    ``cleanup()``) so ``vc.play(mixer)`` works directly and tests need no
    ``discord`` import.
    """

    def __init__(
        self,
        *,
        volume: float = DEFAULT_VOLUME,
        duck_gain: float = DEFAULT_DUCK_GAIN,
        auto_detach: bool = True,
        idle_detach_frames: int = IDLE_DETACH_FRAMES,
        on_detach: Optional[Callable[[], None]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._volume = _clamp(volume, 0.0, 1.0)
        self._duck_gain = _clamp(duck_gain, 0.05, 0.85)
        self._duck_env = 1.0
        self._fade_in_pos = FADE_IN_FRAMES
        self._paused = False
        self._closed = False
        self._auto_detach = auto_detach
        self._idle_detach_frames = max(1, int(idle_detach_frames))
        self._idle_frames = 0
        self._on_detach = on_detach

        # Channel A: Music
        self._music: Optional[BaseTrackStream] = None
        self._music_on_end: Optional[Callable[[], None]] = None

        # Channel B: Speech / SFX overlay
        self._speech_pcm: bytes = b""
        self._speech_pos: int = 0
        self._speech_after: Optional[Callable[[Optional[Exception]], None]] = None
        self._human_duck_until: float = 0.0

    # -- discord.AudioSource protocol ----------------------------------------
    def is_opus(self) -> bool:
        return False

    @property
    def active(self) -> bool:
        with self._lock:
            return not self._closed

    @property
    def has_music(self) -> bool:
        with self._lock:
            return self._music is not None

    @property
    def speaking(self) -> bool:
        with self._lock:
            return bool(self._speech_pcm and self._speech_pos < len(self._speech_pcm))

    @property
    def duck_envelope(self) -> float:
        with self._lock:
            return self._duck_env

    @property
    def volume(self) -> float:
        with self._lock:
            return self._volume

    def set_volume(self, volume: float) -> float:
        with self._lock:
            self._volume = _clamp(volume, 0.0, 1.0)
            return self._volume

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            if not self._paused:
                self._fade_in_pos = 0
                self._idle_frames = 0

    def set_music(
        self,
        stream: Optional[BaseTrackStream],
        on_end: Optional[Callable[[], None]] = None,
    ) -> None:
        old = None
        with self._lock:
            old = self._music
            self._music = stream
            self._music_on_end = on_end
            self._paused = False
            self._fade_in_pos = 0
            self._idle_frames = 0
            self._closed = False
        if old is not None and old is not stream:
            old.close()

    def clear_music(self) -> None:
        old = None
        with self._lock:
            old = self._music
            self._music = None
            self._music_on_end = None
            self._paused = False
        if old is not None:
            old.close()

    def play_speech(
        self,
        pcm48k: bytes,
        after: Optional[Callable[[Optional[Exception]], None]] = None,
    ) -> None:
        """Overlay a 48 kHz stereo PCM speech clip over the music (auto-ducks)."""
        prev_after = None
        with self._lock:
            prev_after = self._speech_after
            self._speech_pcm = pcm48k or b""
            self._speech_pos = 0
            self._speech_after = after
            self._idle_frames = 0
        if prev_after is not None:
            self._fire(prev_after, None)
        if not pcm48k and after is not None:
            with self._lock:
                if self._speech_after is after:
                    self._speech_after = None
            self._fire(after, None)

    def stop_speech(self) -> None:
        """Stop ONLY the speech overlay (barge-in); music keeps playing."""
        after = None
        with self._lock:
            after = self._speech_after
            self._speech_pcm = b""
            self._speech_pos = 0
            self._speech_after = None
        if after is not None:
            self._fire(after, None)

    def duck_for_human(self, duration_s: float = 0.6) -> None:
        """Briefly duck music while a human is talking to Aither."""
        until = time.monotonic() + max(0.0, float(duration_s))
        with self._lock:
            if until > self._human_duck_until:
                self._human_duck_until = until

    def close(self) -> None:
        old_music = None
        after = None
        with self._lock:
            self._closed = True
            old_music, self._music = self._music, None
            self._music_on_end = None
            after, self._speech_after = self._speech_after, None
            self._speech_pcm = b""
            self._speech_pos = 0
        if old_music is not None:
            old_music.close()
        if after is not None:
            self._fire(after, None)

    def cleanup(self) -> None:
        self.close()
        cb = self._on_detach
        if cb is not None:
            self._on_detach = None
            self._fire(cb)

    @staticmethod
    def _fire(fn: Callable, *args) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - callbacks must never crash audio thread
            pass

    def read(self) -> bytes:
        """Produce one 20 ms (3840 byte) mixed stereo PCM frame for Discord."""
        finished_speech = None
        finished_music_cb = None
        detach_now = False

        with self._lock:
            if self._closed:
                return b""

            # 1. Speech channel
            speech_frame = b""
            if self._speech_pcm and self._speech_pos < len(self._speech_pcm):
                end = self._speech_pos + FRAME_BYTES
                speech_frame = self._speech_pcm[self._speech_pos:end]
                self._speech_pos = end
                if len(speech_frame) < FRAME_BYTES:
                    speech_frame += b"\x00" * (FRAME_BYTES - len(speech_frame))
                if self._speech_pos >= len(self._speech_pcm):
                    finished_speech = self._speech_after
                    self._speech_pcm = b""
                    self._speech_pos = 0
                    self._speech_after = None

            # 2. Smooth auto-ducking envelope
            want_duck = bool(speech_frame) or (time.monotonic() < self._human_duck_until)
            if want_duck:
                step = (1.0 - self._duck_gain) / max(1, DUCK_ATTACK_FRAMES)
                self._duck_env = max(self._duck_gain, self._duck_env - step)
            else:
                step = (1.0 - self._duck_gain) / max(1, DUCK_RELEASE_FRAMES)
                self._duck_env = min(1.0, self._duck_env + step)

            # 3. Music channel
            music_stream = self._music
            paused = self._paused
            volume = self._volume
            duck_env = self._duck_env
            fade_scale = 1.0
            if self._fade_in_pos < FADE_IN_FRAMES:
                self._fade_in_pos += 1
                fade_scale = self._fade_in_pos / float(FADE_IN_FRAMES)

        music_frame: Optional[bytes] = None
        if music_stream is not None and not paused:
            music_frame = music_stream.read_frame()
            if music_frame is None:
                with self._lock:
                    if self._music is music_stream:
                        self._music = None
                        finished_music_cb, self._music_on_end = self._music_on_end, None
                music_stream.close()

        # Fire end callbacks off the lock
        if finished_speech is not None:
            self._fire(finished_speech, None)
        if finished_music_cb is not None:
            threading.Thread(
                target=self._fire, args=(finished_music_cb,),
                name="awdiscord-dj-next", daemon=True,
            ).start()

        # 4. Mix channels
        has_music_audio = music_frame is not None
        if has_music_audio or speech_frame:
            with self._lock:
                self._idle_frames = 0
            if has_music_audio:
                eff_gain = volume * duck_env * fade_scale
                scaled = scale_pcm(music_frame, eff_gain)
                return mix_pcm(scaled, speech_frame) if speech_frame else scaled
            return speech_frame

        # Neither music nor speech active
        with self._lock:
            if self._music is None and not self._speech_pcm:
                self._idle_frames += 1
                if self._auto_detach and self._idle_frames >= self._idle_detach_frames:
                    self._closed = True
                    detach_now = True
        if detach_now:
            return b""
        return _SILENCE_FRAME


# ---------------------------------------------------------------------------
# Per-guild DJ Deck
# ---------------------------------------------------------------------------

class DJDeck:
    """Manages queue, playback, auto-ducking mixer, Now Playing card, and sync."""

    def __init__(
        self,
        guild_id: str,
        channel_id: str,
        *,
        attach_mixer: Callable[[AudioMixer], bool],
        say: Callable[[str], None],
        emote: Optional[Callable[[str], bool]] = None,
        post_card: Optional[Callable[[str, str, Dict[str, Any]], str]] = None,
        on_status_change: Optional[Callable[[str, str], None]] = None,
        log: Optional[Callable[..., None]] = None,
        resolver: Optional[Callable[..., Track]] = None,
        stream_factory: Optional[Callable[[Track], BaseTrackStream]] = None,
        volume: Optional[float] = None,
        duck_gain: Optional[float] = None,
    ) -> None:
        self.guild_id = str(guild_id)
        self.channel_id = str(channel_id)
        self._attach_mixer = attach_mixer
        self._say = say
        self._emote = emote
        self._post_card = post_card
        self._on_status_change = on_status_change
        self._log = log or (lambda **_: None)
        self._resolver = resolver or resolve_track
        self._stream_factory = stream_factory or (
            lambda t: FFmpegTrackStream(t.stream_url, start_at_s=t.start_at_s)
        )

        env_vol = _clamp(
            float(os.getenv("AWDISCORD_DJ_VOLUME", str(DEFAULT_VOLUME)) or DEFAULT_VOLUME),
            0.05, 1.0,
        ) if volume is None else _clamp(volume, 0.05, 1.0)
        env_duck = _clamp(
            float(os.getenv("AWDISCORD_DJ_DUCK_GAIN", str(DEFAULT_DUCK_GAIN)) or DEFAULT_DUCK_GAIN),
            0.05, 0.85,
        ) if duck_gain is None else _clamp(duck_gain, 0.05, 0.85)

        self._lock = threading.RLock()
        self.volume = env_vol
        self.duck_gain = env_duck
        self.dj_mode = True
        self.paused = False
        self.current: Optional[Track] = None
        self.queue: List[Track] = []
        self.history: List[Track] = []
        self.sync = SyncState()
        self.card_channel_id = str(channel_id)
        self.card_message_id = ""
        self._mixer: Optional[AudioMixer] = None
        self._play_seq = 0

    @property
    def mixer(self) -> Optional[AudioMixer]:
        with self._lock:
            if self._mixer is not None and self._mixer.active:
                return self._mixer
            return None

    @property
    def playing(self) -> bool:
        with self._lock:
            return self.current is not None and not self.paused

    def _ensure_mixer(self) -> AudioMixer:
        with self._lock:
            m = self._mixer
            if m is not None and m.active:
                return m
            m = AudioMixer(
                volume=self.volume,
                duck_gain=self.duck_gain,
                on_detach=self._on_mixer_detach,
            )
            self._mixer = m
        ok = self._attach_mixer(m)
        if not ok:
            m.close()
            with self._lock:
                if self._mixer is m:
                    self._mixer = None
            raise RuntimeError("not connected to a voice channel")
        return m

    def _on_mixer_detach(self) -> None:
        with self._lock:
            if self._mixer is not None and not self._mixer.active:
                self._mixer = None

    # -- requests & queue ----------------------------------------------------
    def request(
        self,
        query: str,
        user_name: str = "",
        user_id: str = "",
        *,
        play_now: bool = False,
        start_at_s: float = 0.0,
        source: str = "request",
        announce: bool = True,
        expected_title: str = "",
        expected_artist: str = "",
        expected_duration_s: float = 0.0,
    ) -> Tuple[Track, bool]:
        """Resolve and enqueue (or immediately start) ``query``.

        Returns ``(track, started_now)``.
        """
        t0 = time.monotonic()
        extra: Dict[str, Any] = {}
        if expected_title:
            extra["expected_title"] = expected_title
        if expected_artist:
            extra["expected_artist"] = expected_artist
        if expected_duration_s > 0:
            extra["expected_duration_s"] = expected_duration_s
        track = self._resolver(
            query,
            requested_by=user_name,
            requested_by_id=str(user_id),
            source=source,
            start_at_s=start_at_s,
            **extra,
        )
        # Compensate sync offset for yt-dlp lookup time so playback lands on beat.
        if source == "sync" and start_at_s > 0.0:
            track.start_at_s = start_at_s + (time.monotonic() - t0)
            if track.duration_s > 0 and track.start_at_s >= track.duration_s - 3:
                track.start_at_s = max(0.0, track.duration_s - 5)

        started_now = False
        with self._lock:
            if play_now or self.current is None:
                started_now = True
            else:
                if len(self.queue) >= MAX_QUEUE:
                    raise RuntimeError(f"DJ queue is full ({MAX_QUEUE} tracks)")
                self.queue.append(track)

        if started_now:
            self._start_track(track, announce=announce)
        else:
            self._log(
                event="dj_queued", guild=self.guild_id, title=track.display_title(),
                user=user_name, queue_len=len(self.queue),
            )
            self.refresh_card()
        return track, started_now

    def _start_track(self, track: Track, *, announce: bool = True) -> None:
        with self._lock:
            if self.current is not None:
                self.history.append(self.current)
                self.history = self.history[-25:]
            self.current = track
            self.paused = False
            track.paused_elapsed_s = track.start_at_s
            track.started_at = time.monotonic()
            self._play_seq += 1
            seq = self._play_seq

        mixer = self._ensure_mixer()
        stream = self._stream_factory(track)
        mixer.set_volume(self.volume)
        mixer.set_music(stream, on_end=lambda: self._on_track_end(seq))

        self._log(
            event="dj_play", guild=self.guild_id, title=track.display_title(),
            user=track.requested_by, source=track.source,
            start_at_s=round(track.start_at_s, 1),
        )
        if self._emote is not None and self.dj_mode:
            try:
                self._emote("DANCE")
            except Exception:  # noqa: BLE001
                pass
        if announce and self.dj_mode:
            self._announce_track(track)
        self.refresh_card()

    def _announce_track(self, track: Track) -> None:
        who = f" for {track.requested_by}" if track.requested_by else ""
        if track.source == "sync":
            line = f"Synced up — spinning {track.display_title()}."
        else:
            line = f"Now playing {track.display_title()}{who}."
        try:
            self._say(line)
        except Exception:  # noqa: BLE001
            pass

    def _on_track_end(self, seq: int) -> None:
        next_track = None
        with self._lock:
            if seq != self._play_seq:
                return  # a skip or new track already replaced this one
            if self.current is not None:
                self.history.append(self.current)
                self.history = self.history[-25:]
                self.current = None
            if self.queue:
                next_track = self.queue.pop(0)
        if next_track is not None:
            try:
                self._start_track(next_track, announce=True)
            except Exception as exc:  # noqa: BLE001
                self._log(
                    event="dj_next_error", guild=self.guild_id,
                    title=next_track.display_title(), error=str(exc)[:160],
                )
                self._on_track_end(self._play_seq)
        else:
            self._log(event="dj_queue_empty", guild=self.guild_id)
            self.refresh_card()

    def skip(self) -> Optional[Track]:
        """Skip current track and start the next queued track (if any)."""
        next_track = None
        with self._lock:
            self._play_seq += 1
            if self.current is not None:
                self.history.append(self.current)
                self.history = self.history[-25:]
                self.current = None
            self.paused = False
            mixer = self.mixer
            if self.queue:
                next_track = self.queue.pop(0)
        if next_track is not None:
            self._start_track(next_track, announce=True)
            return next_track
        if mixer is not None:
            mixer.clear_music()
        self.refresh_card()
        return None

    def pause(self) -> bool:
        with self._lock:
            if self.current is None or self.paused:
                return False
            self.current.paused_elapsed_s = self.current.elapsed_s(paused=False)
            self.paused = True
            mixer = self.mixer
        if mixer is not None:
            mixer.set_paused(True)
        self.refresh_card()
        return True

    def resume(self) -> bool:
        with self._lock:
            if self.current is None or not self.paused:
                return False
            self.current.started_at = time.monotonic()
            self.paused = False
            mixer = self.mixer
        if mixer is not None:
            mixer.set_paused(False)
        self.refresh_card()
        return True

    def toggle_pause(self) -> bool:
        """Toggle pause state; returns True if now paused."""
        with self._lock:
            if self.paused:
                self.resume()
                return False
            self.pause()
            return True

    def stop(self) -> None:
        """Stop playback, clear the queue, and disable live sync."""
        with self._lock:
            self._play_seq += 1
            self.current = None
            self.queue.clear()
            self.paused = False
            self.sync.enabled = False
            mixer = self.mixer
        if mixer is not None:
            mixer.clear_music()
        self._log(event="dj_stop", guild=self.guild_id)
        self.refresh_card()

    def set_volume(self, pct: int) -> int:
        clamped = int(_clamp(pct, 5, 100))
        with self._lock:
            self.volume = clamped / 100.0
            mixer = self.mixer
        if mixer is not None:
            mixer.set_volume(self.volume)
        self.refresh_card()
        return clamped

    def adjust_volume(self, delta_pct: int) -> int:
        return self.set_volume(int(round(self.volume * 100)) + int(delta_pct))

    def clear_queue(self) -> int:
        with self._lock:
            n = len(self.queue)
            self.queue.clear()
        self.refresh_card()
        return n

    def shuffle(self) -> int:
        with self._lock:
            random.shuffle(self.queue)
            n = len(self.queue)
        self.refresh_card()
        return n

    def set_dj_mode(self, enabled: bool) -> bool:
        with self._lock:
            self.dj_mode = bool(enabled)
        self.refresh_card()
        return self.dj_mode

    # -- Live Now Playing Sync (Discord Spotify + Windows SMTC bridge) -------
    def enable_sync(self, user_id: str = "", user_name: str = "",
                    source: str = "auto") -> SyncState:
        with self._lock:
            self.sync.enabled = True
            if user_id:
                self.sync.user_id = str(user_id)
            if user_name:
                self.sync.user_name = str(user_name)
            self.sync.source = source
            self.sync.last_key = ""  # force immediate pickup of current track
            self.sync.updated_at = time.time()
            state = self.sync
        self._log(
            event="dj_sync_enabled", guild=self.guild_id,
            user_id=state.user_id, user=state.user_name, source=source,
        )
        self.refresh_card()
        return state

    def disable_sync(self) -> SyncState:
        with self._lock:
            self.sync.enabled = False
            self.sync.updated_at = time.time()
            state = self.sync
        self._log(event="dj_sync_disabled", guild=self.guild_id)
        self.refresh_card()
        return state

    def on_now_playing(
        self,
        title: str,
        artist: str = "",
        *,
        album: str = "",
        position_s: float = 0.0,
        duration_s: float = 0.0,
        playing: bool = True,
        user_id: str = "",
        user_name: str = "",
        source: str = "desktop",
        auto_enable: bool = False,
    ) -> Dict[str, Any]:
        """Handle a live Now Playing update from Discord presence or desktop bridge."""
        title = (title or "").strip()
        artist = (artist or "").strip()
        with self._lock:
            if auto_enable and not self.sync.enabled:
                self.sync.enabled = True
                if user_id:
                    self.sync.user_id = str(user_id)
                if user_name:
                    self.sync.user_name = str(user_name)
            if not self.sync.enabled:
                return {"action": "ignored", "reason": "sync is off"}
            # If sync is locked to one Discord user, ignore other Discord users'
            # presence updates (desktop bridge updates from the host always pass).
            if (source == "discord" and self.sync.user_id and user_id
                    and str(user_id) != self.sync.user_id):
                return {"action": "ignored", "reason": "different user"}
            self.sync.source = source or self.sync.source
            self.sync.updated_at = time.time()
            if not title:
                return {"action": "ignored", "reason": "no title"}

            key = track_key(title, artist)
            same_track = (key == self.sync.last_key and self.current is not None)
            prev_playing = self.sync.last_playing
            self.sync.last_title = title
            self.sync.last_artist = artist
            self.sync.last_position_s = max(0.0, float(position_s or 0.0))
            self.sync.last_playing = bool(playing)
            who = user_name or self.sync.user_name or "you"
            who_id = str(user_id or self.sync.user_id)

        if not playing:
            if same_track and not self.paused:
                self.pause()
                return {"action": "paused", "title": title, "artist": artist}
            return {"action": "idle", "title": title, "artist": artist}

        if same_track:
            if not prev_playing or self.paused:
                self.resume()
                return {"action": "resumed", "title": title, "artist": artist}
            # Re-seek only on a deliberate scrub (>10s drift)
            cur_el = self.current.elapsed_s(paused=False) if self.current else 0.0
            if position_s > 0 and abs(position_s - cur_el) > 10.0:
                with self._lock:
                    self.sync.last_key = ""  # fall through to re-seek below
            else:
                return {"action": "unchanged", "title": title, "artist": artist}

        # New track (or large seek): resolve and play immediately at position_s
        query = f"{artist} {title}".strip() if artist else title
        with self._lock:
            self.sync.last_key = key
        track, _ = self.request(
            query,
            user_name=who,
            user_id=who_id,
            play_now=True,
            start_at_s=max(0.0, float(position_s or 0.0)),
            source="sync",
            announce=True,
            expected_title=title,
            expected_artist=artist,
            expected_duration_s=duration_s,
        )
        # Preserve clean metadata from the synced player when yt-dlp returns a noisy title
        with self._lock:
            if self.current is track:
                track.title = title
                if artist:
                    track.artist = artist
                if duration_s > 0 and track.duration_s <= 0:
                    track.duration_s = duration_s
        self.refresh_card()
        return {"action": "playing", "track": track.to_dict(paused=self.paused)}

    # -- Status & interactive Now Playing card -------------------------------
    def spoken_status(self) -> str:
        with self._lock:
            cur = self.current
            qlen = len(self.queue)
            paused = self.paused
            sync_on = self.sync.enabled
        if cur is None:
            if sync_on:
                return "Nothing playing yet, and I'm synced to your music — hit play on your player or request a song."
            return "Nothing is playing right now. Say Aither, play, followed by a song or artist."
        state = "Paused on" if paused else "Playing"
        extra = f" with {qlen} more in the queue" if qlen else ""
        return f"{state} {cur.display_title()}{extra}."

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "guild_id": self.guild_id,
                "channel_id": self.channel_id,
                "playing": self.playing,
                "paused": self.paused,
                "volume_pct": int(round(self.volume * 100)),
                "dj_mode": self.dj_mode,
                "mixer_active": self.mixer is not None,
                "current": self.current.to_dict(paused=self.paused) if self.current else None,
                "queue": [t.to_dict() for t in self.queue[:15]],
                "queue_len": len(self.queue),
                "sync": self.sync.to_dict(),
            }

    def render_card(self) -> Dict[str, Any]:
        """Build the Discord embed + interactive button rows for the DJ deck."""
        with self._lock:
            cur = self.current
            q = list(self.queue)
            paused = self.paused
            vol = int(round(self.volume * 100))
            dj_mode = self.dj_mode
            sync = self.sync

        if cur is not None:
            heading = "⏸️ Paused" if paused else "🎧 Now Playing"
            color = 0xF59E0B if paused else 0x7C3AED
            title_line = f"**[{cur.display_title()}]({cur.url})**" if cur.url else f"**{cur.display_title()}**"
            bar = progress_bar(cur.elapsed_s(paused=paused), cur.duration_s)
            badge = (
                f"🔄 Synced with **{cur.requested_by or 'listener'}**"
                if cur.source == "sync"
                else (f"🙋 Requested by **{cur.requested_by}**" if cur.requested_by else "🎛️ DJ Deck")
            )
            desc = f"{title_line}\n{bar}\n{badge}"
        else:
            heading = "🎛️ Aither DJ Deck"
            color = 0x475569
            desc = (
                "No track spinning right now.\n"
                "Say **\"Aither, play <song>\"**, press **➕ Request**, or turn on **🔄 Sync**."
            )

        fields: List[Dict[str, Any]] = []
        if q:
            lines = [
                f"`{i + 1}.` {t.display_title()}"
                + (f" ({format_duration(t.duration_s)})" if t.duration_s > 0 else "")
                for i, t in enumerate(q[:5])
            ]
            if len(q) > 5:
                lines.append(f"*+ {len(q) - 5} more in queue*")
            fields.append({"name": f"Up Next ({len(q)})", "value": "\n".join(lines), "inline": False})

        sync_text = (
            f"ON ({sync.user_name or sync.source or 'live'})"
            if sync.enabled else "OFF"
        )
        embed: Dict[str, Any] = {
            "title": heading,
            "description": desc,
            "color": color,
            "fields": fields,
            "footer": {
                "text": f"Volume {vol}% • DJ Host {'ON' if dj_mode else 'OFF'} • Sync {sync_text}",
            },
        }
        if cur is not None and cur.thumbnail:
            embed["thumbnail"] = {"url": cur.thumbnail}

        # Button styles: 1=Primary(blurple), 2=Secondary(gray), 3=Success(green), 4=Danger(red)
        row1 = {
            "type": 1,
            "components": [
                {"type": 2, "style": 1 if cur else 2, "custom_id": f"{DJ_CUSTOM_PREFIX}toggle",
                 "label": "Resume" if paused else "Pause", "emoji": {"name": "▶️" if paused else "⏸️"},
                 "disabled": cur is None},
                {"type": 2, "style": 2, "custom_id": f"{DJ_CUSTOM_PREFIX}skip",
                 "label": "Skip", "emoji": {"name": "⏭️"}, "disabled": cur is None},
                {"type": 2, "style": 2, "custom_id": f"{DJ_CUSTOM_PREFIX}voldown",
                 "label": "-15%", "emoji": {"name": "🔉"}},
                {"type": 2, "style": 2, "custom_id": f"{DJ_CUSTOM_PREFIX}volup",
                 "label": "+15%", "emoji": {"name": "🔊"}},
                {"type": 2, "style": 4, "custom_id": f"{DJ_CUSTOM_PREFIX}stop",
                 "label": "Stop", "emoji": {"name": "⏹️"}, "disabled": cur is None and not q and not sync.enabled},
            ],
        }
        row2 = {
            "type": 1,
            "components": [
                {"type": 2, "style": 3, "custom_id": f"{DJ_CUSTOM_PREFIX}request",
                 "label": "Request Song", "emoji": {"name": "➕"}},
                {"type": 2, "style": 3 if sync.enabled else 2, "custom_id": f"{DJ_CUSTOM_PREFIX}sync",
                 "label": "Sync: ON" if sync.enabled else "Sync: OFF", "emoji": {"name": "🔄"}},
                {"type": 2, "style": 1 if dj_mode else 2, "custom_id": f"{DJ_CUSTOM_PREFIX}djmode",
                 "label": "DJ Host: ON" if dj_mode else "DJ Host: OFF", "emoji": {"name": "🎙️"}},
                {"type": 2, "style": 2, "custom_id": f"{DJ_CUSTOM_PREFIX}shuffle",
                 "label": "Shuffle", "emoji": {"name": "🔀"}, "disabled": len(q) < 2},
            ],
        }
        return {"embeds": [embed], "components": [row1, row2], "allowed_mentions": {"parse": []}}

    def status_line(self) -> str:
        """Short live status line for Discord voice channel status + bot presence."""
        with self._lock:
            cur = self.current
            paused = self.paused
            sync_on = self.sync.enabled
            qlen = len(self.queue)
        if cur is not None:
            icon = "⏸️ Paused:" if paused else "🎧 DJing:"
            tail = f" (+{qlen} queued)" if qlen else ""
            return f"{icon} {cur.display_title()}{tail}"[:120]
        if sync_on:
            return "🎧 DJ Sync ready — waiting for music"
        return ""

    def _emit_status(self) -> None:
        cb = self._on_status_change
        if cb is None:
            return
        try:
            cb(self.channel_id, self.status_line())
        except Exception as exc:  # noqa: BLE001 - status failure never stops music
            self._log(event="dj_status_error", guild=self.guild_id, error=str(exc)[:160])

    def refresh_card(self, *, force_new: bool = False) -> str:
        """Post or edit the Now Playing card and update Discord live status."""
        self._emit_status()
        if self._post_card is None:
            return ""
        payload = self.render_card()
        with self._lock:
            chan = self.card_channel_id or self.channel_id
            mid = "" if force_new else self.card_message_id
        try:
            new_mid = self._post_card(chan, mid, payload)
        except Exception as exc:  # noqa: BLE001 - card failure never stops music
            self._log(event="dj_card_error", guild=self.guild_id, error=str(exc)[:160])
            return ""
        if new_mid:
            with self._lock:
                self.card_message_id = str(new_mid)
        return str(new_mid or "")

    def close(self) -> None:
        with self._lock:
            self._play_seq += 1
            self.current = None
            self.queue.clear()
            self.sync.enabled = False
            mixer, self._mixer = self._mixer, None
        self._emit_status()
        if mixer is not None:
            mixer.close()


def request_modal_payload() -> Dict[str, Any]:
    """Discord interaction type-9 modal payload for the 'Request Song' button."""
    return {
        "type": 9,
        "data": {
            "custom_id": DJ_MODAL_REQUEST,
            "title": "Request a Song",
            "components": [
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 4,
                            "custom_id": "query",
                            "label": "Song name, artist, or URL",
                            "style": 1,
                            "min_length": 1,
                            "max_length": 180,
                            "required": True,
                            "placeholder": "e.g. Daft Punk Digital Love or a YouTube URL",
                        }
                    ],
                }
            ],
        },
    }


def extract_discord_spotify(member: Any) -> Optional[Dict[str, Any]]:
    """Extract live Spotify listening info from a discord.py Member's activities."""
    activities = getattr(member, "activities", None) or ()
    for act in activities:
        # Match discord.Spotify by class name or attributes so no discord import is needed
        cls_name = type(act).__name__
        title = getattr(act, "title", None)
        if cls_name == "Spotify" or (
            title and hasattr(act, "artists") and hasattr(act, "track_id")
        ):
            artists = getattr(act, "artists", None) or ()
            artist = ", ".join(str(a) for a in artists if a) or str(getattr(act, "artist", "") or "")
            start = getattr(act, "start", None)
            duration = getattr(act, "duration", None)
            duration_s = float(duration.total_seconds()) if hasattr(duration, "total_seconds") else 0.0
            position_s = 0.0
            if start is not None and hasattr(start, "timestamp"):
                position_s = max(0.0, time.time() - float(start.timestamp()))
                if duration_s > 0:
                    position_s = min(position_s, duration_s)
            return {
                "title": str(title or "").strip(),
                "artist": artist.strip(),
                "album": str(getattr(act, "album", "") or "").strip(),
                "position_s": position_s,
                "duration_s": duration_s,
                "playing": True,
                "source": "discord",
            }
    return None


def dj_command_def() -> Dict[str, Any]:
    """Slash command schema for ``/dj``."""
    return {
        "name": "dj",
        "description": "Play music, take requests, and sync to what you're listening to in voice",
        "type": 1,
        "contexts": [0],
        "integration_types": [0],
        "options": [
            {
                "type": 1,
                "name": "play",
                "description": "Play or queue a song, artist, or audio URL",
                "options": [
                    {"type": 3, "name": "song", "required": True,
                     "description": "Song name, artist, or YouTube/stream URL"},
                    {"type": 5, "name": "now", "required": False,
                     "description": "Jump straight to this track now"},
                ],
            },
            {
                "type": 1,
                "name": "queue",
                "description": "Show the interactive Now Playing card and queue",
            },
            {
                "type": 1,
                "name": "skip",
                "description": "Skip to the next song",
            },
            {
                "type": 1,
                "name": "pause",
                "description": "Pause or resume the music",
            },
            {
                "type": 1,
                "name": "stop",
                "description": "Stop the music and clear the queue",
            },
            {
                "type": 1,
                "name": "volume",
                "description": "Set music volume (5 to 100)",
                "options": [
                    {"type": 4, "name": "level", "required": True,
                     "min_value": 5, "max_value": 100,
                     "description": "Volume percentage (5-100)"},
                ],
            },
            {
                "type": 1,
                "name": "sync",
                "description": "Sync Aither's DJ deck to what you're listening to",
                "options": [
                    {"type": 3, "name": "mode", "required": False,
                     "description": "on, off, or status (default: toggle)",
                     "choices": [
                         {"name": "on", "value": "on"},
                         {"name": "off", "value": "off"},
                         {"name": "status", "value": "status"},
                     ]},
                ],
            },
            {
                "type": 1,
                "name": "mode",
                "description": "Toggle Radio DJ host announcements and avatar dancing",
                "options": [
                    {"type": 3, "name": "state", "required": True,
                     "description": "on or off",
                     "choices": [
                         {"name": "on", "value": "on"},
                         {"name": "off", "value": "off"},
                     ]},
                ],
            },
            {
                "type": 1,
                "name": "clear",
                "description": "Clear upcoming tracks from the queue",
            },
        ],
    }
