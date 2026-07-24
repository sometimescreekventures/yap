# yap 🎙️

**Talk to your Linux machine. It types.**

Hold a key. Say what you're thinking. Release. Your words appear at your cursor — in your editor, your terminal, your browser, your AI chat — transcribed in a couple hundred milliseconds by a state-of-the-art speech model running **entirely on your own machine**.

No cloud. No account. No subscription. No audio ever leaving your computer.

```bash
curl -fsSL https://raw.githubusercontent.com/sometimescreekventures/yap/main/bootstrap.sh | bash
```

## Why this exists

You speak at 150 words a minute and type at maybe 60. That gap used to not matter much — until talking to AI became half of how we work. Prompts, notes, replies, thinking out loud: it's all long-form text where your typing speed is the bottleneck, and where a slightly rambling sentence costs nothing because the model on the other end understands you anyway.

macOS and Windows have dictation built in. **Desktop Linux has essentially nothing.** yap fills that hole — and because it's built keystroke-first rather than app-integration-first, it works in the places other dictation tools give up: terminals, Electron apps, remote sessions, anything with a text cursor.

And it's genuinely fast. The model stays loaded and warmed in a daemon, so there's no spin-up: release the key and a 3-second utterance is text in ~200 ms on an ordinary desktop CPU. No GPU required. The whole install is ~200 MB of Python and a ~630 MB model.

## What you get

🎤 **Push-to-talk dictation** — hold Right Ctrl (configurable, per-action hotkeys), speak, release. Soft chirps confirm the mic opened and closed. Smart touches you'll stop noticing because they just work: back-to-back dictations get joined with a space, filler artifacts like a hallucinated trailing "Thank you." are scrubbed, and silence is detected *before* the model can invent words for it.

📼 **A meeting recorder** — `yap meeting` (or a hotkey, or the tray) records long-form audio to a WAV while a timestamped transcript grows in real time, 30 seconds at a time. Stop, and the transcript opens — ready to paste into an LLM for a summary. Crash-safe by construction: pull the plug mid-meeting and you still have a playable WAV and every chunk transcribed so far. Point the mic at a PipeWire monitor source and it captures the *other side* of your calls too.

🖱️ **A tray icon** that tells the truth — idle mic, red while recording, a dot during meetings, slashed if the daemon's down. Mic picker, hotkey pickers, updates, all in the menu.

🚀 **Real releases** — installs pin to the stable channel (**bark** 🐶); the adventurous ride the beta channel (**growl** 🐾). `yap update` moves you forward — or deliberately *backward*, so a bad beta is never a trap. Unattended updates exist but are **off** until you opt in.

## Can I trust this?

Fair question for a tool that listens to your mic and synthesizes keystrokes. The answers, verifiable in the source:

- **Audio never leaves your machine.** Transcription is local ONNX inference. The only network calls are the model download from Hugging Face (once) and `git fetch` when *you* check for updates.
- **The mic is only open while you hold the key** (or during a meeting you explicitly started, with a visible tray indicator). No wake words, no always-on listening.
- **The installer is ~100 commented lines** you can read before piping to bash, and it pins you to a tagged, immutable release — not whatever the main branch woke up as.
- **Nothing updates itself behind your back.** `yap update` runs when you run it; the daily timer ships disabled.
- **It's ~1,700 lines of readable Python** (one daemon file, one tray file), MIT-licensed. The keystroke path is `xdotool type` — the same tool sysadmins have trusted for decades.

## Using it

| | |
|---|---|
| `yap status` | daemon, mic, hotkeys, meeting, pending update — one screen |
| `yap mic [NAME]` | pick a microphone (substring match) |
| `yap hotkey [ACTION] [KEY\|none]` | bind `dictate` (hold) and `meeting` (tap) keys |
| `yap meeting` | start/stop a recording; `yap meeting status` for elapsed time |
| `yap update` / `yap channel` | ride the release train; hop between bark and growl |
| `yap logs` | watch the daemon think |

Config lives at `~/.config/yap/config.json` — mic, hotkeys, VAD sensitivity (`silence_rms`), sound cues, engine — and most of it applies live via `systemctl --user reload yap`.

## Requirements & honest scope

- **Daily-driven on Ubuntu GNOME under X11** — that's the well-worn path. Wayland works via `ydotool` but has seen far fewer miles. Other distros: the installer only assumes `apt` for system packages; everything else is standard systemd-user + Python.
- English-only for now (that's the Parakeet model's scope, not a design choice).
- `/usr/bin/python3` ≥ 3.10, ~1 GB disk, any microphone. No GPU needed — CPU inference is 17× realtime.
- First run: one logout/login if the installer had to add you to the `input` group (kernel-level requirement for reading keyboards), and a one-time ~630 MB model download.

## If something's off

- **Nothing types + logs say "no keyboards"** → the `input` group hasn't taken effect; log out and back in.
- **Hotkey misbehaves in some app** → avoid Alt-family keys (a lone Alt tap opens Electron menu bars); `F13`–`F24` are gold if your keyboard has them.
- **Quiet speech dropped / silence hallucinating** → nudge `silence_rms` down / up, reload.
- **No tray icon** → `sudo apt install gir1.2-ayatanaappindicator3-0.1`, restart `yap-tray`; non-Ubuntu GNOME also needs the AppIndicator extension enabled.

## Uninstall

```bash
systemctl --user disable --now yap yap-tray yap-update.timer
rm -rf ~/.local/share/yap ~/.local/bin/yap ~/.config/yap \
       ~/.config/systemd/user/yap*.service ~/.config/systemd/user/yap-update.timer
systemctl --user daemon-reload
```

Your recordings (`~/Documents/yap-meetings/`) and the clone stay — they're yours.

## Credits & license

Built on NVIDIA's [Parakeet-TDT-0.6B-v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) via [onnx-asr](https://github.com/istupakov/onnx-asr). Sibling of [blurt](https://github.com/sometimescreekventures/blurt), the macOS original — the two share design DNA and trade bug fixes.

MIT — see [LICENSE](LICENSE). Use it, fork it, put it on every Linux box you own.
