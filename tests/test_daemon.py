"""Daemon logic that doesn't need Discord: inbox dedupe/order, ask/wait filtering, events stream,
ask --to, hangup and call cleanup. No network, no models, nothing under ~/.cache/alo."""

import asyncio
import base64
import datetime as dt
import functools
import json
import logging
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord
import numpy as np

from alo import daemon as D
from alo import tts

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

    def sentence(self, text, lang):
        """Half a second of a 220 Hz tone, 48 kHz stereo s16le: no model, no MLX."""
        t = np.arange(24_000) / 48_000
        mono = (np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2")
        return np.repeat(mono[:, None], 2, axis=1).tobytes()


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


class SendVoiceTest(unittest.IsolatedAsyncioTestCase):
    """`send --voice`: the request on the wire, the guards, and the text path left alone. Discord's
    HTTP call and ffmpeg are mocked; the speaker is FakeSpeaker (a sine tone, no model)."""

    make_daemon = DaemonTest.make_daemon

    async def asyncSetUp(self):
        await DaemonTest.asyncSetUp(self)
        self.posted = []

        async def send_message(channel_id, *, params):
            parts = {part["name"]: part for part in params.multipart}
            fp = parts["files[0]"]["data"]
            self.posted.append({
                "channel_id": channel_id,
                "payload": json.loads(parts["payload_json"]["data"]),
                "filename": parts["files[0]"]["filename"],
                "file": fp.read(),
            })
            return {"id": "999"}

        for target, name, value in [
            (self.d.client.http, "send_message", send_message),
            (D.voicemsg, "to_ogg", mock.AsyncMock(return_value=b"OggS fake opus")),
        ]:
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def test_voice_message_request_shape(self):
        out, code, commit = await self.d.cmd_send("Oi, terminei o deploy.", voice=True)
        self.assertEqual((out, code, commit), ("SENT", D.OK, None))
        [sent] = self.posted
        self.assertEqual(sent["channel_id"], self.d.dm.id)
        payload = sent["payload"]
        self.assertEqual(payload["flags"], 8192)
        self.assertNotIn("content", payload)  # Discord refuses voice messages that carry text
        [att] = payload["attachments"]
        self.assertEqual(att["id"], "0")
        self.assertTrue(att["filename"].endswith(".ogg"))
        self.assertEqual(sent["filename"], att["filename"])
        self.assertIsInstance(att["duration_secs"], float)
        self.assertAlmostEqual(att["duration_secs"], 0.5)
        wave = base64.b64decode(att["waveform"])
        self.assertTrue(1 <= len(wave) <= 256)
        self.assertEqual(sent["file"], b"OggS fake opus")
        self.assertNotIn("message_reference", payload)

    async def test_voice_message_to_a_friend_with_reply(self):
        friend = SimpleNamespace(id=FRIEND, name="friend")
        fdm = SimpleNamespace(id=50, recipient=friend)
        self.d._target = mock.AsyncMock(return_value=(friend, fdm))
        self.d._resolve_reply = mock.AsyncMock(return_value=123456789012345678)
        out, code, _ = await self.d.cmd_send("Oi!", to="friend", reply="last", voice=True)
        self.assertEqual((out, code), ("SENT to friend", D.OK))
        self.d._target.assert_awaited_once_with("friend")
        [sent] = self.posted
        self.assertEqual(sent["channel_id"], 50)
        ref = sent["payload"]["message_reference"]
        self.assertEqual((ref["message_id"], ref["channel_id"]), (123456789012345678, 50))

    async def test_voice_message_uses_pronounce_and_the_current_language(self):
        self.d.lang = "pt"
        # The real Speaker.pieces (markdown/link cleanup, `pronounce`, sentence split), without its models.
        cfg = SimpleNamespace(cfg={"pronounce": {"Getulio": "Getúlio"}})
        self.d.speaker.pieces = functools.partial(tts.Speaker.pieces, cfg)
        self.d.speaker.sentence = mock.Mock(wraps=self.d.speaker.sentence)
        out, _, _ = await self.d.cmd_send("Getulio, pronto.", voice=True)
        self.assertEqual(out, "SENT")
        self.d.speaker.sentence.assert_called_once_with("Getúlio, pronto.", "pt")
        self.assertEqual(self.d.lang, "pt")

    async def test_voice_message_guards(self):
        cases = [
            dict(text="hi", files=["/tmp/a.png"]),
            dict(text=""),
            dict(text="x" * (D.VOICE_MAX_CHARS + 1)),
        ]
        for kw in cases:
            out, code, commit = await self.d.cmd_send(voice=True, **kw)
            self.assertTrue(out.startswith("ERROR:"), out)
            self.assertEqual((code, commit), (D.ERROR, None))
        self.assertEqual(self.posted, [])

    async def test_voice_message_unknown_friend(self):
        with mock.patch.object(type(self.d.client), "friends", new_callable=mock.PropertyMock, return_value=[]):
            out, code, _ = await self.d.cmd_send("Oi!", to="nobody", voice=True)
        self.assertTrue(out.startswith("ERROR: no single friend"), out)
        self.assertEqual(code, D.ERROR)
        self.assertEqual(self.posted, [])

    async def test_voice_message_refused_by_discord_is_an_error(self):
        refusal = discord.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"), {"code": 50161, "message": "Voice messages need metadata"}
        )
        with mock.patch.object(self.d.client.http, "send_message", mock.AsyncMock(side_effect=refusal)):
            out, code, commit = await self.d.cmd_send("Oi!", voice=True)
        self.assertTrue(out.startswith("ERROR: Discord refused the voice message"), out)
        self.assertEqual((code, commit), (D.ERROR, None))

    async def test_encoding_failure_is_an_error(self):
        with mock.patch.object(D.voicemsg, "to_ogg", mock.AsyncMock(side_effect=RuntimeError("ffmpeg broke"))):
            out, code, _ = await self.d.cmd_send("Oi!", voice=True)
        self.assertIn("ffmpeg broke", out)
        self.assertEqual(code, D.ERROR)
        self.assertEqual(self.posted, [])

    async def test_text_send_reply_reference(self):
        """The real _send (now through _reference) still builds the same reply reference."""
        self.d._resolve_reply = mock.AsyncMock(return_value=123456789012345678)
        await self.d._send("hi", reply="last")
        ref = self.d.dm.send.await_args.kwargs["reference"]
        self.assertEqual((ref.message_id, ref.channel_id, ref.fail_if_not_exists), (123456789012345678, 10, False))
        self.d._resolve_reply.assert_awaited_once_with(self.d.dm, "last")
        await self.d._send("no reply")
        self.assertIsNone(self.d.dm.send.await_args.kwargs["reference"])
        self.assertEqual(self.d.dm.send.await_args.args, ("no reply",))

    async def test_text_send_is_unchanged(self):
        self.d._send = mock.AsyncMock()
        with mock.patch.object(D.voicemsg, "send", mock.AsyncMock()) as voice_send:
            out, code, commit = await self.d.cmd_send("plain text", files=["/tmp/a.txt"], reply="last")
        self.assertEqual((out, code, commit), ("SENT", D.OK, None))
        self.d._send.assert_awaited_once_with("plain text", ["/tmp/a.txt"], self.d.dm, "last")
        voice_send.assert_not_awaited()
        self.assertEqual(self.posted, [])


