import yap


def test_defaults():
    hotkeys, warnings = yap.merge_hotkeys(None, None)
    assert hotkeys == {"dictate": "KEY_RIGHTCTRL", "meeting": None}
    assert warnings == []


def test_legacy_flat_hotkey_becomes_dictate():
    hotkeys, warnings = yap.merge_hotkeys(None, "KEY_F13")
    assert hotkeys["dictate"] == "KEY_F13"
    assert warnings == []


def test_explicit_map_wins_over_legacy():
    hotkeys, _ = yap.merge_hotkeys({"dictate": "KEY_F14"}, "KEY_F13")
    assert hotkeys["dictate"] == "KEY_F14"


def test_legacy_fills_dictate_when_map_only_sets_meeting():
    hotkeys, _ = yap.merge_hotkeys({"meeting": "KEY_F14"}, "KEY_F13")
    assert hotkeys == {"dictate": "KEY_F13", "meeting": "KEY_F14"}


def test_unknown_action_dropped_with_warning():
    hotkeys, warnings = yap.merge_hotkeys({"teleport": "KEY_F13"}, None)
    assert "teleport" not in hotkeys
    assert any("teleport" in w for w in warnings)


def test_collision_unbinds_non_dictate_action():
    hotkeys, warnings = yap.merge_hotkeys(
        {"dictate": "KEY_F13", "meeting": "KEY_F13"}, None)
    assert hotkeys["dictate"] == "KEY_F13"
    assert hotkeys["meeting"] is None
    assert any("collision" in w for w in warnings)


def test_code_map_resolution():
    code_map = yap.hotkey_code_map({"dictate": "KEY_RIGHTCTRL", "meeting": "KEY_F13"})
    assert code_map == {97: "dictate", 183: "meeting"}


def test_code_map_unknown_meeting_key_unbinds(capsys):
    code_map = yap.hotkey_code_map({"dictate": "KEY_RIGHTCTRL", "meeting": "KEY_BOGUS"})
    assert code_map == {97: "dictate"}
    assert "unbound" in capsys.readouterr().err


def test_load_config_migrates_legacy_file(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"hotkey": "KEY_F13", "silence_rms": 0.02}')
    monkeypatch.setattr(yap, "CONFIG_PATH", cfg_path)
    cfg = yap.load_config()
    assert cfg["hotkeys"]["dictate"] == "KEY_F13"
    assert cfg["silence_rms"] == 0.02
    assert "hotkey" not in cfg
