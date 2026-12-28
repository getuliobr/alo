"""Call primitives on top of discord.py-self + discord-native-voice: ring, play, and cut the
user's incoming audio into utterances."""

from __future__ import annotations

import array
import asyncio
import audioop
import collections
import io
import math
import queue
import threading
import time
from dataclasses import dataclass

from .common import CHANNELS, SAMPLE_RATE

FRAME_SECONDS = 0.02
# An utterance ends after this much time without voiced audio from the user.
END_SILENCE = 1.6
# RMS (16-bit) above which a 20 ms frame counts as voice. Measured on a phone call: speech
# 500-4000, the silence frames the client keeps sending between words stay under ~100.
VOICE_RMS = 350
# Silero VAD probability above which a frame counts as speech (when the VAD is available).
VAD_THRESHOLD = 0.5
# A pause this long after speech triggers an end-of-turn check (Smart Turn).
PAUSE_CHECK = 0.2
# Utterances with less voiced audio than this are clicks or coughs and get dropped.
MIN_VOICED = 0.3
MAX_UTTERANCE = 90.0
PRE_ROLL_FRAMES = 10  # keep 200 ms before the first voiced frame so the first syllable survives
TAIL_FRAMES = 15  # keep 300 ms after the last voiced frame


def beep(freq: float = 880.0, seconds: float = 0.15, volume: float = 0.25) -> bytes:
    n = int(SAMPLE_RATE * seconds)
    a = array.array("h")
    for i in range(n):
        fade = min(1.0, i / 480, (n - i) / 480)
        v = int(32767 * volume * fade * math.sin(2 * math.pi * freq * i / SAMPLE_RATE))
        a.extend((v,) * CHANNELS)
    return a.tobytes()


@dataclass
class RingResult:
    outcome: str  # answered | declined | no_answer
    saw_ringing: bool
    waited: float


async def ring_and_wait(dm, user_id: int, timeout: float) -> RingResult:
    """After dm.connect(): wait until the user joins the call, declines, or the timeout passes.

    Discord stops ringing by itself after about 30 s; when that happens before `timeout`, ring again.
    """
    start = time.monotonic()
    saw_ringing = False
    ringing_since: float | None = None
    while True:
        now = time.monotonic()
        waited = now - start
        call = dm.call
        if call is not None:
            if any(u.id == user_id for u in call.members):
                return RingResult("answered", saw_ringing, waited)
            if any(u.id == user_id for u in call.ringing):
                saw_ringing = True
                ringing_since = ringing_since or now
            elif ringing_since is not None:
                rang_for = now - ringing_since
                ringing_since = None
                if rang_for < 25:
                    return RingResult("declined", saw_ringing, waited)
                if timeout - waited > 5:
                    try:
                        await call.ring()
                    except Exception:
                        return RingResult("no_answer", saw_ringing, waited)
        if waited >= timeout:
            return RingResult("no_answer", saw_ringing, waited)
        await asyncio.sleep(0.25)


def user_in_call(dm, user_id: int) -> bool:
    call = dm.call
    return bool(call and any(u.id == user_id for u in call.members))


async def wait_encrypted(vc, timeout: float = 6.0) -> bool:
    """Wait until the DAVE (end-to-end encryption) session can encrypt, so the first words aren't lost.
    True once it's fine to speak, which is right away in a call Discord set up without encryption."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if getattr(vc._connection, "can_encrypt", False):
            return True
        if getattr(vc._connection, "dave_protocol_version", None) == 0:
            return True  # Discord set this call up without encryption: there's nothing to wait for
        await asyncio.sleep(0.1)
    return False


async def play_pcm(vc, pcm: bytes) -> None:
    """Play 48 kHz stereo s16le PCM and return when it finishes."""
    from discord.ext.native_voice import PCMMediaSource

    if not pcm:
        return
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def after(err):
        loop.call_soon_threadsafe(lambda: done.done() or done.set_result(err))

    if vc.is_playing():
        vc.stop()
    vc.play(PCMMediaSource(io.BytesIO(pcm)), after=after)
    err = await done
    if err:
        raise err


class StreamPCM:
    """File-like PCM buffer fed while playing: plays silence on underrun until finish() is called."""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._done = False

    def feed(self, data: bytes) -> None:
        with self._lock:
            if not self._done:  # nothing more once finished or cut
                self._buf += data

    def finish(self) -> None:
        with self._lock:
            self._done = True

    def buffered(self) -> int:
        """Bytes fed but not played yet."""
        with self._lock:
            return len(self._buf)

    def cut(self) -> None:
        """Stop now: drop whatever hasn't played yet."""
        with self._lock:
            self._buf.clear()
            self._done = True

    def read(self, n: int) -> bytes:
        with self._lock:
            if len(self._buf) >= n:
                out = bytes(self._buf[:n])
                del self._buf[:n]
                return out
            if self._done:
                out = bytes(self._buf)
                self._buf.clear()
                return out
        return b"\x00" * n


