#!/usr/bin/env bash
# yap bootstrap — zero-to-dictating on a fresh Linux machine.
#
#   curl -fsSL https://raw.githubusercontent.com/sometimescreekventures/yap/main/bootstrap.sh | bash
#
# What it does (idempotent — safe to re-run any time):
#   1. installs system packages it finds missing (sudo, apt only):
#      git, xdotool (X11) / ydotool (Wayland), the tray's AppIndicator typelib
#   2. adds you to the `input` group if needed (evdev keyboard access)
#   3. clones the repo to ~/tools/yap (override with YAP_DIR=...)
#   4. pins a fresh clone to the latest stable release (the `bark` channel tag)
#   5. runs ./install.sh (venv + deps + config + CLI wrapper + systemd units)
#   6. enables the daemon + tray — immediately, or on next login if the
#      `input` group was just added (group membership needs a re-login)
set -euo pipefail

REPO_URL="https://github.com/sometimescreekventures/yap.git"
YAP_DIR="${YAP_DIR:-$HOME/tools/yap}"

say()  { printf '\033[1myap-bootstrap:\033[0m %s\n' "$*"; }
warn() { printf '\033[1myap-bootstrap:\033[0m %s\n' "$*" >&2; }
die()  { warn "$*"; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run as your normal user, not root (sudo is used only where needed)"

# 1. System packages ---------------------------------------------------------
if [ "${XDG_SESSION_TYPE:-x11}" = "wayland" ]; then
    TYPER=ydotool
    warn "Wayland session: ydotool also needs its uinput daemon configured — see README"
else
    TYPER=xdotool
fi

if command -v apt-get >/dev/null 2>&1; then
    pkgs=(git "$TYPER" gir1.2-ayatanaappindicator3-0.1)
    missing=()
    for p in "${pkgs[@]}"; do
        dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
    done
    if (( ${#missing[@]} )); then
        say "installing system packages: ${missing[*]}   (sudo will prompt)"
        sudo apt-get install -y "${missing[@]}"
    else
        say "system packages already present"
    fi
else
    warn "no apt-get on this system — install these yourself, then re-run:"
    warn "    git $TYPER gir1.2-ayatanaappindicator3-0.1 (or your distro's AppIndicator typelib)"
fi

# 2. input group (evdev reads /dev/input/event*) ------------------------------
NEED_RELOGIN=0
if id -nG "$USER" | tr ' ' '\n' | grep -qx input; then
    say "already in the 'input' group"
else
    say "adding $USER to the 'input' group   (sudo will prompt)"
    sudo usermod -aG input "$USER"
    NEED_RELOGIN=1
fi

# 3. Clone or refresh the repo ------------------------------------------------
FRESH=0
if [ -d "${YAP_DIR}/.git" ]; then
    say "existing checkout at ${YAP_DIR}"
    branch=$(git -C "$YAP_DIR" symbolic-ref --short HEAD 2>/dev/null || echo "?")
    if [ "$branch" = "main" ] && [ -z "$(git -C "$YAP_DIR" status --porcelain)" ]; then
        say "refreshing it (git pull --ff-only)"
        git -C "$YAP_DIR" pull --ff-only --quiet || warn "pull failed — continuing with what's there"
    else
        warn "checkout is on branch '$branch' or has local changes — leaving it untouched"
    fi
else
    say "cloning to ${YAP_DIR}"
    mkdir -p "$(dirname "$YAP_DIR")"
    git clone --quiet "$REPO_URL" "$YAP_DIR"
    FRESH=1
fi
cd "$YAP_DIR"

# 4. Fresh installs start on the stable release, not main's tip ---------------
if [ "$FRESH" = 1 ]; then
    if bark=$(git rev-parse --verify --quiet 'refs/tags/bark^{commit}'); then
        git reset --hard --quiet "$bark"   # stays on the main branch: exactly the state `yap update` maintains
        say "pinned to the stable release: $(git tag --points-at HEAD --sort=-v:refname --list 'v*' | head -1) (bark channel)"
    else
        warn "no release cut yet — running main's tip; 'yap update' will take over once one exists"
    fi
fi

# 5. Install (idempotent: venv + multi-GB deps on first run, ~2 s after) ------
say "running install.sh — first run downloads several GB of Python deps"
./install.sh

# 6. Start things -------------------------------------------------------------
if [ "$NEED_RELOGIN" = 1 ]; then
    systemctl --user enable yap.service yap-tray.service >/dev/null 2>&1 || true
    printf '\n'
    say "════════════════════════════════════════════════════════════════"
    say "ALMOST DONE — you were just added to the 'input' group, and that"
    say "only takes effect after you LOG OUT AND BACK IN."
    say "yap and its tray icon are enabled and will start automatically"
    say "on your next login."
    say "════════════════════════════════════════════════════════════════"
else
    say "starting the daemon + tray"
    systemctl --user enable --now yap.service yap-tray.service
    say "the first daemon start downloads the Parakeet model (~1.2 GB);"
    say "watch progress with:  yap logs"
fi

printf '\n'
say "done. Hold RIGHT CTRL, speak, release — the text types into the focused window."
say "    yap status      daemon overview          yap meeting   record + transcribe a meeting"
say "    yap mic NAME    pick a microphone        yap update    move to the latest release"
say "unattended updates (optional):  systemctl --user enable --now yap-update.timer"
