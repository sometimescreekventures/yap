# yap

Linux push-to-talk dictation daemon. Hold a key, speak, release — your speech is transcribed by [Parakeet-TDT-0.6B-v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) and typed into whatever window is focused.

Single-file implementation (`yap.py`) with no heavy framework. X11 and Wayland.

## Why

I already run [whisper-input](../whisper) on `Super+Space` for general-purpose dictation. yap is a second, independent daemon on a different hotkey using a different model (Parakeet instead of Whisper) so I can A/B them, and so if one crashes the other still works. They share nothing but the machine.

## Highlights

- **Fast.** Parakeet on CPU is ~130 ms for a 3 s clip on a 14900KF; on CUDA ~32 ms. The model is kept loaded, warmed, and ready between presses.
- **Single-key press-and-hold.** Default is Right Ctrl. No combos, no double-taps.
- **Hot-plug aware.** Switch a Bluetooth keyboard between machines and yap re-registers it without a restart. Crashed devices are dropped, never propagated.
- **Types into the focused window.** Uses `xdotool type` / `ydotool type`. Works in Electron apps (Signal, Slack, Discord, VS Code), terminals (including Claude Code), GTK/Qt text fields, and browsers — no clipboard clobbering.
- **Cold CLI.** `yap devices`, `yap mic`, `yap hotkey` all return in ~400 ms without loading the 6 s model.

## Requirements

- Linux with X11 or Wayland
- `/usr/bin/python3 >= 3.10` (anaconda3 python does **not** work — its `libstdc++` lacks `GLIBCXX_3.4.32` and portaudio can't load)
- User in the `input` group (required by evdev to read `/dev/input/event*`)
- `xdotool` (X11) or `ydotool` (Wayland)
- NVIDIA GPU with CUDA if you want the `"cuda"` device path; otherwise CPU is fine
- ~2 GB disk for the Parakeet weights

## Install

```
./install.sh
```

The installer is idempotent. It:

1. Creates a dedicated venv at `~/.local/share/yap/` (outside the repo)
2. Installs `nemo_toolkit[asr]`, `sounddevice`, `evdev`, `numpy` into it
3. Writes a default config to `~/.config/yap/config.json`
4. Drops a wrapper at `~/.local/bin/yap`
5. Installs a systemd user unit at `~/.config/systemd/user/yap.service`

If you're not in the `input` group yet:

```
sudo usermod -aG input $USER && newgrp input      # or log out and back in
```

Then enable and start the service:

```
systemctl --user enable --now yap
```

First start loads the model (~6 s); subsequent hotkey presses are snappy.

## CLI

All subcommands dispatch before the heavy NeMo import, so lookups and config tweaks are instant.

| Command | What it does |
|---|---|
| `yap` | Run the daemon (this is what systemd calls) |
| `yap devices` | List input-capable audio devices, mark the system default |
| `yap mic [SUBSTR]` | Show current mic; with arg, validate and set |
| `yap hotkey [KEY]` | Show current; with arg, validate and set (`KEY_F13` or bare `F13`) |
| `yap logs [args...]` | `journalctl --user -u yap ...` |
| `yap restart` | `systemctl --user restart yap` |
| `yap help` | Usage |

Live config reload (doesn't reload the model):

```
systemctl --user reload yap        # reread config.json, re-open mic, re-enumerate keyboards
```

Changing `model` or `device` requires a full restart.

## Config

`~/.config/yap/config.json`. Unknown keys are dropped silently; parse errors fall back to defaults with a stderr warning.

```json
{
  "microphone": null,
  "hotkey": "KEY_RIGHTCTRL",
  "paste": "type",
  "model": "nvidia/parakeet-tdt-0.6b-v2",
  "device": "cpu"
}
```

- `microphone` — substring matched against `sd.query_devices` names. `null` picks the system default.
- `hotkey` — evdev `KEY_*` name. Single key, press-and-hold.
- `paste` — `"type"` (only supported value). Typed keystrokes via `xdotool`/`ydotool`.
- `model` — HuggingFace model id.
- `device` — `"cpu"` or `"cuda"`. CPU keeps VRAM free for other workloads; CUDA is ~4× faster but takes ~5 GB including activations.

## Choosing a hotkey

**Do not use `KEY_RIGHTALT` or `KEY_LEFTALT`.** A lone Alt tap (press and release without another key) activates the menu bar in every Electron app (Signal, Slack, VS Code, Discord…). By the time yap starts typing, focus is on the menu bar and each letter becomes a menu accelerator instead of text.

Good single-key options:

- `KEY_RIGHTCTRL` — the default. On every keyboard, no menu side effects.
- `KEY_F13`–`KEY_F24` — if you have a keyboard with dedicated macro keys or a remap.
- `KEY_SCROLLLOCK`, `KEY_PAUSE`, `KEY_INSERT`, `KEY_MENU` — mostly unused on modern desktops.
- `KEY_CAPSLOCK` — works, but the LED will toggle on each press.

Change it with:

```
yap hotkey KEY_F13 && systemctl --user reload yap
```

## Architecture notes

- **evdev, not pynput.** Works identically on X11 and Wayland with no DE coupling. Cost: we need to handle hot-plug ourselves (pynput's X11 backend gets it for free).
- **Single file.** `yap.py` is intentionally flat — CLI dispatch, config, audio capture, ASR, typing, evdev loop, systemd helpers. No package layout, no tests.
- **Warmup.** A 0.5 s silent clip is transcribed at startup so the CUDA/CPU kernels are JITed before the first real utterance. This is the single biggest latency win on Parakeet-TDT — don't remove it.
- **Min-utterance guard.** Anything shorter than 200 ms of audio is treated as an accidental bounce and dropped before it hits the model.
- **Audio sample rate.** The mic is opened at its native rate (the Yeti X refuses to be forced to 16 kHz), then resampled to 16 kHz in numpy (`np.interp`, ~1 ms for a 3 s clip). Cheap enough that a torch resample isn't worth the dep.
- **ALSA/JACK silencer.** A ctypes hook installs a null log handler on `libasound` before `sounddevice` is imported, killing the usual multi-screen of ALSA chatter.
- **Threading.** The evdev loop owns the hotkey state; `Recorder.start()/.stop()` lock around the sounddevice stream; each transcribe+type cycle runs on its own daemon thread so consecutive hold/release pairs aren't serialized.
- **SIGHUP reload.** The model is loaded once; `run_daemon()` wraps a `while not stop_event` loop around `hotkey_loop()`. SIGHUP sets a reload flag, the loop exits, config is re-read, mic is re-opened, keyboards are re-enumerated, and it re-enters — the model stays resident.

## Known gaps

These are intentional — not oversights. Don't fix unprompted.

- No single-instance lock. Two daemons can fight over the mic.
- No VAD or trailer-hallucination scrub.
- No continuation-space heuristic (auto-prepend a space when the prior paste was <15 s ago and the new transcript starts with a letter).
- No `grab()` on the keyboard device. Right-Ctrl still passes through to the focused window; harmless in practice, but the reason Alt-family keys were rejected as defaults.
- No `yap status` subcommand — `systemctl --user status yap` does the job.

## Companion

`~/tools/whisper/dictate.py` runs on `Super+Space` using faster-whisper. Yap is a sibling, not a replacement. If you're editing one, don't touch the other.
