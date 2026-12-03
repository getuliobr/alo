# call-me

A Claude Code skill that lets Claude reach you on Discord while you're away: it rings your phone
with a real voice call and talks with you, or DMs you and waits for your answer.

It runs as a **selfbot on an alt account** that calls and messages your **main account**. Official
Discord bots can't place DM calls, and an account can't ring itself, so an alt is required.
Self-bots break Discord's Terms of Service; the ban risk sits on the alt.

Everything is local:

- **Discord:** [discord.py-self](https://github.com/dolfies/discord.py-self) (from git) and
  [discord-native-voice](https://github.com/dolfies/discord-native-voice) (voice send and receive
  with DAVE end-to-end encryption).
- **Speech-to-text:** Whisper large-v3-turbo through `mlx-whisper`, using the model in the
  Hugging Face cache, offline.
- **Text-to-speech:** macOS `say` (Samantha for English, Luciana for Portuguese).

## Setup

1. Install the requirements: `brew install opus ffmpeg uv`.
2. Create the environment: `cd ~/Documents/call-me && uv sync --python 3.13 --extra stt`. It takes
   about 575 MB, mostly MLX. Torch is excluded on purpose.
3. Link the skill: `ln -s ~/Documents/call-me ~/.claude/skills/call-me`.
4. Make the alt and your main account friends on Discord. Without that, the call doesn't ring.
5. Copy the alt's token:
   - Log into the alt at discord.com.
   - Open DevTools → Network, filter `api`, and click any request.
   - Copy the `Authorization` request header.
   - Close the window without logging out, since logging out invalidates the token.
6. Run `./callme setup`. In a terminal it asks for the token at a hidden prompt. Without a TTY (for
   example `!` in Claude Code), it reads the token from the clipboard and then clears the clipboard.
   If the alt has several friends, add `--user <your main username>`.
   - The config goes to `~/.config/call-me/config.json` with mode 600.
7. Test with `./callme test-call --lang pt`. Your phone rings; answer, talk after the beep, and you
   hear yourself played back.

## Usage

See [SKILL.md](SKILL.md) for the commands and how Claude is meant to use them.

## Swapping the voice

All TTS goes through `synthesize()` in `src/callme/tts.py`, which returns 48 kHz stereo s16le PCM.
To switch to another engine (for example Reverb TTS), add a function that produces PCM in that
format and call it from `synthesize()`.

## Files

- `~/.config/call-me/config.json`: alt token, main account id, optional `lang` and `voices`.
- `~/.cache/call-me/`: daemon socket, log, read-state, DM attachments, and test-call output.
