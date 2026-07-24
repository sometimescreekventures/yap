#!/usr/bin/env python3
"""
yap — Linux push-to-talk dictation daemon.

Hold the configured hotkey, speak, release. A Parakeet-TDT model transcribes
on CUDA and the result is typed into the focused window via xdotool/ydotool.
Designed to run alongside ~/tools/whisper/dictate.py on a different hotkey.

Config + evdev hotkey + sounddevice capture + Parakeet inference + synthetic
typing, with CLI subcommands, systemd integration, frame-RMS VAD, and
transcript edge cleanup. Single-instance locking is intentionally deferred.
"""

from __future__ import annotations

import os
# Silence ALSA/JACK chatter before any audio import.
os.environ.setdefault("JACK_NO_START_SERVER", "1")
import ctypes
_ALSA_HANDLER = ctypes.CFUNCTYPE(
    None, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
)
def _silence_alsa(filename, line, function, err, fmt):  # noqa: D401
    pass
_alsa_cb = _ALSA_HANDLER(_silence_alsa)
try:
    ctypes.cdll.LoadLibrary("libasound.so.2").snd_lib_error_set_handler(_alsa_cb)
except OSError:
    pass

import json
import queue
import re
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd
import evdev
from evdev import ecodes

# --- Config ----------------------------------------------------------------

CONFIG_PATH = Path.home() / ".config" / "yap" / "config.json"
TARGET_RATE = 16000  # Parakeet expects 16 kHz mono float32.
MIN_UTTERANCE_SEC = 0.2  # Anything shorter than this is treated as a bounce.
CONTINUATION_SEC = 15.0  # Back-to-back dictations within this window get a joining space.
MEETING_DIR = Path.home() / "Documents" / "yap-meetings"
MEETING_CHUNK_SEC = 30.0  # Transcribe the meeting in fixed windows of this length.

HOTKEY_ACTIONS = ("dictate", "meeting")  # dictate = press-and-hold; meeting = tap to toggle.
UPDATE_CHANNELS = ("bark", "growl")      # bark = stable (default), growl = beta. Floating git tags.

DEFAULTS: dict = {
    "microphone": None,                 # substring match against sd.query_devices; null = default.
    "engine": "onnx",                   # "onnx" (onnx-asr int8, light) or "nemo" (full stack, cuda-capable).
    "hotkeys": {                        # evdev KEY_* name per action; null = unbound.
        "dictate": "KEY_RIGHTCTRL",     #   hold to talk (the classic yap behavior).
        "meeting": None,                #   tap to start/stop a meeting recording.
    },
    "paste": "type",                    # "type" only in v1 (xdotool/ydotool type).
    "model": "nvidia/parakeet-tdt-0.6b-v2",
    "device": "cpu",                    # "cpu" or "cuda". CPU ≈ 130 ms / 3 s on 14900KF; frees VRAM.
    "silence_rms": 0.01,                # Skip transcription if buffer RMS is below this (float32 in [-1, 1]).
                                        # Yeti X silence ≈ 0.002, quiet speech ≈ 0.02+. Prevents Parakeet
                                        # from hallucinating words on accidental hotkey taps.
    "sound_start": "/usr/share/sounds/freedesktop/stereo/audio-volume-change.oga",  # null = no start cue.
    "sound_stop": "/usr/share/sounds/freedesktop/stereo/message.oga",               # null = no stop cue.
    "sound_volume": 0.3,                # 0.0–1.0. Applied via paplay --volume; canberra has no volume flag.
    "update_channel": "bark",           # "bark" (stable) or "growl" (beta). See release.sh.
}


def merge_hotkeys(user_hotkeys, legacy_hotkey) -> tuple[dict, list[str]]:
    """Defaults ← user's per-action map ← legacy flat "hotkey" (as dictate).

    Unknown actions are dropped; two actions bound to the same key is a
    collision — dictate wins, the other action is unbound. Returns
    (hotkeys, warnings)."""
    hotkeys = dict(DEFAULTS["hotkeys"])
    warnings: list[str] = []
    if isinstance(user_hotkeys, dict):
        for action, key in user_hotkeys.items():
            if action in HOTKEY_ACTIONS:
                hotkeys[action] = key
            else:
                warnings.append(f"unknown hotkey action {action!r} ignored")
    if legacy_hotkey is not None:
        # Pre-hotkeys-map configs; the explicit map wins if both are present.
        if not (isinstance(user_hotkeys, dict) and "dictate" in user_hotkeys):
            hotkeys["dictate"] = legacy_hotkey
    for action in HOTKEY_ACTIONS:
        if action == "dictate" or hotkeys[action] is None:
            continue
        if hotkeys[action] == hotkeys["dictate"]:
            warnings.append(
                f"hotkey collision: {action!r} and 'dictate' both bound to "
                f"{hotkeys[action]}; unbinding {action!r}")
            hotkeys[action] = None
    return hotkeys, warnings


def load_config() -> dict:
    cfg = DEFAULTS.copy()
    user: dict = {}
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text())
            cfg.update({k: v for k, v in user.items() if k in DEFAULTS and k != "hotkeys"})
        except json.JSONDecodeError as e:
            print(f"yap: config parse error ({e}); using defaults", file=sys.stderr)
            user = {}
    cfg["hotkeys"], warnings = merge_hotkeys(user.get("hotkeys"), user.get("hotkey"))
    for w in warnings:
        print(f"yap: {w}", file=sys.stderr)
    if cfg["update_channel"] not in UPDATE_CHANNELS:
        print(f"yap: unknown update_channel {cfg['update_channel']!r}; "
              f"using {DEFAULTS['update_channel']!r}", file=sys.stderr)
        cfg["update_channel"] = DEFAULTS["update_channel"]
    if cfg["engine"] not in ("onnx", "nemo"):
        print(f"yap: unknown engine {cfg['engine']!r}; using 'onnx'", file=sys.stderr)
        cfg["engine"] = "onnx"
    return cfg


