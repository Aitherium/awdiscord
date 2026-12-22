"""Tests for the voice DJ deck, auto-ducking PCM mixer, spoken commands, and sync."""
from __future__ import annotations

import datetime
import struct
import time
import types

import pytest
from awdiscord import dj
from awdiscord.voice import DiscordVoice, VoiceConfig, _Session, parse_command


def _tone_pcm(amplitude: int, frames: int = 10) -> bytes:
    """Generate ``frames`` x 20 ms of constant stereo int16 PCM."""
    sample = struct.pack("<hh", amplitude, amplitude)
    return sample * (dj.FRAME_SAMPLES * frames)


def _peak(pcm: bytes) -> int:
    if not pcm:
        return 0
    return max(abs(s) for (s,) in struct.iter_unpack("<h", pcm))


class _FakeBot:
    def __init__(self):
        self.lines = []
        self.agent = types.SimpleNamespace(
            ask=lambda prompt, persona=None, history=None: "ok",
        )
        self.rest = _FakeRest()

    def _log_voice(self, **fields):
        self.lines.append(fields)


class _FakeRest:
    def __init__(self):
        self.callbacks = []
        self.created = []
        self.patched = []

    def interaction_callback(self, iid, token, payload):
        self.callbacks.append(payload)

    def create_message(self, channel_id, payload):
        mid = str(1000 + len(self.created))
        self.created.append((channel_id, payload))
        return {"id": mid}

    def request(self, method, path, body=None, auth=True):
        if method == "PATCH":
            self.patched.append((path, body))
            return {"id": path.rsplit("/", 1)[-1]}
        return {}


class TestAudioMixer:
    def test_music_scales_and_auto_ducks_for_speech_then_recovers(self):
        music = dj.MemoryTrackStream(_tone_pcm(10000, frames=90))
        mixer = dj.AudioMixer(volume=0.5, duck_gain=0.2, auto_detach=False)
        mixer.set_music(music)

        # Past fade-in (25 frames): steady music at ~50% volume -> ~5000
        for _ in range(26):
            frame = mixer.read()
        steady_peak = _peak(frame)
        assert 4500 <= steady_peak <= 5500

        # Overlay speech (amplitude 2000 for 12 frames): music ducks to 20% of 50% = 1000
        done = []
        mixer.play_speech(_tone_pcm(2000, frames=12), after=lambda err: done.append(err))
        for _ in range(12):
            mixed = mixer.read()
        assert done == [None]
        # Ducked music (~1000) + speech (2000) = ~3000 (well below un-ducked 5000 + 2000)
        assert 2600 <= _peak(mixed) <= 3400
        assert mixer.duck_envelope <= 0.25

        # Release: after ~25 frames music smoothly recovers back to ~5000
        for _ in range(25):
            recovered = mixer.read()
        assert 4500 <= _peak(recovered) <= 5500
        assert mixer.duck_envelope >= 0.99

    def test_barge_in_stops_only_speech_and_keeps_music_playing(self):
        music = dj.MemoryTrackStream(_tone_pcm(8000, frames=90))
        mixer = dj.AudioMixer(volume=0.5, duck_gain=0.2, auto_detach=False)
        mixer.set_music(music)
        for _ in range(26):
            mixer.read()

        done = []
        mixer.play_speech(_tone_pcm(12000, frames=20), after=lambda err: done.append(err))
        mixer.read()
        assert mixer.speaking is True

        mixer.stop_speech()
        assert done == [None]
        assert mixer.speaking is False
        assert mixer.has_music is True

        # Music continues uninterrupted and returns to full target gain
        for _ in range(25):
            out = mixer.read()
        assert _peak(out) >= 3500

    def test_pause_mutes_music_but_still_plays_speech(self):
        music = dj.MemoryTrackStream(_tone_pcm(10000, frames=30))
        mixer = dj.AudioMixer(volume=0.5, auto_detach=False)
        mixer.set_music(music)
        for _ in range(26):
            mixer.read()

        mixer.set_paused(True)
        assert _peak(mixer.read()) == 0

        mixer.play_speech(_tone_pcm(6000, frames=2))
        assert _peak(mixer.read()) == 6000

    def test_idle_auto_detach_returns_empty_bytes(self):
        mixer = dj.AudioMixer(auto_detach=True, idle_detach_frames=3)
        assert len(mixer.read()) == dj.FRAME_BYTES
        assert len(mixer.read()) == dj.FRAME_BYTES
        assert mixer.read() == b""
        assert mixer.active is False


