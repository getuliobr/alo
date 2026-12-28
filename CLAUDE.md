# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**alô** (command `alo`): a Claude Code skill (`SKILL.md`, linked at `~/.claude/skills/alo`; formerly "call-me"). It lets Claude reach the user on Discord: real voice calls (local TTS/STT) and DMs. It runs as a selfbot on the user's **alt** account, which calls and messages their **main** account. `README.md` covers setup and the config keys. `SKILL.md` is the usage contract that Claude follows at runtime; keep it in sync with any CLI change.

## Commands

- Environment: `uv sync --python 3.13 --extra stt --extra fast` (macOS/Apple Silicon only, MLX). Torch is overridden out on purpose in `pyproject.toml`.
- Run the CLI: `./alo <subcommand>`. The wrapper sets `PYTHONPATH=src` and uses `.venv/bin/python -m alo`.
- Tests (offline, fast, no Discord, no models):
  - all: `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests`
  - one module or test: `PYTHONPATH=src .venv/bin/python -m unittest tests.test_stt` / `tests.test_daemon.DaemonTest.<method>`
- Import smoke check: `PYTHONPATH=src .venv/bin/python -c "import alo.daemon, alo.__main__"`
- End-to-end on a real call (rings the user's phone): `./alo test-call --lang pt`

## Architecture

**CLI ↔ daemon.**
- `__main__.py` parses subcommands and `client.py` sends one JSON line per request over the Unix socket `~/.cache/alo/daemon.sock`, starting the daemon on demand.
- `daemon.py` dispatches requests with `getattr(self, f"cmd_{cmd}")`. Each handler returns `(text, exit_code, commit)`. `commit` is called only after the CLI has received the reply, which is how messages get marked read without being lost when a CLI process dies.
- Exit codes: 0 ok, 1 error, 2 no answer, 3 hung up, 4 silence (`__main__.py` docstring).
- `alo events` is a long-lived stream used under Claude Code's Monitor tool.

**The daemon** (`daemon.py`, the bulk of the logic) is one asyncio process:
- **Discord:** it holds the discord.py-self gateway connection, at most one `Call`, and an inbox of DMs.
- **Single instance:** `run()` takes an flock on `daemon.lock`.
- **Shutdown:** it exits after `IDLE_EXIT` of inactivity.
- **Persistent state:** `~/.cache/alo/state.json` holds `last_seen` (startup catch-up cutoff), `delivered` (recent ids, for dedupe), `contacted` (friends whose DMs and calls are surfaced as `CALLEE`), `muted` (friends whose DMs, reactions and calls are dropped before the inbox) `friend_requests_seen` and `groups` (followed group chats: channel id → last delivered message id).
- **Inbox entries:** each is `{"id", "text", "at", "who"}`. `who` is `USER` for the configured main account, `CALLEE <name>` for contacted friends, `FRIEND_REQUEST <name>`, or `GROUP "<group>" [id] USER` / `GROUP "<group>" [id] MEMBER <name>` for a followed group chat (`alo groups --follow`).
  - `ask`/`wait` end only on `USER` entries.
  - Only `USER` lines are instructions. That rule is part of the skill's safety model; keep it when adding entry types.
- **Quiet groups** (`alo events --quiet-groups`): `_ingest_group` marks a group message that's clearly for someone else with `for_other`; only a quiet stream acts on it.
  - The stream leaves those entries unread in the inbox and sends them as `CONTEXT` lines before the channel's next event (`_with_context`). They must never make `ready()` true, or the loop spins.
  - A channel's cutoff in `groups` stays before its oldest held message (`_hold_cutoff_back`), so catch-up brings them back after a restart.
  - Past `HELD_MAX` per channel, the oldest are dropped, the cutoff moves past them, and `left_out` in `state.json` keeps the count until Claude is told. Catch-up reads a limited number of messages, so a cutoff that never moved would hide the newest.
  - A stream stamps what it's writing with `claimed`, so two open streams never both deliver it.
- **Images:** friends' attachments are never downloaded, except images (type- and magic-checked, private dir, auto-purged after 15 min) and Tenor/Giphy previews.

**Call audio pipeline:**
1. `voice.py` handles ringing, playback (`StreamPCM`, `play_stream` with barge-in cut-off), and `Listener`. `Listener` decodes incoming Opus/DAVE packets and cuts them into utterances with Silero VAD (`turn.py`).
   In a group call, `GroupListener` keeps one `Listener` per Discord user, and `Heard.uid` says who spoke.
   A joined server's voice channel is a group call too (`Call.group` set, `Call.dm` is the channel). It has no `.call`, `.recipients` or `connect(ring=…)`: read who is in it through `_in_voice`, which covers both kinds. `_find_call` resolves what `call`/`who --group` take; `_groups()` leaves voice channels out so they can't make a text channel's name ambiguous.
2. The daemon's 100 ms `_tick` takes a `pause_snapshot()` at each short pause. `_check_turn` then:
   - starts speculative STT on it,
   - asks Smart Turn (`turn.py`) whether the speaker finished (`TURN_COMPLETE`, then a `TURN_MIN_SILENCE` wait),
   - and otherwise falls back to the `TURN_FALLBACK` silence timer.
3. `_transcribe` reuses the speculative result and drops low-confidence results or ones in an unexpected language (`MIN_CONFIDENCE`, `langs`). `_collect_reply` returns the text to the waiting `call`/`say`/`listen`. A filler ("Hmm.") plays if Claude hasn't started answering within `FILLER_AFTER`.
4. `tts.py` (`Speaker`/`Reverb`) splits replies into sentences and synthesizes each to 48 kHz stereo s16le. The first sentence plays while the rest render.
5. Per-turn latency goes to `~/.cache/alo/timings.jsonl` (`reply_to_claude`, `claude_turn`). Read that file when tuning call speed.

**`alo talk`** (`brain.py`, `cmd_talk`/`_talk_loop` in `daemon.py`): a `claude -p` stream-json process per call, with no tools, settings or MCP, holds the conversation. `Answer` cuts its stream into pieces (the first at the first comma) for `_speak_pieces`, and keeps the `[[HANDOFF: …]]` / `[[BYE]]` marks out of the speech. A handoff goes to `self.handoffs`, which `alo events` streams while the talk goes on; it's kept out of the inbox so it can't end an `ask`/`wait`. Whoever delivers one claims it (`HANDOFF_CLAIM`), so the stream and the `talk` output never both carry it, and it returns to the queue if the CLI dies. With no events stream open, a handoff ends the CLI command instead. `cmd_tell` queues a result in `self.tells`; `_collect_reply(wake=…)` ends at a quiet moment so `_talk_loop` can have it told. `call.brain` outlives the command, so the next `talk` resumes it. `call.talk_log` keeps the transcript until the CLI has received it. With `--to`, `FRIEND_SYSTEM` replaces the prompt and leaves `talk.md` out. If the process gets stuck (warm-up included), `Brain.ask` replaces it, recaps the conversation from `Brain.history` and resends the turn once, unless part of the answer was already spoken. It must stay tool-less: requests go to the main session, which applies the safety rules. Its timings are the `talk_turn` rows.

**MLX threading:** Reverb (TTS), Parakeet/Whisper (STT) and the voice codec all run on the single thread in `mlx_worker.POOL`, because MLX isn't safe from several threads. New MLX work must go through `mlx_worker.run(...)`. GPU contention from other processes makes call transcription very slow.

**Speech engines:**
- **STT** (`stt.py`): Parakeet is the default and Whisper the fallback (`ALO_STT`; env vars are read as `ALO_*`, falling back to the old `CALLME_*`, via `common.env`). Parakeet doesn't report a language, so `guess_lang()` infers it from the words. It must never label short Portuguese as Spanish, since that drops the utterance. Parakeet needs float32 audio for the mel spectrogram.
- **TTS voices** are Reverb presets: JSON files with codec tokens (8 codebooks × frames at 25 fps) plus a transcript of the reference clip.
  - `Reverb._voice_file` resolves a name in this order: the repo `voices/`, then `~/.cache/alo/voices/`, then the Hugging Face cache.
  - `voices/README.md` records where each custom preset came from. They are all synthetic: no real person's voice.
  - `config.json` → `reverb_voices` picks the voice per language. `pronounce` holds respellings for TTS only.

## Working on it

- **Restarting the daemon:** code changes take effect only after `./alo stop`; the next CLI command starts the new code. Check `./alo status` first: stopping ends a live call and any `alo events` stream, so re-arm the Monitor afterwards.
- **What tests and scripts must not touch:** `~/.config/alo/config.json` holds the alt account's Discord token (mode 600). Tests and scratch scripts must not read it, print it, or send real Discord commands.
- **Public copy of the skill:** a generic copy of `SKILL.md` lives in the user's public `my-claude` repo (getuliobr/claude, `skills/alo/SKILL.md`). When the CLI or behaviour changes, update it too, committing straight to that repo's `main` (the user said so), without personal names, IDs or project names.
- **Hourly diary (the session that answers the user on Discord):** at the start of a session, check `CronList` and, if it's missing, create an hourly `CronCreate` job that updates the diary with what happened since its last entry, and writes nothing if nothing worth noting did. It lives only in the session, so it has to be recreated each time. Use `date` for the times. The paths, what goes in, and what must stay out are in the `reference-diario` memory.
