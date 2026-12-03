"""`callme setup`: store the alt account's token and pick which friend (your main account) to reach.

The token never goes through argv or the chat. It comes from a hidden prompt when run in a
real terminal, or from the clipboard when run without a TTY (for example with `!` in Claude Code),
and the clipboard is cleared afterwards.
"""

from __future__ import annotations

import asyncio
import getpass
import subprocess
import sys

from .common import CONFIG_FILE, TOKEN_RE, load_config, quiet_logging, save_config


def _clean(raw: str) -> str:
    return raw.strip().strip('"').strip("'").strip()


def _read_token(existing: str | None) -> tuple[str | None, bool]:
    """Return (token, came_from_clipboard)."""
    if sys.stdin.isatty():
        hint = " (Enter keeps the saved one)" if existing else ""
        raw = getpass.getpass(f"Alt account token{hint}: ")
        token = _clean(raw) or existing
        return token, False

    clip = _clean(subprocess.run(["pbpaste"], capture_output=True, text=True).stdout)
    if TOKEN_RE.match(clip):
        return clip, True
    return existing, False


async def _inspect(token: str) -> tuple[str, int, list[tuple[int, str, str]]]:
    import discord

    client = discord.Client()
    result: dict = {}

    @client.event
    async def on_ready():
        friends = []
        for rel in client.friends:
            u = rel.user
            friends.append((u.id, u.name, u.global_name or ""))
        result["me"] = (str(client.user), client.user.id)
        result["friends"] = friends
        await client.close()

    try:
        await asyncio.wait_for(client.start(token), timeout=60)
    except discord.LoginFailure:
        raise SystemExit("Discord rejected that token. Copy it again from the alt's browser session.")
    finally:
        if not client.is_closed():
            await client.close()
    if "me" not in result:
        raise SystemExit("Logged in but never got the account data from Discord. Try again.")
    name, uid = result["me"]
    return name, uid, result["friends"]


def run(user: str | None, debug: bool) -> None:
    quiet_logging(debug)
    cfg = load_config()
    token, from_clipboard = _read_token(cfg.get("token"))
    if not token:
        raise SystemExit(
            "No token found. Copy the alt account's token to the clipboard and run `callme setup` again,\n"
            "or run it in a normal terminal to type it at a hidden prompt."
        )
    if not TOKEN_RE.match(token):
        raise SystemExit("That doesn't look like a Discord token.")

    me_name, me_id, friends = asyncio.run(_inspect(token))
    print(f"Logged in as the alt: {me_name} ({me_id})")

    cfg["token"] = token
    cfg["alt_id"] = me_id
    save_config(cfg)
    if from_clipboard:
        subprocess.run(["pbcopy"], input=b"")
        print("Token saved; clipboard cleared.")
    else:
        print("Token saved.")

    if not friends:
        raise SystemExit(
            "The alt has no friends on Discord. Send a friend request between the alt and your main account,\n"
            "accept it, then run `callme setup` again (the token is already saved)."
        )

    chosen = None
    if user:
        needle = user.lower().lstrip("@")
        matches = [f for f in friends if str(f[0]) == needle or f[1].lower() == needle or f[2].lower() == needle]
        if len(matches) != 1:
            print(f"No single friend matches {user!r}.")
        else:
            chosen = matches[0]
    elif len(friends) == 1:
        chosen = friends[0]

    if not chosen:
        print("Friends of the alt:")
        for fid, name, gname in friends:
            print(f"  {name:<24} {gname:<24} {fid}")
        raise SystemExit("Run `callme setup --user <username or id>` to pick your main account.")

    cfg["user_id"] = chosen[0]
    cfg["user_name"] = chosen[1]
    save_config(cfg)
    print(f"Claude will call and message: {chosen[1]} ({chosen[0]})")
    print(f"Config: {CONFIG_FILE} (mode 600)")