ALT = 3
USER_MSG, ALT_MSG = 1_300_000_000_000_004_821, 1_300_000_000_000_007_777


def reaction(user_id, channel_id, message_id=ALT_MSG, emoji="👍", guild_id=None, author=ALT):
    return SimpleNamespace(
        user_id=user_id, channel_id=channel_id, message_id=message_id, guild_id=guild_id,
        emoji=discord.PartialEmoji(name=emoji), message_author_id=author, event_type="REACTION_ADD",
    )


def history(*msgs):
    """dm.history(limit=...): the given messages, newest first."""
    def h(limit=100, **kw):
        async def gen():
            for m in msgs[:limit]:
                yield m
        return gen()
    return h


class ReactionTest(unittest.IsolatedAsyncioTestCase):
    """`alo react`, and the user's/friends' reactions arriving as inbox entries. No Discord."""

    make_daemon = DaemonTest.make_daemon
    add = DaemonTest.add

    async def asyncSetUp(self):
        await DaemonTest.asyncSetUp(self)
        self.alt = SimpleNamespace(id=ALT, name="alt")
        p = mock.patch.object(type(self.d.client), "user", new_callable=mock.PropertyMock, return_value=self.alt)
        p.start()
        self.addCleanup(p.stop)
        self.cache = {}
        self.d.client._connection._get_message = lambda mid: self.cache.get(mid)
        self.partial = SimpleNamespace(add_reaction=mock.AsyncMock(), remove_reaction=mock.AsyncMock())
        self.d.dm.get_partial_message = mock.Mock(return_value=self.partial)
        self.d.dm.history = history(
            dm_msg(ALT_MSG, self.alt, self.d.dm, "Posso fazer o deploy?"),
            dm_msg(USER_MSG, self.me, self.d.dm, "oi"),
        )
        self.d.dm.fetch_message = mock.AsyncMock(side_effect=lambda mid: dm_msg(mid, self.alt, self.d.dm, "fetched text"))
        self.friend = SimpleNamespace(id=FRIEND, name="friend")
        self.fdm = SimpleNamespace(
            id=50, recipient=self.friend,
            fetch_message=mock.AsyncMock(side_effect=lambda mid: dm_msg(mid, self.alt, self.fdm, "Topa jantar?")),
        )
        self.d.client.get_channel = lambda cid: {50: self.fdm, 10: self.d.dm}.get(cid)

    async def dispatch(self, *payloads):
        for p in payloads:  # back to back, like the gateway can deliver them
            self.d.client.dispatch("raw_reaction_add", p)
        await asyncio.sleep(0.01)

    # -- Claude reacts -------------------------------------------------------------------------

    async def test_react_last_is_the_users_latest_message(self):
        out, code, _ = await self.d.cmd_react("last", "👍")
        self.assertEqual((out, code), ("REACTED", D.OK))
        self.d.dm.get_partial_message.assert_called_once_with(USER_MSG)
        self.partial.add_reaction.assert_awaited_once_with("👍")

    async def test_react_by_short_and_full_id(self):
        for ref in ("7777", "#7777", str(ALT_MSG)):
            self.d.dm.get_partial_message.reset_mock()
            out, _, _ = await self.d.cmd_react(ref, "❤️")
            self.assertEqual(out, "REACTED")
            self.d.dm.get_partial_message.assert_called_once_with(ALT_MSG)

    async def test_react_remove(self):
        out, _, _ = await self.d.cmd_react("4821", "👍", remove=True)
        self.assertEqual(out, "REACTION_REMOVED")
        self.partial.remove_reaction.assert_awaited_once_with("👍", self.alt)
        self.partial.add_reaction.assert_not_awaited()

    async def test_react_in_a_friends_dm(self):
        self.fdm.history = history(dm_msg(99_000_000_000_000_001, self.friend, self.fdm, "hey"))
        self.fdm.get_partial_message = mock.Mock(return_value=self.partial)
        self.d._target = mock.AsyncMock(return_value=(self.friend, self.fdm))
        out, _, _ = await self.d.cmd_react("last", "😂", to="friend")
        self.assertEqual(out, "REACTED")
        self.d._target.assert_awaited_once_with("friend")
        self.fdm.get_partial_message.assert_called_once_with(99_000_000_000_000_001)

    async def test_react_errors(self):
        cases = [
            (("1234", "👍"), "no recent message in this DM matches react"),
            (("abc", "👍"), "react takes a message's #id or 'last'"),
            (("last", "thumbsup"), "isn't a unicode emoji"),
            (("last", ":+1:"), "isn't a unicode emoji"),
            (("last", "<:blob:123456789012345678>"), "isn't a unicode emoji"),
            (("last", "👍 ok"), "isn't a unicode emoji"),
        ]
        for args, expected in cases:
            out, code, _ = await self.d.cmd_react(*args)
            self.assertIn(expected, out)
            self.assertEqual(code, D.ERROR)
        with mock.patch.object(type(self.d.client), "friends", new_callable=mock.PropertyMock, return_value=[]):
            out, code, _ = await self.d.cmd_react("last", "👍", to="nobody")
        self.assertTrue(out.startswith("ERROR: no single friend"), out)
        self.partial.add_reaction.assert_not_awaited()

    async def test_react_discord_errors(self):
        resp = SimpleNamespace(status=404, reason="Not Found")
        self.partial.add_reaction.side_effect = discord.NotFound(resp, {"code": 10008, "message": "Unknown Message"})
        out, code, _ = await self.d.cmd_react(str(ALT_MSG), "👍")
        self.assertIn("doesn't exist", out)
        self.assertEqual(code, D.ERROR)
        resp = SimpleNamespace(status=400, reason="Bad Request")
        self.partial.add_reaction.side_effect = discord.HTTPException(resp, {"code": 10014, "message": "Unknown Emoji"})
        out, code, _ = await self.d.cmd_react(str(ALT_MSG), "👍")
        self.assertIn("refused the reaction", out)
        self.assertEqual(code, D.ERROR)

    # -- reactions arriving --------------------------------------------------------------------

    async def test_users_reaction_on_a_cached_message(self):
        self.cache[ALT_MSG] = dm_msg(ALT_MSG, self.alt, self.d.dm, "Posso fazer o deploy agora?\nSó falta o ok.")
        await self.dispatch(reaction(ME, 10))
        [entry] = self.d.inbox
        self.assertEqual(entry["who"], "USER")
        self.assertEqual(entry["text"], '[reacted 👍 to your message #7777: "Posso fazer o deploy agora? Só falta o ok."]')
        self.d.dm.fetch_message.assert_not_awaited()

    async def test_users_reaction_on_their_own_uncached_message_is_fetched(self):
        long = "x" * 200
        self.d.dm.fetch_message = mock.AsyncMock(return_value=dm_msg(USER_MSG, self.me, self.d.dm, long))
        await self.dispatch(reaction(ME, 10, message_id=USER_MSG, emoji="😂", author=ME))
        [entry] = self.d.inbox
        self.assertTrue(entry["text"].startswith("[reacted 😂 to their own message #4821: \"xxx"))
        quoted = entry["text"].split(': "', 1)[1][: -len('"]')]
        self.assertEqual(len(quoted), 80)
        self.assertTrue(quoted.endswith("..."))
        self.d.dm.fetch_message.assert_awaited_once_with(USER_MSG)

    async def test_reaction_still_arrives_when_fetching_fails(self):
        self.d.dm.fetch_message = mock.AsyncMock(side_effect=RuntimeError("network"))
        await self.dispatch(reaction(ME, 10))
        [entry] = self.d.inbox
        self.assertEqual(entry["text"], "[reacted 👍 to your message #7777]")

    async def test_voice_message_snippet(self):
        voice = SimpleNamespace(is_voice_message=lambda: True)
        self.cache[ALT_MSG] = dm_msg(ALT_MSG, self.alt, self.d.dm, attachments=[voice])
        await self.dispatch(reaction(ME, 10))
        self.assertIn('"[voice message]"', self.d.inbox[0]["text"])

    async def test_contacted_friends_reaction_is_callee(self):
        self.d._state["contacted"] = [FRIEND]
        await self.dispatch(reaction(FRIEND, 50))
        [entry] = self.d.inbox
        self.assertEqual(entry["who"], "CALLEE friend")
        self.assertEqual(entry["text"], '[reacted 👍 to your message #7777: "Topa jantar?"]')

    async def test_ignored_reactions(self):
        self.d._state["contacted"] = [FRIEND]
        await self.dispatch(
            reaction(99, 10),  # a stranger, in the user's DM
            reaction(99, 60),  # a stranger, in their own DM
            reaction(ALT, 10),  # the alt itself
            reaction(ME, 77),  # the user, somewhere else
            reaction(ME, 10, guild_id=5),  # the user, in a server
            reaction(FRIEND, 10),  # a contacted friend, but not in their own DM
        )
        self.assertEqual(self.d.inbox, [])

    async def test_ignores_contacted_friend_in_a_group_dm(self):
        self.d._state["contacted"] = [FRIEND]
        self.d.client.get_channel = lambda cid: SimpleNamespace(id=cid, recipients=[self.friend, self.me])
        await self.dispatch(reaction(FRIEND, 60))
        self.assertEqual(self.d.inbox, [])

    async def test_two_reactions_on_one_message_are_two_entries(self):
        await self.dispatch(reaction(ME, 10), reaction(ME, 10, emoji="❤️"))
        self.assertEqual(len(self.d.inbox), 2)
        self.assertEqual(len({m["id"] for m in self.d.inbox}), 2)
        self.assertIn("👍", self.d.inbox[0]["text"])
        self.assertIn("❤️", self.d.inbox[1]["text"])

    async def test_reaction_ids_sort_after_earlier_messages(self):
        await self.add(USER_MSG, "a message from before")
        await self.dispatch(reaction(ME, 10))
        self.assertEqual(self.d.inbox[0]["id"], USER_MSG)
        self.assertGreater(self.d.inbox[1]["id"], USER_MSG)

    async def test_a_reaction_answers_an_ask(self):
        sent_id = discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5))
        self.d._send = mock.AsyncMock(return_value=SimpleNamespace(id=sent_id))
        self.cache[sent_id] = dm_msg(sent_id, self.alt, self.d.dm, "Posso fazer o deploy?")
        task = asyncio.create_task(self.d.cmd_ask("Posso fazer o deploy?", timeout=3))
        await asyncio.sleep(0.05)
        await self.dispatch(reaction(ME, 10, message_id=sent_id))
        self.d.last_message_at = 0  # skip the 3 s "still typing" grace
        out, code, commit = await asyncio.wait_for(task, 2)
        self.assertEqual(code, D.OK)
        self.assertIn('USER (', out)
        self.assertIn('[reacted 👍 to your message', out)
        self.assertNotIn("sent before your message", out)
        commit()
        self.assertEqual(self.d.inbox, [])


