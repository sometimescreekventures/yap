# yap

Linux push-to-talk dictation. Hold a key, speak, release — your speech is transcribed locally by [Parakeet-TDT-0.6B-v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) and **typed into whatever window is focused**. Nothing leaves your machine.

Also on board: a meeting recorder that live-transcribes long-form audio, a tray icon, staged beta/stable release channels, and one-command self-update.

## Install (one line)

```bash
curl -fsSL https://raw.githubusercontent.com/sometimescreekventures/yap/main/bootstrap.sh | bash
```

That's the whole thing. The script is idempotent (safe to re-run) and does, in order: installs the few system packages that are missing (`git`, `xdotool`/`ydotool`, the tray's AppIndicator typelib — the only `sudo` steps, and it tells you before each), adds you to the `input` group if needed, clones this repo to `~/tools/yap`, pins a fresh install to the latest **stable release**, builds a dedicated venv (~200 MB of Python deps), and enables the daemon + tray under systemd.

Two first-run facts worth knowing:

- **If it added you to the `input` group, you must log out and back in once.** It says so loudly and arranges for yap to auto-start on that next login. (This is a hard requirement of reading keyboards via evdev — `newgrp` is not enough for systemd services.)
- The first daemon start downloads the Parakeet model (~630 MB, int8 ONNX) from Hugging Face. `yap logs` shows progress; the tray icon flips from "down" to idle when it's ready.

Prefer to read before piping to bash? `bootstrap.sh` is ~100 commented lines at the repo root. Manual install is just its steps by hand: `git clone`, `./install.sh`, `systemctl --user enable --now yap yap-tray`.

## Using it

**Dictate:** hold **Right Ctrl**, speak, release. A soft chirp marks record start/stop. The transcript is typed at your cursor — works in Electron apps (Signal, Slack, VS Code), terminals, browsers, anything that takes keystrokes. Back-to-back dictations get a joining space automatically; filler like a trailing "Thank you." (a model artifact) is scrubbed.

**Record a meeting:** `yap meeting` (or the tray menu, or bind a hotkey). Audio streams to a WAV while a timestamped transcript grows line-by-line every 30 s; `yap meeting` again stops it and opens the transcript. Files land in `~/Documents/yap-meetings/`. Crash-safe: even a hard kill leaves a playable WAV and the partial transcript. To capture *remote* participants of a call, point `yap mic` at a PipeWire monitor source; your mic captures the room side.

**Tray icon:** idle mic / red while dictating / record dot during meetings / slashed when the daemon's down. The menu covers the common knobs: meeting toggle, mic picker, hotkey pickers, updates, channel.

**CLI cheat sheet** (all fast — no model load):

| command | does |
|---|---|
| `yap status` | daemon, mic, hotkeys, meeting, pending update — one screen |
| `yap mic [NAME]` | show or set the microphone (substring match) |
| `yap hotkey [ACTION] [KEY\|none]` | per-action hotkeys: `dictate` (hold), `meeting` (tap) |
| `yap meeting` / `yap meeting status` | toggle / inspect the meeting recorder |
| `yap devices` | list input devices |
| `yap logs` | follow the daemon journal |
| `yap version` / `yap update` / `yap channel` | see below |

Config lives at `~/.config/yap/config.json`; most keys apply live via `systemctl --user reload yap`. Notable ones: `microphone`, `hotkeys`, `silence_rms` (VAD threshold), `sound_start/stop/volume` (cues), `device` (`"cpu"` default; `"cuda"` needs `"engine": "nemo"` + the heavy NeMo stack installed — the default `"onnx"` engine is CPU-only and plenty fast).

## Updates & channels

Releases are immutable `vX.Y.Z` git tags with [GitHub Releases notes](https://github.com/sometimescreekventures/yap/releases). Two floating channel tags say what to run:

- 🐶 **bark** — stable. The default; fresh installs start here.
- 🐾 **growl** — beta. Releases soak here first.

`yap update --check` tells you what your channel offers; `yap update` takes it (few seconds of downtime, refuses mid-meeting). `yap channel growl` hops on the beta train — switching back to bark deliberately *downgrades* you to stable, so a bad beta is never a trap. Unattended daily updates are **off by default** (it's a keystroke-injecting daemon; that's your call): `systemctl --user enable --now yap-update.timer`.

Maintainer side: `./release.sh` cuts a beta, `./release.sh promote` graduates it to stable — promotion re-points bark at the exact commit growl soaked on, never a rebuild.

## Requirements

- Linux, X11 or Wayland (X11 is the well-worn path; Wayland needs `ydotool` + its uinput daemon)
- `/usr/bin/python3` ≥ 3.10 (a dedicated venv is built at `~/.local/share/yap/`)
- ~1 GB disk: Python deps + model weights
- Any mic. GPU optional — CPU transcribes a 3 s clip in ~130 ms on a modern desktop
- GNOME tray needs the AppIndicator extension (default-enabled on Ubuntu)

## Troubleshooting

- **Dictation types nothing, `yap logs` says no keyboards** → you're not (effectively) in the `input` group yet. Log out and back in.
- **Your hotkey fights an app** → avoid Alt-family keys (a lone Alt tap opens Electron menu bars). `KEY_F13`–`KEY_F24` are ideal if your keyboard has them; Right Ctrl is the safe default.
- **Quiet speech gets dropped / silence gets hallucinated** → tune `silence_rms` in config (lower = more sensitive), then reload.
- **No tray icon** → `sudo apt install gir1.2-ayatanaappindicator3-0.1`, then `systemctl --user restart yap-tray`; on non-Ubuntu GNOME also enable the AppIndicator shell extension.
- **anaconda on PATH** → doesn't matter; everything runs from the dedicated venv built off `/usr/bin/python3`.

## Uninstall

```bash
systemctl --user disable --now yap yap-tray yap-update.timer
rm -rf ~/.local/share/yap ~/.local/bin/yap ~/.config/yap \
       ~/.config/systemd/user/yap*.service ~/.config/systemd/user/yap-update.timer
systemctl --user daemon-reload
```

Your recordings in `~/Documents/yap-meetings/` and the clone in `~/tools/yap` are yours to keep or delete.
