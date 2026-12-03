"""`callme test-call`: one-shot end-to-end check of ringing, speaking and hearing over a DM call.

Rings the main account from the alt, says a line, records what you say back (until you pause),
plays it back to you, hangs up. Saves the recording and a packet log under ~/.cache/call-me/.
"""

from __future__ import annotations

import asyncio
import json
import time
import traceback

from .common import BYTES_PER_SECOND, STATE_DIR, load_opus, quiet_logging, require_config
from .tts import synthesize as tts_pcm
from .voice import Listener, beep, pcm_to_wav, play_pcm, ring_and_wait, user_in_call, wait_encrypted


def say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def _flow(client, cfg: dict, ring_timeout: float, lang: str, diag: bool = False) -> int:
    from discord.ext.native_voice import VoiceClient

    if diag:
        from .diag import DiagVoiceClient as VoiceClient, enable_debug_log

        say(f"Diagnostics on; library debug log: {enable_debug_log()}")

    uid = int(cfg["user_id"])
    user = client.get_user(uid) or await client.fetch_user(uid)
    dm = user.dm_channel or await user.create_dm()
    rel = client.get_relationship(uid)
    say(f"Alt: {client.user}. Calling {user} (friend: {bool(rel and rel.type.name == 'friend')}).")

    if lang == "pt":
        greeting = "Oi, aqui é o Claude testando a ligação. Depois do bip, fala alguma coisa e para. Eu repito pra você."
        heard, bye = "Foi isso que eu ouvi.", "Teste concluído. Tchau!"
    else:
        greeting = "Hi, this is Claude testing the call. After the beep, say something, then stop. I'll play it back to you."
        heard, bye = "Here's what I heard.", "Test done. Bye!"
    greeting_pcm = tts_pcm(greeting, lang, cfg)

    vc = await dm.connect(cls=VoiceClient)
    say(f"Joined the DM call; ringing for up to {ring_timeout:.0f}s...")
    ring = await ring_and_wait(dm, uid, ring_timeout)
    say(f"Ring result: {ring.outcome} after {ring.waited:.1f}s (Discord reported ringing: {ring.saw_ringing}).")
    if ring.outcome != "answered":
        try:
            if dm.call:
                await dm.call.stop_ringing()
        except Exception:
            pass
        await vc.disconnect()
        if not ring.saw_ringing:
            say("Discord never showed your account as ringing. Check that the alt and your main are friends.")
        return 2

    listener = Listener(uid, keep_packet_log=True)
    listener.attach(vc)
    encrypted = await wait_encrypted(vc)
    say(f"End-to-end encryption ready: {encrypted}.")

    connected = lambda: user_in_call(dm, uid) and vc.is_connected()
    say("Playing greeting...")
    await play_pcm(vc, greeting_pcm + beep())
    listener.drain()
    say(f"Listening ({listener.stats()})...")
    reason, pcm, deadline = "silent", b"", time.monotonic() + 15
    while True:
        await asyncio.sleep(0.05)
        listener.poll()
        got = listener.drain()
        if got:
            pcm, reason = got[0].pcm, "spoke"
            break
        if not connected():
            reason = "left"
            break
        if time.monotonic() > deadline and not listener.is_speaking():
            break
    packets = listener.packet_log
    secs = len(pcm) / BYTES_PER_SECOND
    say(f"Recorded {secs:.1f}s of audio (end: {reason}; {listener.stats()}).")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "test-call.wav").write_bytes(pcm_to_wav(pcm))
    (STATE_DIR / "test-call-packets.json").write_text(json.dumps(packets))
    if diag:
        (STATE_DIR / "diag.json").write_text(json.dumps({"rows": VoiceClient.rows, "dave": VoiceClient.dave_states}, indent=1))
        say(f"Diagnostics: {len(VoiceClient.rows)} packets logged to {STATE_DIR / 'diag.json'}")
    say(f"Saved {STATE_DIR / 'test-call.wav'} and the packet log.")

    if reason != "left":
        if pcm:
            await play_pcm(vc, tts_pcm(heard, lang, cfg) + pcm + b"\x00" * (BYTES_PER_SECOND // 2))
        await play_pcm(vc, tts_pcm(bye, lang, cfg))
    await vc.disconnect()
    say("Hung up.")
    return 0 if pcm else 3


async def _main(ring_timeout: float, lang: str, diag: bool) -> int:
    import discord

    cfg = require_config()
    load_opus()
    client = discord.Client()
    rc = {"code": 1}

    @client.event
    async def on_ready():
        try:
            rc["code"] = await _flow(client, cfg, ring_timeout, lang, diag)
        except Exception:
            traceback.print_exc()
            rc["code"] = 1
        finally:
            await client.close()

    await client.start(cfg["token"])
    return rc["code"]


def run(ring_timeout: float, lang: str, debug: bool, diag: bool = False) -> int:
    quiet_logging(debug)
    return asyncio.run(_main(ring_timeout, lang, diag))
