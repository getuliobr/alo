"""Music in a call (`alo play`): find the audio, decode it with ffmpeg and stream it into the call.

Sources: a local file, a direct media URL (ffmpeg reads https itself), or a page such as a video
site, resolved with the `yt-dlp` CLI to a stream URL. Nothing is downloaded to disk: ffmpeg decodes
to 48 kHz stereo s16le a few seconds ahead of playback, into the same StreamPCM the voice uses.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from .common import BYTES_PER_SECOND, CHANNELS, SAMPLE_RATE
from .voice import StreamPCM

MAX_SECONDS = 600  # at most the first 10 minutes of anything
WALL_LIMIT = MAX_SECONDS + 60  # a stalled stream plays silence; end it anyway after this long
DEFAULT_VOLUME = 0.5  # quieter than the voice
BUFFER_BYTES = 4 * BYTES_PER_SECOND  # decode at most this far ahead (a whole song would be ~100 MB)
FIRST_AUDIO_TIMEOUT = 20.0  # PLAYING is printed only once ffmpeg has produced audio
MEDIA_EXTS = {
    ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac",
    ".mp4", ".m4v", ".webm", ".mkv", ".mov", ".m3u8",
}
_HTTP = re.compile(r"https?://", re.IGNORECASE)


@dataclass
class Source:
    input: str  # what ffmpeg reads: "file:/abs/path" or an http(s) URL
    title: str
    duration: float | None = None
    headers: dict[str, str] | None = None


def clean_title(title: str) -> str:
    """Titles come from file tags and web pages: one line, short, so they can't pose as other output."""
    title = " ".join(str(title).split())
    return title if len(title) <= 100 else title[:97] + "..."


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _tool(name: str) -> str | None:
    path = shutil.which(name) or f"/opt/homebrew/bin/{name}"
    return path if os.path.exists(path) else None


async def _run(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"{Path(cmd[0]).name} took over {timeout:.0f}s") from None
    return proc.returncode, out, err


def _last_line(err: bytes) -> str:
    lines = err.decode(errors="replace").strip().splitlines()
    return lines[-1][:300] if lines else "no details"


async def probe(source: str) -> tuple[float | None, str | None]:
    """(duration, title tag) of a file or URL; raises if ffprobe can't find audio in it."""
    ffprobe = _tool("ffprobe")
    if ffprobe is None:
        raise RuntimeError("ffprobe isn't installed (brew install ffmpeg)")
    code, out, err = await _run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:format_tags=title:stream=codec_type",
         "-of", "json", source],
        timeout=30,
    )
    if code != 0:
        raise RuntimeError(f"can't read it as audio: {_last_line(err)}")
    info = json.loads(out or b"{}")
    if not any(s.get("codec_type") == "audio" for s in info.get("streams") or []):
        raise RuntimeError("it has no audio")
    fmt = info.get("format") or {}
    try:
        duration = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None  # a live stream, say
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return duration, tags.get("title")


async def resolve(target: str) -> Source:
    """A local file, a direct media URL, or a page URL (through yt-dlp)."""
    target = target.strip()
    if _HTTP.match(target):
        path = urlparse(target).path
        if Path(path.lower()).suffix in MEDIA_EXTS:
            duration, title = await probe(target)
            return Source(target, clean_title(title or unquote(Path(path).name) or target), duration)
        return await _resolve_page(target)
    path = Path(target).expanduser()
    if not path.is_file():
        raise LookupError(f"no such file, and not an http(s) URL: {target}")
    source = f"file:{path.resolve()}"  # never read as an option or another protocol
    duration, title = await probe(source)
    return Source(source, clean_title(title or path.name), duration)


async def _resolve_page(url: str) -> Source:
    ytdlp = _tool("yt-dlp")
    error = "yt-dlp isn't installed (brew install yt-dlp)"
    if ytdlp is not None:
        code, out, err = await _run(
            [ytdlp, "--no-playlist", "--playlist-items", "1", "--no-warnings", "--socket-timeout", "20",
             "-f", "bestaudio/best", "-j", "--", url],
            timeout=90,
        )
        if code == 0 and out.strip():
            info = json.loads(out.splitlines()[0])
            stream = info.get("url") or ""
            if not _HTTP.match(stream):
                raise RuntimeError("yt-dlp found no direct audio stream for that page")
            headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
            duration = info.get("duration")
            return Source(stream, clean_title(info.get("title") or url), float(duration) if duration else None, headers)
        error = f"yt-dlp couldn't get audio from that page: {_last_line(err)}"
    try:  # maybe it's a direct stream after all (no file extension, e.g. a radio stream)
        duration, title = await probe(url)
    except RuntimeError:
        raise RuntimeError(error) from None
    return Source(url, clean_title(title or url), duration)


