"""Discord voice: drag the bot into a channel and talk to it.

The transport half of :mod:`awvoice.loop`.  Discord delivers each speaker's Opus
as 48 kHz stereo PCM through ``discord.ext.voice_recv``; this module downmixes
that to the 16 kHz mono the STT door expects, end-points each speaker separately,
and hands the finished utterance to ONE shared ``VoiceLoop`` -- so every person
in the channel is talking to the same Aither, with the same memory of the last
few exchanges.

The answer is played back as PCM on the same voice connection.  TTS returns
MP3/WAV; ffmpeg (already in the bot image for attachment thumbnails) decodes it
to the 48 kHz stereo stream Discord accepts.

Streaming (``AWDISCORD_VOICE_STREAM``, on by default): the model's answer is read
from MicroScheduler's SSE and cut into sentences; each sentence is synthesized and
queued for playback as it lands, so sentence one plays while sentence two is still
being written and synthesized.  A turn whose model asks for a tool falls back to the
ordinary tool loop.  Barge-in (``AWDISCORD_VOICE_BARGE_IN``, on by default): anyone
speaking for ``AWDISCORD_VOICE_BARGE_IN_MS`` (250) over the answer stops playback,
drops the queued sentences and cancels the stream; their utterance is the next turn.
Discord delivers one stream per user, so the bot never hears itself.

Joining happens three ways, all of them opt-in:

* ``/join`` -- the invoker is pulled from their current voice channel.
* A drag -- dragging the bot between voice channels fires
  ``on_voice_state_update``; the bot re-joins where it was put.
* ``AWDISCORD_VOICE_JOIN`` -- a comma-separated channel-id list the bot sits in
  after it connects (a standing conversation room).

Talking to it (``AWDISCORD_VOICE_WAKE``: ``auto`` by default): with two or more
people in the channel only an utterance that starts with the wake word ("Aither, ...";
STT spellings such as "ether"/"either"/"aether" and a "hey" lead-in are tolerated,
list in ``AWDISCORD_VOICE_WAKE_WORDS``) starts a turn; alone with one person every
utterance does. ``on`` always needs it, ``off`` never does. Spoken commands:

* "Aither, take notes" / "record" -- a notes session: every speaker's words are
  transcribed (name + time) and the text chat is told. A line that starts with the
  wake word is still answered. "Aither, off the record" pauses, "Aither, back on the
  record" resumes, and "Aither, stop" posts a summary (decisions, action items, open
  questions) and the full transcript as a file to the voice channel's text chat. Each
  line is written to a journal under the state directory as it is heard, so a
  restart mid-call resumes the session or, when everyone has left, finishes it.
* "Aither, create a task to ..." / "remind Ann to ..." / "ask Atlas to ..." -- the
  instruction is filed through the server's trackers and the result is posted to the
  text chat with its link and owner. Anything that would spend money, delete data
  or publish outside the organisation is marked for a decision, never done.
* "Aither, look up X" / "search for X" / "check the knowledge base for X" -- a
  background turn through the same agent and tools; the answer is posted to the
  text chat while the call goes on.

Several persona bots share a channel (``AWDISCORD_VOICE_PERSONA`` names one; each
twin answers to its own name). An utterance that opens with several roster names
("Atlas, Aither and Lyra, quick take on X") is answered ONCE by each named bot, in
the order named, one at a time -- every bot strips ALL the leading names off the
question, and takes its turn from the room itself: it waits until the bots named
before it have spoken and the floor is quiet, with a deterministic fallback of
``AWDISCORD_VOICE_SLOT_S`` seconds per slot (skipped when the floor is still busy).
"Atlas, Demi, Lyra, discuss X" (discuss/debate/argue/council/weigh in) is one
council round: each named bot says one line having read the earlier lines from the
voice channel's text chat, then Aither gives a one-line verdict. A round is one
round, at most ``AWDISCORD_VOICE_COUNCIL_MAX_AGENTS`` (5) agents, inside
``AWDISCORD_VOICE_COUNCIL_BUDGET_S`` (45) seconds; "enough" / "wrap it up" / "stop"
from a human ends it at once and the lead sums up. Bots never answer another bot's
SPEECH: the sink still drops all bot audio; only speaking start/stop is observed.
See :mod:`awdiscord.voice_council` for the parsers, caps and slot policy.

A model that has not answered after ``AWDISCORD_VOICE_STUCK_S`` (8) seconds is
announced ("I'm stuck waiting on the model") instead of left as silence.

Calls that run themselves (opt-in per server: the store key ``core/voice_calls`` or
the id in ``AWDISCORD_VOICE_AUTO_GUILDS``; off everywhere else): the bot joins a voice
channel when a person does, tells the text chat it is taking notes and how to pause,
keeps notes for the whole call, and when the last person leaves posts the summary and
transcript, files the action items (:mod:`awdiscord.callnotes`) and leaves.

Leaving is ``/leave`` or moving the bot out of voice.  ``AWDISCORD_VOICE=1``
turns the whole transport on; without it the gateway behaves exactly as before
and neither PyNaCl nor the voice-receive extension is needed.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import io
import json
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import warnings
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from awvoice.loop import (
    BargeInDetector,
    HttpSpeaker,
    HttpTranscriber,
    LoopConfig,
    SentenceChunker,
    VoiceLoop,
    VoiceTurn,
    pcm_rms,
    split_sentences,
)

from awdiscord import callnotes, dj
from awdiscord import voice_council as council
from awdiscord.dj import DJDeck  # noqa: F401 - re-exported for callers & live checks
from awdiscord.hangout import AvatarFeed, parse_emote

try:                       # Python 3.12 and earlier; removed in 3.13
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop
except ImportError:        # pragma: no cover - the container is 3.12 today
    audioop = None


def _env(*names: str, default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value.strip()
    return default


def _flag(name: str) -> bool:
    return _env(name).lower() in ("1", "true", "yes", "on")


def _flag_on(name: str) -> bool:
    """A flag that is ON unless set to 0/false/no/off."""
    return _env(name).lower() not in ("0", "false", "no", "off")


#: What STT hears for "Aither": the name plus its common mis-spellings.
DEFAULT_WAKE_WORDS = ("aither", "aether", "ether", "either", "eather", "ayther",
                      "aitherr", "eyther")
#: Words people put before a name ("hey Aither", "ok Aither").
_WAKE_LEADS = ("hey", "hi", "ok", "okay", "yo", "oh", "so")


def _wake_mode(value: str) -> str:
    v = (value or "").strip().lower()
    if v in ("1", "true", "yes", "on", "always", "required"):
        return "on"
    if v in ("0", "false", "no", "off", "never", "none"):
        return "off"
    return "auto"


#: The persona bots that can share one voice channel. Each answers to its own name;
#: the lead (Aither) answers what is addressed to nobody. One list, in
#: :mod:`awdiscord.voice_council`, because name parsing lives there.
ROSTER_NAMES = council.ROSTER

#: After one bot stops speaking, the floor counts as busy this much longer: a short
#: gap between two sentences of one answer is not another bot's turn.
FLOOR_SETTLE_S = 0.35
#: A Discord id: what read_recent() will put into a REST path.
_SNOWFLAKE = re.compile(r"[0-9]{1,20}")

#: A speaking bot whose STOP event never arrived stops holding the floor after
#: this: far longer than any council line, so it only fires on a lost event.
FLOOR_MAX_S = 90.0

#: Council defaults as plain names: inside the VoiceConfig class body a field named
#: ``council`` would shadow the module of the same name.
_COUNCIL_MAX_AGENTS = council.MAX_AGENTS
_COUNCIL_BUDGET_S = council.BUDGET_S
_COUNCIL_SLOT_S = council.SLOT_S


def _wake_words(value: str, default: tuple = DEFAULT_WAKE_WORDS) -> tuple:
    words = tuple(w.strip().lower() for w in (value or "").split(",") if w.strip())
    return words or default


def persona_wake_words(persona: str) -> tuple:
    """A twin answers to its own name; Aither (or no persona) to Aither's names."""
    p = (persona or "").strip().lower()
    return DEFAULT_WAKE_WORDS if not p or p in DEFAULT_WAKE_WORDS else (p,)


def other_names(own: tuple, roster: tuple = ROSTER_NAMES) -> tuple:
    """Roster names that are not this bot's: an utterance led by one is not ours."""
    mine = {w.lower() for w in own}
    return tuple(n for n in roster if n not in mine)


def strip_wake_word(text: str, words=DEFAULT_WAKE_WORDS) -> Optional[str]:
    """``text`` without its leading wake word, or None when it does not start with one.

    Tolerates a lead-in ("hey", "ok"), punctuation STT puts around the name
    ("Aither, ..." / "Ether. ..."), a possessive, and multi-word entries in
    ``words`` ("hey aither"). A bare "Aither?" returns "".
    """
    names = sorted({w.strip().lower() for w in words if w and w.strip()},
                   key=len, reverse=True)
    if not names or not text:
        return None
    alts = "|".join(r"\s+".join(re.escape(p) for p in n.split()) for n in names)
    leads = "|".join(_WAKE_LEADS)
    pattern = (r"^[\W_]*(?:(?:" + leads + r")[\s,.!?;:-]+)?(?:" + alts
               + r")(?:'s)?(?![\w'])[\s,.!?;:-]*")
    m = re.match(pattern, text, flags=re.IGNORECASE)
    if m is None:
        return None
    return text[m.end():].strip()


_POLITE = re.compile(r"^(?:(?:please|can you|could you|would you|will you|go ahead and|"
                     r"i need you to|i want you to|now)\s+)+", re.IGNORECASE)
_NOTES_START = re.compile(
    r"^(?:start\s+)?(?:take|taking|start taking|keep)\s+(?:some\s+|the\s+)?"
    r"(?:meeting\s+)?notes?\b.*$"
    r"|^(?:start\s+)?notes(?:\s+on)?$"
    r"|^(?:start\s+)?record(?:ing)?(?:\s+(?:this|the|our)(?:\s+(?:call|meeting|chat))?"
    r"|\s+notes)?$", re.IGNORECASE)
_NOTES_STOP = re.compile(
    r"^(?:stop|end|finish|done|quit)(?:\s+(?:the\s+)?(?:notes?|note\s*taking|"
    r"taking\s+notes|recording|meeting\s+notes|the\s+recording))?(?:\s+now)?$"
    r"|^notes\s+off$|^(?:that'?s|that\s+is)\s+(?:all|it)$", re.IGNORECASE)
_NOTES_PAUSE = re.compile(
    r"^(?:(?:go|going|let'?s\s+go|this\s+is|we'?re|we\s+are)\s+)?off\s+(?:the\s+)?record$"
    r"|^pause(?:\s+(?:the\s+)?(?:notes?|note\s*taking|recording))?$", re.IGNORECASE)
_NOTES_RESUME = re.compile(
    r"^(?:(?:go|going|let'?s\s+go|we'?re|we\s+are)\s+)?back\s+on\s+(?:the\s+)?record$"
    r"|^on\s+the\s+record$"
    r"|^resume(?:\s+(?:the\s+)?(?:notes?|note\s*taking|recording))?$", re.IGNORECASE)
_LOOKUP = re.compile(
    r"^(?P<verb>look\s+up|lookup|search\s+(?:the\s+)?(?:web|internet|online)\s+for|"
    r"search\s+for|google|find\s+out(?:\s+about)?|"
    r"(?:check|search|look\s+in|look\s+at)\s+(?:the\s+|our\s+)?"
    r"(?:knowledge\s*base|kb|company\s+brain|docs)\s+(?:for|about|on)|"
    r"(?:check|search)\s+(?:the\s+|our\s+)?(?:knowledge\s*base|kb|company\s+brain))"
    r"\s+(?P<query>.+)$", re.IGNORECASE)


def parse_command(text: str) -> Tuple[str, str]:
    """A spoken command (the wake word already stripped) -> (kind, argument).

    kind is ``notes_start``, ``notes_stop``, ``notes_pause``, ``notes_resume``,
    ``web``, ``kb``, ``emote`` (a gesture for the avatar; the argument is its name),
    ``action`` (file or hand off work; the argument is the whole
    instruction) or ``""`` (an ordinary question for the agent). Matching is
    deliberately narrow: a question that merely mentions notes or searching stays a
    question.
    """
    t = re.sub(r"\s+", " ", (text or "").strip())
    t = re.sub(r"^[\W_]+|[\s.!?,;:]+$", "", t)
    t = _POLITE.sub("", t).strip()
    t = re.sub(r"\s+(?:please|for me|thanks|thank you)$", "", t, flags=re.I).strip()
    if not t:
        return "", ""
    if _NOTES_PAUSE.match(t):
        return "notes_pause", ""
    if _NOTES_RESUME.match(t):
        return "notes_resume", ""
    if _NOTES_STOP.match(t):
        return "notes_stop", ""
    if _NOTES_START.match(t):
        return "notes_start", ""
    gesture = parse_emote(t)
    if gesture:
        return "emote", gesture
    dj_kind, dj_arg = dj.parse_dj_command(t)
    if dj_kind:
        return dj_kind, dj_arg
    m = _LOOKUP.match(t)
    if m:
        verb = m.group("verb").lower()
        kind = "kb" if re.search(r"knowledge|\bkb\b|company brain|docs", verb) else "web"
        query = re.sub(r"\s+(?:please|for me)$", "", m.group("query"), flags=re.I).strip()
        if query:
            return kind, query
    if callnotes.is_action_request(t):
        return "action", t
    return "", ""


#: The lead's heartbeat to its peers, and how long a silent lead still counts as live.
LEAD_BEAT_S = 30.0
LEAD_STALE_S = 75.0


def now_line(tz_name: str = "") -> str:
    """The current date AND clock time in the operator's zone, for a spoken turn.

    2026-11-22: asked "what time is it?" in voice, the bot said it could not know the
    exact time and guessed "Monday, UTC" -- it was Sunday 10:45 PM in the owner's
    zone. The prompt carried only a UTC date. ``AWDISCORD_TIMEZONE`` (an IANA name)
    picks the zone; without it the line says UTC so the model never guesses one.
    """
    import datetime as _dt  # noqa: PLC0415 - only this helper needs it
    name = (tz_name or os.getenv("AWDISCORD_TIMEZONE") or "").strip()
    zone = _dt.timezone.utc
    if name:
        try:
            from zoneinfo import ZoneInfo  # noqa: PLC0415 - stdlib since 3.9
            zone = ZoneInfo(name)
        except Exception:  # noqa: BLE001 - an unknown zone falls back to UTC, said so
            name = ""
    now = _dt.datetime.now(zone)
    clock = now.strftime("%I:%M %p").lstrip("0")
    where = f" ({name})" if name else ""
    label = now.tzname() or "UTC"
    return (f"(It is now {now.strftime('%A %d %B %Y')}, {clock} {label}{where}. "
            "This is the real current time: asked the time or the day, say it.)")


def pick_filler(text: str, n: int) -> str:
    """One of several "|"-separated fillers, rotating, so the room never hears the
    same "One sec, let me check." on every turn."""
    options = [t.strip() for t in (text or "").split("|") if t.strip()]
    if not options:
        return ""
    return options[n % len(options)]


#: An interruption that is only this (after the wake word) is a backchannel or a
#: "sorry, go on": the bot picks up where it stopped instead of dropping its answer.
_BACKCHANNEL = frozenset("""
yeah yes yep yup ok okay k mm mhm mmhm hmm hm uh um huh ah oh right sure sorry go on
ahead continue keep going carry cool nice wow got it i see true totally exactly
please thanks thank you no worries my bad""".split())


def is_backchannel(text: str) -> bool:
    words = re.findall(r"[a-z']+", (text or "").lower())
    return 0 < len(words) <= 5 and all(w in _BACKCHANNEL for w in words)


#: Silence after an interruption with no words heard: pick the answer back up.
HOLD_RESUME_S = 2.5
#: How long the council lead waits for a busy floor before it gives the verdict anyway.
LEAD_FLOOR_WAIT_S = 30.0
#: How long a council member waits for a busy floor before it gives up its turn.
MEMBER_FLOOR_WAIT_S = 15.0
#: How long after a council card the owner can still answer it out loud.
CARD_VOICE_S = 900.0


class HeardText(str):
    """A line the room's lead already transcribed: queued in place of PCM."""


@dataclass
class VoiceConfig:
    """Everything the transport reads from the environment, in one place."""
    enabled: bool = False
    stt_url: str = ""
    tts_url: str = ""
    voice: str = ""
    format: str = "mp3"
    tts_stream: bool = False
    ca_bundle: str = ""
    internal_key: str = ""
    persona: str = ""
    priority: str = "user"
    join_channels: tuple = ()
    speech_rms: float = 480.0
    silence_ms: int = 400
    min_speech_ms: int = 300
    max_utterance_ms: int = 30000
    history_turns: int = 8
    announce: bool = True
    stream: bool = True
    barge_in: bool = True
    barge_in_ms: int = 250
    stale_ms: int = 10000
    sentence_chars: int = 200
    first_clause_chars: int = 24
    #: "auto" = the wake word is needed when 2+ humans are in the channel; "on" =
    #: always; "off" = answer every utterance (the old 1:1 behaviour).
    wake: str = "auto"
    wake_words: tuple = DEFAULT_WAKE_WORDS
    #: The lead answers an un-named utterance even with other persona bots in the
    #: channel; a twin (lead False) then waits for its own name. 2026-11-18: eight
    #: bots in one channel would each have answered every sentence at once.
    lead: bool = True
    #: Other bots' names: an utterance that opens with one is theirs, not ours.
    other_names: tuple = ()
    #: After a bare "Aither?", the same speaker's next utterance needs no wake word.
    attention_s: float = 8.0
    #: No first sentence after this long -> say so instead of sitting silent.
    stuck_s: float = 8.0
    stuck_text: str = "I'm stuck waiting on the model. I'll answer as soon as it frees up."
    #: Transcribe once per room: the lead posts every line it hears to these peer
    #: inboxes (``http://host:port``), so eight bots do not run eight STT calls.
    relay_heard: tuple = ()
    #: The lead bot's Discord user id: while that bot is in this channel, this peer
    #: takes its words from the lead's relay and never transcribes ("" = always STT).
    hear_from_lead: str = ""
    #: Servers whose calls run themselves, beside the ones the store opts in.
    auto_guilds: tuple = ()
    #: Where notes journals live (``<state_dir>/callnotes``); "" = notes in memory only.
    state_dir: str = ""
    #: Several roster names in one utterance ("Atlas, Aither, quick take on X"): each
    #: named bot answers ONCE, in the order named, one at a time.
    multi_name: bool = True
    #: "Atlas, Demi, Lyra, discuss X": one round of one line each, then the lead's
    #: one-line verdict. Capped by ``council_max_agents`` and ``council_budget_s``.
    council: bool = True
    council_max_agents: int = _COUNCIL_MAX_AGENTS
    council_budget_s: float = _COUNCIL_BUDGET_S
    #: The deterministic per-slot budget the bots fall back to when they cannot see
    #: each other's SPEAKING events (bot k may start at k * slot_s seconds).
    slot_s: float = _COUNCIL_SLOT_S

    @classmethod
    def from_env(cls, prefix: str = "AWDISCORD_") -> "VoiceConfig":
        join = tuple(c.strip() for c in _env(prefix + "VOICE_JOIN").split(",")
                     if c.strip())
        ca = _env(prefix + "CA_BUNDLE", "AWDISCORD_CA_BUNDLE")
        persona = _env(prefix + "VOICE_PERSONA", prefix + "DEFAULT_PERSONA")
        return cls(
            enabled=_flag(prefix + "VOICE"),
            stt_url=_env(prefix + "VOICE_STT_URL", default=""),
            tts_url=_env(prefix + "VOICE_TTS_URL", default=""),
            voice=_env(prefix + "VOICE_TTS_VOICE", default=""),
            format=_env(prefix + "VOICE_TTS_FORMAT", default="mp3"),
            tts_stream=_flag(prefix + "VOICE_TTS_STREAM"),
            ca_bundle=ca,
            internal_key=_env("AITHER_INTERNAL_SECRET", default=""),
            persona=persona,
            priority=_env(prefix + "VOICE_PRIORITY", prefix + "AGENT_PRIORITY",
                          default="user"),
            join_channels=join,
            speech_rms=float(_env(prefix + "VOICE_SPEECH_RMS", default="480")),
            silence_ms=int(_env(prefix + "VOICE_SILENCE_MS", default="400")),
            min_speech_ms=int(_env(prefix + "VOICE_MIN_SPEECH_MS", default="300")),
            max_utterance_ms=int(_env(prefix + "VOICE_MAX_UTTERANCE_MS",
                                      default="30000")),
            history_turns=int(_env(prefix + "VOICE_HISTORY_TURNS", default="8")),
            announce=not _flag(prefix + "VOICE_QUIET"),
            stream=_flag_on(prefix + "VOICE_STREAM"),
            barge_in=_flag_on(prefix + "VOICE_BARGE_IN"),
            barge_in_ms=int(_env(prefix + "VOICE_BARGE_IN_MS", default="250")),
            stale_ms=int(_env(prefix + "VOICE_STALE_MS", default="10000")),
            sentence_chars=int(_env(prefix + "VOICE_SENTENCE_CHARS", default="200")),
            first_clause_chars=int(_env(prefix + "VOICE_FIRST_CLAUSE_CHARS",
                                        default="24")),
            wake=_wake_mode(_env(prefix + "VOICE_WAKE", default="auto")),
            wake_words=_wake_words(_env(prefix + "VOICE_WAKE_WORDS", default=""),
                                   persona_wake_words(persona)),
            lead=_env(prefix + "VOICE_LEAD", default=(
                "1" if persona_wake_words(persona) == DEFAULT_WAKE_WORDS else "0")
            ).strip().lower() in ("1", "true", "yes", "on"),
            other_names=other_names(_wake_words(
                _env(prefix + "VOICE_WAKE_WORDS", default=""), persona_wake_words(persona))),
            attention_s=float(_env(prefix + "VOICE_ATTENTION_S", default="8")),
            stuck_s=float(_env(prefix + "VOICE_STUCK_S", default="8")),
            stuck_text=_env(prefix + "VOICE_STUCK_TEXT",
                            default=cls.stuck_text),
            relay_heard=tuple(u.strip().rstrip("/") for u in _env(
                prefix + "VOICE_RELAY_HEARD", default="").split(",") if u.strip()),
            hear_from_lead=_env(prefix + "VOICE_HEAR_FROM_LEAD", default="").strip(),
            auto_guilds=callnotes.auto_guilds(prefix),
            state_dir=_env(prefix + "STATE_DIR", default=""),
            multi_name=_flag_on(prefix + "VOICE_MULTI_NAME"),
            council=_flag_on(prefix + "VOICE_COUNCIL"),
            council_max_agents=int(_env(prefix + "VOICE_COUNCIL_MAX_AGENTS",
                                        default=str(_COUNCIL_MAX_AGENTS))),
            council_budget_s=float(_env(prefix + "VOICE_COUNCIL_BUDGET_S",
                                        default=str(_COUNCIL_BUDGET_S))),
            slot_s=float(_env(prefix + "VOICE_SLOT_S", default=str(_COUNCIL_SLOT_S))),
        )

    def loop_config(self) -> LoopConfig:
        return LoopConfig(speech_rms=self.speech_rms, silence_ms=self.silence_ms,
                          min_speech_ms=self.min_speech_ms,
                          max_utterance_ms=self.max_utterance_ms)


