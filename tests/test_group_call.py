"""Group calls: each person is heard apart, labelled, and never mistaken for a private USER line."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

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
        self.gl = V.GroupListener(new_vad=lambda: None, ignore=lambda uid: uid in self.ignored)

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
        self.group.call = SimpleNamespace(members=[self.me, self.zed, self.alt], voice_state_for=lambda u: None)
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
        self.group.call = SimpleNamespace(members=[self.alt], voice_state_for=lambda u: None)
        self.assertEqual((await self.d.cmd_call("oi", group="500"))[1], D.NO_ANSWER)  # only the alt is there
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
        self.assertTrue(out.startswith("JOINED ") and "in the call: USER me, MEMBER zed)" in out, out)
        self.assertIs(self.group.connect.await_args.kwargs["ring"], False)
        self.assertIsInstance(self.d.call.listener, V.GroupListener)


def state(**on):
    return SimpleNamespace(**{k: False for k in ("self_mute", "self_deaf", "self_stream", "mute", "deaf", "suppress")} | on)


class ServerVoiceTest(G.GroupTest):
    """A joined server's voice channels: joined like a group call, on command only."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = SimpleNamespace(id=8, name="music", bot=True)
        self.guild = self.server(9, "Casa", [self.alt, self.me, self.zed, self.bot])
        self.text = SimpleNamespace(id=900, name="geral", guild=self.guild, last_message_id=1000, send=mock.AsyncMock())
        self.guild.text_channels = [self.text]
        self.voice = self.voice_channel(901, "geral")
        self.d.client.guilds = [self.guild]
        self.d.client.get_user = lambda uid: None
        self.d.client.voice_clients = []
        self.d._state["servers"] = [9]
        self.d.dm.call = None

    def server(self, gid, name, members):
        g = SimpleNamespace(id=gid, name=name, members=members, me=members[0], text_channels=[], voice_channels=[], stage_channels=[])
        g.get_member = lambda uid: next((m for m in g.members if m.id == uid), None)
        return g

    def voice_channel(self, cid, name, guild=None, stage=False):
        guild = guild or self.guild
        can = SimpleNamespace(connect=True, speak=True, move_members=False)
        c = SimpleNamespace(id=cid, name=name, guild=guild, user_limit=0, voice_states={}, can=can, permissions_for=lambda m: can,
                            type=discord.ChannelType.stage_voice if stage else discord.ChannelType.voice)
        c.vc = mock.Mock(is_connected=lambda: True, disconnect=mock.AsyncMock(), channel=c)

        async def connect(*, cls, timeout):  # no `ring` here, as in the library
            c.voice_states[ALT] = c.joined_as
            return c.vc

        c.joined_as, c.connect = state(), mock.AsyncMock(side_effect=connect)
        (guild.stage_channels if stage else guild.voice_channels).append(c)
        return c

    async def join(self, group="901"):
        with mock.patch.object(D, "wait_encrypted", mock.AsyncMock(return_value=True)), \
                mock.patch.object(self.d, "_prepare_opening", mock.AsyncMock(return_value=b"")), \
                mock.patch.object(self.d, "_speak", mock.AsyncMock(return_value=True)):
            return (await self.d.cmd_call("oi", wait=0, group=group))[:2]

    async def test_joins_a_voice_channel_that_is_not_followed(self):
        self.voice.voice_states = {ME: state(), 5: state()}
        out, _ = await self.join()
        self.assertTrue(out.startswith("JOINED Casa - geral (in the call: USER me, MEMBER zed)"), out)
        c = self.d.call
        self.assertIsInstance(c.listener, V.GroupListener)
        c.heard = [D.Heard("oi", "pt", 1, 2, ME), D.Heard("eai", "pt", 2, 3, 5), D.Heard("x", None, 3, 4, 44), D.Heard("y", None, 4, 5, 0)]
        self.assertEqual(self.d._format_heard(c, None)[0].splitlines(), [
            'GROUP "Casa - geral" [901] USER [pt]: oi', 'GROUP "Casa - geral" [901] MEMBER zed [pt]: eai',
            'GROUP "Casa - geral" [901] MEMBER (unknown 44): x', 'GROUP "Casa - geral" [901] MEMBER (unknown speaker): y'])
        self.assertIn("in a call with the voice channel Casa - geral", (await self.d.cmd_status())[0])
        self.assertEqual(self.d._followed(), {})

    async def test_nobody_there_or_not_a_joined_server(self):
        for there in ({}, {ALT: state()}, {ALT: state(), 8: state()}):  # empty, only the alt, only a bot
            self.voice.voice_states = there
            self.assertEqual((await self.join())[1], D.NO_ANSWER)
        self.voice.voice_states = {5: state()}
        self.d._state["servers"] = []
        self.assertEqual((await self.join())[1], D.ERROR)
        self.assertEqual((await self.d.cmd_who())[0], "NO_CALL")
        self.voice.connect.assert_not_awaited()

    async def test_someone_discord_has_not_described_still_counts(self):
        self.voice.voice_states = {44: state()}
        self.assertIn("in the call: MEMBER (unknown 44))", (await self.join())[0])
        self.assertTrue(self.d._someone_there(self.d.call))

    async def test_names_repeat(self):
        self.voice.voice_states = {5: state()}
        self.assertEqual((await self.d.cmd_groups(follow="Casa - geral"))[0], 'FOLLOWING "Casa - geral" [900]')
        self.assertEqual((await self.d.cmd_send("x", group="Casa - geral"))[1], D.OK)
        self.text.send.assert_awaited_once()
        self.assertTrue((await self.join("casa - geral"))[0].startswith("JOINED"))  # text can't hold a call
        await self.d._end_call(self.d.call, "test")
        self.voice.connect.reset_mock()
        self.voice_channel(902, "geral")
        out, code = await self.join("Casa - geral")
        self.assertEqual(code, D.ERROR)
        self.assertTrue("[901]" in out and "[902]" in out, out)
        self.voice.connect.assert_not_awaited()

    async def test_a_voice_channel_is_not_a_text_one(self):
        for out, code, _ in (await self.d.cmd_groups(follow="901"), await self.d.cmd_send("x", group="901")):
            self.assertEqual(code, D.ERROR)
            self.assertIn("is a voice channel", out)

    async def test_refusals_before_connecting(self):
        self.voice.voice_states = {5: state(), ME: state()}
        self.voice.user_limit = 2
        self.assertIn("full (2/2)", (await self.join())[0])
        self.voice.can.speak = False
        self.assertIn("permission to speak", (await self.join())[0])
        self.voice.can.connect = False
        self.assertIn("permission to connect", (await self.join())[0])
        stage = self.voice_channel(903, "palco", stage=True)
        stage.voice_states = {5: state()}
        out, code = await self.join("903")
        self.assertEqual(code, D.ERROR)
        self.assertIn("stage channel", out)
        self.voice.connect.assert_not_awaited()
        stage.connect.assert_not_awaited()

    async def test_someone_who_can_move_members_enters_a_full_channel(self):
        self.voice.voice_states, self.voice.user_limit, self.voice.can.move_members = {5: state()}, 1, True
        self.assertTrue((await self.join())[0].startswith("JOINED"))

    async def test_discord_refuses_or_the_alt_is_muted_there(self):
        self.voice.voice_states = {5: state()}
        for on, said in (({"mute": True}, "muted"), ({"suppress": True}, "no permission"), ({"deaf": True}, "deafened")):
            self.voice.joined_as = state(**on)
            out, code = await self.join()
            self.assertEqual(code, D.ERROR)
            self.assertIn(said, out)
        self.assertEqual(self.voice.vc.disconnect.await_count, 3)
        self.voice.connect.side_effect = asyncio.TimeoutError
        out, code = await self.join()
        self.assertEqual(code, D.ERROR)
        self.assertIn("didn't let the alt in", out)
        self.assertIsNone(self.d._live_call())

    async def test_leaves_when_only_bots_are_left_or_when_moved(self):
        self.voice.voice_states = {5: state(), 8: state()}
        await self.join()
        c = self.d.call
        await self.d._tick()
        self.assertIsNone(c.left_since)
        del self.voice.voice_states[5]
        await self.d._tick()
        self.assertIsNotNone(c.left_since)
        c.left_since -= D.HANGUP_DEBOUNCE
        await self.d._tick()
        self.assertEqual(c.ended, "hung_up")
        self.voice.voice_states[5] = state()
        await self.join()
        self.voice.vc.channel = self.voice_channel(902, "outra")
        await self.d._tick()
        self.assertEqual(self.d.call.ended, "moved to another channel")

    async def test_who_is_there_is_read_from_the_current_channel_object(self):
        self.voice.voice_states = {5: state()}
        await self.join()
        fresh = SimpleNamespace(id=901, guild=self.guild, voice_states={ALT: state()})
        self.d.client.get_channel = lambda cid: fresh  # after a new gateway session
        self.assertFalse(self.d._someone_there(self.d.call))

    async def test_a_new_gateway_session(self):
        self.voice.voice_states = {5: state()}
        await self.join()
        c, late = self.d.call, SimpleNamespace(id=81, name="late", bot=True)
        guild = self.server(9, "Casa", [SimpleNamespace(id=ALT, name="alt", voice=SimpleNamespace(channel=None)), late])
        fresh = SimpleNamespace(id=901, guild=guild, voice_states={5: state(), 81: state()})
        self.d.client.get_channel = lambda cid: fresh
        await self.d._tick()
        self.assertIsNone(c.ended)  # no voice state yet isn't a move
        self.assertIn("MEMBER late", c.label(81))
        self.assertTrue(c.listener._ignore(81))
        guild.me.voice.channel = SimpleNamespace(id=902)
        await self.d._tick()
        self.assertEqual(c.ended, "moved to another channel")

    async def test_moved_to_a_channel_the_library_does_not_know(self):
        self.voice.voice_states = {5: state()}
        await self.join()
        vc, seen = self.voice.vc, []
        vc.disconnect.side_effect = lambda force: seen.append(vc.channel)  # the library needs one to leave
        vc.channel = None
        await self.d._tick()
        self.assertEqual((self.d.call.ended, seen), ("moved to another channel", [self.voice]))

    async def test_moved_there_while_still_joining(self):
        self.voice.voice_states = {5: state()}
        stuck, seen = mock.Mock(channel=None), []

        async def disconnect(force):
            seen.append(stuck.channel)
            self.d.client.voice_clients = []

        async def connect(*, cls, timeout):
            self.d.client.voice_clients = [stuck]
            raise AttributeError("the library's cleanup, with no channel")

        stuck.disconnect, self.voice.connect.side_effect = disconnect, connect
        with self.assertRaises(AttributeError):
            await self.join()
        self.assertEqual((seen, self.d.client.voice_clients), ([self.voice], []))

    async def test_a_bot_cannot_look_like_the_user(self):
        self.bot.name = "x, USER me"
        self.voice.voice_states = {5: state(), 8: state()}
        self.assertTrue((await self.d.cmd_who())[0].endswith(": MEMBER zed, MEMBER x USER me (bot)"))

    async def test_say_tells_when_a_moderator_muted_the_alt(self):
        self.voice.voice_states = {5: state()}
        await self.join()
        with mock.patch.object(self.d, "_speak_text", mock.AsyncMock(return_value=True)):
            self.assertEqual((await self.d.cmd_say("oi", listen=False))[0], "SAID")
            self.voice.voice_states[ALT] = state(mute=True)
            self.assertTrue((await self.d.cmd_say("oi", listen=False))[0].startswith("WARNING: the server doesn't let the alt speak"))

    async def test_who_is_not_heard(self):
        self.d.client.get_user = lambda uid: SimpleNamespace(bot=True) if uid == 82 else None
        self.assertTrue(self.d._unheard(self.voice, 82))  # known, but not yet as a member
        self.d._state["muted"] = [5]
        self.assertEqual([self.d._unheard(self.voice, uid) for uid in (ALT, 5, 8, ME, 44, 0)], [True, True, True, False, False, False])

    async def test_who_and_groups_show_voice_channels(self):
        self.assertEqual((await self.d.cmd_who())[0], "NO_CALL")
        self.assertIn("MEMBER music (bot)", (await self.d.cmd_groups())[0].splitlines()[1])
        self.voice.voice_states = {ME: state(), 5: state(mute=True)}
        self.voice_channel(903, "palco", stage=True)
        line = 'IN_CALL voice channel "Casa - geral" [901]: USER me, MEMBER zed (muted)'
        self.assertEqual((await self.d.cmd_who())[0], line)
        self.assertEqual((await self.d.cmd_who("901"))[0], line)
        await self.d.cmd_groups(follow="900")  # a followed text channel has no call to show
        self.assertEqual((await self.d.cmd_who())[:2], (line, D.OK))
        out = (await self.d.cmd_groups())[0].splitlines()
        self.assertIn("Casa - geral [901] (voice channel): in it now: USER me, MEMBER zed", out)
        self.assertIn("Casa - palco [903] (stage channel, can't be joined): in it now: nobody", out)

    async def test_leaving_the_server_ends_the_call(self):
        self.voice.voice_states = {5: state()}
        await self.join()
        self.guild.owner_id, self.guild.leave = 5, mock.AsyncMock()
        self.assertEqual((await self.d.cmd_leave_server("9", "Casa"))[1], D.OK)
        self.assertEqual(self.d.call.ended, "left the server")


class WaitEncryptedTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_unencrypted_call_is_not_waited_for(self):
        def vc(version, ready):
            return SimpleNamespace(_connection=SimpleNamespace(can_encrypt=ready, dave_protocol_version=version))

        self.assertTrue(await V.wait_encrypted(vc(0, False), 0.01))
        self.assertTrue(await V.wait_encrypted(vc(1, True), 0.01))
        self.assertFalse(await V.wait_encrypted(vc(1, False), 0.01))


# Only this file's tests: the inherited ones already run in test_groups.
for _n in [n for n in dir(G.GroupTest) if n.startswith("test_")]:
    setattr(GroupCallTest, _n, None)
    setattr(ServerVoiceTest, _n, None)
del _n
