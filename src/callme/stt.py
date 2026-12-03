"""Speech-to-text with local Whisper (mlx-whisper, large-v3-turbo from the Hugging Face cache).

Runs fully offline. The model is loaded on first use and stays loaded. All calls go through the
shared MLX worker thread (mlx_worker), which TTS uses too.
"""

from __future__ import annotations

import os
import re
import subprocess

from . import mlx_worker

os.environ.setdefault("HF_HUB_OFFLINE", "1")

MODEL = os.environ.get("CALLME_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")

# Subtitle credits Whisper invents from noise. Short real replies ("obrigado", "thank you") are not
# filtered: the loudness gate and the minimum-voiced-time check already drop pure noise.
_HALLUCINATIONS = {
    "legendas pela comunidade amara.org",
    "obrigado por assistir",
    "thanks for watching",
    "thank you for watching",
}


def _norm(text: str) -> str:
    return re.sub(r"[^\w\s.]", "", text.lower()).strip(" .")


class Transcriber:
    def __init__(self, model: str = MODEL):
        self.model = model
        self._loaded = False

    def _transcribe_array(self, audio, lang: str | None) -> tuple[str, str | None]:
        text, detected, _ = self._transcribe_scored(audio, lang)
        return text, detected

    def _transcribe_scored(self, audio, lang: str | None) -> tuple[str, str | None, float]:
        """(text, language, mean log-probability). Drops segments Whisper itself doubts."""
        import mlx_whisper

        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.model,
            language=lang,
            condition_on_previous_text=False,
            verbose=None,
        )
        self._loaded = True
        detected = result.get("language")
        kept = [
            seg
            for seg in result.get("segments") or []
            if seg.get("avg_logprob", 0) > -0.9
            and seg.get("compression_ratio", 0) < 2.4
            and seg.get("no_speech_prob", 0) < 0.6
        ]
        text = "".join(seg.get("text", "") for seg in kept).strip()
        score = sum(seg.get("avg_logprob", 0) for seg in kept) / len(kept) if kept else -9.0
        return text, detected, score

    def _pcm48_to_16k(self, pcm: bytes):
        import numpy as np
        from scipy.signal import resample_poly

        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        x = x.reshape(-1, 2).mean(axis=1)
        return resample_poly(x, 1, 3).astype(np.float32)

    def _file_to_16k(self, path: str):
        import numpy as np

        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
            check=True,
            capture_output=True,
        )
        return np.frombuffer(out.stdout, dtype=np.int16).astype(np.float32) / 32768.0

    def _run_pcm(self, pcm: bytes, lang: str | None) -> tuple[str, str | None]:
        text, detected = self._transcribe_array(self._pcm48_to_16k(pcm), lang)
        if _norm(text) in _HALLUCINATIONS:
            return "", detected
        return text, detected

    def _run_pcm16(self, pcm16: bytes, lang: str | None) -> tuple[str, str | None, float]:
        import numpy as np

        audio = np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
        text, detected, score = self._transcribe_scored(audio, lang)
        if _norm(text) in _HALLUCINATIONS:
            return "", detected, score
        return text, detected, score

    def _run_file(self, path: str, lang: str | None) -> tuple[str, str | None]:
        return self._transcribe_array(self._file_to_16k(path), lang)

    def _warm(self) -> None:
        import numpy as np

        if not self._loaded:
            self._transcribe_array(np.zeros(16_000, dtype=np.float32), "en")

    async def warm(self) -> None:
        await mlx_worker.run(self._warm)

    async def pcm(self, pcm: bytes, lang: str | None = None) -> tuple[str, str | None]:
        """48 kHz stereo s16le."""
        return await mlx_worker.run(self._run_pcm, pcm, lang)

    async def pcm16(self, pcm16: bytes, lang: str | None = None) -> tuple[str, str | None, float]:
        """16 kHz mono s16le -> (text, language, mean log-probability)."""
        return await mlx_worker.run(self._run_pcm16, pcm16, lang)

    async def file(self, path: str, lang: str | None = None) -> tuple[str, str | None]:
        return await mlx_worker.run(self._run_file, path, lang)
