"""Shared bits: config on disk, Opus loading, text-to-speech."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path


def env(name: str, default: str | None = None) -> str | None:
    """Environment setting `name`: ALO_<name>, else the old CALLME_<name>, else `default`."""
    for prefix in ("ALO_", "CALLME_"):
        value = os.environ.get(prefix + name)
        if value:
            return value
    return default


def _data_dir(name: str, new: Path, old: Path) -> Path:
    """ALO_<name> / CALLME_<name> if set; else `new`, unless only the pre-rename `old` dir exists."""
    override = env(name)
    if override:
        return Path(override)
    if not new.exists() and old.exists():
        return old
    return new


CONFIG_DIR = _data_dir("CONFIG_DIR", Path.home() / ".config" / "alo", Path.home() / ".config" / "call-me")
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_DIR = _data_dir("STATE_DIR", Path.home() / ".cache" / "alo", Path.home() / ".cache" / "call-me")

OPUS_PATHS = ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib")

# 48 kHz, stereo, signed 16-bit little endian: what Discord's Opus encoder takes and decodes to.
SAMPLE_RATE = 48_000
CHANNELS = 2
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * 2

DEFAULT_VOICES = {"en": "Samantha", "pt": "Luciana"}

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{18,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{20,}$")

SOCK = STATE_DIR / "daemon.sock"  # here, not in daemon.py: the CLI needs them without loading Discord
LOG = STATE_DIR / "daemon.log"


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    return json.loads(CONFIG_FILE.read_text())


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    tmp = CONFIG_FILE.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_FILE)


def require_config() -> dict:
    cfg = load_config()
    if not cfg.get("token") or not cfg.get("user_id"):
        raise SystemExit("alo is not set up yet. Run: alo setup")
    return cfg


def load_opus() -> None:
    import discord.opus as opus

    if opus.is_loaded():
        return
    for path in OPUS_PATHS:
        if Path(path).exists():
            opus.load_opus(path)
            return
    raise SystemExit("libopus not found. Install it with: brew install opus")


def quiet_logging(debug: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def voice_for(lang: str | None, cfg: dict | None = None) -> str:
    cfg = cfg or {}
    voices = {**DEFAULT_VOICES, **cfg.get("voices", {})}
    return voices.get((lang or cfg.get("lang") or "en")[:2], voices["en"])
