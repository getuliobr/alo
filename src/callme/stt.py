"""Speech-to-text with local Whisper (mlx-whisper, large-v3-turbo from the Hugging Face cache).

Runs fully offline. The model is loaded on first use and stays loaded. All calls go through one
worker thread so MLX always runs on the same thread.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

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
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        self._loaded = False

    def _transcribe_array(self, audio, lang: str | None) -> tuple[str, str | None]:
        import mlx_whisper

        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.model,
            language=lang,
            condition_on_previous_text=False,
            verbose=None,
        )
        self._loaded = True
        text = (result.get("text") or "").strip()
        return text, result.get("language")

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

    def _run_file(self, path: str, lang: str | None) -> tuple[str, str | None]:
        return self._transcribe_array(self._file_to_16k(path), lang)

    def _warm(self) -> None:
        import numpy as np

        if not self._loaded:
            self._transcribe_array(np.zeros(16_000, dtype=np.float32), "en")

    async def warm(self) -> None:
        await asyncio.get_running_loop().run_in_executor(self._pool, self._warm)

    async def pcm(self, pcm: bytes, lang: str | None = None) -> tuple[str, str | None]:
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._run_pcm, pcm, lang)

    async def file(self, path: str, lang: str | None = None) -> tuple[str, str | None]:
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._run_file, path, lang)
