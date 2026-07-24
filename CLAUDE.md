# CLAUDE.md

Guidance for Claude Code when working on this repo.

## What this is

Linux push-to-talk dictation daemon. Hold the configured hotkey, speak, release — Parakeet-TDT-0.6B-v2 transcribes and the result is typed into the focused window via `xdotool type` (X11) or `ydotool type` (Wayland). Coexists with `~/tools/whisper/dictate.py` (Super+Space, faster-whisper). Yap runs on a different hotkey; **do not modify anything under `~/tools/whisper/`**.

Implementation is `yap.py` (daemon + CLI) plus `yap_tray.py` (tray icon — deliberately a second file: it runs on **system** python, see the Tray section) and pure-logic tests in `tests/` (no CI). Run them with `python3 -m pytest tests/` — anaconda's python has pytest, and `tests/conftest.py` stubs `sounddevice`/`evdev` in `sys.modules` before `import yap`, so no audio stack, hardware, or nemo import is touched (the suite runs in ~0.2 s; `pytest` is deliberately **not** in the yap venv). Steps 1–3 of the build order are done (skeleton + CLI + SIGHUP reload + installer + systemd unit). Hot-plug of keyboards is handled in-loop. Frame-RMS VAD landed 2026-05-14; transcript edge cleanup (hallucination scrub), continuation spacing, and the meeting recorder engine landed 2026-07-23. **Still deferred — do not implement unprompted**: single-instance lock, `grab()` to suppress hotkey passthrough.

## Running

