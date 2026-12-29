#!/usr/bin/env python3
"""Event-driven, recording-safe RV1126B dwc3 USB ADB auto-recovery watchdog.

Sleeps in blocking os.read(/dev/kmsg) with 0% CPU overhead while healthy.
Never triggers during active recording; only soft-rebinds OTG UDC 21500000.usb
when board_recorder is IDLE, leaving the 21480000.usb capture bus untouched.
"""
from collections import deque
import json
import os
from pathlib import Path
import socket
import sys
import time

UDC_NAME = "21500000.usb"
UDC_PATH = Path("/sys/kernel/config/usb_gadget/rockchip/UDC")
UDC_STATE_PATH = Path(f"/sys/class/udc/{UDC_NAME}/state")
MAX_SPEED_PATH = Path("/sys/kernel/config/usb_gadget/rockchip/max_speed")
POWER_CTRL_PATH = Path(f"/sys/devices/platform/{UDC_NAME}/power/control")
STAMP_PATH = Path("/run/adb-usb-watchdog.last_rebind")
CONTROL_SOCK = "/run/rv_capture_hub/control.sock"

COOLDOWN_S = 30.0
RESET_WINDOW_S = 5.0
RESET_THRESHOLD = 4
SETTLE_DELAY_S = 3.0
DEFER_POLL_S = 5.0


def log(msg: str) -> None:
    print(f"[adb-usb-watchdog] {msg}", flush=True)


def write_sysfs(path: Path, value: str) -> bool:
    try:
        path.write_text(value)
        return True
    except OSError as exc:
        log(f"write {path} failed: {exc}")
        return False


def recent_rebind_within(seconds: float) -> bool:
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


def soft_rebind_udc(reason: str) -> None:
    log(f"triggered ({reason}); waiting {SETTLE_DELAY_S}s to settle")
    time.sleep(SETTLE_DELAY_S)
    waited = False
    while is_recording_or_busy():
        if not waited:
            log("recording/preview active; deferring UDC soft-rebind until IDLE")
            waited = True
        time.sleep(DEFER_POLL_S)
    if waited:
        log("recorder is now IDLE; proceeding with UDC soft-rebind")

    write_sysfs(POWER_CTRL_PATH, "on")
    if not UDC_PATH.exists():
        log("UDC path missing; skipping")
        return
    try:
        STAMP_PATH.write_text(f"{time.time():.3f}\n")
    except OSError:
        pass
    write_sysfs(UDC_PATH, "\n")
    time.sleep(0.4)
    write_sysfs(MAX_SPEED_PATH, "high-speed\n")
    ok = write_sysfs(UDC_PATH, f"{UDC_NAME}\n")
    log(f"UDC soft-rebind complete (ok={ok})")


def main() -> int:
    write_sysfs(POWER_CTRL_PATH, "on")
    if "--rebind-now" in sys.argv:
        soft_rebind_udc("manual")
        return 0

    fd = os.open("/dev/kmsg", os.O_RDONLY)
    os.lseek(fd, 0, os.SEEK_END)
    log(f"watching /dev/kmsg for {UDC_NAME} faults (idle-gated, 0% polling)")

    reset_times: deque[float] = deque()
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
            if UDC_NAME not in line:
                continue

            now = time.monotonic()
            reason = None
            if "not queued to ep0out" in line:
                reason = "ep0out-stall"
            elif "device reset" in line:
                reset_times.append(now)
                while reset_times and (now - reset_times[0]) > RESET_WINDOW_S:
                    reset_times.popleft()
                if len(reset_times) >= RESET_THRESHOLD:
                    reason = f"{len(reset_times)}-resets-in-{RESET_WINDOW_S}s"
                    reset_times.clear()

            if reason is not None:
                if (now - last_recover) < COOLDOWN_S or recent_rebind_within(10.0):
                    log(f"ignoring {reason} during cooldown")
                    continue
                soft_rebind_udc(reason)
                last_recover = time.monotonic()
                reset_times.clear()
                time.sleep(1.5)
                os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