#: How a spoken answer is shaped. Heard, not read: short, plain, no markup.
_SPOKEN_STYLE = ("(You are speaking aloud in a voice channel. Answer in one to three short "
                 "sentences of plain speech: no markdown, lists, links or code.)")


class BotThinker:
    """The bot's own agent as a ``Thinker``: persona, tools and all.

    A voice turn must be the SAME turn a text message from that Discord user in that
    guild would be: the same agent (``Dispatcher.agent_for``), the same plugin context
    and tools, the same rate limit, and owner-only tools gated by the SPEAKER's Discord
    id -- never by anything the model said. ``set_speaker`` is called by the voice worker
    before each utterance (one worker per channel, so it is not a race), and the
    plugin/tool builder is the dispatcher's own ``_agent_kwargs`` rather than a second
    copy. The answer also lands in the dispatcher's last-answer cache, so ``/share``
    works after a spoken question exactly as it does after ``/ask``.

    Two things stay deliberately local to the voice path: the loop keeps its OWN turn
    history (a spoken follow-up sees the last voice exchanges, not the text channel's),
    and a file a tool writes into the turn's ``Outbox`` is not posted because a voice
    channel has no attachment surface.
    """

    def __init__(self, agent, persona: str = "", dispatcher=None, guild_id: str = "",
                 channel_id: str = "", stream: bool = True,
                 sentence_chars: int = 200, first_clause_chars: int = 0) -> None:
        self.agent = agent
        self.persona = persona or None
        self.dispatcher = dispatcher
        self.guild_id = str(guild_id or "")
        self.channel_id = str(channel_id or "")
        self.user_id = ""
        self.user_name = ""
        self.stream = stream
        self.sentence_chars = sentence_chars
        self.first_clause_chars = first_clause_chars
        #: Why the last ``think_stream`` was not streamed ("" = it was, or not tried).
        self.fallback_reason = ""
        #: False for a turn whose answer is READ (a lookup posted to the text chat,
        #: a notes summary): no spoken-style hint.
        self.spoken_style = True
        #: How much of the turn's text reaches the model (a notes summary needs more).
        self.clip_chars = 1500
        #: Where the last ``think_stream`` spent its time: plan_ms (gates, tools,
        #: context) and first_token_ms (the model's first streamed text).
        self.timing: Dict[str, int] = {}

    def side_copy(self, user_id: str, user_name: str = "", *,
                  spoken: bool = False, clip_chars: int = 1500) -> "BotThinker":
        """A copy for a turn that runs OFF the voice worker (a lookup, a summary).

        The worker rebinds ``set_speaker`` on every utterance, so a background turn
        must not share this object: the copy keeps the speaker it was started for.
        """
        other = copy.copy(self)
        # A per-instance wrapper (a stage timer patched onto ``think``) is bound to
        # THIS object; copied, it would run the turn as the worker's current speaker.
        for name in ("think", "think_stream"):
            other.__dict__.pop(name, None)
        other.timing = {}
        other.fallback_reason = ""
        other.spoken_style = spoken
        other.clip_chars = clip_chars
        other.set_speaker(user_id, user_name)
        return other

    def set_speaker(self, user_id: str, user_name: str = "") -> None:
        """Who is talking right now (Discord's event, never the model's claim)."""
        self.user_id = str(user_id or "")
        self.user_name = str(user_name or "")

    def think(self, text: str, *, history=()) -> str:
        plan = self._plan(text, history)
        if isinstance(plan, str):
            return plan
        agent, prompt, kwargs, user = plan
        answer = agent.ask(prompt, **kwargs)
        if user:
            # ``/share`` reads this cache: a spoken question must be shareable too.
            self.dispatcher._remember_answer(self.guild_id or None, user, text, answer)
        return answer

    def think_stream(self, text: str, *, history=(), cancel=None):
        """``think`` as sentences, read from the model's stream as they are written.

        The SAME turn as ``think`` (same gates, agent, tools, owner gating): only the
        delivery differs. An agent with ``ask_stream`` is streamed; when it raises
        before any text (the model asked for a tool, the stream failed) the turn is
        ``agent.ask`` with the same arguments, cut into sentences afterwards. The
        dispatcher's answer cache gets the full reply, even after a barge-in.
        """
        began = time.monotonic()
        self.timing = {}
        plan = self._plan(text, history)
        self.timing["plan_ms"] = int((time.monotonic() - began) * 1000)
        if isinstance(plan, str):
            yield from split_sentences(plan, self.sentence_chars)
            return
        agent, prompt, kwargs, user = plan
        spoken: List[str] = []
        self.fallback_reason = ""
        stream = getattr(agent, "ask_stream", None) if self.stream else None
        try:
            started = False
            if callable(stream):
                chunker = _chunker(self.sentence_chars, self.first_clause_chars)
                asked = time.monotonic()
                # The turn's kwargs were filtered against ``agent.ask``; a wrapper's
                # ``ask`` can take more (``channel``) than the stream it hands out, and
                # one extra keyword killed every streamed voice turn before a word:
                # 2026-11-18, TypeError on ``channel``, first audio 26-31 s.
                skw = _stream_kwargs(stream, kwargs)
                try:
                    for piece in stream(prompt, cancel=cancel, **skw):
                        if not started:
                            self.timing["first_token_ms"] = int(
                                (time.monotonic() - asked) * 1000)
                        started = True
                        for sentence in chunker.feed(piece):
                            spoken.append(sentence)
                            yield sentence
                except Exception as exc:  # noqa: BLE001 - StreamFallbackError, broken stream
                    # Before any text: today's path below. After: keep what was said.
                    # The session logs the reason with the turn.
                    self.fallback_reason = f"{type(exc).__name__}: {exc}"[:160]
                if started:
                    for sentence in chunker.flush():
                        spoken.append(sentence)
                        yield sentence
                    return
            asked = time.monotonic()
            answer = agent.ask(prompt, **kwargs)      # today's path, unchanged
            self.timing["ask_ms"] = int((time.monotonic() - asked) * 1000)
            for sentence in split_sentences(answer, self.sentence_chars):
                spoken.append(sentence)
                yield sentence
        finally:
            if user and spoken:
                self.dispatcher._remember_answer(
                    self.guild_id or None, user, text, " ".join(spoken))

    def _spoken(self, text: str) -> str:
        """The turn as the model sees it: the words, plus how a spoken answer is shaped.

        A voice reply is heard, not read, and every extra token is time the speaker
        waits. ``AWDISCORD_VOICE_STYLE`` replaces the hint; ``off`` sends the words alone.
        A side turn (``spoken_style`` False) is read in the text chat: no hint.
        """
        if not getattr(self, "spoken_style", True):
            return text
        style = _env("AWDISCORD_VOICE_STYLE", default=_SPOKEN_STYLE).strip()
        if not style or style.lower() in ("0", "off", "false", "no"):
            return now_line() + "\n\n" + text
        return style + "\n\n" + now_line() + "\n\n" + text

    def _plan(self, text: str, history=()):
        """A gated turn's spoken reply (str), else (agent, prompt, ask kwargs, user)."""
        # The text gate applies to voice too: a spoken turn is a model call, so it
        # resolves through the SAME brain predicate. A server that is not served
        # (or has opted out) gets a spoken pointer, never an answer.
        brain = None
        if self.dispatcher is not None:
            brain = self.dispatcher._brain_for(
                {"guild_id": self.guild_id or None,
                 "member": {"user": {"id": self.user_id}}})
            if getattr(brain, "mode", "owner") == "none":
                return ("I only answer with the server owner's model. To bring your own, "
                        "install awdiscord and run awdiscord setup.")
        if self.dispatcher is None or not self.user_id:
            from awdiscord.dispatch import _accepts

            kwargs = {"persona": self.persona, "history": list(history or ())}
            # The turn still knows which server it was spoken in: without it the
            # session id and the memory surface would fall back to a DM's.
            if self.guild_id and _accepts(self.agent.ask, "guild_id"):
                kwargs["guild_id"] = self.guild_id
            if self.channel_id and _accepts(self.agent.ask, "channel_id"):
                kwargs["channel_id"] = self.channel_id
            return self.agent, self._spoken(text), kwargs, ""
        from awdiscord.dispatch import _accepts, clip
        from awdiscord.outbox import Outbox

        user = self.user_id
        # The SAME throttle a text turn passes through (``/ask``, a mention, a DM). It
        # bounds tool use as well as spend, and an open voice channel is easier to hammer
        # than a text channel, not harder.
        verdict = self.dispatcher.limiter.check(user, self.guild_id or None)
        if not verdict.allowed:
            return f"Slow down - try again in {verdict.retry_after:g}s."
        t_dec = self.dispatcher._check_traffic(
            user,
            guild=self.guild_id or "",
            channel=self.channel_id or "",
            display_name=self.user_name,
            surface=f"discord:{getattr(self.dispatcher, 'bot_name', 'aither')}:voice",
            brain=brain,
        )
        if not t_dec.allowed:
            if t_dec.position > 0:
                return (
                    f"Playground queue mode is active right now — you're number {t_dec.position} in line "
                    f"with about {max(15, int(t_dec.eta_s or 30))} seconds to go. "
                    f"Hang out in the waiting room at app dot aitherium dot com slash queue."
                )
            return (
                "Playground queue mode is active right now — you're in the waiting line and will be up shortly. "
                "Check app dot aitherium dot com slash queue."
            )
        agent = brain.agent if brain is not None else None
        if agent is None:
            return ("I only answer with the server owner's model. To bring your own, "
                    "install awdiscord and run awdiscord setup.")
        host = self.dispatcher.host
        context = host.persona_for(self.guild_id) if host is not None else ""
        kwargs = self.dispatcher._agent_kwargs(
            self.guild_id, context, user, agent, text,
            channel=self.channel_id, outbox=Outbox(), brain=brain)
        if self.persona and _accepts(agent.ask, "persona"):
            kwargs["persona"] = self.persona
        past = list(history or ())
        if past and _accepts(agent.ask, "history"):
            kwargs["history"] = past
        kwargs["user"] = user
        return agent, self._spoken(clip(text, int(self.clip_chars or 1500))), kwargs, user


def _stream_kwargs(stream, kwargs: dict) -> dict:
    """``kwargs`` narrowed to what ``stream`` accepts (all of them when it takes ``**kw``)."""
    try:
        params = inspect.signature(stream).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


def _chunker(max_chars: int, first_clause_chars: int) -> SentenceChunker:
    """A SentenceChunker, on an awvoice too old to know ``first_clause_chars`` too.

    2026-11-11: the live image paired this module with awvoice 0.5.x, whose chunker
    takes only ``max_chars`` -- every streamed voice turn died with TypeError before
    the model was asked, which the room heard as "Aither does not answer".
    """
    try:
        return SentenceChunker(max_chars, first_clause_chars=first_clause_chars)
    except TypeError:
        return SentenceChunker(max_chars)


# ---------------------------------------------------------------------------
# PCM helpers
# ---------------------------------------------------------------------------

_INBOUND_STATS = {"raw": 0, "no_user": 0, "packets": 0, "dave_decrypted": 0,
                  "dave_failed": 0, "decoded": 0}

# Raw UDP on the voice socket, below voice_recv: proves Discord can reach us at all.
_VOICE_UDP = {"udp_rx": 0, "udp_rx_bytes": 0, "keepalive_sent": 0, "keepalive_failed": 0}

# Seconds between UDP keepalives. The voice socket carries nothing while the bot is
# silent; the podman MASQUERADE conntrack entry (nf_conntrack_udp_timeout 30 s) and the
# WSL NAT then expire, and every packet Discord sends afterwards is dropped before the
# socket: 2026-11-08, dave active, owner speaking, packets 0, no conntrack entry for
# the flow. voice_recv ships a keepalive but sleeps ``time.sleep(5000)`` -- one packet
# every 83 minutes. Must stay well under 30.
_KEEPALIVE_S = 5.0
#: A pinned or standing session that has been off the voice socket this long is
#: rejoined (2026-11-23: seven persona bots sat "connected": false for the whole
#: podcast; every clip failed "Not connected to voice." until a manual leave+join).
REJOIN_AFTER_S = 15.0
#: At most one rejoin per guild per this many seconds -- never a rejoin storm.
REJOIN_EVERY_S = 60.0
#: Every join a bot makes on its own (on_ready, a watchdog rejoin, a pinned retry)
#: first waits a random 0..REJOIN_JITTER_S. Measured 2026-11-23: one bot at a time,
#: ~75 s apart, never stalled; all eight rejoining inside 13 s (a gateway reconnect
#: re-runs on_ready in every bot) stalled "voice socket not ready after 30s", and the
#: fixed 60 s backoff then retried them in lockstep, so they collided again. Each
#: join re-keys DAVE for everyone already in the call; spread out, they settle.
REJOIN_JITTER_S = 20.0
#: The sleep the pinned-join retry waits on (a seam for tests).
_sleep = asyncio.sleep


def _jitter() -> float:
    """A random 0..REJOIN_JITTER_S, so bots never join a channel in lockstep."""
    import random  # noqa: PLC0415 - only the join paths need it
    return random.uniform(0.0, REJOIN_JITTER_S)


def _count_udp(data: bytes) -> None:
    _VOICE_UDP["udp_rx"] += 1
    _VOICE_UDP["udp_rx_bytes"] += len(data or b"")


def _keepalive_packet(ssrc: int) -> bytes:
    """An IP-discovery request (type 1, length 70, ssrc, zero address/port).

    Discord answers every one with a 74-byte discovery response, which voice_recv
    drops at DEBUG (``_is_ip_discovery_packet``). An 8-byte counter keepalive also
    works on the wire, but its echo fails RTP decode and voice_recv logs a full
    traceback for every one."""
    return struct.pack(">HHI", 1, 70, ssrc & 0xFFFFFFFF) + bytes(66)


def _udp_keepalive(vc, counter: int = 0) -> bool:
    """Send one keepalive down the voice UDP flow; never raises.

    Also (once per connection state) hooks a raw-datagram counter onto the voice
    socket reader, so ``udp_rx`` climbing is proof the return path is open --
    Discord answers each keepalive, so it climbs even when nobody speaks."""
    conn = getattr(vc, "_connection", None)
    sock = getattr(conn, "socket", None)
    ip = getattr(conn, "endpoint_ip", None)
    port = getattr(conn, "voice_port", None)
    if conn is None or not sock or not isinstance(ip, str) or not ip or not port:
        return False
    if not getattr(conn, "_aw_udp_counted", False):
        try:
            conn.add_socket_listener(_count_udp)
            conn._aw_udp_counted = True       # noqa: SLF001 - our own marker
        except Exception as exc:  # noqa: BLE001 - counting is diagnostics only
            _VOICE_UDP["listener_error"] = type(exc).__name__
    try:
        sock.sendto(_keepalive_packet(int(getattr(conn, "ssrc", 0) or 0)), (ip, int(port)))
    except Exception:  # noqa: BLE001 - a closed socket mid-reconnect is normal
        _VOICE_UDP["keepalive_failed"] += 1
        return False
    _VOICE_UDP["keepalive_sent"] += 1
    return True


def _inbound_pcm(vc, user, data, decoders: dict) -> bytes:
    """Inbound Opus -> 48 kHz stereo PCM, DAVE-decrypting first when the call is E2EE.

    Returns b"" (and counts why) instead of raising: a sink that raises stops
    voice_recv's router for every speaker."""
    opus = getattr(data, "opus", None)
    if not opus:
        return getattr(data, "pcm", b"") or b""
    _INBOUND_STATS["packets"] += 1
    conn = getattr(vc, "_connection", None)
    dave = getattr(conn, "dave_session", None)
    if dave is not None and getattr(conn, "dave_protocol_version", 0):
        try:
            import davey  # noqa: PLC0415 - only present when DAVE is negotiated
            opus = dave.decrypt(int(user.id), davey.MediaType.audio, bytes(opus))
            _INBOUND_STATS["dave_decrypted"] += 1
        except Exception as exc:  # noqa: BLE001 - passthrough frames / not-yet-ready epochs
            # A session that is not ready (or allows passthrough for this user) is
            # receiving UNENCRYPTED Opus; decode it as-is instead of dropping it.
            _INBOUND_STATS["dave_error"] = f"{type(exc).__name__}: {exc}"[:160]
            _INBOUND_STATS["dave_uid"] = str(getattr(user, "id", ""))
            # Discord ends every talk spurt with plaintext Opus silence frames; dropping
            # them meant the segmenter never heard speech END, so no utterance ever closed.
            passthrough = "Unencrypted" in str(exc)
            try:
                passthrough = passthrough or (not getattr(dave, "ready", False)) or bool(
                    dave.can_passthrough(int(user.id)))
            except Exception:  # noqa: BLE001
                passthrough = not getattr(dave, "ready", False)
            if not passthrough:
                _INBOUND_STATS["dave_failed"] += 1
                _INBOUND_STATS["dave_error"] = f"{type(exc).__name__}: {exc}"[:160]
                _INBOUND_STATS["dave_status"] = str(getattr(dave, "status", ""))[:60]
                return b""
            _INBOUND_STATS["dave_passthrough"] = _INBOUND_STATS.get("dave_passthrough", 0) + 1
    try:
        from discord.opus import Decoder  # noqa: PLC0415
        dec = decoders.get(user.id)
        if dec is None:
            dec = decoders[user.id] = Decoder()
        pcm = dec.decode(bytes(opus), fec=False)
        _INBOUND_STATS["decoded"] += 1
        return pcm
    except Exception:  # noqa: BLE001 - one bad frame must not kill the stream
        return b""


def _resolve_speaker(vc, data):
    """The member behind an RTP stream voice_recv has not mapped yet.

    voice_recv learns ssrc -> user from SPEAKING; when that never arrives the router
    hands the sink user=None for every packet, and DAVE cannot decrypt without the
    user id. Use the ssrc map if it has filled since, else the channel's only human."""
    if vc is None:
        return None
    ssrc = getattr(getattr(data, "packet", None), "ssrc", None)
    try:
        uid = vc._get_id_from_ssrc(ssrc) if ssrc is not None else None  # noqa: SLF001
        if uid is not None:
            return vc.guild.get_member(uid)
        humans = [m for m in getattr(vc.channel, "members", []) if not m.bot]
        if len(humans) == 1:
            if ssrc is not None:
                vc._add_ssrc(humans[0].id, ssrc)  # noqa: SLF001 - teach the router too
            return humans[0]
    except Exception:  # noqa: BLE001 - a lookup must never stop the router
        return None
    return None


def downmix_resample(pcm: bytes, in_rate: int = 48000, out_rate: int = 16000,
                     channels: int = 2) -> bytes:
    """48 kHz stereo int16 -> ``out_rate`` mono int16, for the STT door."""
    if not pcm:
        return b""
    if audioop is not None:
        if channels == 2:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        if in_rate != out_rate:
            pcm, _ = audioop.ratecv(pcm, 2, 1, in_rate, out_rate, None)
        return pcm
    # Pure-python fallback (3.13 removed audioop): average the channels, then
    # pick every step-th frame.  Good enough for speech; the container is 3.12.
    step = max(1, round(in_rate / out_rate))
    frames = len(pcm) // (2 * channels)
    out = bytearray()
    for i in range(0, frames, step):
        base = i * 2 * channels
        sample = 0
        for c in range(channels):
            sample += struct.unpack_from("<h", pcm, base + 2 * c)[0]
        out += struct.pack("<h", int(sample / channels))
    return bytes(out)