async def play_stream(vc, first: bytes, rest, interrupted=None) -> bool:
    """Start playing `first` right away and append each PCM chunk from the async iterator `rest`.

    If `interrupted()` turns true while playing (the other person started talking over us),
    playback stops at once. Returns True if it was cut short that way."""
    from discord.ext.native_voice import PCMMediaSource

    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def after(err):
        loop.call_soon_threadsafe(lambda: done.done() or done.set_result(err))

    stream = StreamPCM()
    stream.feed(first)
    if vc.is_playing():
        vc.stop()
    vc.play(PCMMediaSource(stream), after=after)
    cut = False

    async def watch():
        nonlocal cut
        while not done.done():
            if interrupted():
                cut = True
                stream.cut()
                return
            await asyncio.sleep(0.05)

    watcher = asyncio.create_task(watch()) if interrupted else None
    try:
        async for chunk in rest:
            if done.done() or cut:
                break
            stream.feed(chunk)
    finally:
        stream.finish()
    err = await done
    if watcher:
        watcher.cancel()
    if err:
        raise err
    return cut


@dataclass
class Utterance:
    pcm: bytes  # 48 kHz stereo s16le
    pcm16: bytes  # 16 kHz mono s16le, for VAD/turn detection/STT
    started: float  # time.monotonic()
    ended: float
    key: tuple[int, int, int]  # (utterance number, voiced frames, speaker): identifies this exact audio
    user_id: int = 0  # who said it


