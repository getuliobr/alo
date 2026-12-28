"""alo: reach the user on Discord (DMs and voice calls) through a selfbot on their alt account.

Exit codes: 0 ok / got a reply, 1 error, 2 no answer or declined, 3 hung up / not in a call,
4 silence (no reply within the wait).
"""

from __future__ import annotations

import argparse
import os
import sys

# Leave headroom under Claude Code's 10-minute Bash limit.
MAX_WAIT = 570


def _text(value: str | None) -> str | None:
    if value == "-":
        return sys.stdin.read().strip()
    return value


def _files(paths: list[str]) -> list[str]:
    # The daemon runs in another working directory: send it absolute paths.
    return [os.path.abspath(p) for p in paths]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="alo", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--debug", action="store_true", help="verbose library logging (setup/test-call)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    s = sub.add_parser("setup", help="save the alt's token (hidden prompt, or from the clipboard) and pick your main account")
    s.add_argument("--user", help="your main account's username or id, if the alt has several friends")

    t = sub.add_parser("test-call", help="standalone check: ring, talk, record a reply, play it back, hang up")
    t.add_argument("--ring", type=float, default=45)
    t.add_argument("--lang", choices=["en", "pt"], default="en")
    t.add_argument("--diag", action="store_true", help="log every received packet and the DAVE state to ~/.cache/alo")

    c = sub.add_parser("call", help="ring the user, say TEXT when they answer, return what they say back")
    c.add_argument("text", help="opening line ('-' reads stdin)")
    c.add_argument("--ring", type=float, default=45, help="seconds to ring (default 45)")
    c.add_argument("--wait", type=float, default=60, help="seconds to wait for their reply (default 60)")
    c.add_argument("--lang", help="voice language: en or pt (default: the language the user last spoke)")
    c.add_argument("--to", help="call another friend of the alt (username, display name or id) instead of the user")
    c.add_argument("--group", help="join the call going on in a followed group chat, or a voice channel of a joined server (id or name, see `alo groups`); never starts one")

    sy = sub.add_parser("say", help="in the active call: say TEXT, then return the user's reply")
    sy.add_argument("text", help="what to say ('-' reads stdin)")
    sy.add_argument("--wait", type=float, default=60, help="seconds to wait for a reply (default 60)")
    sy.add_argument("--no-listen", action="store_true", help="return as soon as it's said (e.g. 'one moment, checking')")
    sy.add_argument("--yield", dest="yields", action="store_true", help="group call: stop if someone talks over it (one-to-one calls always do)")
    sy.add_argument("--lang")

    tk = sub.add_parser("talk", help="let a fast Claude hold the call with the user (rings them if needed); requests come through `alo events`")
    tk.add_argument("text", nargs="?", help="opening line, or what to say when resuming ('-' reads stdin)")
    tk.add_argument("--brief", help="context for the conversation: what's going on, what to say or ask")
    tk.add_argument("--ring", type=float, default=45)
    tk.add_argument("--wait", type=float, default=60, help="seconds of silence before it comes back (default 60)")
    tk.add_argument("--limit", type=float, default=480, help="come back after this many seconds of talk (default 480; up to 3600 when run in the background)")
    tk.add_argument("--model", help="Claude model for the conversation (default: sonnet, or talk_model in the config)")
    tk.add_argument("--lang")
    tk.add_argument("--to", help="talk with another friend of the alt instead of the user (repeat it when resuming)")

    te = sub.add_parser("tell", help="while `alo talk` runs: have it say a result at the next pause")
    te.add_argument("text", help="the result, as facts to tell ('-' reads stdin)")
    te.add_argument("--for", dest="answers", metavar="ID", help="the request it answers, e.g. h2 (default: the oldest open one)")
    te.add_argument("--to", help="the friend on the call, if it isn't the user")

    li = sub.add_parser("listen", help="in the active call: return what the user says next (or already said)")
    li.add_argument("--wait", type=float, default=60)

    h = sub.add_parser("hangup", help="say an optional goodbye and leave the call")
    h.add_argument("text", nargs="?", help="goodbye line")
    h.add_argument("--lang")

    se = sub.add_parser("send", help="send a DM to the user")
    se.add_argument("text", help="message ('-' reads stdin)")
    se.add_argument("--file", action="append", default=[], help="attach a file (repeatable)")
    se.add_argument("--to", help="DM another friend of the alt instead of the user")
    se.add_argument("--group", help="send to a followed group chat instead (name or id, see `alo groups`)")
    se.add_argument("--reply", help="reply to a message: the #id shown in events/inbox/history output (e.g. 4821) or 'last'")
    se.add_argument("--voice", action="store_true", help="send TEXT as a Discord voice message, spoken in the call voice (short messages)")
    se.add_argument("--confirm", action="store_true", help="put ✅ and ❌ on it to click; returns right away, the click arrives in events (not with --voice)")

    a = sub.add_parser("ask", help="send a DM and wait for the user's reply")
    a.add_argument("text", help="message ('-' reads stdin)")
    a.add_argument("--timeout", type=float, default=540, help=f"seconds to wait (default 540, max {MAX_WAIT})")
    a.add_argument("--file", action="append", default=[])
    a.add_argument("--to", help="ask another friend of the alt; their reply is labelled CALLEE")
    a.add_argument("--reply", help="reply to a message: the #id shown in events/inbox/history output (e.g. 4821) or 'last'")
    a.add_argument("--confirm", action="store_true", help="yes/no question: put ✅ and ❌ on it for the user to click (not with --to)")
    a.add_argument(
        "--choices", nargs="+", metavar="OPTION",
        help="multiple choice (2-20 options, after the question): listed as 🇦 🇧 … with those reactions on it (not with --to)",
    )

    w = sub.add_parser("wait", help="wait for the user's next DM (returns unread ones right away)")
    w.add_argument("--timeout", type=float, default=540)

    sub.add_parser("inbox", help="print unread DMs from the user without waiting")
    hi = sub.add_parser("history", help="read-only: the last messages of the DM with the user, both sides, oldest first")
    hi.add_argument("-n", "--limit", type=int, default=20, help="how many (default 20, max 100)")
    hi.add_argument("--group", help="read a followed group chat instead")
    gr = sub.add_parser("groups", help="list the group chats shared with the user and the channels of joined servers (voice ones are marked), or start/stop reading one")
    gx = gr.add_mutually_exclusive_group()
    gx.add_argument("--follow", metavar="NAME", help="read this group or text channel (name or id): its messages come through events/inbox")
    gx.add_argument("--unfollow", metavar="NAME", help="stop reading it")
    vo = sub.add_parser("voice", help="show or switch the Reverb voice (preset name or .json path)")
    vo.add_argument("name", nargs="?", help="e.g. pt_male_standard, custom_pt_1, or a path")
    vo.add_argument("--lang", help="pt or en (default: the current language)")
    vo.add_argument("--save", action="store_true", help="also make it the default in the config")
    ac = sub.add_parser("accept", help="accept a pending friend request (only when the user asked)")
    ac.add_argument("name", help="username, display name or id of who sent it")
    fr = sub.add_parser("friend", help="send a friend request from the alt (only when the user asked)")
    fr.add_argument("name", help="their Discord username")

    pl = sub.add_parser("play", help="in the active call: play a file, media URL or page (YouTube...) in the background")
    pl.add_argument("source", nargs="?", help="a local audio/video file, a direct media URL, or a page URL (via yt-dlp)")
    pl.add_argument("--volume", type=float, default=0.5, help="0 to 1 (default 0.5, under the voice)")
    pl.add_argument("--stop", action="store_true", help="stop the music")

    mu = sub.add_parser("mute", help="stop a friend's messages from reaching Claude (nothing changes on Discord)")
    mu.add_argument("name", help="username, display name or id")
    um = sub.add_parser("unmute", help="let a muted friend's messages through again")
    um.add_argument("name", help="username, display name or id")

    av = sub.add_parser("avatar", help="set the alt account's profile picture")
    av.add_argument("path", help="PNG or JPEG file")
    rc = sub.add_parser("react", help="react with an emoji to a message")
    rc.add_argument("message", help="the digits after '#' in an events/inbox/history line (e.g. 4821), a full message id, or 'last'")
    rc.add_argument("emoji", help="a unicode emoji, e.g. 👍")
    rc.add_argument("--to", help="react in a friend's DM instead of the user's")
    rc.add_argument("--group", help="react in a followed group chat")
    rc.add_argument("--remove", action="store_true", help="take the alt's reaction off instead")
    wh = sub.add_parser("who", help="who is in a voice call right now")
    wh.add_argument("--group", help="only this followed group or voice channel (name or id)")
    sub.add_parser("servers", help="the servers the alt is in, and how many of its own messages each has (read-only)")
    js = sub.add_parser("join-server", help="join one server by its invite (only when the user asked)")
    js.add_argument("invite", help="the invite link or code")
    js.add_argument("--name", required=True, help="the server's id or exact name, as a check")
    ls = sub.add_parser("leave-server", help="leave one server (only when the user asked)")
    ls.add_argument("server", help="the server's id, from `alo servers`")
    ls.add_argument("--name", required=True, help="its exact name, as a check")
    er = sub.add_parser("erase-mine", help="slowly delete the alt's own messages in one server (only when the user asked)")
    er.add_argument("server", help="the server's id, from `servers`")
    er.add_argument("--expect", type=int, default=0, help="how many messages the user approved; anything else is refused")
    er.add_argument("--stop", action="store_true", help="stop a deletion in progress")
    fe = sub.add_parser("fetch", help="download the files of one message (only when the user asked for that file)")
    fe.add_argument("message", help="the digits after '#' in an events/inbox/history line, or a full message id")
    fe.add_argument("--group", help="a message of a followed group chat")
    fe.add_argument("--out", required=True, help="folder to save into (made if missing)")
    rp = sub.add_parser("replies", help="a friend's messages sent after the alt's last message to them")
    rp.add_argument("--to", required=True, help="friend username, display name or id")
    ev = sub.add_parser("events", help="stream the user's DMs and incoming calls, one line each (for Claude Code's Monitor)")
    ev.add_argument("--quiet-groups", action="store_true", help="hold group messages that are clearly for someone else; they come as CONTEXT lines before that channel's next event")
    sub.add_parser("status", help="daemon and call state")
    sub.add_parser("stop", help="stop the background daemon (hangs up any call)")
    sub.add_parser("daemon", help=argparse.SUPPRESS)

    args = p.parse_args(argv)
    cmd = args.cmd

    if cmd == "setup":
        from .setup_account import run

        run(args.user, args.debug)
        return 0
    if cmd == "test-call":
        from .test_call import run

        return run(args.ring, args.lang, args.debug, args.diag)
    if cmd == "daemon":
        from .daemon import run

        return run()

    from . import client

    if cmd == "stop":
        return client.stop()
    if cmd == "status":
        return client.request({"cmd": "status"}, 15)
    if cmd == "inbox":
        return client.request({"cmd": "inbox"}, 15)
    if cmd == "history":
        req = {"cmd": "history", "limit": args.limit}  # the daemon clamps it to 1-100
        if args.group:
            req["group"] = args.group
        return client.request(req, 60)
    if cmd == "who":
        return client.request({"cmd": "who", "group": args.group}, 30)
    if cmd == "servers":
        return client.request({"cmd": "servers"}, 300)
    if cmd == "join-server":
        return client.request({"cmd": "join_server", "invite": args.invite, "name": args.name}, 60)
    if cmd == "leave-server":
        return client.request({"cmd": "leave_server", "server": args.server, "name": args.name}, 60)
    if cmd == "erase-mine":
        return client.request({"cmd": "erase_mine", "server": args.server, "expect": args.expect, "stop": args.stop}, 300)
    if cmd == "fetch":
        return client.request({"cmd": "fetch", "message": args.message, "group": args.group, "out": os.path.abspath(os.path.expanduser(args.out))}, 180)
    if cmd == "groups":
        return client.request({"cmd": "groups", "follow": args.follow, "unfollow": args.unfollow}, 30)
    if cmd == "events":
        return client.events(args.quiet_groups)
    if cmd == "send":
        req = {"cmd": "send", "text": _text(args.text), "files": _files(args.file)}
        if args.to:
            req["to"] = args.to
        if args.reply:
            req["reply"] = args.reply
        if args.group:
            req["group"] = args.group
        if args.voice:
            req["voice"] = True  # only when set: a daemon running older code then still takes plain sends
        if args.confirm:
            req["confirm"] = True
        return client.request(req, 180 if args.voice else 60)  # the first voice message loads the TTS model
    if cmd == "ask":
        timeout = min(args.timeout, MAX_WAIT)
        req = {"cmd": "ask", "text": _text(args.text), "timeout": timeout, "files": _files(args.file)}
        if args.to:
            req["to"] = args.to
        if args.reply:
            req["reply"] = args.reply
        if args.confirm:
            req["confirm"] = True
        if args.choices is not None:
            req["choices"] = args.choices
        return client.request(req, timeout + 90)
    if cmd == "voice":
        return client.request({"cmd": "voice", "name": args.name, "lang": args.lang, "save": args.save}, 60)
    if cmd == "accept":
        return client.request({"cmd": "accept", "name": args.name}, 60)
    if cmd == "friend":
        return client.request({"cmd": "friend", "name": args.name}, 60)
    if cmd == "play":
        if args.stop:
            return client.request({"cmd": "play", "stop": True}, 30)
        if not args.source:
            p.error("play needs a file or URL, or --stop")
        source = args.source
        if not source.lower().startswith(("http://", "https://")):
            source = os.path.abspath(os.path.expanduser(source))  # the daemon runs in another directory
        return client.request({"cmd": "play", "source": source, "volume": args.volume}, 150)
    if cmd in ("mute", "unmute"):
        return client.request({"cmd": cmd, "name": args.name}, 30)
    if cmd == "avatar":
        return client.request({"cmd": "avatar", "path": os.path.abspath(args.path)}, 60)
    if cmd == "react":
        req = {"cmd": "react", "message": args.message, "emoji": args.emoji}
        if args.to:
            req["to"] = args.to
        if args.group:
            req["group"] = args.group
        if args.remove:
            req["remove"] = True
        return client.request(req, 60)
    if cmd == "replies":
        return client.request({"cmd": "replies", "to": args.to}, 60)
    if cmd == "wait":
        timeout = min(args.timeout, MAX_WAIT)
        return client.request({"cmd": "wait", "timeout": timeout}, timeout + 90)

    if cmd == "call":
        wait = min(args.wait, MAX_WAIT - args.ring)
        req = {"cmd": "call", "text": _text(args.text), "ring": args.ring, "wait": wait, "lang": args.lang, "to": args.to}
        if args.group:
            req["group"] = args.group
        return client.request(req, args.ring + wait + 120)
    if cmd == "say":
        wait = min(args.wait, MAX_WAIT)
        req = {"cmd": "say", "text": _text(args.text), "wait": wait, "listen": not args.no_listen, "lang": args.lang, "yields": args.yields}
        return client.request(req, wait + 120)
    if cmd == "talk":
        limit = min(args.limit, 3600)
        req = {"cmd": "talk", "text": _text(args.text), "brief": args.brief, "ring": args.ring, "wait": args.wait}
        req |= {"lang": args.lang, "limit": limit, "model": args.model}
        if args.to:
            req["to"] = args.to
        return client.request(req, args.ring + limit + args.wait + 120)
    if cmd == "tell":
        req = {"cmd": "tell", "text": _text(args.text)}
        if args.answers:
            req["answers"] = args.answers
        if args.to:
            req["to"] = args.to
        return client.request(req, 300)
    if cmd == "listen":
        wait = min(args.wait, MAX_WAIT)
        return client.request({"cmd": "listen", "wait": wait}, wait + 60)
    if cmd == "hangup":
        return client.request({"cmd": "hangup", "text": _text(args.text), "lang": args.lang}, 120)
    return 1


if __name__ == "__main__":
    sys.exit(main())
