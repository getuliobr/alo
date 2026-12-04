# Custom Reverb voices

These are original voice presets, made only from synthetic voices. No real person's recording was used. Each file is the Reverb preset format: codec tokens of a ~6 s reference clip plus its transcript.

| Preset | How it was made | Median pitch |
|---|---|---|
| `custom_pt_1` (default) | Reverb's `en_male_narrator_1` reading a Portuguese line, lowered ×0.90 | ~138 Hz |
| `custom_pt_2` | Kokoro-82M blend, `pm_alex` 0.6 + `pm_santa` 0.4, lowered ×0.92 | ~163 Hz |
| `mineiro_b` | An ElevenLabs Voice Design voice (synthetic, made from a text description: a man from Belo Horizonte with a mineiro accent), 11.6 s clip | — |
| `custom_pt_3_fem` | Kokoro-82M blend, `pf_dora` 0.8 + `pm_alex` 0.2 | ~190–205 Hz |

Use one with `callme voice custom_pt_1 [--lang pt|en] [--save]`, or with `"reverb_voices"` in the config.
Setting the same preset for `pt` and `en` gives one voice that speaks both languages.
