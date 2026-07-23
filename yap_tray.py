#!/usr/bin/env python3
"""yap tray — AppIndicator status icon + menu for the yap daemon.

Runs on the SYSTEM python (/usr/bin/python3), not the yap venv: PyGObject is a
system dist-package the venv can't see, and the GTK main loop stays out of the
audio daemon's process. Deliberately does NOT import yap.py (which imports
sounddevice/evdev the system python may lack) — the daemon's status file is the
read contract and the `yap` CLI is the write contract. A tray crash can never
break dictation.

Prerequisite (Ubuntu): sudo apt install gir1.2-ayatanaappindicator3-0.1
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# GTK/AppIndicator are optional at import time so the pure helpers below stay
# testable on pythons without gi. main() refuses to run without them.
try:
    import gi
    gi.require_version("Gtk", "3.0")
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator
    except ValueError:
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3 as AppIndicator
    from gi.repository import GLib, Gtk
    HAVE_GI = True
except (ImportError, ValueError):
    HAVE_GI = False

REPO_ROOT = Path(__file__).resolve().parent
ICON_DIR = REPO_ROOT / "icons"
YAP = shutil.which("yap") or str(Path.home() / ".local" / "bin" / "yap")
POLL_MS = 500

HOTKEY_CHOICES = [
    "KEY_RIGHTCTRL", "KEY_SCROLLLOCK", "KEY_PAUSE",
    "KEY_F13", "KEY_F14", "KEY_F15", "KEY_F16", "KEY_F17", "KEY_F18", "KEY_F19",
]
CHANNELS = [("bark", "bark (stable)"), ("growl", "growl (beta)")]


# --- pure helpers (unit-tested; no gi) --------------------------------------

def status_path() -> Path:
    run_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(run_dir) / "yap" if run_dir else Path(f"/tmp/yap-{os.getuid()}")
    return base / "status.json"


def read_status() -> dict | None:
    """Mirror of yap.py's read_status (kept tiny on purpose — see module doc)."""
    try:
        st = json.loads(status_path().read_text())
    except (OSError, json.JSONDecodeError):
        return None
    pid = st.get("pid")
    if not isinstance(pid, int):
        return None
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return None
    return st


def pick_icon(status: dict | None) -> str:
    if status is None:
        return "yap-down"
    if status.get("meeting_active"):
        return "yap-meeting"
    if status.get("dictating"):
        return "yap-dictating"
    return "yap-idle"


def fmt_hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def meeting_label(status: dict | None, now: float | None = None) -> str:
    if status and status.get("meeting_active"):
        elapsed = (now if now is not None else time.time()) - status["meeting_started_at"]
        return f"Meeting: Stop Recording ({fmt_hms(elapsed)})"
    return "Meeting: Start Recording"


def version_label(status: dict | None) -> str:
    if status is None:
        return "Daemon: not running"
    v = status.get("version") or "?"
    ch = status.get("channel")
    return f"Version: {v} · {ch}" if ch else f"Version: {v}"


def update_label(status: dict | None) -> str:
    """The idle-state label for the update item (blurt's state machine; the
    in-flight states are set directly by the click handlers)."""
    upd = (status or {}).get("update") or {}
    if upd.get("status") == "update_available":
        behind = upd.get("behind") or 0
        v = upd.get("version") or "?"
        return f"Update to {v} ({behind} behind)" if behind else f"Switch to {v}"
    return "Check for Updates"


def parse_devices(output: str) -> list[str]:
    """Names out of `yap devices` output (idx rate [*] name)."""
    names = []
    for line in output.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            name = parts[2]
            if name.startswith("*"):
                name = name[1:].strip()
            names.append(name)
    return names


# --- GTK surface -------------------------------------------------------------

