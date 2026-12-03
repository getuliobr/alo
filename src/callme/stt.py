"""Speech-to-text, offline, on MLX.

Engines:
- "parakeet" (default when downloaded): NVIDIA Parakeet TDT 0.6B v3 through parakeet-mlx. About
  0.1 s per turn, 25 European languages including Portuguese and English, with per-word
  confidence. It doesn't report the language, so that is guessed from the text.
- "whisper": Whisper large-v3-turbo through mlx-whisper. Slower (~0.75 s per turn), reports
  the language.

Pick with CALLME_STT=parakeet|whisper; otherwise the first one in the Hugging Face cache wins.
Models load on first use and stay loaded. Everything runs on the shared MLX worker thread
(mlx_worker), which TTS uses too.

Every result is (text, language or None, confidence 0-1).
"""

from __future__ import annotations

import math
import os
import re
import subprocess

from . import mlx_worker

os.environ.setdefault("HF_HUB_OFFLINE", "1")

WHISPER_MODEL = os.environ.get("CALLME_WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
PARAKEET_MODEL = os.environ.get("CALLME_PARAKEET_MODEL", "mlx-community/parakeet-tdt-0.6b-v3")
SR = 16_000

# Subtitle credits Whisper invents from noise.
_HALLUCINATIONS = {
    "legendas pela comunidade amara.org",
    "obrigado por assistir",
    "thanks for watching",
    "thank you for watching",
}

_PT_WORDS = set(
    "não nao que você voce eu é um uma de do da pra para tá ta isso sim tudo bem com por mas então entao "
    "meu minha ele ela a gente vai foi tem aqui agora oi olá ola obrigado valeu beleza né ne também "
    "tambem quando como onde porque pode fala falar ligar liga mensagem".split()
)
_EN_WORDS = set(
    "the you is are and what i to it that yes no can do okay ok this my me we for of in on with but so "
    "hello hi thanks thank please call message how when where why can't don't it's i'm".split()
)


# Spanish-only words: nothing that is also Portuguese (está, nada, vamos, porque, mira, sé...) or
# English (hay, soy, con), and no los/las/la/lo, which the tokenizer also pulls out of "vê-los".
_ES_WORDS = set(
    "gracias hola pero muy usted ustedes bueno buena buenos buenas qué cómo dónde cuándo cuál quién "
    "estoy voy eres el y tú también ahora entonces pues hoy ayer oye señor una es sí bien "
    "eso esto del hacer tengo tiene quiero puedo necesito llamar llamada mensaje muchas muchos ayuda "
    "gusta creo luego nosotros ellos aquí ahí".split()
)


def _norm(text: str) -> str:
    return re.sub(r"[^\w\s.]", "", text.lower()).strip(" .")


def guess_lang(text: str) -> str | None:
    """'pt', 'en', 'es' or None (can't tell), from common words and language-only letters.

    Spanish wins only on clear evidence: more Spanish-only signals than Portuguese and English
    ones together, and at least two of them unless the text is just a few words ("Gracias.").
    A call drops speech labelled with a language it doesn't expect, so short or ambiguous
    Portuguese ("Vamos lá", "Está bom") must come out None, never 'es'.
    """
    low = text.lower()
    words = re.findall(r"[\w']+", low)
    pt = sum(w in _PT_WORDS for w in words) + 2 * len(re.findall(r"[ãõçâêô]", low))
    en = sum(w in _EN_WORDS for w in words)
    es = sum(w in _ES_WORDS for w in words) + 2 * len(re.findall(r"[ñ¿¡]", low))
    if es > pt + en and (es >= 2 or len(words) <= 3):
        return "es"
    if pt == en or es >= max(pt, en):
        return None  # nothing to go on, or a tie
    return "pt" if pt > en else "en"


def _cached(repo: str) -> bool:
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(repo, local_files_only=True)
        return True
    except Exception:
        return False


def default_engine() -> str:
    env = os.environ.get("CALLME_STT")
    if env in ("parakeet", "whisper"):
        return env
    if _cached(PARAKEET_MODEL):
        return "parakeet"
    return "whisper"


class Transcriber:
    def __init__(self, engine: str | None = None):
        self.engine = engine or default_engine()
        self._parakeet = None
        self._loaded = False

    # -- engines ----------------------------------------------------------------------------------

    def _parakeet_model(self):
        if self._parakeet is None:
            from parakeet_mlx import from_pretrained

            self._parakeet = from_pretrained(PARAKEET_MODEL)
        return self._parakeet

    def _scored_parakeet(self, audio) -> tuple[str, str | None, float]:
        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel

        model = self._parakeet_model()
        self._loaded = True
        if len(audio) < SR // 10:
            return "", None, 0.0
        mel = get_logmel(mx.array(audio, dtype=mx.float32), model.preprocessor_config)  # float32: the FFT view breaks in bf16
        result = model.generate(mel)[0]
        tokens = result.tokens
        conf = sum(t.confidence for t in tokens) / len(tokens) if tokens else 0.0
        text = result.text.strip()
        return text, guess_lang(text), float(conf)

    def _scored_whisper(self, audio, lang: str | None) -> tuple[str, str | None, float]:
        import mlx_whisper

        result = mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=WHISPER_MODEL,
            language=lang,
            condition_on_previous_text=False,
            verbose=None,
        )
        self._loaded = True
        kept = [
            seg
            for seg in result.get("segments") or []
            if seg.get("avg_logprob", 0) > -0.9
            and seg.get("compression_ratio", 0) < 2.4
            and seg.get("no_speech_prob", 0) < 0.6
        ]
        text = "".join(seg.get("text", "") for seg in kept).strip()
        logp = sum(seg.get("avg_logprob", 0) for seg in kept) / len(kept) if kept else -9.0
        return text, result.get("language"), math.exp(logp)

    def _scored(self, audio, lang: str | None) -> tuple[str, str | None, float]:
        if self.engine == "parakeet":
            text, detected, conf = self._scored_parakeet(audio)
        else:
            text, detected, conf = self._scored_whisper(audio, lang)
        if _norm(text) in _HALLUCINATIONS:
            return "", detected, 0.0
        return text, detected, conf

    # -- audio formats --------------------------------------------------------------------------

    @staticmethod
    def _pcm48_to_16k(pcm: bytes):
        import numpy as np
        from scipy.signal import resample_poly

        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        x = x.reshape(-1, 2).mean(axis=1)
        return resample_poly(x, 1, 3).astype(np.float32)

    @staticmethod
    def _file_to_16k(path: str):
        import numpy as np

        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
            check=True,
            capture_output=True,
        )
        return np.frombuffer(out.stdout, dtype=np.int16).astype(np.float32) / 32768.0

    def _run_pcm(self, pcm: bytes, lang: str | None) -> tuple[str, str | None]:
        text, detected, _ = self._scored(self._pcm48_to_16k(pcm), lang)
        return text, detected

    def _run_pcm16(self, pcm16: bytes, lang: str | None) -> tuple[str, str | None, float]:
        import numpy as np

        audio = np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
        return self._scored(audio, lang)

    def _run_file(self, path: str, lang: str | None) -> tuple[str, str | None]:
        if self.engine == "parakeet":
            # Long voice messages: chunk so attention memory stays bounded.
            result = self._parakeet_model().transcribe(path, chunk_duration=120, overlap_duration=15)
            text = result.text.strip()
            return text, guess_lang(text)
        text, detected, _ = self._scored(self._file_to_16k(path), lang)
        return text, detected

    def _warm(self) -> None:
        import numpy as np

        if not self._loaded:
            self._scored(np.zeros(SR, dtype=np.float32), "en")

    # -- async API ------------------------------------------------------------------------------

    async def warm(self) -> None:
        await mlx_worker.run(self._warm)

    async def pcm(self, pcm: bytes, lang: str | None = None) -> tuple[str, str | None]:
        """48 kHz stereo s16le -> (text, language)."""
        return await mlx_worker.run(self._run_pcm, pcm, lang)

    async def pcm16(self, pcm16: bytes, lang: str | None = None) -> tuple[str, str | None, float]:
        """16 kHz mono s16le -> (text, language or None, confidence 0-1)."""
        return await mlx_worker.run(self._run_pcm16, pcm16, lang)

    async def file(self, path: str, lang: str | None = None) -> tuple[str, str | None]:
        return await mlx_worker.run(self._run_file, path, lang)
