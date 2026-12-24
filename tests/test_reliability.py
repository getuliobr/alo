"""Bugs found by the 2026-12-24 audit: startup, catch-up, `ask --to`, saved state."""
import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest import mock

from alo import common
from tests import test_daemon as T

D, ME = T.D, T.ME
setUpModule, tearDownModule = T.setUpModule, T.tearDownModule


class ReliabilityTest(T.DaemonTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in {"SOCK": self.tmp / "s", "CATCH_UP_RETRY": (0.01, 0.01)}.items():
            p = mock.patch.object(D, name, value)
            p.start()
            self.addCleanup(p.stop)

    def online(self, history):
        self.d.dm.history, self.d.dm.last_message_id = history, 0
        self.d.client = mock.Mock(relationships=[], user=SimpleNamespace(id=77, name="alt"))
        self.me.dm_channel = self.d.dm
        self.d.client.get_user.return_value = self.me
        self.d._state["last_seen"] = 100

    async def close(self):
        self.d.stopping.set()
        if self.d.server:
            self.d.server.close()

    async def test_socket_opens_when_the_catch_up_fails_and_nothing_is_skipped(self):
        fail = [True]

        async def history(**kw):
            if fail[0]:
                raise OSError("network down")
            for i in (101, 102):
                yield T.dm_msg(i, self.me, self.d.dm, f"m{i}")

        self.online(history)
        await self.d.on_ready()
        self.assertTrue(D.SOCK.exists() and self.d._ready_once)
        await self.d._ingest(T.dm_msg(200, self.me, self.d.dm, "live"))
        self.d._commit_msgs(list(self.d.inbox))()
        self.assertEqual(self.d._state["last_seen"], 100)  # a restart now would still read 101 and 102
        fail[0] = False
        await asyncio.sleep(0.1)
        self.assertEqual(self.ids(), [101, 102])
        self.d._commit_msgs(list(self.d.inbox))()
        self.assertEqual(self.d._state["last_seen"], 200)
        await self.close()

    async def test_a_startup_that_cannot_finish_stops_the_daemon(self):
        self.online(None)
        self.d.client.get_user.return_value = None
        self.d.client.fetch_user = mock.AsyncMock(side_effect=OSError("network down"))
        with mock.patch.object(D.log, "exception"):
            await self.d.on_ready()
        self.assertTrue(self.d.stopping.is_set())

    async def test_catch_up_reads_past_fifty(self):
        async def history(limit, after, oldest_first):
            for i in range(101, 101 + min(limit, 80)):
                yield T.dm_msg(i, self.me, self.d.dm, "x")

        self.online(history)
        await self.d._catch_up_dm()
        self.assertEqual(len(self.d.inbox), 80)

    async def test_ask_to_returns_the_image_once_even_with_events_open(self):
        friend = SimpleNamespace(id=5, name="zed")
        dm = SimpleNamespace(id=50, recipient=friend)
        self.d._target = mock.AsyncMock(return_value=(friend, dm))
        self.d._send = mock.AsyncMock(return_value=SimpleNamespace(id=1000))
        self.d._state["contacted"] = [5]

        async def slow_image(att, mid):
            await asyncio.sleep(0.1)
            return "[image saved to /x.png]"

        self.d._save_image = slow_image
        msgs = [T.dm_msg(1001, friend, dm, "look", [SimpleNamespace(filename="a.png")]), T.dm_msg(1002, friend, dm, "ok")]
        waits = iter(msgs)

        async def wait_for(event, check, timeout):
            m = next(waits, None)
            if m is None:
                raise asyncio.TimeoutError
            await self.d.on_message(m)

        self.d.client = mock.Mock(wait_for=wait_for, user=SimpleNamespace(id=77))
        writer = T.FakeWriter()
        writer.write = mock.Mock()
        stream = asyncio.create_task(self.d._stream_events(T.FakeReader(), writer))
        out, code, commit = await self.d._ask_other("?", 1, None, "zed")
        await asyncio.sleep(0.05)
        stream.cancel()
        self.assertEqual(code, D.OK)
        self.assertIn("look [image saved to /x.png]", out)
        self.assertIn("#1002: ok", out)
        streamed = b"".join(c.args[0] for c in writer.write.call_args_list)
        self.assertNotIn(b"CALLEE", streamed)
        commit()
        self.assertEqual(self.d.inbox, [])

    async def test_unreadable_state_is_kept_aside(self):
        D.STATE_FILE.write_text('{"muted": [1')
        with mock.patch.object(D.log, "exception"):
            self.assertEqual(self.make_daemon()._state, {})
        self.assertEqual((self.tmp / "state.json.bad").read_text(), '{"muted": [1')

    async def test_saving_a_voice_keeps_later_config_edits(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps({"pronounce": {"new": "niu"}}))
        self.d.speaker.set_voice = mock.Mock()
        with mock.patch.object(common, "CONFIG_FILE", path), mock.patch.object(common, "CONFIG_DIR", self.tmp):
            await self.d.cmd_voice("v", "pt", save=True)
        self.assertEqual(json.loads(path.read_text()), {"pronounce": {"new": "niu"}, "reverb_voices": {"pt": "v"}})

    async def test_the_cli_does_not_load_discord(self):
        code = "import sys, alo.client, alo.__main__; sys.exit('discord' in sys.modules or 'alo.daemon' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code]).returncode, 0)


# Only this file's tests: the inherited ones already run in test_daemon.
for _n in [n for n in dir(T.DaemonTest) if n.startswith("test_")]:
    setattr(ReliabilityTest, _n, None)
del _n