class Tray:
    def __init__(self):
        self.indicator = AppIndicator.Indicator.new(
            "yap", "yap-idle", AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicator.set_icon_theme_path(str(ICON_DIR))
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.current_icon = "yap-idle"
        self.busy_label: str | None = None  # overrides the update item while working
        self.status: dict | None = None
        self.menu = Gtk.Menu()
        self.item_meeting = Gtk.MenuItem(label="Meeting: Start Recording")
        self.item_meeting.connect("activate", self.on_meeting)
        self.item_version = Gtk.MenuItem(label="Version: ?")
        self.item_version.set_sensitive(False)
        self.item_update = Gtk.MenuItem(label="Check for Updates")
        self.item_update.connect("activate", self.on_update)
        self._build_menu()
        self.indicator.set_menu(self.menu)
        GLib.timeout_add(POLL_MS, self.poll)
        self.poll()

    # -- menu construction

    def _build_menu(self):
        m = self.menu
        m.append(self.item_meeting)
        m.append(Gtk.SeparatorMenuItem())
        m.append(self._submenu("Microphone", self._mic_items))
        m.append(self._submenu("Dictate Hotkey", lambda: self._hotkey_items("dictate")))
        m.append(self._submenu("Meeting Hotkey", lambda: self._hotkey_items("meeting")))
        m.append(Gtk.SeparatorMenuItem())
        m.append(self.item_version)
        m.append(self.item_update)
        m.append(self._submenu("Channel", self._channel_items))
        m.append(Gtk.SeparatorMenuItem())
        restart = Gtk.MenuItem(label="Restart daemon")
        restart.connect("activate", lambda *_: self._run_bg(
            ["systemctl", "--user", "restart", "yap"]))
        m.append(restart)
        quit_item = Gtk.MenuItem(label="Quit tray")
        quit_item.connect("activate", lambda *_: Gtk.main_quit())
        m.append(quit_item)
        m.show_all()

    def _submenu(self, label: str, build) -> Gtk.MenuItem:
        """Submenu rebuilt each time it opens, so pickers reflect live state."""
        item = Gtk.MenuItem(label=label)
        sub = Gtk.Menu()
        item.set_submenu(sub)

        def refresh(*_):
            for child in sub.get_children():
                sub.remove(child)
            for entry in build():
                sub.append(entry)
            sub.show_all()

        item.connect("activate", refresh)
        refresh()
        return item

    def _check_item(self, label: str, checked: bool, enabled: bool, cb) -> Gtk.MenuItem:
        it = Gtk.CheckMenuItem(label=label)
        it.set_active(checked)
        it.set_sensitive(enabled)
        if enabled:
            it.connect("activate", cb)
        return it

    def _mic_items(self):
        current = (self.status or {}).get("mic") or ""
        try:
            out = subprocess.run([YAP, "devices"], capture_output=True, text=True,
                                 timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        items = []
        for name in parse_devices(out):
            items.append(self._check_item(
                name, checked=(name == current), enabled=True,
                cb=lambda _w, n=name: self._run_bg(
                    [YAP, "mic", n], then_reload=True)))
        if not items:
            dead = Gtk.MenuItem(label="(no devices — is the daemon installed?)")
            dead.set_sensitive(False)
            items = [dead]
        return items

    def _hotkey_items(self, action: str):
        hotkeys = (self.status or {}).get("hotkeys") or {}
        mine = hotkeys.get(action)
        others = {v for k, v in hotkeys.items() if k != action and v}
        items = []
        for key in HOTKEY_CHOICES:
            items.append(self._check_item(
                key.removeprefix("KEY_").title().replace("ctrl", "Ctrl"),
                checked=(key == mine),
                enabled=(key not in others),  # greyed where bound to another action
                cb=lambda _w, k=key: self._run_bg(
                    [YAP, "hotkey", action, k], then_reload=True)))
        if action != "dictate":
            items.append(self._check_item(
                "Unbound", checked=(mine is None), enabled=True,
                cb=lambda _w: self._run_bg(
                    [YAP, "hotkey", action, "none"], then_reload=True)))
        return items

    def _channel_items(self):
        current = (self.status or {}).get("channel")
        return [self._check_item(
            label, checked=(ch == current), enabled=True,
            cb=lambda _w, c=ch: self._run_bg([YAP, "channel", c]))
            for ch, label in CHANNELS]

    # -- actions (all fire-and-forget threads; GTK loop never blocks)

    def _run_bg(self, cmd: list[str], then_reload: bool = False):
        def work():
            subprocess.run(cmd, capture_output=True, timeout=600)
            if then_reload:
                subprocess.run(["systemctl", "--user", "reload", "yap"],
                               capture_output=True, timeout=30)
        threading.Thread(target=work, daemon=True).start()

    def on_meeting(self, _w):
        self._run_bg([YAP, "meeting"])

    def on_update(self, _w):
        def work():
            GLib.idle_add(self._set_busy, "Updating…" if "Update to" in
                          (self.item_update.get_label() or "") else "Checking…")
            r = subprocess.run([YAP, "update"], capture_output=True, text=True,
                               timeout=1800)
            fail = r.returncode != 0
            GLib.idle_add(self._set_busy,
                          "Update failed — see `yap logs`" if fail else None)
            if fail:
                GLib.timeout_add_seconds(5, lambda: self._set_busy(None) or False)
        threading.Thread(target=work, daemon=True).start()

    def _set_busy(self, label: str | None):
        self.busy_label = label
        self.item_update.set_sensitive(label is None or "failed" in label)
        self._refresh_labels()
        return False

    # -- polling

    def poll(self):
        self.status = read_status()
        icon = pick_icon(self.status)
        if icon != self.current_icon:
            self.current_icon = icon
            self.indicator.set_icon_full(icon, icon)
        self._refresh_labels()
        return True  # keep the GLib timeout alive

    def _refresh_labels(self):
        self.item_meeting.set_label(meeting_label(self.status))
        self.item_meeting.set_sensitive(self.status is not None)
        self.item_version.set_label(version_label(self.status))
        self.item_update.set_label(self.busy_label or update_label(self.status))


def main() -> int:
    if not HAVE_GI:
        print("yap-tray: PyGObject/AppIndicator not available.\n"
              "  sudo apt install gir1.2-ayatanaappindicator3-0.1",
              file=sys.stderr)
        return 1
    Tray()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
