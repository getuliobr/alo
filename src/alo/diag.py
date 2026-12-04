"""Receive-path diagnostics: a VoiceClient that records each audio packet before and after DAVE decryption."""

from __future__ import annotations

import logging
import threading
import time

from discord.ext.native_voice import MediaPacket, VoiceClient
from discord.ext.native_voice.dave import _looks_like_dave_protocol_frame

from .common import STATE_DIR

MAX_ROWS = 600


def enable_debug_log() -> str:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / "native-voice-debug.log"
    h = logging.FileHandler(path, mode="w")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for name in ("discord.ext.native_voice", "discord.voice_state", "discord.gateway"):
        lg = logging.getLogger(name)
        lg.setLevel(logging.DEBUG)
        lg.addHandler(h)
        lg.propagate = False
    return str(path)


class DiagVoiceClient(VoiceClient):
    rows: list[dict] = []
    dave_states: list[dict] = []
    _lock = threading.Lock()
    _last_state = 0.0

    def _dave_state(self) -> dict:
        conn = self._connection
        s = getattr(conn, "dave_session", None)
        out = {"t": round(time.monotonic(), 3), "can_encrypt": getattr(conn, "can_encrypt", None)}
        for attr in ("dave_protocol_version", "dave_version"):
            if hasattr(conn, attr):
                out[attr] = getattr(conn, attr)
        if s is None:
            out["session"] = None
            return out
        out["session"] = repr(s)[:200]
        for attr in ("ready", "status", "epoch", "protocol_version", "voice_privacy_code"):
            try:
                v = getattr(s, attr)
                out[attr] = str(v)
            except Exception as e:
                out[attr] = f"!{type(e).__name__}"
        try:
            ids = list(s.get_user_ids())
            out["user_ids"] = [str(i) for i in ids]
            out["passthrough"] = {str(i): bool(s.can_passthrough(i)) for i in ids}
        except Exception as e:
            out["user_ids"] = f"!{type(e).__name__}: {e}"
        return out

    def _decode_decoded_media_packet(self, decoded, *, raw, received_at):
        in_payload = decoded.payload
        err = None
        try:
            result = super()._decode_decoded_media_packet(decoded, raw=raw, received_at=received_at)
        except Exception as e:  # pragma: no cover - diagnostics only
            err = repr(e)
            result = None
        now = time.monotonic()
        with self._lock:
            if now - DiagVoiceClient._last_state > 1.0:
                DiagVoiceClient._last_state = now
                DiagVoiceClient.dave_states.append(self._dave_state())
            if len(DiagVoiceClient.rows) < MAX_ROWS:
                row = {
                    "t": round(now, 3),
                    "pt": decoded.payload_type,
                    "ssrc": decoded.ssrc,
                    "seq": decoded.sequence,
                    "padded": decoded.padded,
                    "ext": decoded.extended,
                    "ext_len": len(decoded.extension_payload or b""),
                    "in_len": len(in_payload),
                    "in_head": in_payload[:4].hex(),
                    "in_tail": in_payload[-3:].hex(),
                    "looks_dave": _looks_like_dave_protocol_frame(in_payload),
                    "user": self._connection.ssrc_user_ids.get(decoded.ssrc),
                }
                if err:
                    row["error"] = err
                if isinstance(result, MediaPacket):
                    row["out_len"] = len(result.payload)
                    row["out_head"] = result.payload[:4].hex()
                    row["media"] = result.media_type
                elif result is None:
                    row["out"] = None
                else:
                    row["out"] = f"list[{len(result)}]"
                DiagVoiceClient.rows.append(row)
        return result