def save_config(cfg: dict) -> None:
    """Atomic JSON write. Unknown keys are dropped to avoid silently persisting typos."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    clean = {k: cfg[k] for k in DEFAULTS if k in cfg}
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, indent=2) + "\n")
    tmp.replace(CONFIG_PATH)


# --- Session + typing -----------------------------------------------------

def detect_session() -> str:
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return "unknown"


def paste_text(session: str, text: str) -> None:
    # Types the transcript as synthetic keystrokes. Matches dictate.py's path
    # because clipboard+Ctrl+V breaks in apps that intercept Ctrl+V (Claude
    # Code binds it to paste-image; Signal Desktop ignores synthetic Ctrl+V).
    if session == "wayland":
        subprocess.run(["ydotool", "type", "--", text], check=False)
    else:
        subprocess.run(
            ["xdotool", "type", "--delay", "8", "--clearmodifiers", "--", text],
            check=False,
        )


# --- Status file -----------------------------------------------------------
# Written by the daemon so the CLI (`yap status`, `yap meeting …`) and the
# tray can see daemon state without touching the heavy import path. This file
# is the daemon's one outward-facing contract.

REPO_ROOT = Path(__file__).resolve().parent


_version_cache: str | None = None


def current_version() -> str:
    """Highest v* tag at HEAD, else the short SHA. Cached for the process —
    the running code can't change without a restart."""
    global _version_cache
    if _version_cache is None:
        _version_cache = "unknown"
        try:
            r = subprocess.run(
                ["git", "tag", "--points-at", "HEAD", "--sort=-v:refname", "--list", "v*"],
                capture_output=True, text=True, cwd=REPO_ROOT, timeout=5)
            tags = r.stdout.split()
            if tags:
                _version_cache = tags[0]
            else:
                r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                   capture_output=True, text=True, cwd=REPO_ROOT, timeout=5)
                if r.stdout.strip():
                    _version_cache = r.stdout.strip()
        except Exception:
            pass
    return _version_cache


def _status_path() -> Path:
    run_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(run_dir) / "yap" if run_dir else Path(f"/tmp/yap-{os.getuid()}")
    return base / "status.json"


# Daemon-side mutable state feeding the status file. Only the daemon process
# touches this; the CLI reads the file.
STATUS: dict = {
    "meeting": None,      # MeetingRecorder | None
    "mic": None,          # active mic name
    "devices": None,      # input-capable device names (for the tray's mic picker)
    "hotkeys": None,      # active hotkeys map
    "dictating": False,   # hotkey currently held
    "channel": None,      # active update_channel
    "update": None,       # {"status", "version", "behind"} once the checker runs
}


def write_status() -> None:
    """Best-effort atomic write; daemon state must never depend on it."""
    try:
        p = _status_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        m = STATUS["meeting"]
        active = bool(m is not None and m.is_active())
        data = {
            "pid": os.getpid(),
            "version": current_version(),
            "channel": STATUS["channel"],
            "mic": STATUS["mic"],
            "devices": STATUS["devices"],
            "hotkeys": STATUS["hotkeys"],
            "dictating": STATUS["dictating"],
            "update": STATUS["update"],
            "meeting_active": active,
            "meeting_started_at": m.started_at if active else None,
            "wav_path": str(m.wav_path) if active else None,
            "txt_path": str(m.txt_path) if active else None,
        }
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(p)
    except OSError as e:
        print(f"yap: status file write failed: {e}", file=sys.stderr)


def clear_status() -> None:
    try:
        _status_path().unlink(missing_ok=True)
    except OSError:
        pass


def read_status() -> dict | None:
    """Status of a *live* daemon, else None (missing/stale/corrupt file)."""
    try:
        st = json.loads(_status_path().read_text())
    except (OSError, json.JSONDecodeError):
        return None
    pid = st.get("pid")
    if not isinstance(pid, int):
        return None
    try:
        os.kill(pid, 0)  # liveness probe only
    except (ProcessLookupError, PermissionError):
        return None
    return st


# --- Self-update -----------------------------------------------------------
# Ported from blurt: releases are channel tags (bark/growl); updating is
# fetch tags -> resolve the channel tag to a SHA once -> reset --hard -> re-run
# install.sh (idempotent, our dep-sync step) -> restart under systemd.

def _git(args: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          cwd=REPO_ROOT, timeout=timeout)


def check_for_updates(channel: str) -> dict:
    """Statuses: up_to_date | update_available | dirty | not_on_main | check_failed.
    update_available carries target (SHA), version, behind."""
    try:
        if _git(["status", "--porcelain"]).stdout.strip():
            return {"status": "dirty", "error": "local changes present"}
        branch = _git(["symbolic-ref", "--short", "HEAD"]).stdout.strip()
        if branch != "main":
            return {"status": "not_on_main", "error": f"on branch {branch!r}, not main"}
        fetch = _git(["fetch", "origin", "--tags", "--force"], timeout=60)
        if fetch.returncode != 0:
            return {"status": "check_failed", "error": fetch.stderr.strip() or "git fetch failed"}
        r = _git(["rev-parse", "--verify", "--quiet", f"refs/tags/{channel}^{{commit}}"])
        target = r.stdout.strip()
        if r.returncode != 0 or not target:
            return {"status": "check_failed",
                    "error": f"channel tag {channel!r} not found — cut a release first"}
        version_r = _git(["tag", "--points-at", target, "--sort=-v:refname", "--list", "v*"])
        version = (version_r.stdout.split() or [target[:7]])[0]
        if _git(["rev-parse", "HEAD"]).stdout.strip() == target:
            return {"status": "up_to_date", "version": version, "behind": 0}
        behind_r = _git(["rev-list", "--count", f"HEAD..{target}"])
        behind = int(behind_r.stdout.strip() or 0) if behind_r.returncode == 0 else 0
        return {"status": "update_available", "version": version,
                "behind": behind, "target": target}
    except Exception as e:
        return {"status": "check_failed", "error": str(e)}


def apply_update(check: dict) -> dict:
    """Reset to the already-resolved SHA (immune to the tag moving mid-update),
    then re-run install.sh as the dependency sync. Statuses: applied | sync_failed
    | apply_failed."""
    reset = _git(["reset", "--hard", check["target"]], timeout=60)
    if reset.returncode != 0:
        return {"status": "apply_failed", "error": reset.stderr.strip()}
    global _version_cache
    _version_cache = None  # HEAD moved
    sync = subprocess.run(["bash", str(REPO_ROOT / "install.sh")],
                          capture_output=True, text=True, cwd=REPO_ROOT, timeout=1800)
    if sync.returncode != 0:
        tail = "\n".join((sync.stderr or sync.stdout).splitlines()[-5:])
        return {"status": "sync_failed",
                "error": f"install.sh failed (tree is on {check['version']}):\n{tail}"}
    return {"status": "applied", "version": check["version"]}


def cmd_update(args: list[str]) -> int:
    check_only = "--check" in args
    auto = "--auto" in args
    channel = load_config()["update_channel"]
    chk = check_for_updates(channel)
    if chk["status"] == "up_to_date":
        print(f"yap: up to date ({chk['version']} · {channel})")
        return 0
    if chk["status"] != "update_available":
        print(f"yap: update check: {chk['status']} — {chk.get('error', '')}", file=sys.stderr)
        return 0 if auto else 1
    print(f"yap: {chk['version']} available on {channel} ({chk['behind']} behind)"
          if chk["behind"] else
          f"yap: switch to {chk['version']} available on {channel}")
    if check_only:
        return 0
    st = read_status()
    if st is not None and st.get("meeting_active"):
        print("yap: meeting recording in progress — not updating; try again after it stops",
              file=sys.stderr)
        return 0 if auto else 1
    print(f"yap: updating to {chk['version']}…")
    res = apply_update(chk)
    if res["status"] != "applied":
        print(f"yap: {res['status']}: {res['error']}", file=sys.stderr)
        return 1
    print(f"yap: now on {res['version']}")
    if _systemd_unit_active():
        print("yap: restarting daemon…")
        subprocess.run(["systemctl", "--user", "restart", "yap"], check=False)
    else:
        print("yap: daemon not under systemd — restart it manually to load the new code")
    return 0


