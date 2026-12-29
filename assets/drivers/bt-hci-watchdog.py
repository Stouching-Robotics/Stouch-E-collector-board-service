#!/usr/bin/env python3
"""Event-driven, recording-safe RV1126B SeekWave/BlueZ HCI watchdog.

Sleeps in blocking os.read(/dev/kmsg) with 0% CPU overhead while healthy.
When SeekWave BT firmware hits BT BSPASSERT / chip power reset or hci0 reports
a hardware error, BlueZ/MGMT retains stale ActiveInstances=1 even though the
restarted controller wiped its advertising/connection state.

This watchdog waits until board_recorder is completely IDLE (never touching
anything during active recording/preview), then performs a clean recovery:
  stop rv1126-bt-gatt -> hciconfig hci0 down/up -> restart bluetooth -> start rv1126-bt-gatt
"""
from collections import deque
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

CONTROL_SOCK = "/run/rv_capture_hub/control.sock"
STAMP_PATH = Path("/run/bt-hci-watchdog.last_recover")

COOLDOWN_S = 30.0
SETTLE_DELAY_S = 2.0
DEFER_POLL_S = 5.0
TX_ERR_WINDOW_S = 5.0
TX_ERR_THRESHOLD = 3


def log(msg: str) -> None:
    print(f"[bt-hci-watchdog] {msg}", flush=True)


def recent_recover_within(seconds: float) -> bool:
    try:
        age = time.time() - STAMP_PATH.stat().st_mtime
        return 0.0 <= age < seconds
    except OSError:
        return False


def is_recording_or_busy() -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1.5)
            s.connect(CONTROL_SOCK)
            s.sendall(b'{"action":"status"}\n')
            chunks = []
            while True:
                chunk = s.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if raw:
            obj = json.loads(raw.splitlines()[0])
            st = obj.get("status") or {}
            state = str(st.get("state") or "").upper()
            if state and state != "IDLE":
                return True
            if st.get("preview_busy"):
                return True
    except Exception:
        pass

    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmd = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if b"collector.media.worker" in cmd or b"/ffmpeg\x00" in cmd:
                return True
    except OSError:
        pass
    return False


def _run(cmd: list[str], timeout: float = 15.0) -> int:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log(f"cmd {' '.join(cmd)} timed out after {timeout}s")
        return 124
    except OSError as exc:
        log(f"cmd {' '.join(cmd)} failed: {exc}")
        return 127
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        log(f"cmd {' '.join(cmd)} rc={res.returncode} {err}")
    return res.returncode


def recover_bluetooth(reason: str) -> None:
    log(f"triggered ({reason}); waiting {SETTLE_DELAY_S}s for kernel/SKW settle")
    time.sleep(SETTLE_DELAY_S)

    waited = False
    while is_recording_or_busy():
        if not waited:
            log("recording/preview active; deferring BT recovery until IDLE")
            waited = True
        time.sleep(DEFER_POLL_S)
    if waited:
        log("recorder is now IDLE; proceeding with BT recovery")

    try:
        STAMP_PATH.write_text(f"{time.time():.3f}\n")
    except OSError:
        pass

    _run(["systemctl", "stop", "rv1126-bt-gatt.service"])
    _run(["hciconfig", "hci0", "down"])
    time.sleep(1.0)
    rc_up = _run(["hciconfig", "hci0", "up"])
    if rc_up != 0:
        # Retry once if SKW firmware reload needed an extra moment
        time.sleep(1.5)
        _run(["hciconfig", "hci0", "up"])
    time.sleep(1.0)
    _run(["systemctl", "restart", "bluetooth.service"])
    time.sleep(1.0)
    if _run(["systemctl", "start", "rv1126-bt-gatt.service"]) != 0:
        log("GATT start failed, retrying once")
        time.sleep(1.0)
        if _run(["systemctl", "start", "rv1126-bt-gatt.service"]) != 0:
            log("GATT did not confirm restart")
            return
    log("BT stack recovery complete (hci0 reset + bluetooth + rv1126-bt-gatt restarted)")


def main() -> int:
    if "--recover-now" in sys.argv:
        recover_bluetooth("manual")
        return 0

    fd = os.open("/dev/kmsg", os.O_RDONLY)
    os.lseek(fd, 0, os.SEEK_END)
    log("watching /dev/kmsg for SeekWave/hci0 faults (idle-gated, 0% polling)")

    tx_err_times: deque[float] = deque()
    last_recover = 0.0

    try:
        while True:
            try:
                raw = os.read(fd, 4096)
            except OSError as exc:
                if exc.errno == 32:  # EPIPE: kmsg ring buffer wrapped
                    continue
                raise
            line = raw.decode("utf-8", errors="ignore")
            now = time.monotonic()

            reason = None
            if "BT BSPASSERT EVENT" in line or "self skw chip power reset" in line:
                reason = "skw-chip-reset"
            elif "Bluetooth: hci0: hardware error" in line:
                reason = "hci0-hardware-error"
            elif "btseekwave_tx_packet" in line and "failed" in line:
                tx_err_times.append(now)
                while tx_err_times and (now - tx_err_times[0]) > TX_ERR_WINDOW_S:
                    tx_err_times.popleft()
                if len(tx_err_times) >= TX_ERR_THRESHOLD:
                    reason = f"skw-tx-failed-{len(tx_err_times)}x"
                    tx_err_times.clear()

            if reason is not None:
                if (now - last_recover) < COOLDOWN_S or recent_recover_within(15.0):
                    log(f"ignoring {reason} during cooldown")
                    continue
                recover_bluetooth(reason)
                last_recover = time.monotonic()
                tx_err_times.clear()
                time.sleep(2.0)
                os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