class ConfirmTest(unittest.IsolatedAsyncioTestCase):
    """`ask --confirm`: ✅/❌ put on the question, which answers end it, and the alt's own reactions
    taken off afterwards whatever happened."""

    make_daemon = DaemonTest.make_daemon
    add = DaemonTest.add
    dispatch = ReactionTest.dispatch

    async def asyncSetUp(self):
        await ReactionTest.asyncSetUp(self)
        self.sent_id = discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5))
        self.question = SimpleNamespace(id=self.sent_id, add_reaction=mock.AsyncMock(), remove_reaction=mock.AsyncMock())
        self.d._send = mock.AsyncMock(return_value=self.question)
        self.cache[self.sent_id] = dm_msg(self.sent_id, self.alt, self.d.dm, "Posso fazer o deploy?")

    async def ask(self, timeout=3):
        task = asyncio.create_task(self.d.cmd_ask("Posso fazer o deploy?", timeout=timeout, confirm=True))
        await asyncio.sleep(0.05)
        return task

    async def answer(self, task, *payloads):
        await self.dispatch(*payloads)
        self.d.last_message_at = 0  # skip the 3 s "still typing" grace
        return await asyncio.wait_for(task, 2)

    def assert_reactions_cleaned_up(self):
        self.assertEqual(self.question.add_reaction.await_args_list, [mock.call("✅"), mock.call("❌")])
        self.assertEqual(
            self.question.remove_reaction.await_args_list, [mock.call("✅", self.alt), mock.call("❌", self.alt)]
        )

    async def test_check_confirms(self):
        out, code, commit = await self.answer(await self.ask(), reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        lines = out.splitlines()
        self.assertEqual(lines[:2], ["CONFIRMED", "SENT"])
        self.assertIn('[reacted ✅ to your message', lines[2])
        self.assertEqual(code, D.OK)
        self.assert_reactions_cleaned_up()
        commit()
        self.assertEqual(self.d.inbox, [])

    async def test_cross_declines(self):
        out, code, _ = await self.answer(await self.ask(), reaction(ME, 10, message_id=self.sent_id, emoji="❌"))
        self.assertEqual(out.splitlines()[0], "DECLINED")
        self.assertEqual(code, D.OK)
        self.assert_reactions_cleaned_up()

    async def test_the_last_answer_counts(self):
        out, _, _ = await self.answer(
            await self.ask(),
            reaction(ME, 10, message_id=self.sent_id, emoji="✅"),
            reaction(ME, 10, message_id=self.sent_id, emoji="❌"),
        )
        self.assertEqual(out.splitlines()[0], "DECLINED")
        self.assertIn("✅", out)  # both lines are shown

    async def test_text_answer(self):
        task = await self.ask()
        await self.add(self.sent_id + 1000, "sim, mas só depois das 18h")
        out, code, commit = await asyncio.wait_for(task, 2)
        self.assertEqual(out.splitlines()[:2], ["ANSWERED_IN_TEXT", "SENT"])
        self.assertIn("só depois das 18h", out)
        self.assertEqual(code, D.OK)
        self.assert_reactions_cleaned_up()

    async def test_other_reactions_do_not_end_it_and_stay_queued(self):
        other = self.sent_id - 50  # an older message
        task = await self.ask(timeout=0.6)
        await self.dispatch(
            reaction(ME, 10, message_id=self.sent_id, emoji="👍"),  # the question, but not ✅/❌
            reaction(ME, 10, message_id=other, emoji="✅"),  # ✅, but on another message
        )
        self.d.last_message_at = 0
        await asyncio.sleep(0.1)
        self.assertFalse(task.done())
        out, code, commit = await asyncio.wait_for(task, 2)
        self.assertEqual(out, "SENT\nNO_REPLY (waited 1s)")
        self.assertEqual((code, commit), (D.SILENCE, None))
        self.assertEqual(len(self.d.inbox), 2)  # kept for inbox/events
        self.assert_reactions_cleaned_up()

    async def test_stray_reactions_come_along_with_the_answer(self):
        task = await self.ask()
        await self.dispatch(reaction(ME, 10, message_id=self.sent_id, emoji="👍"))
        out, _, commit = await self.answer(task, reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        self.assertEqual(out.splitlines()[0], "CONFIRMED")
        self.assertIn("👍", out)
        commit()
        self.assertEqual(self.d.inbox, [])

    async def test_events_stream_does_not_take_what_the_confirm_ask_waits_on(self):
        writer = FakeWriter()
        stream = asyncio.create_task(self.d._stream_events(FakeReader(), writer))
        self.addCleanup(stream.cancel)
        await asyncio.sleep(0.05)
        task = await self.ask(timeout=0.6)
        await self.dispatch(reaction(ME, 10, message_id=self.sent_id, emoji="👍"))
        self.assertNotIn("👍".encode(), writer.data)  # held while the ask runs
        out, _, _ = await asyncio.wait_for(task, 2)
        self.assertIn("NO_REPLY", out)
        await asyncio.sleep(0.1)
        self.assertIn("👍".encode(), writer.data)  # delivered by the stream once the ask is over
        self.assertEqual(self.d.inbox, [])

    async def ask_and_commit(self, timeout=3):
        """Like the socket handler: commit right after the reply, with no await in between."""
        out, code, commit = await self.d.cmd_ask("Posso fazer o deploy?", timeout=timeout, confirm=True)
        if commit:
            commit()
        return out, code

    def open_stream(self):
        writer = FakeWriter()
        stream = asyncio.create_task(self.d._stream_events(FakeReader(), writer))
        self.addCleanup(stream.cancel)
        return writer

    async def test_events_stream_does_not_take_the_answer_while_reactions_come_off(self):
        writer = self.open_stream()

        async def slow(*a):
            await asyncio.sleep(0.05)  # a real HTTP call yields to the loop

        self.question.remove_reaction.side_effect = slow
        task = asyncio.create_task(self.ask_and_commit())
        await asyncio.sleep(0.05)
        await self.dispatch(reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        self.d.last_message_at = 0
        out, code = await asyncio.wait_for(task, 2)
        self.assertEqual(out.splitlines()[0], "CONFIRMED")
        await asyncio.sleep(0.1)
        self.assertNotIn("✅".encode(), writer.data)  # delivered once, by the ask
        self.assertEqual(self.d.inbox, [])

    async def test_a_click_while_the_reactions_go_on_still_answers(self):
        writer = self.open_stream()

        async def slow(*a):
            await asyncio.sleep(0.05)

        self.question.add_reaction.side_effect = slow
        task = asyncio.create_task(self.ask_and_commit())
        await asyncio.sleep(0.07)  # ✅ is on, ❌ is still being added
        await self.dispatch(reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        self.d.last_message_at = 0
        out, _ = await asyncio.wait_for(task, 3)
        self.assertEqual(out.splitlines()[0], "CONFIRMED")
        self.assertNotIn("✅".encode(), writer.data)

    async def test_a_click_counts_even_if_this_macs_clock_is_behind(self):
        self.d._last_synthetic_id = 0
        with mock.patch.object(self.d, "_synthetic_id", return_value=self.sent_id - 1000):
            out, _, _ = await self.answer(await self.ask(), reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        self.assertEqual(out.splitlines()[0], "CONFIRMED")

    async def test_removal_failure_keeps_the_answer(self):
        refusal = discord.HTTPException(SimpleNamespace(status=500, reason="oops"), "server error")
        self.question.remove_reaction.side_effect = refusal
        out, code, _ = await self.answer(await self.ask(), reaction(ME, 10, message_id=self.sent_id, emoji="✅"))
        self.assertEqual(out.splitlines()[0], "CONFIRMED")
        self.assertEqual(code, D.OK)
        self.assertEqual(self.question.remove_reaction.await_count, 2)  # tried both

    async def test_failing_to_add_reactions_still_waits_for_text(self):
        self.question.add_reaction.side_effect = [None, RuntimeError("rate limited")]
        task = await self.ask()
        await self.add(self.sent_id + 1000, "pode")
        out, _, _ = await asyncio.wait_for(task, 2)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ["ANSWERED_IN_TEXT", "SENT"])
        self.assertTrue(lines[2].startswith("NOTE: couldn't put ✅/❌"))
        self.question.remove_reaction.assert_awaited_once_with("✅", self.alt)  # only what was added

    async def test_refused_with_to_or_without_text(self):
        for kw in (dict(text="Posso?", to="friend"), dict(text="  ")):
            out, code, commit = await self.d.cmd_ask(confirm=True, timeout=1, **kw)
            self.assertTrue(out.startswith("ERROR:"), out)
            self.assertEqual((code, commit), (D.ERROR, None))
        self.d._send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
