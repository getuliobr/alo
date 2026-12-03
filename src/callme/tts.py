"""Text-to-speech. Returns 48 kHz stereo s16le PCM, ready for Discord.

Only engine today: macOS `say`. To switch engines (Reverb, Kokoro, ...), add a function that
returns PCM in the same format and select it in `synthesize`.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

from .common import BYTES_PER_SECOND, CHANNELS, SAMPLE_RATE, voice_for

_URL = re.compile(r"https?://\S+")
_MARKDOWN = re.compile(r"[`*_#>|~]+")


def clean_for_speech(text: str) -> str:
    text = _URL.sub(" link ", text)
    text = _MARKDOWN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _say(text: str, voice: str) -> bytes:
    with tempfile.TemporaryDirectory(prefix="callme-tts-") as tmp:
        aiff = Path(tmp) / "speech.aiff"
        subprocess.run(["say", "-v", voice, "-o", str(aiff), "--", text], check=True)
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(aiff), "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-"],
            check=True,
            capture_output=True,
        )
    return out.stdout


def synthesize(text: str, lang: str | None = None, cfg: dict | None = None) -> bytes:
    text = clean_for_speech(text)
    if not text:
        return b""
    pcm = _say(text, voice_for(lang, cfg))
    # A little silence at the end so the last word isn't clipped by the encoder.
    return pcm + b"\x00" * (BYTES_PER_SECOND // 4)
