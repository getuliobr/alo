"""Text-to-speech. Produces 48 kHz stereo s16le PCM, ready for Discord.

Engines:
- "reverb" (default when its model is downloaded): Software Mansion's Reverb TTS on MLX, through
  mlx-audio. Natural voices, Portuguese and English, about 0.2-0.5 s per sentence.
- "say": macOS `say`. Always available; robotic.

Pick with "tts" in ~/.config/call-me/config.json. Reverb voices come from "reverb_voices"
({"pt": "pt_male_standard", "en": "en_male_narrator_1"} by default; any preset name from
software-mansion/Reverb-TTS voices/ that has been downloaded works). "pronounce" maps words to
how they should be spelled for the voice, e.g. {"Getulio": "Getúlio"}.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from .common import BYTES_PER_SECOND, CHANNELS, SAMPLE_RATE, voice_for

os.environ.setdefault("HF_HUB_OFFLINE", "1")

log = logging.getLogger("callme.tts")

REVERB_REPO = "nativ-community/Reverb-TTS-bf16"
REVERB_VOICES_REPO = "software-mansion/Reverb-TTS"
DEFAULT_REVERB_VOICES = {"pt": "pt_male_standard", "en": "en_male_narrator_1"}
# Custom presets (e.g. custom_pt_1.json): the repo's voices/ folder, then ~/.cache/call-me/voices.
LOCAL_VOICE_DIRS = [Path(__file__).resolve().parents[2] / "voices", Path.home() / ".cache" / "call-me" / "voices"]

_URL = re.compile(r"https?://\S+")
_MARKDOWN = re.compile(r"[`*_#>|~]+")
_SENTENCE = re.compile(r"(?<=[.!?…])\s+")


def clean_for_speech(text: str) -> str:
    text = _URL.sub(" link ", text)
    text = _MARKDOWN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def split_sentences(text: str, max_chars: int = 220) -> list[str]:
    """Sentence-sized pieces, so the first one can play while the rest are generated."""
    out: list[str] = []
    for sent in _SENTENCE.split(text):
        sent = sent.strip()
        while len(sent) > max_chars:
            cut = sent.rfind(",", 0, max_chars)
            cut = cut if cut > 40 else sent.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            out.append(sent[: cut + 1].strip())
            sent = sent[cut + 1 :].strip()
        if sent:
            out.append(sent)
    return out


def _lang2(lang: str | None) -> str:
    return "pt" if (lang or "").lower().startswith("pt") else "en"


# -- macOS say --------------------------------------------------------------------------------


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


# -- Reverb -------------------------------------------------------------------------------------


class Reverb:
    """Reverb TTS on MLX. Call only from the MLX worker thread (see mlx_worker)."""

    def __init__(self, voices: dict[str, str] | None = None):
        self.voice_names = {**DEFAULT_REVERB_VOICES, **(voices or {})}
        self.model = None
        self.prompts: dict[str, tuple] = {}
        self.verbalizers: dict[str, object] = {}

    @staticmethod
    def available() -> bool:
        try:
            from huggingface_hub import snapshot_download

            snapshot_download(REVERB_REPO, local_files_only=True)
            import mlx_audio  # noqa: F401

            return True
        except Exception:
            return False

    def load(self) -> None:
        if self.model is not None:
            return
        import mlx.core as mx
        from huggingface_hub import hf_hub_download
        from mlx_audio.tts.utils import load

        self.model = load(REVERB_REPO)
        for lang, name in self.voice_names.items():
            self.prompts[lang] = self._prompt(name)

    @staticmethod
    def _voice_file(name: str) -> Path:
        """A preset by path, by name in ~/.cache/call-me/voices, or by name in the upstream repo."""
        p = Path(name).expanduser()
        if p.suffix == ".json" and p.exists():
            return p
        for d in LOCAL_VOICE_DIRS:
            local = d / f"{name}.json"
            if local.exists():
                return local
        from huggingface_hub import hf_hub_download

        return Path(hf_hub_download(REVERB_VOICES_REPO, f"voices/{name}.json", local_files_only=True))

    def _prompt(self, name: str):
        import mlx.core as mx

        v = json.loads(self._voice_file(name).read_text())
        tokens = mx.array(v["codes"], dtype=mx.int32).reshape(8, v["frames"]).T
        return tokens, v["transcript"]

    def set_voice(self, lang: str, name: str) -> None:
        """Switch a language's voice. Run on the MLX worker thread."""
        self.load()
        self.prompts[lang] = self._prompt(name)
        self.voice_names[lang] = name

    def _verbalize(self, text: str, lang: str) -> str:
        try:
            from verbalis import Verbalizer

            vb = self.verbalizers.get(lang)
            if vb is None:
                vb = self.verbalizers[lang] = Verbalizer(lang)
            text = vb.process(text)
        except Exception:
            log.debug("verbalis failed; using raw text", exc_info=True)
        return " ".join(re.sub(r"[()\[\]{}]", "", text).split())

    def synth(self, text: str, lang: str) -> bytes:
        import numpy as np
        from scipy.signal import resample_poly

        self.load()
        lang = _lang2(lang)
        tokens, transcript = self.prompts.get(lang) or self.prompts["en"]
        result = next(
            self.model.generate(
                text=self._verbalize(text, lang),
                ref_tokens=tokens,
                ref_text=transcript,
                lang_code=lang,
            )
        )
        a = np.array(result.audio, dtype=np.float32).reshape(-1)
        a = a[:-4800] if len(a) > 9600 else a  # upstream trims the last 0.2 s (codec tail)
        a = np.clip(resample_poly(a, 2, 1), -1.0, 1.0)  # 24 kHz -> 48 kHz
        stereo = np.repeat((a * 32767).astype("<i2")[:, None], CHANNELS, axis=1)
        return stereo.tobytes()


