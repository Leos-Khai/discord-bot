import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from guild_audio import GuildAudioCoordinator, GuildAudioRegistry, _AudioPipe, _GuildAudioMixer
from guild_playback import Track


class RecordingAudio:
    def __init__(self):
        self.events = []
        self.start_positions = []
        self.track_after = None
        self.speech_complete = None
        self.disconnected = False
        self.fail_speech = False
        self.fail_playback = False

    async def ensure_connected(self, channel):
        self.events.append(("connect", channel))

    async def start_playback(self, track, volume, after, start_at=0.0):
        if self.fail_playback:
            raise RuntimeError("voice unavailable")
        self.events.append(("playback", track.title, volume))
        self.start_positions.append(start_at)
        self.track_after = after

    async def start_speech(self, request, complete):
        if self.fail_speech:
            raise RuntimeError("speech unavailable")
        self.events.append(("speech", request.message))
        self.speech_complete = complete

    def pause_playback(self):
        self.events.append(("pause",))

    def resume_playback(self):
        self.events.append(("resume",))

    def skip_playback(self):
        self.events.append(("skip",))
        if self.track_after:
            self.track_after(None)

    def skip_speech(self):
        self.events.append(("skip speech",))
        self.speech_complete(None)

    def set_volume(self, value):
        self.events.append(("volume", value))

    def resume_after_reconnect(self):
        self.events.append(("reconnect",))

    async def stop_all(self):
        self.events.append(("stop",))

    async def disconnect(self):
        self.disconnected = True
        self.events.append(("disconnect",))


class StubSource:
    def __init__(self, frames=(), on_read=None):
        self.frames = list(frames)
        self.on_read = on_read
        self.cleaned = False

    def read(self):
        if self.on_read:
            self.on_read()
        return self.frames.pop(0) if self.frames else b""

    def cleanup(self):
        self.cleaned = True


class GuildAudioMixerTests(unittest.TestCase):
    def test_a_source_displaced_mid_read_neither_ends_nor_completes_its_replacement(self):
        mixer = _GuildAudioMixer()
        completions = []
        replacement = StubSource(frames=[b"\x00" * 3840])

        # The seek lands while the audio thread is inside the outgoing source's read.
        def seek():
            mixer.set_music(replacement, lambda error: completions.append(("new", error)))

        displaced = StubSource(on_read=seek)
        mixer.set_music(displaced, lambda error: completions.append(("old", error)))

        frame = mixer.read()

        self.assertNotEqual(b"", frame)
        self.assertEqual([], completions)

    def test_a_displaced_source_is_torn_down_without_completing(self):
        mixer = _GuildAudioMixer()
        completions = []
        displaced = StubSource(frames=[b"\x00" * 3840] * 5)
        mixer.set_music(displaced, lambda error: completions.append(("old", error)))

        mixer.set_music(StubSource(frames=[b"\x00" * 3840]), lambda error: None)
        mixer.read()

        self.assertTrue(displaced.cleaned)
        self.assertEqual([], completions)

    def test_the_current_source_running_dry_completes_it(self):
        mixer = _GuildAudioMixer()
        completions = []
        mixer.set_music(StubSource(), lambda error: completions.append(("current", error)))

        frame = mixer.read()

        self.assertEqual(b"", frame)
        self.assertEqual([("current", None)], completions)

    def test_the_player_ending_keeps_sources_until_the_mixer_is_closed(self):
        mixer = _GuildAudioMixer()
        completions = []
        music = StubSource(frames=[b"\x00" * 3840])
        mixer.set_music(music, lambda error: completions.append(error))

        mixer.cleanup()
        self.assertFalse(music.cleaned)
        self.assertNotEqual(b"", mixer.read())

        mixer.close()
        self.assertTrue(music.cleaned)
        self.assertEqual(["Guild audio stopped"], [str(error) for error in completions])


class GuildAudioCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = RecordingAudio()
        self.coordinator = GuildAudioCoordinator(self.audio)

    async def test_starts_guild_playback_under_a_spoken_message_already_in_progress(self):
        accepted = await self.coordinator.enqueue_speech(
            "user-1", "voice-1", "hello"
        )
        await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)

        self.assertTrue(accepted.accepted)
        self.assertEqual([("speech", "hello"), ("playback", "song", 1.0)], self.audio.events)

    async def test_pauses_only_guild_playback_while_speech_can_continue(self):
        await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)

        self.coordinator.pause()
        accepted = await self.coordinator.enqueue_speech(
            "user-1", "voice-1", "hello"
        )

        self.assertTrue(accepted.accepted)
        self.assertTrue(self.coordinator.is_paused())
        self.assertEqual([("playback", "song", 1.0), ("pause",), ("speech", "hello")], self.audio.events)

        self.coordinator.resume()

        self.assertEqual(("resume",), self.audio.events[-1])

    async def test_starts_queued_guild_playback_when_speech_is_accepted(self):
        async def start_queued():
            await self.coordinator.play(Track("queued song", "stream://queued"), 1.0, lambda error: None)

        self.coordinator.register_queued_playback_starter(start_queued)

        await self.coordinator.enqueue_speech("user-1", "voice-1", "hello")

        self.assertEqual([("speech", "hello"), ("playback", "queued song", 1.0)], self.audio.events)

    async def test_skip_keeps_the_spoken_message_and_stop_discards_it(self):
        await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)
        await self.coordinator.enqueue_speech("user-1", "voice-1", "hello")

        speech_complete = self.audio.speech_complete
        self.coordinator.stop()
        self.assertEqual(("skip",), self.audio.events[-1])
        self.assertIs(speech_complete, self.audio.speech_complete)

        await self.coordinator.play(Track("next", "stream://next"), 1.0, lambda error: None)
        self.assertIs(speech_complete, self.audio.speech_complete)
        self.assertEqual(("playback", "next", 1.0), self.audio.events[-1])

        await self.coordinator.close()

        self.assertTrue(self.audio.disconnected)
        self.assertIn(("stop",), self.audio.events)

        rejected = await self.coordinator.enqueue_speech("user-2", "voice-2", "later")
        self.assertFalse(rejected.accepted)

    async def test_stopping_speech_skips_the_current_message_and_drops_the_queue(self):
        await self.coordinator.enqueue_speech("user-1", "voice-1", "first")
        queued = await self.coordinator.enqueue_speech("user-1", "voice-1", "second")

        await self.coordinator.stop_speech()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        self.assertTrue(queued.queued)
        self.assertEqual([("speech", "first"), ("skip speech",)], self.audio.events)

    async def test_speech_failure_does_not_interrupt_guild_playback(self):
        await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)
        self.audio.fail_speech = True

        result = await self.coordinator.enqueue_speech("user-1", "voice-1", "hello")

        self.assertFalse(result.accepted)
        self.assertTrue(self.coordinator.is_playing())
        self.assertEqual(("playback", "song", 1.0), self.audio.events[0])

    async def test_restarting_a_track_at_a_new_position_keeps_playback_paused(self):
        await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)
        self.coordinator.pause()

        await self.coordinator.play(
            Track("song", "stream://song"), 1.0, lambda error: None, start_at=90.0
        )

        self.assertTrue(self.coordinator.is_paused())
        self.assertFalse(self.coordinator.is_playing())
        self.assertEqual([0.0, 90.0], self.audio.start_positions)

    async def test_playback_start_failure_leaves_the_coordinator_idle(self):
        self.audio.fail_playback = True

        with self.assertRaisesRegex(RuntimeError, "voice unavailable"):
            await self.coordinator.play(Track("song", "stream://song"), 1.0, lambda error: None)

        self.assertFalse(self.coordinator.is_playing())


class FakeVoiceClient:
    def __init__(self):
        self.connected = False

    def is_connected(self):
        return self.connected


class GuildAudioRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_voice_reconnect_resumes_audio_once_for_every_listener(self):
        registry = GuildAudioRegistry()
        audio = RecordingAudio()
        registry._coordinators["1"] = GuildAudioCoordinator(audio)
        client = FakeVoiceClient()
        guild = SimpleNamespace(id=1, voice_client=client)

        waits = asyncio.gather(registry.survived_voice_drop(guild), registry.survived_voice_drop(guild))
        await asyncio.sleep(0.3)
        client.connected = True

        self.assertEqual([True, True], await waits)
        self.assertEqual([("reconnect",)], audio.events)

    async def test_a_real_disconnect_is_not_mistaken_for_a_reconnect(self):
        registry = GuildAudioRegistry()
        guild = SimpleNamespace(id=1, voice_client=FakeVoiceClient())

        wait = asyncio.ensure_future(registry.survived_voice_drop(guild))
        guild.voice_client = None

        self.assertFalse(await wait)

class AudioPipeTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_streamed_audio_then_eof_even_when_the_stream_fails(self):
        async def stream():
            yield {"type": "audio", "data": b"b"}
            yield {"type": "WordBoundary"}
            raise RuntimeError("connection lost")

        errors = []
        pipe = _AudioPipe(b"a")
        await pipe.fill(stream(), errors.append)

        self.assertEqual([b"a", b"b", b""], [pipe.read(8192) for _ in range(3)])
        self.assertEqual(["connection lost"], [str(error) for error in errors])