class TestSpokenDJParser:
    @pytest.mark.parametrize("text,expected", [
        ("play Daft Punk Digital Love", ("dj_play", "Daft Punk Digital Love")),
        ("put on some lo-fi beats", ("dj_play", "some lo-fi beats")),
        ("spin Bohemian Rhapsody", ("dj_play", "Bohemian Rhapsody")),
        ("queue Billie Jean", ("dj_queue", "Billie Jean")),
        ("add Harder Better Faster to the queue", ("dj_queue", "Harder Better Faster")),
        ("request synthwave radio", ("dj_queue", "synthwave radio")),
        ("skip", ("dj_skip", "")),
        ("next song", ("dj_skip", "")),
        ("pause the music", ("dj_pause", "")),
        ("resume the music", ("dj_resume", "")),
        ("stop the music", ("dj_stop", "")),
        ("volume 70", ("dj_volume", "70")),
        ("set volume to 35 percent", ("dj_volume", "35")),
        ("turn it up", ("dj_volume", "+15")),
        ("turn the music down", ("dj_volume", "-15")),
        ("what's playing", ("dj_now", "")),
        ("what song is this", ("dj_now", "")),
        ("sync to my music", ("dj_sync_on", "")),
        ("follow my spotify", ("dj_sync_on", "")),
        ("stop syncing", ("dj_sync_off", "")),
        ("be the dj", ("dj_mode", "on")),
        ("dj mode off", ("dj_mode", "off")),
    ])
    def test_spoken_dj_commands_parse(self, text, expected):
        assert dj.parse_dj_command(text) == expected
        assert parse_command(text) == expected

    @pytest.mark.parametrize("text", [
        "play a game with me",
        "play devil's advocate on this",
        "play along for a second",
        "do you like music?",
        "what do you think about Daft Punk?",
    ])
    def test_ordinary_conversation_does_not_trigger_dj(self, text):
        assert dj.parse_dj_command(text) == ("", "")


class TestDJDeckAndSync:
    def _make_deck(self):
        attached = []
        said = []
        emotes = []
        cards = []

        def resolver(query, **kw):
            return dj.Track(
                title=f"Track:{query}",
                artist="TestArtist",
                url="https://example.com/watch?v=1",
                stream_url="https://example.com/audio.mp3",
                duration_s=180.0,
                requested_by=kw.get("requested_by", ""),
                requested_by_id=kw.get("requested_by_id", ""),
                source=kw.get("source", "request"),
                start_at_s=kw.get("start_at_s", 0.0),
            )

        def stream_factory(track):
            return dj.MemoryTrackStream(_tone_pcm(4000, frames=5))

        deck = dj.DJDeck(
            "guild-1",
            "chan-1",
            attach_mixer=lambda m: (attached.append(m) or True),
            say=said.append,
            emote=lambda g: (emotes.append(g) or True),
            post_card=lambda c, mid, payload: (cards.append((c, mid, payload)) or "msg-42"),
            resolver=resolver,
            stream_factory=stream_factory,
        )
        return deck, attached, said, emotes, cards

    def test_request_queue_skip_volume_and_card(self):
        deck, attached, said, emotes, cards = self._make_deck()
        t1, started1 = deck.request("Digital Love", user_name="David", user_id="1")
        assert started1 is True
        assert deck.current is t1
        assert len(attached) == 1
        assert emotes == ["DANCE"]
        assert any("Digital Love" in s for s in said)

        t2, started2 = deck.request("Instant Crush", user_name="David", user_id="1")
        assert started2 is False
        assert deck.queue == [t2]

        card = deck.render_card()
        assert card["embeds"][0]["title"] == "🎧 Now Playing"
        assert "Up Next (1)" in card["embeds"][0]["fields"][0]["name"]
        assert len(card["components"]) == 2

        assert deck.set_volume(75) == 75
        assert deck.mixer.volume == pytest.approx(0.75)

        nxt = deck.skip()
        assert nxt is t2
        assert deck.current is t2
        assert deck.queue == []

        assert deck.pause() is True
        assert deck.paused is True
        assert deck.resume() is True
        assert deck.paused is False

        deck.stop()
        assert deck.current is None
        assert deck.playing is False
        assert deck.status_line() == ""

    def test_status_line_and_presence_callback_update_on_play_pause_stop(self):
        statuses = []
        deck, _, _, _, _ = self._make_deck()
        deck._on_status_change = lambda cid, text: statuses.append((cid, text))
        deck.request("Digital Love", user_name="David", user_id="1")
        assert statuses[-1][0] == "chan-1"
        assert "🎧 DJing:" in statuses[-1][1] and "Digital Love" in statuses[-1][1]
        deck.pause()
        assert "⏸️ Paused:" in statuses[-1][1]
        deck.stop()
        assert statuses[-1][1] == ""

    def test_live_sync_tracks_changes_pause_resume_and_user_filter(self):
        deck, _, _, _, _ = self._make_deck()
        deck.enable_sync(user_id="100", user_name="David", source="auto")

        # Another Discord user's Spotify presence is ignored
        res_other = deck.on_now_playing(
            "Other Song", "Other", playing=True, user_id="999", source="discord",
        )
        assert res_other["action"] == "ignored"

        # Matching user starts playing -> syncs with timestamp
        res = deck.on_now_playing(
            "Midnight City", "M83", position_s=42.0, duration_s=243.0,
            playing=True, user_id="100", user_name="David", source="discord",
        )
        assert res["action"] == "playing"
        assert deck.current.title == "Midnight City"
        assert deck.current.artist == "M83"
        assert deck.current.start_at_s >= 42.0

        # Same track tick with minor drift -> unchanged
        res_same = deck.on_now_playing(
            "Midnight City", "M83", position_s=44.0, playing=True,
            user_id="100", source="discord",
        )
        assert res_same["action"] == "unchanged"

        # Pause -> mirrors pause
        res_pause = deck.on_now_playing(
            "Midnight City", "M83", position_s=45.0, playing=False,
            user_id="100", source="discord",
        )
        assert res_pause["action"] == "paused"
        assert deck.paused is True

        # Resume -> mirrors resume
        res_res = deck.on_now_playing(
            "Midnight City", "M83", position_s=45.0, playing=True,
            user_id="100", source="discord",
        )
        assert res_res["action"] == "resumed"
        assert deck.paused is False

    def test_extract_discord_spotify(self):
        class Spotify:
            title = "Around the World"
            artists = ["Daft Punk"]
            album = "Homework"
            track_id = "abc"
            start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=30)
            duration = datetime.timedelta(seconds=429)

        member = types.SimpleNamespace(activities=[Spotify()])
        got = dj.extract_discord_spotify(member)
        assert got is not None
        assert got["title"] == "Around the World"
        assert got["artist"] == "Daft Punk"
        assert 25.0 <= got["position_s"] <= 35.0
        assert got["duration_s"] == 429.0


