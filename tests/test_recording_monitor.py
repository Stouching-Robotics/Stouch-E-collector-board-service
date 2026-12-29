"""Offline recorder lifecycle, BLE control and self-extracting installer checks."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import threading
import time
from unittest.mock import Mock, patch

import pytest

import build_board_installer as builder

ROOT = Path(__file__).resolve().parents[1]
with patch.dict(os.environ, COLLECTOR_SDK_ROOT=str(ROOT / "sdk")):
    import board_recorder as board
with patch.object(sys, "path", [str(ROOT / "assets/bluetooth"), *sys.path]):
    import bt_record_control as ble
    import bt_status_server as status


def card(free):
    return dict(mounted=True, recording_allowed=True, readonly=False, fat32=False,
                fstype="ext4", free_mb=free, free_gb=round(free * 2**20 / 1e9, 2))


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    monkeypatch.setenv("COLLECTOR_SD_MIN_FREE_MB", "512")
    monkeypatch.setattr(board, "current_board", lambda: None)
    monkeypatch.setattr(board, "StatusLedController", None)
    monkeypatch.setattr(board, "HUB_RUN", tmp_path / "hub")
    monkeypatch.setattr(board, "WRIST_RUN", tmp_path / "wrist")
    monkeypatch.setattr(board, "_load_configured_record_root", lambda: tmp_path / "takes")
    monkeypatch.setattr(board, "_sd_mount_info", lambda: card(8192))
    monkeypatch.setattr(board.os, "sync", lambda: None)
    monkeypatch.setattr(ble, "STATUS_PATH", str(board.HUB_RUN / "status.json"))
    monkeypatch.setattr(ble, "HUB_STATUS", ble.STATUS_PATH)
    monkeypatch.setattr(ble, "SOCKET_PATH", str(board.HUB_RUN / "control.sock"))
    for name in ("refresh", "_init_button", "_maybe_warmup_ego_async", "_maybe_warmup_decxin_async"):
        monkeypatch.setattr(board.UnifiedBoardRecorder, name, lambda *args, **kwargs: None)
    r = board.UnifiedBoardRecorder()
    yield r
    r.quit.set()
    if r.cancel_event:
        r.cancel_event.set()
    worker = r.worker_thread
    if worker:
        worker.join(3)


def recording(r):
    r.state = "RECORDING"
    r.recording_start_ns = time.monotonic_ns()
    r._recording_sd = card(4096)
    r.cancel_event = threading.Event()
    r.emit()


def test_heartbeat_survives_no_frames_and_blocked_sd(recorder, monkeypatch):
    recording(recorder)
    entered, release = threading.Event(), threading.Event()

    def slow_card():
        entered.set()
        assert release.wait(12)
        return card(16)

    monkeypatch.setattr(board, "_sd_mount_info", slow_card)
    probe = threading.Thread(target=recorder._check_recording_space)
    heartbeat = threading.Thread(target=recorder.refresh_loop)
    probe.start()
    heartbeat.start()
    try:
        assert entered.wait(1)
        stamps = []
        for i in range(7):
            if i:
                time.sleep(1.04)  # Real one-second cadence, longer than the old mtime expiry.
            actual = ble.live_status()
            assert actual and actual["state"] == "RECORDING"
            stamps.append(actual["recording_elapsed_ms"])
        print("no callbacks, blocked SD, heartbeat elapsed_ms", stamps)
        assert stamps[-1] > 5000 and max(b - a for a, b in zip(stamps, stamps[1:])) < 3000
        assert not recorder.cancel_event.is_set()
        # The blocked sample must not stop a different take.
        with recorder.lock:
            recorder.cancel_event = threading.Event()
    finally:
        recorder.quit.set()
        release.set()
        heartbeat.join(2)
        probe.join(2)
    assert not recorder.cancel_event.is_set() and recorder.stop_reason is None


def test_live_status_validates_boot_process_and_clock(recorder):
    recording(recorder)
    path = Path(ble.STATUS_PATH)
    good = json.loads(path.read_text())
    os.utime(path, (1, 1))
    assert ble.live_status()["state"] == "RECORDING"
    for changes in ({"boot_id": "wrong"}, {"heartbeat_mono_ns": time.monotonic_ns() - 6_000_000_000},
                    {"collector": {**good["collector"], "proc_start_ticks": "42x"}}):
        path.write_text(json.dumps({**good, **changes}))
        assert ble.live_status() is None
    good.pop("heartbeat_mono_ns")
    path.write_text(json.dumps(good))
    assert ble.live_status()["state"] == "RECORDING"


@pytest.mark.parametrize("state", ["ARMING", "RECORDING", "FLUSHING"])
def test_no_clock_change_or_sd_scan_while_busy(recorder, monkeypatch, state):
    recording(recorder)
    recorder.state = state
    clock = Mock()
    monkeypatch.setattr(board.time, "clock_settime", clock)
    assert recorder.handle_command({"action": "time", "milliseconds": 1234})["code"] == "busy"
    clock.assert_not_called()
    forbidden = Mock(side_effect=AssertionError("disk probe in heartbeat"))
    monkeypatch.setattr(board, "_sd_mount_info", forbidden)
    monkeypatch.setattr(board, "_next_take_index", forbidden)
    monkeypatch.setattr(status, "_sd", forbidden)
    monkeypatch.setattr(status, "_recordings", forbidden)
    monkeypatch.setattr(status, "_gloves", lambda *args: {})
    monkeypatch.setattr(status, "_bt_state", lambda: {})
    recorder.emit()
    data = status.collect({"camera": {}}, 1)
    assert data["state"] == state and data["sd"]["free_gb"] == card(4096)["free_gb"]
    forbidden.assert_not_called()


def test_stale_status_stop_reaches_real_socket_start_stays_blocked(recorder):
    recording(recorder)
    server = board._serve_unix_socket(Path(ble.SOCKET_PATH), recorder)

    async def execute(request_id, action):
        return await ble.collector_command(request_id, action, socket_path=ble.SOCKET_PATH)

    try:
        control = ble.RecordingControl(executor=execute)
        assert control.capability()["supported"]
        path = Path(ble.STATUS_PATH)
        data = json.loads(path.read_text())
        data["heartbeat_mono_ns"] -= 30_000_000_000
        path.write_text(json.dumps(data))
        assert not control.capability()["supported"]
        start, stop = "1234567890abcdef", "abcdef1234567890"
        asyncio.run(control.run(start, "start ego"))
        assert not control.results[start]["ok"]
        asyncio.run(control.run(stop, "stop"))
        assert control.results[stop]["ok"] and recorder.cancel_event.is_set()
        assert recorder.state == "FLUSHING"
    finally:
        server.shutdown()
        server.server_close()


def test_sd_start_gate_and_ble_error(recorder, monkeypatch):
    monkeypatch.setattr(board, "_sd_mount_info", lambda: card(511))
    for reply in (recorder._start_recording("ego"), recorder._start_recording_custom(1, 1, 1)):
        assert reply["code"] == "sd_full"
        control = ble.RecordingControl()
        control.remember(dict(id="1234567890abcdef", action="start", **reply))
        assert control.results["1234567890abcdef"]["last_error"] == reply["error"]
    assert board._sd_recording_gate(card(512))[0]
    monkeypatch.setenv("COLLECTOR_SD_MIN_FREE_MB", "1024")
    assert not board._sd_recording_gate(card(1023))[0]


@pytest.mark.parametrize("failed", [False, True])
def test_low_space_gracefully_finishes_or_reports_real_io_failure(recorder, monkeypatch, failed):
    release = threading.Event()

    def record(profile, pending, *, cancel, notify, **kwargs):
        pending.mkdir()
        (pending / "frames.csv").write_text("payload")
        notify("stage", {"stage": "recording"})
        assert cancel.wait(3)
        notify("stage", {"stage": "stopping"})
        assert release.wait(3)
        if failed:
            return dict(status="failed", errors=["[Errno 5] EIO writing video"])
        return dict(status="complete", errors=[])

    monkeypatch.setattr(board, "sdk_record", record)
    result = recorder._launch_recording(None, profile_label="ego", uses_decxin=False)
    assert result["ok"] and recorder.state == "RECORDING"
    thread = recorder.worker_thread
    try:
        recorder._check_recording_space()
        assert recorder.state == "RECORDING"
        monkeypatch.setattr(board, "_sd_mount_info", lambda: card(510))
        recorder._check_recording_space()
        assert recorder.state == "FLUSHING" and recorder.cancel_event.is_set()
        assert recorder._stop_recording(wait_s=0)["ok"]
        assert recorder.stop_reason["code"] == "sd_low_space"
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and recorder.state == "IDLE"
    final = Path(result["path"])
    pending = final.with_suffix(".pending")
    if failed:
        assert not final.exists() and pending.is_dir()
        assert recorder.last_error_code == "recording_failed"
        assert "EIO" in recorder.last_error
    else:
        assert not pending.exists() and (final / "frames.csv").read_text() == "payload"
        manifest = json.loads(final.with_suffix(".session.manifest.json").read_text())
        assert manifest["status"] == "complete"
        assert manifest["stop_reason"]["free_mb"] == 510 and not recorder.last_error
        assert ble.RecordingControl().capability()["last_error_code"] == "sd_low_space"


@pytest.mark.parametrize("code", [0, 7])
def test_installer_cleans_tmp_and_preserves_exit(tmp_path, code):
    program = tmp_path / "install.py"
    program.write_text("import os,sys\nprint(os.path.dirname(__file__))\nsys.exit(int(sys.argv[1]))\n")
    archive = tmp_path / "test.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(program, arcname="install.py")
    run = tmp_path / "test.run"
    builder._make_self_extracting_run(archive, run)
    result = subprocess.run(["sh", run, str(code)], text=True, capture_output=True, timeout=10)
    assert result.returncode == code, result.stderr
    folder = Path(result.stdout.strip())
    assert folder.is_absolute() and not folder.exists()


def test_sd_guard_drains_real_sdk_output(recorder, monkeypatch):
    """Only the device and free-space readings are simulated, files use the real SDK."""
    pytest.importorskip("pyarrow")
    from collector.core import registry
    from collector.core.inspect import inspect_episode
    from collector.core.profile import Profile
    from collector.devices.glove.device import Glove
    from collector.devices.glove.simfw import SimGloveTransport

    profile = Profile.from_dict({
        "devices": [{"type": "glove", "name": "left"}],
        "settings": {"quiet_s": .1, "drain_s": .1, "flush_interval_s": .05},
        "storage": {"format": "reference", "isolate_writers": True, "periodic_fsync_s": 10},
    })
    monkeypatch.setattr(registry, "create", lambda *_: Glove(
        "left", side="left", transport=SimGloveTransport(side="left"), settle_s=.01, probe_s=.5))
    result = recorder._launch_recording(profile, profile_label="custom", uses_decxin=False)
    assert result["ok"] and recorder.state == "RECORDING", result
    thread = recorder.worker_thread
    time.sleep(.35)
    monkeypatch.setattr(board, "_sd_mount_info", lambda: card(500))
    recorder._check_recording_space()
    thread.join(12)
    final = Path(result["path"])
    assert not thread.is_alive() and recorder.state == "IDLE"
    assert not recorder.last_error, recorder.last_error
    manifest = json.loads(final.with_suffix(".session.manifest.json").read_text())
    assert manifest["status"] == "complete" and manifest["stop_reason"]["code"] == "sd_low_space"
    assert sum(manifest["counts"].values()) > 0
    report = inspect_episode(final)
    print("SDK guarded stop", manifest["counts"], "reopened", report["passed"])
    assert report["passed"], report