class Listener:
    """Receives the user's audio for the whole call and cuts it into utterances.

    Packet callbacks arrive on native-voice's receive thread; finished utterances go into a
    thread-safe queue. Call `poll()` regularly from the event loop so an utterance also closes
    when the user's client stops sending packets altogether.
    """

    def __init__(self, user_id: int, *, end_silence: float = END_SILENCE, vad=None, keep_packet_log: bool = False):
        self.user_id = user_id
        self.end_silence = end_silence
        self.vad = vad
        self._rc_state = None
        self._vbuf = bytearray()
        self._vad_prob = 0.0
        self._pre16: collections.deque[bytes] = collections.deque(maxlen=PRE_ROLL_FRAMES)
        self._cur16: list[bytes] = []
        self._utt_no = 0
        self._checked: tuple[int, int, int] | None = None
        self.keep_packet_log = keep_packet_log
        self.utterances: queue.SimpleQueue[Utterance] = queue.SimpleQueue()
        self.packet_log: list[dict] = []
        self._lock = threading.Lock()
        self._decoders: dict[int, object] = {}
        self._pre: collections.deque[bytes] = collections.deque(maxlen=PRE_ROLL_FRAMES)
        self._cur: list[bytes] | None = None
        self._started = 0.0
        self._last_voiced = 0.0
        self._voiced_frames = 0
        self._voiced_upto = 0
        # Diagnostics.
        self.total_packets = 0
        self.empty_packets = 0
        self.decode_errors = 0
        self.callback_errors = 0
        self.dropped_short = 0
        self.stopped_error: str | None = None

    # -- receive thread --------------------------------------------------------------------

    def attach(self, vc) -> None:
        from discord.ext.native_voice import BasicSink

        # Decode Opus ourselves instead of using PCMDecodeSink: the library hands over empty
        # padding packets, and any exception raised inside the sink chain stops receiving for
        # the rest of the call.
        vc.listen(BasicSink(self._on_packet_safe, media_types=["audio"]), after=self._after)

    def _after(self, err) -> None:
        if err is not None:
            self.stopped_error = repr(err)

    def _on_packet_safe(self, packet) -> None:
        try:
            self._on_packet(packet)
        except Exception:
            self.callback_errors += 1

    def _decode(self, packet) -> bytes | None:
        import discord.opus as opus

        payload = packet.payload
        if not payload:
            self.empty_packets += 1
            return None
        if packet.codec == "pcm":
            return payload
        dec = self._decoders.get(packet.ssrc)
        if dec is None:
            dec = self._decoders[packet.ssrc] = opus.Decoder()
        try:
            return dec.decode(payload, fec=False)
        except opus.OpusError:
            self.decode_errors += 1
            return None

    def _on_packet(self, packet) -> None:
        if packet.user_id is not None and packet.user_id != self.user_id:
            return
        pcm = self._decode(packet)
        if not pcm:
            return
        now = time.monotonic()
        rms = audioop.rms(pcm, 2)
        mono = audioop.tomono(pcm, 2, 0.5, 0.5)
        pcm16, self._rc_state = audioop.ratecv(mono, 2, 1, SAMPLE_RATE, 16_000, self._rc_state)
        if self.vad is not None:
            self._vbuf += pcm16
            win = self.vad.window_size_samples * 2
            while len(self._vbuf) >= win:
                chunk = array.array("h", bytes(self._vbuf[:win]))
                del self._vbuf[:win]
                floats = array.array("f", (x / 32768.0 for x in chunk))
                self._vad_prob = self.vad.process(floats)
            voiced = self._vad_prob >= VAD_THRESHOLD and rms >= 60
        else:
            voiced = rms >= VOICE_RMS
        with self._lock:
            self.total_packets += 1
            if self.keep_packet_log and len(self.packet_log) < 5000:
                self.packet_log.append({"t": round(now, 3), "rms": rms, "vad": round(self._vad_prob, 2), "seq": packet.sequence})
            if self._cur is None:
                if not voiced:
                    self._pre.append(pcm)
                    self._pre16.append(pcm16)
                    return
                self._cur = list(self._pre)
                self._cur16 = list(self._pre16)
                self._pre.clear()
                self._pre16.clear()
                self._started = now
                self._voiced_frames = 0
                self._utt_no += 1
            self._cur.append(pcm)
            self._cur16.append(pcm16)
            if voiced:
                self._last_voiced = now
                self._voiced_frames += 1
                self._voiced_upto = len(self._cur)
            self._maybe_close(now)

    # -- either thread -------------------------------------------------------------------------

    def _key(self) -> tuple[int, int, int]:
        return self._utt_no, self._voiced_frames, self.user_id

    def _maybe_close(self, now: float) -> None:
        if self._cur is None:
            return
        if now - self._last_voiced < self.end_silence and now - self._started < MAX_UTTERANCE:
            return
        self._close()

    def _close(self) -> None:
        if self._voiced_frames * FRAME_SECONDS >= MIN_VOICED:
            end = self._voiced_upto + TAIL_FRAMES
            self.utterances.put(
                Utterance(
                    b"".join(self._cur[:end]),
                    b"".join(self._cur16[:end]),
                    self._started,
                    self._last_voiced,
                    self._key(),
                    self.user_id,
                )
            )
        else:
            self.dropped_short += 1
        self._cur = None
        self._cur16 = []

    def poll(self) -> None:
        with self._lock:
            self._maybe_close(time.monotonic())

    def pause_snapshot(self) -> tuple[tuple[int, int, int], bytes] | None:
        """At a short pause after new speech, return (key, 16 kHz audio so far) once per pause."""
        with self._lock:
            if self._cur is None or self._voiced_frames * FRAME_SECONDS < MIN_VOICED:
                return None
            if time.monotonic() - self._last_voiced < PAUSE_CHECK:
                return None
            key = self._key()
            if self._checked == key:
                return None
            self._checked = key
            return key, b"".join(self._cur16[: self._voiced_upto + TAIL_FRAMES])

    def close_if(self, key: tuple[int, int, int]) -> bool:
        """End the current utterance now if no speech arrived since `key` was taken."""
        with self._lock:
            if self._cur is not None and self._key() == key:
                self._close()
                return True
            return False

    def barging_in(self, min_voiced: float = 0.4) -> bool:
        """The person is clearly talking right now: an open utterance with real speech, still going."""
        with self._lock:
            return (
                self._cur is not None
                and self._voiced_frames * FRAME_SECONDS >= min_voiced
                and time.monotonic() - self._last_voiced < 0.3
            )

    def silence(self, key=None) -> float:
        """Seconds since the last voiced frame of the open utterance (0 if none is open). `key`
        says whose, for a GroupListener; here there is only one speaker."""
        with self._lock:
            return time.monotonic() - self._last_voiced if self._cur is not None else 0.0

    def is_speaking(self) -> bool:
        """True while an utterance with real speech is open. A breath, click or background blip
        opens an utterance too, but shouldn't hold back a reply that is already transcribed."""
        with self._lock:
            if self._cur is None:
                return False
            if self._voiced_frames * FRAME_SECONDS >= MIN_VOICED:
                return True
            # Just started: count it only while voice is still coming in.
            return time.monotonic() - self._last_voiced < 0.35

    def drain(self) -> list[Utterance]:
        out = []
        while True:
            try:
                out.append(self.utterances.get_nowait())
            except queue.Empty:
                return out

    def stats(self) -> str:
        s = f"packets={self.total_packets} empty={self.empty_packets} undecodable={self.decode_errors}"
        if self.dropped_short:
            s += f" short_noises={self.dropped_short}"
        if self.callback_errors:
            s += f" callback_errors={self.callback_errors}"
        if self.stopped_error:
            s += f" receive_stopped={self.stopped_error}"
        return s