# -- front end ----------------------------------------------------------------------------------


class Speaker:
    """Chooses the engine and turns text into PCM, sentence by sentence."""

    def __init__(self, cfg: dict | None = None):
        self.cfg = cfg or {}
        engine = self.cfg.get("tts")
        self.reverb: Reverb | None = None
        if engine in (None, "reverb") and Reverb.available():
            self.reverb = Reverb(self.cfg.get("reverb_voices"))
        elif engine == "reverb":
            log.warning("Reverb requested but its model isn't downloaded; using macOS say")
        self._lock = threading.Lock()
        self._failed = False

    @property
    def engine(self) -> str:
        return "reverb" if self.reverb and not self._failed else "say"

    def warm(self) -> None:
        if self.reverb and not self._failed:
            try:
                self.reverb.load()
                self.reverb.synth("Oi.", "pt")
            except Exception:
                log.exception("Reverb failed to load; falling back to macOS say")
                self._failed = True

    def set_voice(self, lang: str, name: str) -> None:
        if not self.reverb:
            raise RuntimeError("voices can only be switched with the Reverb engine")
        self.reverb.set_voice(_lang2(lang), name)

    def voice_names(self) -> dict[str, str]:
        return dict(self.reverb.voice_names) if self.reverb else {}

    def sentence(self, text: str, lang: str | None) -> bytes:
        """PCM for one sentence. Run on the MLX worker thread."""
        if self.reverb and not self._failed:
            try:
                return self.reverb.synth(text, lang or "en")
            except Exception:
                log.exception("Reverb failed; falling back to macOS say")
                self._failed = True
        return _say(text, voice_for(lang, self.cfg))

    def pieces(self, text: str) -> list[str]:
        text = clean_for_speech(text)
        for word, spoken in (self.cfg.get("pronounce") or {}).items():
            text = re.sub(rf"\b{re.escape(word)}\b", spoken, text, flags=re.IGNORECASE)
        return split_sentences(text)


def synthesize(text: str, lang: str | None = None, cfg: dict | None = None) -> bytes:
    """Whole text with macOS say, in one go (used by test-call)."""
    text = clean_for_speech(text)
    if not text:
        return b""
    return _say(text, voice_for(lang, cfg)) + b"\x00" * (BYTES_PER_SECOND // 4)
