# yap as a product: channels, auto-update, tray icon, multi-action hotkeys — Design exploration

**Date:** 2026-07-23
**Status:** Approved 2026-07-23 — decisions: channels `bark`/`growl`; auto-update =
startup check + tray notify with opt-in unattended timer; tray via AppIndicator
(one apt package); `dictate_lock` deferred from v1
**Porting source:** blurt's release-channels, self-update, and type-mode-hotkey specs
(`~/tools/blurt/docs/superpowers/specs/`), adapted to Linux/systemd/evdev.

## Motivation

blurt (macOS) grew from a script into a product: staged releases (beta → stable),
one-click self-update, a menu-bar presence, and a hotkey per action. yap has the
engine parity now (dictation, VAD, cleanup, meeting recorder) but none of the
product layer. This spec maps each blurt feature to its Linux-native equivalent,
what it costs, and where the design genuinely differs.

Environment facts verified on this machine (2026-07-23):

- Ubuntu GNOME 46 on **X11**; the `ubuntu-appindicators@ubuntu.com` shell
  extension is **enabled** and `org.kde.StatusNotifierWatcher` reports a live
  host on the session bus → StatusNotifierItem/AppIndicator tray icons render.
- `/usr/bin/python3` has **PyGObject + Gtk3** working today.
- `libayatana-appindicator3-1` (the C library) is installed, but the
  introspection typelib **`gir1.2-ayatanaappindicator3-0.1` is not** —
  available in apt (0.5.93), one `sudo apt install` away.
- The yap systemd unit already has `Restart=on-failure` → blurt's
  "exit non-zero and let the supervisor relaunch us" update trick works
  verbatim under systemd.
- `gh` is authenticated for the sometimescreekventures org.

---

## Feature 1 — Release channels (beta + stable)

Near-verbatim port of blurt's shout/mumble model. Every release is an
**immutable semver tag** (`v0.1.0`…) plus a GitHub Release; two **floating
channel tags** mark what each channel runs. Cutting a release moves the beta
tag; promotion moves the stable tag to the commit beta already points at —
promotion can never ship untested bits and needs no rebuild.

- Channel names, yap-themed: **`bark`** = stable (default), **`growl`** = beta.
  (Plain `stable`/`beta` is the fallback if the whimsy doesn't land — Decision 1.)
- `release.sh` ported from blurt's spec: `cut` (default, `--minor`/`--major`),
  `promote`, `status`. Requires `gh` + clean `main` matching origin.
- `update_channel` config key, default `bark`, validated on load, SIGHUP-reloadable.
- `yap version` (new CLI): highest `v*` tag at HEAD (falls back to short SHA)
  plus the channel — `yap v0.1.0 · bark`.

**Differences from blurt:** none of substance — this layer is pure git + gh and
ports cleanly. yap continues from `v0.1.0`.

**Cost:** ~200-line `release.sh`, ~40 lines in `yap.py` (version helper +
config key), README/CLAUDE.md sections. No new runtime deps.

---

## Feature 2 — Self-update + auto-update

blurt's updater with systemd in place of launchd:

```
yap update            # check + apply: fetch tags, resolve channel tag,
                      # git reset --hard <resolved SHA>, dep sync, exit 1
yap update --check    # report only: up_to_date / update_available vX.Y.Z (N behind)
```

- **Relaunch mechanism:** the daemon (or the CLI telling the daemon) exits
  non-zero → `Restart=on-failure` + `RestartSec=3` relaunches into the new
  code. Same as blurt's launchd `KeepAlive{SuccessfulExit:false}` trick, already
  proven in our unit file. Clean `systemctl --user stop` still exits 0 and stays
  stopped. Two paths:
  - `yap update` run from a terminal: applies the update, then
    `systemctl --user restart yap` (simpler than signaling).
  - Update triggered *from the tray* (daemon-adjacent): daemon applies and
    `os._exit(1)`.
- **Dependency sync:** blurt runs `uv sync`; yap has no lockfile — but
  `install.sh` is already idempotent and is the venv's source of truth. The
  update flow runs `./install.sh` after the reset (a no-op ~2 s when deps are
  unchanged; does the right thing when a release adds one). This makes
  install.sh officially the "sync" step — worth a comment in the script.
- **Guards, ported unchanged:** refuse if dirty (`git status --porcelain`),
  refuse off-`main`, resolve the channel tag to a SHA once at start (immune to
  the tag moving mid-update), `git fetch --tags --force` for floating tags.
  New guard: **defer while a meeting is recording** (check the status file /
  `meeting.is_active()`), matching blurt's meeting deferral.
- **Auto-update (Decision 2):** three escalating options —
  a) *manual only* (CLI + tray click);
  b) *startup check + notify*: daemon does a background `--check` at startup,
     tray shows "Update to v0.2.0" in the menu, human clicks — blurt's model;
  c) *unattended*: a `yap-update.timer` systemd user timer runs
     `yap update --auto` daily, which applies only if the channel moved.
  Recommendation: **(b) by default, (c) as an opt-in unit** shipped disabled
  (`systemctl --user enable yap-update.timer` to opt in). Unattended updates
  of a tool that types into your windows deserve an explicit opt-in.
