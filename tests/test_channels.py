import yap


def test_default_channel_is_bark(tmp_path, monkeypatch):
    monkeypatch.setattr(yap, "CONFIG_PATH", tmp_path / "config.json")
    assert yap.load_config()["update_channel"] == "bark"


def test_growl_accepted(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"update_channel": "growl"}')
    monkeypatch.setattr(yap, "CONFIG_PATH", cfg_path)
    assert yap.load_config()["update_channel"] == "growl"


def test_unknown_channel_falls_back_with_warning(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"update_channel": "yowl"}')
    monkeypatch.setattr(yap, "CONFIG_PATH", cfg_path)
    assert yap.load_config()["update_channel"] == "bark"
    assert "yowl" in capsys.readouterr().err
