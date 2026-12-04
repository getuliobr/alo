"""Daemon logic that doesn't need Discord: inbox dedupe/order, ask/wait filtering, events stream,
ask --to, hangup and call cleanup. No network, no models, nothing under ~/.cache/alo."""

import asyncio
import datetime as dt
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from alo import daemon as D

NOW = dt.datetime.now(dt.timezone.utc)
ME, FRIEND = 1, 2


def setUpModule():
    logging.disable(logging.CRITICAL)  # the daemon logs expected failures (goodbye failed, call ended...)


def tearDownModule():
    logging.disable(logging.NOTSET)


class FakeSpeaker:
    engine = "say"

    def __init__(self, cfg=None):
        pass

    def pieces(self, text):
        return [text] if text else []


class FakeTranscriber:
    engine = "parakeet"

    def __init__(self, *a, **kw):
        self.result = ("", None)
        self.release = None  # an asyncio.Event to hold file() until set

    async def file(self, path, lang=None):
        if self.release is not None:
            await self.release.wait()
        return self.result


class FakeWriter:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    async def drain(self):
        pass

    def close(self):
        pass


class FakeReader:
    async def read(self):
        await asyncio.Event().wait()  # the CLI never disconnects


def dm_msg(mid, author, channel, content="", attachments=(), type_=discord.MessageType.default):
    return SimpleNamespace(
        id=mid, author=author, channel=channel, content=content, attachments=list(attachments),
        type=type_, created_at=NOW, call=None,
    )


class DaemonTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for name, value in {
            "STATE_FILE": self.tmp / "state.json",
            "ATTACH_DIR": self.tmp / "attachments",
            "TIMINGS": self.tmp / "timings.jsonl",
            "Speaker": FakeSpeaker,
            "Transcriber": FakeTranscriber,
        }.items():
            p = mock.patch.object(D, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.d = self.make_daemon()
        self.me = SimpleNamespace(id=ME, name="me")
        self.d.user = self.me
        self.d.dm = SimpleNamespace(id=10, recipient=self.me, send=mock.AsyncMock())

    def make_daemon(self):
        d = D.Daemon({"user_id": ME})
        d.client.loop = asyncio.get_running_loop()  # lets wait_for/dispatch work without logging in
        return d

    async def add(self, mid, text, who="USER"):
        await self.d._add_inbox(mid, text, NOW, who=who)
        self.d.last_message_at = 0  # skip ask/wait's 3 s "still typing" grace period

    def ids(self):
        return [m["id"] for m in self.d.inbox]

    def state(self):
        return json.loads(D.STATE_FILE.read_text())

    # -- inbox dedupe and order (finding 3) --------------------------------------------------------

    async def test_duplicate_and_delivered_ids_are_dropped(self):
        await self.add(5, "a")
        await self.add(5, "a again")
        self.assertEqual(self.ids(), [5])
        out, _, commit = await self.d.cmd_inbox()
        commit()
        await self.add(5, "a, replayed by catch-up")
        self.assertEqual(self.ids(), [])
        self.assertIn(5, self.state()["delivered"])

    async def test_friend_request_the_alt_sent_marks_contacted_and_reports_acceptance(self):
        import discord

        out = discord.RelationshipType.outgoing_request
        user = SimpleNamespace(id=7, name="newfriend")
        await self.d.on_relationship_add(SimpleNamespace(type=out, user=user))
        self.assertIn(7, self.state()["contacted"])
        self.assertEqual(self.d.inbox, [])
        await self.d.on_relationship_update(
            SimpleNamespace(type=out, user=user), SimpleNamespace(type=discord.RelationshipType.friend, user=user)
        )
        [entry] = self.d.inbox
        self.assertEqual(entry["who"], "CALLEE newfriend")
        self.assertIn("accepted", entry["text"])

    async def test_inbox_stays_in_id_order(self):
        await self.add(20, "later")
        await self.add(10, "earlier")
        self.assertEqual(self.ids(), [10, 20])

    async def test_slow_voice_message_survives_a_later_text_being_read(self):
        d = self.d
        d.stt.release = asyncio.Event()
        d.stt.result = ("oi, tudo bem?", "pt")

        async def save(path):
            Path(path).write_bytes(b"ogg")

        voice = SimpleNamespace(filename="voice.ogg", content_type="audio/ogg", save=save, is_voice_message=lambda: True)
        voice_task = asyncio.create_task(d._ingest(dm_msg(100, self.me, d.dm, attachments=[voice])))
        await asyncio.sleep(0.01)  # now transcribing
        await d._ingest(dm_msg(101, self.me, d.dm, "and a text"))
        d.last_message_at = 0
        out, _, commit = await d.cmd_wait(timeout=1)
        self.assertIn("and a text", out)
        commit()
        # A restart now must still catch up on the voice message: the cutoff stays below it.
        self.assertLess(self.state()["last_seen"], 100)

        d.stt.release.set()
        await voice_task
        self.assertEqual(self.ids(), [100])
        out, _, commit = await d.cmd_inbox()
        self.assertIn("[voice message] oi, tudo bem?", out)
        commit()
        self.assertEqual(self.state()["last_seen"], 101)
        self.assertEqual(d.lang, "pt")

    async def test_delivered_ids_are_bounded_and_survive_a_restart(self):
        self.d._commit_msgs([{"id": i, "who": "USER"} for i in range(1, 601)])()
        delivered = self.state()["delivered"]
        self.assertEqual(len(delivered), D.DELIVERED_KEEP)
        self.assertEqual(delivered[-1], 600)
        d2 = self.make_daemon()
        await d2._add_inbox(600, "seen before the restart", NOW)
        await d2._add_inbox(601, "new", NOW)
        self.assertEqual([m["id"] for m in d2.inbox], [601])

    async def test_catch_up_skips_delivered_dms_without_reprocessing(self):
        self.d._commit_msgs([{"id": 7, "who": "USER"}])()
        self.d.stt.release = asyncio.Event()  # would hang if it tried to transcribe again
        voice = SimpleNamespace(filename="v.ogg", content_type="audio/ogg", save=mock.AsyncMock())
        await asyncio.wait_for(self.d._ingest(dm_msg(7, self.me, self.d.dm, attachments=[voice])), 1)
        self.assertEqual(self.ids(), [])

    async def test_voice_message_language_outside_langs_is_ignored(self):
        self.d.stt.result = ("hola, qué tal", "es")
        voice = SimpleNamespace(filename="v.ogg", content_type="audio/ogg", save=mock.AsyncMock())
        await self.d._ingest(dm_msg(8, self.me, self.d.dm, attachments=[voice]))
        self.assertIsNone(self.d.lang)

    # -- ask/wait only end on the user's messages (finding 5) --------------------------------------

    async def test_wait_ignores_callee_until_the_user_writes(self):
        await self.add(5, "friend says hi", who="CALLEE friend")
        task = asyncio.create_task(self.d.cmd_wait(timeout=2))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        await self.add(6, "user here")
        out, code, commit = await task
        self.assertEqual(code, D.OK)
        # No events stream open: the friend's message comes along so it isn't missed.
        self.assertEqual(out.splitlines()[0].split(" (")[0], "CALLEE friend")
        self.assertIn("USER", out.splitlines()[1])
        commit()
        self.assertEqual(self.ids(), [])

    async def test_wait_leaves_callee_to_an_open_events_stream(self):
        self.d.event_streams = 1
        await self.add(5, "friend says hi", who="CALLEE friend")
        await self.add(6, "user here")
        out, _, commit = await self.d.cmd_wait(timeout=1)
        self.assertNotIn("CALLEE", out)
        commit()
        self.assertEqual(self.ids(), [5])

    async def test_wait_times_out_on_callee_only(self):
        await self.add(5, "friend says hi", who="CALLEE friend")
        out, code, commit = await self.d.cmd_wait(timeout=0.2)
        self.assertEqual(code, D.SILENCE)
        self.assertIsNone(commit)
        self.assertEqual(self.ids(), [5])

    async def test_ask_ends_only_on_a_user_reply_and_returns_only_user_lines(self):
        self.d._send = mock.AsyncMock(return_value=SimpleNamespace(id=100))
        task = asyncio.create_task(self.d.cmd_ask("Which one?", timeout=2))
        await asyncio.sleep(0.05)
        await self.add(150, "friend chimes in", who="CALLEE friend")
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        await self.add(160, "the second one")
        out, code, commit = await task
        self.assertEqual(code, D.OK)
        self.assertIn("USER", out)
        self.assertIn("the second one", out)
        self.assertNotIn("CALLEE", out)
        commit()
        self.assertEqual(self.ids(), [150])

    # -- events stream (findings 2 and 5) --------------------------------------------------------

    async def test_events_stream_does_not_block_idle_exit(self):
        task = asyncio.create_task(self.d._stream_events(FakeReader(), FakeWriter()))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.05)
        self.assertEqual(self.d.active_requests, 0)
        self.assertEqual(self.d.event_streams, 1)
        self.d.last_request = time.monotonic() - D.IDLE_EXIT - 1
        await self.d._tick()
        self.assertTrue(self.d.stopping.is_set())

    async def test_events_stream_does_not_block_idle_hangup(self):
        task = asyncio.create_task(self.d._stream_events(FakeReader(), FakeWriter()))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.05)
        vc = mock.MagicMock()
        vc.is_connected.return_value = True
        vc.is_listening.return_value = False
        vc.disconnect = mock.AsyncMock()
        listener = mock.MagicMock()
        listener.drain.return_value = []
        friend_dm = SimpleNamespace(id=50, recipient=SimpleNamespace(id=FRIEND, name="friend"), send=mock.AsyncMock())
        call = self.d.call = D.Call(friend_dm, FRIEND, vc, listener)
        call.last_activity = time.monotonic() - D.CALL_IDLE_HANGUP - 1
        with mock.patch.object(D, "user_in_call", return_value=True):
            await self.d._tick()
        self.assertEqual(call.ended, "idle")
        # The notice goes to the person who was on the call (finding 9).
        friend_dm.send.assert_awaited()
        self.d.dm.send.assert_not_awaited()

    async def test_events_stream_leaves_user_messages_to_a_waiter_but_sends_callee(self):
        writer = FakeWriter()
        task = asyncio.create_task(self.d._stream_events(FakeReader(), writer))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.05)
        self.d.msg_waiters = 1  # an ask/wait is running
        await self.add(5, "for the waiter")
        await self.add(6, "friend says hi", who="CALLEE friend")
        await asyncio.sleep(0.05)
        self.assertIn(b"CALLEE friend", writer.data)
        self.assertNotIn(b"for the waiter", writer.data)
        self.assertEqual(self.ids(), [5])

    # -- ask --to (finding 6) --------------------------------------------------------------------

    async def test_ask_to_friend_reply_is_delivered_once(self):
        d = self.d
        friend = SimpleNamespace(id=FRIEND, name="friend")
        fdm = SimpleNamespace(id=50, recipient=friend)
        d._state["contacted"] = [FRIEND]
        d._target = mock.AsyncMock(return_value=(friend, fdm))
        d._send = mock.AsyncMock(return_value=SimpleNamespace(id=100))
        real_wait_for = d.client.wait_for
        d.client.wait_for = lambda ev, check=None, timeout=None: real_wait_for(ev, check=check, timeout=min(timeout, 0.3))
        task = asyncio.create_task(d.cmd_ask("Free tonight?", timeout=5, to="friend"))
        await asyncio.sleep(0.05)
        # Back to back: the second lands before ask's next wait_for is registered.
        d.client.dispatch("message", dm_msg(101, friend, fdm, "yes"))
        d.client.dispatch("message", dm_msg(102, friend, fdm, "after 8"))
        out, code, commit = await task
        self.assertEqual(code, D.OK)
        self.assertIn("yes", out)
        self.assertIn("after 8", out)
        commit()  # the CLI got the reply
        self.assertEqual(self.ids(), [])  # so inbox/events won't deliver it again
        d.client.dispatch("message", dm_msg(103, friend, fdm, "later message"))
        await asyncio.sleep(0.01)
        self.assertEqual(self.ids(), [103])  # once the ask is over, their DMs are queued again

    async def test_ask_to_friend_reply_stays_queued_if_the_cli_never_got_it(self):
        d = self.d
        friend = SimpleNamespace(id=FRIEND, name="friend")
        fdm = SimpleNamespace(id=50, recipient=friend)
        d._state["contacted"] = [FRIEND]
        d._target = mock.AsyncMock(return_value=(friend, fdm))
        d._send = mock.AsyncMock(return_value=SimpleNamespace(id=100))
        real_wait_for = d.client.wait_for
        d.client.wait_for = lambda ev, check=None, timeout=None: real_wait_for(ev, check=check, timeout=min(timeout, 0.3))
        task = asyncio.create_task(d.cmd_ask("Free tonight?", timeout=5, to="friend"))
        await asyncio.sleep(0.05)
        d.client.dispatch("message", dm_msg(101, friend, fdm, "yes"))
        await task  # commit never called: the CLI went away
        self.assertEqual(self.ids(), [101])
        self.assertTrue(d.inbox[0]["who"].startswith("CALLEE"))

    # -- hangup and call setup (findings 7 and 8) ------------------------------------------------

    def fake_call(self):
        vc = mock.MagicMock()
        vc.is_listening.return_value = False
        vc.disconnect = mock.AsyncMock()
        return D.Call(self.d.dm, ME, vc, mock.MagicMock())

    async def test_hangup_ends_the_call_when_the_goodbye_fails_even_with_a_say_running(self):
        call = self.d.call = self.fake_call()
        self.d._speak_text = mock.AsyncMock(side_effect=RuntimeError("tts broke"))
        await self.d.call_lock.acquire()  # a `say` waiting for the reply holds it
        out, code, _ = await asyncio.wait_for(self.d.cmd_hangup("tchau"), 1)
        self.assertEqual(code, D.OK)
        self.assertIn("HUNG_UP", out)
        self.assertEqual(call.ended, "hung up by Claude")
        call.vc.disconnect.assert_awaited()
        self.assertTrue(self.d.call_lock.locked())  # still the say's; hangup didn't take or release it

    async def test_hangup_takes_and_releases_a_free_lock(self):
        call = self.d.call = self.fake_call()
        self.d._speak_text = mock.AsyncMock(return_value=True)
        await self.d.cmd_hangup("tchau")
        self.assertEqual(call.ended, "hung up by Claude")
        self.assertFalse(self.d.call_lock.locked())

    async def call_setup(self):
        vc = mock.MagicMock()
        vc.is_listening.return_value = False
        vc.disconnect = mock.AsyncMock()
        dm = SimpleNamespace(id=10, recipient=self.me, call=None, connect=mock.AsyncMock(return_value=vc))
        self.d._target = mock.AsyncMock(return_value=(self.me, dm))
        renders = []

        async def prepare(text, lang):
            renders.append(asyncio.current_task())
            await asyncio.sleep(30)
            return b""

        self.d._prepare_opening = prepare
        return vc, renders

    async def test_call_cleans_up_when_ringing_fails(self):
        vc, renders = await self.call_setup()
        async def ring_fails(*a):
            await asyncio.sleep(0.01)  # the opening line is being rendered meanwhile
            raise RuntimeError("gateway hiccup")

        with mock.patch.object(D, "ring_and_wait", ring_fails):
            with self.assertRaises(RuntimeError):
                await self.d.cmd_call("Oi!")
        vc.disconnect.assert_awaited()
        await asyncio.sleep(0)
        self.assertTrue(renders[0].cancelled())
        self.assertIsNone(self.d._live_call())

    async def test_call_cleans_up_when_setup_fails_after_answer(self):
        vc, renders = await self.call_setup()
        answered = SimpleNamespace(outcome="answered", saw_ringing=True, waited=3.0)

        async def dave_fails(vc):
            await asyncio.sleep(0.01)
            raise RuntimeError("DAVE failed")

        with (
            mock.patch.object(D, "ring_and_wait", mock.AsyncMock(return_value=answered)),
            mock.patch.object(D, "Listener", mock.MagicMock()),
            mock.patch.object(D, "make_vad", mock.MagicMock()),
            mock.patch.object(D, "wait_encrypted", dave_fails),
        ):
            with self.assertRaises(RuntimeError):
                await self.d.cmd_call("Oi!")
        self.assertEqual(self.d.call.ended, "failed to start")
        self.assertIsNone(self.d._live_call())
        vc.disconnect.assert_awaited()
        await asyncio.sleep(0)
        self.assertTrue(renders[0].cancelled())


if __name__ == "__main__":
    unittest.main()
