"""Voice activity (Silero VAD) and end-of-turn detection (pipecat's Smart Turn v3).

Both are small ONNX models running on CPU. Silero says whether a 32 ms window has speech. Smart
Turn looks at the last 8 s of a turn at each short pause and says whether the speaker has
finished, so we can answer after ~0.2 s instead of waiting out a long silence timer.
"""

from __future__ import annotations

import logging
import os

import numpy as np

os.environ.setdefault("HF_HUB_OFFLINE", "1")

log = logging.getLogger("callme.turn")

SMART_TURN_REPO = "pipecat-ai/smart-turn-v3"
SMART_TURN_FILE = "smart-turn-v3.2-cpu.onnx"
SR = 16_000


def make_vad():
    """A Silero VAD instance for 16 kHz audio, or None if the package isn't installed."""
    try:
        from silero_vad_lite import SileroVAD

        return SileroVAD(SR)
    except Exception:
        log.warning("silero-vad-lite unavailable; using loudness to detect speech")
        return None


class SmartTurn:
    def __init__(self, path: str):
        import onnxruntime as ort
        from transformers import WhisperFeatureExtractor

        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads = 1
        so.intra_op_num_threads = 2
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(path, sess_options=so)
        self.features = WhisperFeatureExtractor(chunk_length=8)

    @classmethod
    def load(cls) -> SmartTurn | None:
        try:
            from huggingface_hub import hf_hub_download

            return cls(hf_hub_download(SMART_TURN_REPO, SMART_TURN_FILE, local_files_only=True))
        except Exception:
            log.warning("Smart Turn unavailable; ending turns on a silence timer only", exc_info=True)
            return None

    def complete_probability(self, audio16k: np.ndarray) -> float:
        """Probability that the speaker finished their turn. `audio16k`: mono float32 at 16 kHz."""
        n = 8 * SR
        a = audio16k[-n:]
        if len(a) < n:
            a = np.pad(a, (n - len(a), 0))  # the model was trained with padding at the start
        feats = self.features(
            a,
            sampling_rate=SR,
            return_tensors="np",
            padding="max_length",
            max_length=n,
            truncation=True,
            do_normalize=True,
        ).input_features.astype(np.float32)
        out = self.session.run(None, {"input_features": feats})
        return float(out[0].reshape(-1)[0])


def pcm16_to_float(pcm16: bytes) -> np.ndarray:
    return np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
