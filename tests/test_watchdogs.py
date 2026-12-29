"""Unit tests for RV1126B USB ADB and SeekWave BT watchdogs and installer wiring."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest import mock

import install as board_install

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = REPO_ROOT / "assets" / "drivers" / name
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_watchdog_assets_and_units_present():
    assert (REPO_ROOT / "assets" / "drivers" / "10-dwc3-stability.sh").is_file()
    assert (REPO_ROOT / "assets" / "drivers" / "adb-usb-watchdog.py").is_file()
    assert (REPO_ROOT / "assets" / "drivers" / "bt-hci-watchdog.py").is_file()
    assert (REPO_ROOT / "assets" / "systemd" / "adb-usb-watchdog.service").is_file()
    assert (REPO_ROOT / "assets" / "systemd" / "bt-hci-watchdog.service").is_file()
    assert "adb-usb-watchdog.service" in board_install.WATCHDOG_SERVICES
    assert "bt-hci-watchdog.service" in board_install.WATCHDOG_SERVICES


def test_is_recording_or_busy_respects_control_socket(tmp_path):
    adb_wd = _load_script("adb-usb-watchdog.py")
    bt_wd = _load_script("bt-hci-watchdog.py")

    for mod in (adb_wd, bt_wd):
        fake_sock = mock.MagicMock()
        fake_sock.__enter__.return_value = fake_sock
        fake_sock.recv.side_effect = [
            json.dumps({"ok": True, "status": {"state": "RECORDING", "preview_busy": False}}).encode() + b"\n",
        ]
        with mock.patch.object(mod.socket, "socket", return_value=fake_sock):
            assert mod.is_recording_or_busy() is True

        fake_sock_preview = mock.MagicMock()
        fake_sock_preview.__enter__.return_value = fake_sock_preview
        fake_sock_preview.recv.side_effect = [
            json.dumps({"ok": True, "status": {"state": "IDLE", "preview_busy": True}}).encode() + b"\n",
        ]
        with mock.patch.object(mod.socket, "socket", return_value=fake_sock_preview):
            assert mod.is_recording_or_busy() is True

        fake_sock_idle = mock.MagicMock()
        fake_sock_idle.__enter__.return_value = fake_sock_idle
        fake_sock_idle.recv.side_effect = [
            json.dumps({"ok": True, "status": {"state": "IDLE", "preview_busy": False}}).encode() + b"\n",
        ]
        proc_dir = tmp_path / "proc"
        (proc_dir / "123").mkdir(parents=True, exist_ok=True)
        (proc_dir / "123" / "cmdline").write_bytes(b"/usr/bin/python3\x00board_recorder.py\x00")
        with mock.patch.object(mod.socket, "socket", return_value=fake_sock_idle), \
             mock.patch.object(mod, "Path", side_effect=lambda p: proc_dir if p == "/proc" else Path(p)):
            assert mod.is_recording_or_busy() is False


def test_bluetooth_timeout_does_not_abandon_gatt_restart(tmp_path):
    mod = _load_script("bt-hci-watchdog.py")
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[0] == "hciconfig":
            raise mod.subprocess.TimeoutExpired(cmd, 1)
        return mod.subprocess.CompletedProcess(cmd, 0)

    with mock.patch.object(mod, "is_recording_or_busy", return_value=False), \
         mock.patch.object(mod, "STAMP_PATH", tmp_path / "stamp"), \
         mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.subprocess, "run", side_effect=run):
        mod.recover_bluetooth("simulated")
    assert commands[-1] == ["systemctl", "start", "rv1126-bt-gatt.service"]
