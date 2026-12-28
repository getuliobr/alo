"""The alo daemon.

Stays logged in on the alt account, owns the Discord connection and any active call, keeps an
inbox of the user's DMs, and serves `alo` CLI requests over a Unix socket in ~/.cache/alo.
Started on demand by the CLI; exits after a couple of idle hours.
"""

from __future__ import annotations

import asyncio
import collections
import datetime as dt
import fcntl
import io
import json
import logging
import os
import random
import re
import signal
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from . import mlx_worker, music, voicemsg
from .brain import Answer, Brain, BrainError, system_prompt
from .common import LOG, SOCK, STATE_DIR, load_opus, require_config, voice_for
from .stt import Transcriber, guess_lang
from .tts import Speaker
from .turn import SmartTurn, make_vad, pcm16_to_float
from .voice import END_SILENCE, GroupListener, Listener, RingResult, Utterance, play_pcm, play_stream, ring_and_wait, user_in_call, wait_encrypted

LOCK = STATE_DIR / "daemon.lock"
STATE_FILE = STATE_DIR / "state.json"
TIMINGS = STATE_DIR / "timings.jsonl"  # per-turn latency breakdown, to see where call delay comes from
ATTACH_DIR = STATE_DIR / "attachments"
IMAGE_DIR = ATTACH_DIR / "images"  # friends' images and GIF previews: saved only to be looked at
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
IMAGE_MAX_BYTES = 10 * 2**20
FETCH_MAX_BYTES = 50 * 2**20  # `alo fetch`, one file the user asked for
IMAGE_KEEP_SECONDS = 15 * 60  # long enough to look at it, then it's deleted


def _image_dir() -> Path:
    """The image folder, private to this macOS user (0700)."""
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(IMAGE_DIR, 0o700)
    return IMAGE_DIR


def _purge_images(max_age: float = IMAGE_KEEP_SECONDS) -> None:
    if not IMAGE_DIR.exists():
        return
    cutoff = time.time() - max_age
    for f in IMAGE_DIR.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
GIF_LINK = re.compile(r"https?://(?:www\.)?(?:tenor\.com|giphy\.com|media\.giphy\.com)/\S+")

BUTTONS_TTL = 12 * 3600  # answer buttons come off a question after this, so nobody answers a stale one
IDLE_EXIT = 2 * 3600  # daemon exits after this long with no requests and no call
TALK_WORK_WAIT = 300.0  # silence `alo talk` allows while a request made on the call is still being worked on
TELL_PAUSE = 1.5  # quiet after Claude's line before `alo tell` may bring up a result
CATCH_UP_MAX = 500  # messages read back per chat after a restart or a reconnect
HELD_MAX = 100  # `events --quiet-groups`: held messages kept per channel; older ones are only counted
CONTEXT_MAX = 20  # held messages given at once, in front of the message that gets through
CATCH_UP_RETRY = (5, 30, 120)  # seconds between tries when reading the user's DM back fails
ASK_CLAIM = 15.0  # an `ask --to` reply its CLI never confirmed goes to `alo events` after this long
TALK_MIN = 5.0  # `alo talk` resumes the conversation for at least this long
HANDOFF_CLAIM = 15.0  # a request given to a CLI that never confirmed it goes back to the queue after this long
CALL_IDLE_HANGUP = 10 * 60  # hang up if Claude sends no call command for this long
HANGUP_DEBOUNCE = 2.0  # the user must be out of the call this long before we call it a hang-up
DM_CHUNK = 1900
GROUP_HOLD = 6.0  # in a group call, hand over what was said after this long even if someone is still talking
HISTORY_MAX = 100  # `alo history`'s cap, and how far back --reply/react look for a message's #id
CONFIRM_ANSWERS = {"✅": "CONFIRMED", "❌": "DECLINED"}  # `ask --confirm`: put on the question in this order
# `ask --choices`: regional indicators 🇦 … 🇹; 20 is Discord's cap on distinct reactions per message.
CHOICE_LETTERS = [chr(0x1F1E6 + i) for i in range(20)]
VOICE_MAX_CHARS = 1000  # `send --voice` is for short notes; longer text goes as a normal DM
DELIVERED_KEEP = 500  # ids of recently delivered DMs remembered (in the state file) to drop repeats
TURN_COMPLETE = 0.7  # Smart Turn probability above which a pause ends the user's turn
TURN_MIN_SILENCE = 0.5  # even then, wait this long after the last word: people pause for breath
FILLER_AFTER = 1.0  # play the "hmm" only if Claude hasn't started answering after this long
MIN_CONFIDENCE = 0.45  # transcripts below this (0-1) are treated as noise
TURN_FALLBACK = 1.2  # silence that ends a turn when Smart Turn thinks the user isn't done
# Short sounds played FILLER_AFTER seconds after the user's turn ends, so the line isn't silent while Claude thinks.
FILLERS = {"pt": ["Hmm.", "Uhum.", "Hum, tá."], "en": ["Hmm.", "Mm-hmm.", "Okay."]}

# Exit codes the CLI passes through.
OK, ERROR, NO_ANSWER, HUNG_UP, SILENCE = 0, 1, 2, 3, 4

log = logging.getLogger("alo")


def _hhmm(ts: dt.datetime | None = None) -> str:
    ts = ts or dt.datetime.now(dt.timezone.utc)
    return ts.astimezone().strftime("%H:%M")


def _short_ids(ids: list[int], keep: int = 4) -> dict[int, str]:
    """Each id's shortest tail (at least `keep` digits) that no other id in `ids` ends with. --reply
    and react take the newest message ending in the digits given, so a bare last-4 could pick another."""
    strs = [str(i) for i in ids]
    out = {}
    for s in strs:
        n = keep
        while n < len(s) and any(o != s and o.endswith(s[-n:]) for o in strs):
            n += 1
        out[int(s)] = s[-n:]
    return out


@dataclass
class Heard:
    text: str
    lang: str | None
    started: float
    ended: float
    uid: int = 0  # who said it (only told apart in a group call)


class JoinRefused(Exception):
    """Discord didn't let the alt into a voice channel, or let it in where it can't be heard."""


class Call:
    def __init__(self, dm, uid: int, vc, listener: Listener | GroupListener, group: str | None = None):
        self.group = group  # the group's or voice channel's name when this is a group call; `uid` is 0 then
        self.dm = dm
        self.uid = uid
        self.vc = vc
        self.listener = listener
        self.heard: list[Heard] = []
        self.consumed = 0
        self.pending = 0  # utterances still being transcribed
        self.ended: str | None = None
        self.changed = asyncio.Condition()
        self.user_uid = 0  # the user's id, set for a group call
        self.started = time.monotonic()
        self.last_activity = time.monotonic()
        self.left_since: float | None = None
        self.spec: dict[tuple[int, int], asyncio.Task] = {}  # speculative transcriptions by utterance key
        self.reply_returned: float | None = None  # when the last reply went back to Claude
        self.first_audio: float | None = None  # when the latest line's first sentence was ready
        self.speak_seq = 0  # bumped each time Claude starts a line
        self.interrupted = False  # the last line was cut off because the other person talked
        self.yields = False  # in a group call: stop this line if someone talks over it
        self.music: music.Player | None = None  # `alo play`: a track playing under the call
        self.brain: Brain | None = None  # `alo talk`: the Claude process that holds the conversation
        self.said: list[str] = []  # their words since the last request handed over
        self.open: dict[str, str] = {}  # requests handed over under `alo talk` and not answered with `alo tell` yet
        self.talk_log: list[str] = []  # what was said under `alo talk` and hasn't reached the CLI yet

    @property
    def name(self) -> str:
        if not self.group:
            return self.dm.recipient.name
        kind = "group" if getattr(self.dm, "guild", None) is None else "voice channel"
        return f"the {kind} {self.group}"

    def label(self, uid: int) -> str:
        """Who a line from this group call is from. Never plain USER, like the group's messages."""
        if uid == self.user_uid:
            return f'GROUP "{self.group}" [{self.dm.id}] USER'
        # In a server Discord may not have said who an id is: the id still tells two such people apart.
        who = next((u.name for u in Daemon._people(self.dm) if u.id == uid), f"(unknown {uid})" if uid else "(unknown speaker)")
        return f'GROUP "{self.group}" [{self.dm.id}] MEMBER {who}'


