# alô

A Claude Code skill that lets Claude reach you on Discord while you're away: it rings your phone
with a real voice call and talks with you, or DMs you and waits for your answer.

It runs as a **selfbot on an alt account** that calls and messages your **main account**. Official
Discord bots can't place DM calls, and an account can't ring itself, so an alt is required.
Self-bots break Discord's Terms of Service; the ban risk sits on the alt.

Everything is local:

- **Discord:** [discord.py-self](https://github.com/dolfies/discord.py-self) (from git) and
  [discord-native-voice](https://github.com/dolfies/discord-native-voice) (voice send and receive
  with DAVE end-to-end encryption).
- **Text-to-speech:** [Reverb TTS](https://huggingface.co/software-mansion/Reverb-TTS) on MLX
  through `mlx-audio`, about 0.2–0.5 s per sentence. Sentences play as soon as they're ready. The
  weights are CC BY-NC 4.0, non-commercial. If Reverb's model isn't downloaded, it falls back to
  macOS `say`.
- **Speech-to-text:** [Parakeet TDT 0.6B v3](https://huggingface.co/mlx-community/parakeet-tdt-0.6b-v3)
  through `parakeet-mlx`, offline, about 0.1 s per turn. It covers 25 European languages, including
  Portuguese and English. It also starts transcribing at pauses. Whisper large-v3-turbo
  (`mlx-whisper`) is the fallback when Parakeet isn't downloaded; set `ALO_STT=whisper` to force it.
- **End of turn:** [Silero VAD](https://github.com/snakers4/silero-vad) detects speech, and
  [Smart Turn v3](https://github.com/pipecat-ai/smart-turn) decides at each 0.2 s pause whether
  you finished. Both are small ONNX models. When Smart Turn isn't sure, a 1.2 s silence ends the
  turn.
- **Filler:** a short "hmm" plays if Claude hasn't started answering 1 s after your turn ends.

## Setup

1. Install the requirements: `brew install opus ffmpeg uv`. Add `yt-dlp` if you want `alo play` to take
   YouTube and other page links.
2. Create the environment: `cd ~/Documents/alo && uv sync --python 3.13 --extra stt --extra fast`.
   It takes about 860 MB. Torch is excluded on purpose.
3. Download the models (about 3.3 GB), once:
   ```sh
   .venv/bin/python -c "from huggingface_hub import snapshot_download as s, hf_hub_download as h; \
   s('mlx-community/parakeet-tdt-0.6b-v3'); s('nativ-community/Reverb-TTS-bf16'); \
   [h('software-mansion/Reverb-TTS', f'voices/{v}.json') for v in ('pt_male_standard','en_male_narrator_1')]; \
   h('pipecat-ai/smart-turn-v3', 'smart-turn-v3.2-cpu.onnx')"
   ```
4. Link the skill: `ln -s ~/Documents/alo ~/.claude/skills/alo`.
5. Make the alt and your main account friends on Discord. Without that, the call doesn't ring.
6. Copy the alt's token:
   - Log into the alt at discord.com.
   - Open DevTools → Network, filter `api`, and click any request.
   - Copy the `Authorization` request header.
   - Close the window without logging out, since logging out invalidates the token.
7. Run `./alo setup`. In a terminal it asks for the token at a hidden prompt. Without a TTY (for
   example `!` in Claude Code), it reads the token from the clipboard and then clears the clipboard.
   If the alt has several friends, add `--user <your main username>`.
   - The config goes to `~/.config/alo/config.json` with mode 600.
8. Test with `./alo test-call --lang pt`. Your phone rings; answer, talk after the beep, and you
   hear yourself played back.

## Usage

See [SKILL.md](SKILL.md) for the commands and how Claude is meant to use them.

## Config

`~/.config/alo/config.json` holds the following. `setup` writes the first three; you can add the rest:

| Key | Meaning |
|---|---|
| `token`, `user_id`, `alt_id` | Alt account login and the account to reach. |
| `lang` | Default voice language, `pt` or `en`. |
| `tts` | `reverb` (default when downloaded) or `say`. |
| `reverb_voices` | For example `{"pt": "pt_female_standard"}`. Any preset from `software-mansion/Reverb-TTS/voices/`. |
| `pronounce` | Respellings for the voice, for example `{"Joao": "João"}`. |
| `langs` | Languages accepted from speech recognition (default `["pt", "en"]`). Speech recognized as another language, or with low confidence, is treated as background noise. |
| `filler` | `false` turns off the "hmm" at the end of your turn. |
| `quiet_bots` | Discord user ids of bots, for example `["123456789012345678"]`. `alo events --quiet-groups` holds what they write in a followed group unless they mention or reply to the alt. Read when the daemon starts: run `alo stop` after changing it. |
| `talk_model` | Claude model for `alo talk` (default `sonnet`). Its personality goes in an optional `talk.md` next to the config. |

## Swapping the voice

All TTS goes through `Speaker.sentence()` in `src/alo/tts.py`, which returns 48 kHz stereo
s16le PCM for one sentence. Add an engine there.

## Files

- `~/.config/alo/config.json`: alt token, main account id, optional `lang` and `voices`.
- `~/.cache/alo/`: daemon socket, log, read-state, DM attachments, and test-call output.
