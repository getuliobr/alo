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
    """Wait until the DAVE (end-to-end encryption) session can encrypt, so the first words aren't lost."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if getattr(vc._connection, "can_encrypt", False):
            return True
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


@dataclass
class Utterance:
    pcm: bytes
    started: float  # time.monotonic()
    ended: float


class Listener:
    """Receives the user's audio for the whole call and cuts it into utterances.

    Packet callbacks arrive on native-voice's receive thread; finished utterances go into a
    thread-safe queue. Call `poll()` regularly from the event loop so an utterance also closes
    when the user's client stops sending packets altogether.
    """

    def __init__(self, user_id: int, *, end_silence: float = END_SILENCE, keep_packet_log: bool = False):
        self.user_id = user_id
        self.end_silence = end_silence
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
        voiced = rms >= VOICE_RMS
        with self._lock:
            self.total_packets += 1
            if self.keep_packet_log and len(self.packet_log) < 5000:
                self.packet_log.append({"t": round(now, 3), "rms": rms, "seq": packet.sequence})
            if self._cur is None:
                if not voiced:
                    self._pre.append(pcm)
                    return
                self._cur = list(self._pre)
                self._pre.clear()
                self._started = now
                self._voiced_frames = 0
            self._cur.append(pcm)
            if voiced:
                self._last_voiced = now
                self._voiced_frames += 1
                self._voiced_upto = len(self._cur)
            self._maybe_close(now)

    # -- either thread -------------------------------------------------------------------------

    def _maybe_close(self, now: float) -> None:
        if self._cur is None:
            return
        if now - self._last_voiced < self.end_silence and now - self._started < MAX_UTTERANCE:
            return
        if self._voiced_frames * FRAME_SECONDS >= MIN_VOICED:
            pcm = b"".join(self._cur[: self._voiced_upto + TAIL_FRAMES])
            self.utterances.put(Utterance(pcm, self._started, self._last_voiced))
        else:
            self.dropped_short += 1
        self._cur = None

    def poll(self) -> None:
        with self._lock:
            self._maybe_close(time.monotonic())

    def is_speaking(self) -> bool:
        with self._lock:
            return self._cur is not None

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


def pcm_to_wav(pcm: bytes) -> bytes:
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()
