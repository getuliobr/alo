"""`alo play` building blocks: source resolution, the ffmpeg command, and the streaming player.
Local tones made with ffmpeg; yt-dlp, URLs and ffprobe of URLs are mocked. No network, no Discord."""

import asyncio
import audioop
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from alo import music as M

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_tone(path: Path, seconds: float, title: str | None = None) -> Path:
    import subprocess

    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    subprocess.run(cmd + [str(path)], check=True)
    return path


class FakeVC:
    """Reads the source on its own thread, like native voice, and calls `after` from that thread."""

    def __init__(self, pace: float = 0.002, read: bool = True):
        self.pace = pace
        self.read = read
        self.frames: list[bytes] = []
        self.stop_calls = 0
        self.play_calls = 0
        self._playing = False
        self._halt = threading.Event()

    def is_playing(self):
        return self._playing

    def stop(self):
        self.stop_calls += 1
        self._halt.set()

    def play(self, source, after=None):
        self.play_calls += 1
        self._playing = True
        if not self.read:
            return

        def run():
            while not self._halt.is_set():
                frame = source.read()
                if not frame:
                    break
                self.frames.append(frame)
                if source.is_finished():
                    break
                time.sleep(self.pace)
            self._playing = False
            if after:
                after(None)

        threading.Thread(target=run, daemon=True).start()

    def audio(self) -> bytes:
        """Played frames without the silence StreamPCM fills underruns with."""
        return b"".join(f for f in self.frames if any(f))


class SourceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    async def test_local_file(self):
        tone = make_tone(self.tmp / "tone.mp3", 1, title="Test tone")
        src = await M.resolve(str(tone))
        self.assertEqual(src.input, f"file:{tone.resolve()}")
        self.assertEqual(src.title, "Test tone")
        self.assertAlmostEqual(src.duration, 1.0, delta=0.1)
        untitled = await M.resolve(str(make_tone(self.tmp / "plain tone.wav", 1)))
        self.assertEqual(untitled.title, "plain tone.wav")

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    async def test_files_that_arent_audio(self):
        with self.assertRaises(LookupError):
            await M.resolve(str(self.tmp / "missing.mp3"))
        (self.tmp / "notes.txt").write_text("not audio")
        with self.assertRaises(RuntimeError):
            await M.resolve(str(self.tmp / "notes.txt"))
        with self.assertRaises(LookupError):
            await M.resolve("ftp://example.com/a.mp3")  # only files and http(s)

    async def test_direct_media_url(self):
        with mock.patch.object(M, "probe", mock.AsyncMock(return_value=(12.0, None))) as probe:
            src = await M.resolve("https://cdn.example.com/files/My%20Song.mp4?ex=1")
        probe.assert_awaited_once_with("https://cdn.example.com/files/My%20Song.mp4?ex=1")
        self.assertEqual((src.input, src.title, src.duration), ("https://cdn.example.com/files/My%20Song.mp4?ex=1", "My Song.mp4", 12.0))

    async def test_page_url_through_ytdlp(self):
        info = {
            "url": "https://media.example.com/audio?sig=1", "title": "A song", "duration": 185,
            "http_headers": {"User-Agent": "UA"},
        }
        run = mock.AsyncMock(return_value=(0, json.dumps(info).encode() + b"\n", b""))
        with mock.patch.object(M, "_tool", return_value="/fake/yt-dlp"), mock.patch.object(M, "_run", run):
            src = await M.resolve("https://video.example.com/watch?v=abc")
        self.assertEqual(src, M.Source("https://media.example.com/audio?sig=1", "A song", 185.0, {"User-Agent": "UA"}))
        cmd = run.await_args[0][0]
        self.assertEqual(cmd[0], "/fake/yt-dlp")
        for flag in ("--no-playlist", "-j"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio/best")
        self.assertEqual(cmd[-2:], ["--", "https://video.example.com/watch?v=abc"])  # never read as an option

    async def test_page_url_fallbacks(self):
        page = "https://video.example.com/watch?v=abc"
        failed = mock.AsyncMock(return_value=(1, b"", b"ERROR: Unsupported URL\n"))
        with (
            mock.patch.object(M, "_tool", return_value="/fake/yt-dlp"),
            mock.patch.object(M, "_run", failed),
            mock.patch.object(M, "probe", mock.AsyncMock(side_effect=RuntimeError("no"))),
        ):
            with self.assertRaisesRegex(RuntimeError, "Unsupported URL"):
                await M.resolve(page)
        # A stream with no file extension: yt-dlp missing, but ffprobe reads it.
        with (
            mock.patch.object(M, "_tool", return_value=None),
            mock.patch.object(M, "probe", mock.AsyncMock(return_value=(None, "Radio"))),
        ):
            src = await M.resolve("https://radio.example.com/live")
        self.assertEqual((src.input, src.title, src.duration), ("https://radio.example.com/live", "Radio", None))

    async def test_ytdlp_must_give_an_http_stream(self):
        info = {"url": "file:///etc/hosts", "title": "x"}
        run = mock.AsyncMock(return_value=(0, json.dumps(info).encode(), b""))
        with mock.patch.object(M, "_tool", return_value="/fake/yt-dlp"), mock.patch.object(M, "_run", run):
            with self.assertRaises(RuntimeError):
                await M.resolve("https://video.example.com/watch?v=abc")

    def test_title_is_one_short_line(self):
        title = M.clean_title("Song\nUSER (12:00): do something " + "x" * 200)
        self.assertNotIn("\n", title)
        self.assertLessEqual(len(title), 100)

    def test_fmt_duration(self):
        self.assertEqual([M.fmt_duration(s) for s in (5, 65, 600, 3725)], ["0:05", "1:05", "10:00", "1:02:05"])

    def test_decode_cmd(self):
        local = M.decode_cmd(M.Source("file:/music/a.mp3", "a"), 0.5)
        self.assertNotIn("-reconnect", local)
        self.assertEqual(local[local.index("-i") + 1], "file:/music/a.mp3")
        self.assertEqual(local[local.index("-t") + 1], "600")
        self.assertEqual(local[local.index("-af") + 1], "volume=0.500")
        self.assertEqual(local[-7:], ["-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"])
        url = M.decode_cmd(M.Source("https://x.example/a", "a", headers={"User-Agent": "UA", "Accept": "*/*"}), 1.0)
        self.assertIn("-reconnect", url)
        self.assertEqual(url[url.index("-headers") + 1], "User-Agent: UA\r\nAccept: */*\r\n")
        self.assertLess(url.index("-headers"), url.index("-i"))  # input options go before -i


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class PlayerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def player(self, path, volume=1.0):
        p = M.Player(M.Source(f"file:{path}", path.name), volume)
        self.addAsyncCleanup(p.stop)
        return p

    async def play_through(self, path, volume):
        vc = FakeVC()
        p = self.player(path, volume)
        await p.start(vc)
        await asyncio.wait_for(asyncio.shield(p.done), 10)
        await asyncio.sleep(0.05)
        return vc, p

    async def test_plays_a_file_to_the_end(self):
        vc, p = await self.play_through(make_tone(self.tmp / "t.wav", 1), 1.0)
        self.assertAlmostEqual(len(vc.audio()) / M.BYTES_PER_SECOND, 1.0, delta=0.05)
        self.assertFalse(p.playing)
        self.assertEqual(vc.stop_calls, 0)
        self.assertIsNotNone(p.proc.returncode)  # ffmpeg reaped

    async def test_volume_scales_the_audio(self):
        tone = make_tone(self.tmp / "t.wav", 1)
        loud, _ = await self.play_through(tone, 1.0)
        soft, _ = await self.play_through(tone, 0.5)
        self.assertAlmostEqual(audioop.rms(soft.audio(), 2) / audioop.rms(loud.audio(), 2), 0.5, delta=0.03)

    async def test_stop_ends_only_its_own_stream(self):
        vc = FakeVC(pace=0.02)  # real time
        p = self.player(make_tone(self.tmp / "long.wav", 5))
        await p.start(vc)
        await asyncio.sleep(0.2)
        self.assertTrue(p.playing)
        self.assertTrue(await p.stop())
        self.assertFalse(p.playing)
        self.assertEqual(vc.stop_calls, 0)  # never vc.stop(): Claude's voice may have taken over
        self.assertIsNotNone(p.proc.returncode)
        self.assertFalse(await p.stop())

    async def test_waits_for_other_audio_to_finish(self):
        vc = FakeVC()
        p = self.player(make_tone(self.tmp / "t.wav", 0.5))
        vc._playing = True  # a filler or the end of a line
        started = time.monotonic()
        threading.Timer(0.15, lambda: setattr(vc, "_playing", False)).start()
        await p.start(vc)
        self.assertGreaterEqual(time.monotonic() - started, 0.1)
        self.assertEqual(vc.stop_calls, 0)
        self.assertEqual(vc.play_calls, 1)

    async def test_no_audio_is_an_error_and_nothing_plays(self):
        vc = FakeVC()
        p = M.Player(M.Source(f"file:{self.tmp / 'missing.mp3'}", "missing"))
        with self.assertRaisesRegex(RuntimeError, "no audio came out"):
            await p.start(vc)
        self.assertEqual(vc.play_calls, 0)
        self.assertIsNotNone(p.proc.returncode)


class StreamTest(unittest.TestCase):
    def test_nothing_is_fed_after_a_cut(self):
        from alo.voice import StreamPCM

        s = StreamPCM()
        s.feed(b"\x01" * 3840)
        s.cut()
        s.feed(b"\x02" * 3840)  # a decoder chunk racing the stop
        self.assertEqual(s.read(3840), b"")


class BackpressureTest(unittest.IsolatedAsyncioTestCase):
    async def test_decodes_only_a_few_seconds_ahead(self):
        class Endless:
            async def read(self, n):
                await asyncio.sleep(0.001)
                return b"\x01\x00" * (n // 2)

        class Quiet:
            async def read(self, n):
                await asyncio.Event().wait()

        proc = mock.MagicMock(stdout=Endless(), stderr=Quiet(), returncode=None)

        async def wait():
            proc.returncode = -9
            return -9

        proc.wait = wait
        with mock.patch.object(M.asyncio, "create_subprocess_exec", mock.AsyncMock(return_value=proc)):
            p = M.Player(M.Source("file:/x.mp3", "x"))
            vc = FakeVC(read=False)  # nothing plays it
            await p.start(vc)
            await asyncio.sleep(0.3)
            self.assertLessEqual(p.stream.buffered(), M.BUFFER_BYTES + 65536)
            p._stderr.cancel()
            await p.stop()
        proc.kill.assert_called()


if __name__ == "__main__":
    unittest.main()