def _startup_update_check(channel: str) -> None:
    """Background thread at daemon start: populate the status file's update
    slot so `yap status` and the tray can show 'update available'."""
    chk = check_for_updates(channel)
    STATUS["update"] = {k: chk.get(k) for k in ("status", "version", "behind")}
    write_status()
    if chk["status"] == "update_available":
        print(f"yap: update available: {chk['version']} on {channel} "
              f"({chk['behind']} behind) — run `yap update`", flush=True)


# --- Sound cues ------------------------------------------------------------

def _resolve_sound_player() -> list[str] | None:
    """Prefer paplay (PipeWire/Pulse); fall back to canberra-gtk-play."""
    if shutil.which("paplay"):
        return ["paplay"]
    if shutil.which("canberra-gtk-play"):
        return ["canberra-gtk-play", "-f"]
    return None


class SoundCues:
    """Fire-and-forget start/stop chirps so mic state is audible.

    A missing player or sound file must never break dictation: both degrade to
    no-ops with a single warning at construction. Playback is Popen-and-forget —
    nothing here may block the hotkey loop or delay recorder.start()."""

    def __init__(self, cfg: dict):
        self._player = _resolve_sound_player()
        self._volume = min(1.0, max(0.0, float(cfg["sound_volume"])))
        self._start = self._check_file(cfg["sound_start"])
        self._stop = self._check_file(cfg["sound_stop"])
        if self._player is None and (self._start or self._stop):
            print("yap: neither paplay nor canberra-gtk-play found; sound cues disabled",
                  file=sys.stderr)

    def _check_file(self, path: str | None) -> Path | None:
        if not path:
            return None
        p = Path(path)
        if not p.exists():
            print(f"yap: sound file not found: {p}; cue disabled", file=sys.stderr)
            return None
        return p

    def _play(self, path: Path | None) -> None:
        if self._player is None or path is None:
            return
        if self._player[0] == "paplay":
            cmd = ["paplay", f"--volume={int(self._volume * 65536)}", str(path)]
        else:
            cmd = [*self._player, str(path)]
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def play_start(self) -> None:
        self._play(self._start)

    def play_stop(self) -> None:
        self._play(self._stop)


# --- Audio capture ---------------------------------------------------------

def find_mic(name_substr: str | None) -> tuple[int | None, int, str]:
    """Return (device_index_or_None, native_sample_rate, device_name)."""
    devices = sd.query_devices()
    if name_substr:
        needle = name_substr.lower()
        for i, d in enumerate(devices):
            if d["max_input_channels"] > 0 and needle in d["name"].lower():
                return i, int(d["default_samplerate"]), d["name"]
        print(f"yap: mic substring {name_substr!r} not found; using default", file=sys.stderr)
    default_idx = sd.default.device[0]
    if default_idx is None or default_idx < 0:
        # No default; grab the first input-capable device.
        for i, d in enumerate(devices):
            if d["max_input_channels"] > 0:
                return i, int(d["default_samplerate"]), d["name"]
        raise RuntimeError("no input-capable audio devices found")
    d = devices[default_idx]
    return default_idx, int(d["default_samplerate"]), d["name"]


def resample_to_16k(audio_f32: np.ndarray, src_rate: int) -> np.ndarray:
    audio_f32 = audio_f32.astype(np.float32, copy=False).flatten()
    if src_rate == TARGET_RATE:
        return audio_f32
    n_out = int(len(audio_f32) * TARGET_RATE / src_rate)
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    idx = np.linspace(0, len(audio_f32) - 1, n_out, dtype=np.float64)
    return np.interp(idx, np.arange(len(audio_f32), dtype=np.float64), audio_f32).astype(np.float32)


