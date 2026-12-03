"""The call-me daemon.

Stays logged in on the alt account, owns the Discord connection and any active call, keeps an
inbox of the user's DMs, and serves `callme` CLI requests over a Unix socket in ~/.cache/call-me.
Started on demand by the CLI; exits after a couple of idle hours.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import fcntl
import json
import logging
import os
import signal
import time
import traceback
from dataclasses import dataclass
from pathlib import Path

from .common import STATE_DIR, load_opus, require_config, voice_for
from .stt import Transcriber
from .tts import synthesize
from .voice import Listener, Utterance, play_pcm, ring_and_wait, user_in_call, wait_encrypted

SOCK = STATE_DIR / "daemon.sock"
LOCK = STATE_DIR / "daemon.lock"
LOG = STATE_DIR / "daemon.log"
STATE_FILE = STATE_DIR / "state.json"
ATTACH_DIR = STATE_DIR / "attachments"

IDLE_EXIT = 2 * 3600  # daemon exits after this long with no requests and no call
CALL_IDLE_HANGUP = 10 * 60  # hang up if Claude sends no call command for this long
HANGUP_DEBOUNCE = 2.0  # the user must be out of the call this long before we call it a hang-up
DM_CHUNK = 1900

# Exit codes the CLI passes through.
OK, ERROR, NO_ANSWER, HUNG_UP, SILENCE = 0, 1, 2, 3, 4

log = logging.getLogger("callme")


def _hhmm(ts: dt.datetime | None = None) -> str:
    ts = ts or dt.datetime.now(dt.timezone.utc)
    return ts.astimezone().strftime("%H:%M")


@dataclass
class Heard:
    text: str
    lang: str | None
    started: float
    ended: float


class Call:
    def __init__(self, dm, uid: int, vc, listener: Listener):
        self.dm = dm
        self.uid = uid
        self.vc = vc
        self.listener = listener
        self.heard: list[Heard] = []
        self.consumed = 0
        self.pending = 0  # utterances still being transcribed
        self.ended: str | None = None
        self.changed = asyncio.Condition()
        self.started = time.monotonic()
        self.last_activity = time.monotonic()
        self.left_since: float | None = None


class Daemon:
    def __init__(self, cfg: dict):
        import discord

        self.cfg = cfg
        self.uid = int(cfg["user_id"])
        self.client = discord.Client()
        self.stt = Transcriber()
        self.user = None
        self.dm = None
        self.call: Call | None = None
        self.call_lock = asyncio.Lock()
        self.inbox: list[dict] = []
        self.inbox_cond = asyncio.Condition()
        self.last_typing = 0.0
        self.last_message_at = 0.0
        self.lang: str | None = cfg.get("lang")
        self.active_requests = 0
        self.msg_waiters = 0  # ask/wait calls in progress; the events stream leaves messages to them
        self.last_request = time.monotonic()
        self.started_at = time.monotonic()
        self.server: asyncio.base_events.Server | None = None
        self.stopping = asyncio.Event()
        self._ready_once = False
        self._state = self._load_state()

        c = self.client
        c.event(self.on_ready)
        c.event(self.on_message)
        c.event(self.on_typing)

    # -- persistence ---------------------------------------------------------------------------

    def _load_state(self) -> dict:
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}

    def _save_state(self) -> None:
        STATE_FILE.write_text(json.dumps(self._state))

    # -- discord events ------------------------------------------------------------------------

    async def on_ready(self):
        if self._ready_once:
            return
        self._ready_once = True
        self.user = self.client.get_user(self.uid) or await self.client.fetch_user(self.uid)
        self.dm = self.user.dm_channel or await self.user.create_dm()
        await self._catch_up()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if SOCK.exists():
            SOCK.unlink()
        self.server = await asyncio.start_unix_server(self._handle, path=str(SOCK))
        os.chmod(SOCK, 0o600)
        asyncio.create_task(self._ticker())
        log.warning("ready as %s; reaching %s", self.client.user, self.user)

    async def _catch_up(self):
        """Pick up DMs the user sent while the daemon wasn't running."""
        import discord

        last_seen = self._state.get("last_seen")
        if not last_seen:
            self._state["last_seen"] = self.dm.last_message_id or discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))
            self._save_state()
            return
        async for msg in self.dm.history(limit=50, after=discord.Object(id=last_seen), oldest_first=True):
            if msg.author.id == self.uid:
                await self._ingest(msg)

    async def on_message(self, msg):
        if self.dm is None or msg.channel.id != self.dm.id or msg.author.id != self.uid:
            return
        await self._ingest(msg)

    async def on_typing(self, channel, user, when):
        if self.dm is not None and channel.id == self.dm.id and user.id == self.uid:
            self.last_typing = time.monotonic()

    async def _ingest(self, msg):
        import discord

        if msg.type == discord.MessageType.call:
            # Discord posts a call message in the DM when the user starts a call.
            ended = msg.call is not None and msg.call.ended_timestamp is not None
            if ended:
                text = "[called you on Discord (missed call)]"
            else:
                text = '[is calling you on Discord right now. `callme call "..."` joins the call]'
            await self._add_inbox(msg.id, text, msg.created_at)
            return
        parts = [msg.content] if msg.content else []
        for att in msg.attachments:
            ATTACH_DIR.mkdir(parents=True, exist_ok=True)
            path = ATTACH_DIR / f"{msg.id}_{Path(att.filename).name}"
            try:
                await att.save(path)
            except Exception as e:
                parts.append(f"[attachment {att.filename}: download failed: {e}]")
                continue
            is_voice = (att.content_type or "").startswith("audio/") or getattr(att, "is_voice_message", lambda: False)()
            if is_voice:
                try:
                    text, lang = await self.stt.file(str(path))
                    if lang:
                        self.lang = lang
                    parts.append(f"[voice message] {text or '(nothing intelligible)'}")
                except Exception as e:
                    parts.append(f"[voice message saved to {path}; transcription failed: {e}]")
            else:
                parts.append(f"[attachment saved to {path}]")
        await self._add_inbox(msg.id, " ".join(parts) or "[empty message]", msg.created_at)

    async def _add_inbox(self, msg_id: int, text: str, created: dt.datetime):
        async with self.inbox_cond:
            self.inbox.append({"id": msg_id, "text": text, "at": _hhmm(created)})
            self.last_message_at = time.monotonic()
            self.inbox_cond.notify_all()

    # -- background ticker ---------------------------------------------------------------------

    async def _ticker(self):
        while not self.stopping.is_set():
            await asyncio.sleep(0.1)
            try:
                await self._tick()
            except Exception:
                log.exception("ticker")

    async def _tick(self):
        call = self.call
        now = time.monotonic()
        if call is not None and call.ended is None:
            call.listener.poll()
            for utt in call.listener.drain():
                call.pending += 1
                asyncio.create_task(self._transcribe(call, utt))
            if not call.vc.is_connected():
                await self._end_call(call, "dropped")
            elif not user_in_call(call.dm, call.uid):
                call.left_since = call.left_since or now
                if now - call.left_since >= HANGUP_DEBOUNCE:
                    await self._end_call(call, "hung_up")
            else:
                call.left_since = None
            if call.ended is None and self.active_requests == 0 and now - call.last_activity > CALL_IDLE_HANGUP:
                await self._end_call(call, "idle")
                try:
                    await self.dm.send("(Claude hung up: the call was idle for 10 minutes.)")
                except Exception:
                    pass
        if (self.call is None or self.call.ended) and self.active_requests == 0 and now - self.last_request > IDLE_EXIT:
            log.warning("idle for %ss, exiting", IDLE_EXIT)
            self.stopping.set()

    async def _transcribe(self, call: Call, utt: Utterance):
        text, lang = "", None
        try:
            text, lang = await self.stt.pcm(utt.pcm)
        except Exception:
            log.exception("transcription failed")
        async with call.changed:
            call.pending -= 1
            if text:
                call.heard.append(Heard(text, lang, utt.started, utt.ended))
                if call.uid == self.uid and lang and lang in {**self.cfg.get("voices", {}), "en": 1, "pt": 1}:
                    self.lang = lang
            call.changed.notify_all()

    async def _end_call(self, call: Call, reason: str):
        if call.ended:
            return
        call.ended = reason
        try:
            if call.vc.is_listening():
                call.vc.stop_listening()
        except Exception:
            pass
        try:
            await call.vc.disconnect(force=True)
        except Exception:
            log.exception("disconnect")
        async with call.changed:
            call.changed.notify_all()
        log.warning("call ended: %s", reason)

    # -- socket server ---------------------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        commit = None
        try:
            line = await reader.readline()
            if not line.strip():
                return  # a liveness probe from the CLI
            req = json.loads(line)
            if req.get("cmd") == "events":
                await self._stream_events(reader, writer)
                return
            self.active_requests += 1
            self.last_request = time.monotonic()
            try:
                out, code, commit = await self._dispatch(req)
            except Exception as e:
                log.exception("request %s failed", req.get("cmd"))
                out, code, commit = f"ERROR: {e!r}", ERROR, None
            finally:
                self.active_requests -= 1
                self.last_request = time.monotonic()
            writer.write(json.dumps({"out": out, "code": code}).encode() + b"\n")
            await writer.drain()
            # Only mark messages/utterances as read once the CLI actually received them.
            if commit:
                commit()
        except (ConnectionError, BrokenPipeError):
            log.warning("client went away before the reply was delivered")
        except Exception:
            log.exception("handler")
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _dispatch(self, req: dict):
        cmd = req.get("cmd")
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            return f"ERROR: unknown command {cmd!r}", ERROR, None
        args = {k: v for k, v in req.items() if k != "cmd"}
        return await handler(**args)

    # -- DM commands -----------------------------------------------------------------------------

    async def _send(self, text: str, files: list[str] | None = None):
        import discord

        chunks = [text[i : i + DM_CHUNK] for i in range(0, len(text), DM_CHUNK)] or [""]
        sent = None
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            dfiles = [discord.File(f) for f in (files or [])] if last else None
            if not chunk and not dfiles:
                continue
            sent = await self.dm.send(chunk or None, files=dfiles or None)
        return sent

    def _format_msgs(self, msgs: list[dict], before_id: int | None = None) -> str:
        lines = []
        for m in msgs:
            tag = " (sent before your message)" if before_id and m["id"] < before_id else ""
            text = " ⏎ ".join(m["text"].splitlines())
            lines.append(f"USER ({m['at']}){tag}: {text}")
        return "\n".join(lines)

    def _commit_msgs(self, msgs: list[dict]):
        def commit():
            ids = {m["id"] for m in msgs}
            self.inbox = [m for m in self.inbox if m["id"] not in ids]
            if msgs:
                self._state["last_seen"] = max(self._state.get("last_seen") or 0, max(ids))
                self._save_state()

        return commit

    async def _wait_msgs(self, timeout: float, after_id: int = 0) -> list[dict]:
        self.msg_waiters += 1
        try:
            return await self._wait_msgs_inner(timeout, after_id)
        finally:
            self.msg_waiters -= 1
            async with self.inbox_cond:
                self.inbox_cond.notify_all()

    async def _wait_msgs_inner(self, timeout: float, after_id: int = 0) -> list[dict]:
        deadline = time.monotonic() + timeout
        async with self.inbox_cond:
            while not any(m["id"] > after_id for m in self.inbox):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                try:
                    await asyncio.wait_for(self.inbox_cond.wait(), remaining)
                except asyncio.TimeoutError:
                    return []
        # The user often sends a few messages in a row: keep collecting while they're still typing.
        grace_end = time.monotonic() + 45
        while time.monotonic() < grace_end:
            now = time.monotonic()
            if now - self.last_message_at >= 3 and now - self.last_typing >= 8:
                break
            await asyncio.sleep(0.5)
        return list(self.inbox)

    async def _stream_events(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """`callme events`: push one line per DM / incoming call as it arrives, for Claude Code's Monitor.

        Each message is marked read once written. While an ask/wait is in progress, messages are
        left for it instead, so the same message is never delivered twice.
        """
        self.active_requests += 1
        eof = asyncio.create_task(reader.read())  # completes when the CLI side disconnects
        try:
            writer.write(b"LISTENING for Discord messages from the user\n")
            await writer.drain()
            while not eof.done():
                async with self.inbox_cond:
                    try:
                        await asyncio.wait_for(
                            self.inbox_cond.wait_for(lambda: bool(self.inbox) and self.msg_waiters == 0),
                            timeout=1.0,
                        )
                    except asyncio.TimeoutError:
                        continue
                    msgs = list(self.inbox)
                lines = self._format_msgs(msgs).splitlines()
                # One event per message: fold any newline inside a message onto one line.
                out = "".join(line + "\n" for line in lines)
                writer.write(out.encode())
                await writer.drain()
                self._commit_msgs(msgs)()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            eof.cancel()
            self.active_requests -= 1
            self.last_request = time.monotonic()
            try:
                writer.close()
            except Exception:
                pass

    async def cmd_send(self, text: str, files: list[str] | None = None):
        await self._send(text, files)
        return "SENT", OK, None

    async def cmd_inbox(self):
        msgs = list(self.inbox)
        if not msgs:
            return "NO_MESSAGES", OK, None
        return self._format_msgs(msgs), OK, self._commit_msgs(msgs)

    async def cmd_wait(self, timeout: float = 540):
        msgs = await self._wait_msgs(timeout)
        if not msgs:
            return f"NO_REPLY (waited {timeout:.0f}s)", SILENCE, None
        return self._format_msgs(msgs), OK, self._commit_msgs(msgs)

    async def cmd_ask(self, text: str, timeout: float = 540, files: list[str] | None = None):
        sent = await self._send(text, files)
        msgs = await self._wait_msgs(timeout, after_id=sent.id if sent else 0)
        if not msgs:
            return f"SENT\nNO_REPLY (waited {timeout:.0f}s)", SILENCE, None
        return "SENT\n" + self._format_msgs(msgs, before_id=sent.id if sent else None), OK, self._commit_msgs(msgs)

    # -- call commands ---------------------------------------------------------------------------

    def _live_call(self) -> Call | None:
        call = self.call
        return call if call is not None and call.ended is None else None

    async def _tts(self, text: str, lang: str | None) -> bytes:
        if lang:
            self.lang = lang
        lang = lang or self.lang
        return await asyncio.get_running_loop().run_in_executor(None, synthesize, text, lang, self.cfg)

    def _format_heard(self, call: Call, since: float | None) -> tuple[str, int]:
        n = len(call.heard)
        lines = []
        # Only the configured user's speech is labelled USER; anyone else called with --to is
        # labelled by name so their words are never mistaken for the user's instructions.
        who = "USER" if call.uid == self.uid else f"CALLEE {call.dm.recipient.name}"
        for h in call.heard[call.consumed : n]:
            tag = " (said before your last line)" if since is not None and h.ended < since else ""
            lang = f" [{h.lang}]" if h.lang else ""
            lines.append(f"{who}{lang}{tag}: {h.text}")
        return "\n".join(lines), n

    def _commit_heard(self, call: Call, n: int):
        def commit():
            call.consumed = max(call.consumed, n)

        return commit

    async def _collect_reply(self, call: Call, since: float, wait: float):
        """Wait for the user to say something that ends after `since`, then return everything unread."""
        deadline = time.monotonic() + wait
        async with call.changed:
            while True:
                if call.ended:
                    break
                fresh = any(h.ended >= since for h in call.heard[call.consumed :])
                speaking = call.listener.is_speaking()
                if fresh and not speaking and call.pending == 0:
                    break
                if time.monotonic() >= deadline and not speaking and call.pending == 0:
                    break
                try:
                    await asyncio.wait_for(call.changed.wait(), 0.25)
                except asyncio.TimeoutError:
                    pass
        call.last_activity = time.monotonic()
        text, n = self._format_heard(call, since)
        if call.ended:
            out = "\n".join(filter(None, [text, f"HUNG_UP ({call.ended})"]))
            return out, HUNG_UP, self._commit_heard(call, n)
        if not any(h.ended >= since for h in call.heard[call.consumed : n]):
            out = "\n".join(filter(None, [text, f"SILENCE (no reply in {wait:.0f}s; the user is still on the call)"]))
            return out, SILENCE, self._commit_heard(call, n)
        return text, OK, self._commit_heard(call, n)

    async def _speak(self, call: Call, pcm: bytes) -> bool:
        call.last_activity = time.monotonic()
        try:
            await play_pcm(call.vc, pcm)
        except Exception:
            if call.ended:
                return False
            raise
        call.last_activity = time.monotonic()
        return call.ended is None

    async def _target(self, to: str | None):
        """(user, dm) for `to` (a friend's username, display name or id), or the configured user."""
        if not to:
            return self.user, self.dm
        needle = to.lower().lstrip("@")
        matches = [
            r.user
            for r in self.client.friends
            if needle in (str(r.user.id), r.user.name.lower(), (r.user.global_name or "").lower())
        ]
        if len(matches) != 1:
            names = ", ".join(sorted(r.user.name for r in self.client.friends))
            raise LookupError(f"no single friend of the alt matches {to!r} (friends: {names})")
        user = matches[0]
        return user, user.dm_channel or await user.create_dm()

    async def cmd_call(self, text: str, ring: float = 45, wait: float = 60, lang: str | None = None, to: str | None = None):
        from discord.ext.native_voice import VoiceClient

        try:
            user, dm = await self._target(to)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        async with self.call_lock:
            if self._live_call():
                return "ERROR: already in a call; use `callme say`", ERROR, None
            for vc in list(self.client.voice_clients):
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            asyncio.create_task(self.stt.warm())
            pcm = await self._tts(text, lang)
            vc = await dm.connect(cls=VoiceClient, timeout=30)
            result = await ring_and_wait(dm, user.id, ring)
            if result.outcome != "answered":
                try:
                    if dm.call:
                        await dm.call.stop_ringing()
                except Exception:
                    pass
                await vc.disconnect(force=True)
                hint = "" if result.saw_ringing else f" Discord never showed {user.name} as ringing."
                return f"{result.outcome.upper()} after {result.waited:.0f}s.{hint}", NO_ANSWER, None

            listener = Listener(user.id)
            listener.attach(vc)
            call = self.call = Call(dm, user.id, vc, listener)
            if not await wait_encrypted(vc):
                log.warning("DAVE not ready after 6s; speaking anyway")
            await asyncio.sleep(0.3)
            since = time.monotonic()
            if not await self._speak(call, pcm):
                return f"HUNG_UP ({call.ended})", HUNG_UP, None
            out, code, commit = await self._collect_reply(call, since, wait)
            who = "" if user.id == self.uid else f" ({user.name})"
            return f"ANSWERED{who} after {result.waited:.0f}s\n{out}", code, commit

    async def cmd_say(self, text: str, wait: float = 60, listen: bool = True, lang: str | None = None):
        async with self.call_lock:
            call = self._live_call()
            if not call:
                return "NOT_IN_CALL (the call has ended; use `callme call` to ring again)", HUNG_UP, None
            pcm = await self._tts(text, lang)
            since = time.monotonic()
            if not await self._speak(call, pcm):
                text_, n = self._format_heard(call, since)
                return "\n".join(filter(None, [text_, f"HUNG_UP ({call.ended})"])), HUNG_UP, self._commit_heard(call, n)
            if not listen:
                text_, n = self._format_heard(call, since)
                return text_ or "SAID", OK, self._commit_heard(call, n)
            return await self._collect_reply(call, since, wait)

    async def cmd_listen(self, wait: float = 60):
        async with self.call_lock:
            call = self._live_call()
            if not call:
                return "NOT_IN_CALL", HUNG_UP, None
            return await self._collect_reply(call, 0.0, wait)

    async def cmd_hangup(self, text: str | None = None, lang: str | None = None):
        call = self._live_call()
        if not call:
            return "NOT_IN_CALL", OK, None
        if text:
            await self._speak(call, await self._tts(text, lang))
        heard, n = self._format_heard(call, None)
        await self._end_call(call, "hung up by Claude")
        return "\n".join(filter(None, [heard, "HUNG_UP"])), OK, self._commit_heard(call, n)

    # -- misc ------------------------------------------------------------------------------------

    async def cmd_status(self):
        call = self._live_call()
        lines = [
            f"alt: {self.client.user} -> user: {self.user} ({self.uid})",
            f"daemon up {int(time.monotonic() - self.started_at)}s; unread DMs: {len(self.inbox)}",
            f"speaking language: {self.lang or 'en (default)'} (voice {voice_for(self.lang, self.cfg)})",
        ]
        if call:
            lines.append(
                f"in a call with {call.dm.recipient} for {int(time.monotonic() - call.started)}s; unread lines: {len(call.heard) - call.consumed}; "
                f"{call.listener.stats()}"
            )
        else:
            lines.append("not in a call")
        return "\n".join(lines), OK, None

    async def cmd_stop(self):
        if self.server:
            self.server.close()  # refuse new requests right away
        asyncio.get_running_loop().call_later(0.2, self.stopping.set)
        return "STOPPING", OK, None

    async def main(self):
        token = self.cfg["token"]
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        runner = asyncio.create_task(self.client.start(token))
        stopper = asyncio.create_task(self.stopping.wait())
        done, _ = await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if runner in done and runner.exception():
            log.error("discord client stopped: %r", runner.exception())
        call = self._live_call()
        if call:
            await self._end_call(call, "daemon stopping")
        if self.server:
            self.server.close()
        await self.client.close()
        if SOCK.exists():
            SOCK.unlink()


def run() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("call-me daemon already running")
        return 0
    lock.write(str(os.getpid()))
    lock.flush()

    logging.basicConfig(
        filename=LOG,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = require_config()
    load_opus()
    try:
        asyncio.run(Daemon(cfg).main())
    except Exception:
        logging.getLogger("callme").error("daemon crashed:\n%s", traceback.format_exc())
        return 1
    return 0
