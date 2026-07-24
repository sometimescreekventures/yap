#!/usr/bin/env bash
# yap installer: venv + deps (idempotent), default config, CLI wrapper, systemd user unit.
# Safe to re-run. Nothing is auto-started; prints next-steps at the end.
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${HOME}/.local/share/yap"
BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${HOME}/.config/yap"
UNIT_DIR="${HOME}/.config/systemd/user"

say() { printf 'yap: %s\n' "$*"; }
warn() { printf 'yap: %s\n' "$*" >&2; }

# 1. Base python — NOT anaconda3 (libstdc++ there lacks GLIBCXX_3.4.32 for portaudio).
if ! /usr/bin/python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    warn "need /usr/bin/python3 >= 3.10"; exit 1
fi

# 2. System tools for synthetic typing. X11 uses xdotool; Wayland uses ydotool
# (detected at runtime). Only the X11 tool is required for a standard install;
# Wayland users should install ydotool separately.
missing_tools=()
for t in xdotool; do
    command -v "$t" >/dev/null 2>&1 || missing_tools+=("$t")
done
if (( ${#missing_tools[@]} )); then
    warn "missing tools: ${missing_tools[*]}"
    warn "    install with:  sudo apt install ${missing_tools[*]}"
fi

# 3. Input group — required for evdev to read /dev/input/event*.
if ! id -nG "$USER" | tr ' ' '\n' | grep -qx input; then
    warn "not in 'input' group. Fix with:"
    warn "    sudo usermod -aG input $USER && newgrp input   (or log out and back in)"
fi

# 4. Venv + deps. The default engine is onnx-asr (~180 MB installed) — the
# NeMo stack (~6 GB) is NOT installed here; only needed for `"engine": "nemo"`
# (e.g. the cuda path):  ~/.local/share/yap/bin/pip install "nemo_toolkit[asr]"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    say "creating venv at ${VENV_DIR}"
    /usr/bin/python3 -m venv "${VENV_DIR}"
    "${VENV_DIR}/bin/pip" install --upgrade pip wheel >/dev/null
fi
if ! "${VENV_DIR}/bin/python" -c 'import onnx_asr, sounddevice, evdev' 2>/dev/null; then
    say "installing onnx-asr + audio deps (~200 MB, a minute or two)"
    "${VENV_DIR}/bin/pip" install --prefer-binary \
        "onnx-asr[cpu,hub]" sounddevice evdev numpy
else
    say "venv already has onnx_asr/sounddevice/evdev — skipping pip install"
fi

# 5. Default config.
mkdir -p "${CONFIG_DIR}"
if [[ ! -f "${CONFIG_DIR}/config.json" ]]; then
    cat >"${CONFIG_DIR}/config.json" <<'JSON'
{
  "microphone": null,
  "hotkeys": {"dictate": "KEY_RIGHTCTRL", "meeting": null},
  "paste": "type",
  "model": "nvidia/parakeet-tdt-0.6b-v2",
  "device": "cpu"
}
JSON
    say "wrote default config to ${CONFIG_DIR}/config.json"
fi

# 6. CLI wrapper on PATH.
mkdir -p "${BIN_DIR}"
cat >"${BIN_DIR}/yap" <<EOF
#!/bin/sh
exec "${VENV_DIR}/bin/python" "${REPO_DIR}/yap.py" "\$@"
EOF
chmod +x "${BIN_DIR}/yap"

if ! printf '%s\n' "$PATH" | tr ':' '\n' | grep -qx "${BIN_DIR}"; then
    warn "${BIN_DIR} is not on PATH — add it to your shell rc to use the 'yap' command."
fi

# 7. Systemd user unit. ExecReload=SIGHUP maps to the daemon's in-place config reload.
mkdir -p "${UNIT_DIR}"
cat >"${UNIT_DIR}/yap.service" <<EOF
[Unit]
Description=yap push-to-talk dictation daemon
After=graphical-session.target

[Service]
Type=simple
ExecStart=${VENV_DIR}/bin/python ${REPO_DIR}/yap.py
ExecReload=/bin/kill -HUP \$MAINPID
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=graphical-session.target
EOF

# 7b. Opt-in unattended-update timer. Written but NOT enabled: auto-updating a
# keystroke-injecting daemon is a trust decision the user makes explicitly.
cat >"${UNIT_DIR}/yap-update.service" <<EOF
[Unit]
Description=yap unattended update (applies the release channel if behind)

[Service]
Type=oneshot
ExecStart=${VENV_DIR}/bin/python ${REPO_DIR}/yap.py update --auto
Environment=PYTHONUNBUFFERED=1
EOF
cat >"${UNIT_DIR}/yap-update.timer" <<'EOF'
[Unit]
Description=daily yap update check

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=1h

[Install]
WantedBy=timers.target
EOF

# 7c. Tray unit. Runs on SYSTEM python (PyGObject lives there, not in the venv).
cat >"${UNIT_DIR}/yap-tray.service" <<EOF
[Unit]
Description=yap tray icon
After=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${REPO_DIR}/yap_tray.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF
if ! /usr/bin/python3 -c 'import gi; gi.require_version("AyatanaAppIndicator3", "0.1")' 2>/dev/null; then
    warn "tray prerequisite missing; install with:"
    warn "    sudo apt install gir1.2-ayatanaappindicator3-0.1"
fi

systemctl --user daemon-reload
say "installed unit at ${UNIT_DIR}/yap.service (DISPLAY inherited from graphical-session.target)"
say "unattended updates are OFF; opt in with:  systemctl --user enable --now yap-update.timer"
say "tray icon: systemctl --user enable --now yap-tray"

# 8. Summary.
printf '\n'
say "install complete."
say "    • CLI:          ${BIN_DIR}/yap"
say "    • Config:       ${CONFIG_DIR}/config.json"
say "    • Unit:         ${UNIT_DIR}/yap.service"
say "    • Start:        systemctl --user enable --now yap"
say "    • Follow logs:  yap logs"
if systemctl --user is-active --quiet yap.service; then
    say "    • yap is currently running — run:  systemctl --user restart yap"
fi