class TestVoiceDJIntegration:
    def test_clip_start_and_stop_route_through_active_mixer(self):
        bot = _FakeBot()
        voice = DiscordVoice(bot, VoiceConfig(enabled=True, stt_url="https://x/t",
                                              tts_url="https://x/s"))
        loop = types.SimpleNamespace(history=[], user="")
        session = _Session(voice, "9", "8", loop)
        voice._sessions["9"] = session

        mixer = dj.AudioMixer(volume=0.5, auto_detach=False)
        mixer.set_music(dj.MemoryTrackStream(_tone_pcm(6000, frames=30)))
        deck = session.ensure_dj()
        deck._mixer = mixer

        done = []
        voice._clip_start("9", _tone_pcm(3000, frames=4), lambda err: done.append(err))
        assert mixer.speaking is True
        voice._clip_stop("9")
        assert done == [None]
        assert mixer.speaking is False
        assert mixer.has_music is True
        session.stop()

    def test_dj_slash_and_buttons_and_modal(self):
        bot = _FakeBot()
        voice = DiscordVoice(bot, VoiceConfig(enabled=True, stt_url="https://x/t",
                                              tts_url="https://x/s"))
        voice.client = types.SimpleNamespace()
        loop = types.SimpleNamespace(history=[], user="")
        session = _Session(voice, "9", "8", loop)
        voice._sessions["9"] = session
        deck = session.ensure_dj()
        deck._attach_mixer = lambda m: True
        deck._resolver = lambda q, **kw: dj.Track(
            title=q, artist="DJ", stream_url="https://x/a.mp3", duration_s=120.0,
            requested_by=kw.get("requested_by", ""),
        )
        deck._stream_factory = lambda t: dj.MemoryTrackStream(_tone_pcm(2000, frames=5))

        # /dj queue renders card
        assert voice.intercept({
            "id": "1", "token": "t", "type": 2, "guild_id": "9", "channel_id": "8",
            "member": {"user": {"id": "2", "username": "David"}},
            "data": {"name": "dj", "options": [{"name": "queue", "type": 1}]},
        }) is True
        assert bot.rest.callbacks[-1]["type"] == 4
        assert "embeds" in bot.rest.callbacks[-1]["data"]

        # Button dj:request opens modal (type 9)
        assert voice.intercept({
            "id": "2", "token": "t", "type": 3, "guild_id": "9", "channel_id": "8",
            "member": {"user": {"id": "2", "username": "David"}},
            "data": {"custom_id": "dj:request"},
        }) is True
        assert bot.rest.callbacks[-1]["type"] == 9
        assert bot.rest.callbacks[-1]["data"]["custom_id"] == dj.DJ_MODAL_REQUEST

        # Button dj:volup updates volume & message in-place (type 7)
        old_vol = deck.volume
        assert voice.intercept({
            "id": "3", "token": "t", "type": 3, "guild_id": "9", "channel_id": "8",
            "message": {"id": "777"},
            "member": {"user": {"id": "2", "username": "David"}},
            "data": {"custom_id": "dj:volup"},
        }) is True
        assert bot.rest.callbacks[-1]["type"] == 7
        assert deck.volume > old_vol

        # Modal submission queues the track
        assert voice.intercept({
            "id": "4", "token": "t", "type": 5, "guild_id": "9", "channel_id": "8",
            "member": {"user": {"id": "2", "username": "David"}},
            "data": {
                "custom_id": dj.DJ_MODAL_REQUEST,
                "components": [{"components": [{"custom_id": "query", "value": "One More Time"}]}],
            },
        }) is True
        for _ in range(50):
            if deck.current is not None:
                break
            time.sleep(0.02)
        assert deck.current is not None
        assert deck.current.title == "One More Time"
        session.stop()

    def test_dj_inbox_control_status_now_playing_and_reexport(self):
        from awdiscord import voice as voice_mod

        assert voice_mod.DJDeck is dj.DJDeck
        bot = _FakeBot()
        voice = DiscordVoice(bot, VoiceConfig(enabled=True, stt_url="https://x/t",
                                              tts_url="https://x/s"))
        loop = types.SimpleNamespace(history=[], user="")
        session = _Session(voice, "9", "8", loop)
        voice._sessions["9"] = session
        deck = session.ensure_dj()
        deck._attach_mixer = lambda m: True
        deck._resolver = lambda q, **kw: dj.Track(
            title=q, artist="Daft Punk", stream_url="https://x/a.mp3", duration_s=180.0,
            requested_by=kw.get("requested_by", ""),
            requested_by_id=kw.get("requested_by_id", ""),
            source=kw.get("source", "request"),
            start_at_s=kw.get("start_at_s", 0.0),
        )
        deck._stream_factory = lambda t: dj.MemoryTrackStream(_tone_pcm(2000, frames=5))

        # dj_status + status() report the guild deck cleanly
        st0 = voice.dj_status()
        assert "9" in st0["guilds"] and st0["guilds"]["9"]["playing"] is False
        assert voice.status()["guilds"]["9"]["dj"]["guild_id"] == "9"

        # dj_control play / volume / pause / resume / status / stop
        played = voice.dj_control({"guild_id": "9", "action": "play", "song": "Aerodynamic"})
        assert played["started"] is True
        assert played["track"]["title"] == "Aerodynamic"
        assert voice.dj_control({"guild_id": "9", "action": "volume", "level": 60}) == {"volume_pct": 60}
        assert voice.dj_control({"guild_id": "9", "action": "pause"}) == {"paused": True}
        assert voice.dj_control({"guild_id": "9", "action": "resume"}) == {"resumed": True}
        assert voice.dj_control({"guild_id": "9", "action": "status"})["playing"] is True

        # dj_now_playing syncs track and handles pause synchronously
        np_res = voice.dj_now_playing({
            "guild_id": "9", "title": "Voyager", "artist": "Daft Punk",
            "playing": True, "auto_enable": True,
        })
        assert np_res["action"] == "syncing"
        for _ in range(50):
            if deck.current is not None and deck.current.title == "Voyager":
                break
            time.sleep(0.02)
        assert deck.current is not None and deck.current.title == "Voyager"
        np_pause = voice.dj_now_playing({
            "guild_id": "9", "title": "Voyager", "artist": "Daft Punk",
            "playing": False,
        })
        assert np_pause["action"] == "paused"

        assert voice.dj_control({"guild_id": "9", "action": "stop"}) == {"stopped": True}
        with pytest.raises(ValueError, match="unknown dj action"):
            voice.dj_control({"guild_id": "9", "action": "bogus"})
        session.stop()