class GroupListener:
    """A group call: one Listener per person, so each utterance is known to be from one speaker
    even when they talk over each other. Discord sends everyone's audio apart and says whose it is;
    speech whose owner isn't known yet goes under user id 0."""

    def __init__(self, *, new_vad, ignore, end_silence: float = END_SILENCE):
        self._new_vad = new_vad
        self._ignore = ignore  # (user id) -> True for whoever is never listened to (the alt itself, muted people)
        self._end_silence = end_silence
        self._people: dict[int, Listener] = {}
        self.callback_errors = 0
        self.stopped_error: str | None = None

    @property
    def end_silence(self) -> float:
        return self._end_silence

    @end_silence.setter
    def end_silence(self, value: float) -> None:
        self._end_silence = value
        for one in self._all():
            one.end_silence = value

    attach = Listener.attach
    _after = Listener._after
    _on_packet_safe = Listener._on_packet_safe

    def _on_packet(self, packet) -> None:
        uid = packet.user_id or 0
        if self._ignore(uid):
            return
        one = self._people.get(uid)
        if one is None:
            one = Listener(uid, vad=self._new_vad(), end_silence=self._end_silence)
            self._people[uid] = one
        one._on_packet(packet)

    def _all(self) -> list[Listener]:
        return list(self._people.values())  # a copy: the receive thread adds people

    def poll(self) -> None:
        for one in self._all():
            one.poll()

    def pause_snapshot(self):
        """One person's pause per call; anyone else's comes on the next."""
        return next((snap for one in self._all() if (snap := one.pause_snapshot())), None)

    def close_if(self, key) -> bool:
        one = self._people.get(key[2])
        return one is not None and one.close_if(key)

    def silence(self, key) -> float:
        one = self._people.get(key[2])
        return one.silence() if one is not None else 0.0

    def barging_in(self) -> bool:
        return any(one.barging_in() for one in self._all())

    def is_speaking(self) -> bool:
        return any(one.is_speaking() for one in self._all())

    def drain(self) -> list[Utterance]:
        return sorted((u for one in self._all() for u in one.drain()), key=lambda u: u.ended)

    def stats(self) -> str:
        s = f"speakers={len(self._people)} packets={sum(one.total_packets for one in self._all())}"
        if self.callback_errors:
            s += f" callback_errors={self.callback_errors}"
        if self.stopped_error:
            s += f" receive_stopped={self.stopped_error}"
        return s


def pcm_to_wav(pcm: bytes) -> bytes:
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()