def decode_to_pcm48k(audio: bytes, audio_format: str = "") -> bytes:
    """Any audio ffmpeg can read -> 48 kHz stereo int16, Discord's play format."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
           "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "2", "-ar", "48000",
           "pipe:1"]
    try:
        proc = subprocess.run(cmd, input=audio, capture_output=True, timeout=120)
    except FileNotFoundError as exc:       # pragma: no cover - image has ffmpeg
        raise RuntimeError("ffmpeg is required to play synthesized audio") from exc
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace")[:300]
        raise RuntimeError("could not decode " + (audio_format or "audio")
                           + ": " + detail)
    return proc.stdout


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

class _SinkProtocol:
    """What the sink needs from a session (so tests need no discord import)."""
    def on_audio(self, user_id: str, user_name: str, pcm16k: bytes) -> None:
        raise NotImplementedError


class _Player:
    """Plays decoded clips one after another on a voice connection.

    ``start(pcm, after)`` puts one clip on the wire and calls ``after`` when it ends
    (``vc.play(..., after=)``); ``stop()`` cuts the clip playing (``vc.stop()``).
    ``cancel`` is barge-in: it bumps the generation, drops every queued clip and stops
    the one playing, so a clip enqueued for the old generation never plays.
    """

    def __init__(self, start, stop, on_error=None) -> None:
        self._start = start
        self._stop = stop
        self._on_error = on_error
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._lock = threading.Lock()
        self._gen = 0
        self._pending = 0
        self._closed = threading.Event()
        #: Paused by an interruption: nothing starts, the cut clip waits in _front.
        self._held = threading.Event()
        self._front: Optional[tuple] = None
        self._playing = False      # a clip is on the wire right now
        self._cut = False          # ...and hold() stopped it: replay it on resume
        threading.Thread(target=self._run, name="awdiscord-voice-play",
                         daemon=True).start()

    @property
    def active(self) -> bool:
        """A clip is playing or queued (Aither is talking)."""
        return self._pending > 0

    def generation(self) -> int:
        return self._gen

    def enqueue(self, pcm: bytes, gen: int, on_start=None) -> bool:
        with self._lock:
            if gen != self._gen or self._closed.is_set():
                return False
            self._pending += 1
        self._q.put((gen, pcm, on_start))
        return True

    @property
    def held(self) -> bool:
        return self._held.is_set()

    def hold(self) -> bool:
        """Pause for an interruption: stop the clip playing, keep it and the queue."""
        with self._lock:
            if self._pending <= 0 or self._held.is_set():
                return False
            self._held.set()
            self._cut = self._playing
        if self._cut:
            self._safe_stop()                 # silent NOW, not at the next 50 ms poll
        return True

    def resume(self) -> None:
        """Pick up where it stopped: the cut sentence replays from its start."""
        self._held.clear()

    def cancel(self) -> int:
        """Drop the queue and stop the clip playing; the number of clips dropped."""
        dropped = 0
        with self._lock:
            self._gen += 1
            self._held.clear()
            if self._front is not None:
                self._front = None
                dropped += 1
                self._pending = max(0, self._pending - 1)
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
                dropped += 1
                self._pending = max(0, self._pending - 1)
        self._safe_stop()
        return dropped

    def close(self) -> None:
        self._closed.set()
        self.cancel()

    def _safe_stop(self) -> None:
        try:
            self._stop()
        except Exception as exc:  # noqa: BLE001 - a dead connection must not raise
            self._report("stop", exc)

    def _report(self, where: str, exc: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(where, exc)
            except Exception as cb_exc:  # noqa: BLE001 - a broken reporter must not stop audio
                print("awdiscord: voice play reporter failed: " + repr(cb_exc),
                      file=sys.stderr)

    def _run(self) -> None:
        while not self._closed.is_set():
            if self._held.is_set():
                self._closed.wait(0.05)
                continue
            with self._lock:
                front, self._front = self._front, None
            if front is not None:
                gen, pcm, on_start = front
            else:
                try:
                    gen, pcm, on_start = self._q.get(timeout=0.5)
                except queue.Empty:
                    continue
            requeued = False
            try:
                if gen != self._gen:
                    continue
                done = threading.Event()
                try:
                    self._start(pcm, lambda *_: done.set())
                except Exception as exc:  # noqa: BLE001 - skip the clip, keep the queue
                    self._report("play", exc)
                    continue
                if on_start is not None:
                    on_start()
                with self._lock:
                    self._playing = True
                while not done.wait(0.05):
                    if gen != self._gen or self._closed.is_set():
                        self._safe_stop()      # cancelled between dequeue and start
                        break
                with self._lock:
                    self._playing = False
                    if self._cut and gen == self._gen:
                        self._front = (gen, pcm, None)   # cut by hold(): replay it
                        requeued = True
                    self._cut = False
            finally:
                if not requeued:
                    with self._lock:
                        self._pending = max(0, self._pending - 1)


class _Session:
    """One connected voice channel: the sink, the worker, the shared loop."""

    def __init__(self, voice: "DiscordVoice", guild_id: str, channel_id: str,
                 loop: VoiceLoop) -> None:
        self.voice = voice
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.loop = loop
        self.queue: "queue.Queue[tuple]" = queue.Queue()
        self._stop = threading.Event()
        self._cancel: Optional[threading.Event] = None   # the turn being spoken
        self._barged = False
        self._detectors: Dict[str, BargeInDetector] = {}
        #: The notes session, when someone said "Aither, take notes" (else None).
        self.notes: Optional[_Notes] = None
        self._notes_lock = threading.Lock()
        #: Someone ended the notes by voice in a call that runs itself: they stay off
        #: until the room empties, whoever joins next.
        self._auto_stopped = False
        #: Notes that were just ended but whose last utterance may still be in STT.
        self._closing: Optional[_Notes] = None
        #: The worker is transcribing or answering an utterance right now.
        self._busy = False
        #: speaker id -> monotonic deadline: a bare "Aither?" opens one follow-up.
        self._attention: Dict[str, float] = {}
        #: Side threads (lookups, notes summaries) still running -- tests join them.
        self.side_threads: List[threading.Thread] = []
        self.vc = None
        #: Who the turn being answered belongs to (barge-in rights in a crowd).
        self.asker = ""
        #: The council round this bot is part of (None between rounds). Every bot
        #: keeps its own: they agree by observing the room, never by a shared server.
        self._council: Optional[council.CouncilRound] = None
        #: The floor: which OTHER bot members are speaking right now, when the last
        #: one stopped, and which ones have spoken since this bot began a round.
        self._floor_lock = threading.Lock()
        self._floor_speaking: set = set()
        self._floor_since: Dict[str, float] = {}
        self._floor_until = 0.0
        self._spoke_ids: set = set()
        self.player = _Player(
            lambda pcm, after: voice._clip_start(guild_id, pcm, after),
            lambda: voice._clip_stop(guild_id),
            on_error=self._play_error)
        #: monotonic time a clip last failed "Not connected to voice" (None = fine),
        #: and since when the watchdog has seen this session off the socket.
        self._play_down_at: Optional[float] = None
        self._down_since: Optional[float] = None
        self._worker = threading.Thread(target=self._run, name="awdiscord-voice",
                                        daemon=True)
        self._worker.start()
        #: monotonic time of the lead's last relay or heartbeat (peer side).
        self._lead_alive_at = 0.0
        #: How many fillers this session said (they rotate).
        self._fillers_said = 0
        #: Decoded audio of fixed lines said with ``say(cache=True)`` (the fillers).
        self._said_audio: Dict[str, bytes] = {}
        #: The council card waiting on the owner, and when it went up.
        self._council_card = ""
        self._council_card_at = 0.0
        #: An interruption paused the answer: who, and when they last made a sound.
        self._hold_user = ""
        self._hold_voice_at = 0.0
        #: Per-session DJ deck (lazily created on first song request or sync).
        self.dj: Optional[dj.DJDeck] = None
        if getattr(voice.config, "relay_heard", ()):
            threading.Thread(target=self._lead_heartbeat, name="awdiscord-voice-beat",
                             daemon=True).start()

    def _play_error(self, where: str, exc: Exception) -> None:
        self.voice.log(event="voice_play_error", guild=self.guild_id, where=where,
                       error=type(exc).__name__, detail=str(exc)[:200])
        self.play_failed(exc)

    def play_failed(self, exc: Exception) -> None:
        """A clip that failed because the voice socket is gone arms the rejoin watchdog."""
        text = str(exc).lower()
        down = "not connected" in text or "no voice client" in text
        if down and self._play_down_at is None:
            self._play_down_at = time.monotonic()

    def submit(self, user_id: str, user_name: str, pcm: bytes) -> None:
        if not isinstance(pcm, HeardText) and self._lead_present():
            return          # the lead transcribes for the room; barge-in still hears it
        if (getattr(self.voice.config, "relay_heard", ()) and self._routes()
                and not isinstance(pcm, HeardText)):
            self._ear_queue().put((user_id, user_name, pcm, time.monotonic()))
            return
        self.queue.put((user_id, user_name, pcm, time.monotonic()))

    def _lead_heartbeat(self) -> None:
        """Lead side: tell the peers every LEAD_BEAT_S that this bot relays for the room."""
        while not self._stop.is_set():
            try:
                self.voice.relay_ping(self.guild_id)
            except Exception as exc:  # noqa: BLE001 - a beat must never kill the session
                self.voice.log(event="voice_relay_error", guild=self.guild_id,
                               error=type(exc).__name__, detail=str(exc)[:160])
            self._stop.wait(LEAD_BEAT_S)

    def lead_alive(self) -> None:
        self._lead_alive_at = time.monotonic()

    def _lead_present(self) -> bool:
        """The lead bot is in this channel AND has relayed recently, so it transcribes.

        Both halves: a lead that is present but runs a build without the relay (an old
        image after a rebuild) never beats, and this peer goes back to its own STT
        within LEAD_STALE_S instead of going deaf.
        """
        lead = str(getattr(self.voice.config, "hear_from_lead", "") or "")
        if not lead:
            return False
        if time.monotonic() - self._lead_alive_at > LEAD_STALE_S:
            return False
        channel = getattr(getattr(self, "vc", None), "channel", None)
        members = getattr(channel, "members", None) or []
        return any(str(getattr(m, "id", "")) == lead for m in members)

    def _ear_queue(self) -> "queue.Queue[tuple]":
        """The lead's ear: transcribe at once, relay, then queue the text.

        The worker answers one turn at a time; transcribing there would hold every
        peer's words until the lead finished speaking. The ear never waits on a turn.
        """
        ear = getattr(self, "_ear", None)
        if ear is None:
            ear = self._ear = queue.Queue()
            threading.Thread(target=self._ear_run, name="awdiscord-voice-ear",
                             daemon=True).start()
        return ear

    def _ear_run(self) -> None:
        loop = self.loop
        rate = int(getattr(getattr(loop, "config", None), "sample_rate", 16000) or 16000)
        while not self._stop.is_set():
            try:
                user_id, user_name, pcm, heard_at = self._ear.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                t0 = time.monotonic()
                text = (loop.transcriber.transcribe(pcm, sample_rate=rate) or "").strip()
                stt_ms = int((time.monotonic() - t0) * 1000)
                phantom = getattr(loop, "_phantom", None)
                if not text or (callable(phantom) and phantom(text, pcm)):
                    self._resolve_hold(user_id, "")
                    continue
                consumed = self._resolve_hold(user_id, text)
                self.voice.log(event="voice_ear", guild=self.guild_id, user=user_name,
                               stt_ms=stt_ms, heard=text[:120])
                self.voice.relay_heard(self.guild_id, user_id, user_name, text, heard_at)
                if not consumed:
                    self.queue.put((user_id, user_name, HeardText(text), heard_at))
            except Exception as exc:  # noqa: BLE001 - one bad clip must not deafen the room
                self.voice.log(event="voice_ear_error", guild=self.guild_id,
                               error=type(exc).__name__, detail=str(exc)[:200])

    def submit_text(self, user_id: str, user_name: str, text: str,
                    age_ms: int = 0) -> None:
        """Queue a line the lead already transcribed, as if this bot had heard it."""
        heard_at = time.monotonic() - max(0, int(age_ms)) / 1000.0
        if self._resolve_hold(user_id, text):
            return
        self.queue.put((user_id, user_name, HeardText(text), heard_at))

    def _latest(self, item, keep_all: bool = False):
        """The utterance worth answering now: the newest one, if it is still fresh.

        Utterances queue while a turn is being answered. Answering each in order
        made every reply later than the last (2026-11-07: first audio 24 s -> 52 s
        over five turns, while background audio kept the mic busy). Only the newest
        is answered; the skipped ones and any older than ``stale_ms`` are dropped
        and counted.

        ``keep_all`` (a wake-word room, a notes session): every utterance is heard in
        order. Most of them cost one STT call and no model call, and dropping them
        would lose a note or the one line that said "Aither". A notes session never
        drops a stale one either.
        """
        if keep_all:
            if self.notes is not None:
                return item
            stale_ms = int(getattr(self.voice.config, "stale_ms", 0) or 0)
            age_ms = int((time.monotonic() - item[3]) * 1000)
            if stale_ms > 0 and age_ms > stale_ms * 3:
                self.voice.log(event="voice_utterance_dropped", guild=self.guild_id,
                               skipped=0, stale=True, age_ms=age_ms)
                return None
            return item
        skipped = 0
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                break
            skipped += 1
        stale_ms = int(getattr(self.voice.config, "stale_ms", 0) or 0)
        age_ms = int((time.monotonic() - item[3]) * 1000)
        stale = stale_ms > 0 and age_ms > stale_ms
        if skipped or stale:
            self.voice.log(event="voice_utterance_dropped", guild=self.guild_id,
                           skipped=skipped, stale=stale, age_ms=age_ms)
        return None if stale else item

    # -- barge-in ------------------------------------------------------------
    def heard(self, user_id: str, pcm16k: bytes) -> bool:
        """Inbound speech (16 kHz mono) from ``user_id``; True when it barged in."""
        config = self.voice.config
        user_id = str(user_id)
        # Gently duck background music while a human is talking so speech stays clear.
        deck = getattr(self, "dj", None)
        if deck is not None and deck.playing:
            mixer = deck.mixer
            if mixer is not None and pcm_rms(pcm16k) >= config.speech_rms:
                mixer.duck_for_human(0.75)
        # In a wake-word room people talk to EACH OTHER over Aither; only the person
        # it is answering can talk over it ("Aither, stop" from anyone else still
        # lands as the next utterance).
        asker = getattr(self, "asker", "")
        crosstalk = bool(asker) and asker != user_id and self.wake_required()
        if not config.barge_in or not self.player.active or crosstalk:
            det = self._detectors.get(user_id)
            if det is not None:
                det.reset()
            return False
        if getattr(self.player, "held", False):
            if user_id == self._hold_user and pcm_rms(pcm16k) >= config.speech_rms:
                self._hold_voice_at = time.monotonic()
            return False
        det = self._detectors.get(user_id)
        if det is None:
            det = self._detectors[user_id] = BargeInDetector(
                config.speech_rms, config.barge_in_ms)
        if det.feed(pcm16k):
            self._pause_for(user_id)
            return True
        return False

    def _pause_for(self, user_id: str) -> None:
        """Talked over: stop mid-sentence like a person, then decide what it was.

        2026-11-22, the owner: handle me accidentally cutting off a response by
        talking -- restart from where it stopped once I stop. A cough, a "yeah" or a
        "sorry, go on" resumes the cut sentence; real words cancel the answer and
        become the next turn; HOLD_RESUME_S of silence resumes.
        """
        hold = getattr(self.player, "hold", None)
        if not callable(hold) or not hold():
            self.barge_in(user_id)
            return
        self._hold_user = user_id
        self._hold_voice_at = time.monotonic()
        self.voice.log(event="voice_barge_pause", guild=self.guild_id, user=user_id)
        threading.Thread(target=self._hold_watch, name="awdiscord-voice-hold",
                         daemon=True).start()

    def _hold_watch(self) -> None:
        while self.player.held and not self._stop.is_set():
            if time.monotonic() - self._hold_voice_at >= HOLD_RESUME_S:
                self._resume("silence")
                return
            self._stop.wait(0.1)

    def _resume(self, why: str) -> None:
        if self.player.held:
            self.player.resume()
            self.voice.log(event="voice_barge_resume", guild=self.guild_id,
                           user=self._hold_user, why=why)
        self._hold_user = ""

    def _resolve_hold(self, user_id: str, text: str) -> bool:
        """The interruption's words arrived. True = consumed (the answer resumed)."""
        if not getattr(self.player, "held", False) or str(user_id) != self._hold_user:
            return False
        body = strip_wake_word(text, getattr(self.voice.config, "wake_words",
                                             DEFAULT_WAKE_WORDS))
        if not (text or "").strip() or is_backchannel(text if body is None else body):
            self._resume("backchannel")
            return True
        self._hold_user = ""
        self.barge_in(str(user_id))          # real words: drop the answer, answer them
        return False

    def barge_in(self, user_id: str = "") -> None:
        """Stop talking: cancel the stream, drop the queued sentences, stop playback."""
        cancel = self._cancel
        if cancel is not None:
            cancel.set()
        self._barged = True
        dropped = self.player.cancel()
        self.voice.log(event="voice_barge_in", guild=self.guild_id, user=user_id,
                       dropped=dropped)

    # -- the floor: several bots, one voice channel ---------------------------
    def canonical(self) -> str:
        """The roster name this bot answers to ("aither" when it has no persona)."""
        return council.persona_name(getattr(self.voice.config, "persona", ""))

    def begin_round(self) -> None:
        """Start counting which other bots have spoken for THIS addressed turn."""
        with self._floor_lock:
            self._spoke_ids = set()

    def floor_started(self, member) -> None:
        """A bot member began speaking (a SPEAKING event; its audio is still dropped)."""
        mid = str(getattr(member, "id", "") or "")
        if not mid or not getattr(member, "bot", False):
            return
        vc = getattr(self, "vc", None)
        if mid == str(getattr(getattr(vc, "user", None), "id", "") or ""):
            return                          # never our own clip: not a council voice
        with self._floor_lock:
            self._floor_speaking.add(mid)
            self._floor_since[mid] = time.monotonic()
            self._spoke_ids.add(mid)

    def floor_stopped(self, member) -> None:
        """A bot member stopped speaking: the floor settles, then frees. A human's stop
        never touches the floor (the same rule as ``floor_started``)."""
        mid = str(getattr(member, "id", "") or "")
        if not mid or not getattr(member, "bot", False):
            return
        with self._floor_lock:
            self._floor_speaking.discard(mid)
            self._floor_since.pop(mid, None)
            self._floor_until = time.monotonic() + FLOOR_SETTLE_S

    def floor_busy(self) -> bool:
        """Another bot is speaking (or just stopped, in the settle window)."""
        with self._floor_lock:
            now = time.monotonic()
            # A missed SPEAKING stop (an unmapped ssrc, a dropped gateway event) once
            # wedged the floor forever: every later turn was "skipped" and a council
            # could never start again. A speech is never this long here.
            for mid in [m for m, t in self._floor_since.items()
                        if now - t > FLOOR_MAX_S]:
                self._floor_speaking.discard(mid)
                self._floor_since.pop(mid, None)
            return bool(self._floor_speaking) or now < self._floor_until

    def heard_speakers(self) -> int:
        """How many distinct other bots have spoken since :meth:`begin_round`."""
        with self._floor_lock:
            return len(self._spoke_ids)

    def _slot(self, index: int, abort=None, max_wait_s=None) -> str:
        waiter = council.SlotWaiter(
            self.floor_busy, self.heard_speakers, abort=abort,
            poll_s=min(0.1, max(0.01, float(self.voice.config.slot_s) / 20.0)))
        return waiter.wait(index, slot_s=float(self.voice.config.slot_s),
                           max_wait_s=max_wait_s)

    def _council_active(self) -> bool:
        state = self._council
        return state is not None and not state.verdict_claimed.is_set()

    def _council_prior(self, state: council.CouncilRound) -> list:
        """The lines already posted to this voice channel's text chat, this round."""
        # From the round's own start, not "the last 5 seconds": a member's third
        # slot or the verdict comes 10-40 s after the first line, so a fixed short
        # window left the later speakers (and the lead) reading only the line just
        # before them -- the council could not see what the round had said.
        since = time.strftime("%Y-%m-%dT%H:%M:%S",
                              time.gmtime(state.started_wall - 1.0))
        names = tuple(state.speakers) + (state.lead,)
        return council.prior_lines(
            self.voice.read_recent(self.channel_id, limit=30), names=names,
            limit=int(getattr(self.voice.config, "council_max_agents", 5)),
            since_iso=since)

    def _notes_hear(self, text: str, user_id: str, user_name: str,
                    heard_at: float) -> None:
        """A line said while notes run is recorded whatever else it is addressed to."""
        if (self.notes or self._closing) is not None:
            self._note(user_name, text, heard_at, user_id)

    def _one_speech(self, prompt: str, user_id: str, user_name: str) -> str:
        """One council/multi-name line from this bot's own agent (blocking; side thread)."""
        thinker = self._side_thinker(user_id, user_name, spoken=True, clip_chars=2500)
        if thinker is None:
            return ""
        try:
            return council.one_line(thinker.think(prompt) or "")
        except Exception as exc:  # noqa: BLE001 - one failed line must not end the round
            self.voice.log(event="voice_council_error", guild=self.guild_id,
                           user=user_name, error=type(exc).__name__,
                           detail=str(exc)[:160])
            return ""

    def _start_multi_name(self, addressing: council.Addressing, user_id: str,
                          user_name: str) -> None:
        """Each named bot answers once: "Atlas, Aither and Lyra, quick take on X"."""
        me = self.canonical()
        names = addressing.names
        if me not in names:
            self.voice.log(event="voice_for_other", guild=self.guild_id,
                           user=user_name, heard=addressing.raw[:80],
                           names=list(names))
            return
        self.voice.log(event="voice_multi_name", guild=self.guild_id, user=user_name,
                       names=list(names), me=me, index=names.index(me),
                       question=addressing.body[:120])
        self._side("multi-name", self._multi_name_turn, addressing, str(user_id),
                   user_name)

    def _multi_name_turn(self, addressing: council.Addressing, user_id: str,
                         user_name: str) -> None:
        me = self.canonical()
        names = addressing.names
        if me not in names:
            return
        index = names.index(me)
        question = addressing.body.strip()
        if not question:
            if index == 0 and not self._stop.is_set():
                self.say("Yes?")
            return
        self.begin_round()
        took = self._slot(index)
        self.voice.log(event="voice_slot", guild=self.guild_id, user=user_name,
                       kind="multi", speaker=me, index=index, verdict=took,
                       heard=self.heard_speakers())
        if took != "now" or self._stop.is_set():
            return
        prompt = (question + "\n\n(" + str(len(names)) + " of you were named in a "
                  "voice channel. Answer in ONE short spoken sentence, as your own "
                  "answer; do not repeat what the others might say.)")
        line = self._one_speech(prompt, user_id, user_name)
        if line:
            self.say(line)
            self.voice.log(event="voice_multi_answer", guild=self.guild_id,
                           user=user_name, speaker=me, index=index, line=line[:160])

    def _start_council(self, addressing: council.Addressing, user_id: str,
                       user_name: str) -> None:
        """One round then the lead's verdict: "Atlas, Demi, Lyra, discuss X"."""
        config = self.voice.config
        me = self.canonical()
        plan = council.plan_council(addressing.names, lead=council.LEAD,
                                    max_agents=int(config.council_max_agents),
                                    budget_s=float(config.council_budget_s))
        if me != plan.lead and me not in plan.speakers:
            self.voice.log(event="voice_for_other", guild=self.guild_id,
                           user=user_name, heard=addressing.raw[:80],
                           names=list(addressing.names))
            return
        if self._council_active():
            self.voice.log(event="voice_council_busy", guild=self.guild_id,
                           user=user_name)
            return
        question = addressing.body.strip() or addressing.raw.strip()
        state = council.CouncilRound(question=question, speakers=plan.speakers,
                                     lead=plan.lead, budget_s=plan.budget_s)
        self._council = state
        self.voice.log(event="voice_council_start", guild=self.guild_id,
                       user=user_name, names=list(addressing.names),
                       speakers=list(plan.speakers), lead=plan.lead,
                       capped=plan.capped, question=question[:120])
        self._side("council", self._council_turn, state, str(user_id), user_name)

    def _council_turn(self, state: council.CouncilRound, user_id: str,
                      user_name: str) -> None:
        me = self.canonical()
        try:
            if me == state.lead:
                self.begin_round()
                budget = max(1.0, state.deadline - time.monotonic())
                took = self._slot(len(state.speakers), abort=state.stop.is_set,
                                  max_wait_s=budget)
                self.voice.log(event="voice_slot", guild=self.guild_id,
                               user=user_name, kind="council-lead",
                               speaker=me, index=len(state.speakers), verdict=took,
                               heard=self.heard_speakers())
                if took == "skipped" and not state.stop.is_set():
                    # 2026-11-23 rehearsal: three members spoke, the lead's fallback
                    # fired at 36 s while Lyra still held the floor, and the round
                    # ended with no verdict, no report and no card. The lead is the
                    # one slot that must not skip: wait for the floor, then close.
                    end = time.monotonic() + LEAD_FLOOR_WAIT_S
                    while self.floor_busy() and time.monotonic() < end:
                        if self._stop.wait(0.1):
                            return
                    self.voice.log(event="voice_slot", guild=self.guild_id,
                                   user=user_name, kind="council-lead",
                                   speaker=me, index=len(state.speakers),
                                   verdict="late", heard=self.heard_speakers())
                if self._stop.is_set():
                    return
                self._council_verdict(state, user_id, user_name)
                return
            index = state.speakers.index(me)
            self.begin_round()
            budget = max(1.0, state.deadline - time.monotonic())
            took = self._slot(index, abort=state.stop.is_set, max_wait_s=budget)
            self.voice.log(event="voice_slot", guild=self.guild_id, user=user_name,
                           kind="council", speaker=me, index=index, verdict=took,
                           heard=self.heard_speakers())
            if took == "skipped" and not state.stop.is_set():
                # A busy floor at the slot (the 2026-11-23 rehearsal lost Lyra this
                # way): wait for it to clear, like a person waiting their turn.
                end = min(state.deadline, time.monotonic() + MEMBER_FLOOR_WAIT_S)
                while self.floor_busy() and time.monotonic() < end:
                    if self._stop.wait(0.1):
                        return
                if not self.floor_busy() and time.monotonic() < state.deadline:
                    took = "late"
            if took not in ("now", "late") or state.stop.is_set() or self._stop.is_set():
                return
            prior = self._council_prior(state)
            line = self._one_speech(council.member_prompt(state.question, prior, me),
                                    user_id, user_name)
            if not line:
                return
            self.voice.post_text(self.channel_id, council.council_line(me, line))
            if not state.stop.is_set():
                self.say(line)
            self.voice.log(event="voice_council_line", guild=self.guild_id,
                           user=user_name, speaker=me, lead=False,
                           prior=len(prior), line=line[:160])
        finally:
            # The lead too: its turn thread ends when the round does (verdict said,
            # or its slot skipped). Leaving it set kept `_council_active()` true for
            # good, so one busy slot refused every later council as "busy" and a
            # stray "enough" minutes later made the lead deliver a stale verdict.
            if self._council is state:
                self._council = None

    def _council_verdict(self, state: council.CouncilRound, user_id: str,
                         user_name: str) -> None:
        """The lead's one-line verdict; the first caller wins the race."""
        if state.verdict_claimed.is_set():
            return
        state.verdict_claimed.set()
        try:
            prior = self._council_prior(state)
            prompt = council.verdict_prompt(state.question, prior,
                                            stopped=state.stop.is_set(),
                                            lead=state.lead)
            line = self._one_speech(prompt, user_id, user_name)
            if line and not self._stop.is_set():
                self.voice.post_text(self.channel_id,
                                     council.council_line(state.lead, line))
                self.say(line)
            self.voice.log(event="voice_council_verdict", guild=self.guild_id,
                           user=user_name, lead=state.lead, stopped=state.stop.is_set(),
                           lines=len(prior), verdict=line[:160])
            if line and council.wants_report(state.question):
                self._council_report(state, prior, line)
        finally:
            if self._council is state:
                self._council = None

    def _council_report(self, state: council.CouncilRound, prior, verdict: str) -> None:
        """Owner asked for a decision: DM the written report and raise a decision card.

        2026-11-22, the owner: "tell the agents to have a discussion, figure it out,
        send me a report and a decision, and I just get a notification" -- then answer
        in the app or join the call. The DM is the report; the card is the decision
        (it reaches the desk, the phone and the app like every other card). Each half
        fails on its own and says so in the log; neither blocks the spoken verdict.
        """
        report = council.report_text(state.question, prior, verdict, lead=state.lead)
        bot = getattr(self.voice, "bot", None)
        sent = card = ""
        try:
            notify = getattr(bot, "notify_owners", None)
            if callable(notify):
                notify(report)
                sent = "dm"
        except Exception as exc:  # noqa: BLE001 - the card still goes up
            self.voice.log(event="voice_council_report_error", guild=self.guild_id,
                           where="dm", error=type(exc).__name__, detail=str(exc)[:160])
        try:
            solver = self._decisions(bot)
            raise_decision = getattr(solver, "raise_decision", None)
            if not callable(raise_decision):
                self.voice.log(event="voice_council_report_error", guild=self.guild_id,
                               where="card", error="NoDecisionClient",
                               detail="no harness URL: the card could not be raised")
            if callable(raise_decision):
                card = raise_decision(
                    title="Council: " + council.one_line(state.question, 90),
                    summary="The council discussed this in voice. Verdict: " + verdict,
                    facts=[council.name_label(n) + ": " + ln for n, ln in prior if ln],
                    options=[
                        {"key": "go", "label": "Go with the verdict",
                         "consequence": "The council's verdict stands."},
                        {"key": "talk", "label": "Talk it through",
                         "consequence": "Join the voice call, or answer here in text."},
                        {"key": "no", "label": "No",
                         "consequence": "The verdict is dropped."}],
                    default="talk",
                    dedupe_key=f"council:{self.guild_id}:{int(state.started_wall)}",
                    agent=state.lead)
        except Exception as exc:  # noqa: BLE001 - the report was still sent
            self.voice.log(event="voice_council_report_error", guild=self.guild_id,
                           where="card", error=type(exc).__name__, detail=str(exc)[:160])
        self.voice.log(event="voice_council_report", guild=self.guild_id,
                       sent=sent or None, card=card or None, lines=len(prior))
        if card:
            self._council_card, self._council_card_at = card, time.monotonic()
        if card and not self._stop.is_set():
            self.say("I sent you the report and a decision card. "
                     "You can answer it in the app, or just tell me here.")

    def _decisions(self, bot):
        """The bot's solver, else a decisions-only client from the harness env."""
        solver = getattr(bot, "solver", None)
        if solver is not None:
            return solver
        cached = getattr(self, "_decision_client", None)
        if cached is None:
            from awdiscord.solve import Solver  # noqa: PLC0415 - only cards need it
            cached = self._decision_client = Solver.decisions_from_env(self.canonical())
        return cached

    def _answer_card_by_voice(self, user_id: str, text: str) -> bool:
        """"Aither, go with it" / "Aither, no": the owner answers the card out loud.

        Only the owner (an operator), only while a council card from this call is
        open (CARD_VOICE_S), and only when the line names this bot. True = handled.
        """
        card = self._council_card
        if not card or time.monotonic() - self._council_card_at > CARD_VOICE_S:
            return False
        bot = getattr(self.voice, "bot", None)
        owners = {str(o) for o in (getattr(bot, "owners", None) or ())}
        if str(user_id) not in owners:
            return False
        body = strip_wake_word(text, getattr(self.voice.config, "wake_words",
                                             DEFAULT_WAKE_WORDS))
        if body is None:
            return False
        choice = council.card_answer(body)
        if not choice:
            return False
        try:
            self._decisions(bot).answer_decision(card, choice, note=text, via="voice")
        except Exception as exc:  # noqa: BLE001 - say it failed, keep the card open
            self.voice.log(event="voice_card_answer_error", guild=self.guild_id,
                           card=card, error=type(exc).__name__, detail=str(exc)[:160])
            self.say("I couldn't record that. The card is still open in the app.")
            return True
        self._council_card = ""
        self.voice.log(event="voice_card_answered", guild=self.guild_id, card=card,
                       choice=choice)
        self.say("Got it, going with the verdict." if choice == "go"
                 else "Okay, dropped.")
        return True

    def _council_stop(self, user_id: str, user_name: str, heard: str) -> None:
        """End the round on "enough" / "wrap it up" / "stop"; the lead sums up now."""
        state = self._council
        if state is None:
            return
        state.stop.set()
        self.voice.log(event="voice_council_stop", guild=self.guild_id,
                       user=user_name, heard=heard[:80])
        if self.canonical() == state.lead:
            self._side("council-verdict", self._council_verdict, state,
                       str(user_id), user_name)

    # -- the worker ----------------------------------------------------------
    def _streams(self) -> bool:
        return bool(self.voice.config.stream
                    and callable(getattr(self.loop, "handle_utterance_stream", None)))

    def _stream_turn(self, pcm: bytes, heard_at: float, text: Optional[str] = None):
        """Sentence -> TTS -> the playback queue, while the model is still writing.

        ``text`` is an already-transcribed (wake-word-stripped) turn; without it the
        loop transcribes ``pcm`` itself. While no sentence has arrived the stuck guard
        is armed: after ``stuck_s`` the room hears that the model is the wait.
        """
        player = self.player
        gen = player.generation()
        cancel = threading.Event()
        first = threading.Event()
        emitted = threading.Event()
        stamp: Dict[str, int] = {}
        self._cancel = cancel
        self._barged = False

        def started() -> None:
            if not first.is_set():
                stamp["first_audio_ms"] = int((time.monotonic() - heard_at) * 1000)
                first.set()

        def emit(sentence: str, audio: bytes, audio_format: str):
            emitted.set()
            if cancel.is_set() or player.generation() != gen:
                return False
            if not audio:
                return True
            pcm48 = self.voice._decode(audio, audio_format)
            if cancel.is_set():
                return False
            return player.enqueue(pcm48, gen, started)

        guard = self._stuck_guard(emitted, cancel, heard_at, stamp)
        try:
            if text is None:
                turn = self.loop.handle_utterance_stream(
                    pcm, emit=emit, cancel=cancel,
                    max_chars=self.voice.config.sentence_chars)
            else:
                turn = self.loop.answer_stream(
                    text, emit=emit, cancel=cancel,
                    max_chars=self.voice.config.sentence_chars)
        finally:
            guard.cancel()
            self._cancel = None
        if turn is None:
            return None
        if "stuck_notice_ms" in stamp:
            turn.timings["stuck_notice_ms"] = stamp["stuck_notice_ms"]
        if turn.timings.get("sentences") and not cancel.is_set():
            first.wait(5.0)                 # a one-sentence reply may not be on air yet
        if "first_audio_ms" in stamp:
            turn.timings["first_audio_ms"] = stamp["first_audio_ms"]
        turn.barged_in = bool(turn.barged_in or self._barged)
        return turn

    def _routes(self) -> bool:
        """The loop can be transcribed first and answered second (a real VoiceLoop).

        That split is what lets the session read the words BEFORE deciding: wake
        word, notes, a background lookup, or an ordinary turn."""
        loop = self.loop
        return bool(getattr(loop, "transcriber", None) is not None
                    and callable(getattr(loop, "answer", None)))

    def humans(self) -> int:
        """People (not bots) in the voice channel right now."""
        channel = getattr(getattr(self, "vc", None), "channel", None)
        members = getattr(channel, "members", None) or []
        return sum(1 for m in members if not getattr(m, "bot", False))

    def other_bots(self) -> int:
        """Bots in the voice channel other than this one."""
        vc = getattr(self, "vc", None)
        me = str(getattr(getattr(vc, "user", None), "id", "") or "")
        members = getattr(getattr(vc, "channel", None), "members", None) or []
        return sum(1 for m in members
                   if getattr(m, "bot", False) and str(getattr(m, "id", "")) != me)

    def wake_required(self) -> bool:
        config = self.voice.config
        mode = getattr(config, "wake", "auto")
        if mode == "on":
            return True
        if mode == "off":
            return False
        if not getattr(config, "lead", True) and self.other_bots() > 0:
            return True                       # a twin among bots waits for its name
        return self.humans() >= 2

    def _run(self) -> None:
        while not self._stop.is_set():
            self._busy = False
            try:
                user_id, user_name, pcm, heard_at = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self._busy = True
            routes = self._routes()
            keep_all = routes and (self.notes is not None or self.wake_required())
            item = self._latest((user_id, user_name, pcm, heard_at), keep_all=keep_all)
            if item is None:
                continue
            user_id, user_name, pcm, heard_at = item
            self.loop.user = user_name
            # The speaker's Discord id decides the tools (owner-only stays owner-only),
            # exactly as it does for a text message from the same user (2026-11-01).
            bind = getattr(getattr(self.loop, "thinker", None), "set_speaker", None)
            if callable(bind):
                bind(user_id, user_name)
            if routes:
                try:
                    self._route(user_id, user_name, pcm, heard_at)
                except Exception as exc:   # a failed turn keeps the channel open
                    self.voice.log(event="voice_turn_error", user=user_name,
                                   error=type(exc).__name__, detail=str(exc)[:200])
                    self.say("Sorry, the model didn't answer. Try me again in a minute.")
                continue
            streams = self._streams()
            try:
                if streams:
                    turn = self._stream_turn(pcm, heard_at)
                else:
                    turn = self.loop.handle_utterance(pcm)
            except Exception as exc:       # a failed turn keeps the channel open
                self.voice.log(event="voice_turn_error", user=user_name,
                               error=type(exc).__name__, detail=str(exc)[:200])
                continue
            if turn is None:
                continue
            self._log_turn(user_name, turn, streams)
            if not streams:
                self.voice.play_turn(self.guild_id, turn)
        self._busy = False

    def _log_turn(self, user_name: str, turn: VoiceTurn, streams: bool,
                  extra: Optional[dict] = None) -> None:
        extra = dict(extra or {})
        if streams:
            thinker = getattr(self.loop, "thinker", None)
            fallback = getattr(thinker, "fallback_reason", "")
            timing = getattr(thinker, "timing", None)
            if isinstance(timing, dict):
                for key, value in timing.items():
                    extra.setdefault(key, value)
            self.voice.log(event="voice_turn", user=user_name,
                           heard=turn.transcript[:160], said=turn.reply[:160],
                           streamed=not fallback, fallback=fallback or None,
                           barged_in=turn.barged_in, **turn.timings, **extra)
            return
        stages = getattr(self, "timings", None)       # a per-stage timer, when wired
        if isinstance(stages, dict):
            for key, value in stages.items():
                extra.setdefault(key, value)
        self.voice.log(event="voice_turn", user=user_name,
                       heard=turn.transcript[:160], said=turn.reply[:160],
                       audio_bytes=len(turn.audio), **extra)

    # -- routing: wake word, notes, background lookups, an ordinary turn ------
    def _route(self, user_id: str, user_name: str, pcm: bytes, heard_at: float) -> None:
        loop = self.loop
        queue_ms = int((time.monotonic() - heard_at) * 1000)
        t0 = time.monotonic()
        rate = int(getattr(getattr(loop, "config", None), "sample_rate", 16000) or 16000)
        relayed = isinstance(pcm, HeardText)
        if relayed:
            text = str(pcm).strip()
        else:
            text = (loop.transcriber.transcribe(pcm, sample_rate=rate) or "").strip()
        stt_ms = int((time.monotonic() - t0) * 1000)
        phantom = getattr(loop, "_phantom", None)
        if not text or (not relayed and callable(phantom) and phantom(text, pcm)):
            if not relayed:
                self._resolve_hold(user_id, "")
            return
        if not relayed and self._resolve_hold(user_id, text):
            return
        if self._answer_card_by_voice(str(user_id), text):
            return
        config = self.voice.config
        addressing = council.parse_addresses(text)
        mine = self.canonical()
        own_words = {w.lower() for w in getattr(config, "wake_words",
                                                 DEFAULT_WAKE_WORDS)}
        # "Enough" / "wrap it up" / "stop" ends an active council at once, named
        # ("Aither, enough") or bare. It is never a model turn.
        if self._council_active() and council.is_stop(addressing.body or text):
            self._council_stop(str(user_id), user_name, text)
            return
        # Several roster names at the start: each named bot answers ONCE, in the
        # order named; with a discussion cue it is one council round + verdict.
        if len(addressing.names) >= 2 and getattr(config, "multi_name", True):
            self._notes_hear(text, user_id, user_name, heard_at)
            if (getattr(config, "council", True)
                    and council.is_council_cue(addressing.body)):
                self._start_council(addressing, user_id, user_name)
            else:
                self._start_multi_name(addressing, user_id, user_name)
            return
        body = strip_wake_word(text, getattr(config, "wake_words", DEFAULT_WAKE_WORDS))
        if (body is None and len(addressing.names) == 1
                and addressing.names[0] == mine and mine in own_words):
            # An alias the configured wake word does not spell ("Demi" for Demiurge).
            body = addressing.body
        woke = body is not None
        if body is None:
            deadline = self._attention.pop(str(user_id), 0.0)
            if deadline and time.monotonic() <= deadline:
                body, woke = text, True
            elif strip_wake_word(text, getattr(config, "other_names", ()) or ()) is not None:
                # "Lyra, ..." in a room Lyra shares: hers, not ours, even for the lead.
                self.voice.log(event="voice_for_other", guild=self.guild_id,
                               user=user_name, heard=text[:80])
                return
            elif self.wake_required():
                if (self.notes or self._closing) is not None:
                    self._note(user_name, text, heard_at, user_id)
                else:
                    self.voice.log(event="voice_no_wake", guild=self.guild_id,
                                   user=user_name, heard=text[:80], stt_ms=stt_ms)
                return
            else:
                body = text
        kind, arg = parse_command(body)
        if kind == "notes_start":
            self.start_notes(user_id, user_name)
            return
        if kind == "notes_stop":
            if self.notes is not None:
                self._auto_stopped = True
                self.stop_notes(user_name)
            elif self.player.active:
                self.barge_in(str(user_id))
            elif self.dj is not None and (self.dj.current is not None or self.dj.sync.enabled):
                self.dj.stop()
                self.say("Stopped the music.")
            return
        if kind in ("notes_pause", "notes_resume"):
            if self.notes is not None:
                self.pause_notes(user_name, kind == "notes_pause")
            elif self.dj is not None and self.dj.current is not None:
                if kind == "notes_pause":
                    self.dj.pause()
                    self.say("Paused the music.")
                else:
                    self.dj.resume()
                    self.say("Resuming the music.")
            else:
                self.pause_notes(user_name, kind == "notes_pause")
            return
        if kind.startswith("dj_"):
            self._handle_dj_spoken(kind, arg, str(user_id), user_name)
            return
        taking = (self.notes or self._closing) is not None
        if taking:
            # Notes and answers coexist: every line is recorded, and a line that
            # named her is ALSO answered (until 2026-11-12 a notes session
            # transcribed "Aither, what did we decide?" instead of answering it).
            self._note(user_name, text, heard_at, user_id)
        if kind in ("web", "kb"):
            self.start_background(kind, arg, user_id, user_name)
            return
        if kind == "emote":
            self.do_emote(arg, user_name)
            return
        if kind == "action":
            self.start_action(arg, user_id, user_name)
            return
        if taking and not woke:
            return
        if not body:
            # "Aither?" alone: answer, and let the next thing they say need no name.
            if woke:
                self._attention[str(user_id)] = time.monotonic() + float(
                    getattr(config, "attention_s", 8.0) or 8.0)
                self.say("Yes?")
            return
        timings = {"queue_ms": queue_ms, "stt_ms": stt_ms}
        self.asker = str(user_id)
        if taking:
            body = self._with_notes(body)
        if self._streams():
            turn = self._stream_turn(pcm, heard_at, text=body)
            if turn is None:
                return
            turn.timings.update(timings)
            self._log_turn(user_name, turn, True)
            self._note_reply(turn)
            return
        guard_cancel = threading.Event()
        guard = self._stuck_guard(guard_cancel, threading.Event(), heard_at, timings)
        try:
            turn = loop.answer(body)
        finally:
            guard.cancel()
            guard_cancel.set()          # a filler still in TTS is no longer wanted
        self._log_turn(user_name, turn, False, extra=timings)
        self._note_reply(turn)
        self.voice.play_turn(self.guild_id, turn)

    def _with_notes(self, question: str, limit: int = 2500) -> str:
        """The question plus what the call has said so far.

        Her chat history holds only the turns addressed to her, so without this
        "Aither, what did we decide?" was answered "I have no record of that" while
        the decision sat in her own notes (measured 2026-11-12). The newest lines
        win when the call is long; the question itself is not repeated.
        """
        notes = self.notes
        notes = notes or self._closing
        if notes is None:
            return question
        with self._notes_lock:
            lines = [n + ": " + t for _, n, t in (notes.lines or [])[:-1]]
        kept: List[str] = []
        used = 0
        for line in reversed(lines):
            used += len(line) + 1
            if used > limit:
                break
            kept.append(line)
        if not kept:
            return question
        return (question + "\n\n(What has been said in this call so far, from your "
                "own notes; answer from it when it holds the answer:\n"
                + "\n".join(reversed(kept)) + ")")

    def _note_reply(self, turn) -> None:
        """Her own answer belongs in the notes: the record shows what the room heard."""
        reply = str(getattr(turn, "reply", "") or "").strip()
        if reply and self.notes is not None:
            self._note("Aither", reply, time.monotonic())

    def do_emote(self, gesture: str, user_name: str = "") -> bool:
        """Play a gesture on the avatar and say one short line over it.

        With no avatar receiver configured the room is told so instead of hearing
        "sure" and seeing nothing happen.
        """
        avatar = self.voice.avatar
        started = time.monotonic()
        ok = bool(avatar is not None and avatar.emote(gesture))
        self.voice.log(event="voice_emote", guild=self.guild_id, user=user_name,
                       gesture=gesture, sent=ok,
                       ms=int((time.monotonic() - started) * 1000))
        self.say(("Watch this." if gesture == "DANCE" else "Sure.") if ok else
                 "I have no body on screen right now, so I can only say it.")
        return ok

    # -- DJ deck -------------------------------------------------------------
    def ensure_dj(self) -> dj.DJDeck:
        """Return (or lazily create) this session's DJ deck."""
        deck = self.dj
        if deck is not None:
            return deck
        avatar = getattr(self.voice, "avatar", None)
        deck = dj.DJDeck(
            self.guild_id,
            self.channel_id,
            attach_mixer=lambda mixer: self.voice._attach_mixer(self.guild_id, mixer),
            say=self.say,
            emote=(avatar.emote if avatar is not None and avatar.configured else None),
            post_card=self.voice._post_or_edit_dj_card,
            on_status_change=self.voice._set_dj_presence,
            log=self.voice.log,
        )
        self.dj = deck
        return deck

    def _handle_dj_spoken(self, kind: str, arg: str, user_id: str,
                          user_name: str) -> None:
        """Execute a spoken DJ command off the STT worker so lookups never block."""
        deck = self.ensure_dj()
        if kind in ("dj_play", "dj_queue"):
            play_now = (kind == "dj_play" and deck.current is None)
            self.say(f"Looking up {arg}." if play_now else f"Queueing {arg}.")
            self._side("dj-req", self._run_dj_request, deck, arg, user_name,
                       user_id, play_now)
            return
        if kind == "dj_skip":
            nxt = deck.skip()
            if nxt is None:
                self.say("Skipped. The queue is empty.")
            elif not deck.dj_mode:
                self.say(f"Skipping to {nxt.display_title()}.")
            return
        if kind == "dj_pause":
            self.say("Paused the music." if deck.pause() else "Nothing is playing.")
            return
        if kind == "dj_resume":
            self.say("Resuming the music." if deck.resume() else "Nothing is paused.")
            return
        if kind == "dj_stop":
            deck.stop()
            self.say("Stopped the music.")
            return
        if kind == "dj_volume":
            if arg.startswith(("+", "-")):
                pct = deck.adjust_volume(int(arg))
            else:
                pct = deck.set_volume(int(arg))
            self.say(f"Volume at {pct} percent.")
            return
        if kind == "dj_now":
            self.say(deck.spoken_status())
            return
        if kind == "dj_sync_on":
            deck.enable_sync(user_id=user_id, user_name=user_name, source="auto")
            self._side("dj-sync", self.voice._sync_member_now, self.guild_id,
                       user_id, user_name)
            self.say("Synced up. I'll follow what you're listening to.")
            return
        if kind == "dj_sync_off":
            deck.disable_sync()
            self.say("Stopped syncing to your music.")
            return
        if kind == "dj_mode":
            on = arg != "off"
            deck.set_dj_mode(on)
            self.say("DJ mode is on. Tell me what you want to hear!" if on
                     else "DJ mode announcements are off. Music stays on.")

    def _run_dj_request(self, deck: dj.DJDeck, query: str, user_name: str,
                        user_id: str, play_now: bool) -> None:
        try:
            track, started = deck.request(
                query, user_name=user_name, user_id=user_id,
                play_now=play_now, announce=True,
            )
        except Exception as exc:  # noqa: BLE001 - spoken error keeps call alive
            self.voice.log(event="dj_request_error", guild=self.guild_id,
                           query=query[:120], error=str(exc)[:180])
            self.say(f"I couldn't find or play {query}. Try another title or link.")
            return
        if not started:
            self.say(f"Queued {track.display_title()}.")

    # -- speaking outside a turn ---------------------------------------------
    def say(self, text: str, *, cache: bool = False,
            wanted: Optional[Callable[[], bool]] = None) -> bool:
        """Speak one short line (an acknowledgement, a status) on the player queue.

        ``cache`` keeps the decoded audio of a fixed line (the stuck fillers) so the
        second time costs no TTS call. ``wanted`` is asked AFTER synthesis: a line
        that is no longer wanted (the real answer got there first) is dropped rather
        than queued in front of it.
        """
        speak = getattr(getattr(self.loop, "speaker", None), "speak", None)
        if not callable(speak) or not text or self._stop.is_set():
            return False
        try:
            pcm48 = self._said_audio.get(text) if cache else None
            if pcm48 is None:
                audio, fmt = speak(text)
                if not audio:
                    return False
                pcm48 = self.voice._decode(audio, fmt or "")
                if cache:
                    self._said_audio[text] = pcm48
            if wanted is not None and not wanted():
                self.voice.log(event="voice_say_dropped", guild=self.guild_id,
                               said=text[:60])
                return False
            return self.player.enqueue(pcm48, self.player.generation())
        except Exception as exc:  # noqa: BLE001 - a status line must never kill the worker
            self.voice.log(event="voice_say_error", guild=self.guild_id,
                           error=type(exc).__name__, detail=str(exc)[:160])
            return False

    def _stuck_guard(self, answered: threading.Event, cancel: threading.Event,
                     heard_at: float, stamp: dict) -> threading.Timer:
        """Arm a timer that says "I'm stuck waiting on the model" if nothing came back.

        2026-11-11: a leaked MicroScheduler lane ("lane llamacpp_local is full (3 of
        3)" with the backend idle) held voice requests until they expired at 120 s;
        the room heard silence and assumed Aither was not listening.
        """
        config = self.voice.config
        wait_s = float(getattr(config, "stuck_s", 0) or 0)
        thinker = getattr(self.loop, "thinker", None)

        def fire() -> None:
            if answered.is_set() or cancel.is_set() or self._stop.is_set():
                return
            timing = getattr(thinker, "timing", None)
            if isinstance(timing, dict) and "first_token_ms" in timing:
                return                      # the model answered; TTS is the wait
            # 2026-11-22: eight bots in one room, each saying "One sec, let me
            # check." at 1.5 s, talked over whoever held the floor. The room is
            # not silent while another bot speaks, so the filler stays quiet.
            busy = getattr(self, "floor_busy", None)
            if callable(busy) and busy():
                self.voice.log(event="voice_stuck_notice_held", guild=self.guild_id)
                return
            stamp["stuck_notice_ms"] = int((time.monotonic() - heard_at) * 1000)
            self.voice.log(event="voice_stuck_notice", guild=self.guild_id,
                           waited_ms=stamp["stuck_notice_ms"])
            # 2026-11-23: the filler's own TTS took longer than the first sentence's
            # (CPU Kokoro, 6-10 s a line), so it could land in the queue AFTER the
            # answer started, or in front of it. Synthesized once per line, and
            # dropped if the answer reached the player first.
            self.say(pick_filler(getattr(config, "stuck_text", "") or VoiceConfig.stuck_text,
                                 self._fillers_said), cache=True,
                     wanted=lambda: not (answered.is_set() or cancel.is_set()
                                         or self._stop.is_set()))
            self._fillers_said += 1

        timer = threading.Timer(wait_s if wait_s > 0 else 1e9, fire)
        timer.daemon = True
        if wait_s > 0:
            timer.start()
        return timer

    def _side(self, name: str, target, *args) -> threading.Thread:
        worker = threading.Thread(target=target, args=args, daemon=True,
                                  name="awdiscord-voice-" + name)
        self.side_threads = [t for t in self.side_threads if t.is_alive()]
        self.side_threads.append(worker)
        worker.start()
        return worker

    def _side_thinker(self, user_id: str, user_name: str, clip_chars: int = 1500,
                      spoken: bool = False):
        thinker = getattr(self.loop, "thinker", None)
        side = getattr(thinker, "side_copy", None)
        if callable(side):
            return side(user_id, user_name, spoken=spoken, clip_chars=clip_chars)
        return thinker

    # -- background lookups --------------------------------------------------
    def start_background(self, kind: str, query: str, user_id: str,
                         user_name: str) -> None:
        """Acknowledge in one sentence; look it up off the voice loop; post the answer."""
        where = "the knowledge base" if kind == "kb" else "that up"
        self.say(("Checking " + where if kind == "kb" else "Looking " + where)
                 + ". I'll post it in the chat.")
        self.voice.log(event="voice_background_start", guild=self.guild_id,
                       user=user_name, kind=kind, query=query[:120])
        self._side("lookup", self._run_background, kind, query, str(user_id), user_name)

    def _run_background(self, kind: str, query: str, user_id: str,
                        user_name: str) -> None:
        if kind == "kb":
            prompt = ("Search the company knowledge base with the company_brain_search "
                      "tool for: " + query + "\n\nAnswer from what it returns in a short "
                      "paragraph or a few bullets and name the sources. If it finds "
                      "nothing, say so plainly; never invent an answer.")
        else:
            prompt = ("Search the web with the web_search tool for: " + query + "\n\n"
                      "Answer in a short paragraph or a few bullets, with the links "
                      "you used. If the search finds nothing useful, say so plainly.")
        started = time.monotonic()
        thinker = self._side_thinker(user_id, user_name)
        ok = True
        try:
            answer = (thinker.think(prompt) or "").strip() or "I found nothing to say."
        except Exception as exc:  # noqa: BLE001 - the chat still hears what failed
            ok = False
            answer = "I couldn't finish that lookup: " + type(exc).__name__ + ": " \
                + str(exc)[:200]
        label = "Knowledge base" if kind == "kb" else "Web"
        content = "**" + label + " lookup for " + user_name + ":** " + query + "\n\n" + answer
        posted = self.voice.post_text(self.channel_id, content)
        self.voice.log(event="voice_background_done", guild=self.guild_id,
                       user=user_name, kind=kind, ok=ok, posted=posted,
                       ms=int((time.monotonic() - started) * 1000))
        if posted and not self._stop.is_set():
            self.say("I posted it in the chat.")

    # -- spoken instructions: file it, hand it off ---------------------------
    def start_action(self, text: str, user_id: str, user_name: str) -> None:
        """Acknowledge in one sentence; file the instruction off the voice loop."""
        self.say("On it. I'll post it in the chat.")
        self.voice.log(event="voice_action_start", guild=self.guild_id,
                       user=user_name, heard=text[:120])
        self._side("action", self._run_action, text, str(user_id), user_name)

    def _run_action(self, text: str, user_id: str, user_name: str) -> None:
        notes = self.notes
        recent = ""
        if notes is not None:
            with self._notes_lock:
                recent = "\n".join(n + ": " + t for _, n, t in (notes.lines or [])[-12:])
        focus = ("This is ONE instruction " + user_name + " just gave you by voice: \""
                 + text + "\". Return it under actions (normally exactly one item) and "
                 "leave decisions and questions empty. The transcript is context only.\n")
        thinker = self._side_thinker(user_id, user_name, clip_chars=6000)
        reply = ""
        try:
            if thinker is not None:
                reply = thinker.think(callnotes.CALL_PROMPT.format(
                    focus=focus, transcript=recent or (user_name + ": " + text))) or ""
        except Exception as exc:  # noqa: BLE001 - the instruction is still filed as said
            self.voice.log(event="voice_action_plan_error", guild=self.guild_id,
                           error=type(exc).__name__, detail=str(exc)[:160])
        plan = callnotes.parse_call_plan(reply)
        if not plan["actions"]:
            # The model returned nothing usable: file the words as they were said.
            risk = callnotes.risk_of(text)
            plan["actions"] = [{"title": text[:90], "detail": text[:250], "owner": "",
                                "kind": "task", "needs_decision": bool(risk),
                                "risk": risk, "why": ""}]
        people = dict(getattr(notes, "people", None) or {})
        people[user_name.lower()] = str(user_id)
        rows = callnotes.file_actions(self.guild_id, self.channel_id, plan, {
            "source": "spoken", "people": people, "actor": str(user_id),
            "actor_name": user_name, "said": text})
        posted = self.voice.post_action_list(self.channel_id, rows,
                                             head="**Filed for " + user_name + "**")
        self.voice.log(event="voice_action_done", guild=self.guild_id, user=user_name,
                       items=len(rows), posted=posted,
                       decisions=sum(1 for r in rows if r.get("status") == "decision"),
                       failed=sum(1 for r in rows if r.get("status") == "failed"))
        done = [str(r.get("title") or "") for r in rows if r.get("status") != "failed"]
        if done:
            # In the record, so the end-of-call write-up does not file it again.
            self._note("Aither", "Filed: " + "; ".join(done), time.monotonic())
        if posted and not self._stop.is_set():
            self.say("Posted in the chat.")

    # -- notes ---------------------------------------------------------------
    def _journal(self) -> Optional["callnotes.Journal"]:
        root = str(getattr(self.voice.config, "state_dir", "") or "")
        if not root:
            return None
        return callnotes.Journal(root, self.guild_id, self.channel_id)

    def start_notes(self, user_id: str, user_name: str, auto: bool = False) -> None:
        """Open a notes session and tell the chat. Nothing is recorded untold.

        ``auto`` = the server opted in to calls that run themselves, so the session
        opens when the first person is in the room. A journal a previous process
        left for this channel is picked up when it is recent (a restart mid-call);
        an old one is finished and posted first.
        """
        journal = self._journal()
        resumed = False
        header: dict = {}
        lines: list = []
        paused = False
        if self.notes is None and journal is not None and journal.exists():
            header, lines, paused = callnotes.read_journal(journal.path)
            fresh = time.time() - float(header.get("last_at") or 0.0) <= RESUME_WINDOW_S
            if header and fresh:
                resumed = True
            else:
                self.voice.recover_journal(journal.path)
                header, lines, paused = {}, [], False
        with self._notes_lock:
            if self.notes is not None:
                already = True
            else:
                already = False
                if resumed:
                    self.notes = _Notes(
                        started_by=str(header.get("by") or user_name),
                        started_by_id=str(header.get("by_id") or user_id),
                        started_at=float(header.get("at") or 0.0), lines=list(lines),
                        auto=bool(header.get("auto")) or auto, paused=paused,
                        journal=journal, people=dict(header.get("people") or {}))
                else:
                    self.notes = _Notes(started_by=user_name, started_by_id=str(user_id),
                                        auto=auto, journal=journal)
                    if journal is not None:
                        journal.start(self.notes.started_at, user_name, str(user_id),
                                      auto=auto)
        if already:
            if not auto:
                self.say("I'm already taking notes.")
            return
        self.voice.log(event="voice_notes_start", guild=self.guild_id,
                       channel=self.channel_id, user=user_name, auto=auto,
                       resumed=resumed, lines=len(lines) if resumed else 0,
                       journal=journal is not None)
        if resumed:
            told = self.voice.post_text(self.channel_id, callnotes.RESUME_NOTICE)
        elif auto:
            told = self.voice.post_text(self.channel_id, callnotes.JOIN_NOTICE)
        else:
            told = self.voice.post_text(
                self.channel_id,
                "**Aither is taking notes** in this call (started by " + user_name + "). "
                "Everything said is transcribed until someone says \"Aither, stop\"; "
                "\"Aither, off the record\" pauses. The notes are posted here when they "
                "end.")
        if not told:
            # The room could not be told in writing, so it is told out loud: a notes
            # session nobody was told about must not exist.
            self.say("I'm taking notes on this call. Say Aither, off the record to pause.")
        elif not auto and not resumed:
            self.say("Taking notes.")

    def _note(self, user_name: str, text: str, heard_at: float,
              user_id: str = "") -> None:
        notes = self.notes or self._closing
        if notes is None or notes.paused:
            return
        wall = time.time() - max(0.0, time.monotonic() - heard_at)
        with self._notes_lock:
            notes.lines.append((wall, user_name, text))
            if user_id and user_name:
                notes.people[user_name.lower()] = str(user_id)
        if notes.journal is not None and not notes.journal.line(
                wall, user_name, text, str(user_id or "")):
            self.voice.log(event="voice_journal_error", guild=self.guild_id,
                           channel=self.channel_id)

    def pause_notes(self, user_name: str, pause: bool) -> None:
        """"Off the record" stops recording until "back on the record"; both are said."""
        notes = self.notes
        if notes is None:
            self.say("I'm not taking notes right now.")
            return
        with self._notes_lock:
            changed = notes.paused != pause
            notes.paused = pause
        if changed and notes.journal is not None:
            notes.journal.mark("pause" if pause else "resume", user_name)
        self.voice.log(event="voice_notes_pause" if pause else "voice_notes_resume",
                       guild=self.guild_id, channel=self.channel_id, user=user_name)
        if pause:
            self.voice.post_text(self.channel_id, "**Off the record** (" + user_name
                                 + "). Nothing is being written down until someone "
                                 "says \"Aither, back on the record\".")
            self.say("Off the record.")
        else:
            self.voice.post_text(self.channel_id, "**Back on the record** (" + user_name
                                 + "). Notes are being taken again.")
            self.say("Back on the record.")

    def sync_call(self, humans: int) -> None:
        """A call that runs itself: notes open with the first person, close with the last.

        Called on every voice-state change in an opted-in server, off the event loop.
        """
        if humans > 0:
            if self.notes is None and not self._auto_stopped:
                self.start_notes("", "Aither", auto=True)
            return
        self._auto_stopped = False
        notes = self.notes
        if notes is not None and notes.auto:
            self.stop_notes("(everyone left)", spoken=False)

    def stop_notes(self, user_name: str = "", spoken: bool = True) -> Optional[threading.Thread]:
        with self._notes_lock:
            notes, self.notes = self.notes, None
        if notes is None:
            return None
        notes.stopped_by = user_name
        self._closing = notes
        self.voice.log(event="voice_notes_stop", guild=self.guild_id,
                       channel=self.channel_id, user=user_name, lines=len(notes.lines))
        if spoken:
            self.say("Stopped taking notes. I'll post them in the chat.")
        return self._side("notes", self._finish_notes, notes)

    def _finish_notes(self, notes: "_Notes") -> None:
        # The last thing said may still be in speech-to-text when the room empties:
        # give the worker a moment to land it before the notes are written up.
        deadline = time.monotonic() + LAST_WORDS_S
        while time.monotonic() < deadline and (
                self._busy or (not self._stop.is_set() and not self.queue.empty())):
            time.sleep(0.05)
        if self._closing is notes:
            self._closing = None
        # A call that ran itself has no starter: the summary runs as the first
        # person who spoke, so it gets that person's tools and limits.
        uid = notes.started_by_id or next(iter((notes.people or {}).values()), "")
        thinker = self._side_thinker(uid, notes.started_by, clip_chars=24000)
        self.voice.finish_call(self.guild_id, self.channel_id, notes, thinker)

    def detach_notes(self) -> Optional["_Notes"]:
        """Hand the open notes to the session that replaces this one (a reconnect)."""
        with self._notes_lock:
            notes, self.notes = self.notes, None
        return notes

    def stop(self) -> None:
        # Leaving mid-notes still posts them: the room asked for notes.
        lock = getattr(self, "_notes_lock", None)
        if lock is not None:
            with lock:
                notes, self.notes = self.notes, None
            if notes is not None:
                # Nothing is spoken here (this runs on the event loop via leave()); the
                # post happens on a side thread.
                notes.stopped_by = notes.stopped_by or "(Aither left the call)"
                self._closing = notes
                self._side("notes", self._finish_notes, notes)
        self._stop.set()
        deck = getattr(self, "dj", None)
        if deck is not None:
            deck.close()
        self.player.close()


