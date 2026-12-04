"""Voice-message helpers: waveform, duration, OGG encoding, payload. Synthetic PCM only: no models,
no Discord."""

import asyncio
import base64
import json
import shutil
import unittest
from unittest import mock

import discord
import numpy as np
from discord.enums import NetworkConnectionType
from discord.http import handle_message_parameters

from alo import voicemsg as V
from alo.common import BYTES_PER_SECOND


def tone(seconds: float, amp=None) -> bytes:
    """48 kHz stereo s16le sine; `amp` maps time (s) to amplitude 0-1."""
    t = np.arange(int(48_000 * seconds)) / 48_000
    a = np.sin(2 * np.pi * 220 * t) * (amp(t) if amp else 0.3)
    mono = (a * 32767).astype("<i2")
    return np.repeat(mono[:, None], 2, axis=1).tobytes()


def levels(pcm: bytes) -> list[int]:
    return list(base64.b64decode(V.waveform(pcm)))


class WaveformTest(unittest.TestCase):
    def test_length_follows_duration_and_is_capped_at_256(self):
        self.assertEqual(len(levels(tone(3))), 30)
        self.assertEqual(len(levels(tone(60))), 256)
        self.assertEqual(len(levels(tone(0.01))), 1)

    def test_values_are_bytes_scaled_to_the_loudest_window(self):
        ramp = levels(tone(4, amp=lambda t: t / 4))
        self.assertTrue(all(0 <= v <= 255 for v in ramp))
        self.assertEqual(max(ramp), 255)
        self.assertLess(ramp[0], 20)
        self.assertEqual(ramp, sorted(ramp))  # louder over time

    def test_silence_and_odd_lengths(self):
        self.assertEqual(set(levels(b"\x00" * BYTES_PER_SECOND)), {0})
        self.assertEqual(len(levels(tone(1) + b"\x01\x02\x03")), 10)  # a trailing partial frame is ignored
        with self.assertRaises(ValueError):
            V.waveform(b"\x01\x02")

    def test_duration(self):
        d = V.duration_secs(tone(2.5))
        self.assertIsInstance(d, float)
        self.assertAlmostEqual(d, 2.5)


class PayloadTest(unittest.TestCase):
    def test_attachment_carries_voice_metadata(self):
        with handle_message_parameters(
            file=V.VoiceFile(b"OggS", 1.25, "AAEC"),
            flags=discord.MessageFlags(voice=True),
            network_type=NetworkConnectionType.unknown,
        ) as params:
            payload = json.loads(params.multipart[0]["data"])
            self.assertEqual(params.multipart[1]["name"], "files[0]")
            self.assertEqual(params.multipart[1]["data"].read(), b"OggS")
        self.assertEqual(payload["flags"], 8192)
        self.assertEqual(
            payload["attachments"], [{"id": "0", "filename": "voice-message.ogg", "duration_secs": 1.25, "waveform": "AAEC"}]
        )


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class EncodeTest(unittest.TestCase):
    def test_encodes_mono_48k_ogg_opus(self):
        ogg = asyncio.run(V.to_ogg(tone(1)))
        self.assertTrue(ogg.startswith(b"OggS"))
        head = ogg[ogg.index(b"OpusHead"):]
        self.assertEqual(head[9], 1)  # channel count
        self.assertEqual(int.from_bytes(head[12:16], "little"), 48_000)  # input sample rate
        self.assertLess(len(ogg), 20_000)

    def test_ffmpeg_failure_raises(self):
        with mock.patch.object(V.shutil, "which", return_value="/usr/bin/false"):
            with self.assertRaises(RuntimeError):
                asyncio.run(V.to_ogg(tone(0.1)))


if __name__ == "__main__":
    unittest.main()