def buffer_peak_rms(audio: np.ndarray, sample_rate: int, window_ms: int = 100) -> float:
    """Loudest 100 ms window's RMS. Used for VAD instead of whole-buffer mean RMS
    so that a short utterance after a thinking pause isn't averaged into silence:
    pure ambient stays ~0.002 across every window, but one word in 3 s of dead air
    hits 0.05+ in the window containing it. Much wider silence/speech gap."""
    if len(audio) == 0:
        return 0.0
    w = max(1, int(sample_rate * window_ms / 1000))
    n = (len(audio) // w) * w
    if n == 0:
        # Buffer shorter than one window — fall back to whole-buffer RMS.
        return float(np.sqrt(np.mean(audio.astype(np.float64, copy=False) ** 2)))
    frames = audio[:n].astype(np.float64, copy=False).reshape(-1, w)
    return float(np.sqrt((frames * frames).mean(axis=1)).max())


class Recorder:
    """Thread-safe single-channel rolling capture driven by hotkey press/release."""

    def __init__(self, mic_idx: int | None, mic_rate: int):
        self.mic_idx = mic_idx
        self.mic_rate = mic_rate
        self._stream: sd.InputStream | None = None
        self._frames: list[np.ndarray] = []
        self._active = False
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._active:
                return
            self._frames = []
            self._active = True

            def cb(indata, _frames, _time_info, status):
                if status:
                    print(f"yap: audio status {status}", file=sys.stderr)
                if self._active:
                    self._frames.append(indata.copy())

            self._stream = sd.InputStream(
                device=self.mic_idx, samplerate=self.mic_rate,
                channels=1, dtype="float32", callback=cb,
            )
            self._stream.start()

    def stop(self) -> np.ndarray | None:
        with self._lock:
            if not self._active:
                return None
            self._active = False
            stream, self._stream = self._stream, None
            frames = self._frames
            self._frames = []
        if stream is not None:
            try:
                stream.stop(); stream.close()
            except Exception:
                pass
        if not frames:
            return None
        audio = np.concatenate(frames).flatten().astype(np.float32)
        return resample_to_16k(audio, self.mic_rate)


# --- ASR model -------------------------------------------------------------

_asr_lock = threading.Lock()


class ParakeetASR:
    """Wrap nemo_toolkit[asr] Parakeet-TDT. Accepts 16 kHz float32 numpy arrays."""

    def __init__(self, model_name: str, device: str = "cpu"):
        t0 = time.time()
        print(f"yap: loading {model_name} on {device}...", flush=True)
        import nemo.collections.asr as nemo_asr  # heavy import, deferred
        import torch

        # map_location at load-time avoids a transient CUDA allocation when we
        # ultimately want CPU. (NeMo otherwise defaults to cuda when available.)
        self.model = nemo_asr.models.ASRModel.from_pretrained(
            model_name, map_location=device,
        )
        self.model = self.model.to(device)
        self.model.eval()
        load_ms = (time.time() - t0) * 1000
        print(f"yap: loaded in {load_ms:.0f} ms; warming...", flush=True)

        # Warm with 0.5 s of silence so first real utterance hits steady-state
        # (JITs CUDA kernels on gpu; primes OpenMP thread pool + mkldnn on cpu).
        silence = np.zeros(int(0.5 * TARGET_RATE), dtype=np.float32)
        w0 = time.time()
        self.transcribe(silence)
        print(f"yap: warmup {((time.time() - w0) * 1000):.0f} ms", flush=True)

    def transcribe(self, audio_16k_f32: np.ndarray) -> str:
        # Serialize all inference: dictation and meeting chunks must not run
        # through the model concurrently.
        with _asr_lock:
            return self._transcribe_locked(audio_16k_f32)

    def _transcribe_locked(self, audio_16k_f32: np.ndarray) -> str:
        # NeMo ≥1.18 accepts a list of numpy arrays directly via positional arg.
        out = self.model.transcribe([audio_16k_f32], batch_size=1, verbose=False)
        # Some versions return (hyps, all_hyp); normalise.
        if isinstance(out, tuple):
            out = out[0]
        if not out:
            return ""
        first = out[0]
        if hasattr(first, "text"):
            return (first.text or "").strip()
        return str(first).strip()


# NeMo-era HF ids -> onnx-asr registry names, so a config that predates the
# engine switch keeps working untouched.
_ONNX_MODEL_ALIASES = {
    "nvidia/parakeet-tdt-0.6b-v2": "nemo-parakeet-tdt-0.6b-v2",
    "nvidia/parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3",
}


def onnx_model_name(model: str) -> str:
    return _ONNX_MODEL_ALIASES.get(model, model)


class OnnxParakeetASR:
    """Parakeet via onnx-asr + onnxruntime (int8). Same seam as ParakeetASR:
    16 kHz float32 ndarray in, text out, all inference behind _asr_lock.

    Chosen over the NeMo stack after measuring both on this machine
    (2026-07-24, same real 14.8 s clip): venv 181 MB vs 6.0 GB, model 631 MB
    vs ~2.4 GB, load 1.4 s vs 6.8 s, peak RSS 1.5 GB vs 5.8 GB, inference
    871 ms vs 401 ms (both ≫ realtime; imperceptible for dictation), transcripts
    near-identical. `device` is accepted for signature parity but ignored —
    this backend is CPU (the [cpu] extra); GPU stays a NeMo-engine thing."""

    def __init__(self, model_name: str, device: str = "cpu"):
        t0 = time.time()
        name = onnx_model_name(model_name)
        print(f"yap: loading {name} (onnx int8, cpu)...", flush=True)
        import onnx_asr  # deferred: keep the CLI fast path clean
        self.model = onnx_asr.load_model(name, quantization="int8")
        print(f"yap: loaded in {((time.time() - t0) * 1000):.0f} ms; warming...", flush=True)
        silence = np.zeros(int(0.5 * TARGET_RATE), dtype=np.float32)
        w0 = time.time()
        self.transcribe(silence)
        print(f"yap: warmup {((time.time() - w0) * 1000):.0f} ms", flush=True)

    def transcribe(self, audio_16k_f32: np.ndarray) -> str:
        with _asr_lock:
            text = self.model.recognize(audio_16k_f32, sample_rate=TARGET_RATE)
            return (text or "").strip()


def make_asr(cfg: dict):
    """Engine factory. "onnx" is the default; "nemo" remains for A/B and for
    the cuda device path (requires nemo_toolkit[asr] in the venv)."""
    if cfg["engine"] == "nemo":
        return ParakeetASR(cfg["model"], device=cfg["device"])
    return OnnxParakeetASR(cfg["model"], device=cfg["device"])


# --- Transcript post-processing --------------------------------------------

# Parakeet hallucinates short backchannels during silence and often appends
# "Thank you." / "Thanks." (training-data artifact from narration corpora).
# Ported from ~/tools/blurt/blurt.py. Edges only — mid-utterance content is
# never touched.
_BACKCHANNEL = r"(?:mm+-?h+m+|uh-?huh|ah-?ha|aha|uh|um|ah)"
_TRAIL_THANKS = r"thank(?:s|\s+you)(?:\s+(?:very|so)\s+much)?(?:\s+for\s+(?:watching|listening))?"
# \b anchors deviate from blurt: without them "um"/"ah" match word prefixes
# ("umbrella" -> "brella", "ahead" -> "ead").
_CLEAN_LEAD = re.compile(rf"^(?:\s*{_BACKCHANNEL}\b[\.,!?]?\s*)+", re.IGNORECASE)
_CLEAN_TRAIL = re.compile(
    rf"(?:\s*\b(?:{_BACKCHANNEL}|{_TRAIL_THANKS})\b[\.,!?]?\s*)+$",
    re.IGNORECASE,
)


def cleanup(text: str) -> str:
    if not text:
        return ""
    text = _CLEAN_LEAD.sub("", text)
    text = _CLEAN_TRAIL.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# --- Meeting recorder ------------------------------------------------------

def _fmt_hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def meeting_paths(start_dt: datetime, directory: Path = MEETING_DIR) -> tuple[Path, Path]:
    """Return (txt_path, wav_path) sharing a timestamped stem.

    Disambiguates with -2, -3, … if either file already exists, so two
    recordings in the same minute never clobber each other.
    """
    base = f"{start_dt.strftime('%Y-%m-%d-%H-%M')}-meeting"
    candidate, n = base, 2
    while (directory / f"{candidate}.txt").exists() or (directory / f"{candidate}.wav").exists():
        candidate, n = f"{base}-{n}", n + 1
    return directory / f"{candidate}.txt", directory / f"{candidate}.wav"


def _wav_header(sample_rate: int, data_bytes: int) -> bytes:
    """44-byte PCM16 mono WAV header. Written by hand (not the wave module) so
    the length fields can be re-patched while recording — a kill -9 then loses
    at most one chunk's worth of header accounting instead of leaving the
    0-length header wave.Wave_write only fixes up on close()."""
    return (
        b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
        + b"data" + struct.pack("<I", data_bytes)
    )


class MeetingRecorder:
    """Long-form capture from the mic → chunked live transcript.

    Capture runs on the sounddevice callback thread (blocks pushed to a queue);
    a worker thread streams them to the WAV as int16 and every MEETING_CHUNK_SEC
    of audio runs resample → VAD → ASR → cleanup, appending "[hh:mm:ss] text"
    lines to the .txt with a flush per write. Both files grow incrementally so a
    crash mid-meeting leaves a playable WAV and a partial transcript.
    """

    def __init__(self, asr: ParakeetASR):
        self._asr = asr
        self._state_lock = threading.Lock()
        self._active = threading.Event()
        self._stop_evt = threading.Event()
        self._queue: queue.Queue[np.ndarray] = queue.Queue()
        self._stream: sd.InputStream | None = None
        self._worker: threading.Thread | None = None
        self._wav_file = None
        self._wav_bytes = 0
        self.txt_path: Path | None = None
        self.wav_path: Path | None = None
        self.started_at: float | None = None  # epoch, for the CLI status surface
        self._rate = 0
        self._silence_rms = 0.01
        self._chunk: list[np.ndarray] = []
        self._chunk_samples = 0
        self._done_samples = 0  # samples already attributed to earlier chunks
        self._start_mono = 0.0
        self._done = True

    def is_active(self) -> bool:
        return self._active.is_set()

    def elapsed(self) -> float:
        return time.monotonic() - self._start_mono if self.is_active() else 0.0

    def start(self, mic_idx: int | None, mic_rate: int, silence_rms: float) -> bool:
        """Open outputs + stream and begin recording. False on failure (no state left)."""
        if self.is_active():
            return False
        try:
            MEETING_DIR.mkdir(parents=True, exist_ok=True)
            start_dt = datetime.now()
            self.txt_path, self.wav_path = meeting_paths(start_dt)
            self.txt_path.write_text(f"Meeting — {start_dt.strftime('%Y-%m-%d %H:%M')}\n\n")
            self._wav_file = open(self.wav_path, "wb")
            self._wav_bytes = 0
            self._wav_file.write(_wav_header(mic_rate, 0))
            self._rate = mic_rate
            self._silence_rms = silence_rms
            self._stop_evt.clear()
            self._done = False
            self._chunk, self._chunk_samples, self._done_samples = [], 0, 0
            self._queue = queue.Queue()
            self._stream = sd.InputStream(
                device=mic_idx, samplerate=mic_rate, channels=1, dtype="float32",
                callback=self._cb,
            )
            self._stream.start()
        except Exception as e:
            print(f"yap: meeting start failed: {e}", file=sys.stderr)
            self._close_outputs()
            self._done = True
            return False
        self._start_mono = time.monotonic()
        self.started_at = time.time()
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        self._active.set()
        print(f"yap: meeting recording -> {self.txt_path}", flush=True)
        return True

    def _cb(self, indata, _frames, _time_info, status):
        if status:
            print(f"yap: meeting audio status: {status}", file=sys.stderr)
        self._queue.put(indata.copy().reshape(-1))

    def _run(self) -> None:
        chunk_target = int(MEETING_CHUNK_SEC * self._rate)
        while True:
            try:
                block = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._stop_evt.is_set():
                    break
                continue
            try:
                pcm = (np.clip(block, -1.0, 1.0) * 32767.0).astype("<i2")
                self._wav_file.write(pcm.tobytes())
                self._wav_bytes += pcm.nbytes
            except Exception as e:
                print(f"yap: meeting wav write: {e}", file=sys.stderr)
            self._chunk.append(block)
            self._chunk_samples += len(block)
            if self._chunk_samples >= chunk_target:
                self._flush_chunk()
        self._flush_chunk()

    def _patch_wav_header(self) -> None:
        try:
            f = self._wav_file
            f.flush()
            pos = f.tell()
            f.seek(0)
            f.write(_wav_header(self._rate, self._wav_bytes))
            f.seek(pos)
        except Exception as e:
            print(f"yap: meeting wav header patch: {e}", file=sys.stderr)

    def _flush_chunk(self) -> None:
        if self._chunk_samples == 0:
            return
        audio = np.concatenate(self._chunk)
        self._chunk, self._chunk_samples = [], 0
        stamp = _fmt_hms(self._done_samples / self._rate)
        self._done_samples += len(audio)
        self._patch_wav_header()  # every ~30 s, so a crash loses ≤1 chunk of header accounting
        audio16 = resample_to_16k(audio.astype(np.float32, copy=False), self._rate)
        if buffer_peak_rms(audio16, TARGET_RATE) < self._silence_rms:
            return
        try:
            text = cleanup(self._asr.transcribe(audio16))
        except Exception as e:
            # One bad chunk must not end the meeting; the WAV still has the audio.
            print(f"yap: meeting chunk transcribe: {e}", file=sys.stderr)
            return
        if text:
            try:
                with open(self.txt_path, "a") as f:
                    f.write(f"[{stamp}] {text}\n")
            except Exception as e:
                print(f"yap: meeting txt write: {e}", file=sys.stderr)

    def stop(self) -> Path | None:
        """Finalize: stop capture, drain + transcribe the tail, close files,
        open the transcript. Idempotent."""
        with self._state_lock:
            if self._done:
                return None
            self._done = True
        elapsed = time.monotonic() - self._start_mono
        self._stop_evt.set()
        if self._stream is not None:
            try:
                self._stream.stop(); self._stream.close()
            except Exception as e:
                print(f"yap: meeting stream close: {e}", file=sys.stderr)
            self._stream = None
        if self._worker is not None:
            self._worker.join(timeout=120.0)
            self._worker = None
        self._close_outputs()
        txt_path = self.txt_path
        try:
            with open(txt_path, "a") as f:
                f.write(f"\n— ended {datetime.now().strftime('%H:%M')}, "
                        f"duration {_fmt_hms(elapsed)} —\n")
        except Exception as e:
            print(f"yap: meeting footer write: {e}", file=sys.stderr)
        self._active.clear()
        print(f"yap: meeting saved -> {txt_path}", flush=True)
        try:
            subprocess.Popen(["xdg-open", str(txt_path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
        return txt_path

    def _close_outputs(self) -> None:
        if self._wav_file is not None:
            self._patch_wav_header()
            try:
                self._wav_file.close()
            except Exception:
                pass
            self._wav_file = None


# --- Hotkey loop (evdev) ---------------------------------------------------

def _enumerate_keyboards() -> list[evdev.InputDevice]:
    keyboards: list[evdev.InputDevice] = []
    for path in evdev.list_devices():
        try:
            d = evdev.InputDevice(path)
        except (PermissionError, OSError):
            continue
        caps = d.capabilities().get(ecodes.EV_KEY, [])
        # A "real" keyboard has at least letters + Enter; skips mice/gamepads.
        if ecodes.KEY_A in caps and ecodes.KEY_ENTER in caps:
            keyboards.append(d)
        else:
            d.close()
    return keyboards


# Monotonic time of the last successful paste. Module-level on purpose: it must
# survive run_daemon()'s SIGHUP reload loop, and last-writer-wins across the
# daemon transcription threads is acceptable for a 15 s heuristic.
_last_paste_ts: float | None = None


def needs_continuation_space(text: str, now: float, last_ts: float | None) -> bool:
    """Joining space between back-to-back dictations, so two utterances into the
    same field don't run together as 'Hello.How are you?'. Only when the new
    transcript starts with a letter/digit — punctuation starts are deliberate."""
    if last_ts is None or now - last_ts > CONTINUATION_SEC:
        return False
    return bool(text) and text[0].isalnum()


def _transcribe_and_paste(audio: np.ndarray, asr: ParakeetASR, session: str) -> None:
    global _last_paste_ts
    t0 = time.time()
    try:
        text = asr.transcribe(audio)
    except Exception as e:
        print(f"yap: transcription error: {e}", file=sys.stderr)
        return
    infer_ms = (time.time() - t0) * 1000
    dur_ms = len(audio) / TARGET_RATE * 1000
    if not text:
        print(f"yap: [{infer_ms:.0f} ms / {dur_ms:.0f} ms audio] (no speech)")
        return
    cleaned = cleanup(text)
    if cleaned != text:
        if not cleaned:
            print(f"yap: [{infer_ms:.0f} ms / {dur_ms:.0f} ms audio] "
                  f"dropped {text!r} (all hallucination)")
            return
        print(f"yap: cleaned {text!r} -> {cleaned!r}")
        text = cleaned
    print(f"yap: [{infer_ms:.0f} ms / {dur_ms:.0f} ms audio] {text}")
    if needs_continuation_space(text, time.monotonic(), _last_paste_ts):
        text = " " + text
    p0 = time.time()
    paste_text(session, text)
    _last_paste_ts = time.monotonic()
    paste_ms = (time.time() - p0) * 1000
    print(f"yap: paste {paste_ms:.0f} ms")


def hotkey_code_map(hotkeys: dict) -> dict[int, str]:
    """evdev keycode → action name. Unknown dictate key is fatal (the daemon
    is useless without it); unknown keys on other actions warn and unbind."""
    code_map: dict[int, str] = {}
    for action in HOTKEY_ACTIONS:
        name = hotkeys.get(action)
        if name is None:
            continue
        code = getattr(ecodes, name, None)
        if code is None:
            if action == "dictate":
                print(f"yap: unknown hotkey {name!r}", file=sys.stderr)
                sys.exit(2)
            print(f"yap: unknown {action} hotkey {name!r}; unbound", file=sys.stderr)
            continue
        code_map[code] = action
    return code_map


def hotkey_loop(hotkeys: dict, recorder: Recorder, asr: ParakeetASR,
                session: str, silence_rms: float, cues: SoundCues,
                meeting: MeetingRecorder, meeting_toggle: threading.Event,
                stop_event: threading.Event,
                reload_event: threading.Event) -> None:
    code_map = hotkey_code_map(hotkeys)

    # Tracked by path so we can cheaply diff against a fresh enumeration.
    watched: dict[str, evdev.InputDevice] = {}
    sel = selectors.DefaultSelector()

    def _register(d: evdev.InputDevice) -> None:
        watched[d.path] = d
        sel.register(d, selectors.EVENT_READ)

    def _drop(dev: evdev.InputDevice, reason: str = "") -> None:
        try: sel.unregister(dev)
        except (KeyError, ValueError): pass
        watched.pop(dev.path, None)
        try: dev.close()
        except Exception: pass
        if reason:
            print(f"yap: dropped {dev.path} ({reason})", file=sys.stderr)

    for d in _enumerate_keyboards():
        _register(d)
    if not watched:
        print(
            "yap: no readable keyboard devices found on /dev/input.\n"
            "     Add yourself to the 'input' group:\n"
            "       sudo usermod -aG input $USER && newgrp input\n"
            "     (or log out and back in).",
            file=sys.stderr,
        )
        sys.exit(2)

    bindings = ", ".join(f"{hotkeys[a]}={a}" for a in HOTKEY_ACTIONS if hotkeys.get(a))
    print(
        f"yap: watching {len(watched)} keyboard device(s); {bindings}. "
        f"SIGHUP to reload, Ctrl+C to quit.",
        flush=True,
    )

    # Re-scan /dev/input periodically so keyboards that come back (tri-mode
    # BT kb switching between machines, USB unplug/replug) get re-registered
    # without a manual reload. Cheap path: listdir (~μs) and only InputDevice()
    # paths we don't already have open. Full enumeration of ~28 event nodes
    # costs ~500 ms due to per-device ioctls, so never do it twice.
    rescan_interval = 2.0
    last_scan = time.monotonic()

    pressed = False
    try:
        while not stop_event.is_set() and not reload_event.is_set():
            if meeting_toggle.is_set():
                meeting_toggle.clear()
                if meeting.is_active():
                    meeting.stop()
                    cues.play_stop()
                elif pressed:
                    print("yap: can't start meeting while dictating", flush=True)
                elif meeting.start(recorder.mic_idx, recorder.mic_rate, silence_rms):
                    cues.play_start()
                write_status()
            now = time.monotonic()
            if now - last_scan >= rescan_interval:
                last_scan = now
                # Cheap diff: evdev.list_devices() is a readdir of /dev/input,
                # so the hot path when nothing changed is ~μs.
                new_paths = [p for p in evdev.list_devices() if p not in watched]
                for path in new_paths:
                    try:
                        d = evdev.InputDevice(path)
                    except (PermissionError, OSError):
                        continue
                    caps = d.capabilities().get(ecodes.EV_KEY, [])
                    if ecodes.KEY_A in caps and ecodes.KEY_ENTER in caps:
                        _register(d)
                        print(f"yap: picked up {d.path} ({d.name})", flush=True)
                    else:
                        d.close()
            for key, _ in sel.select(timeout=0.2):
                dev: evdev.InputDevice = key.fileobj  # type: ignore[assignment]
                try:
                    events = list(dev.read())
                except BlockingIOError:
                    continue
                except OSError as e:
                    # Device vanished (USB unplug, BT sleep, laptop lid): drop it.
                    _drop(dev, str(e))
                    continue
                for ev in events:
                    if ev.type != ecodes.EV_KEY:
                        continue
                    action = code_map.get(ev.code)
                    if action is None:
                        continue
                    if action == "meeting":
                        # Tap action: fire on key-up so a hold can't retrigger
                        # via autorepeat. Reuses the SIGUSR1 toggle path (cues,
                        # status file, mutual exclusion all live there).
                        if ev.value == 0:
                            meeting_toggle.set()
                        continue
                    # action == "dictate": press-and-hold.
                    if ev.value == 1 and not pressed:
                        if meeting.is_active():
                            # Shared mic: one InputStream per device.
                            print("yap: dictation disabled during meeting", flush=True)
                            continue
                        pressed = True
                        recorder.start()
                        cues.play_start()
                        STATUS["dictating"] = True
                        write_status()
                    elif ev.value == 0 and pressed:
                        pressed = False
                        audio = recorder.stop()
                        cues.play_stop()
                        STATUS["dictating"] = False
                        write_status()
                        if audio is None or len(audio) < int(MIN_UTTERANCE_SEC * TARGET_RATE):
                            print("yap: (too short)")
                            continue
                        # Peak-windowed RMS VAD: skip silent buffers entirely so Parakeet
                        # doesn't hallucinate filler tokens ("Uh", "Thanks", etc.). Uses the
                        # loudest 100 ms window rather than mean-over-buffer so a short word
                        # after a thinking pause isn't averaged into silence.
                        rms = buffer_peak_rms(audio, TARGET_RATE)
                        if rms < silence_rms:
                            print(f"yap: (silence peak-rms={rms:.4f} < {silence_rms:.4f})")
                            continue
                        threading.Thread(
                            target=_transcribe_and_paste,
                            args=(audio, asr, session),
                            daemon=True,
                        ).start()
                    # ev.value == 2 is autorepeat; ignore.
    finally:
        # If the hotkey was held when we were asked to reload/quit, make sure
        # the audio stream is torn down so we can reopen it cleanly.
        if pressed:
            recorder.stop()
            STATUS["dictating"] = False
            write_status()
        for d in list(watched.values()):
            try: d.close()
            except Exception: pass


# --- CLI subcommands -------------------------------------------------------

def cmd_devices() -> int:
    """List input-capable audio devices so the user can pick a substring for `yap mic`."""
    devices = sd.query_devices()
    default_in = sd.default.device[0]
    print(f"{'idx':>4} {'rate':>7}  name")
    for i, d in enumerate(devices):
        if d["max_input_channels"] <= 0:
            continue
        tag = "  *" if i == default_in else "   "
        print(f"{i:>4} {int(d['default_samplerate']):>7}{tag}{d['name']}")
    print("\n* = current system default input.")
    return 0


def cmd_mic(args: list[str]) -> int:
    cfg = load_config()
    if not args:
        print(cfg["microphone"] if cfg["microphone"] is not None else "(default)")
        return 0
    name = " ".join(args).strip()
    cfg["microphone"] = name or None
    save_config(cfg)
    idx, rate, matched = find_mic(cfg["microphone"])
    print(f"yap: microphone = {cfg['microphone']!r}  (matches [{idx}] {matched} @ {rate} Hz)")
    _hint_reload()
    return 0


def cmd_hotkey(args: list[str]) -> int:
    cfg = load_config()
    if not args:
        for action in HOTKEY_ACTIONS:
            print(f"{action:<8} {cfg['hotkeys'][action] or '(unbound)'}")
        return 0
    # `yap hotkey KEY_F13` keeps meaning the dictate action (pre-map compat);
    # `yap hotkey meeting F14` / `yap hotkey meeting none` is the general form.
    if args[0] in HOTKEY_ACTIONS:
        action, key_arg = args[0], args[1] if len(args) > 1 else None
    else:
        action, key_arg = "dictate", args[0]
    if key_arg is None:
        print(cfg["hotkeys"][action] or "(unbound)")
        return 0
    if key_arg.lower() in ("none", "null", "off"):
        if action == "dictate":
            print("yap: the dictate hotkey cannot be unbound", file=sys.stderr)
            return 2
        cfg["hotkeys"][action] = None
        save_config(cfg)
        print(f"yap: {action} hotkey unbound")
        _hint_reload()
        return 0
    key = key_arg.upper()
    if not key.startswith("KEY_"):
        key = "KEY_" + key
    if not hasattr(ecodes, key):
        print(f"yap: unknown hotkey {key!r}", file=sys.stderr)
        print("yap: list candidates with:  "
              "python -c 'from evdev import ecodes; "
              "print(\"\\n\".join(n for n in dir(ecodes) if n.startswith(\"KEY_\")))'",
              file=sys.stderr)
        return 2
    for other in HOTKEY_ACTIONS:
        if other != action and cfg["hotkeys"].get(other) == key:
            print(f"yap: {key} is already bound to {other!r} — unbind it first",
                  file=sys.stderr)
            return 2
    cfg["hotkeys"][action] = key
    save_config(cfg)
    print(f"yap: {action} hotkey = {key}")
    _hint_reload()
    return 0


def cmd_logs(args: list[str]) -> int:
    cmd = ["journalctl", "--user", "-u", "yap"]
    cmd += args if args else ["-n", "200", "-f"]
    os.execvp("journalctl", cmd)


def cmd_restart(_args: list[str]) -> int:
    os.execvp("systemctl", ["systemctl", "--user", "restart", "yap"])


def cmd_meeting(args: list[str]) -> int:
    sub = args[0] if args else "toggle"
    if sub not in ("toggle", "status"):
        print(f"yap: unknown meeting subcommand {sub!r} (use: yap meeting [toggle|status])",
              file=sys.stderr)
        return 2
    st = read_status()
    if st is None:
        print("yap: no running daemon — start it with `systemctl --user start yap`",
              file=sys.stderr)
        return 1

    if sub == "status":
        if st.get("meeting_active"):
            print(f"meeting recording for {_fmt_hms(time.time() - st['meeting_started_at'])}")
            print(f"  wav: {st['wav_path']}")
            print(f"  txt: {st['txt_path']}")
        else:
            print("no meeting recording")
        return 0

    was_active = bool(st.get("meeting_active"))
    if was_active:
        print("stopping meeting…")
    os.kill(st["pid"], signal.SIGUSR1)
    # The daemon's hotkey loop notices the signal within ~0.2 s; stopping also
    # transcribes the final partial chunk, so give it a few seconds.
    deadline = time.time() + 10.0
    while time.time() < deadline:
        st = read_status()
        if st is not None and bool(st.get("meeting_active")) != was_active:
            if st["meeting_active"]:
                print("started recording ->")
                print(f"  wav: {st['wav_path']}")
                print(f"  txt: {st['txt_path']}")
            else:
                print("stopped — transcript should open shortly")
            return 0
        time.sleep(0.1)
    print("yap: signal sent but daemon state didn't change — check `yap logs`",
          file=sys.stderr)
    return 1


def cmd_channel(args: list[str]) -> int:
    cfg = load_config()
    if not args:
        print(cfg["update_channel"])
        return 0
    ch = args[0].lower()
    if ch not in UPDATE_CHANNELS:
        print(f"yap: unknown channel {ch!r} (use: {' | '.join(UPDATE_CHANNELS)})",
              file=sys.stderr)
        return 2
    cfg["update_channel"] = ch
    save_config(cfg)
    print(f"yap: update channel = {ch} — see what it offers with `yap update --check`")
    return 0


def cmd_version(_args: list[str]) -> int:
    print(f"yap {current_version()} · {load_config()['update_channel']}")
    return 0


def cmd_status(_args: list[str]) -> int:
    st = read_status()
    if st is None:
        print("yap: no running daemon — start it with `systemctl --user start yap`",
              file=sys.stderr)
        return 1
    channel = f" · {st['channel']}" if st.get("channel") else ""
    print(f"daemon     pid {st['pid']} · {st.get('version', '?')}{channel}")
    print(f"mic        {st.get('mic') or 'default'}")
    hotkeys = st.get("hotkeys") or {}
    print("hotkeys    " + "  ".join(
        f"{a}={hotkeys.get(a) or '(unbound)'}" for a in HOTKEY_ACTIONS))
    print(f"dictating  {'yes' if st.get('dictating') else 'no'}")
    if st.get("meeting_active"):
        print(f"meeting    recording for {_fmt_hms(time.time() - st['meeting_started_at'])}")
        print(f"           txt: {st['txt_path']}")
    else:
        print("meeting    not recording")
    upd = st.get("update")
    if upd and upd.get("status") == "update_available":
        print(f"update     {upd.get('version', '?')} available "
              f"({upd.get('behind', '?')} behind) — run `yap update`")
    return 0


def cmd_help(_args: list[str]) -> int:
    print(
        "yap — push-to-talk dictation daemon\n"
        "\n"
        "Usage:\n"
        "  yap                      run the daemon (use this under systemd)\n"
        "  yap devices              list input-capable audio devices\n"
        "  yap mic [SUBSTRING]      show or set microphone (empty = system default)\n"
        "  yap hotkey [ACTION] [KEY|none]   show/set per-action hotkeys\n"
        "                           actions: dictate (hold), meeting (tap toggle)\n"
        "                           `yap hotkey F13` sets dictate (shorthand)\n"
        "  yap status               daemon/mic/hotkeys/dictating/meeting at a glance\n"
        "  yap version              running version + update channel (bark/growl)\n"
        "  yap update [--check]     update to the channel's release (--check: report only)\n"
        "  yap channel [bark|growl] show or switch the update channel\n"
        "  yap meeting [toggle]     start/stop a meeting recording on the running daemon\n"
        "  yap meeting status       is a meeting recording? elapsed time + file paths\n"
        "  yap logs [journalctl-args]   follow the systemd user unit journal\n"
        "  yap restart              systemctl --user restart yap\n"
        "  yap help                 this message\n"
        "\n"
        f"Config: {CONFIG_PATH}\n"
        "Reload without restarting the model:  systemctl --user reload yap  "
        "(or `kill -HUP <pid>`)\n"
    )
    return 0


def _hint_reload() -> None:
    if _systemd_unit_active():
        print("yap: run `systemctl --user reload yap` to apply without restarting the model.")
    else:
        print("yap: send SIGHUP to the running daemon to apply (or just restart it).")


def _systemd_unit_active() -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", "yap"],
            capture_output=True, text=True, timeout=0.5,
        )
        return r.stdout.strip() == "active"
    except Exception:
        return False


# --- Daemon ----------------------------------------------------------------

def run_daemon(_args: list[str]) -> int:
    session = detect_session()
    required_tools = ("ydotool",) if session == "wayland" else ("xdotool",)
    missing = [t for t in required_tools if not shutil.which(t)]
    if missing:
        print(f"yap: missing required tools: {' '.join(missing)}", file=sys.stderr)
        return 2

    print(f"yap: session={session} config={CONFIG_PATH}", flush=True)

    # Model is loaded exactly once; SIGHUP reload re-reads mic + hotkey only.
    # Changing `engine`, `model`, or `device` in the config requires a full restart.
    cfg = load_config()
    if cfg["device"] not in ("cpu", "cuda"):
        print(f"yap: invalid device {cfg['device']!r}; use 'cpu' or 'cuda'", file=sys.stderr)
        return 2
    if cfg["engine"] == "onnx" and cfg["device"] == "cuda":
        print("yap: engine 'onnx' is cpu-only; set \"engine\": \"nemo\" for cuda",
              file=sys.stderr)
    asr = make_asr(cfg)

    stop_event = threading.Event()
    reload_event = threading.Event()
    meeting_toggle = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    signal.signal(signal.SIGHUP, lambda *_: reload_event.set())
    signal.signal(signal.SIGUSR1, lambda *_: meeting_toggle.set())

    # One MeetingRecorder for the daemon's lifetime: an active meeting keeps
    # running across SIGHUP reloads (it owns its InputStream on the device it
    # started with; only dictation state is rebuilt per reload cycle).
    meeting = MeetingRecorder(asr)
    STATUS["meeting"] = meeting
    write_status()
    threading.Thread(target=_startup_update_check,
                     args=(cfg["update_channel"],), daemon=True).start()

    while not stop_event.is_set():
        cfg = load_config()
        mic_idx, mic_rate, mic_name = find_mic(cfg["microphone"])
        print(f"yap: mic [{mic_idx}] {mic_name} @ {mic_rate} Hz", flush=True)
        recorder = Recorder(mic_idx, mic_rate)
        cues = SoundCues(cfg)
        STATUS["mic"], STATUS["hotkeys"] = mic_name, cfg["hotkeys"]
        STATUS["channel"] = cfg["update_channel"]
        try:
            # Published for the tray's mic picker: enumerating in-process costs
            # ~μs here, vs ~2.6 s of venv-python import CPU per `yap devices`
            # subprocess (which melted the tray at 2 calls/30 s).
            STATUS["devices"] = [d["name"] for d in sd.query_devices()
                                 if d["max_input_channels"] > 0]
        except Exception:
            STATUS["devices"] = None
        write_status()
        hotkey_loop(cfg["hotkeys"], recorder, asr, session,
                    float(cfg["silence_rms"]), cues, meeting, meeting_toggle,
                    stop_event, reload_event)
        if reload_event.is_set():
            reload_event.clear()
            print("yap: SIGHUP — reloading config", flush=True)
    if meeting.is_active():
        # SIGTERM mid-meeting (systemctl stop/restart): finalize the transcript.
        meeting.stop()
    clear_status()
    return 0


# --- Entry point -----------------------------------------------------------

_COMMANDS = {
    "devices": lambda a: cmd_devices(),
    "mic": cmd_mic,
    "hotkey": cmd_hotkey,
    "meeting": cmd_meeting,
    "status": cmd_status,
    "version": cmd_version,
    "--version": cmd_version,
    "update": cmd_update,
    "channel": cmd_channel,
    "logs": cmd_logs,
    "restart": cmd_restart,
    "help": cmd_help,
    "-h": cmd_help,
    "--help": cmd_help,
}


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        sys.exit(run_daemon(argv))
    cmd, rest = argv[0], argv[1:]
    handler = _COMMANDS.get(cmd)
    if handler is None:
        print(f"yap: unknown command {cmd!r}. Try `yap help`.", file=sys.stderr)
        sys.exit(2)
    sys.exit(handler(rest) or 0)


if __name__ == "__main__":
    main()
