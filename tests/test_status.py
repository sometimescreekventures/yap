import json
import os

import yap


def _point_status_at(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return tmp_path / "yap" / "status.json"


def test_write_read_roundtrip(tmp_path, monkeypatch):
    path = _point_status_at(tmp_path, monkeypatch)
    monkeypatch.setitem(yap.STATUS, "mic", "Yeti X")
    monkeypatch.setitem(yap.STATUS, "hotkeys", {"dictate": "KEY_RIGHTCTRL", "meeting": None})
    monkeypatch.setitem(yap.STATUS, "dictating", True)
    yap.write_status()
    st = yap.read_status()  # our own live pid passes the liveness probe
    assert st is not None
    assert st["pid"] == os.getpid()
    assert st["mic"] == "Yeti X"
    assert st["dictating"] is True
    assert st["meeting_active"] is False
    assert st["version"]  # non-empty: tag or short SHA or "unknown"
    assert path.exists()


def test_read_status_rejects_dead_pid(tmp_path, monkeypatch):
    path = _point_status_at(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True)
    # PIDs are recycled from low numbers; 2**22 exceeds default pid_max.
    path.write_text(json.dumps({"pid": 2 ** 22 + 1, "meeting_active": False}))
    assert yap.read_status() is None


def test_read_status_rejects_corrupt_file(tmp_path, monkeypatch):
    path = _point_status_at(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert yap.read_status() is None


def test_clear_status(tmp_path, monkeypatch):
    path = _point_status_at(tmp_path, monkeypatch)
    yap.write_status()
    assert path.exists()
    yap.clear_status()
    assert not path.exists()


def test_current_version_returns_something():
    v = yap.current_version()
    assert isinstance(v, str) and v
