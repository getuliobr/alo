"""Group calls: each person is heard apart, labelled, and never mistaken for a private USER line."""
import unittest
from types import SimpleNamespace
from unittest import mock

from alo import voice as V
from tests import test_groups as G

D, ME, ALT = G.D, G.ME, G.ALT
setUpModule, tearDownModule = G.setUpModule, G.tearDownModule
LOUD, QUIET = V.beep(440, 0.02, 0.5), bytes(3840)


class GroupListenerTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        p = mock.patch.object(V.time, "monotonic", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)
        self.ignored = {ALT}
        self.gl = V.GroupListener(new_vad=lambda: None, ignore=lambda: self.ignored)

    def frames(self, n, **by_uid):
        for _ in range(n):
            self.now += 0.02
            for uid, pcm in by_uid.items():
                self.gl._on_packet_safe(SimpleNamespace(
                    user_id=int(uid[1:]) or None, ssrc=int(uid[1:]), codec="pcm", payload=pcm, sequence=0))

    def test_two_people_at_once_are_two_utterances(self):
        self.frames(50, u1=LOUD, u2=LOUD)
        self.assertTrue(self.gl.is_speaking() and self.gl.barging_in())
        self.frames(100, u1=QUIET, u2=LOUD)
        self.gl.poll()
        self.assertEqual([u.user_id for u in self.gl.drain()], [1])  # 2 is still talking
        self.assertTrue(self.gl.is_speaking())
        self.frames(100, u2=QUIET)
        self.assertEqual([u.user_id for u in self.gl.drain()], [2])
        self.assertEqual(self.gl.callback_errors, 0)

    def test_closing_one_turn_leaves_the_other_open(self):
        self.frames(50, u1=LOUD, u2=LOUD)
        self.frames(15, u1=QUIET, u2=LOUD)
        key, _ = self.gl.pause_snapshot()
        self.assertEqual(key[2], 1)
        self.assertAlmostEqual(self.gl.silence(key), 0.3, places=2)
        self.assertTrue(self.gl.close_if(key))
        self.assertEqual([u.user_id for u in self.gl.drain()], [1])
        self.assertTrue(self.gl.is_speaking())

    def test_ignored_people_and_unknown_speakers(self):
        self.ignored.add(2)
        self.frames(50, u77=LOUD, u2=LOUD, u0=LOUD)
        self.frames(100, u0=QUIET)
        self.assertEqual([u.user_id for u in self.gl.drain()], [0])


class GroupCallTest(G.GroupTest):

    def call(self):
        self.group.call = SimpleNamespace(members=[self.me, self.zed, self.alt])
        c = D.Call(self.group, 0, mock.Mock(), mock.Mock(), "Devs")
        c.user_uid = ME
        c.listener.is_speaking.return_value = False
        return c

    async def test_lines_are_labelled_and_in_speaking_order(self):
        c = self.call()
        c.heard = [D.Heard("second", "pt", 2, 3, 5), D.Heard("first", "pt", 1, 4, ME), D.Heard("who", None, 5, 6, 0)]
        text, n = self.d._format_heard(c, None)
        self.assertEqual(text.splitlines(), [
            'GROUP "Devs" [500] USER [pt]: first', 'GROUP "Devs" [500] MEMBER zed [pt]: second', 'GROUP "Devs" [500] MEMBER (unknown speaker): who'])
        self.assertEqual(n, 3)

    async def test_reply_comes_back_even_if_someone_never_stops_talking(self):
        c = self.call()
        c.listener.is_speaking.return_value = True
        now = D.time.monotonic()
        c.heard = [D.Heard("hi", "pt", now - 8, now - 7, 5)]
        out, code, _ = await self.d._collect_reply(c, now - 10, 30)
        self.assertEqual((out, code), ('GROUP "Devs" [500] MEMBER zed [pt]: hi', D.OK))

    async def test_call_goes_on_until_only_the_alt_is_left(self):
        c = self.call()
        self.assertTrue(self.d._someone_there(c))
        self.group.call.members = [self.alt]
        self.assertFalse(self.d._someone_there(c))
        self.group.call = None
        self.assertFalse(self.d._someone_there(c))

    async def test_never_starts_a_call(self):
        await self.follow()
        self.group.call, self.group.connect = None, mock.AsyncMock()
        out, code, _ = await self.d.cmd_call("oi", group="500")
        self.assertEqual(code, D.NO_ANSWER, out)
        self.group.connect.assert_not_awaited()

    async def test_joins_without_ringing(self):
        await self.follow()
        self.call()
        self.d.client.voice_clients = []
        vc = mock.Mock(is_connected=lambda: True, disconnect=mock.AsyncMock())
        self.group.connect = mock.AsyncMock(return_value=vc)
        with mock.patch.object(D, "wait_encrypted", mock.AsyncMock(return_value=True)), \
                mock.patch.object(self.d, "_prepare_opening", mock.AsyncMock(return_value=b"")), \
                mock.patch.object(self.d, "_speak", mock.AsyncMock(return_value=True)):
            out, code, _ = await self.d.cmd_call("oi", wait=0, group="500")
        self.assertTrue(out.startswith("JOINED ") and "in the call: me, zed)" in out, out)
        self.assertIs(self.group.connect.await_args.kwargs["ring"], False)
        self.assertIsInstance(self.d.call.listener, V.GroupListener)


# Only this file's tests: the inherited ones already run in test_groups.
for _n in [n for n in dir(G.GroupTest) if n.startswith("test_")]:
    setattr(GroupCallTest, _n, None)
del _n