#: A journal whose newest line is older than this is a finished call, not one to resume.
RESUME_WINDOW_S = 1800.0
#: How long the write-up waits for an utterance still being transcribed.
LAST_WORDS_S = 10.0
#: How long startup waits for live sessions to claim their journals before the rest
#: are treated as calls that ended during the restart.
RECOVER_DELAY_S = 20.0


@dataclass
class _Notes:
    """One notes session. Lines are journaled to disk as they are heard."""
    started_by: str = ""
    started_by_id: str = ""
    stopped_by: str = ""
    started_at: float = 0.0
    lines: Optional[list] = None
    #: Opened by a call that runs itself (closes when the room empties).
    auto: bool = False
    #: "Off the record": nothing is written until someone resumes.
    paused: bool = False
    journal: Optional["callnotes.Journal"] = None
    #: Spoken name (lower case) -> Discord id, for owners of action items.
    people: Optional[dict] = None

    def __post_init__(self) -> None:
        self.started_at = self.started_at or time.time()
        if self.lines is None:
            self.lines = []
        if self.people is None:
            self.people = {}

    def transcript(self) -> str:
        out = ["Call notes, started " + time.strftime(
            "%Y-%m-%d %H:%M UTC", time.gmtime(self.started_at)) + " by " + self.started_by]
        for wall, name, text in self.lines or []:
            out.append("[" + time.strftime("%H:%M:%S", time.gmtime(wall)) + "] "
                       + name + ": " + text)
        if self.stopped_by:
            out.append("(stopped by " + self.stopped_by + ")")
        return "\n".join(out) + "\n"