- **Downgrade/cross-channel:** switching channel fires an immediate check;
  `commits_behind == 0` renders as "Switch to vX.Y.Z" — ported as-is.

**Cost:** ~250 lines in `yap.py` (`check_for_updates`, `apply_update`,
`cmd_update`, status plumbing), timer + service unit files in `install.sh`,
tests against a tmp bare repo (blurt's test approach ports directly).

---

## Feature 3 — Tray icon ("icons on top of my screen")

The genuinely Linux-shaped part. blurt uses rumps (Cocoa). GNOME's equivalent
surface is a **StatusNotifierItem** (AppIndicator) rendered by the
ubuntu-appindicators extension — verified live on this machine.

### Architecture: a separate `yap-tray` process, not in-daemon

The daemon's venv (`/usr/bin/python3`-based, holds nemo/torch) cannot see
PyGObject (a system dist-package), and building PyGObject into the venv means
compiling gi against libgirepository — fragile, and it drags a GTK main loop
into the audio daemon's process. Instead:

- **`yap_tray.py`** (new file, ~250–350 lines) runs on **`/usr/bin/python3`**
  (system python, PyGObject already working). Own tiny systemd user unit
  `yap-tray.service`, `WantedBy=graphical-session.target`, `Restart=on-failure`.
- **IPC needs no new machinery.** Tray → daemon: shell out to the existing CLI
  (`yap meeting`, `yap restart`, `yap update`, `yap mic …`) — the CLI *is* the
  control plane. Daemon → tray: the **status file** (Feature 5 extends it),
  polled at 2 Hz by a GLib timeout; cheap (one small read) and robust across
  either process restarting in any order.
- A tray crash can never break dictation, and vice versa. `yap-tray` is
  optional by construction — headless/SSH sessions just don't run it.

Requires **one system package**: `gir1.2-ayatanaappindicator3-0.1`
(Decision 3 — the zero-package alternative is hand-rolling the
StatusNotifierItem D-Bus protocol over `Gio.DBusConnection`, ~250 extra lines;
not worth it unless the apt dependency offends).

### Icon states

Ship four SVGs in `icons/` (symbolic style, dark/light-agnostic single color,
like GNOME symbolic icons):

| state | icon | driven by |
|---|---|---|
| idle | mic outline | default |
| dictating (hotkey held) | mic filled / red dot | `dictating: true` in status file |
| meeting recording | record dot | `meeting_active: true` |
| daemon down / degraded | mic with slash | status file stale or pid dead |

Transcribing is too brief on this machine (~130 ms) to bother rendering —
deviation from blurt's ✨ state, noted deliberately.

### Menu (mirrors blurt's, Linux-flavored)

```
● yap                          ← icon
├── Meeting: Start Recording   ⇄  Stop Recording (12:34)   ← 1 s label tick
├── ───────────
├── Microphone      ▸ Yeti X ✓ / C922 / default / monitor sources
├── Dictate Hotkey  ▸ Right Ctrl ✓ / F13 … (greyed where bound to another action)
├── Meeting Hotkey  ▸ (same list)
├── ───────────
├── Version: v0.1.0 · bark
├── Check for Updates / Update to v0.2.0 (2 behind)   ← blurt's label state machine
├── Channel         ▸ 🗣 bark (stable) ✓ / 🐾 growl (beta)
├── ───────────
├── Restart daemon
└── Quit tray                  ← quits the tray only; daemon untouched
```

Mic and hotkey picks shell out to `yap mic`/`yap hotkey` (which save config)
and then `systemctl --user reload yap`. The pickers therefore need those CLI
commands to stay fast — they already are.

**Cost:** `yap_tray.py` (~300 lines), 4 SVG icons, `yap-tray.service` in
`install.sh`, one apt package documented as a prerequisite (install.sh checks
and warns, like it does for the input group). Tests: menu/label state machine
extracted as pure functions; the GTK surface itself is manual-checklist.

---

## Feature 4 — Hotkeys for all actions

blurt's model: one listener, N configurable bindings, collision-guarded.
yap's evdev loop already watches every keyboard; extending from one key to a
map is small.

- Config migrates from `"hotkey": "KEY_RIGHTCTRL"` to:

  ```json
  "hotkeys": {
    "dictate": "KEY_RIGHTCTRL",     // hold-to-talk (existing behavior)
    "meeting": null,                 // tap = toggle meeting (null = unbound)
    "dictate_lock": null             // tap = start, tap again = stop (hands-free)
  }
  ```

  Legacy `"hotkey"` is read as `hotkeys.dictate` forever (load_config shim, one
  line) so nothing breaks. All SIGHUP-reloadable.
- **Action semantics:** `dictate` stays press-and-hold (value 1 = start,
  0 = stop). `meeting` and `dictate_lock` are *tap* actions — fire on key-up so
  holding can't autorepeat-toggle. The loop's dispatch becomes
  `code → action` dict lookup instead of a single comparison; ~30 lines.
- **Collision validation:** two actions may not share a key; validated in
  `load_config` (warn + drop the later binding) and in the CLI/tray pickers
  (refuse). Blurt greys the other menu's key — same in our tray submenu.
- **CLI:** `yap hotkey` grows a per-action form —
  `yap hotkey` (show all), `yap hotkey meeting F14` (set),
  `yap hotkey meeting none` (unbind). Bare `yap hotkey KEY_F13` keeps meaning
  the dictate action for backward compatibility.
- `dictate_lock` is the one *new* behavior (blurt has type-mode instead, which
  yap doesn't need — typing is already its only delivery path). Hands-free
  dictation exists because press-and-hold across a long thought is tiring; it
  reuses `Recorder` exactly (start on first tap, stop+transcribe on second),
  plus a 60 s safety timeout. Decision 4 covers whether it makes v1.

**Cost:** ~120 lines in `yap.py` + CLI + tests. No new deps.
**Watch out:** every new binding inherits the no-`grab()` caveat — the key
still passes through to the focused app. Function keys (F13+) remain the
recommendation; the existing CLAUDE.md hotkey-collision guidance applies to
each action.

---

## Feature 5 — Cross-cutting: status file v2

The status file becomes the single daemon→outside contract (tray, CLI, future
scripts). Additions to the current schema:

```json
{
  "pid": 12345,
  "version": "v0.1.0",
  "channel": "bark",
  "dictating": false,              // written on hotkey press/release
  "meeting_active": false,
  "meeting_started_at": null,
  "wav_path": null,
  "txt_path": null,
  "update": {"status": "update_available", "version": "v0.2.0", "behind": 2},
  "mic": "Yeti X", "hotkeys": {"dictate": "KEY_RIGHTCTRL", "meeting": null}
}
```

Writes stay atomic (tmp+rename) and best-effort. Two extra writes per
dictation (press/release) are trivially cheap. The tray renders exclusively
from this file; `yap meeting status` and a future `yap status` read the same.

---

## Phasing — five PRs, dependency-ordered

Lesson applied from the last stack: **each PR merges to `main` before the next
opens** (or the base branch gets deleted immediately after each merge).

| PR | content | size | new deps |
|---|---|---|---|
| 1 | Multi-action hotkeys + config migration + CLI (`hotkeys` map, meeting binding, optional `dictate_lock`) | ~150 LOC + tests | — |
| 2 | Status file v2 (`dictating`, `version`, `mic`, `hotkeys`) + `yap status` CLI | ~80 LOC + tests | — |
| 3 | Release channels: `release.sh`, `update_channel`, `yap version`; first release cut (`v0.1.0` → growl → bark) right after merge | ~250 LOC | — |
| 4 | Self-update: `yap update [--check/--auto]`, guards, install.sh-as-sync, exit-1 relaunch; opt-in `yap-update.timer` | ~300 LOC + tests | — |
| 5 | Tray: `yap_tray.py`, icons/, `yap-tray.service`, install.sh wiring + prereq check | ~400 LOC | `gir1.2-ayatanaappindicator3-0.1` (apt) |

PR 5 depends on 2 (status file) and reads nicer after 3+4 (update menu items),
so strict order 1→2→3→4→5 is simplest. Total: roughly 1,200 LOC across six
files — yap stops being strictly single-file (`yap_tray.py` is a deliberate
second file; it runs on a different interpreter, which is exactly the boundary
that justifies the split).

## Risks / honest caveats

- **Wayland future:** everything here works on X11 today. If Sean ever moves to
  Wayland, evdev hotkeys and the tray keep working; only `xdotool` (already
  handled via ydotool) changes. No new Wayland debt introduced.
- **GNOME extension dependency:** tray visibility depends on
  ubuntu-appindicators staying enabled (it is by default on Ubuntu). Daemon
  functionality never depends on the tray.
- **Auto-update of a keystroke-injecting daemon** is a trust decision — hence
  opt-in for unattended mode.
- **install.sh as dep-sync** means a bad release that edits install.sh can
  break the updater itself. Mitigation: keep install.sh idempotent and fast, and
  the WAV-style rule — updater resolves everything to SHAs before mutating.

## Decision points (blocking implementation, not exploration)

1. **Channel names:** `bark`/`growl` (yap-themed, matches blurt's whimsy) or
   plain `stable`/`beta`?
2. **Auto-update posture:** startup-check + tray notify (recommended), plus
   opt-in unattended timer — or something more/less aggressive?
3. **Tray implementation:** AppIndicator via the one apt package
   (recommended), or zero-dependency hand-rolled StatusNotifierItem D-Bus
   (~250 extra lines)?
4. **`dictate_lock` (hands-free toggle dictation) in v1** of the hotkey map,
   or defer it?
