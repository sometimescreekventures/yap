import yap


def test_default_engine_is_onnx(tmp_path, monkeypatch):
    monkeypatch.setattr(yap, "CONFIG_PATH", tmp_path / "config.json")
    assert yap.load_config()["engine"] == "onnx"


def test_nemo_engine_accepted(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"engine": "nemo"}')
    monkeypatch.setattr(yap, "CONFIG_PATH", cfg_path)
    assert yap.load_config()["engine"] == "nemo"


def test_unknown_engine_falls_back(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"engine": "whisper"}')
    monkeypatch.setattr(yap, "CONFIG_PATH", cfg_path)
    assert yap.load_config()["engine"] == "onnx"
    assert "whisper" in capsys.readouterr().err


def test_nemo_model_ids_alias_to_onnx_names():
    # Configs that predate the engine switch keep their nvidia/... model id.
    assert yap.onnx_model_name("nvidia/parakeet-tdt-0.6b-v2") == "nemo-parakeet-tdt-0.6b-v2"
    # Unknown ids pass through untouched (onnx-asr accepts registry names or HF repos).
    assert yap.onnx_model_name("some/custom-model") == "some/custom-model"