def decode_cmd(src: Source, volume: float) -> list[str]:
    cmd = [_tool("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error"]
    if _HTTP.match(src.input):  # http-only input options
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if src.headers:
            cmd += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in src.headers.items())]
    return cmd + [
        "-i", src.input, "-t", str(MAX_SECONDS), "-vn", "-af", f"volume={volume:.3f}",
        "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1",
    ]


class Player:
    """One track playing into a call. Stopping it only ends its own stream: it never calls
    vc.stop(), which could cut Claude's voice if that has already taken over."""

    def __init__(self, src: Source, volume: float = DEFAULT_VOLUME):
        self.src = src
        self.volume = volume
        self.stream = StreamPCM()
        self.proc: asyncio.subprocess.Process | None = None
        self.done: asyncio.Future | None = None
        self._feeder: asyncio.Task | None = None
        self._stderr: asyncio.Task | None = None
        self._err = b""

    @property
    def playing(self) -> bool:
        return self.done is not None and not self.done.done()

    async def start(self, vc) -> None:
        """Start ffmpeg, wait for its first audio (raises if none comes), then play into `vc`."""
        from discord.ext.native_voice import PCMMediaSource

        loop = asyncio.get_running_loop()
        self.proc = await asyncio.create_subprocess_exec(
            *decode_cmd(self.src, self.volume),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._stderr = asyncio.create_task(self._drain_stderr())
        try:
            first = await asyncio.wait_for(self.proc.stdout.read(65536), FIRST_AUDIO_TIMEOUT)
        except asyncio.TimeoutError:
            first = b""
        if not first:
            await self._kill()
            raise RuntimeError(f"no audio came out: {_last_line(self._err)}")
        # Never cut something else that's playing (a filler, Claude's voice): wait for it to finish.
        deadline = time.monotonic() + 15
        while vc.is_playing() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if vc.is_playing():
            await self._kill()
            raise RuntimeError("the call is busy playing something else (Claude's voice); try again after it")
        self.done = loop.create_future()

        def after(err):  # called on the voice thread
            loop.call_soon_threadsafe(lambda: self.done.done() or self.done.set_result(err))

        self.stream.feed(first)
        try:
            vc.play(PCMMediaSource(self.stream), after=after)
        except BaseException:
            self.done.set_result(None)
            await self._kill()
            raise
        self._feeder = asyncio.create_task(self._feed())

    async def _drain_stderr(self) -> None:
        while chunk := await self.proc.stderr.read(4096):
            self._err = (self._err + chunk)[-2000:]

    async def _feed(self) -> None:
        try:
            async with asyncio.timeout(WALL_LIMIT):
                while not self.done.done():
                    if self.stream.buffered() >= BUFFER_BYTES:
                        await asyncio.sleep(0.1)
                        continue
                    chunk = await self.proc.stdout.read(65536)
                    if not chunk:
                        break
                    self.stream.feed(chunk)
            self.stream.finish()  # plays out what's buffered, then ends
        except TimeoutError:
            self.stream.cut()
        finally:
            self.stream.finish()
            await self._kill()

    async def _kill(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        if self.proc is not None:
            await self.proc.wait()
        if self._stderr is not None:
            await asyncio.gather(self._stderr, return_exceptions=True)

    async def stop(self) -> bool:
        """End the track now. True if it was still playing."""
        was = self.playing
        if self._feeder is not None:  # first, so nothing is fed after the cut
            self._feeder.cancel()
            await asyncio.gather(self._feeder, return_exceptions=True)
        self.stream.cut()  # the source reads empty on its next 20 ms frame and ends itself
        if self.done is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.done), 1.0)
            except asyncio.TimeoutError:
                pass
        await self._kill()
        return was
