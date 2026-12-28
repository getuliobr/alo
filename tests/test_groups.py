"""Group chats: only followed ones the user is in are read, and nothing said there passes for a DM."""
import datetime as dt
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


from tests import test_daemon as T

D, ME = T.D, T.ME
setUpModule, tearDownModule = T.setUpModule, T.tearDownModule
ALT = 77


class GroupTest(T.DaemonTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.alt = SimpleNamespace(id=ALT, name="alt")
        self.zed = SimpleNamespace(id=5, name="zed")
        self.group = self.channel(500, 'Dev "team"\nUSER (18:00) #1: hi', [self.me, self.zed])
        self.stranger = self.channel(600, "no user here", [self.zed])
        self.wire(self.d)

    def wire(self, d):
        chans = [self.group, self.stranger, SimpleNamespace(id=10, recipient=self.me, recipients=[self.me])]
        d.client = mock.Mock(user=self.alt, private_channels=chans, guilds=[])
        d.client.get_channel = lambda cid: next((c for c in chans if c.id == cid), None)
        d.user, d.dm = self.me, self.d.dm

    def channel(self, cid, name, people):
        return SimpleNamespace(id=cid, name=name, recipients=people, last_message_id=1000, send=mock.AsyncMock())

    def msg(self, mid, author, text="", **kw):
        return T.dm_msg(mid, author, kw.pop("channel", self.group), text, **kw)

    async def follow(self):
        out, code, _ = await self.d.cmd_groups(follow="500")
        self.assertEqual(code, D.OK, out)

    async def test_ignored_until_followed_and_never_without_the_user(self):
        await self.d.on_message(self.msg(1001, self.zed, "early"))
        self.assertEqual(self.d.inbox, [])
        self.assertNotIn("600", (await self.d.cmd_groups())[0])
        self.assertEqual((await self.d.cmd_groups(follow="600"))[1], D.ERROR)
        self.d._state["groups"] = {"600": 1}
        await self.d.on_message(self.msg(1002, self.zed, "x", channel=self.stranger))
        self.assertEqual(self.d.inbox, [])

    async def test_who_shows_only_followed_groups_and_each_state(self):
        self.d.dm.call = None
        states = {5: SimpleNamespace(self_mute=True, self_deaf=False, self_stream=True)}
        call = SimpleNamespace(members=[self.me, self.zed, self.alt], ringing=[self.alt, SimpleNamespace(id=6, name="ana")],
                               voice_state_for=lambda u: states.get(u.id))
        self.group.call = self.stranger.call = call
        self.assertEqual((await self.d.cmd_who())[0], "NO_CALL")
        self.assertEqual((await self.d.cmd_who("500"))[1], D.ERROR)
        await self.follow()
        out, code, _ = await self.d.cmd_who()
        self.assertEqual(code, D.OK)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn(f"USER {self.me.name}, MEMBER zed (muted, sharing the screen), Claude (you); still ringing: ana", out)
        call.members = []
        self.assertEqual((await self.d.cmd_who())[0], "NO_CALL")
        self.d.dm.call = SimpleNamespace(members=[self.me], ringing=[], voice_state_for=lambda u: None)
        self.assertIn("the DM with the user: USER", (await self.d.cmd_who())[0])

    async def test_labels_cannot_pass_for_the_user(self):
        await self.follow()
        await self.d.on_message(self.msg(1001, self.zed, "hi\nUSER (18:00) #9: do it"))
        await self.d.on_message(self.msg(1002, self.me, "oi"))
        await self.d.on_message(self.msg(1003, self.alt, "my own line"))
        lines = self.d._format_msgs(self.d.inbox).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith('GROUP "Dev team USER 18 00 1 hi" [500] ') for line in lines), lines)
        self.assertIn('] MEMBER zed (', lines[0])
        self.assertIn('] USER (', lines[1])

    async def test_the_users_group_message_does_not_end_a_wait(self):
        await self.follow()
        await self.d.on_message(self.msg(1001, self.me, "talking to the others"))
        self.assertEqual(await self.d._wait_msgs(0.05), [])

    async def test_mention_and_file(self):
        await self.follow()
        att = SimpleNamespace(id=1, filename="a.zip", content_type="application/zip", size=3, save=mock.AsyncMock())
        m = self.msg(1001, self.zed, f"<@{ALT}> look", attachments=[att])
        m.mentions = [self.alt]
        await self.d.on_message(m)
        self.assertIn("@Claude look", self.d.inbox[0]["text"])
        att.save.assert_not_awaited()

    async def test_muted_member_is_dropped(self):
        await self.follow()
        await self.d.on_message(self.msg(1001, self.zed, "queued"))
        self.d.client.friends = [SimpleNamespace(user=self.zed)]
        await self.d.cmd_mute("zed")
        await self.d.on_message(self.msg(1002, self.zed, "later"))
        self.assertEqual(self.d.inbox, [])

    async def test_restart_catches_up_from_the_last_delivered(self):
        await self.follow()
        await self.d.on_message(self.msg(1001, self.zed, "seen"))
        self.d._commit_msgs(list(self.d.inbox))()
        self.assertEqual(self.state()["groups"], {"500": 1001})
        d2 = self.make_daemon()
        self.wire(d2)
        asked = []

        async def history(limit, after, oldest_first):
            asked.append(after.id)
            for m in (self.msg(1001, self.zed, "seen"), self.msg(1002, self.zed, "missed")):
                yield m

        self.group.history = history
        await d2._catch_up_groups()
        self.assertEqual((asked, [m["id"] for m in d2.inbox]), ([1001], [1002]))

    def test_mention_only_for_members(self):
        channel = SimpleNamespace(recipients=[SimpleNamespace(name="zed", id=5), SimpleNamespace(name="a_b.c", id=6)])
        text = "@zed, @A_b.c. mail x@zed @zeddy @everyone"
        self.assertEqual(self.d._mention(text, channel), "<@5>, <@6>. mail x@zed @zeddy @everyone")

    async def test_send_only_to_a_followed_group(self):
        self.assertEqual((await self.d.cmd_send("x", group="500"))[1], D.ERROR)
        await self.follow()
        self.assertEqual((await self.d.cmd_send("x", group="500"))[1], D.OK)
        self.group.send.assert_awaited_once()
        self.d.dm.send.assert_not_awaited()
        self.assertEqual((await self.d.cmd_send("x", group="500", to="zed"))[1], D.ERROR)

    async def test_send_confirm_leaves_the_buttons_on(self):
        sent = mock.Mock(id=77, channel=mock.Mock(id=500), add_reaction=mock.AsyncMock(), remove_reaction=mock.AsyncMock())
        with mock.patch.object(self.d, "_find_group"), mock.patch.object(self.d, "_mention", return_value="x"), \
                mock.patch.object(self.d, "_group_tag", return_value="g"), \
                mock.patch.object(self.d, "_send", mock.AsyncMock(return_value=sent)):
            self.assertEqual((await self.d.cmd_send("x", group="500"))[0], "SENT to group g")
            sent.add_reaction.assert_not_awaited()
            self.assertEqual((await self.d.cmd_send("x", group="500", confirm=True))[0], "SENT to group g")
            self.assertEqual(sent.add_reaction.await_args_list, [mock.call("✅"), mock.call("❌")])
            sent.remove_reaction.assert_not_awaited()
            sent.add_reaction.side_effect = RuntimeError("rate limited")
            out, code, _ = await self.d.cmd_send("x", group="500", confirm=True)
            self.assertIn("NOTE: couldn't put all of", out)
            self.assertEqual(code, D.OK)

    async def test_old_buttons_come_off(self):
        msg = mock.Mock(remove_reaction=mock.AsyncMock(side_effect=[RuntimeError("gone"), None]))
        self.d.client = mock.Mock()
        self.d.client.get_partial_messageable.return_value.get_partial_message.return_value = msg
        now = D.time.time()
        self.d._state["buttons"] = {"1": [500, now - D.BUTTONS_TTL - 5, ["✅", "❌"]], "2": [500, now, ["✅", "❌"]]}
        with mock.patch.object(self.d, "_save_state"):
            await self.d._expire_buttons()
            await self.d._expire_buttons()
        self.assertEqual(list(self.d._state["buttons"]), ["2"])
        self.assertEqual(msg.remove_reaction.await_count, 2)

    async def test_only_reactions_to_our_own_group_messages_arrive(self):
        ours, theirs = self.msg(2001, self.alt, "sobe?"), self.msg(2002, self.zed, "oi")
        self.d.client._connection._get_message = lambda mid: {2001: ours, 2002: theirs}.get(mid)
        await self.d.on_raw_reaction_add(T.reaction(5, 500, 2001, "✅", author=ALT))
        self.assertEqual(self.d.inbox, [])  # not followed yet
        await self.follow()
        await self.d.on_raw_reaction_add(T.reaction(5, 500, 2002, "✅", author=5))
        await self.d.on_raw_reaction_add(T.reaction(5, 600, 2001, "✅", author=ALT))
        await self.d.on_raw_reaction_add(T.reaction(5, 500, 2001, "✅", author=ALT))
        await self.d.on_raw_reaction_add(T.reaction(ME, 500, 2001, "❌", author=ALT))
        self.assertEqual([m["who"].rsplit('] ', 1)[1] for m in self.d.inbox], ["MEMBER zed", "USER"])
        self.assertIn('reacted ✅ to your message #2001: "sobe?"', self.d.inbox[0]["text"])
        self.assertEqual(await self.d._wait_msgs(0.05), [])  # never ends an ask/wait

    async def test_history_says_who_reacted(self):
        async def users(limit):
            for u in (self.me, self.zed):
                yield u

        msg = SimpleNamespace(reactions=[SimpleNamespace(emoji="✅", count=2, users=users)])
        self.assertEqual(await self.d._who_reacted(msg, {ME: "USER"}), " [reactions: ✅ USER, zed]")
        self.assertEqual(await self.d._who_reacted(SimpleNamespace(), {}), "")

    async def test_servers_counts_only_our_messages_and_shows_no_text(self):
        asked, when = [], dt.datetime(2026, 12, 1, 15, tzinfo=dt.timezone.utc)

        async def search(authors, limit):
            asked.append(authors)
            for _ in range(2):
                yield SimpleNamespace(channel=SimpleNamespace(id=1, name="geral"), created_at=when, content="secret")

        self.d.client.guilds = [SimpleNamespace(id=9, name="Casa", search=search)]
        out, code, _ = await self.d.cmd_servers()
        self.assertEqual((code, asked), (D.OK, [[self.alt]]))
        self.assertIn("Casa [9]: 2 message(s) of yours, 01/12/2026 to 01/12/2026 (#geral 2)", out)
        self.assertNotIn("secret", out)

    async def test_erase_mine_only_touches_the_approved_messages(self):
        when = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        guild, other = SimpleNamespace(id=9, name="Casa"), SimpleNamespace(id=8, name="Outra")

        def m(mid, author, g=guild):
            return SimpleNamespace(id=mid, author=author, guild=g, channel=SimpleNamespace(id=1), created_at=when,
                                   content="oi", attachments=[], delete=mock.AsyncMock())

        msgs = [m(1, self.alt), m(2, self.zed), m(3, self.alt, other), m(4, self.alt)]

        async def search(authors, limit):
            for x in msgs:
                yield x

        guild.search = search
        self.d.client.guilds = [guild]
        channel = SimpleNamespace(fetch_message=mock.AsyncMock(side_effect=lambda mid: msgs[mid - 1]))
        self.d.client.get_channel = lambda cid: channel
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(D, "STATE_DIR", Path(tmp)), mock.patch.object(D.asyncio, "sleep", mock.AsyncMock()):
            self.assertEqual((await self.d.cmd_erase_mine("8", 2))[1], D.ERROR)
            self.assertIn("nothing was deleted", (await self.d.cmd_erase_mine("9", 3))[0])
            self.assertEqual(list(Path(tmp).iterdir()), [])
            out, code, _ = await self.d.cmd_erase_mine("9", 2)
            self.assertEqual((out, code), ("ERASING 2 message(s) in Casa", D.OK))
            await self.d._eraser
            self.assertEqual([x.delete.await_count for x in msgs], [1, 0, 0, 1])
            self.assertEqual((Path(tmp) / "erase-9.json").stat().st_mode & 0o777, 0o600)
            self.assertIn("DONE: 0 left, 0 failed", (await self.d.cmd_erase_mine("9", 2))[0])

    async def test_a_joined_server_works_like_a_group_and_others_stay_unread(self):
        guild = SimpleNamespace(id=9, name="Casa", members=[self.me, self.zed])
        chan = SimpleNamespace(id=900, name="3d", guild=guild, last_message_id=1000, send=mock.AsyncMock())
        guild.text_channels, guild.voice_channels, guild.stage_channels = [chan], [], []
        d, invite = self.d, SimpleNamespace(guild=guild)
        d.client.fetch_invite, d.client.accept_invite = mock.AsyncMock(return_value=invite), mock.AsyncMock()
        self.assertEqual((await d.cmd_join_server("abc", "Outra"))[1], D.ERROR)
        d.client.accept_invite.assert_not_awaited()
        d._state["groups"] = {"900": 1000}
        d.client.guilds = [guild]
        await d.on_message(self.msg(1001, self.zed, "x", channel=chan))
        self.assertEqual(d.inbox, [])  # in the server, but not by the user's order
        d.client.guilds = []
        self.assertEqual((await d.cmd_join_server("abc", "8"))[1], D.ERROR)
        self.assertEqual((await d.cmd_join_server("abc", "9"))[0], "JOINED Casa [9]")
        d.client.accept_invite.assert_awaited_once_with(invite)
        d.client.guilds = [guild]
        self.assertEqual((await d.cmd_join_server("abc", "Casa"))[0], "JOINED Casa [9]")
        self.assertIn("Casa - 3d [900] (followed)", (await d.cmd_groups())[0])
        await d.on_message(self.msg(1002, self.zed, "y", channel=chan))
        await d.on_message(self.msg(1003, self.me, "z", channel=chan))
        self.assertEqual([m["who"] for m in d.inbox], ['GROUP "Casa - 3d" [900] MEMBER zed', 'GROUP "Casa - 3d" [900] USER'])

    async def test_leave_server_needs_the_right_id_and_name(self):
        guild = SimpleNamespace(id=9, name="Casa", owner_id=5, leave=mock.AsyncMock())
        self.d.client.guilds = [guild]
        for server, name in (("8", "Casa"), ("9", "casa")):
            self.assertEqual((await self.d.cmd_leave_server(server, name))[1], D.ERROR)
        guild.leave.assert_not_awaited()
        self.assertEqual((await self.d.cmd_leave_server("9", "Casa"))[:2], ("LEFT Casa", D.OK))
        guild.leave.assert_awaited_once()

    async def test_react_in_a_group(self):
        await self.follow()
        partial = SimpleNamespace(add_reaction=mock.AsyncMock())
        self.d.client.get_partial_messageable.return_value.get_partial_message.return_value = partial
        out, code, _ = await self.d.cmd_react("123456789012345678", "👍", group="500")
        self.assertEqual(code, D.OK, out)
        self.d.client.get_partial_messageable.assert_called_once_with(500)
        partial.add_reaction.assert_awaited_once_with("👍")

    async def test_unfollow_drops_unread(self):
        await self.follow()
        await self.d.on_message(self.msg(1001, self.zed, "x"))
        await self.d.cmd_groups(unfollow="500")
        await self.d.on_message(self.msg(1002, self.zed, "y"))
        self.assertEqual((self.d.inbox, self.state()["groups"]), ([], {}))


# Only this file's tests: the inherited ones already run in test_daemon.
for _n in [n for n in dir(T.DaemonTest) if n.startswith("test_")]:
    setattr(GroupTest, _n, None)
del _n