class DiscordVoice:
    """The bot's voice side.  ``attach`` once; the event hooks are registered there."""

    def __init__(self, bot, config: VoiceConfig) -> None:
        self.bot = bot
        self.config = config
        self.client = None
        self._sessions: Dict[str, _Session] = {}
        self._connecting: Dict[str, asyncio.Future] = {}
        self._seg_buffers: Dict[str, object] = {}   # handled inside the sink
        self._started_at = time.time()
        #: Hands each clip and gesture to whatever draws the body (None = no avatar).
        self.avatar = AvatarFeed.from_env(log=self.log)
        #: guild id -> channel id the bot was PINNED to (a hangout started from outside).
        #: A pinned call never moves: the auto-join rules would otherwise pull the bot
        #: back to its standing channel the moment the room has no humans in it.
        self._pinned: Dict[str, str] = {}
        #: guild id -> monotonic time of the last watchdog rejoin (the backoff).
        self._rejoined_at: Dict[str, float] = {}
        #: guild ids with a pinned-join retry already waiting (one per guild).
        self._retrying: set = set()

    # -- construction --------------------------------------------------------
    @classmethod
    def from_env(cls, bot, prefix: str = "AWDISCORD_") -> Optional["DiscordVoice"]:
        config = VoiceConfig.from_env(prefix)
        if not config.enabled:
            return None
        if not config.stt_url or not config.tts_url:
            raise RuntimeError(
                "AWDISCORD_VOICE=1 needs AWDISCORD_VOICE_STT_URL and "
                "AWDISCORD_VOICE_TTS_URL (the AitherVoice doors)")
        return cls(bot, config)

    def build_loop(self, persona: str = "", guild_id: str = "",
                   channel_id: str = "") -> VoiceLoop:
        headers = {}
        if self.config.internal_key:
            headers["X-Internal-Key"] = self.config.internal_key
        transcriber = HttpTranscriber(self.config.stt_url, headers=headers,
                                      ca_bundle=self.config.ca_bundle or None)
        speaker = HttpSpeaker(self.config.tts_url, voice=self.config.voice,
                              format=self.config.format, headers=headers,
                              ca_bundle=self.config.ca_bundle or None,
                              stream=self.config.tts_stream)
        # Same turn a text message gets: the dispatcher builds the tools/context and
        # the SPEAKER's id decides owner-only (the worker binds it per utterance).
        thinker = BotThinker(self.bot.agent, persona or self.config.persona,
                             dispatcher=getattr(self.bot, "dispatcher", None),
                             guild_id=guild_id, channel_id=channel_id,
                             stream=self.config.stream,
                             sentence_chars=self.config.sentence_chars,
                             first_clause_chars=self.config.first_clause_chars)
        return VoiceLoop(transcriber, thinker, speaker,
                         config=self.config.loop_config(),
                         history_turns=self.config.history_turns,
                         on_error=lambda where, exc: self.log(
                             event="voice_error", where=where,
                             error=type(exc).__name__, detail=str(exc)[:200]))

    def attach(self, client) -> None:
        """Remember the connected client; commands can now be scheduled on its loop."""
        self.client = client

    def log(self, **fields) -> None:
        try:
            self.bot._log_voice(**fields)     # the gateway's JSON logger
        except Exception:
            print(json.dumps({"voice": True, **fields}, sort_keys=True), flush=True)

    # -- commands ------------------------------------------------------------
    def command_defs(self) -> List[dict]:
        return [
            {"name": "join", "description": "Bring Aither into your voice channel",
             "type": 1, "contexts": [0], "integration_types": [0],
             "options": [{"type": 7, "name": "channel", "required": False,
                          "description": "A voice channel (default: yours)"}]},
            {"name": "leave", "description": "Make Aither leave voice",
             "type": 1, "contexts": [0], "integration_types": [0]},
            {"name": "calls", "type": 1, "contexts": [0], "integration_types": [0],
             "description": "What Aither does in this server's voice calls",
             "options": [{"type": 3, "name": "mode", "required": False,
                          "description": "status (default), or on / off (bot owner only)",
                          "choices": [{"name": "status", "value": "status"},
                                      {"name": "on", "value": "on"},
                                      {"name": "off", "value": "off"}]}]},
            dj.dj_command_def(),
        ]

    def calls_command(self, guild_id: str, user_id: str, mode: str = "status") -> str:
        """``/calls``: say what the bot does in this server's calls, or switch it.

        Anyone may read it -- what is listened to is never hidden. Only the bot's
        owner may switch it: a server's own admins cannot turn recording on.
        """
        mode = (mode or "status").strip().lower()
        store = self._settings_store()
        said = ""
        if mode in ("on", "off"):
            owners = {str(o) for o in (getattr(self.bot, "owners", None) or [])}
            if str(user_id) not in owners:
                return ("Only the bot's owner can change this. `/calls` shows what is "
                        "on.")
            if store is None:
                return "This bot has no per-server store, so the setting cannot be saved."
            callnotes.set_voice_calls(store, guild_id, mode == "on")
            self.log(event="voice_calls_setting", guild=guild_id, on=mode == "on",
                     by=str(user_id))
            said = "Saved. "
        auto = self.auto(guild_id)
        session = self._sessions.get(str(guild_id))
        notes = getattr(session, "notes", None)
        lines = [said + "**Voice calls in this server**"]
        if auto:
            lines.append("- Joins on her own when a person joins a voice channel, and "
                         "leaves when the last person does: **on**")
            lines.append("- Notes: taken for every call, announced in the channel's "
                         "chat, posted there with the action items when it ends")
        else:
            lines.append("- Joins on her own: **off** (`/join` brings her in)")
            lines.append("- Notes: only after someone says \"Aither, take notes\"")
        lines.append("- Answers: a sentence that starts with \"Aither\"")
        if session is None:
            lines.append("- Right now: not in a voice channel")
        elif notes is None:
            lines.append("- Right now: in <#" + str(session.channel_id)
                         + ">, not taking notes")
        else:
            lines.append("- Right now: in <#" + str(session.channel_id) + ">, "
                         + ("**off the record** (paused)" if notes.paused
                            else "taking notes (" + str(len(notes.lines)) + " lines)"))
        lines.append("Say \"Aither, off the record\" to pause, \"Aither, back on the "
                     "record\" to resume, \"Aither, stop\" to end the notes.")
        return "\n".join(lines)

    def intercept(self, interaction: dict) -> bool:
        """Handle /join, /leave, /calls, /dj and DJ card buttons/modals (blocking)."""
        itype = int(interaction.get("type") or 2)
        data = interaction.get("data") or {}
        cid = str(data.get("custom_id") or "")
        if itype == 3 and cid.startswith(dj.DJ_CUSTOM_PREFIX):
            self._handle_dj_button(interaction, cid)
            return True
        if itype == 5 and cid == dj.DJ_MODAL_REQUEST:
            self._handle_dj_modal(interaction)
            return True
        name = str(data.get("name") or "")
        if name not in ("join", "leave", "calls", "dj"):
            return False
        guild_id = str(interaction.get("guild_id") or "")
        user_obj = (interaction.get("member") or {}).get("user") or {}
        user = str(user_obj.get("id") or "")
        user_name = str(user_obj.get("global_name") or user_obj.get("username") or user)
        if not guild_id:
            self._answer(interaction, "Voice commands only work inside a server.")
            return True
        if name == "calls":
            mode = "status"
            for opt in data.get("options") or []:
                if opt.get("name") == "mode" and opt.get("value"):
                    mode = str(opt["value"])
            self._answer(interaction, self.calls_command(guild_id, str(user), mode),
                         private=True)
            return True
        if self.client is None:
            self._answer(interaction, "The bot is still starting; try again in a moment.")
            return True
        if name == "dj":
            self._handle_dj_slash(interaction, guild_id, user, user_name, data)
            return True
        if name == "leave":
            self.pin(guild_id)                    # a deliberate leave releases any pin
            self._schedule(self.leave(guild_id))
            self._answer(interaction, "Leaving voice.")
            return True
        channel_id = ""
        for opt in data.get("options") or []:
            if opt.get("name") == "channel" and opt.get("value"):
                channel_id = str(opt["value"])
        self._schedule(self.join_from_interaction(guild_id, str(user), channel_id))
        self._answer(interaction, "Joining voice — talk whenever you are ready.")
        return True

    def _answer_payload(self, interaction: dict, payload: dict) -> None:
        try:
            self.bot.rest.interaction_callback(
                interaction["id"], interaction["token"], payload)
        except Exception as exc:
            self.log(event="voice_answer_error", error=type(exc).__name__,
                     detail=str(exc)[:200])

    def _post_or_edit_dj_card(self, channel_id: str, message_id: str,
                              payload: dict) -> str:
        """Edit the existing Now Playing card in-place, or post a new one."""
        rest = getattr(self.bot, "rest", None)
        if rest is None or not channel_id:
            return ""
        if message_id:
            try:
                rest.request("PATCH", f"/channels/{channel_id}/messages/{message_id}",
                             payload)
                return str(message_id)
            except Exception:  # noqa: BLE001 - deleted/expired message -> post fresh
                pass
        try:
            sent = rest.create_message(str(channel_id), payload)
            return str((sent or {}).get("id") or "")
        except Exception as exc:  # noqa: BLE001
            self.log(event="dj_card_post_error", channel=channel_id,
                     error=type(exc).__name__, detail=str(exc)[:160])
            return ""

    def _set_dj_presence(self, channel_id: str, status_text: str) -> None:
        """Show live DJ status both under the Voice Channel and on Aither's bot profile."""
        rest = getattr(self.bot, "rest", None)
        if rest is not None and channel_id and _SNOWFLAKE.fullmatch(str(channel_id)):
            try:
                rest.request("PUT", f"/channels/{channel_id}/voice-status",
                             {"status": (status_text or "")[:500]})
            except Exception as exc:  # noqa: BLE001 - guild may lack SET_VOICE_CHANNEL_STATUS
                self.log(event="dj_voice_status_skip", channel=channel_id,
                         error=str(exc)[:120])

        # Compute aggregate bot presence across active DJ decks
        active_line = ""
        for s in list(self._sessions.values()):
            d = getattr(s, "dj", None)
            if d is not None:
                line = d.status_line()
                if line:
                    active_line = line
                    break
        if self.client is not None and getattr(self.client, "loop", None) is not None:
            self._schedule(self._apply_bot_presence(active_line))

    async def _apply_bot_presence(self, text: str) -> None:
        try:
            import discord
            if text:
                # Strip leading "🎧 DJing: " for Discord's built-in "Listening to ..." prefix
                clean = re.sub(r"^🎧\s*DJing:\s*", "", text).strip()
                act = discord.Activity(
                    type=discord.ActivityType.listening,
                    name=clean[:128],
                )
            else:
                act = None
            await self.client.change_presence(activity=act)
        except Exception as exc:  # noqa: BLE001
            self.log(event="dj_presence_error", error=str(exc)[:120])

    def _ensure_session_sync(self, guild_id: str, user_id: str) -> Optional["_Session"]:
        """Return the active voice session, auto-joining the user's channel if needed."""
        session = self._sessions.get(str(guild_id))
        if session is not None:
            return session
        if self.client is None:
            return None
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self.join_from_interaction(guild_id, user_id), self.client.loop)
            fut.result(timeout=20)
        except Exception as exc:  # noqa: BLE001
            self.log(event="dj_autojoin_error", guild=guild_id,
                     error=type(exc).__name__, detail=str(exc)[:160])
            return None
        return self._sessions.get(str(guild_id))

    def _handle_dj_slash(self, interaction: dict, guild_id: str, user_id: str,
                         user_name: str, data: dict) -> None:
        opts = data.get("options") or []
        sub = opts[0] if opts and isinstance(opts[0], dict) else {}
        sub_name = str(sub.get("name") or "queue")
        sub_opts = {str(o.get("name") or ""): o.get("value")
                    for o in (sub.get("options") or []) if isinstance(o, dict)}
        chan_id = str(interaction.get("channel_id") or "")

        if sub_name == "play":
            song = str(sub_opts.get("song") or "").strip()
            play_now = bool(sub_opts.get("now", False))
            if not song:
                self._answer(interaction, "Give me a song name, artist, or URL.", private=True)
                return
            self._answer(interaction, f"🎧 Looking up **{song}**...")

            def _do_play() -> None:
                session = self._ensure_session_sync(guild_id, user_id)
                if session is None:
                    self.post_text(chan_id, "Join a voice channel first so I know where to spin!")
                    return
                deck = session.ensure_dj()
                if chan_id:
                    deck.card_channel_id = chan_id
                try:
                    deck.request(song, user_name=user_name, user_id=user_id,
                                 play_now=play_now, announce=True)
                except Exception as exc:  # noqa: BLE001
                    self.post_text(chan_id or session.channel_id,
                                   f"Couldn't play **{song}**: {str(exc)[:180]}")

            self._offload(_do_play)
            return

        if sub_name == "sync":
            mode = str(sub_opts.get("mode") or "toggle").lower()
            session = self._sessions.get(guild_id)
            if mode in ("on", "toggle") and session is None:
                self._answer(interaction, "🔄 Joining voice and syncing to what you're listening to...")

                def _do_sync_join() -> None:
                    s = self._ensure_session_sync(guild_id, user_id)
                    if s is None:
                        self.post_text(chan_id, "Join a voice channel first, then `/dj sync on`.")
                        return
                    deck = s.ensure_dj()
                    if chan_id:
                        deck.card_channel_id = chan_id
                    deck.enable_sync(user_id=user_id, user_name=user_name, source="auto")
                    self._sync_member_now(guild_id, user_id, user_name)

                self._offload(_do_sync_join)
                return

            if session is None:
                self._answer(interaction, "I'm not in voice right now. Use `/join` or `/dj sync on`.",
                             private=True)
                return
            deck = session.ensure_dj()
            if chan_id:
                deck.card_channel_id = chan_id
            if mode == "status":
                self._answer_payload(interaction, {"type": 4, "data": deck.render_card()})
                return
            turn_on = (not deck.sync.enabled) if mode == "toggle" else (mode == "on")
            if turn_on:
                deck.enable_sync(user_id=user_id, user_name=user_name, source="auto")
                self._offload(self._sync_member_now, guild_id, user_id, user_name)
                self._answer(
                    interaction,
                    f"🔄 **Live sync ON** for **{user_name}** — automatically following "
                    f"your PC music (YouTube Music / Spotify / browser). Hop into <#{session.channel_id}> to listen!",
                )
            else:
                deck.disable_sync()
                self._answer(interaction, "🔄 **Live sync OFF.**")
            return

        session = self._sessions.get(guild_id)
        if session is None:
            self._answer(interaction, "I'm not in a voice channel yet — use `/dj play <song>` or `/join`.",
                         private=True)
            return
        deck = session.ensure_dj()
        if chan_id:
            deck.card_channel_id = chan_id

        if sub_name == "queue":
            self._answer_payload(interaction, {"type": 4, "data": deck.render_card()})
            return
        if sub_name == "skip":
            nxt = deck.skip()
            msg = f"⏭️ Skipped to **{nxt.display_title()}**." if nxt else "⏭️ Skipped. Queue is now empty."
            self._answer(interaction, msg)
            return
        if sub_name == "pause":
            paused = deck.toggle_pause()
            self._answer(interaction, "⏸️ Paused." if paused else "▶️ Resumed.")
            return
        if sub_name == "stop":
            deck.stop()
            self._answer(interaction, "⏹️ Stopped the music and cleared the queue.")
            return
        if sub_name == "volume":
            pct = deck.set_volume(int(sub_opts.get("level") or 45))
            self._answer(interaction, f"🔊 Volume set to **{pct}%**.")
            return
        if sub_name == "mode":
            on = str(sub_opts.get("state") or "on").lower() == "on"
            deck.set_dj_mode(on)
            self._answer(interaction, "🎙️ **DJ Host mode ON** — I'll intro tracks and dance!"
                         if on else "🎙️ **DJ Host mode OFF** — quiet transitions.")
            return
        if sub_name == "clear":
            n = deck.clear_queue()
            self._answer(interaction, f"Cleared **{n}** queued track(s).")
            return
        self._answer_payload(interaction, {"type": 4, "data": deck.render_card()})

    def _handle_dj_button(self, interaction: dict, cid: str) -> None:
        action = cid[len(dj.DJ_CUSTOM_PREFIX):]
        if action == "request":
            self._answer_payload(interaction, dj.request_modal_payload())
            return
        guild_id = str(interaction.get("guild_id") or "")
        session = self._sessions.get(guild_id)
        if session is None:
            self._answer(interaction, "I'm not in voice right now. Use `/dj play` to start!",
                         private=True)
            return
        deck = session.ensure_dj()
        msg_id = str((interaction.get("message") or {}).get("id") or "")
        chan_id = str(interaction.get("channel_id") or "")
        if msg_id:
            deck.card_message_id = msg_id
        if chan_id:
            deck.card_channel_id = chan_id
        user_obj = (interaction.get("member") or {}).get("user") or {}
        user_id = str(user_obj.get("id") or "")
        user_name = str(user_obj.get("global_name") or user_obj.get("username") or user_id)

        if action == "toggle":
            deck.toggle_pause()
        elif action == "skip":
            deck.skip()
        elif action == "voldown":
            deck.adjust_volume(-15)
        elif action == "volup":
            deck.adjust_volume(15)
        elif action == "stop":
            deck.stop()
        elif action == "shuffle":
            deck.shuffle()
        elif action == "djmode":
            deck.set_dj_mode(not deck.dj_mode)
        elif action == "sync":
            if deck.sync.enabled:
                deck.disable_sync()
            else:
                deck.enable_sync(user_id=user_id, user_name=user_name, source="auto")
                self._offload(self._sync_member_now, guild_id, user_id, user_name)

        self._answer_payload(interaction, {"type": 7, "data": deck.render_card()})

    def _handle_dj_modal(self, interaction: dict) -> None:
        guild_id = str(interaction.get("guild_id") or "")
        chan_id = str(interaction.get("channel_id") or "")
        user_obj = (interaction.get("member") or {}).get("user") or {}
        user_id = str(user_obj.get("id") or "")
        user_name = str(user_obj.get("global_name") or user_obj.get("username") or user_id)
        query = ""
        for row in (interaction.get("data") or {}).get("components") or []:
            for comp in (row.get("components") or []):
                if comp.get("custom_id") == "query":
                    query = str(comp.get("value") or "").strip()
        if not query:
            self._answer(interaction, "No song entered.", private=True)
            return
        self._answer(interaction, f"🎧 Request received: **{query}**", private=True)

        def _do_req() -> None:
            session = self._ensure_session_sync(guild_id, user_id)
            if session is None:
                self.post_text(chan_id, "Join a voice channel first so I can play your request!")
                return
            deck = session.ensure_dj()
            if chan_id:
                deck.card_channel_id = chan_id
            try:
                deck.request(query, user_name=user_name, user_id=user_id,
                             play_now=False, announce=True)
            except Exception as exc:  # noqa: BLE001
                self.post_text(chan_id or session.channel_id,
                               f"Couldn't queue **{query}**: {str(exc)[:180]}")

        self._offload(_do_req)

    # -- DJ live sync & inbox controls ---------------------------------------
    def _sync_member_now(self, guild_id: str, user_id: str, user_name: str) -> bool:
        """Immediately check a member's Discord Spotify activity when sync turns on."""
        if self.client is None or not guild_id or not user_id:
            return False
        try:
            guild = self.client.get_guild(int(guild_id))
            member = guild.get_member(int(user_id)) if guild is not None else None
        except Exception:  # noqa: BLE001
            return False
        if member is None:
            return False
        spot = dj.extract_discord_spotify(member)
        if not spot:
            return False
        session = self._sessions.get(str(guild_id))
        if session is None or session.dj is None:
            return False
        try:
            session.dj.on_now_playing(
                spot["title"], spot["artist"], album=spot.get("album", ""),
                position_s=spot.get("position_s", 0.0),
                duration_s=spot.get("duration_s", 0.0),
                playing=True, user_id=str(user_id), user_name=user_name,
                source="discord",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(event="dj_sync_error", guild=guild_id, error=str(exc)[:180])
            return False

    async def on_presence_update(self, before, after) -> None:
        """Follow a synced member's live Discord Spotify activity."""
        guild = getattr(after, "guild", None)
        if guild is None or getattr(after, "bot", False):
            return
        guild_id = str(guild.id)
        session = self._sessions.get(guild_id)
        if session is None or session.dj is None or not session.dj.sync.enabled:
            return
        uid = str(getattr(after, "id", "") or "")
        if session.dj.sync.user_id and uid != session.dj.sync.user_id:
            return
        spot = dj.extract_discord_spotify(after)
        if spot is None:
            # Stopped listening to Spotify -> pause if we were synced to Discord
            if session.dj.sync.source == "discord" and session.dj.playing:
                session.dj.pause()
            return
        uname = str(getattr(after, "display_name", "") or getattr(after, "name", "") or uid)
        self._offload(
            self._apply_now_playing_safe, session.dj, spot["title"], spot["artist"],
            spot.get("album", ""), spot.get("position_s", 0.0),
            spot.get("duration_s", 0.0), True, uid, uname, "discord", False,
        )

    def _apply_now_playing_safe(self, deck: dj.DJDeck, title: str, artist: str,
                                album: str, position_s: float, duration_s: float,
                                playing: bool, user_id: str, user_name: str,
                                source: str, auto_enable: bool) -> None:
        try:
            deck.on_now_playing(
                title, artist, album=album, position_s=position_s,
                duration_s=duration_s, playing=playing, user_id=user_id,
                user_name=user_name, source=source, auto_enable=auto_enable,
            )
        except Exception as exc:  # noqa: BLE001
            self.log(event="dj_sync_error", guild=deck.guild_id,
                     title=title[:80], error=str(exc)[:180])

    def _pick_dj_session(self, guild_id: str = "") -> "_Session":
        if guild_id:
            return self._session_for(guild_id)
        # Prefer a session that already has sync enabled, else the first live session.
        for s in self._sessions.values():
            if s.dj is not None and s.dj.sync.enabled:
                return s
        if self._sessions:
            return next(iter(self._sessions.values()))
        raise RuntimeError("not in any voice channel")

    def dj_now_playing(self, body: dict) -> dict:
        """Inbox endpoint ``POST /voice/now-playing`` for desktop SMTC / external sync."""
        session = self._pick_dj_session(str(body.get("guild_id") or ""))
        deck = session.ensure_dj()
        title = str(body.get("title") or "").strip()
        artist = str(body.get("artist") or "").strip()
        album = str(body.get("album") or "").strip()
        position_s = float(body.get("position_s") or 0.0)
        duration_s = float(body.get("duration_s") or 0.0)
        playing = bool(body.get("playing", True))
        user_id = str(body.get("user_id") or "")
        user_name = str(body.get("user_name") or "host")
        source = str(body.get("source") or "desktop")
        auto_enable = bool(body.get("auto_enable", True))
        # Run synchronously when pausing/unchanged; offload lookup so bridge never times out.
        key = dj.track_key(title, artist)
        same_playing = (
            deck.sync.enabled and playing and key and key == deck.sync.last_key
            and deck.current is not None
        )
        if not playing or same_playing:
            return deck.on_now_playing(
                title, artist, album=album, position_s=position_s,
                duration_s=duration_s, playing=playing, user_id=user_id,
                user_name=user_name, source=source, auto_enable=auto_enable,
            )
        self._offload(
            self._apply_now_playing_safe, deck, title, artist, album,
            position_s, duration_s, playing, user_id, user_name, source, auto_enable,
        )
        return {"action": "syncing", "guild_id": session.guild_id,
                "title": title, "artist": artist}

    def dj_control(self, body: dict) -> dict:
        """Inbox endpoint ``POST /voice/dj`` for programmatic DJ control."""
        session = self._pick_dj_session(str(body.get("guild_id") or ""))
        deck = session.ensure_dj()
        action = str(body.get("action") or "status").strip().lower()
        if action in ("play", "queue"):
            query = str(body.get("song") or body.get("query") or "").strip()
            if not query:
                raise ValueError("song or query required")
            track, started = deck.request(
                query,
                user_name=str(body.get("user_name") or "host"),
                user_id=str(body.get("user_id") or ""),
                play_now=(action == "play" and bool(body.get("now", False))),
                start_at_s=float(body.get("start_at_s") or 0.0),
                announce=bool(body.get("announce", True)),
            )
            return {"started": started, "track": track.to_dict(paused=deck.paused)}
        if action == "skip":
            nxt = deck.skip()
            return {"next": nxt.to_dict() if nxt else None}
        if action == "pause":
            return {"paused": deck.pause()}
        if action == "resume":
            return {"resumed": deck.resume()}
        if action == "stop":
            deck.stop()
            return {"stopped": True}
        if action == "volume":
            return {"volume_pct": deck.set_volume(int(body.get("level", 45)))}
        if action == "sync":
            on = bool(body.get("enabled", True))
            if on:
                st = deck.enable_sync(
                    user_id=str(body.get("user_id") or ""),
                    user_name=str(body.get("user_name") or ""),
                    source=str(body.get("source") or "desktop"),
                )
            else:
                st = deck.disable_sync()
            return {"sync": st.to_dict()}
        if action == "mode":
            return {"dj_mode": deck.set_dj_mode(bool(body.get("enabled", True)))}
        if action == "clear":
            return {"cleared": deck.clear_queue()}
        if action == "status":
            return deck.status()
        raise ValueError("unknown dj action: " + action)

    def dj_status(self) -> dict:
        out = {}
        for guild_id, session in self._sessions.items():
            out[guild_id] = session.dj.status() if session.dj is not None else {
                "guild_id": guild_id, "channel_id": session.channel_id,
                "playing": False, "queue_len": 0, "sync": {"enabled": False},
            }
        return {"guilds": out}

    async def join_from_interaction(self, guild_id: str, user_id: str,
                                    channel_id: str = "") -> None:
        if not channel_id:
            guild = self.client.get_guild(int(guild_id))
            member = guild.get_member(int(user_id)) if guild and user_id else None
            channel = getattr(getattr(member, "voice", None), "channel", None)
            if channel is None:
                await self._announce(guild_id, "Join a voice channel first, then `/join`.")
                return
            channel_id = str(channel.id)
        await self.join_channel(guild_id, channel_id)

    def _answer(self, interaction: dict, content: str, private: bool = False) -> None:
        try:
            data = {"content": content[:1900], "allowed_mentions": {"parse": []}}
            if private:
                data["flags"] = 64                  # only the asker sees it
            self.bot.rest.interaction_callback(
                interaction["id"], interaction["token"], {"type": 4, "data": data})
        except Exception as exc:
            self.log(event="voice_answer_error", error=type(exc).__name__,
                     detail=str(exc)[:200])

    def _schedule(self, coro) -> None:
        if self.client is None:
            return
        asyncio.run_coroutine_threadsafe(coro, self.client.loop)

    def read_recent(self, channel_id: str, limit: int = 30) -> list:
        """The voice channel's last messages (blocking; call off the event loop).

        A council's members are separate processes, so the LINES they hear from each
        other are the ones already posted to the text chat that pairs with the voice
        channel. A read failure is logged and returns nothing -- a quieter council,
        never a dead one.
        """
        rest = getattr(self.bot, "rest", None)
        request = getattr(rest, "request", None)
        if not channel_id or not callable(request):
            return []
        if not _SNOWFLAKE.fullmatch(str(channel_id)):
            # The id comes from our own voice session (a Discord snowflake); anything
            # else never reaches a REST path, where it could add segments or a query.
            self.log(event="voice_read_refused", channel=str(channel_id)[:40],
                     reason="not a snowflake")
            return []
        try:
            rows = request("GET", "/channels/" + str(channel_id) + "/messages?limit="
                           + str(max(1, min(int(limit), 100))))
        except Exception as exc:  # noqa: BLE001 - a read failure never ends a call
            self.log(event="voice_read_error", channel=channel_id,
                     error=type(exc).__name__, detail=str(exc)[:160])
            return []
        return rows if isinstance(rows, list) else []

    def post_text(self, channel_id: str, content: str) -> bool:
        """Post to a voice channel's own text chat (blocking; call off the event loop).

        A Discord voice channel IS a text channel too, so the voice channel id takes
        messages directly. Longer than one message -> the rest goes as a file.
        """
        rest = getattr(self.bot, "rest", None)
        if rest is None or not channel_id:
            self.log(event="voice_post_skipped", channel=channel_id, reason="no rest")
            return False
        try:
            if len(content) <= 1900:
                rest.create_message(str(channel_id), {"content": content})
                return True
            return self.post_file(channel_id, "answer.txt", content.encode("utf-8"),
                                  content[:1880].rstrip() + " ... (full text attached)")
        except Exception as exc:  # noqa: BLE001 - a post failure is logged, never raised
            self.log(event="voice_post_error", channel=channel_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
            return False

    def post_file(self, channel_id: str, filename: str, data: bytes,
                  content: str = "") -> bool:
        rest = getattr(self.bot, "rest", None)
        if rest is None or not channel_id:
            self.log(event="voice_post_skipped", channel=channel_id, reason="no rest")
            return False
        try:
            rest.upload(str(channel_id), filename, data, "text/plain; charset=utf-8",
                        content=content[:2000])
            return True
        except Exception as exc:  # noqa: BLE001 - logged, never raised
            self.log(event="voice_post_error", channel=channel_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
            return False

    def post_action_list(self, channel_id: str, rows: list,
                         head: str = "**Action items from this call**") -> bool:
        """The numbered list (five at most), the rest in a thread under it.

        A voice channel's chat may refuse a thread; the rest then follows as a second
        message, so no item is ever dropped from view.
        """
        main, more = callnotes.action_list(rows, head=head)
        rest = getattr(self.bot, "rest", None)
        if not main or rest is None or not channel_id:
            return False
        quiet = {"parse": []}
        try:
            sent = rest.create_message(str(channel_id), {"content": main,
                                                         "allowed_mentions": quiet})
            if more:
                target = str(channel_id)
                try:
                    made = rest.request(
                        "POST", "/channels/" + str(channel_id) + "/messages/"
                        + str((sent or {}).get("id") or "") + "/threads",
                        {"name": "More action items", "auto_archive_duration": 1440})
                    target = str((made or {}).get("id") or channel_id)
                except Exception as exc:  # noqa: BLE001 - the channel takes it instead
                    self.log(event="voice_thread_refused", channel=channel_id,
                             error=type(exc).__name__)
                rest.create_message(target, {"content": more, "allowed_mentions": quiet})
            return True
        except Exception as exc:  # noqa: BLE001 - logged, never raised
            self.log(event="voice_post_error", channel=channel_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
            return False

    def finish_call(self, guild_id: str, channel_id: str, notes: "_Notes",
                    thinker) -> bool:
        """End one notes session: summary + transcript, the action items, the memory.

        Blocking (a side thread). Returns False when the notes could not be posted;
        the journal then stays on disk and the next start tries again, so a Discord
        outage at the end of a call does not lose it. Nothing is filed before the
        post lands, so a retry never files an item twice.
        """
        journal = notes.journal
        if not notes.lines:
            if not notes.auto:
                # Someone asked for these notes, so they hear there are none. A call
                # that ran itself and heard nothing (a person passing through an
                # empty room) ends quietly instead of posting a second line.
                self.post_text(channel_id, "**Notes ended** -- nothing was said while "
                                           "I was taking notes.")
            if journal is not None:
                journal.close()
            return True
        transcript = notes.transcript()
        reply, failed = "", ""
        try:
            if thinker is not None:
                reply = (thinker.think(callnotes.CALL_PROMPT.format(
                    focus="", transcript=transcript[-20000:])) or "").strip()
        except Exception as exc:  # noqa: BLE001 - the transcript still gets posted
            failed = ("(The summary failed: " + type(exc).__name__ + ": "
                      + str(exc)[:160] + ". The full transcript is attached.)")
        plan = callnotes.parse_call_plan(reply)
        if plan["parsed"]:
            summary = callnotes.render_summary(plan)
        else:
            summary = failed or reply or ("(The model returned no summary; the "
                                          "transcript is attached.)")
        head = ("**Call notes** (" + str(len(notes.lines)) + " lines, started by "
                + notes.started_by + ")\n\n")
        body = head + summary
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(notes.started_at))
        data = ("SUMMARY\n\n" + summary + "\n\nTRANSCRIPT\n\n" + transcript).encode("utf-8")
        if len(body) > 1900:
            body = body[:1880].rstrip() + " ... (full summary in the file)"
        posted = self.post_file(channel_id, "call-notes-" + stamp + ".txt", data, body)
        if not posted:
            self.log(event="voice_notes_posted", guild=guild_id, channel=channel_id,
                     lines=len(notes.lines), posted=False, kept_journal=journal is not None)
            return False
        people = dict(notes.people or {})
        rows = callnotes.file_actions(guild_id, channel_id, plan, {
            "source": "call", "people": people, "actor": notes.started_by_id,
            "actor_name": notes.started_by, "transcript": transcript})
        listed = self.post_action_list(channel_id, rows) if rows else False
        kept = callnotes.keep_summary(
            guild_id, channel_id, plan["title"], callnotes.brain_document(
                plan, guild_id, channel_id, notes.started_at,
                [n for _, n, _ in notes.lines], transcript, rows))
        if journal is not None:
            journal.close()
        self.log(event="voice_notes_posted", guild=guild_id, channel=channel_id,
                 lines=len(notes.lines), posted=True, parsed=plan["parsed"],
                 actions=len(rows), listed=listed, kept=kept,
                 decisions=sum(1 for r in rows if r.get("status") == "decision"),
                 failed=sum(1 for r in rows if r.get("status") == "failed"))
        return True

    # -- journals a previous process left open -------------------------------
    def recover_journal(self, path) -> bool:
        """Finish one journal nobody is writing: post it, file it, close it."""
        header, lines, _ = callnotes.read_journal(path)
        stem = str(getattr(path, "stem", "") or "")
        guild_id = str(header.get("guild") or stem.partition("-")[0])
        channel_id = str(header.get("channel") or stem.partition("-")[2])
        journal = callnotes.Journal(self.config.state_dir, guild_id, channel_id)
        notes = _Notes(started_by=str(header.get("by") or "Aither"),
                       started_by_id=str(header.get("by_id") or ""),
                       started_at=float(header.get("at") or 0.0), lines=list(lines),
                       auto=bool(header.get("auto")), journal=journal,
                       people=dict(header.get("people") or {}),
                       stopped_by="(the call ended while Aither was restarting)")
        thinker = None
        try:
            thinker = self.build_loop(guild_id=guild_id, channel_id=channel_id).thinker
            side = getattr(thinker, "side_copy", None)
            if callable(side):
                thinker = side(notes.started_by_id, notes.started_by, spoken=False,
                               clip_chars=24000)
        except Exception as exc:  # noqa: BLE001 - the transcript still gets posted
            self.log(event="voice_recover_error", guild=guild_id,
                     error=type(exc).__name__, detail=str(exc)[:160])
        done = self.finish_call(guild_id, channel_id, notes, thinker)
        self.log(event="voice_notes_recovered", guild=guild_id, channel=channel_id,
                 lines=len(lines), posted=done)
        return done

    def recover_all(self) -> int:
        """Finish every journal no live session owns. Returns how many it finished."""
        root = str(getattr(self.config, "state_dir", "") or "")
        if not root:
            return 0
        live = set()
        for session in list(self._sessions.values()):
            journal = getattr(getattr(session, "notes", None), "journal", None)
            if journal is not None:
                live.add(str(journal.path))
        count = 0
        for path in callnotes.unfinished(root):
            if str(path) in live:
                continue
            try:
                count += 1 if self.recover_journal(path) else 0
            except Exception as exc:  # noqa: BLE001 - one bad file never blocks the rest
                self.log(event="voice_recover_error", path=str(path),
                         error=type(exc).__name__, detail=str(exc)[:160])
        return count

    # -- calls that run themselves -------------------------------------------
    def _settings_store(self):
        getter = getattr(self.bot, "_settings_store", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001 - no store = the setting is off
                return None
        return getattr(getattr(self.bot, "host", None), "store", None)

    def auto(self, guild_id: str) -> bool:
        """This server opted in to calls that run themselves."""
        return callnotes.voice_calls_on(guild_id, self._settings_store(),
                                        getattr(self.config, "auto_guilds", ()))

    @staticmethod
    def _humans_by_channel(guild) -> Dict[str, int]:
        afk = str(getattr(getattr(guild, "afk_channel", None), "id", "") or "")
        out: Dict[str, int] = {}
        for channel in getattr(guild, "voice_channels", None) or []:
            cid = str(getattr(channel, "id", "") or "")
            if not cid or cid == afk:
                continue
            out[cid] = sum(1 for m in (getattr(channel, "members", None) or [])
                           if not getattr(m, "bot", False))
        return out

    def _offload(self, fn, *args) -> threading.Thread:
        worker = threading.Thread(target=fn, args=args, daemon=True,
                                  name="awdiscord-voice-call")
        worker.start()
        return worker

    async def _auto_step(self, guild, event_channel: str = "") -> Optional[tuple]:
        """Join, move or leave for an opted-in server, then open or close its notes."""
        guild_id = str(guild.id)
        if not self.auto(guild_id):
            return None
        if guild_id in self._pinned:
            return None                    # a hangout holds this call; nothing moves it
        humans = self._humans_by_channel(guild)
        vc = getattr(guild, "voice_client", None)
        here = str(getattr(getattr(vc, "channel", None), "id", "") or "")
        move = callnotes.next_move(auto=True, bot_channel=here, humans=humans,
                                   standing=self.config.join_channels,
                                   event_channel=event_channel)
        if move[0] == "leave":
            self.log(event="voice_auto_leave", guild=guild_id, channel=here)
            await self.leave(guild_id)
            return move
        if move[0] == "join":
            self.log(event="voice_auto_join", guild=guild_id, channel=move[1],
                     humans=humans.get(move[1], 0))
            if not await self.join_channel(guild_id, move[1]):
                return move
        session = self._sessions.get(guild_id)
        if session is not None:
            self._offload(session.sync_call, humans.get(str(session.channel_id), 0))
        return move

    async def _announce(self, guild_id: str, content: str) -> None:
        # A voice channel has no text surface; say it in the last text channel the
        # bot can post in, or just log it when there is none.
        self.log(event="voice_announce", guild=guild_id, text=content[:200])

    # -- join / leave --------------------------------------------------------
    async def join_channel(self, guild_id: str, channel_id: str) -> bool:
        """Join (or move to) a channel -- single-flight per guild.

        2026-11-23: one pinned POST /voice/join produced TWO ``voice_joined`` 3 ms
        apart (the explicit join and the bot's own voice-state event); the loser's
        connect cleanup then tore down the guild's only voice client and every clip
        failed "no voice client". A second join while one is in flight now awaits
        it; a join for a different channel waits its turn, then runs."""
        guild_id = str(guild_id)
        while True:
            pending = self._connecting.get(guild_id)
            if pending is None or pending.done():
                break
            self.log(event="voice_join_waits", guild=guild_id, channel=channel_id)
            try:
                result = await asyncio.shield(pending)
            except Exception:  # noqa: BLE001 - the first join logged its own failure
                result = False
            if getattr(pending, "_aw_channel", "") == str(channel_id):
                return bool(result)
        fut = asyncio.get_running_loop().create_future()
        fut._aw_channel = str(channel_id)   # type: ignore[attr-defined]
        self._connecting[guild_id] = fut
        ok = False
        try:
            ok = await self._join_channel_once(guild_id, str(channel_id))
            return ok
        finally:
            if self._connecting.get(guild_id) is fut:
                self._connecting.pop(guild_id, None)
            if not fut.done():
                fut.set_result(ok)

    def joining(self, guild_id: str) -> bool:
        pending = self._connecting.get(str(guild_id))
        return pending is not None and not pending.done()

    def _guild_vc(self, guild_id: str, fallback=None):
        """The guild's ACTUAL voice client (None when it has none). The session's own
        ``vc`` can outlive it: the stats said connected while plays found no client."""
        client = self.client
        if client is None:
            return fallback
        try:
            guild = client.get_guild(int(guild_id))
        except Exception:  # noqa: BLE001 - a stats read never raises
            return None
        return getattr(guild, "voice_client", None) if guild is not None else None

    async def _join_channel_once(self, guild_id: str, channel_id: str) -> bool:
        from discord.ext import voice_recv
        guild = self.client.get_guild(int(guild_id))
        if guild is None:
            self.log(event="voice_no_guild", guild=guild_id)
            return False
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            self.log(event="voice_no_channel", guild=guild_id, channel=channel_id)
            return False
        current = guild.voice_client
        if current is not None and getattr(current, "channel", None) is not None \
                and current.channel.id == channel.id and guild_id in self._sessions:
            return True
        try:
            if current is not None and getattr(current, "channel", None) is not None:
                await current.move_to(channel)
                vc = current
            else:
                vc = await channel.connect(cls=voice_recv.VoiceRecvClient,
                                           self_deaf=False, self_mute=False)
            # ``connect`` RETURNS before the voice websocket is ready; attaching a
            # sink to it answers ClientException("Not connected to voice") and the
            # channel stays silent (2026-11-01 17:56).
            wait = getattr(vc, "wait_until_connected", None)
            if wait is not None:
                try:
                    # discord.py 2.7 made this a BLOCKING sync call returning a bool
                    # (awaiting it raised TypeError, so the sink attached before the
                    # socket was ready). Older builds had a coroutine. Run the sync
                    # form on a worker thread so the gateway heartbeat keeps going.
                    if inspect.iscoroutinefunction(wait):
                        ready = await wait(timeout=30.0)
                    else:
                        # blocking-ok: wait_until_connected only waits on an Event and
                        # reads a bool; it schedules no loop work, so a thread is safe.
                        ready = await asyncio.to_thread(wait, 30.0)
                    if ready is False:
                        self.log(event="voice_connect_wait", guild=guild_id,
                                 error="Timeout", detail="voice socket not ready after 30s")
                except Exception as exc:
                    self.log(event="voice_connect_wait", guild=guild_id,
                             error=type(exc).__name__, detail=str(exc)[:200])
        except Exception as exc:
            self.log(event="voice_join_error", guild=guild_id,
                     channel=channel_id, error=type(exc).__name__,
                     detail=str(exc)[:200])
            # A pinned join that failed (2026-11-23 Lyra: socket not ready after 30 s,
            # then TimeoutError) used to leave the bot out of the room for good.
            self._retry_pinned(guild_id, "join_failed")
            return False
        self._start_session(guild_id, channel_id, vc)
        self.log(event="voice_joined", guild=guild_id, channel=channel_id,
                 user=str(getattr(self.client.user, "id", "")))
        return True

    def _start_session(self, guild_id: str, channel_id: str, vc) -> None:
        current = self._sessions.get(guild_id)
        listening = getattr(vc, "is_listening", None)
        if (current is not None and getattr(current, "vc", None) is vc
                and str(current.channel_id) == str(channel_id)
                and callable(listening) and listening()):
            # The same join twice (2026-11-07: two joins 53 ms apart at boot). Tearing
            # the reader down and starting a fresh one left voice_recv delivering
            # NOTHING -- 0 packets for an hour while connected -- so a duplicate join
            # keeps the pipeline that is already live.
            self.log(event="voice_join_dedup", guild=guild_id, channel=channel_id)
            return
        old = self._sessions.pop(guild_id, None)
        carried = None
        if old is not None:
            if str(old.channel_id) == str(channel_id):
                # A reconnect to the same room is the same call: its notes go on.
                carried = old.detach_notes()
            old.stop()
        loop = self.build_loop(guild_id=str(guild_id), channel_id=str(channel_id))
        session = _Session(self, guild_id, channel_id, loop)
        session.vc = vc
        if carried is not None:
            session.notes = carried
        self._sessions[guild_id] = session
        # A second join for the same guild (the auto-join and a voice-state event can
        # both fire, 2026-11-06) stopped the old session above while ITS sink was still
        # attached; listen() then raised "Already receiving audio", the new session got
        # no sink and no watcher, and the channel was deaf. Detach the old sink first.
        attached = False
        try:
            is_listening = getattr(vc, "is_listening", None)
            if callable(is_listening) and is_listening():
                vc.stop_listening()
            vc.listen(self._make_sink(session))
            attached = True
        except Exception as exc:
            self.log(event="voice_listen_error", guild=guild_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
        conn = getattr(vc, "_connection", None)
        dave = getattr(conn, "dave_session", None)
        if not attached:
            # The watcher retries the attach every tick, so a failed listen heals.
            self._watch_inbound(guild_id, session, attached=False)
            return
        threading.Thread(target=self._warm, args=(guild_id, session),
                         name="awdiscord-voice-warm", daemon=True).start()
        self.log(event="voice_listen_attached", guild=guild_id,
                 dave=bool(dave), dave_ready=bool(getattr(dave, "ready", False)),
                 dave_version=int(getattr(conn, "dave_protocol_version", 0) or 0),
                 voice=self.config.voice or "(service default)")
        self._watch_inbound(guild_id, session)

    def _warm(self, guild_id: str, session: "_Session") -> None:
        """Speak one short clip off-air so the first real reply is not a cold start.

        The first synthesis after idle took 1.9 s against ~0.3 s warm (2026-11-07);
        paying it at join time keeps it out of the first answer.
        """
        speaker = getattr(getattr(session, "loop", None), "speaker", None)
        speak = getattr(speaker, "speak", None)
        if not callable(speak):
            return
        started = time.monotonic()
        try:
            speak("Hi.")
        except Exception as exc:  # noqa: BLE001 - a failed warm-up is only a log line
            self.log(event="voice_warm_failed", guild=guild_id,
                     error=type(exc).__name__, detail=str(exc)[:160])
            return
        self.log(event="voice_warm", guild=guild_id,
                 tts_ms=int((time.monotonic() - started) * 1000))

    def _watch_inbound(self, guild_id: str, session: "_Session",
                       attached: bool = True) -> None:
        """Report the inbound pipeline counters, so a silent channel names its stage.
        packets -> dave_decrypted/dave_failed -> decoded -> utterance -> turn."""

        def _tick() -> None:
            nonlocal attached
            ticks = 0
            vc = getattr(session, "vc", None)       # noqa: SLF001
            if vc is not None:
                _udp_keepalive(vc, ticks)
            while not session._stop.is_set():       # noqa: SLF001 - same package
                session._stop.wait(_KEEPALIVE_S)    # noqa: SLF001
                if session._stop.is_set():
                    break
                ticks += 1
                vc = self._guild_vc(guild_id, getattr(session, "vc", None))
                if vc is not None and vc is not getattr(session, "vc", None):
                    session.vc = vc                 # discord.py replaced the client
                connected = bool(vc is not None and vc.is_connected())
                try:
                    self._check_rejoin(guild_id, session, connected)
                except Exception as exc:  # noqa: BLE001 - the watcher must keep running
                    self.log(event="voice_rejoin_error", guild=guild_id,
                             error=type(exc).__name__, detail=str(exc)[:200])
                if connected:
                    # Keep the NAT/conntrack mapping alive or inbound audio is dropped.
                    _udp_keepalive(vc, ticks)
                if ticks % 2:
                    continue                        # stats every 10 s, keepalive every 5 s
                if connected and not attached:
                    # A voice reconnect builds a NEW connection; the sink's reader
                    # is gone with the old one, so re-attach or the channel is silent.
                    try:
                        if callable(getattr(vc, "is_listening", None)) and vc.is_listening():
                            vc.stop_listening()
                        vc.listen(self._make_sink(session))
                        attached = True
                        self.log(event="voice_listen_reattached", guild=guild_id)
                    except Exception as exc:
                        self.log(event="voice_listen_error", guild=guild_id,
                                 error=type(exc).__name__, detail=str(exc)[:200])
                elif not connected:
                    attached = False
                dave_state = {}
                try:
                    conn = getattr(vc, "_connection", None)
                    ds = getattr(conn, "dave_session", None)
                    if ds is not None:
                        dave_state = {"dave_ready_now": bool(ds.ready),
                                      "dave_status_now": str(ds.status)[:40],
                                      "dave_epoch": int(getattr(ds, "epoch", 0) or 0),
                                      "dave_users": len(ds.get_user_ids() or []),
                                      "dave_user_ids": [str(u) for u in ds.get_user_ids() or []],
                                      "dave_can_pt": {str(u): bool(ds.can_passthrough(int(u)))
                                                      for u in ds.get_user_ids() or []}}
                except Exception as exc:  # noqa: BLE001 - stats must never raise
                    dave_state = {"dave_state_error": type(exc).__name__}
                self.log(event="voice_inbound_stats", guild=guild_id,
                         connected=connected, **_INBOUND_STATS, **_VOICE_UDP,
                         **dave_state)

        threading.Thread(target=_tick, name="awdiscord-voice-stats",
                         daemon=True).start()

    def _wanted_channel(self, guild_id: str, session: "_Session") -> str:
        """The channel this session must hold on its own: its pin, or a standing
        AWDISCORD_VOICE_JOIN channel it sits in. Empty = nobody asked it to stay."""
        pinned = self._pinned.get(str(guild_id), "")
        if pinned:
            return pinned
        channel = str(session.channel_id)
        return channel if channel in self.config.join_channels else ""

    def _check_rejoin(self, guild_id: str, session: "_Session", connected: bool,
                      now: Optional[float] = None) -> str:
        """Watchdog tick: rejoin a pinned/standing session that lost its voice socket.

        Down = ``vc.is_connected()`` false or a clip failed "Not connected to voice".
        Down longer than REJOIN_AFTER_S -> leave and rejoin the same channel, at most
        once per REJOIN_EVERY_S. A session that was told to leave is no longer in
        ``_sessions`` and is never rejoined. Returns the reason when it rejoins."""
        now = time.monotonic() if now is None else now
        if self._sessions.get(str(guild_id)) is not session:
            return ""
        down = "" if connected else "not_connected"
        if not down and session._play_down_at is not None:  # noqa: SLF001
            down = "play_not_connected"
        if not down:
            session._down_since = None                       # noqa: SLF001
            return ""
        if session._down_since is None:                      # noqa: SLF001
            session._down_since = min(now, session._play_down_at or now)  # noqa: SLF001
        channel = self._wanted_channel(guild_id, session)
        if not channel:
            return ""
        down_s = now - session._down_since                   # noqa: SLF001
        if down_s < REJOIN_AFTER_S:
            return ""
        last = self._rejoined_at.get(str(guild_id))
        if last is not None and now - last < REJOIN_EVERY_S:
            return ""
        self._rejoined_at[str(guild_id)] = now
        self.log(event="voice_rejoin", guild=str(guild_id), channel=channel,
                 reason=down, down_s=round(down_s, 1),
                 pinned=str(guild_id) in self._pinned)
        self._schedule(self._rejoin(str(guild_id), channel, session))
        return down

    async def _rejoin(self, guild_id: str, channel_id: str, session: "_Session") -> bool:
        """Leave and rejoin -- unless a deliberate leave or move got there first."""
        if (self._sessions.get(guild_id) is not session
                or self._wanted_channel(guild_id, session) != channel_id):
            self.log(event="voice_rejoin_skipped", guild=guild_id, channel=channel_id)
            return False
        await self.leave(guild_id)
        await _sleep(_jitter())                  # never in lockstep with the other bots
        if self._pinned.get(guild_id) != channel_id:
            self.log(event="voice_rejoin_skipped", guild=guild_id, channel=channel_id,
                     reason="released")
            return False
        ok = await self.join_channel(guild_id, channel_id)
        if not ok:
            self.log(event="voice_rejoin_failed", guild=guild_id, channel=channel_id)
        return ok

    def _make_sink(self, session: _Session):
        from discord.ext import voice_recv
        voice = self

        class Sink(voice_recv.AudioSink):
            def __init__(self) -> None:
                super().__init__()
                self._segments = {}
                self._decoders = {}
                self._names = {}
                self._last_audio = {}
                self._lock = threading.Lock()
                self._closed = threading.Event()
                # Discord stops SENDING the moment a speaker goes quiet, so the energy
                # end-pointer never sees the trailing silence it waits for and a short
                # question is held forever (2026-11-06: 28 frames decoded, no turn).
                # Two closers: voice_recv's speaking-stop event, and this idle timer as a
                # backstop for when that event never fires (an unmapped ssrc).
                threading.Thread(target=self._idle_closer, daemon=True,
                                 name="awdiscord-voice-idle").start()

            def _close(self, user_id) -> None:
                """Hand the speaker's in-progress utterance to the session, if any."""
                with self._lock:
                    seg = self._segments.get(user_id)
                    self._last_audio.pop(user_id, None)
                    name = self._names.get(user_id, str(user_id))
                    utterance = seg.flush() if seg is not None else None
                if utterance:
                    _INBOUND_STATS["flushed"] = _INBOUND_STATS.get("flushed", 0) + 1
                    session.submit(str(user_id), name, utterance)

            def _idle_closer(self) -> None:
                idle = max(0.2, voice.config.silence_ms / 1000.0)
                while not self._closed.wait(0.1):
                    now = time.monotonic()
                    with self._lock:
                        quiet = [u for u, t in self._last_audio.items() if now - t >= idle]
                    for user_id in quiet:
                        self._close(user_id)

            @voice_recv.AudioSink.listener()
            def on_voice_member_speaking_start(self, member) -> None:
                # Every member goes to the floor; floor_started keeps only OTHER
                # BOTS (humans and this bot are ignored there), so a bot speaking
                # holds the floor and council bots never talk over each other. Only
                # the floor is read from a bot: its audio is still dropped in write(),
                # so no bot ever answers another bot's speech.
                session.floor_started(member)

            @voice_recv.AudioSink.listener()
            def on_voice_member_speaking_stop(self, member) -> None:
                if member is not None and not getattr(member, "bot", False):
                    self._close(member.id)
                session.floor_stopped(member)

            def wants_opus(self) -> bool:
                # Opus, not PCM: discord.py negotiates DAVE end-to-end encryption
                # (davey installed) but voice_recv cannot decrypt it, so its own
                # decode got ciphertext and every inbound packet was dropped
                # (2026-11-01: 0 turns while the owner spoke). We DAVE-decrypt,
                # then decode Opus ourselves.
                return True

            def write(self, user, data) -> None:
                # Count BEFORE any filter: "packets 0" used to mean both "no audio"
                # and "audio from a speaker voice_recv never mapped" (2026-11-06).
                _INBOUND_STATS["raw"] += 1
                if user is None:
                    user = _resolve_speaker(getattr(self, "voice_client", None), data)
                    if user is None:
                        _INBOUND_STATS["no_user"] += 1
                        return
                if getattr(user, "bot", False):
                    return
                me = getattr(voice.client, "user", None)
                if me is not None and getattr(user, "id", None) == me.id:
                    return
                pcm = _inbound_pcm(getattr(self, "voice_client", None), user, data, self._decoders)
                if not pcm:
                    return
                from awvoice.loop import SpeechSegmenter
                mono = downmix_resample(pcm, 48000, 16000, 2)
                with self._lock:
                    seg = self._segments.get(user.id)
                    if seg is None:
                        seg = self._segments[user.id] = SpeechSegmenter(
                            voice.config.loop_config())
                    self._names[user.id] = str(user.name)
                    self._last_audio[user.id] = time.monotonic()
                    done = seg.feed(mono)
                # Speech over Aither's answer stops it (barge-in); the same audio
                # keeps feeding the segmenter, so what they said is the next turn.
                try:
                    session.heard(str(user.id), mono)
                except Exception as exc:  # noqa: BLE001 - the sink must never raise
                    _INBOUND_STATS["barge_in_error"] = type(exc).__name__
                for utterance in done:
                    session.submit(str(user.id), str(user.name), utterance)

            def cleanup(self) -> None:
                self._closed.set()
                with self._lock:
                    self._segments.clear()
                    self._decoders.clear()
                    self._last_audio.clear()

        return Sink()

    async def leave(self, guild_id: str) -> None:
        session = self._sessions.pop(guild_id, None)
        if session is not None:
            session.stop()
        guild = self.client.get_guild(int(guild_id))
        vc = getattr(guild, "voice_client", None)
        if vc is not None:
            try:
                if vc.is_playing():
                    vc.stop()
                await vc.disconnect(force=True)
            except Exception as exc:
                self.log(event="voice_leave_error", guild=guild_id,
                         error=type(exc).__name__, detail=str(exc)[:200])
        self.log(event="voice_left", guild=guild_id)
        # Still pinned = nobody asked it to go (a dropped socket, a rejoin): come back.
        # /voice/leave and /leave release the pin before they get here.
        self._retry_pinned(guild_id, "left_while_pinned")

    def _retry_pinned(self, guild_id: str, why: str) -> bool:
        """Schedule one retry of the pinned channel for this guild (deduplicated)."""
        guild_id = str(guild_id)
        if (not self._pinned.get(guild_id) or guild_id in self._retrying
                or self.client is None):
            return False
        self._retrying.add(guild_id)
        self._schedule(self._retry_pinned_join(guild_id, self._pinned[guild_id], why))
        return True

    async def _retry_pinned_join(self, guild_id: str, channel_id: str, why: str) -> bool:
        """Rejoin a pinned channel the bot is not in, on the watchdog's backoff, until it
        is in, or the pin is released or moved."""
        try:
            while True:
                last = self._rejoined_at.get(guild_id)
                wait = REJOIN_AFTER_S if last is None else max(
                    REJOIN_AFTER_S, REJOIN_EVERY_S - (time.monotonic() - last))
                await _sleep(wait + _jitter())   # bots that fell out together spread out
                if self._pinned.get(guild_id) != channel_id:
                    self.log(event="voice_rejoin_skipped", guild=guild_id,
                             channel=channel_id, reason="unpinned")
                    return False
                session = self._sessions.get(guild_id)
                if session is not None and str(session.channel_id) == channel_id:
                    return True                 # in the room; the session watchdog holds it
                last = self._rejoined_at.get(guild_id)
                if last is not None and time.monotonic() - last < REJOIN_EVERY_S:
                    continue
                self._rejoined_at[guild_id] = time.monotonic()
                self.log(event="voice_rejoin", guild=guild_id, channel=channel_id,
                         reason=why, pinned=True)
                if await self.join_channel(guild_id, channel_id):
                    return True
                why = "join_failed"
        finally:
            self._retrying.discard(guild_id)

    async def _standing_join(self, guild_id: str, channel_id: str) -> bool:
        """Join a standing channel after this bot's jitter, unless it is already there
        or the pin was released meanwhile."""
        await _sleep(_jitter())
        session = self._sessions.get(guild_id)
        if session is not None and str(session.channel_id) == channel_id:
            return True
        if self._pinned.get(guild_id) != channel_id:
            return False
        return await self.join_channel(guild_id, channel_id)

    async def on_ready(self) -> None:
        """Join the standing channels (AWDISCORD_VOICE_JOIN), pick up calls in progress
        in the servers that opted in, and finish the notes a restart interrupted."""
        for guild in list(getattr(self.client, "guilds", []) or []):
            for channel in guild.voice_channels:
                if str(channel.id) in self.config.join_channels:
                    # A standing channel is held like a pin: a join that times out,
                    # or a watchdog rejoin that fails, retries instead of leaving the
                    # bot out for good (2026-11-23: Atlas `voice_rejoin_failed`, then
                    # silent until a hand rejoin). /voice/leave still releases it.
                    self._pinned.setdefault(str(guild.id), str(channel.id))
                    # A gateway reconnect re-runs on_ready in EVERY bot at once: the
                    # join waits its jitter in the background, so the bots spread out
                    # and the rest of on_ready is not held up behind it.
                    self._schedule(self._standing_join(str(guild.id), str(channel.id)))
        for guild in list(getattr(self.client, "guilds", []) or []):
            try:
                await self._auto_step(guild)
            except Exception as exc:  # noqa: BLE001 - one server never blocks the rest
                self.log(event="voice_auto_error", guild=str(getattr(guild, "id", "")),
                         error=type(exc).__name__, detail=str(exc)[:200])
        if getattr(self.config, "state_dir", ""):
            self._offload(self._recover_after_ready)

    def _recover_after_ready(self) -> None:
        # The sessions opened above resume their own journals first (side threads);
        # what is left belongs to calls that ended while the bot was down.
        time.sleep(RECOVER_DELAY_S)
        filers, keepers = callnotes.registered()
        opted = [str(g.id) for g in list(getattr(self.client, "guilds", []) or [])
                 if self.auto(str(g.id))]
        # One line that says whether talk can become work here: which servers run
        # their own calls, and whether anything is registered to file the items.
        self.log(event="voice_calls_ready", auto_guilds=opted, filers=filers,
                 keepers=keepers, journal=bool(self.config.state_dir))
        self.recover_all()

    async def on_voice_state_update(self, member, before, after) -> None:
        """A drag is a command: follow the bot wherever a human puts it. In a server
        that opted in, a person joining or leaving voice moves the bot on its own."""
        me = getattr(self.client, "user", None)
        guild = getattr(member, "guild", None)
        if me is None or guild is None:
            return
        if getattr(member, "id", None) != me.id:
            if getattr(member, "bot", False):
                return
            channel = getattr(after, "channel", None) or getattr(before, "channel", None)
            await self._auto_step(guild, str(getattr(channel, "id", "") or ""))
            return
        guild_id = str(guild.id)
        if after.channel is None:
            if self.joining(guild_id):
                # A connect attempt cleaning up after itself; the join in flight owns
                # the outcome (and the pinned retry), never tear the live call down.
                self.log(event="voice_left_ignored", guild=guild_id, why="join_in_flight")
                return
            await self.leave(guild_id)
            return
        if before.channel is not None and before.channel.id == after.channel.id:
            return
        await self.join_channel(guild_id, str(after.channel.id))
        await self._auto_step(guild)

    # -- playback ------------------------------------------------------------
    def play_turn(self, guild_id: str, turn: VoiceTurn) -> None:
        """Decode and play a synthesized answer (called from the worker thread)."""
        if self.client is None or not turn.audio:
            return
        try:
            pcm = decode_to_pcm48k(turn.audio, turn.audio_format)
        except Exception as exc:
            self.log(event="voice_decode_error", error=type(exc).__name__,
                     detail=str(exc)[:200])
            return
        asyncio.run_coroutine_threadsafe(self._play_pcm(guild_id, pcm),
                                         self.client.loop)

    def _decode(self, audio: bytes, audio_format: str = "") -> bytes:
        return decode_to_pcm48k(audio, audio_format)

    def _active_mixer(self, guild_id: str) -> Optional[dj.AudioMixer]:
        session = self._sessions.get(str(guild_id))
        deck = getattr(session, "dj", None) if session is not None else None
        return deck.mixer if deck is not None else None

    def _attach_mixer(self, guild_id: str, mixer: dj.AudioMixer) -> bool:
        """Attach the real-time AudioMixer to the guild's voice client."""
        if self.client is None:
            return False
        fut = asyncio.run_coroutine_threadsafe(
            self._start_mixer(guild_id, mixer), self.client.loop)
        return bool(fut.result(timeout=10))

    async def _start_mixer(self, guild_id: str, mixer: dj.AudioMixer) -> bool:
        import discord
        guild = self.client.get_guild(int(guild_id))
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            return False

        class _MixerAudioSource(discord.AudioSource):
            def __init__(self, inner: dj.AudioMixer) -> None:
                self._inner = inner

            def read(self) -> bytes:
                return self._inner.read()

            def is_opus(self) -> bool:
                return self._inner.is_opus()

            def cleanup(self) -> None:
                self._inner.cleanup()

        if vc.is_playing():
            vc.stop()
        vc.play(_MixerAudioSource(mixer), application="audio")
        session = self._sessions.get(str(guild_id))
        if session is not None:
            session._play_down_at = None            # noqa: SLF001 - the socket works
        return True

    def _clip_start(self, guild_id: str, pcm: bytes, after) -> None:
        """Put one clip on the wire (worker thread); ``after`` fires when it ends."""
        mixer = self._active_mixer(guild_id)
        if mixer is not None:
            mixer.play_speech(pcm, after)
            avatar = getattr(self, "avatar", None)
            if avatar is not None and avatar.configured:
                avatar.speak(downmix_resample(pcm))
            return
        if self.client is None:
            raise RuntimeError("voice is not attached to a client")
        fut = asyncio.run_coroutine_threadsafe(
            self._start_clip(guild_id, pcm, after), self.client.loop)
        fut.result(timeout=10)
        # The mouth moves with the clip that just went on the wire. A failure here
        # never reaches the call: the feed drops frames and counts them.
        avatar = getattr(self, "avatar", None)
        if avatar is not None and avatar.configured:
            avatar.speak(downmix_resample(pcm))

    async def _start_clip(self, guild_id: str, pcm: bytes, after) -> None:
        import discord
        guild = self.client.get_guild(int(guild_id))
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            raise RuntimeError("no voice client for guild " + str(guild_id))
        if vc.is_playing():
            vc.stop()
        vc.play(discord.PCMAudio(io.BytesIO(pcm)), after=after)
        session = self._sessions.get(str(guild_id))
        if session is not None:
            session._play_down_at = None            # noqa: SLF001 - the socket works

    def _clip_stop(self, guild_id: str) -> None:
        """``vc.stop()`` from any thread (barge-in). Leaves DJ music playing."""
        mixer = self._active_mixer(guild_id)
        if mixer is not None:
            mixer.stop_speech()
            return
        client = self.client
        if client is None:
            return

        def _stop() -> None:
            guild = client.get_guild(int(guild_id))
            vc = getattr(guild, "voice_client", None)
            if vc is not None and vc.is_playing():
                vc.stop()

        client.loop.call_soon_threadsafe(_stop)

    async def _play_pcm(self, guild_id: str, pcm: bytes) -> None:
        import discord
        mixer = self._active_mixer(guild_id)
        if mixer is not None:
            mixer.play_speech(pcm)
            if self.avatar is not None and self.avatar.configured:
                self.avatar.speak(downmix_resample(pcm))
            return
        guild = self.client.get_guild(int(guild_id))
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            self.log(event="voice_play_no_client", guild=guild_id)
            return
        try:
            if vc.is_playing():
                vc.stop()                 # the newer answer wins
            vc.play(discord.PCMAudio(io.BytesIO(pcm)))
            if self.avatar is not None and self.avatar.configured:
                self.avatar.speak(downmix_resample(pcm))
        except Exception as exc:
            self.log(event="voice_play_error", guild=guild_id,
                     error=type(exc).__name__, detail=str(exc)[:200])
            session = self._sessions.get(str(guild_id))
            if session is not None:
                session.play_failed(exc)

    # -- hangout controls (inbox) ---------------------------------------------
    def set_avatar(self, url: str, token: str = "") -> dict:
        """Point (or un-point, with an empty url) the avatar feed. No restart."""
        self.avatar.set_target(url, token)
        self.log(event="voice_avatar_target", configured=self.avatar.configured)
        return self.avatar.status()

    def pin(self, guild_id: str, channel_id: str = "") -> dict:
        """Hold the bot in a channel (``channel_id``) or release it (empty)."""
        if channel_id:
            self._pinned[str(guild_id)] = str(channel_id)
        else:
            self._pinned.pop(str(guild_id), None)
        self.log(event="voice_pin", guild=str(guild_id), channel=str(channel_id or ""))
        return {"pinned": dict(self._pinned)}

    def _session_for(self, guild_id: str) -> "_Session":
        session = self._sessions.get(str(guild_id))
        if session is None:
            raise RuntimeError("not in a voice channel in guild " + str(guild_id))
        return session

    def emote(self, guild_id: str, gesture: str) -> dict:
        """Play a gesture without anyone saying it (the host's `dance` command)."""
        name = (gesture or "").strip().upper()
        sent = self.avatar.emote(name)
        self.log(event="voice_emote", guild=str(guild_id), user="(inbox)",
                 gesture=name, sent=sent)
        return {"gesture": name, "sent": sent}

    def notes_control(self, guild_id: str, action: str, by: str = "the host") -> dict:
        """Start or stop the notes session from outside the call (the host's
        start/stop commands). Stopping posts the summary exactly as "Aither, stop"."""
        session = self._session_for(guild_id)
        action = (action or "").strip().lower()
        if action == "start":
            threading.Thread(target=session.start_notes, args=("", by),
                             name="awdiscord-notes-start", daemon=True).start()
            return {"notes": "starting"}
        if action == "stop":
            thread = session.stop_notes(by, spoken=False)
            return {"notes": "stopping" if thread is not None else "none open"}
        raise ValueError("action must be start or stop")

    def relay_heard(self, guild_id: str, user_id: str, user_name: str, text: str,
                    heard_at: float) -> None:
        """Post one transcribed line to every peer bot in ``relay_heard`` (lead side).

        2026-11-22: eight bots each transcribed every utterance; the STT door took
        5-9 s under that fan-out. The lead transcribes once and the peers take text.
        Fire-and-forget on a thread: a slow or dead peer never delays this bot.
        """
        self._relay_post(guild_id, {
            "guild_id": str(guild_id), "user_id": str(user_id),
            "user_name": str(user_name), "text": text,
            "age_ms": int((time.monotonic() - heard_at) * 1000)})

    def _relay_post(self, guild_id: str, payload: dict) -> None:
        peers = tuple(getattr(self.config, "relay_heard", ()) or ())
        if not peers:
            return
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if self.config.internal_key:
            headers["X-Internal-Key"] = self.config.internal_key

        def post(url: str) -> None:
            import urllib.request
            try:
                req = urllib.request.Request(url + "/voice/heard", body, headers)
                with urllib.request.urlopen(req, timeout=3) as resp:
                    resp.read()
            except Exception as exc:  # noqa: BLE001 - a dead peer must not stop the lead
                self.log(event="voice_relay_error", guild=str(guild_id), peer=url,
                         error=type(exc).__name__, detail=str(exc)[:160])

        for url in peers:
            threading.Thread(target=post, args=(url,), daemon=True,
                             name="awdiscord-voice-relay").start()

    def heard_text(self, guild_id: str, user_id: str, user_name: str, text: str,
                   age_ms: int = 0) -> dict:
        """Peer side of :meth:`relay_heard`: the lead's line, routed like our own STT.

        The lead relays every room it sits in; a peer not in a call there says so
        with a 200, not a 409 the lead would log every 30 s per peer.
        """
        session = self._sessions.get(str(guild_id))
        if session is None:
            return {"queued": False, "reason": "not in voice here"}
        text = (text or "").strip()
        if not text:
            raise ValueError("text required")
        session.lead_alive()
        session.submit_text(str(user_id), str(user_name), text, age_ms=age_ms)
        return {"queued": True}

    def lead_ping(self, guild_id: str) -> dict:
        """Peer side of the lead's heartbeat: the lead relays for this room."""
        session = self._sessions.get(str(guild_id))
        if session is None:
            return {"alive": False, "reason": "not in voice here"}
        session.lead_alive()
        return {"alive": True}

    def relay_ping(self, guild_id: str) -> None:
        """Lead side: one heartbeat to every peer (fire-and-forget, like relay_heard)."""
        self._relay_post(guild_id, {"guild_id": str(guild_id), "ping": True})

    def inject_utterance(self, guild_id: str, text: str,
                         voice: str = "kokoro:am_michael",
                         name: str = "Rehearsal speaker") -> dict:
        """Rehearsal door: speak ``text`` in ANOTHER voice into the call's worker.

        Discord never delivers a bot's own audio back to a bot (the sink drops bot
        users), so a rehearsal with nobody at a microphone cannot be a second bot
        talking. This synthesizes the line, downmixes it to the 16 kHz mono the STT
        door gets from a real speaker, and submits it where the Discord sink would:
        the speech-to-text, wake-word, notes, agent, TTS and playback legs all run
        for real; only Discord's receive leg (the DAVE decrypt) is not exercised.
        A ``voice_inject`` log line marks it, so it is never mistaken for a person.
        """
        session = self._session_for(guild_id)
        text = (text or "").strip()
        if not text:
            raise ValueError("text required")
        headers = {}
        if self.config.internal_key:
            headers["X-Internal-Key"] = self.config.internal_key
        speaker = HttpSpeaker(self.config.tts_url, voice=voice or "", format="wav",
                              headers=headers,
                              ca_bundle=self.config.ca_bundle or None)
        audio, fmt = speaker.speak(text)
        mono = downmix_resample(decode_to_pcm48k(audio, fmt or "wav"))
        self.log(event="voice_inject", guild=str(guild_id), name=name, chars=len(text),
                 audio_ms=len(mono) // 32, injected=True)
        session.submit("rehearsal-speaker", name, mono)
        return {"queued": True, "audio_ms": len(mono) // 32}

    def transcript_tail(self, guild_id: str, n: int = 40) -> dict:
        """The live transcript: the last ``n`` lines of the open notes session."""
        session = self._session_for(guild_id)
        notes = session.notes or session._closing
        if notes is None:
            return {"open": False, "lines": []}
        with session._notes_lock:
            rows = list((notes.lines or [])[-max(1, min(int(n), 400)):])
        return {"open": True, "paused": bool(notes.paused), "total": len(notes.lines or []),
                "lines": [{"at": w, "who": who, "text": text} for w, who, text in rows]}

    # -- status --------------------------------------------------------------
    def status(self) -> dict:
        out = {}
        for guild_id, session in self._sessions.items():
            notes = session.notes
            out[guild_id] = {"channel_id": session.channel_id,
                             "turns": len(session.loop.history) // 2,
                             "queued": session.queue.qsize(),
                             "auto": self.auto(guild_id),
                             "notes": notes is not None,
                             "notes_lines": len(notes.lines) if notes is not None else 0,
                             "notes_paused": bool(notes is not None and notes.paused),
                             "dj": session.dj.status() if session.dj is not None else None}
        return {"enabled": True, "since": self._started_at, "guilds": out,
                "inbound": dict(_INBOUND_STATS),
                "avatar": self.avatar.status() if self.avatar is not None else None,
                "pinned": dict(self._pinned)}
