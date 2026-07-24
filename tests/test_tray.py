import yap_tray


def test_importable_without_gi():
    # anaconda python (the test runner) has no gi; the module must still import
    # so its pure helpers stay testable. main() is what requires gi.
    assert yap_tray.HAVE_GI in (True, False)


def test_pick_icon_states():
    assert yap_tray.pick_icon(None) == "yap-down"
    assert yap_tray.pick_icon({"meeting_active": True, "dictating": False}) == "yap-meeting"
    assert yap_tray.pick_icon({"meeting_active": False, "dictating": True}) == "yap-dictating"
    # meeting wins over dictating (dictation is disabled during meetings anyway)
    assert yap_tray.pick_icon({"meeting_active": True, "dictating": True}) == "yap-meeting"
    assert yap_tray.pick_icon({"meeting_active": False, "dictating": False}) == "yap-idle"


def test_meeting_label():
    assert yap_tray.meeting_label(None) == "Meeting: Start Recording"
    st = {"meeting_active": True, "meeting_started_at": 1000.0}
    assert yap_tray.meeting_label(st, now=1754.0) == "Meeting: Stop Recording (00:12:34)"


def test_version_label():
    assert yap_tray.version_label(None) == "Daemon: not running"
    assert yap_tray.version_label({"version": "v0.1.0", "channel": "bark"}) \
        == "Version: v0.1.0 · bark"
    assert yap_tray.version_label({"version": "abc1234"}) == "Version: abc1234"


def test_update_label_state_machine():
    assert yap_tray.update_label(None) == "Check for Updates"
    assert yap_tray.update_label({"update": {"status": "up_to_date"}}) == "Check for Updates"
    assert yap_tray.update_label(
        {"update": {"status": "update_available", "version": "v0.2.0", "behind": 2}}) \
        == "Update to v0.2.0 (2 behind)"
    assert yap_tray.update_label(
        {"update": {"status": "update_available", "version": "v0.2.0", "behind": 0}}) \
        == "Switch to v0.2.0"


def test_tray_never_shells_out_for_devices():
    # A `yap devices` subprocess costs ~2.6 s of venv-import CPU; the daemon
    # publishes the device list in the status file instead. Regression guard
    # against reintroducing the subprocess (which melted the tray at 23% CPU).
    import inspect
    src = inspect.getsource(yap_tray)
    assert '[YAP, "devices"]' not in src
    assert '"devices"' in src  # read from status


def test_menu_fingerprint_changes_only_on_structural_data():
    st = {"mic": "Yeti X", "hotkeys": {"dictate": "KEY_RIGHTCTRL", "meeting": None},
          "channel": "bark", "dictating": False, "meeting_active": False,
          "meeting_started_at": None, "update": None, "version": "v0.1.0"}
    devices = ["Yeti X", "Webcam"]
    base = yap_tray.menu_fingerprint(st, devices)
    # dynamic state must NOT trigger a rebuild
    assert yap_tray.menu_fingerprint({**st, "dictating": True}, devices) == base
    assert yap_tray.menu_fingerprint(
        {**st, "meeting_active": True, "meeting_started_at": 5.0}, devices) == base
    assert yap_tray.menu_fingerprint(
        {**st, "update": {"status": "update_available"}}, devices) == base
    # structural state must
    assert yap_tray.menu_fingerprint({**st, "mic": "Webcam"}, devices) != base
    assert yap_tray.menu_fingerprint(
        {**st, "hotkeys": {"dictate": "KEY_F13", "meeting": None}}, devices) != base
    assert yap_tray.menu_fingerprint({**st, "channel": "growl"}, devices) != base
    assert yap_tray.menu_fingerprint(st, ["Yeti X"]) != base
    assert yap_tray.menu_fingerprint(None, devices) != base