- Dedicated venv lives at `~/.local/share/yap/` — **not** inside the repo. The system `python3` is anaconda3 with a libstdc++ mismatch that breaks `sounddevice` (`libportaudio.so.2` → `GLIBCXX_3.4.32 not found`), so system python is unusable for this tool. Use `/usr/bin/python3` (3.12 on Ubuntu) as the venv's base.
- New machines: `curl -fsSL https://raw.githubusercontent.com/sometimescreekventures/yap/main/bootstrap.sh | bash` — installs missing apt packages, handles the `input` group (deferring service start to the next login when membership was just added — systemd services don't see `newgrp`), clones to `~/tools/yap`, pins fresh clones to the `bark` tag (staying on the `main` branch — exactly the state `yap update` maintains), runs `install.sh`, enables units. Idempotent; leaves an existing checkout untouched unless it's clean and on `main`.
- Install/sync via `./install.sh` from the repo root. Idempotent: re-running it is a no-op when the venv + nemo are already present. Writes the CLI wrapper to `~/.local/bin/yap` and the user unit to `~/.config/systemd/user/yap.service`.
- Requires the user to be in the `input` group (evdev reads `/dev/input/event*`). `install.sh` warns if you're not. Fix: `sudo usermod -aG input $USER && newgrp input` (or log out/in).
- Under systemd: `systemctl --user enable --now yap`. Logs: `yap logs`. Reload config without reloading the 6-second model: `systemctl --user reload yap` (maps to SIGHUP).

## CLI

All subcommands are dispatched before the heavy NeMo import, so `yap devices`, `yap mic`, `yap hotkey`, etc. return in ~400 ms cold. The `main()` entry point in `yap.py` routes via `_COMMANDS`; add new ones there.

- `yap` — run the daemon (what systemd invokes).
- `yap devices` — list input-capable audio devices with the system default flagged.
- `yap mic [SUBSTRING]` — show current, or set and verify the substring matches a device.
- `yap hotkey [ACTION] [KEY_NAME|none]` — per-action hotkeys (`dictate`, `meeting`). No args = show all. `yap hotkey KEY_F13` (no action) sets `dictate` for pre-map compatibility. Bare names like `F13` auto-prepend `KEY_`; collisions across actions are refused; `dictate` can't be unbound.
- `yap meeting [toggle]` — start/stop a meeting recording on the running daemon (reads the status file, checks pid liveness, sends SIGUSR1, waits for the state flip to confirm and print paths).
- `yap meeting status` — whether a meeting is recording; if so, elapsed `hh:mm:ss` + file paths. Clear one-line error (exit 1) when no daemon is running.
- `yap status` — one-screen daemon overview from the status file: pid/version/channel, mic, hotkey bindings, dictating flag, meeting state, pending update. Same no-daemon error/exit 1.
- `yap version` — running version tag (else short SHA) + update channel.
- `yap update [--check|--auto]` — apply (or just report) the channel's release. `--auto` is the quiet timer mode.
- `yap channel [bark|growl]` — show or switch the update channel.
- `yap logs [journalctl-args]` — `execvp`s into `journalctl --user -u yap`.
- `yap restart` — `execvp`s into `systemctl --user restart yap`.
- `yap help` — usage.

## Architecture notes

- **evdev, not pynput.** Chosen for X11 + Wayland parity with no DE coupling. Tradeoff: requires `input` group membership, and evdev has no built-in hot-plug (unlike XInput). `_enumerate_keyboards()` filters to devices whose `EV_KEY` capabilities include both `KEY_A` and `KEY_ENTER`, which skips mice / gamepads. The `selectors` loop watches all of them because laptops + external keyboards each present their own event device.
- **Hot-plug handling.** The hotkey loop does a `readdir` of `/dev/input` every 2 s and compares paths against the currently-watched set. New paths get the full capability check (~1 ms of ioctls per device) and are registered. Devices that vanish mid-read raise `OSError: ENODEV`, which is caught and the device is dropped from the selector cleanly. Steady-state cost of the scan when nothing changes is ~66 μs (a readdir + a set diff — no ioctls). A tri-mode Bluetooth keyboard switching between machines triggers drop/pickup with ≤2 s latency and no manual reload.
- **Single keys, per-action dispatch.** `ev.value == 1` is key-down, `0` is key-up, `2` is autorepeat (ignored). No combos. The hotkey loop looks events up in a keycode→action map: `dictate` is press-and-hold; `meeting` is a tap action firing on key-up (so holds can't autorepeat-toggle) that reuses the SIGUSR1 toggle path. `dictate_lock` (tap-to-start/tap-to-stop hands-free dictation) is designed in `docs/specs/2026-07-23-linux-product-design.md` but **deferred — do not implement unprompted**.
- **Audio sample rate.** `find_mic()` opens the stream at the mic's *native* sample rate, not 16 kHz. The Yeti X rejects forced 16 kHz and crashes the stream. Resampling to 16 kHz happens in `resample_to_16k()` via `np.interp` after the stream closes. Cheap enough (~1 ms for a 3 s clip) that torch-resample isn't worth the dep.
- **Model API.** `nemo_asr.ASRModel.transcribe([ndarray], batch_size=1, verbose=False)` is used in NeMo ≥1.18. In some versions it returns `(hyps, all_hyp)`; the wrapper normalises that. Each hypothesis has `.text`; older versions returned plain strings — both are handled.
- **Warmup.** 0.5 s of silence is transcribed at startup so the CUDA kernels are JIT'd before the first real utterance. This is ~the single biggest latency win vs. cold inference on Parakeet-TDT. Don't remove it.
- **ALSA silencer via ctypes.** Same pattern as `~/tools/whisper/dictate.py`. Must run before `import sounddevice`, otherwise the JACK/ALSA log spam returns.
- **Typed keystrokes, not clipboard paste.** `paste_text()` calls `xdotool type` on X11 or `ydotool type` on Wayland, matching the companion whisper-input's proven path. We tried clipboard+Ctrl+V first; it broke in two real apps simultaneously — Claude Code (CLI in a terminal) binds Ctrl+V to paste-image and reports "no image found" on text clipboards, and Signal Desktop (Electron) silently ignored synthetic Ctrl+V from xdotool. Typing avoids both. Parakeet transcripts are short enough that 8 ms/char is unnoticeable. `xclip` / `wl-copy` are no longer required.
- **Threading model.** `Recorder.start()` / `.stop()` own a lock around `_active` / `_stream` / `_frames`. `_transcribe_and_paste` runs on its own daemon thread so the hotkey loop stays responsive (and so consecutive hold-release cycles aren't serialised on inference).
- **Min utterance guard + peak-windowed RMS VAD.** Anything under 200 ms of audio is dropped as an accidental bounce. Anything longer is run through `buffer_peak_rms()`, which splits the buffer into 100 ms windows and takes the **loudest** window's RMS — not the mean over the whole buffer. Compared against `silence_rms` (default 0.01 on float32 audio in [-1, 1]); below threshold = skip transcription entirely. The peak-windowed approach matters because the natural use pattern is *press hotkey → pause to think → speak*, which leaves the buffer mostly silent with a short utterance; mean-RMS averages that into apparent silence and rejects real speech (the original 2026-05-14 implementation did this and forced Sean to yell into the mic by 2026-05-18). Peak-windowed: pure ambient stays ~0.002 across every window, but one word in 3 s of dead air hits 0.05+ in the window that contains it — wide gap. Tune `silence_rms` in `config.json` — lower it if quiet speech is getting cut off, raise it if silence still hallucinates.
- **Transcript edge cleanup (hallucination scrub).** Ported from blurt. `cleanup()` strips backchannel runs (`um`, `uh`, `mm-hmm`, `uh-huh`, `aha`…) from the leading edge, and backchannels **plus** the thanks family (`Thank you for watching`, `Thanks so much`, …) from the trailing edge — Parakeet training-data artifacts from narration corpora. Mid-utterance content is never touched (`"I want to thank you for the gift"` passes through unchanged); whitespace is collapsed. Runs in `_transcribe_and_paste()` between transcription and paste. If cleanup changed the text, the original is logged alongside; if it emptied it, the paste is skipped and logged as `(all hallucination)`.
- **Sound cues.** `SoundCues` plays a quiet chirp on record start (hotkey press) and stop (release) so mic state is audible without watching logs. Player resolution at construction via `shutil.which`: `paplay` preferred, `canberra-gtk-play -f` as fallback, neither → cues no-op with one stderr warning (a missing sound tool must never break dictation; missing sound *files* degrade the same way). Playback is fire-and-forget `subprocess.Popen` with output to DEVNULL — it must never block the hotkey loop or delay `recorder.start()` (the start cue fires *after* capture starts). `sound_volume` maps to `paplay --volume int(v*65536)`; canberra has no volume flag, so volume only applies with paplay.
- **Continuation spacing.** `needs_continuation_space()` prepends a joining `" "` when the previous successful paste was < `CONTINUATION_SEC` (15 s, `time.monotonic()`) ago **and** the new transcript starts with a letter/digit — so back-to-back dictations into the same field don't run together as `"Hello.How are you?"`, while punctuation-leading transcripts (deliberate continuations like `". Anyway"`) are left alone. The timestamp is a module-level float (`_last_paste_ts`): module level so it survives the SIGHUP reload loop, and last-writer-wins across transcription threads is fine for a 15 s heuristic — no locking.
- **SIGHUP reload model is preserved.** `run_daemon()` loads the model once, then runs `hotkey_loop()` inside a `while not stop_event` loop. SIGHUP sets `reload_event`, the hotkey loop returns, the outer loop re-reads `config.json`, re-opens the mic, re-enumerates keyboards, and re-enters. Changing `model` in config requires a full restart — noted intentionally; document this if it surprises a user.
- **CLI bypass for hot paths.** `_COMMANDS` dispatch happens before `ParakeetASR` is touched. Keep it that way: no top-level `import nemo` anywhere, or `yap devices` starts taking 3 s.

## Meeting recorder

Ported from blurt's `MeetingRecorder` (see `~/tools/blurt/docs/superpowers/specs/2026-06-04-meeting-recorder-design.md`). Long-form capture → chunked live transcript, toggled by **SIGUSR1** to the daemon — day-to-day via `yap meeting` / `yap meeting status`. Output pair `~/Documents/yap-meetings/YYYY-MM-DD-HH-MM-meeting.{wav,txt}`, `-2`/`-3` suffixes if the same minute repeats.

- **Status file.** The daemon writes `$XDG_RUNTIME_DIR/yap/status.json` (fallback `/tmp/yap-$UID/status.json`) — its one outward-facing contract, read by `yap status`, `yap meeting …`, and the tray: `{pid, version, channel, mic, devices, hotkeys, dictating, update, meeting_active, meeting_started_at, wav_path, txt_path}` (`devices` = input-capable names, published so the tray's mic picker never has to shell out — a `yap devices` subprocess costs ~2.6 s of venv-import CPU). Written at daemon start, per reload cycle, on dictation press/release, and on every meeting state change (atomic tmp+rename); removed on clean exit; the CLI treats a dead pid as no-daemon, so stale files are harmless. Daemon-side state feeding it lives in the module-level `STATUS` dict; `version` is the highest `v*` tag at HEAD (else short SHA), process-cached in `current_version()`. The runtime dir is created by the daemon — `install.sh` needs nothing.

- **Threading.** `sounddevice.InputStream` callback pushes blocks onto a `queue.Queue`; one worker thread drains it, streams int16 PCM to the WAV, and accumulates `MEETING_CHUNK_SEC` (30 s) chunks. Per chunk: `resample_to_16k` → `buffer_peak_rms` vs `silence_rms` (silent chunks skipped) → `asr.transcribe` → `cleanup()` → append `[hh:mm:ss] text` line (stamp = chunk start offset; silent chunks still advance the clock). `stop()` drains + transcribes the final partial chunk, writes a `— ended HH:MM, duration hh:mm:ss —` footer, and `xdg-open`s the transcript (fire-and-forget).
- **Crash safety.** The WAV header is hand-written (44-byte PCM16 mono, `_wav_header()`), *not* the stdlib `wave` module: `wave` only fixes up length fields on `close()`, so a crash would leave a 0-length header. We re-patch the header at every chunk flush — `kill -9` mid-meeting loses at most ~30 s of header accounting and both the WAV and the partial transcript stay readable. The txt is opened in append mode per write.
- **ASR serialization.** `ParakeetASR.transcribe()` takes a module-level `_asr_lock`, so dictation inference and meeting-chunk inference never run concurrently. The lock is per-call, not held across the meeting.
- **Mutual exclusion on the mic.** While a meeting is active the dictation hotkey is a no-op (logs `dictation disabled during meeting`); starting a meeting while the hotkey is held is refused. One `InputStream` per device.
- **SIGHUP.** The `MeetingRecorder` is created once per daemon lifetime, outside the reload loop: an active meeting **keeps running across SIGHUP** on the device it started with; only dictation state is rebuilt. SIGTERM mid-meeting finalizes the transcript before exit.
- **Recording remote participants.** The recorder captures the configured mic. On PipeWire, selecting a monitor source via `yap mic` (e.g. a sink's `.monitor`) captures system audio — the Linux analog of blurt's BlackHole setup. Mic-source (room audio) works fine for calls played through speakers.

## Config

`~/.config/yap/config.json`, merged over `DEFAULTS` at startup. Recognised keys:

- `microphone`: substring match against `sd.query_devices` names. `null` = system default.
- `hotkeys`: per-action map of evdev `KEY_*` names (single keys, no combos), all SIGHUP-reloadable. Actions: `dictate` (press-and-hold, default `KEY_RIGHTCTRL`, cannot be null) and `meeting` (tap on key-up toggles the meeting recorder, default `null` = unbound). Unknown actions are dropped with a warning; a key bound to two actions is a collision — dictate wins, the other is unbound. Legacy flat `hotkey` is still read as `hotkeys.dictate` (explicit map wins); it migrates out of the file on the next `yap hotkey` save. `merge_hotkeys()` / `hotkey_code_map()` are the pure, tested pieces.
- `paste`: `"type"` (only supported value in v1).
- `model`: HF model id; defaults to `nvidia/parakeet-tdt-0.6b-v2`.
- `device`: `"cpu"` (default — ~130 ms on a 3 s clip on 14900KF, leaves VRAM free for ComfyUI/Flux) or `"cuda"` (~32 ms but ~5 GB VRAM including activations). Changing requires daemon restart, not SIGHUP reload.
- `silence_rms`: float, default `0.01`. Frame-RMS VAD threshold; buffers below this are skipped without transcription. SIGHUP-reloadable.
- `sound_start`: path or `null` (null = no start cue). Default `/usr/share/sounds/freedesktop/stereo/audio-volume-change.oga`. SIGHUP-reloadable.
- `sound_stop`: path or `null`. Default `/usr/share/sounds/freedesktop/stereo/message.oga`. SIGHUP-reloadable.
- `sound_volume`: float 0.0–1.0, default `0.3`. Only applies when the player is `paplay` (canberra-gtk-play has no volume flag). SIGHUP-reloadable.
- `update_channel`: `"bark"` (stable, default) or `"growl"` (beta). Unknown values warn and fall back to `bark`. SIGHUP-reloadable.

Unknown keys are dropped silently during merge. JSON parse errors fall back to defaults with a warning on stderr.

## Releases

Ported from blurt's shout/mumble model (see `docs/specs/2026-07-23-linux-product-design.md`). Every release is an immutable `vX.Y.Z` annotated tag + a GitHub Release; two floating channel tags say what each channel runs: **`bark`** = stable (default), **`growl`** = beta. `./release.sh` (needs authenticated `gh`, clean `main` matching origin): bare/`--minor`/`--major` cuts a beta (tag + prerelease + move `growl`); `promote` re-points `bark` at `growl`'s commit and flips the release to latest — promotion never rebuilds; `status` shows both channels + unreleased count. `yap version` prints the running tag (else short SHA) and channel.

## Self-update

`yap update` resolves the configured channel tag to a SHA **once**, `git reset --hard`s to it, re-runs `install.sh` as the dependency-sync step (idempotent, ~2 s no-op when deps are unchanged), then `systemctl --user restart yap`. `yap update --check` reports only. Guards, all tested: dirty tree, not on `main`, missing channel tag ("cut a release first"), and meeting-in-progress (read from the status file; refuses rather than killing a recording). `sync_failed` leaves the tree on the new SHA with the error surfaced — manual recovery is rerunning `install.sh` or `git reset --hard` back. The daemon runs a background check at startup and writes the result into the status file's `update` slot (surfaced by `yap status` and the tray). Unattended mode: `yap-update.timer` (daily, `update --auto`) is installed by `install.sh` but **disabled by default** — auto-updating a keystroke-injecting daemon is an explicit opt-in (`systemctl --user enable --now yap-update.timer`).

## Tray icon

`yap_tray.py` runs on **`/usr/bin/python3`** (system python — PyGObject is a system dist-package the venv can't see, and the GTK main loop stays out of the audio daemon), under its own `yap-tray.service`. It must never `import yap`. Contracts: **read** = the status file polled at 2 Hz (icon states: idle / dictating / meeting / daemon-down, SVGs in `icons/` via `set_icon_theme_path`); **write** = shelling out to the `yap` CLI (`meeting`, `mic`, `hotkey`, `channel`, `update`) + `systemctl --user reload yap` — no bespoke IPC. Menu: meeting toggle with a live elapsed label, mic picker (device names read from the status file — never a subprocess), per-action hotkey pickers (keys bound to the other action are greyed), version line, blurt-style update item state machine, channel submenu, restart daemon, quit tray. **Menu lifecycle rule:** the menu is a pure function of `menu_fingerprint(status, devices)` and is rebuilt only when that fingerprint changes — never on open/hover/click (rebuilding an open menu's children collapses it under the pointer, and any subprocess in the GTK thread stalls the UI; both shipped in v1 and made the menu flash-and-close at 23% CPU). Labels update in place only when their text actually changed. Prerequisite (checked by `install.sh`, warned not installed): `gir1.2-ayatanaappindicator3-0.1`; without it (or gi at all) the module still imports — pure helpers are unit-tested on gi-less pythons — and `main()` exits 1 with the apt hint. GNOME renders it via the default-enabled ubuntu-appindicators extension.

## Hotkey collisions — watch out

Default is `KEY_RIGHTCTRL`: a single modifier-class key with no menu-activation behavior and no AltGr dead-key emission. The earlier default `KEY_RIGHTALT` was abandoned — a lone Alt tap (press + release with no combined key) activates the menu bar in Electron apps (Signal, Slack, VS Code, Discord), so after yap released the hotkey and started typing, menu focus was already on the menu bar and each typed character became a menu accelerator instead of text. Do not suggest Alt-family keys. Safer alternates on keyboards that have them: `KEY_F13`–`KEY_F24`, or a dedicated macro key. v1 does not `grab()` the device to suppress pass-through — that's a polish-step item.

## Known gaps (do not fix unprompted)

- No single-instance lock yet; two daemons can fight over the mic.
- No device `grab()` — the hotkeys still pass through to the focused window, which matters for keys like `KEY_RIGHTALT` (AltGr). Pick function keys to avoid it for now.

## Dependencies

Approved, no need to ask: `nemo_toolkit[asr]`, `sounddevice`, `numpy`, `evdev`. Ask before adding anything else (including `pynput` — we do not need it, `xdotool`/`ydotool` synthesise keystrokes directly). System tools: `xdotool` on X11, `ydotool` on Wayland.
