"""Stub the audio/input hardware modules before importing yap.

yap.py imports sounddevice and evdev at module top. Tests only exercise pure
logic, so lightweight stubs go into sys.modules first — this also makes the
suite runnable under pythons where the real modules are broken or absent
(anaconda's sounddevice can't load libportaudio; evdev isn't installed there).
"""
import sys
import types
from pathlib import Path

sd = types.ModuleType("sounddevice")


class _NoAudioInTests:
    def __init__(self, *args, **kwargs):
        raise AssertionError("tests must not open audio streams")


class _Default:
    device = (None, None)


sd.InputStream = _NoAudioInTests
sd.query_devices = lambda *a, **k: []
sd.default = _Default()
sys.modules["sounddevice"] = sd

ecodes = types.ModuleType("evdev.ecodes")
ecodes.EV_KEY = 1
ecodes.KEY_A = 30
ecodes.KEY_ENTER = 28
ecodes.KEY_RIGHTCTRL = 97
ecodes.KEY_F13 = 183
ecodes.KEY_F14 = 184

evdev = types.ModuleType("evdev")
evdev.ecodes = ecodes
evdev.InputDevice = _NoAudioInTests
evdev.list_devices = lambda: []
sys.modules["evdev"] = evdev
sys.modules["evdev.ecodes"] = ecodes

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
