"""Exercise both legacy notifications and the per-peer AcquireNotify path without a radio."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest


with patch.dict(sys.modules), patch.object(sys, "path", [
    str(Path(__file__).resolve().parents[1] / "assets/bluetooth"), *sys.path
]):
    # Bless is a board dependency. The actual packet encoder/sender is tested below.
    sys.modules["bless"] = SimpleNamespace(
        BlessServer=object,
        GATTAttributePermissions=SimpleNamespace(readable=1, writeable=2),
        GATTCharacteristicProperties=SimpleNamespace(read=1, write=2, notify=4),
    )
    import bt_gatt_server as gatt
    import bt_mtu as mtu


def snapshot(state="RECORDING"):
    return {
        "device": "stouch-conllect-board", "seq": 255, "state": state,
        "sd": {"mounted": True, "free_gb": 2.50, "recording_allowed": True},
        "path": "/mnt/sdcard/rv_collect/001",
        "devices": {"ego": {"connected": True, "state": "recording"}},
        "hand_rgb": {"connected": 2, "required": 2},
        "gloves": {"left": {"connected": True}, "right": {"connected": True}},
        "selectable_devices": [{"id": "test", "extra": "x" * 2200}],
        "control": {
            "version": 1, "supported": True, "state": state,
            "current_take": 1, "recording_elapsed_ms": 1234, "recording_clock_id": "boot-1",
            "adc_baseline": {"busy": False}, "last_error_code": "",
            "results": [
                {"id": "00" * 8, "action": "start", "ok": True, "code": "accepted"},
                {"id": "01" * 8, "action": "stop", "ok": False, "code": "busy",
                 "last_error": "设备忙，请重试"},
            ],
        },
    }


@pytest.mark.parametrize("state", ["ARMING", "RECORDING", "FLUSHING"])
def test_capture_summary_and_legacy_fragment_budget(state):
    record = snapshot(state)
    full = json.dumps(record).encode()
    brief = mtu.capture_summary(record)
    assert len(brief) <= 1024
    data = json.loads(brief)
    assert data["device"] == record["device"] and data["seq"] == 255
    assert data["sd"] == record["sd"] and data["hand_rgb"] == record["hand_rgb"]
    assert data["control"] == record["control"]
    assert "selectable_devices" not in data
    assert json.dumps(record).encode() == full
    for value_size in range(20, 513):
        payload = mtu.event_payload(full, brief, value_size)
        packets = list(mtu.frames(payload, 256, value_size))
        assert len(packets) <= 64
        assert len(packets) * gatt.FRAME_GAP + 1.0 < 3.0
        assert b"".join(p[4:] for p in packets) == payload
        assert all(p[1] == 0 and len(p) <= value_size for p in packets)
    assert mtu.event_payload(full, brief, 20) == brief
    assert mtu.event_payload(full, brief, 182) == full
    assert mtu.event_payload(full, mtu.capture_summary(snapshot("IDLE")), 20) == full


def test_busy_bit_and_stop_ack_survive_long_error_and_path():
    record = snapshot()
    control = record["control"]
    control["adc_baseline"]["busy"] = True
    control["path"] = "目录" * 160
    control["results"][-1]["last_error"] = "存储错误" * 50
    encoded = mtu.capture_summary(record)
    assert len(encoded) <= 1024
    brief = json.loads(encoded)["control"]
    assert brief["adc_baseline"]["busy"] is True
    assert brief["results"][-1]["id"] == "01" * 8
    assert brief["results"][-1]["ok"] is False
    assert "存储错误" in brief["results"][-1]["last_error"]


def test_sender_selects_payload_per_session_and_for_legacy(monkeypatch):
    app = gatt.GattStatus(1.0, False)
    record = snapshot()
    app.control.capability = lambda: record["control"]
    app.refresh(record)
    full = app.status
    assert len(full) > 1024 and len(app.capture_status) <= 1024
    sent = {20: [], 244: []}
    sessions = [SimpleNamespace(value_size=size) for size in sent]

    def send(peer, packet):
        sent[peer.value_size].append(packet)
        return True

    app.server = SimpleNamespace(get_characteristic=lambda _: SimpleNamespace())
    channels = SimpleNamespace(sessions=sessions, legacy=False, send=send)
    app.mtu_observer = SimpleNamespace(channels=channels)
    monkeypatch.setattr(gatt, "FRAME_GAP", 0)
    asyncio.run(app.notify_frames())
    for size, expected in [(20, app.capture_status), (244, full)]:
        assert b"".join(p[4:] for p in sent[size]) == expected
    assert b"".join(p[4:] for p in app.frames()) == app.capture_status
    assert app.status == full


def test_parse_hci_cmd_status():
    ok_out = (
        "< HCI Command: ogf 0x08, ocf 0x0039, plen 6\n"
        "  01 01 01 00 00 00\n"
        "> HCI Event: 0x0e plen 4\n"
        "  01 39 20 00\n"
    )
    err_out = (
        "< HCI Command: ogf 0x08, ocf 0x0039, plen 6\n"
        "  01 01 01 00 00 00\n"
        "> HCI Event: 0x0e plen 4\n"
        "  01 39 20 42\n"
    )
    param_ok = (
        "> HCI Event: 0x0e plen 5\n"
        "  01 36 20 00 08\n"
    )
    assert gatt._parse_hci_cmd_status(ok_out) == 0
    assert gatt._parse_hci_cmd_status(err_out) == 0x42
    assert gatt._parse_hci_cmd_status(param_ok) == 0
    assert gatt._parse_hci_cmd_status("") is None


def test_hci_configure_ext_adv_no_blackout_and_auto_escalate(monkeypatch):
    seen = []

    def fake_run_ok(cmd, **_kwargs):
        seen.append(cmd)
        return True, 0

    monkeypatch.setattr(gatt, "_run_hci_cmd", fake_run_ok)
    assert gatt._hci_configure_ext_adv("stouch-conllect-test", gatt.SERVICE_UUID, full=False) is True
    assert len(seen) == 1
    assert seen[0][2:5] == ["0x08", "0x0039", "0x01"]

    seen.clear()
    responses = iter([(False, 0x42), (True, 0), (True, 0), (True, 0), (True, 0), (True, 0)])

    def fake_run_escalate(cmd, **_kwargs):
        seen.append(cmd)
        return next(responses)

    monkeypatch.setattr(gatt, "_run_hci_cmd", fake_run_escalate)
    assert gatt._hci_configure_ext_adv("stouch-conllect-test", gatt.SERVICE_UUID, full=False) is True
    # Initial bare enable (0x42) -> 6-byte disable(0x0039 0x00) + params(0x0036) + adv(0x0037) + scan(0x0038) + enable(0x0039 0x01)
    assert [c[3] for c in seen] == ["0x0039", "0x0039", "0x0036", "0x0037", "0x0038", "0x0039"]
    assert seen[1][4:] == ["0x00", "0x01", "0x01", "0x00", "0x00", "0x00"]

    seen.clear()
    monkeypatch.setattr(gatt, "_run_hci_cmd", lambda cmd, **_kw: (False, 0x0C))
    assert gatt._hci_configure_ext_adv("stouch-conllect-test", gatt.SERVICE_UUID, full=False) is False
