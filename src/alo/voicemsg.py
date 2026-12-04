"""Discord voice messages: the native voice-note bubble with a waveform.

TTS PCM (48 kHz stereo s16le) is encoded to mono OGG Opus by ffmpeg, in memory (no temp files), and
sent the way discord.py-self sends any file: one multipart POST (payload_json + files[0]) through
its own HTTP client, so the headers, super properties and nonce are those of a normal send. What
makes it a voice message is the IS_VOICE_MESSAGE flag (8192) plus `duration_secs` and `waveform` on
the single attachment.
"""

from __future__ import annotations

import asyncio
import base64
import io
import shutil

import discord
from discord.enums import NetworkConnectionType
from discord.http import handle_message_parameters
from discord.utils import MISSING

from .common import BYTES_PER_SECOND, CHANNELS, SAMPLE_RATE

FILENAME = "voice-message.ogg"  # the name Discord's own clients give them
WAVEFORM_MAX = 256  # Discord takes at most 256 amplitude bytes
WAVEFORM_PER_SECOND = 10
BITRATE = "48k"


def duration_secs(pcm: bytes) -> float:
    return round(len(pcm) / BYTES_PER_SECOND, 3)


def waveform(pcm: bytes) -> str:
    """Base64 of up to 256 bytes (0-255), about 10 per second: the RMS of even windows, scaled so the
    loudest is 255 (speech's raw RMS is a few percent of full scale and would draw a flat line)."""
    import numpy as np

    frame = 2 * CHANNELS
    pcm = pcm[: len(pcm) - len(pcm) % frame]
    mono = np.frombuffer(pcm, dtype="<i2").reshape(-1, CHANNELS).astype(np.float32).mean(axis=1)
    if mono.size == 0:
        raise ValueError("no audio")
    n = min(WAVEFORM_MAX, mono.size, max(1, round(mono.size / SAMPLE_RATE * WAVEFORM_PER_SECOND)))
    rms = np.array([np.sqrt(np.mean(w * w)) for w in np.array_split(mono, n)])
    peak = rms.max()
    levels = np.round(rms / peak * 255) if peak > 0 else np.zeros(n)
    return base64.b64encode(levels.astype(np.uint8).tobytes()).decode("ascii")


async def to_ogg(pcm: bytes) -> bytes:
    """Mono 48 kHz OGG Opus (voip), piped through ffmpeg in a subprocess."""
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
        "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", BITRATE, "-application", "voip", "-f", "ogg", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(pcm)
    if proc.returncode != 0 or not out.startswith(b"OggS"):
        detail = err.decode(errors="replace").strip()[-300:] or f"exit code {proc.returncode}"
        raise RuntimeError(f"ffmpeg couldn't encode the voice message: {detail}")
    return out


class VoiceFile(discord.File):
    """A discord.File whose attachment entry in payload_json carries the voice-message metadata."""

    __slots__ = ("duration_secs", "waveform")

    def __init__(self, ogg: bytes, duration: float, wave: str):
        super().__init__(io.BytesIO(ogg), filename=FILENAME)
        self.duration_secs = duration
        self.waveform = wave

    def to_dict(self, index: int) -> dict:
        payload = super().to_dict(index)
        payload["duration_secs"] = self.duration_secs
        payload["waveform"] = self.waveform
        return payload


async def send(client: discord.Client, channel, ogg: bytes, pcm: bytes, reference: dict | None = None) -> dict:
    """Post OGG as a voice message in `channel`. Built like abc.Messageable.send builds a file send,
    with the voice flag added and no text (Discord refuses voice messages with content)."""
    state = client._connection
    with handle_message_parameters(
        file=VoiceFile(ogg, duration_secs(pcm), waveform(pcm)),
        flags=discord.MessageFlags(voice=True),
        message_reference=reference or MISSING,
        previous_allowed_mentions=state.allowed_mentions,
        network_type=NetworkConnectionType.unknown,
    ) as params:
        return await client.http.send_message(channel.id, params=params)