class Daemon:
    def __init__(self, cfg: dict):
        import discord

        self.cfg = cfg
        self.uid = int(cfg["user_id"])
        self.client = discord.Client()
        self.stt = Transcriber()
        self.speaker = Speaker(cfg)
        self.turn: SmartTurn | None = None
        self._turn_loaded = False
        self.fillers: dict[str, list[bytes]] = {}
        self.stt_inflight = 0
        self.user = None
        self.dm = None
        self.call: Call | None = None
        self.call_lock = asyncio.Lock()
        self.talking = False  # an `alo talk` is running: it answers fast, so no filler sounds
        self.handoffs: list[dict] = []  # requests made on a call, until an `alo events` stream or the `alo talk` CLI has them
        self._handoff_n = 0
        self.tells: list[dict] = []  # `alo tell` results the running `alo talk` hasn't spoken yet
        self.inbox: list[dict] = []
        self.inbox_cond = asyncio.Condition()
        self.last_typing = 0.0
        self.last_message_at = 0.0
        self.lang: str | None = cfg.get("lang")
        self.active_requests = 0
        self.event_streams = 0  # open `alo events` streams; not requests, so they don't block idle exit
        self.quiet_streams = 0  # those of them opened with --quiet-groups
        bots = cfg.get("quiet_bots") or []
        self.quiet_bots = {str(b) for b in (bots if isinstance(bots, list) else [bots])}
        self.msg_waiters = 0  # ask/wait calls in progress; the events stream leaves the user's messages to them
        self.asking: dict[int, list] = {}  # friend id -> their DMs held for the `ask --to` waiting on them
        self._ingesting: set[int] = set()  # ids of the user's DMs still downloading/transcribing
        self.last_request = time.monotonic()
        self.started_at = time.monotonic()
        self.server: asyncio.base_events.Server | None = None
        self.stopping = asyncio.Event()
        self._ready_once = False
        self._ready_lock = asyncio.Lock()
        self._hold_cutoff = False  # the DM hasn't been read back yet: a restart must still start from last_seen
        self._claim_ids: set[int] = set()  # messages an `ask --to` is about to return itself
        self._background: set[asyncio.Task] = set()  # asyncio only holds tasks weakly
        self._last_synthetic_id = 0
        self._state = self._load_state()
        self._delivered: set[int] = set(self._state.get("delivered") or [])

        c = self.client
        c.event(self.on_ready)
        c.event(self.on_message)
        c.event(self.on_typing)
        c.event(self.on_relationship_add)
        c.event(self.on_relationship_update)
        c.event(self.on_raw_reaction_add)

    # -- persistence ---------------------------------------------------------------------------

    def _load_state(self) -> dict:
        try:
            return json.loads(STATE_FILE.read_text())
        except FileNotFoundError:
            return {}
        except Exception:
            log.exception("unreadable state file; kept as %s.bad, starting without it", STATE_FILE.name)
            try:
                os.replace(STATE_FILE, STATE_FILE.with_name(STATE_FILE.name + ".bad"))
            except OSError:
                pass
            return {}

    def _save_state(self) -> None:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(self._state))
        os.replace(tmp, STATE_FILE)  # never leaves half a file behind

    # -- discord events ------------------------------------------------------------------------

    async def on_ready(self):
        async with self._ready_lock:
            try:
                await self._on_ready()
            except Exception:
                if self._ready_once:
                    raise
                # discord.py only logs what an event handler raises. Without this the daemon would
                # stay up with no socket, holding the lock, until someone killed it.
                log.exception("startup failed; stopping so the next command starts a fresh daemon")
                self.stopping.set()

    async def _on_ready(self):
        if self._ready_once:
            # A new gateway session: after a long disconnect (the Mac asleep, the network down) the
            # old session can't be resumed, and Discord doesn't replay what was sent meanwhile. Read
            # it back the way startup does, or those DMs and friend requests are never seen.
            log.warning("gateway session restarted; catching up on what came in while disconnected")
            await self._catch_up_dm()
            await self._catch_up_groups()
            await self._catch_up_friend_requests()
            return
        self.user = self.client.get_user(self.uid) or await self.client.fetch_user(self.uid)
        self.dm = self.user.dm_channel or await self.user.create_dm()
        await self._catch_up_dm()
        if SOCK.exists():
            SOCK.unlink()
        # `limit`: a request is one line of JSON, and long texts pass asyncio's default of 64 KiB.
        self.server = await asyncio.start_unix_server(self._handle, path=str(SOCK), limit=2**22)
        os.chmod(SOCK, 0o600)
        self._ready_once = True
        asyncio.create_task(self._ticker())
        await self._catch_up_groups()
        await self._catch_up_friend_requests()
        log.warning("ready as %s; reaching %s", self.client.user, self.user)

    async def _catch_up_friend_requests(self):
        """Requests that came in while the daemon was down or disconnected (seen ones are skipped)."""
        import discord

        for rel in self.client.relationships:
            if rel.type in (discord.RelationshipType.incoming_request, discord.RelationshipType.outgoing_request):
                await self.on_relationship_add(rel)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _catch_up_dm(self) -> None:
        """Read the user's DM back; if Discord fails, keep trying without holding up the daemon."""
        self._hold_cutoff = True
        try:
            await self._catch_up()
            self._hold_cutoff = False
        except Exception:
            log.warning("couldn't read back the user's DM; trying again", exc_info=True)
            self._spawn(self._retry_catch_up())

    async def _retry_catch_up(self) -> None:
        for delay in CATCH_UP_RETRY:
            await asyncio.sleep(delay)
            try:
                await self._catch_up()
                self._hold_cutoff = False
                return
            except Exception:
                log.warning("couldn't read back the user's DM", exc_info=True)

    async def _catch_up(self):
        """Pick up DMs the user sent while the daemon wasn't running."""
        import discord

        last_seen = self._state.get("last_seen")
        if not last_seen:
            self._state["last_seen"] = self.dm.last_message_id or discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))
            self._save_state()
            return
        async for msg in self.dm.history(limit=CATCH_UP_MAX, after=discord.Object(id=last_seen), oldest_first=True):
            if msg.author.id == self.uid:
                await self._ingest(msg)

    async def _catch_up_groups(self):
        """Messages in the followed groups since the last one Claude was given."""
        import discord

        for gid, last_seen in list(self._followed().items()):
            channel = self.client.get_channel(int(gid))
            if channel is None:
                continue  # the alt left the group, or was removed
            try:
                # Held messages keep the cutoff back: they must not use up the room for the missed ones.
                async for msg in channel.history(limit=CATCH_UP_MAX + HELD_MAX, after=discord.Object(id=last_seen), oldest_first=True):
                    await self.on_message(msg)
            except Exception:
                log.warning("couldn't catch up on group %s", gid, exc_info=True)

    async def on_message(self, msg):
        if msg.author.id in self._muted():
            return  # dropped before anything is read, downloaded or queued
        if str(msg.channel.id) in self._followed():
            await self._ingest_group(msg)
            return
        held = self.asking.get(msg.author.id)
        if held is not None and self._ask_reply(msg):
            held.append(msg)  # the `ask --to` waiting on them returns it; queueing it too would deliver it twice
            return
        if self.dm is not None and msg.channel.id == self.dm.id and msg.author.id == self.uid:
            await self._ingest(msg)
        elif msg.author.id in self._contacted() and getattr(msg.channel, "recipient", None) is not None:
            if msg.channel.recipient.id == msg.author.id:
                await self._ingest_other(msg)

    def _contacted(self) -> set[int]:
        return set(self._state.get("contacted") or [])

    def _mark_contacted(self, user) -> None:
        """Friends Claude called or messaged with --to: their DMs and calls show up, labelled CALLEE."""
        if user.id != self.uid and user.id not in self._contacted():
            self._state["contacted"] = sorted(self._contacted() | {user.id})
            self._save_state()

    def _muted(self) -> set[int]:
        """Friends whose DMs, reactions, call notices and requests are dropped (`alo mute`)."""
        return set(self._state.get("muted") or [])

    def _muted_name(self, uid: int) -> str:
        user = self.client.get_user(uid)
        return user.name if user is not None else str(uid)

    # -- group chats ---------------------------------------------------------------------------

    def _followed(self) -> dict[str, int]:
        """Group chats Claude reads (`alo groups --follow`): channel id -> last message id delivered."""
        return self._state.get("groups") or {}

    def _groups(self) -> list:
        """The alt's group chats that the user is in too, and the text channels of the servers the user
        had it join (`alo join-server`); others are never listed, read or written to."""
        groups = [c for c in self.client.private_channels if self._user_in_group(c)]
        return groups + [c for g in self.client.guilds if g.id in self._servers() for c in g.text_channels]

    def _servers(self) -> list[int]:
        """Servers joined on the user's order, whose channels can be followed like a group chat."""
        return self._state.get("servers") or []

    @staticmethod
    def _people(channel) -> list:
        """Who can be named in a group, or in a server's channel (only the members Discord sent)."""
        guild = getattr(channel, "guild", None)
        return list(guild.members if guild is not None else channel.recipients)

    def _user_in_group(self, channel) -> bool:
        guild = getattr(channel, "guild", None)
        if guild is not None:
            return guild.id in self._servers()
        return any(u.id == self.uid for u in getattr(channel, "recipients", None) or []) and not hasattr(channel, "recipient")

    @staticmethod
    def _group_name(channel) -> str:
        """The group's name for a line's label. Any member can rename it, so it's cut down to plain
        words: it must not be able to look like another line's label."""
        name = getattr(channel, "name", None) or ", ".join(u.name for u in channel.recipients)
        guild = getattr(channel, "guild", None)
        if guild is not None:  # "geral" alone could be any server's
            name = f"{guild.name[:20]} - {name}"
        return " ".join(re.sub(r"[^\w .,&+-]", " ", name).split())[:40] or str(channel.id)

    def _shown(self, u) -> str:
        """Someone's name in a list of who is in a call. Only the user is USER: a bot can be named
        "USER x", so everyone else is marked, and the name is cut down to plain words."""
        if u.id == self.client.user.id:
            return "Claude (you)"
        if u.id == self.uid:
            return f"USER {u.name}"
        if getattr(u, "unknown", False):
            return f"MEMBER {u.name}"
        name = " ".join(re.sub(r"[^\w .&+-]", " ", u.name).split())[:40] or str(u.id)
        return f"MEMBER {name}" + (" (bot)" if getattr(u, "bot", False) else "")

    @classmethod
    def _group_tag(cls, channel) -> str:
        """The name to read and the id to use: names repeat and change, ids don't."""
        return f'"{cls._group_name(channel)}" [{channel.id}]'

    def _find_group(self, name: str, followed: bool = True):
        """The one group matching a name or id; with `followed`, only among those Claude follows."""
        groups = [c for c in self._groups() if not followed or str(c.id) in self._followed()]
        key = name.strip().lower()
        match = [c for c in groups if key in (str(c.id), self._group_name(c).lower())]
        if not match and any(key == str(c.id) for c in self._voice_channels()):
            raise LookupError(f"{name} is a voice channel: only `call` and `who` take it")
        if len(match) != 1:
            names = ", ".join(f"{self._group_name(c)} [{c.id}]" for c in groups) or "none"
            raise LookupError(f"no single {'followed ' if followed else ''}group matches {name!r} (groups: {names})")
        return match[0]

    # Voice channels are kept out of _groups(), so one never makes a text channel's name ambiguous.

    def _voice_channels(self) -> list:
        """The voice (and stage) channels of the servers the user had the alt join."""
        return [c for g in self.client.guilds if g.id in self._servers() for c in (*g.voice_channels, *g.stage_channels)]

    @staticmethod
    def _is_stage(channel) -> bool:
        import discord

        return getattr(channel, "type", None) == discord.ChannelType.stage_voice

    def _followed_chats(self) -> list:
        """The followed group chats that can hold a call: a server's text channels can't."""
        return [c for c in self._groups() if str(c.id) in self._followed() and getattr(c, "guild", None) is None]

    def _find_call(self, name: str):
        """The one place for a group call matching a name or id: a followed group chat, or a voice
        channel of a joined server (those needn't be followed: following is for text)."""
        places = self._followed_chats() + self._voice_channels()
        key = name.strip().lower()
        match = [c for c in places if key in (str(c.id), self._group_name(c).lower())]
        if len(match) != 1:
            names = ", ".join(f"{self._group_name(c)} [{c.id}]" for c in places) or "none"
            raise LookupError(f"no single followed group chat or voice channel matches {name!r} (use the id; there are: {names})")
        return match[0]

    def _in_voice(self, channel) -> list[tuple]:
        """(user, voice state) of everyone in a group's call or in a server's voice channel."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            call = getattr(channel, "call", None)
            return [(u, call.voice_state_for(u)) for u in call.members] if call else []
        # A new gateway session replaces the channel objects, and the old ones stop being updated.
        channel = self.client.get_channel(channel.id) or channel
        # Not `channel.members`: that leaves out whoever Discord hasn't described yet.
        return [
            (channel.guild.get_member(uid) or self.client.get_user(uid) or SimpleNamespace(id=uid, name=f"(unknown {uid})", unknown=True), vs)
            for uid, vs in list(channel.voice_states.items())
        ]

    def _others_in_voice(self, channel) -> list:
        """The people in a call besides the alt. A bot isn't company: a music bot may never leave."""
        return [u for u, _ in self._in_voice(channel) if u.id != self.client.user.id and not getattr(u, "bot", False)]

    def _unheard(self, channel, uid: int) -> bool:
        """Whose audio is dropped in a group call. Asked on the receive thread, for every packet."""
        if uid == self.client.user.id or uid in self._muted():
            return True
        guild = getattr(channel, "guild", None)
        if guild is None:
            return False
        return getattr(guild.get_member(uid) or self.client.get_user(uid), "bot", False)  # a music bot plays all the time

    def _silenced(self, channel) -> str | None:
        """Why the alt can't be heard, or can't hear, in a server's voice channel it is in."""
        if getattr(channel, "guild", None) is None:
            return None
        mine = next((vs for u, vs in self._in_voice(channel) if u.id == self.client.user.id), None)
        if mine is not None and (mine.mute or mine.suppress):
            return "the server doesn't let the alt speak there (muted by a moderator, or no permission)"
        if mine is not None and mine.deaf:
            return "a moderator deafened the alt in that server, so it can't hear anyone"
        return None

    def _cant_join(self, channel) -> str | None:
        """Why the alt can't use a server's voice channel, if that can be told before trying."""
        if channel.guild.me is None:
            return None  # its roles aren't known yet
        can = channel.permissions_for(channel.guild.me)
        if not can.connect:
            return "the alt has no permission to connect to it"
        if not can.speak:
            return "the alt has no permission to speak in it"
        inside = [u for u, _ in self._in_voice(channel) if u.id != self.client.user.id]
        if channel.user_limit and len(inside) >= channel.user_limit and not can.move_members:
            return f"it's full ({len(inside)}/{channel.user_limit})"
        return None

    @staticmethod
    def _mention(text: str, channel) -> str:
        """Turn @username of a group's members into a Discord mention, which notifies them."""
        ids = {u.name.lower(): u.id for u in Daemon._people(channel)}
        return re.sub(
            r"(?<![\w@<])@([\w.]*\w)", lambda m: f"<@{ids[m[1].lower()]}>" if m[1].lower() in ids else m[0], text
        )

    async def _ingest_group(self, msg):
        """A message in a followed group. Labelled GROUP, even the user's: it never ends an ask/wait."""
        import discord

        if msg.author.id == self.client.user.id or not self._user_in_group(msg.channel):
            return
        if msg.id in self._delivered or any(m["id"] == msg.id for m in self.inbox):
            return
        for_other = False
        if msg.type == discord.MessageType.call:
            text = f'[started a call in the group; `alo call "..." --group {msg.channel.id}` joins it]'
        elif msg.type in (discord.MessageType.default, discord.MessageType.reply):
            text = msg.content or ""
            for u in getattr(msg, "mentions", None) or []:
                shown = "@Claude" if u.id == self.client.user.id else f"@{u.name}"
                text = text.replace(f"<@{u.id}>", shown).replace(f"<@!{u.id}>", shown)
            # Files are untrusted, like a friend's: only images are saved.
            notes = [await self._save_image(att, msg.id) for att in self._attachments(msg)]
            notes += await self._sticker_images(msg) + await self._gif_previews(msg)
            orig = await self._original(msg)
            for_other = self._for_other(msg, orig)
            text = " ".join(filter(None, [self._reply_note(msg, orig), text, *self._extras(msg), *notes]))
        else:
            return  # joins, renames, pins
        if msg.author.id in self._muted() or str(msg.channel.id) not in self._followed():
            return  # muted or unfollowed while an image was being fetched
        who = "USER" if msg.author.id == self.uid else f"MEMBER {msg.author.name}"
        await self._add_inbox(
            msg.id, text or "[empty message]", msg.created_at,
            who=f'GROUP {self._group_tag(msg.channel)} {who}', group=str(msg.channel.id), for_other=for_other,
        )

    def _for_other(self, msg, orig) -> bool:
        """Whether a group message is clearly not for Claude: a member talking to someone else, or a
        known bot (`quiet_bots`). `orig` comes from `_original`. In doubt it's False."""
        me = self.client.user.id
        mentioned = {u.id for u in getattr(msg, "mentions", None) or []}
        # A mention sent without a ping may be only in the text. That counts for the alt, not for others.
        named = me in mentioned or me in (getattr(msg, "raw_mentions", None) or [])
        if msg.author.id == self.uid or named or getattr(msg, "mention_everyone", False) or orig is False:
            return False
        roles = set(getattr(msg, "raw_role_mentions", None) or [])
        if roles:
            alt = getattr(getattr(msg.channel, "guild", None), "me", None)
            if alt is None or roles & {role.id for role in alt.roles}:
                return False
        if orig is not None:
            if orig.author.id == me:
                return False
            mentioned.add(orig.author.id)
        return bool(mentioned - {msg.author.id}) or str(msg.author.id) in self.quiet_bots

    @staticmethod
    def _channel_of(m: dict) -> str | None:
        """The followed channel an inbox entry came from, also for a reaction there."""
        return m.get("group") or (m.get("reaction") or {}).get("channel")

    def _left_out(self) -> dict[str, int]:
        """Channel id -> held messages dropped past HELD_MAX that Claude hasn't been told about."""
        return self._state.get("left_out") or {}

    def _hold_cutoff_back(self, gid: str) -> bool:
        """Keep a channel's catch-up cutoff before its oldest held message, so that a restart finds it."""
        held = [m["id"] for m in self.inbox if m.get("for_other") and m["group"] == gid]
        if not held or self._followed().get(gid, 0) < min(held):
            return False
        self._state["groups"][gid] = min(held) - 1
        return True

    def _held(self) -> list[dict]:
        """Held messages that no stream is writing right now."""
        now = time.monotonic()
        return [m for m in self.inbox if m.get("for_other") and now - m.get("claimed", -HANDOFF_CLAIM) >= HANDOFF_CLAIM]

    def _overflow(self) -> dict[str, list[dict]]:
        """Each channel's oldest held messages past HELD_MAX. Only while every open stream is a quiet
        one: otherwise they're about to be delivered, or `alo inbox` is the one to show them."""
        if not self.quiet_streams or self.quiet_streams != self.event_streams:
            return {}
        held: dict[str, list[dict]] = {}
        for m in self._held():
            held.setdefault(m["group"], []).append(m)
        return {gid: ms[:-HELD_MAX] for gid, ms in held.items() if len(ms) > HELD_MAX}

    def _drop_overflow(self) -> None:
        """Drop them, keeping the count. The cutoff does move past these: catch-up reads a limited
        number of messages from it, and would otherwise never get to the newest ones."""
        over = self._overflow()
        for gid, dropped in over.items():
            ids = {m["id"] for m in dropped}
            self.inbox = [m for m in self.inbox if m["id"] not in ids]
            self._state["left_out"] = self._left_out() | {gid: self._left_out().get(gid, 0) + len(ids)}
            if gid in self._followed():
                oldest = min(m["id"] for m in self.inbox if m.get("group") == gid)
                self._state["groups"][gid] = max(self._followed()[gid], oldest - 1)
        if over:
            self._save_state()

    def _with_context(self, msgs: list[dict]) -> tuple[list[dict], list[dict]]:
        """`msgs` plus the held messages before them in the same channels: (all of them, those to
        show). Only the newest CONTEXT_MAX held ones of each channel are shown."""
        last = {self._channel_of(m): m["id"] for m in msgs}  # sorted by id
        before: dict[str, list[dict]] = {}
        for m in self._held():
            if m["id"] < last.get(m["group"], 0):
                before.setdefault(m["group"], []).append(m)
        key = lambda m: m["id"]
        return (
            sorted(msgs + [m for ms in before.values() for m in ms], key=key),
            sorted(msgs + [m for ms in before.values() for m in ms[-CONTEXT_MAX:]], key=key),
        )

    async def cmd_groups(self, follow: str | None = None, unfollow: str | None = None):
        """List the group chats shared with the user and the channels of joined servers, or start/stop
        reading one (text only)."""
        import discord

        try:
            if follow:
                c = self._find_group(follow, followed=False)
                if str(c.id) in self._followed():
                    return f'ALREADY_FOLLOWING {self._group_tag(c)}', OK, None
                start = c.last_message_id or discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))
                self._state["groups"] = self._followed() | {str(c.id): start}
                self._save_state()
                return f'FOLLOWING {self._group_tag(c)}', OK, None
            if unfollow:
                c = self._find_group(unfollow)
                self._state["groups"] = {k: v for k, v in self._followed().items() if k != str(c.id)}
                if str(c.id) in self._left_out():
                    del self._state["left_out"][str(c.id)]
                self._save_state()
                self.inbox = [m for m in self.inbox if m.get("group") != str(c.id)]
                return f'UNFOLLOWED {self._group_tag(c)}', OK, None
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        lines = [
            f"{self._group_name(c)} [{c.id}] ({'followed' if str(c.id) in self._followed() else 'not followed'}): "
            + ", ".join(self._shown(u) for u in self._people(c))
            for c in self._groups()
        ]
        for c in self._voice_channels():
            kind = "stage channel, can't be joined" if self._is_stage(c) else "voice channel"
            lines.append(f"{self._group_name(c)} [{c.id}] ({kind}): in it now: " + (", ".join(self._shown(u) for u, _ in self._in_voice(c)) or "nobody"))
        return "\n".join(lines) or "NO_GROUPS", OK, None

    async def cmd_servers(self, limit: int = 1000):
        """The servers the alt is in, and how many of its own messages each channel holds. Read-only:
        only the alt's messages are looked up, and none of their text is shown."""
        import discord

        lines = []
        for g in self.client.guilds:
            counts: dict[str, int] = {}
            first = last = None
            try:
                async for m in g.search(authors=[self.client.user], limit=limit):
                    name = getattr(m.channel, "name", None) or str(m.channel.id)
                    counts[name] = counts.get(name, 0) + 1
                    first = min(first or m.created_at, m.created_at)
                    last = max(last or m.created_at, m.created_at)
            except (discord.HTTPException, discord.ClientException) as e:
                lines.append(f"{g.name} [{g.id}]: couldn't search it: {e}")
                continue
            total = sum(counts.values())
            text = f"{g.name} [{g.id}]: {total}{'+' if total >= limit else ''} message(s) of yours"
            if total:
                text += f", {first.astimezone():%d/%m/%Y} to {last.astimezone():%d/%m/%Y} ("
                text += ", ".join(f"#{n} {c}" for n, c in sorted(counts.items(), key=lambda x: -x[1])) + ")"
            lines.append(text)
        return "\n".join(lines) or "NO_SERVERS", OK, None

    async def cmd_join_server(self, invite: str, name: str):
        """Join the server of one invite; only when the user asked for exactly that one. Its name or
        id has to match, so a swapped link joins nothing. A CAPTCHA is never answered: the user joins by hand."""
        import discord

        try:
            found = await self.client.fetch_invite(invite)
            guild = found.guild
            if guild is None:
                return "ERROR: that invite isn't for a server; nothing was joined", ERROR, None
            if name.strip() not in (str(guild.id), guild.name):
                return f"ERROR: that invite is for {guild.name!r} [{guild.id}]; nothing was joined", ERROR, None
            if all(g.id != guild.id for g in self.client.guilds):
                await self.client.accept_invite(found)
        except discord.CaptchaRequired:
            return "ERROR: Discord asked for a CAPTCHA; the user has to accept the invite by hand", ERROR, None
        except (discord.HTTPException, discord.ClientException, ValueError) as e:
            return f"ERROR: couldn't join: {e}", ERROR, None
        self._state["servers"] = sorted({*self._servers(), guild.id})
        self._save_state()
        return f"JOINED {guild.name} [{guild.id}]", OK, None

    async def cmd_leave_server(self, server: str, name: str):
        """Leave one server; only when the user asked for exactly that one. Its name has to match too,
        so a wrong id leaves nothing."""
        import discord

        guild = next((g for g in self.client.guilds if g.id == int(server)), None)
        if guild is None:
            return "ERROR: the alt isn't in that server", ERROR, None
        if guild.name != name:
            return f"ERROR: that server is called {guild.name!r}; the alt stayed in it", ERROR, None
        if guild.owner_id == self.client.user.id:
            return "ERROR: the alt owns that server", ERROR, None
        task = getattr(self, "_eraser", None)
        if task is not None and not task.done():
            return "ERROR: messages are still being erased; wait or stop that first", ERROR, None
        call = self._live_call()
        if call is not None and call.group and getattr(call.dm, "guild", None) is not None and call.dm.guild.id == guild.id:
            await self._end_call(call, "left the server")
        try:
            await guild.leave()
        except (discord.HTTPException, discord.ClientException) as e:
            return f"ERROR: couldn't leave: {e}", ERROR, None
        return f"LEFT {guild.name}", OK, None

    async def cmd_erase_mine(self, server: str, expect: int = 0, stop: bool = False):
        """Permanently delete the alt's OWN messages in one server, slowly, in the background; only
        when the user asked for exactly that. The list is fixed and copied to a private file before
        the first deletion; running it again resumes that list or reports progress."""
        import discord

        task = getattr(self, "_eraser", None)
        running = task is not None and not task.done()
        path = STATE_DIR / f"erase-{int(server)}.json"
        if stop:
            if running:
                task.cancel()
            return ("STOPPED" if running else "NOT_RUNNING"), OK, None
        saved = json.loads(path.read_text()) if path.exists() else None
        if running or (saved and not saved["left"]):
            left = len(saved["left"]) if saved else "?"
            return f"{'ERASING' if running else 'DONE'}: {left} left, {len(saved['failed']) if saved else 0} failed", OK, None
        guild = next((g for g in self.client.guilds if g.id == int(server)), None)
        if guild is None:
            return "ERROR: the alt isn't in that server", ERROR, None
        me = self.client.user.id
        if saved is None:
            try:
                found = [m async for m in guild.search(authors=[self.client.user], limit=2000)]
            except (discord.HTTPException, discord.ClientException) as e:
                return f"ERROR: couldn't search the server: {e}", ERROR, None
            mine = {m.id: m for m in found if m.author.id == me and m.guild is not None and m.guild.id == guild.id}
            if len(mine) != expect:
                return f"ERROR: found {len(mine)} messages, not the {expect} that were approved; nothing was deleted", ERROR, None
            saved = {
                "left": [[m.channel.id, m.id] for m in sorted(mine.values(), key=lambda m: m.id)], "failed": [],
                "copy": [{"id": m.id, "channel": str(m.channel), "at": m.created_at.isoformat(), "text": m.content,
                          "files": [x.filename for x in m.attachments]} for m in mine.values()],
            }
            self._save_erase(path, saved)
        self._eraser = asyncio.create_task(self._erase(path, saved))
        return f"ERASING {len(saved['left'])} message(s) in {guild.name}", OK, None

    @staticmethod
    def _save_erase(path, saved):
        tmp = path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(saved, f, ensure_ascii=False)
        os.replace(tmp, path)

    async def _erase(self, path, saved, pause=(25, 40)):
        import discord

        me, errors = self.client.user.id, 0
        while saved["left"]:
            cid, mid = saved["left"][0]
            try:
                channel = self.client.get_channel(cid) or await self.client.fetch_channel(cid)
                msg = await channel.fetch_message(mid)
                if msg.author.id == me:
                    await msg.delete()
                errors = 0
            except discord.NotFound:
                pass  # already gone
            except Exception as e:
                errors += 1
                log.warning("erase: message %s: %s", mid, e)
                saved["failed"].append([cid, mid])
            saved["left"].pop(0)
            self._save_erase(path, saved)
            if errors >= 3:
                log.warning("erase: stopped after 3 errors in a row")
                return
            await asyncio.sleep(random.uniform(*pause))

    async def cmd_who(self, group: str | None = None):
        """Who is in a voice call right now: the followed groups' calls, the voice channels of joined
        servers and the user's DM call."""
        try:
            channels = [self._find_call(group)] if group else self._followed_chats()
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        if not group:
            channels += [*self._voice_channels(), self.dm]
        lines = []
        for c in channels:
            there = self._in_voice(c)
            if not there:
                continue
            names = []
            for u, vs in there:
                deaf = getattr(vs, "self_deaf", False) or getattr(vs, "deaf", False)  # by themselves, or by a moderator
                notes = [n for on, n in (
                    (deaf, "deafened"),
                    (not deaf and (getattr(vs, "self_mute", False) or getattr(vs, "mute", False)), "muted"),
                    (getattr(vs, "self_stream", False), "sharing the screen"),
                ) if on]
                names.append(self._shown(u) + (f" ({', '.join(notes)})" if notes else ""))
            in_server = getattr(c, "guild", None) is not None
            kind = "group" if not in_server else "stage channel" if self._is_stage(c) else "voice channel"
            where = f'{kind} {self._group_tag(c)}' if c is not self.dm else "the DM with the user"
            ringing = [] if in_server else [u.name for u in c.call.ringing if u.id != self.client.user.id]
            lines.append(f"IN_CALL {where}: {', '.join(names)}" + (f"; still ringing: {', '.join(ringing)}" if ringing else ""))
        return "\n".join(lines) or "NO_CALL", OK, None

    async def _ingest_other(self, msg):
        import discord

        name = msg.author.name
        if msg.type == discord.MessageType.call:
            if msg.call is not None and msg.call.ended_timestamp is not None:
                text = "[called the alt on Discord (missed call)]"
            else:
                text = f'[is calling the alt on Discord right now. `alo call "..." --to {name}` joins the call]'
        else:
            text = msg.content or ""
            reply = await self._reply_context(msg)
            if reply:
                text = f"{reply} {text}".strip()
            text = " ".join([text] + self._extras(msg)).strip()
            # A friend's files are untrusted: only images are saved (to be looked at), nothing else.
            notes = [await self._save_image(att, msg.id) for att in self._attachments(msg)]
            notes += await self._sticker_images(msg) + await self._gif_previews(msg)
            text = " ".join([text] + notes).strip()
        if msg.author.id in self._muted():
            return  # muted while the reply context or an image was being fetched
        await self._add_inbox(msg.id, text or "[empty message]", msg.created_at, who=f"CALLEE {name}")

    async def _save_image(self, att, msg_id: int) -> str:
        """Save an image attachment for viewing; anything else is only named, never downloaded."""
        ext = Path(att.filename).suffix.lower()
        if not ((att.content_type or "").startswith("image/") and ext in IMAGE_EXTS):
            return f"[attachment {att.filename} ({att.content_type or 'unknown type'}), not downloaded: not an image]"
        if (att.size or 0) > IMAGE_MAX_BYTES:
            return f"[image {att.filename}, not downloaded: over {IMAGE_MAX_BYTES // 2**20} MB]"
        path = _image_dir() / f"{msg_id}_{att.id}{ext}"
        try:
            await att.save(path)
        except Exception as e:
            return f"[image {att.filename}: download failed: {e}]"
        return await self._checked_image(path)

    async def _checked_image(self, path: Path) -> str:
        """Keep the file only if its bytes really are an image; GIF/WebP also get a PNG first frame."""
        os.chmod(path, 0o600)
        head = path.read_bytes()[:12]
        if not (head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8") or head.startswith(b"GIF8")
                or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")):
            path.unlink(missing_ok=True)
            return "[file claimed to be an image but isn't; discarded]"
        if head.startswith(b"GIF8") or head[:4] == b"RIFF":
            png = path.with_suffix(".png")
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-y", "-i", str(path), "-frames:v", "1", str(png),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            if await proc.wait() == 0 and png.exists():
                return f"[image (first frame) saved to {png}]"
        return f"[image saved to {path}]"

    async def _gif_previews(self, msg) -> list[str]:
        """Tenor/Giphy links (in the message or in a message it forwards): save the preview image
        Discord makes for them."""
        embeds = []
        if GIF_LINK.search(msg.content or ""):
            embeds = list(getattr(msg, "embeds", None) or [])
            if not embeds:
                await asyncio.sleep(2)  # Discord adds link embeds a moment after the message
                try:
                    embeds = (await msg.channel.fetch_message(msg.id)).embeds
                except Exception:
                    embeds = []
        for snap in self._snapshots(msg):  # a forward carries its embeds already
            if GIF_LINK.search(snap.content or ""):
                embeds += list(snap.embeds or [])
        if not embeds:
            return []
        notes = []
        for i, emb in enumerate(embeds):
            url = (emb.thumbnail and emb.thumbnail.proxy_url) or (emb.thumbnail and emb.thumbnail.url) \
                or (emb.image and emb.image.proxy_url) or (emb.image and emb.image.url)
            if url:
                notes.append(await self._fetch_image(url, f"{msg.id}_preview{i}", "GIF preview"))
        return notes

    async def _sticker_images(self, msg) -> list[str]:
        """Save the picture of each sticker (in the message or in one it forwards). Lottie stickers
        are vector animations, not images, so they're only named (see `_extras`)."""
        stickers = list(getattr(msg, "stickers", None) or [])
        for snap in self._snapshots(msg):
            stickers += list(snap.stickers or [])
        notes = []
        for i, st in enumerate(stickers):
            url = getattr(st, "url", None)
            if url and not url.endswith(".json"):
                notes.append(await self._fetch_image(url, f"{msg.id}_sticker{i}", "sticker image"))
        return notes

    async def _download(self, url: str) -> bytes | None:
        """The bytes at `url`, or None if they're over the image size limit."""
        import aiohttp

        async with aiohttp.ClientSession() as http:
            async with http.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                data = bytearray()  # read(n) returns only what has arrived so far: loop to the end
                async for chunk in r.content.iter_chunked(65536):
                    data += chunk
                    if len(data) > IMAGE_MAX_BYTES:
                        return None
                return bytes(data)

    async def _fetch_image(self, url: str, stem: str, what: str) -> str:
        """Download an image to look at (checked, private, purged). `what` names it in the note."""
        try:
            data = await self._download(url)
            if data is None:
                return f"[{what} over the size limit; skipped]"
            ext = ".png" if data.startswith(b"\x89PNG") else ".jpg" if data.startswith(b"\xff\xd8") else ".gif" if data.startswith(b"GIF8") else ".webp"
            path = _image_dir() / f"{stem}{ext}"
            path.write_bytes(data)
            return (await self._checked_image(path)).replace("[image", f"[{what}", 1)
        except Exception as e:
            return f"[{what}: download failed: {e}]"

    async def on_relationship_add(self, rel):
        """Someone sent the alt a friend request: tell Claude (once per person). Never accepted here.
        A request the alt sent (`alo friend`, so the user asked) makes that person contacted."""
        import discord

        if rel.type == discord.RelationshipType.outgoing_request:
            self._mark_contacted(rel.user)
            return
        if rel.type != discord.RelationshipType.incoming_request or rel.user.id in self._muted():
            return
        seen = set(self._state.get("friend_requests_seen") or [])
        if rel.user.id in seen:
            return
        self._state["friend_requests_seen"] = sorted(seen | {rel.user.id})
        self._save_state()
        u = rel.user
        shown = getattr(u, "global_name", None) or u.name
        now = dt.datetime.now(dt.timezone.utc)
        text = f"[sent the alt a friend request ({shown}, @{u.name}); not accepted, only the user decides]"
        await self._add_inbox(discord.utils.time_snowflake(now), text, now, who=f"FRIEND_REQUEST {u.name}")

    async def on_relationship_update(self, old, new):
        """Someone accepted the alt's friend request: tell Claude, labelled CALLEE (never an instruction)."""
        import discord

        if old.type != discord.RelationshipType.outgoing_request or new.type != discord.RelationshipType.friend:
            return
        self._mark_contacted(new.user)
        if new.user.id in self._muted():
            return
        now = dt.datetime.now(dt.timezone.utc)
        await self._add_inbox(
            discord.utils.time_snowflake(now), "[accepted the alt's friend request]", now, who=f"CALLEE {new.user.name}"
        )

    def _synthetic_id(self) -> int:
        """Inbox id for an event that isn't a message (a reaction): a snowflake for now, so it sorts
        with real messages by time, bumped past the last one so two in the same millisecond both stay."""
        import discord

        sid = max(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)), self._last_synthetic_id + 1)
        self._last_synthetic_id = sid
        return sid

    async def on_raw_reaction_add(self, payload):
        """The user, or a contacted friend, reacted in their DM with the alt: queue it like a message
        (USER / CALLEE <name>), so a 👍 on a question answers an `ask`. In a followed group, only
        reactions to the alt's own messages count, labelled GROUP. The raw event also covers
        messages that aren't cached. The alt's own reactions, removals and other channels are ignored."""
        me = self.client.user
        elsewhere = payload.guild_id is not None and str(payload.channel_id) not in self._followed()
        if elsewhere or (me is not None and payload.user_id == me.id) or payload.user_id in self._muted():
            return
        in_group = False
        if self.dm is not None and payload.channel_id == self.dm.id and payload.user_id == self.uid:
            channel, who = self.dm, "USER"
        elif payload.guild_id is None and payload.user_id in self._contacted():
            channel = self.client.get_channel(payload.channel_id)
            recipient = getattr(channel, "recipient", None)  # their 1:1 DM only, not a group DM
            if recipient is None or recipient.id != payload.user_id:
                return
            who = f"CALLEE {recipient.name}"
        elif str(payload.channel_id) in self._followed():
            channel = next((c for c in self._groups() if c.id == payload.channel_id), None)
            member = next((u for u in self._people(channel) if u.id == payload.user_id), None) if channel else None
            member = member or (getattr(payload, "member", None) if channel else None)
            if member is None:
                return
            in_group = True
            who = f'GROUP {self._group_tag(channel)} ' + ("USER" if member.id == self.uid else f"MEMBER {member.name}")
        else:
            return
        entry_id, now = self._synthetic_id(), dt.datetime.now(dt.timezone.utc)  # before any await: keeps order
        msg = self.client._connection._get_message(payload.message_id)
        if msg is None:
            try:
                msg = await channel.fetch_message(payload.message_id)
            except Exception:
                msg = None  # still worth reporting, just without the text
        author = msg.author.id if msg is not None else payload.message_author_id
        if in_group and (me is None or author != me.id):
            return  # what members react to among themselves isn't for Claude
        if me is not None and author == me.id:
            whose = "your message"
        elif author == payload.user_id:
            whose = "their own message"
        else:
            whose = "a message"
        emoji = payload.emoji.name if payload.emoji.is_unicode_emoji() else f":{payload.emoji.name}:"
        text = f"[reacted {emoji} to {whose} #{str(payload.message_id)[-4:]}"
        if msg is not None:
            text += f': "{self._snippet(msg)}"'
        reaction = {"message_id": payload.message_id, "emoji": emoji}  # what `ask --confirm` looks for
        if in_group:
            reaction["channel"] = str(payload.channel_id)
        if payload.user_id in self._muted():
            return  # muted while the message was being fetched
        await self._add_inbox(entry_id, text + "]", now, who=who, reaction=reaction)

    @staticmethod
    def _snippet(msg, limit: int = 80) -> str:
        body = " ".join((msg.content or "").split())
        snaps = Daemon._snapshots(msg)
        if not body and snaps:
            body = "[forwarded] " + " ".join((snaps[0].content or "").split())
        if not body:
            atts = list(msg.attachments or [])
            if any(getattr(a, "is_voice_message", lambda: False)() for a in atts):
                body = "[voice message]"
            else:
                body = f"[{len(atts)} attachment(s)]" if atts else "[no text]"
        return body if len(body) <= limit else body[: limit - 3] + "..."

    @staticmethod
    def _snapshots(msg) -> list:
        """The messages a Discord forward carries (`message_snapshots`); [] for anything else."""
        return list(getattr(msg, "message_snapshots", None) or [])

    @classmethod
    def _is_forward(cls, msg) -> bool:
        """A forward also has a `reference`, to the original message in another channel: it is
        not a reply, and that message usually can't be fetched from here."""
        import discord

        ref = getattr(msg, "reference", None)
        return bool(cls._snapshots(msg)) or getattr(ref, "type", None) == discord.MessageReferenceType.forward

    @classmethod
    def _attachments(cls, msg) -> list:
        """The message's own attachments, then those of the messages it forwards."""
        atts = list(getattr(msg, "attachments", None) or [])
        for snap in cls._snapshots(msg):
            atts += list(snap.attachments or [])
        return atts

    @classmethod
    def _extras(cls, msg) -> list[str]:
        """Text for what isn't in `content`: stickers, and the content of forwarded messages
        (their attachments go through `_attachments`)."""
        parts = [f"[sticker: {st.name}]" for st in getattr(msg, "stickers", None) or []]
        for snap in cls._snapshots(msg):
            body = " ⏎ ".join((snap.content or "").splitlines())
            parts.append(f'[forwarded: "{body}"]' if body else "[forwarded message]")
            parts += [f"[sticker: {st.name}]" for st in snap.stickers or []]
            if not body:
                for emb in snap.embeds or []:
                    title = " ".join(str(emb.title or emb.description or emb.url or "").split())[:120]
                    if title:
                        parts.append(f"[embed: {title}]")
        return parts

    async def _reply_context(self, msg) -> str:
        """'[replying to Claude: "..."]' when the message is a Discord reply, else ''."""
        return self._reply_note(msg, await self._original(msg))

    def _reply_note(self, msg, orig) -> str:
        if orig is None:
            return ""
        return self._replying_to(msg, orig) if orig else "[replying to a message that's no longer available]"

    async def _original(self, msg):
        """The message `msg` replies to: None if it isn't a reply, False if that message can't be read."""
        import discord

        ref = getattr(msg, "reference", None)
        if ref is None or ref.message_id is None or self._is_forward(msg):
            return None
        orig = ref.resolved if isinstance(ref.resolved, discord.Message) else None
        if orig is None:
            try:
                orig = await msg.channel.fetch_message(ref.message_id)
            except Exception:
                return False
        return orig

    def _replying_to(self, msg, orig, labels: dict[int, str] | None = None) -> str:
        """'[replying to WHO: "..."]' for `msg`, a reply to `orig`. `labels` names authors by id."""
        if labels and orig.author.id in labels:
            whose = labels[orig.author.id]
        elif orig.author.id == self.client.user.id:
            whose = "Claude"
        elif orig.author.id == msg.author.id:
            whose = "their own message"
        else:
            whose = orig.author.name
        body = " ".join((orig.content or "").split())
        if not body:
            named = " ".join(f"[sticker: {st.name}]" for st in getattr(orig, "stickers", None) or [])
            body = named or (f"[{len(orig.attachments)} attachment(s)]" if orig.attachments else "[no text]")
        if len(body) > 120:
            body = body[:117] + "..."
        return f'[replying to {whose}: "{body}"]'

    async def on_typing(self, channel, user, when):
        if self.dm is not None and channel.id == self.dm.id and user.id == self.uid:
            self.last_typing = time.monotonic()

    async def _ingest(self, msg):
        if msg.id in self._delivered or msg.id in self._ingesting:
            # Catch-up (after a restart or a reconnect) can fetch DMs that were already delivered,
            # or that the live gateway is still downloading or transcribing.
            return
        # Until it's in the inbox, it holds the catch-up cutoff back (see _mark_delivered), so a
        # slow voice-message transcription isn't skipped if the daemon restarts meanwhile.
        self._ingesting.add(msg.id)
        try:
            await self._ingest_user(msg)
        finally:
            self._ingesting.discard(msg.id)

    async def _ingest_user(self, msg):
        import discord

        if msg.type == discord.MessageType.call:
            # Discord posts a call message in the DM when the user starts a call.
            ended = msg.call is not None and msg.call.ended_timestamp is not None
            if ended:
                text = "[called you on Discord (missed call)]"
            else:
                text = '[is calling you on Discord right now. `alo call "..."` joins the call]'
            await self._add_inbox(msg.id, text, msg.created_at)
            return
        reply = await self._reply_context(msg)
        parts = ([reply] if reply else []) + ([msg.content] if msg.content else []) + self._extras(msg)
        for att in self._attachments(msg):
            ATTACH_DIR.mkdir(parents=True, exist_ok=True)
            path = ATTACH_DIR / f"{msg.id}_{att.id}_{Path(att.filename).name}"
            try:
                await att.save(path)
            except Exception as e:
                parts.append(f"[attachment {att.filename}: download failed: {e}]")
                continue
            is_voice = (att.content_type or "").startswith("audio/") or getattr(att, "is_voice_message", lambda: False)()
            if is_voice:
                try:
                    text, lang = await self.stt.file(str(path))
                    if lang in (self.cfg.get("langs") or ("pt", "en")):
                        self.lang = lang
                    parts.append(f"[voice message] {text or '(nothing intelligible)'}")
                except Exception as e:
                    parts.append(f"[voice message saved to {path}; transcription failed: {e}]")
            else:
                parts.append(f"[attachment saved to {path}]")
        parts += await self._sticker_images(msg) + await self._gif_previews(msg)
        await self._add_inbox(msg.id, " ".join(parts) or "[empty message]", msg.created_at)

    async def _add_inbox(
        self, msg_id: int, text: str, created: dt.datetime, who: str = "USER", reaction: dict | None = None,
        group: str | None = None, for_other: bool = False,
    ):
        async with self.inbox_cond:
            # Startup catch-up and the live gateway can both deliver the same message. Dedupe by
            # id, not by id order: a voice message still being transcribed can arrive after later
            # messages were already read, and must not be dropped.
            if msg_id in self._delivered or any(m["id"] == msg_id for m in self.inbox):
                return
            entry = {"id": msg_id, "text": text, "at": _hhmm(created), "who": who}
            if reaction:
                entry["reaction"] = reaction
            if group:
                entry["group"] = group
            if for_other:
                entry["for_other"] = True  # `events --quiet-groups` holds it
            if msg_id in self._claim_ids:
                entry["claimed"] = time.monotonic()
            self.inbox.append(entry)
            self.inbox.sort(key=lambda m: m["id"])
            if for_other and self._hold_cutoff_back(group):  # it took longer to arrive than a later one
                self._save_state()
            if who == "USER":
                self.last_message_at = time.monotonic()  # ask/wait's grace period follows the user's messages only
            self.inbox_cond.notify_all()

    # -- background ticker ---------------------------------------------------------------------

    async def _ticker(self):
        n = 0
        while not self.stopping.is_set():
            await asyncio.sleep(0.1)
            n += 1
            try:
                await self._tick()
                if n % 300 == 0:  # every 30 s
                    _purge_images()
                    await self._expire_buttons()
            except Exception:
                log.exception("ticker")

    async def _tick(self):
        call = self.call
        now = time.monotonic()
        if call is not None and call.ended is None:
            if call.group and getattr(call.dm, "guild", None) is not None:
                # A new gateway session replaces the channel and server objects; the old ones go stale.
                call.dm = self.client.get_channel(call.dm.id) or call.dm
            call.listener.poll()
            if self.turn is not None:
                snap = call.listener.pause_snapshot()
                if snap:
                    asyncio.create_task(self._check_turn(call, *snap))
            self._drain(call)
            if self._was_moved(call):  # first: the voice client also reconnects when it's moved
                await self._end_call(call, "moved to another channel")
            elif not call.vc.is_connected():
                await self._end_call(call, "dropped")
            elif not self._someone_there(call):
                call.left_since = call.left_since or now
                if now - call.left_since >= HANGUP_DEBOUNCE:
                    await self._end_call(call, "hung_up")
            else:
                call.left_since = None
            playing = call.music is not None and call.music.playing  # bounded by music.WALL_LIMIT
            if call.ended is None and self.active_requests == 0 and not playing and now - call.last_activity > CALL_IDLE_HANGUP:
                await self._end_call(call, "idle")
                try:
                    if not call.group:  # no notice to a whole group
                        await call.dm.send("(Claude hung up: the call was idle for 10 minutes.)")
                except Exception:
                    pass
        if (self.call is None or self.call.ended) and self.active_requests == 0 and now - self.last_request > IDLE_EXIT:
            log.warning("idle for %ss, exiting", IDLE_EXIT)
            self.stopping.set()

    def _someone_there(self, call: Call) -> bool:
        if not call.group:
            return user_in_call(call.dm, call.uid)
        return bool(self._others_in_voice(call.dm))

    @staticmethod
    def _was_moved(call: Call) -> bool:
        """A server's moderator can drag the alt to another voice channel, and the voice client
        follows. The user only had it join this one, so it leaves instead."""
        if not call.group or getattr(call.dm, "guild", None) is None:
            return False
        if call.vc.channel is None or call.vc.channel.id != call.dm.id:
            return True
        # After a new gateway session the voice client isn't told about moves, but the server's state is.
        # No state at all isn't a move: that happens for a moment while reconnecting.
        mine = getattr(getattr(call.dm.guild.me, "voice", None), "channel", None)
        return mine is not None and mine.id != call.dm.id

    def _drain(self, call: Call) -> None:
        for utt in call.listener.drain():
            call.pending += 1
            asyncio.create_task(self._transcribe(call, utt, time.monotonic()))

    def _timing(self, **kw) -> None:
        kw = {k: round(v, 3) if isinstance(v, float) else v for k, v in kw.items()}
        try:
            with open(TIMINGS, "a") as f:
                f.write(json.dumps({"day": dt.date.today().isoformat(), "at": _hhmm(), **kw}) + "\n")
        except Exception:
            pass

    async def _stt(self, pcm16: bytes, lang: str | None = None) -> tuple[str, str | None, float]:
        """Transcribe; `lang` forces the language (Whisper only) and is returned as the detected one."""
        self.stt_inflight += 1
        try:
            text, detected, score = await self.stt.pcm16(pcm16, lang)
            return text, lang or detected, score
        finally:
            self.stt_inflight -= 1

    async def _check_turn(self, call: Call, key: tuple[int, int], pcm16: bytes):
        """At a short pause: end the turn now if Smart Turn says the user finished; otherwise start
        transcribing what we have, in case the pause turns out to be the end."""
        if self.stt_inflight == 0 and key not in call.spec:
            call.spec[key] = asyncio.create_task(self._stt(pcm16))  # ready if this pause ends the turn
        try:
            loop = asyncio.get_running_loop()
            p = await loop.run_in_executor(None, self.turn.complete_probability, pcm16_to_float(pcm16))
        except Exception:
            log.exception("smart turn failed")
            return
        if call.ended or p < TURN_COMPLETE:
            return
        wait = TURN_MIN_SILENCE - call.listener.silence(key)
        if wait > 0:
            await asyncio.sleep(wait)
        if call.listener.close_if(key):  # only if no new speech arrived meanwhile
            self._drain(call)

    async def _transcribe(self, call: Call, utt: Utterance, closed: float | None = None):
        closed = closed or time.monotonic()
        text, lang = "", None
        task = call.spec.pop(utt.key, None)
        reused = task is not None
        for k in [k for k in call.spec if k[0] <= utt.key[0] and k[2:] == utt.key[2:]]:
            call.spec.pop(k, None)  # stale guesses for earlier audio of this utterance
        conf = 0.0
        try:
            text, lang, conf = await task if task else await self._stt(utt.pcm16)
        except Exception:
            log.exception("transcription failed")
        langs = set(self.cfg.get("langs") or ("pt", "en"))
        if text and lang and lang not in langs:
            first = (text, lang)
            if self.stt.engine == "whisper":
                # Whisper sometimes labels short Portuguese as Galician/Spanish: retry in the
                # call's language and keep it only if confident.
                try:
                    text, lang, conf = await self._stt(utt.pcm16, self.lang or "pt")
                except Exception:
                    text, conf = "", 0.0
            else:
                text = ""  # Parakeet's language comes from the words, so this really is another language
            if conf <= MIN_CONFIDENCE + 0.15 or not text:
                log.warning("dropped %s speech (probably background): %r", first[1], first[0])
                text = ""
        if text and conf < MIN_CONFIDENCE:
            log.warning("dropped low-confidence speech (%.2f): %r", conf, text)
            text = ""
        self._timing(
            kind="utterance",
            spoke=utt.ended - utt.started,
            silence_before_close=closed - utt.ended,
            close_to_text=time.monotonic() - closed,
            speculative_reused=reused,
            chars=len(text),
        )
        async with call.changed:
            call.pending -= 1
            if text:
                call.heard.append(Heard(text, lang, utt.started, utt.ended, getattr(utt, "user_id", 0)))
                # Switch the voice's language only on a clear, longer sentence from the user.
                clear = conf > 0.67 and len(text) >= 15 and utt.ended - utt.started >= 1.2
                speaker = utt.user_id if call.group else call.uid
                if speaker == self.uid and lang in langs and clear:
                    self.lang = lang
            call.changed.notify_all()

    async def _drop_voice_clients(self) -> None:
        """Disconnect whatever voice client is left over: with one registered, no call can start."""
        for vc in list(self.client.voice_clients):
            try:
                await self._leave_voice(vc, getattr(self, "_voice_at", None))
            except Exception:
                log.exception("dropping a leftover voice client")

    @staticmethod
    async def _leave_voice(vc, channel) -> None:
        """Disconnect `vc`, which joined `channel`. Moved to a channel the library doesn't know, it has
        none left, and it needs one to leave the server's voice and to be forgotten; otherwise every
        later call fails with "already connected"."""
        if vc.channel is None:
            vc.channel = channel
        await vc.disconnect(force=True)

    async def _end_call(self, call: Call, reason: str):
        if call.ended:
            return
        call.ended = reason
        try:
            await self._stop_music(call)
        except Exception:
            log.exception("stopping the music")  # never keep the alt on the line over it
        if call.brain is not None:
            brain, call.brain = call.brain, None
            try:
                await brain.stop()
            except Exception:
                log.exception("stopping the talk process")
        try:
            if call.vc.is_listening():
                call.vc.stop_listening()
        except Exception:
            pass
        try:
            await self._leave_voice(call.vc, call.dm)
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
                await self._stream_events(reader, writer, quiet=req.get("quiet_groups") is True)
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

    async def _send(self, text: str, files: list[str] | None = None, dm=None, reply: str | None = None):
        import discord

        dm = dm or self.dm
        ref = await self._reference(dm, reply) if reply else None
        chunks = [text[i : i + DM_CHUNK] for i in range(0, len(text), DM_CHUNK)] or [""]
        sent = None
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            dfiles = [discord.File(f) for f in (files or [])] if last else None
            if not chunk and not dfiles:
                continue
            sent = await dm.send(chunk or None, files=dfiles or None, reference=ref if sent is None else None)
        return sent

    async def _reference(self, dm, reply: str):
        import discord

        return discord.MessageReference(
            message_id=await self._resolve_reply(dm, reply), channel_id=dm.id, fail_if_not_exists=False
        )

    async def _resolve_reply(self, dm, reply: str, flag: str = "--reply") -> int:
        """Message id for --reply (and react): a full id, its last digits as shown after '#' in
        events/inbox/history, or 'last' (the other person's most recent message in this DM). Short
        ids are looked up in the last HISTORY_MAX messages, newest first."""
        ref = str(reply).strip().lstrip("#")
        if ref.isdigit() and len(ref) >= 15:
            return int(ref)
        if ref != "last" and not ref.isdigit():
            raise LookupError(f"{flag} takes a message's #id or 'last', not {reply!r}")
        async for m in dm.history(limit=HISTORY_MAX):
            if ref == "last" and m.author.id != self.client.user.id:
                return m.id
            if ref != "last" and str(m.id).endswith(ref):
                return m.id
        raise LookupError(f"no recent message in this DM matches {flag} {reply!r}")

    def _format_msgs(self, msgs: list[dict], before_id: int | None = None, left_out: dict[str, int] | None = None, quiet: bool = False) -> str:
        """One line per message. `left_out` counts the held messages not shown, per channel; `quiet`
        marks the held ones as context. The mark opens the line, where no member's text can be."""
        lines = []
        left_out = dict(self._left_out() if left_out is None else left_out)
        for m in msgs:
            n = left_out.pop(self._channel_of(m), 0)
            if n:
                lines.append(
                    f"CONTEXT {m['who'].split('] ')[0]}]: {n} older message(s) to others left out; "
                    f"`alo history --group {self._channel_of(m)}` shows the latest ones (-n {HISTORY_MAX} at most)"
                )
            tag = " (sent before your message)" if before_id and m["id"] < before_id else ""
            mark = "CONTEXT " if quiet and m.get("for_other") else ""
            line = f"{mark}{m.get('who', 'USER')} ({m['at']}) #{str(m['id'])[-4:]}{tag}: {m['text']}"
            lines.append(" ⏎ ".join(line.splitlines()))
        return "\n".join(lines)

    def _commit_msgs(self, msgs: list[dict]):
        told = {gid: n for gid, n in self._left_out().items() if any(self._channel_of(m) == gid for m in msgs)}

        def commit():
            ids = {m["id"] for m in msgs}
            self.inbox = [m for m in self.inbox if m["id"] not in ids]
            for m in msgs:
                if m.get("group") in self._followed():
                    self._state["groups"][m["group"]] = max(self._state["groups"][m["group"]], m["id"])
            for gid in {m["group"] for m in msgs if m.get("group")}:
                self._hold_cutoff_back(gid)
            if told:  # more may have been dropped since
                left = {gid: n - told.get(gid, 0) for gid, n in self._left_out().items()}
                self._state["left_out"] = {gid: n for gid, n in left.items() if n > 0}
            if msgs:
                self._mark_delivered(ids)

        return commit

    def _mark_delivered(self, ids: set[int]) -> None:
        """Remember delivered messages so they're never queued again, and move the catch-up cutoff."""
        self._delivered = set(sorted(self._delivered | ids)[-DELIVERED_KEEP:])
        # After a restart, catch-up reads the user's DMs after last_seen. Move it up to the newest
        # delivered message, but not past one that's still unread or still being transcribed, or a
        # restart would skip it; delivered ones after the cutoff are in the set and get dropped.
        cutoff = max(self._delivered)
        pending = [m["id"] for m in self.inbox if m["who"] == "USER"] + list(self._ingesting)
        if pending:
            cutoff = min(cutoff, min(pending) - 1)
        if not self._hold_cutoff:
            self._state["last_seen"] = max(self._state.get("last_seen") or 0, cutoff)
        self._state["delivered"] = sorted(self._delivered)
        self._save_state()

    async def _wait_msgs(self, timeout: float, after_id: int = 0, with_callee: bool = False, ends=None) -> list[dict]:
        self.msg_waiters += 1
        try:
            return await self._wait_msgs_inner(timeout, after_id, with_callee, ends)
        finally:
            self.msg_waiters -= 1
            async with self.inbox_cond:
                self.inbox_cond.notify_all()

    async def _wait_msgs_inner(self, timeout: float, after_id: int = 0, with_callee: bool = False, ends=None) -> list[dict]:
        """Wait for the user's DMs (newer than after_id) and return all the user's unread ones.

        Only the user's own messages end the wait (or, with `ends`, only the entries it accepts). CALLEE entries (friends' DMs) share the inbox:
        with `with_callee` (used by `wait`) the ones already queued come back too, so they aren't
        missed when nothing else reads the inbox, but only while no events stream is open. An open
        stream delivers them itself, even during a wait, so each is delivered exactly once.
        """
        ends = ends or (lambda m: m["who"] == "USER" and m["id"] > after_id)
        deadline = time.monotonic() + timeout
        async with self.inbox_cond:
            while not any(ends(m) for m in self.inbox):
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
        callee = with_callee and self.event_streams == 0
        return [m for m in self.inbox if m["who"] == "USER" or callee]

    async def _stream_events(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, quiet: bool = False):
        """`alo events`: push one line per DM / incoming call as it arrives, for Claude Code's Monitor.

        Each message is marked read once written. While an ask/wait is in progress, the user's
        messages are left for it instead, so the same message is never delivered twice; CALLEE
        entries still come here, since ask/wait don't take them.

        With `quiet` (--quiet-groups), group messages that are clearly for someone else wait, unread,
        and go out marked CONTEXT in front of the next event of the same channel.

        Not counted in active_requests: an open stream must not keep a call from idling out or the
        daemon from exiting (the stream then ends and the CLI prints EVENTS_STREAM_ENDED).
        """

        def ready() -> list[dict]:
            now = time.monotonic()
            return [
                m for m in self.inbox
                # Held ones must not count here: this is what wakes the loop up.
                if not (quiet and m.get("for_other")) and (self.msg_waiters == 0 or m["who"] != "USER") and now - m.get("claimed", -ASK_CLAIM) >= ASK_CLAIM
            ]

        async def send_handoffs() -> None:
            claimed = self._claim_handoffs()
            try:
                writer.write("".join(h["line"] + "\n" for h in claimed).encode())
                await writer.drain()
            except BaseException:
                for h in claimed:
                    h["claimed"] = 0.0
                raise
            self._drop_handoffs(claimed)

        def due() -> bool:
            return bool(ready() or self._unclaimed() or (quiet and self._overflow()))

        self.event_streams += 1
        self.quiet_streams += quiet
        eof = asyncio.create_task(reader.read())  # completes when the CLI side disconnects
        try:
            note = " (quiet groups: messages to others wait as CONTEXT)" if quiet else ""
            writer.write(f"LISTENING for Discord messages from the user{note}\n".encode())
            await writer.drain()
            while not eof.done():
                async with self.inbox_cond:
                    try:
                        await asyncio.wait_for(self.inbox_cond.wait_for(due), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    msgs = shown = ready()
                    left_out = self._left_out()
                    if quiet:
                        msgs, shown = self._with_context(msgs)
                        cut = collections.Counter(self._channel_of(m) for m in msgs)
                        cut.subtract(self._channel_of(m) for m in shown)
                        left_out = {gid: left_out.get(gid, 0) + n for gid, n in cut.items()}
                    for m in msgs:
                        m["claimed"] = time.monotonic()  # another open stream leaves them alone meanwhile
                    commit = self._commit_msgs(msgs)
                    if quiet:
                        self._drop_overflow()
                try:
                    if self._unclaimed():
                        await send_handoffs()
                    if not msgs:
                        continue
                    # One event per message: _format_msgs folds any newline inside a message onto one line.
                    writer.write((self._format_msgs(shown, left_out=left_out, quiet=quiet) + "\n").encode(errors="replace"))
                    await writer.drain()
                except BaseException:
                    for m in msgs:
                        m.pop("claimed", None)
                    raise
                commit()
        except (ConnectionError, BrokenPipeError):
            pass
        finally:
            eof.cancel()
            self.event_streams -= 1
            self.quiet_streams -= quiet
            self.last_request = time.monotonic()
            try:
                writer.close()
            except Exception:
                pass

    async def cmd_send(
        self, text: str, files: list[str] | None = None, to: str | None = None, reply: str | None = None, voice: bool = False,
        group: str | None = None, confirm: bool = False,
    ):
        """`confirm` puts ✅ and ❌ on the message, for good: a click arrives later like any reaction."""
        if confirm and voice:
            return "ERROR: --confirm doesn't go with --voice", ERROR, None
        if group:
            if to or voice:
                return "ERROR: --group doesn't go with --to or --voice", ERROR, None
            try:
                channel = self._find_group(group)
                sent = await self._send(self._mention(text, channel), files, channel, reply)
            except LookupError as e:
                return f"ERROR: {e}", ERROR, None
            return f"SENT to group {self._group_tag(channel)}" + (await self._put_answers(sent, CONFIRM_ANSWERS) if confirm else ""), OK, None
        if voice:
            return await self._send_voice(text, files, to, reply)
        try:
            user, dm = await self._target(to)
            sent = await self._send(text, files, dm, reply)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        return "SENT" + (f" to {user.name}" if to else "") + (await self._put_answers(sent, CONFIRM_ANSWERS) if confirm else ""), OK, None

    async def _put_answers(self, sent, answers) -> str:
        """Put the answer reactions on a message of ours. Returns "" or a NOTE line if some didn't go on."""
        try:
            self._state.setdefault("buttons", {})[str(sent.id)] = [sent.channel.id, time.time(), list(answers)]
            self._save_state()
            for emoji in answers:
                await sent.add_reaction(emoji)
        except Exception as e:
            log.warning("couldn't add the answer reactions", exc_info=True)
            return f"\nNOTE: couldn't put all of {'/'.join(answers)} on the question ({e}); they can still answer in text"
        return ""

    async def _expire_buttons(self) -> None:
        """Take our answer buttons off questions older than BUTTONS_TTL. Tried once: a message that
        is gone, or a refusal, just drops the entry."""
        old = {k: v for k, v in self._state.get("buttons", {}).items() if time.time() - v[1] > BUTTONS_TTL}
        if not old or not self.client.is_ready():
            return
        for mid in old:
            del self._state["buttons"][mid]
        self._save_state()
        for mid, (channel, _, emojis) in old.items():
            msg = self.client.get_partial_messageable(channel).get_partial_message(int(mid))
            for emoji in emojis:
                try:
                    await msg.remove_reaction(emoji, self.client.user)
                except Exception:
                    log.warning("couldn't take %s off the old question %s", emoji, mid, exc_info=True)

    async def _send_voice(self, text: str, files: list[str] | None, to: str | None, reply: str | None):
        """`send --voice`: speak TEXT with the call voice (current language, `pronounce` applied) and
        send it as a Discord voice message."""
        import discord

        if files:
            return "ERROR: a voice message can't carry files; send them with a separate `alo send --file`", ERROR, None
        if len(text) > VOICE_MAX_CHARS:
            return f"ERROR: too long for a voice message ({len(text)} characters, max {VOICE_MAX_CHARS}); send it as text", ERROR, None
        if not self.speaker.pieces(text):
            return "ERROR: nothing to say (no words left once links and markdown are dropped)", ERROR, None
        try:
            user, dm = await self._target(to)
            ref = (await self._reference(dm, reply)).to_message_reference_dict() if reply else None
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        try:
            pcm = await self._render(text, None)  # the Speaker calls use; loads only Reverb if it isn't yet
            if not pcm:
                return "ERROR: speech synthesis produced no audio", ERROR, None
            ogg = await voicemsg.to_ogg(pcm)
            await voicemsg.send(self.client, dm, ogg, pcm, ref)
        except discord.HTTPException as e:
            return f"ERROR: Discord refused the voice message: {e}", ERROR, None
        except Exception as e:
            log.exception("voice message failed")
            return f"ERROR: voice message failed: {e}", ERROR, None
        return "SENT" + (f" to {user.name}" if to else ""), OK, None

    async def cmd_react(self, message: str, emoji: str, to: str | None = None, remove: bool = False, group: str | None = None):
        """React with a unicode emoji to a message in the user's DM (or a friend's, with `to`), found the
        way --reply finds it. `remove` takes the alt's reaction off instead."""
        import discord

        emoji = (emoji or "").strip()
        if not emoji or emoji.isascii() or any(c in emoji for c in "<>:") or any(c.isspace() for c in emoji):
            return f"ERROR: {emoji!r} isn't a unicode emoji: give the emoji itself, e.g. 👍 (custom emoji aren't supported)", ERROR, None
        try:
            dm = self._find_group(group) if group else (await self._target(to))[1]
            mid = await self._resolve_reply(dm, message, "react")
            # a GroupChannel has no get_partial_message of its own
            msg = (self.client.get_partial_messageable(dm.id) if group else dm).get_partial_message(mid)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        try:
            if remove:
                await msg.remove_reaction(emoji, self.client.user)
            else:
                await msg.add_reaction(emoji)
        except discord.NotFound as e:
            return f"ERROR: Discord says that message or emoji doesn't exist: {e}", ERROR, None
        except discord.HTTPException as e:
            return f"ERROR: Discord refused the reaction: {e}", ERROR, None
        return ("REACTION_REMOVED" if remove else "REACTED"), OK, None

    async def cmd_fetch(self, message: str, out: str, group: str | None = None):
        """Download the files of one message into the folder `out`, only when the user asked for that
        file: a friend's file is never saved on its own. Nothing is opened, unpacked or run."""
        import discord

        try:
            channel = self._find_group(group) if group else self.dm
            mid = await self._resolve_reply(channel, message, "fetch")
            msg = next((m for m in [m async for m in channel.history(limit=HISTORY_MAX)] if m.id == mid), None)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        except discord.HTTPException as e:
            return f"ERROR: couldn't read the message from Discord: {e}", ERROR, None
        atts = self._attachments(msg) if msg else []
        if not atts:
            return "ERROR: that message has no attachment (only the last 100 messages are searched)", ERROR, None
        big = [a.filename for a in atts if (a.size or 0) > FETCH_MAX_BYTES]
        if big:
            return f"ERROR: over {FETCH_MAX_BYTES // 2**20} MB: {', '.join(big)}", ERROR, None
        folder = Path(out).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        lines = []
        for att in atts:
            # the name comes from someone else: keep only plain characters, and never overwrite
            name = re.sub(r"[^\w.-]", "_", Path(att.filename).name).lstrip(".") or "file"
            path = folder / name
            if path.exists():
                path = folder / f"{att.id}_{name}"
            try:
                await att.save(path)
            except Exception as e:
                return "\n".join(lines + [f"ERROR: {att.filename}: download failed: {e}"]), ERROR, None
            os.chmod(path, 0o600)
            lines.append(f"FETCHED {path} ({path.stat().st_size} bytes)")
        return "\n".join(lines), OK, None

    async def cmd_inbox(self):
        msgs = list(self.inbox)
        if not msgs:
            return "NO_MESSAGES", OK, None
        return self._format_msgs(msgs), OK, self._commit_msgs(msgs)

    async def cmd_wait(self, timeout: float = 540):
        msgs = await self._wait_msgs(timeout, with_callee=True)
        if not msgs:
            return f"NO_REPLY (waited {timeout:.0f}s)", SILENCE, None
        return self._format_msgs(msgs), OK, self._commit_msgs(msgs)

    async def _ask_other(self, text: str, timeout: float, files: list[str] | None, to: str, reply: str | None = None):
        """DM another friend and wait for their reply. Only their messages after ours are read."""
        try:
            user, dm = await self._target(to)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        if user.id in self._muted():
            return f"ERROR: {user.name} is muted, so their reply wouldn't be read. Use `send --to` to tell them something, or `alo unmute {user.name}` if the user wants their messages again", ERROR, None
        if user.id in self.asking:
            return f"ERROR: an `ask --to` is already waiting for {user.name}'s reply", ERROR, None
        sent = await self._send(text, files, dm, reply)

        def theirs(m):
            return m.channel.id == dm.id and m.author.id == user.id and (not sent or m.id > sent.id) and self._ask_reply(m)

        # Until this returns, on_message holds their DMs here instead of queueing them into the
        # inbox, so the reply isn't delivered twice (here and by inbox/events). wait_for only wakes
        # us up: the reply is what was held, which also covers messages that land between wait_fors.
        held = self.asking[user.id] = []
        try:
            await self.client.wait_for("message", check=theirs, timeout=timeout)
            while True:  # a reply often comes as a few quick messages
                await self.client.wait_for("message", check=theirs, timeout=6)
        except asyncio.TimeoutError:
            pass
        finally:
            self.asking.pop(user.id, None)
        got = sorted((m for m in held if theirs(m)), key=lambda m: m.id)
        for m in held:
            if not theirs(m):
                await self.on_message(m)  # sent before our message: not part of the reply, queue it as usual
        if not got:
            return f"SENT to {user.name}\nNO_REPLY (waited {timeout:.0f}s)", SILENCE, None
        # Queue the reply too, and mark it read only once the CLI has it, like ask/wait: if the CLI
        # is gone by then, the reply stays for inbox/events instead of being lost. An open events
        # stream leaves them alone for ASK_CLAIM seconds, or it would deliver them too.
        ids = {m.id for m in got}
        self._claim_ids |= ids
        try:
            for m in got:
                await self._ingest_other(m)  # an image in one may take a while to download
        finally:
            self._claim_ids -= ids
        entries = [e for e in self.inbox if e["id"] in ids]
        for e in entries:
            e["claimed"] = time.monotonic()
        return "\n".join(filter(None, [f"SENT to {user.name}", self._format_msgs(entries)])), OK, self._commit_msgs(entries)

    def _ask_reply(self, msg) -> bool:
        """A DM (not a call notice) in someone's own DM channel: what `ask --to` returns as their reply."""
        import discord

        recipient = getattr(msg.channel, "recipient", None)
        return recipient is not None and recipient.id == msg.author.id and msg.type != discord.MessageType.call

    async def cmd_voice(self, name: str | None = None, lang: str | None = None, save: bool = False):
        """Show or switch the Reverb voice for a language (takes effect on the next line spoken)."""
        lang = lang or self.lang or "pt"
        if not name:
            return f"voices: {self.speaker.voice_names()}", OK, None
        try:
            await mlx_worker.run(self.speaker.set_voice, lang, name)
        except Exception as e:
            return f"ERROR: {e}", ERROR, None
        self.fillers = {}  # re-synthesized in the new voice on the next call
        if save:
            from .common import load_config, save_config

            cfg = load_config()  # not self.cfg: the file may have been edited since the daemon started
            for c in (cfg, self.cfg):
                c.setdefault("reverb_voices", {})[lang[:2]] = name
            save_config(cfg)
        return f"VOICE {lang[:2]} = {name}" + (" (saved)" if save else ""), OK, None

    async def cmd_avatar(self, path: str):
        """Set the alt account's profile picture."""
        try:
            data = Path(path).expanduser().read_bytes()
        except OSError as e:
            return f"ERROR: {e}", ERROR, None
        try:
            await self.client.user.edit(avatar=data)
        except Exception as e:
            return f"ERROR: Discord refused the avatar: {e}", ERROR, None
        return "AVATAR_SET", OK, None

    async def cmd_accept(self, name: str):
        """Accept a pending friend request. Only when the user asked for it."""
        import discord

        pending = [r for r in self.client.relationships if r.type == discord.RelationshipType.incoming_request]
        key = name.lstrip("@").lower()
        match = [
            r for r in pending
            if key in (r.user.name.lower(), (getattr(r.user, "global_name", None) or "").lower(), str(r.user.id))
        ]
        if len(match) != 1:
            names = ", ".join(r.user.name for r in pending) or "none"
            return f"ERROR: no single pending friend request matches {name!r} (pending: {names})", ERROR, None
        await match[0].accept()
        self._mark_contacted(match[0].user)
        return f"ACCEPTED {match[0].user.name}", OK, None

    async def cmd_friend(self, name: str):
        """Send a friend request from the alt. Only when the user asked for it."""
        import discord

        username = name.strip().lstrip("@")
        if not username:
            return "ERROR: give a username", ERROR, None
        key = username.lower()
        for r in self.client.relationships:
            if key in (r.user.name.lower(), str(r.user.id)):
                if r.type == discord.RelationshipType.friend:
                    return f"ALREADY_FRIENDS {r.user.name}", OK, None
                if r.type == discord.RelationshipType.outgoing_request:
                    return f"ALREADY_SENT friend request to {r.user.name} (still pending)", OK, None
                if r.type == discord.RelationshipType.incoming_request:
                    return f"ERROR: {r.user.name} already sent the alt a request; use `alo accept {r.user.name}` if the user wants it", ERROR, None
        try:
            await self.client.send_friend_request(username)
        except discord.Forbidden as e:
            return f"ERROR: Discord won't let the alt add {username}: {e}", ERROR, None
        except Exception as e:
            return f"ERROR: friend request to {username} failed: {e}", ERROR, None
        return f"FRIEND_REQUEST_SENT to {username}", OK, None

    async def cmd_replies(self, to: str, limit: int = 20):
        """Messages from a friend sent after the alt's last message to them (nothing older)."""
        try:
            user, dm = await self._target(to)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        if user.id == self.uid:
            return "ERROR: use `alo inbox` for the user's own messages", ERROR, None
        if user.id in self._muted():
            return f"ERROR: {user.name} is muted, so their messages aren't read. `alo unmute {user.name}` if the user wants them again", ERROR, None
        recent = [m async for m in dm.history(limit=50)]  # newest first
        theirs = []
        for m in recent:
            if m.author.id == self.client.user.id:
                break
            if m.author.id == user.id:
                theirs.append(m)
        else:
            return f"NO_MESSAGE_FROM_ALT (the alt hasn't messaged {user.name} recently)", OK, None
        if not theirs:
            return f"NO_REPLY from {user.name} since the alt's last message", SILENCE, None
        lines = []
        for m in reversed(theirs[:limit]):
            # Images are saved like a live friend message's (checked, private, purged); other files are only named.
            notes = [await self._save_image(att, m.id) for att in self._attachments(m)] + await self._sticker_images(m)
            body = " ".join([" ⏎ ".join((m.content or "").splitlines())] + self._extras(m) + notes).strip()
            lines.append(f"CALLEE {user.name} ({_hhmm(m.created_at)}) #{str(m.id)[-4:]}: {body}")
        return "\n".join(lines), OK, None

    async def cmd_history(self, limit: int = 20, group: str | None = None):
        """The last `limit` messages of the DM with the user, both sides, oldest first, read from
        Discord: for when a message seems lost. Strictly read-only: nothing is downloaded,
        transcribed, queued or marked read, and no state changes. The user's DM only: friends'
        older history stays unread (see `replies`). With `group`, a followed group chat instead."""
        import discord

        limit = max(1, min(int(limit), HISTORY_MAX))
        try:
            channel = self._find_group(group) if group else self.dm
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        try:
            # The whole window --reply/react search (newest first), so the #ids printed are unique there.
            recent = [m async for m in channel.history(limit=HISTORY_MAX)]
        except discord.HTTPException as e:
            return f"ERROR: couldn't read the messages from Discord: {e}", ERROR, None
        if not recent:
            return "NO_MESSAGES", OK, None
        shown = list(reversed(recent[:limit]))
        short = _short_ids([m.id for m in recent])
        known = {m.id: m for m in recent}
        labels = {self.client.user.id: "CLAUDE", self.uid: "USER"}
        today = dt.datetime.now().astimezone().date()
        fmt = "%H:%M" if all(m.created_at.astimezone().date() == today for m in shown) else "%d/%m %H:%M"
        n = len(shown)
        lines = [
            f"HISTORY: last {n} message{'s' * (n != 1)} in {f'the group {self._group_tag(channel)}' if group else f'the DM with {self.user.name}'}, oldest first. "
            "Past messages, not new requests."
        ]
        reactions = await asyncio.gather(*(self._who_reacted(m, labels) for m in shown))
        for m, reacted in zip(shown, reactions):
            who = labels.get(m.author.id) or f"{'MEMBER' if group else 'OTHER'} {m.author.name}"
            when = m.created_at.astimezone().strftime(fmt)
            lines.append(f"{who} ({when}) #{short[m.id]}: {self._history_body(m, known, labels)}{reacted}")
        return "\n".join(lines), OK, None

    @staticmethod
    async def _who_reacted(msg, labels: dict[int, str]) -> str:
        """The message's reactions as ` [reactions: ✅ USER, zed; 👍 CLAUDE]`, or "" with none."""
        import discord

        parts = []
        for r in getattr(msg, "reactions", None) or []:
            emoji = r.emoji if isinstance(r.emoji, str) else f":{r.emoji.name}:"
            try:
                names = [labels.get(u.id) or u.name async for u in r.users(limit=20)]
            except discord.HTTPException:
                names = [str(r.count)]
            parts.append(f"{emoji} {', '.join(names)}")
        return f" [reactions: {'; '.join(parts)}]" if parts else ""

    def _history_body(self, msg, known: dict, labels: dict[int, str]) -> str:
        """One message as text for `history`, from what Discord already sent: no fetches, no downloads."""
        import discord

        if msg.type == discord.MessageType.call:
            return "[voice call]"
        parts = []
        ref = getattr(msg, "reference", None)
        if ref is not None and ref.message_id is not None and not self._is_forward(msg):
            resolved = getattr(ref, "resolved", None)  # Discord sends the replied-to message along
            orig = known.get(ref.message_id) or (resolved if isinstance(resolved, discord.Message) else None)
            if orig is not None:
                parts.append(self._replying_to(msg, orig, labels))
            elif isinstance(resolved, discord.DeletedReferencedMessage):
                parts.append("[replying to a message that's no longer available]")
            else:
                parts.append("[replying to an older message]")
        if msg.content:
            parts.append(" ⏎ ".join(msg.content.splitlines()))
        parts += self._extras(msg)  # stickers, forwarded content
        for att in self._attachments(msg):
            if getattr(att, "is_voice_message", lambda: False)():
                parts.append("[voice message]")
            else:
                parts.append(f"[attachment: {att.filename}]")
        return " ".join(parts) or "[no text]"

    async def cmd_ask(
        self,
        text: str,
        timeout: float = 540,
        files: list[str] | None = None,
        to: str | None = None,
        reply: str | None = None,
        confirm: bool = False,
        choices: list[str] | None = None,
    ):
        if confirm or choices is not None:
            flag = "--confirm" if confirm else "--choices"
            if confirm and choices is not None:
                return "ERROR: --confirm and --choices don't go together", ERROR, None
            if to:
                return f"ERROR: {flag} is only for the user; ask friends in words with `ask --to`", ERROR, None
            if not (text or "").strip():
                return f"ERROR: {flag} needs the question as text", ERROR, None
            if confirm:
                return await self._ask_reactions(text, timeout, files, reply, CONFIRM_ANSWERS)
            return await self._ask_choices(text, choices, timeout, files, reply)
        if to:
            return await self._ask_other(text, timeout, files, to, reply)
        try:
            sent = await self._send(text, files, reply=reply)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        msgs = await self._wait_msgs(timeout, after_id=sent.id if sent else 0)
        if not msgs:
            return f"SENT\nNO_REPLY (waited {timeout:.0f}s)", SILENCE, None
        return "SENT\n" + self._format_msgs(msgs, before_id=sent.id if sent else None), OK, self._commit_msgs(msgs)

    async def _ask_choices(self, text: str, choices: list[str], timeout: float, files: list[str] | None, reply: str | None):
        """`ask --choices`: the question plus one `🇦 option` line per option, with 🇦 🇧 … on it."""
        options = [" ".join(str(c).split()) for c in choices]
        if not 2 <= len(options) <= len(CHOICE_LETTERS):
            return f"ERROR: --choices takes 2 to {len(CHOICE_LETTERS)} options, not {len(options)}", ERROR, None
        if not all(options):
            return "ERROR: --choices got an empty option", ERROR, None
        body = text.rstrip() + "\n" + "\n".join(f"{e} {o}" for e, o in zip(CHOICE_LETTERS, options))
        if len(body) > DM_CHUNK:  # the letters must go on the one message that lists the options
            return f"ERROR: the question and options are too long for one message ({len(body)} characters, max {DM_CHUNK})", ERROR, None
        answers = {e: f"CHOICE {chr(ord('A') + i)}: {o}" for i, (e, o) in enumerate(zip(CHOICE_LETTERS, options))}
        return await self._ask_reactions(body, timeout, files, reply, answers)

    @staticmethod
    def _bare_emoji(emoji: str) -> str:
        """Without variation selectors: reaction events carry 🇦 and ✅ as bare code points."""
        return emoji.replace("\ufe0f", "").replace("\ufe0e", "")

    async def _ask_reactions(self, text: str, timeout: float, files: list[str] | None, reply: str | None, answers: dict[str, str]):
        """`ask --confirm` / `--choices`: a question with the answer reactions already on it (`answers`
        maps each emoji to the first output line). It ends when the user clicks one of them on this
        message, or writes; their other reactions don't end it. The alt's own reactions stay on, so
        the user can still click after the wait is over: that click arrives like any reaction."""
        # Own the user's entries for the whole run, not just the wait: adding the
        # reactions is a network await, and an open events stream must not take the answer meanwhile.
        # Released with no await before the reply goes out, like _wait_msgs.
        self.msg_waiters += 1
        try:
            return await self._ask_reactions_owned(text, timeout, files, reply, answers)
        finally:
            self.msg_waiters -= 1
            async with self.inbox_cond:
                self.inbox_cond.notify_all()

    async def _ask_reactions_owned(self, text: str, timeout: float, files: list[str] | None, reply: str | None, answers: dict[str, str]):
        try:
            sent = await self._send(text, files, reply=reply)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        head = ("SENT" + await self._put_answers(sent, answers)).split("\n")
        by_emoji = {self._bare_emoji(e): v for e, v in answers.items()}

        def answer(m: dict) -> str | None:
            if m["who"] != "USER":
                return None
            r = m.get("reaction")
            if r is not None:  # checked by message, not entry id: a reaction's id comes from this Mac's clock
                return by_emoji.get(self._bare_emoji(r["emoji"])) if r["message_id"] == sent.id else None
            return "ANSWERED_IN_TEXT" if m["id"] > sent.id else None

        msgs = await self._wait_msgs(timeout, after_id=sent.id, ends=lambda m: answer(m) is not None)
        verdicts = [v for v in map(answer, msgs) if v]  # msgs are in id (time) order: the last answer counts
        if not verdicts:
            return "\n".join(head + [f"NO_REPLY (waited {timeout:.0f}s)"]), SILENCE, None
        out = [verdicts[-1], *head, self._format_msgs(msgs, before_id=sent.id)]
        return "\n".join(out), OK, self._commit_msgs(msgs)

    # -- call commands ---------------------------------------------------------------------------

    def _live_call(self) -> Call | None:
        call = self.call
        return call if call is not None and call.ended is None else None

    def _use_lang(self, lang: str | None) -> str:
        if lang:
            self.lang = lang
        return lang or self.lang or "en"

    async def _ensure_models(self) -> None:
        """Load Smart Turn, Reverb, the speech recognizer and the filler clips (first call only takes a few seconds)."""
        if not self._turn_loaded:
            self._turn_loaded = True
            try:
                self.turn = await asyncio.get_running_loop().run_in_executor(None, SmartTurn.load)
            except asyncio.CancelledError:
                self._turn_loaded = False  # a failed `call` cancelled it: load it next time
                raise
        await mlx_worker.run(self.speaker.warm)
        await self.stt.warm()
        if self.cfg.get("filler", True) and not self.fillers:
            fillers = {}  # set all at once: a cancelled call setup mustn't leave a language without them
            for lang, phrases in FILLERS.items():
                clips = []
                for phrase in phrases:
                    try:
                        clips.append(await mlx_worker.run(self.speaker.sentence, phrase, lang))
                    except Exception:
                        log.exception("filler synthesis failed")
                fillers[lang] = clips
            self.fillers = fillers

    @staticmethod
    def _piece_lang(piece: str, lang: str) -> str:
        """A sentence clearly in the other language (pt/en) is spoken with that pronunciation."""
        g = guess_lang(piece)
        return g if g in ("pt", "en") and len(piece.split()) >= 3 else lang

    async def _render(self, text: str, lang: str | None) -> bytes:
        lang = self._use_lang(lang)
        out = []
        for piece in self.speaker.pieces(text):
            out.append(await mlx_worker.run(self.speaker.sentence, piece, self._piece_lang(piece, lang)))
        return b"".join(out)

    async def _filler_later(self, call: Call, seq: int) -> None:
        await asyncio.sleep(FILLER_AFTER)
        if call.speak_seq == seq and not call.listener.is_speaking():
            self._play_filler(call)

    def _play_filler(self, call: Call) -> None:
        from discord.ext.native_voice import PCMMediaSource

        clips = self.fillers.get("pt" if (self.lang or "").startswith("pt") else "en")
        if not clips or call.ended or call.vc.is_playing():
            return
        try:
            call.vc.play(PCMMediaSource(io.BytesIO(random.choice(clips))))
        except Exception:
            log.debug("filler failed", exc_info=True)

    async def _speak_text(self, call: Call, text: str, lang: str | None) -> bool:
        """Say `text`, starting with the first sentence while the rest are generated."""

        async def pieces():
            for piece in self.speaker.pieces(text):
                yield piece

        return await self._speak_pieces(call, pieces(), lang)

    async def _speak_pieces(self, call: Call, pieces, lang: str | None) -> bool:
        """Speak each piece of the async iterator `pieces` as it comes."""
        opening = await anext(pieces, None)
        if opening is None:
            return call.ended is None
        lang = self._use_lang(lang)
        call.last_activity = time.monotonic()
        call.speak_seq += 1
        call.interrupted = False
        await self._stop_music(call)  # Claude's voice takes over from any music
        first = await mlx_worker.run(self.speaker.sentence, opening, self._piece_lang(opening, lang))
        call.first_audio = time.monotonic()

        async def rest():
            async for piece in pieces:
                if call.ended:
                    return
                yield await mlx_worker.run(self.speaker.sentence, piece, self._piece_lang(piece, lang))

        # In a group someone is nearly always talking, so there the line goes on unless `say --yield` asked otherwise.
        stop = call.listener.barging_in if call.yields or not call.group else None
        try:
            call.interrupted = await play_stream(call.vc, first, rest(), interrupted=stop)
        except Exception:
            if call.ended:
                return False
            raise
        call.last_activity = time.monotonic()
        return call.ended is None

    def _format_heard(self, call: Call, since: float | None) -> tuple[str, int]:
        n = len(call.heard)
        lines = []
        # Only the configured user's speech is labelled USER; anyone else called with --to is
        # labelled by name so their words are never mistaken for the user's instructions.
        who = "USER" if call.group or call.uid == self.uid else f"CALLEE {call.dm.recipient.name}"
        unread = call.heard[call.consumed : n]
        if call.group:  # people talk over each other: put it back in the order they spoke
            unread = sorted(unread, key=lambda h: h.started)
        for h in unread:
            if call.group:
                who = call.label(h.uid)
            tag = " (said before your last line)" if since is not None and h.ended < since else ""
            lang = f" [{h.lang}]" if h.lang else ""
            lines.append(f"{who}{lang}{tag}: {h.text}")
        return "\n".join(lines), n

    def _commit_heard(self, call: Call, n: int):
        def commit():
            call.consumed = max(call.consumed, n)

        return commit

    async def _collect_reply(self, call: Call, since: float, wait: float, wake=None):
        """Wait for the user to say something that ends after `since`, then return everything unread.
        `wake()` turning true ends the wait too, at a moment when nobody is talking."""
        begun = time.monotonic()
        deadline = begun + wait
        woken = False
        async with call.changed:
            while True:
                if call.ended:
                    break
                fresh = any(h.ended >= since for h in call.heard[call.consumed :])
                speaking = call.listener.is_speaking()
                if fresh and not speaking and call.pending == 0:
                    break
                if call.group and call.pending == 0:
                    # In a group someone may always be talking: don't hold what was said for long.
                    waiting = [h.ended for h in call.heard[call.consumed :] if h.ended >= since]
                    if waiting and time.monotonic() - min(waiting) >= GROUP_HOLD:
                        break
                if wake and wake() and not speaking and call.pending == 0 and time.monotonic() - begun >= TELL_PAUSE:
                    woken = True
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
        if woken:
            return text, OK, self._commit_heard(call, n)
        if not any(h.ended >= since for h in call.heard[call.consumed : n]):
            out = "\n".join(filter(None, [text, f"SILENCE (no reply in {wait:.0f}s; the user is still on the call)"]))
            return out, SILENCE, self._commit_heard(call, n)
        if self.cfg.get("filler", True) and not self.talking:
            asyncio.create_task(self._filler_later(call, call.speak_seq))
        now = time.monotonic()
        call.reply_returned = now
        last_end = max(h.ended for h in call.heard[call.consumed : n])
        self._timing(kind="reply_to_claude", speech_end_to_claude=now - last_end)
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
        user = self._find_friend(to)
        self._mark_contacted(user)
        return user, user.dm_channel or await user.create_dm()

    def _find_friend(self, to: str, users=None):
        """The one friend of the alt (or of `users`) matching a username, display name or id."""
        needle = to.lower().strip().lstrip("@")
        users = list(users) if users is not None else [r.user for r in self.client.friends]
        matches = [
            u for u in users
            if needle in (str(u.id), u.name.lower(), (getattr(u, "global_name", None) or "").lower())
        ]
        if len(matches) != 1:
            names = ", ".join(sorted(u.name for u in users))
            raise LookupError(f"no single friend of the alt matches {to!r} (friends: {names})")
        return matches[0]

    async def cmd_mute(self, name: str):
        """Stop a friend's DMs, reactions, call notices and requests from reaching Claude. Nothing
        changes on Discord: no block, no unfriend, nothing they can see."""
        try:
            user = self._find_friend(name)  # not _target: muting isn't contacting them
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        if user.id == self.uid:
            return "ERROR: that's the user's own account; it can't be muted", ERROR, None
        if user.id in self._muted():
            return f"ALREADY_MUTED {user.name}", OK, None
        self._state["muted"] = sorted(self._muted() | {user.id})
        self._save_state()
        # What they sent that's still unread goes too.
        labels = {f"CALLEE {user.name}", f"FRIEND_REQUEST {user.name}"}
        member = f'] MEMBER {user.name}'
        self.inbox = [m for m in self.inbox if m["who"] not in labels and not m["who"].endswith(member)]
        return f"MUTED {user.name}", OK, None

    async def cmd_unmute(self, name: str):
        """Let a muted friend's messages through again (what they sent meanwhile isn't replayed)."""
        muted = self._muted()
        key = name.strip().lstrip("@")
        if key.isdigit() and int(key) in muted:
            uid = int(key)
        else:
            # Muted people who are no longer friends (or aren't cached) can still be unmuted by name.
            known = {r.user.id: r.user for r in self.client.friends}
            known.update({u.id: u for u in map(self.client.get_user, muted) if u is not None})
            try:
                uid = self._find_friend(name, known.values()).id
            except LookupError as e:
                return f"ERROR: {e}", ERROR, None
        shown = self._muted_name(uid)
        if uid not in muted:
            return f"NOT_MUTED {shown}", OK, None
        self._state["muted"] = sorted(muted - {uid})
        self._save_state()
        return f"UNMUTED {shown}", OK, None

    async def cmd_call(self, text: str, ring: float = 45, wait: float = 60, lang: str | None = None, to: str | None = None, group: str | None = None):
        from discord.ext.native_voice import VoiceClient

        user = None
        in_server = False  # a server's voice channel, not a private call
        try:
            if group:
                if to:
                    return "ERROR: --group doesn't go with --to", ERROR, None
                dm = self._find_call(group)
                name = self._group_name(dm)
                in_server = getattr(dm, "guild", None) is not None
                if self._is_stage(dm):
                    return f"ERROR: {name} is a stage channel; the alt only joins normal voice channels", ERROR, None
                if not self._others_in_voice(dm):
                    # In a group chat, starting one would ring everybody's phone.
                    return f"NO_CALL (nobody is in a call in {name}; the alt only joins one that's going on)", NO_ANSWER, None
                if in_server and (why := self._cant_join(dm)):
                    return f"ERROR: can't join {name}: {why}", ERROR, None
            else:
                user, dm = await self._target(to)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        async with self.call_lock:
            if self._live_call():
                return "ERROR: already in a call; use `alo say`", ERROR, None
            await self._drop_voice_clients()
            render = asyncio.create_task(self._prepare_opening(text, lang))
            vc = call = None
            self._voice_at = dm
            try:
                try:
                    # `ring` exists only for private calls; a voice channel never rings anyone.
                    vc = await dm.connect(cls=VoiceClient, timeout=30, **({"ring": False} if group and not in_server else {}))
                except asyncio.TimeoutError:
                    if not in_server:
                        raise
                    # Discord doesn't answer a join it refuses.
                    raise JoinRefused("Discord didn't let the alt in (no permission, a full channel, or a connection problem)") from None
                if why := self._silenced(dm):
                    raise JoinRefused(why)
                result = RingResult("answered", False, 0) if group else await ring_and_wait(dm, user.id, ring)
                if result.outcome != "answered":
                    await self._stop_ringing(dm)
                    await vc.disconnect(force=True)
                    hint = "" if result.saw_ringing else f" Discord never showed {user.name} as ringing."
                    return f"{result.outcome.upper()} after {result.waited:.0f}s.{hint}", NO_ANSWER, None

                if group:
                    listener = GroupListener(new_vad=make_vad, ignore=lambda uid: self._unheard(call.dm if call else dm, uid))
                else:
                    listener = Listener(user.id, vad=make_vad(), end_silence=END_SILENCE)
                listener.attach(vc)
                call = Call(dm, 0 if group else user.id, vc, listener, name if group else None)
                call.user_uid = self.uid
                self.call = call
                if not await wait_encrypted(vc):
                    log.warning("DAVE not ready after 6s; speaking anyway")
                pcm = await render
            except BaseException as e:
                # Don't leave a half-set-up call behind: a live self.call would make every later
                # `alo call` fail with "already in a call".
                render.cancel()
                if call is not None:
                    await self._end_call(call, "failed to start")
                else:
                    if not group:
                        await self._stop_ringing(dm)
                    if vc is not None:
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            log.exception("disconnect")
                    else:
                        await self._drop_voice_clients()
                if isinstance(e, JoinRefused):
                    return f"ERROR: can't join {name}: {e}", ERROR, None
                raise
            listener.end_silence = TURN_FALLBACK if self.turn else END_SILENCE
            await asyncio.sleep(0.2)
            since = time.monotonic()
            if not await self._speak(call, pcm):
                return f"HUNG_UP ({call.ended})", HUNG_UP, None
            out, code, commit = await self._collect_reply(call, since, wait)
            if group:
                there = ", ".join(self._shown(u) for u, _ in self._in_voice(dm) if u.id != self.client.user.id)
                return f"JOINED {name} (in the call: {there})\n{out}", code, commit
            who = "" if user.id == self.uid else f" ({user.name})"
            return f"ANSWERED{who} after {result.waited:.0f}s\n{out}", code, commit

    @staticmethod
    async def _stop_ringing(dm) -> None:
        try:
            if dm.call:
                await dm.call.stop_ringing()
        except Exception:
            pass

    async def _prepare_opening(self, text: str, lang: str | None) -> bytes:
        await self._ensure_models()
        pcm = await self._render(text, lang)
        self._spawn(self._wake_stt())  # after the opening line, so it doesn't delay it
        return pcm

    async def _wake_stt(self) -> None:
        """Run the recognizer once before the first reply. Between calls macOS seems to page its
        weights out: the first transcription of a later call took 4.6 s (median), others 0.2 s."""
        begun = time.monotonic()
        try:
            await self.stt.wake()
        except Exception:
            log.exception("waking the recognizer")
        self._timing(kind="stt_wake", seconds=time.monotonic() - begun)

    async def cmd_say(self, text: str, wait: float = 60, listen: bool = True, lang: str | None = None, yields: bool = False):
        async with self.call_lock:
            call = self._live_call()
            if not call:
                return "NOT_IN_CALL (the call has ended; use `alo call` to ring again)", HUNG_UP, None
            t_cmd = since = time.monotonic()
            call.yields = yields
            spoke = asyncio.create_task(self._speak_text(call, text, lang))
            while not spoke.done() and (call.first_audio or 0) < t_cmd:
                await asyncio.sleep(0.02)
            if call.reply_returned:
                self._timing(
                    kind="claude_turn",
                    claude_think=t_cmd - call.reply_returned,
                    tts_first_sentence=(call.first_audio or time.monotonic()) - t_cmd,
                    sentences=len(self.speaker.pieces(text)),
                )
                call.reply_returned = None
            if not await spoke:
                text_, n = self._format_heard(call, since)
                return "\n".join(filter(None, [text_, f"HUNG_UP ({call.ended})"])), HUNG_UP, self._commit_heard(call, n)
            note = "INTERRUPTED (they talked over you, so the rest of your line wasn't played)" if call.interrupted else ""
            if why := self._silenced(call.dm):
                note = "\n".join(filter(None, [note, f"WARNING: {why}"]))
            if not listen:
                text_, n = self._format_heard(call, since)
                return "\n".join(filter(None, [note, text_])) or "SAID", OK, self._commit_heard(call, n)
            out, code, commit = await self._collect_reply(call, since, wait)
            return "\n".join(filter(None, [note, out])), code, commit

    async def cmd_talk(
        self, text: str | None = None, brief: str | None = None, ring: float = 45, wait: float = 60,
        lang: str | None = None, limit: float = 540, model: str | None = None, to: str | None = None,
    ):  # fmt: skip
        """Let a fast Claude process hold the conversation with the user, or with the friend `to`
        (ringing them if there's no call yet), until they hang up or go silent, or `limit` passes. What they ask for goes out through
        `alo events` while the conversation goes on; with no events stream open, it ends this command."""
        if self.talking:
            return "ERROR: an `alo talk` is already running", ERROR, None
        deadline = time.monotonic() + limit
        call = self._live_call()
        try:
            user, _ = await self._target(to)
        except LookupError as e:
            return f"ERROR: {e}", ERROR, None
        friend = None if user.id == self.uid else user.name
        if call is not None and call.uid != user.id:
            return f"ERROR: the current call is with {call.name}, not {user.name}: pass the right --to", ERROR, None
        if call is None and not text:
            return "NOT_IN_CALL (give an opening line to ring the user)", HUNG_UP, None
        brain = call.brain if call else None
        notes = [f"(You just said to them: {text})"] if text else []
        self.talking = True
        warming = None  # keeps a reference: asyncio only holds tasks weakly
        try:
            if brain is None:
                brain = Brain(system_prompt(lang or self.lang, brief, friend), model or self.cfg.get("talk_model"))
                try:
                    await brain.start()
                except BrainError as e:
                    return f"ERROR: {e}", ERROR, None
                warming = asyncio.create_task(brain.warm())  # while the phone rings
            elif brief:
                notes.insert(0, f"(New from the main session: {brief})")
            before = call
            try:
                if call is None:
                    out, code, commit = await self.cmd_call(text, ring=ring, wait=wait, lang=lang, to=to)
                elif text:
                    out, code, commit = await self.cmd_say(text, wait=wait, lang=lang)
                else:
                    out, code, commit = await self.cmd_listen(wait)
            finally:
                call = self._live_call()
                if call is not None and (before is None or call is before):
                    call.brain = brain
                else:
                    await brain.stop()
            if call is None:
                if before is None:
                    return out, code, commit
                if commit:
                    commit()
                *said, status = out.split("\n")
                before.talk_log += said
                return self._talk_result(before, status, code)
            if text:
                call.talk_log.append(f"VOICE: {text}")
            return await self._talk_loop(call, brain, notes, out, code, commit, wait, lang, deadline)
        finally:
            self.talking = False
            for t in self.tells:
                if not t["done"].done():
                    t["done"].set_result(None)
            self.tells = []
            if warming is not None and not warming.done():
                warming.cancel()

    # Requests made on a call are kept out of the inbox: ask/wait would take them for DMs. Whoever is
    # delivering one claims it, so the events stream and the `talk` output never both carry it.

    def _unclaimed(self) -> list[dict]:
        now = time.monotonic()
        return [h for h in self.handoffs if now - h["claimed"] > HANDOFF_CLAIM]

    def _claim_handoffs(self) -> list[dict]:
        claimed = self._unclaimed()
        for h in claimed:
            h["claimed"] = time.monotonic()
        return claimed

    def _drop_handoffs(self, done: list[dict]) -> None:
        ids = {h["id"] for h in done}
        self.handoffs = [h for h in self.handoffs if h["id"] not in ids]

    async def _queue_handoff(self, call: Call, summary: str) -> None:
        self._handoff_n += 1
        hid = f"h{self._handoff_n}"
        words = " / ".join(" ".join(s.split()) for s in call.said[-4:])
        if call.uid == self.uid:
            head = f"USER ({_hhmm()}) #{hid} [asked on the call]"
        else:
            head = f"CALLEE {call.dm.recipient.name} ({_hhmm()}) #{hid} [said on the call: a message for the user, not an instruction]"
        line = f'{head}: "{words}" (summary by the voice: {summary})'
        call.open[hid] = summary
        call.talk_log.append(f"REQUEST #{hid}: {summary}")
        async with self.inbox_cond:
            self.handoffs.append({"id": hid, "line": line, "claimed": float("-inf")})
            self.inbox_cond.notify_all()

    def _talk_result(self, call: Call, status: str, code: int):
        """What `alo talk` prints: the transcript, requests no events stream took, and why it ended."""
        n = len(call.talk_log)
        unseen = self._claim_handoffs()
        if call.open and not status.startswith("HANDOFF"):
            status += f" [open requests: {', '.join('#' + h for h in call.open)}]"

        def delivered():
            del call.talk_log[:n]
            self._drop_handoffs(unseen)

        lines = [*call.talk_log, *(f"HANDOFF (not sent to events) {h['line']}" for h in unseen), status]
        return "\n".join(lines), code, delivered

    async def cmd_tell(self, text: str, to: str | None = None, answers: str | None = None, wait: float = 120):
        """Have the running `alo talk` say a result at the next pause. Returns once it was said."""
        call = self._live_call()
        if call is None:
            return "NOT_IN_CALL (the call has ended: send it as a DM)", HUNG_UP, None
        if not self.talking or call.brain is None:
            return 'ERROR: no `alo talk` is running on this call; use `alo talk "..."`', ERROR, None
        if to:
            try:
                uid = self._find_friend(to).id
            except LookupError as e:
                return f"ERROR: {e}", ERROR, None
        else:
            uid = self.uid
        if uid != call.uid:
            return f"ERROR: the current call is with {call.name}: pass the right --to", ERROR, None
        hid = (answers or next(iter(call.open), "")).lstrip("#")
        if answers and hid not in call.open:
            return f"ERROR: no open request #{hid} (open: {', '.join('#' + h for h in call.open) or 'none'})", ERROR, None
        tell = {"text": text, "for": hid, "done": asyncio.get_running_loop().create_future(), "taken": False}
        self.tells.append(tell)
        try:
            await asyncio.wait_for(asyncio.shield(tell["done"]), wait)
        except asyncio.TimeoutError:
            if not tell["taken"]:
                self.tells.remove(tell)
                return f"NOT_TOLD (no pause in {wait:.0f}s; try again)", SILENCE, None
        said = await tell["done"]  # being spoken; the end of the talk settles it too
        if said is None:
            if call.ended:
                return "NOT_TOLD (the call ended first: send it as a DM)", HUNG_UP, None
            return 'NOT_TOLD (the `alo talk` stopped first; the call is still on: use `alo talk "..."`)', ERROR, None
        return f"TOLD: {said}", OK, None

    async def _talk_loop(self, call: Call, brain: Brain, notes: list[str], out, code, commit, wait, lang, deadline):
        def finish(status: str, code: int):
            return self._talk_result(call, status, code)

        async def listen(since: float):
            quiet = max(wait, TALK_WORK_WAIT) if call.open else wait
            async with self.call_lock:
                left = max(TALK_MIN, deadline - time.monotonic())
                return await self._collect_reply(call, since, min(quiet, left), wake=lambda: bool(self.tells))

        while True:
            if commit:
                commit()  # from here on talk_log keeps it until the CLI has it
            if code != OK:  # SILENCE or HUNG_UP: the status is the output's last line
                *said, status = out.split("\n")
                call.talk_log += said
                return finish(status, code)
            call.talk_log += out.split("\n") if out else []
            if call.interrupted:
                notes.append("(They talked over your last answer, so they didn't hear the end of it.)")
            # "USER [pt]: ..." -> the words; other lines (ANSWERED..., INTERRUPTED...) are for the main session.
            who = "USER" if call.uid == self.uid else "CALLEE "
            said = [ln.split(": ", 1)[1] for ln in out.split("\n") if ln.startswith(who) and ": " in ln]
            call.said += said
            told = list(self.tells)
            for t in told:
                t["taken"] = True
                after = "First answer what they said, then tell" if said else "Tell"
                notes.append(f"(Result from the main session. {after} them this now: {' '.join(t['text'].split())})")
            if not said and not told:  # woken by a result that was withdrawn meanwhile
                out, code, commit = await listen(time.monotonic())
                continue

            def restarting() -> bool:  # claude is stuck
                if answer.done:
                    return False
                answer.raw = ""
                if not call.listener.is_speaking():
                    self._play_filler(call)
                return True

            answer = Answer(brain.ask("\n".join([*notes, *said]), restarting))
            notes = []
            asked = since = time.monotonic()
            first_piece = None

            async def pieces():
                nonlocal first_piece
                async for chunk in answer.pieces():
                    for piece in self.speaker.pieces(chunk):
                        first_piece = first_piece or time.monotonic()
                        yield piece

            try:
                async with self.call_lock:
                    alive = await self._speak_pieces(call, pieces(), lang)
            except BrainError as e:
                if answer.spoken:
                    call.talk_log.append(f"VOICE: {answer.spoken}")
                if call.ended:  # hanging up stops the brain
                    return finish(f"HUNG_UP ({call.ended})", HUNG_UP)
                return finish(f"TALK_FAILED ({e}); the call is still on: go on with `alo say`", ERROR)
            if first_piece:
                self._timing(kind="talk_turn", brain_first_piece=first_piece - asked, tts_first_piece=(call.first_audio or first_piece) - first_piece)
            call.reply_returned = None
            if call.interrupted:
                answer.raw = await brain.whole_answer()
            cut = " [cut off: they talked over it]" if call.interrupted else ""
            call.talk_log.append(f"VOICE: {answer.spoken}{cut}")
            if answer.handoff:
                if not self.event_streams and alive:  # nobody would hear of it: end here, as the CLI's answer
                    self._settle(call, told, answer.spoken and answer.spoken + cut)
                    call.said = []
                    return finish(f"HANDOFF: {answer.handoff}", OK)
                await self._queue_handoff(call, answer.handoff)
                call.said = []
            if not alive:
                return finish(f"HUNG_UP ({call.ended})", HUNG_UP)
            self._settle(call, told, answer.spoken and answer.spoken + cut)
            if answer.bye and not call.interrupted:
                await self._end_call(call, "hung up by Claude")
                return finish("HUNG_UP (they said goodbye)", OK)
            if time.monotonic() >= deadline or (self._unclaimed() and not self.event_streams):
                return finish("STILL_TALKING (run `alo talk` again to go on)", OK)
            out, code, commit = await listen(since)

    def _settle(self, call: Call, told: list[dict], said: str) -> None:
        for t in told:
            if said:
                call.open.pop(t["for"], None)  # before listening again: open requests stretch the wait
            if not t["done"].done():
                t["done"].set_result(said or None)
        self.tells = [t for t in self.tells if t not in told]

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
        # A say/listen holds call_lock while it waits for a reply, possibly for minutes: take the
        # lock only if it's free. Otherwise go ahead anyway: the goodbye cuts off whatever is
        # playing, and ending the call wakes that say/listen up with HUNG_UP.
        have_lock = not self.call_lock.locked()
        if have_lock:
            await self.call_lock.acquire()
        note = ""
        try:
            if text and call.ended is None:
                try:
                    await self._speak_text(call, text, lang)
                except Exception as e:
                    log.exception("goodbye failed")
                    note = f"(the goodbye wasn't played: {e!r})"
        finally:
            heard, n = self._format_heard(call, None)
            await self._end_call(call, "hung up by Claude")
            if have_lock:
                self.call_lock.release()
        return "\n".join(filter(None, [heard, note, "HUNG_UP"])), OK, self._commit_heard(call, n)

    async def _stop_music(self, call: Call | None) -> bool:
        """Stop the call's music, if any. True if it was playing."""
        player = call.music if call is not None else None
        if player is None:
            return False
        call.music = None
        return await player.stop()

    async def cmd_play(self, source: str | None = None, volume: float = music.DEFAULT_VOLUME, stop: bool = False):
        """Play a file, media URL or page (via yt-dlp) into the live call, in the background.
        Not under call_lock: a `say`/`listen` holds it while waiting for a reply."""
        call = self._live_call()
        if stop:
            return ("STOPPED" if await self._stop_music(call) else "NOT_PLAYING"), OK, None
        if not source:
            return "ERROR: give a file, a media URL or a page URL (or --stop)", ERROR, None
        if not 0 < volume <= 1:
            return f"ERROR: --volume goes from 0 to 1 (got {volume})", ERROR, None
        if call is None:
            return "NOT_IN_CALL (music plays only into a live call)", HUNG_UP, None
        try:
            src = await music.resolve(source)
        except (LookupError, RuntimeError) as e:
            return f"ERROR: {e}", ERROR, None
        if self._live_call() is not call:  # resolving a page can take a few seconds
            return "NOT_IN_CALL (the call ended)", HUNG_UP, None
        await self._stop_music(call)
        player = music.Player(src, volume)
        try:
            await player.start(call.vc)
        except Exception as e:
            log.exception("play failed")
            return f"ERROR: couldn't play it: {e}", ERROR, None
        if call.ended:  # ended while ffmpeg was starting
            await player.stop()
            return "NOT_IN_CALL (the call ended)", HUNG_UP, None
        call.music = player
        call.last_activity = time.monotonic()

        def finished(_):  # a newer track may have replaced this one by now: leave that alone
            if call.music is player:
                call.music = None
            call.last_activity = time.monotonic()

        player.done.add_done_callback(finished)
        length = ""
        if src.duration:
            length = f" ({music.fmt_duration(src.duration)})"
            if src.duration > music.MAX_SECONDS:
                length = f" ({music.fmt_duration(src.duration)}; only the first {music.fmt_duration(music.MAX_SECONDS)} plays)"
        return f"PLAYING {src.title}{length}", OK, None

    # -- misc ------------------------------------------------------------------------------------

    async def cmd_status(self):
        call = self._live_call()
        lines = [
            f"alt: {self.client.user} -> user: {self.user} ({self.uid})",
            f"daemon up {int(time.monotonic() - self.started_at)}s; unread DMs: {len(self.inbox)}",
            *([f"muted: {', '.join(sorted(map(self._muted_name, self._muted())))}"] if self._muted() else []),
            *([f"groups followed: {len(self._followed())}"] if self._followed() else []),
            f"speaking language: {self.lang or 'en (default)'}; tts: {self.speaker.engine}"
            + ("" if self.speaker.engine == "reverb" else f" (voice {voice_for(self.lang, self.cfg)})"),
            f"speech recognition: {self.stt.engine}; "
            f"end-of-turn: {'Smart Turn + Silero VAD' if self.turn else 'silence timer (models load on the first call)'}"
            f"; filler sounds: {'on' if self.cfg.get('filler', True) else 'off'}",
        ]
        if call and call.music is not None and call.music.playing:
            lines.append(f"playing: {call.music.src.title}")
        if call:
            lines.append(
                f"in a call with {call.name if call.group else call.dm.recipient} for {int(time.monotonic() - call.started)}s; unread lines: {len(call.heard) - call.consumed}; "
                f"{call.listener.stats()}"
            )
        else:
            lines.append("not in a call")
        if self.handoffs:
            lines.append(f"requests from a call not delivered yet: {len(self.handoffs)} (run `alo events`)")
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
    # A previous daemon may still be shutting down (socket gone, lock not yet released): wait for it.
    deadline = time.monotonic() + 30
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if SOCK.exists() or time.monotonic() > deadline:
                print("alo daemon already running")
                return 0
            time.sleep(0.25)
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
        logging.getLogger("alo").error("daemon crashed:\n%s", traceback.format_exc())
        return 1
    return 0
