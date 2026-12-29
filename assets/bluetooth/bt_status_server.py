#!/usr/bin/env python3
"""Serve this device's status over Bluetooth SPP (RFCOMM), once a second.

Why RFCOMM and not GATT
-----------------------
The adapter is configured as classic-only (see README.md), and SPP is the
classic way to move bytes to a phone or PC. The kernel already has what is
needed -- CONFIG_BT_RFCOMM=y and CONFIG_BT_RFCOMM_TTY=y are built in, so no
module has to be built the way cdc_acm.ko did -- and Python's own
AF_BLUETOOTH/BTPROTO_RFCOMM sockets work, so this needs nothing beyond the
standard library.

Protocol
--------
One JSON object per line, one line per second:

    {"device":"rv1126_test","seq":1234,"ts":"...","state":"IDLE",
     "sd":{"mounted":true,...},
     "camera":{"connected":true,"serial":"0152312181647",...},
     "gloves":{"connected":2,"left":{...},"right":{...}},
     ...}

A client may send any line: `status` forces an immediate update, `off` closes
the connection. Every line is a complete object, so a phone terminal app, a
script and `nc` all work without framing logic.

Where each field comes from
---------------------------
Nothing here changes the collector or opens glove devices. sysfs/procfs show
physical presence; the validated live collector status owns left/right identity.
Firmware is optional display metadata from filtered current-process ready logs,
never the authority for assigning a side.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time

SPP_CHANNEL = 1
DEFAULT_INTERVAL = 1.0
ADAPTER = "hci0"

# The USB ids of the YCTC camera. The collector matches on the video node name
# instead (uvc_match = yctc,zxcz,sc233hgs,sc235hgs); the USB id is steadier.
CAMERA_VID = "1d6b"
CAMERA_PID = "0004"
SDCARD_MOUNT = "/mnt/sdcard"

# Where the collector leaves the YCTC calibration blob it read at boot.
CALIBRATION_JSON = "/userdata/rv_collect/calibration/calibration.json"

# Journal lines the collector prints.
#   glove: left hand ready on /dev/ttyACM0 (serial '206B376E3032', firmware 1.2.161)
#   glove: left hand ready on /dev/ttyACM0 (serial '3640335A3535', firmware 0.0.111, kind fingertip, sync fsin)
#   state: IDLE -> RECORDING
_READY_RE = re.compile(
    r"hand ready on (\S+) \(serial '([0-9A-Fa-f]+)', firmware (\d+\.\d+\.\d+)(?:,[^()\r\n]*)?\)")
_STATE_RE = re.compile(r"state:\s*(\w+)\s*->\s*(\w+)")

# The firmware encodes its hand side in the ones digit of the patch: 1 left,
# 2 right. Same rule the collector and the vendor SDK use.
def _side_from_firmware(version: str) -> str | None:
    try:
        patch = int(str(version).split(".")[-1])
    except (ValueError, IndexError):
        return None
    return {1: "left", 2: "right"}.get(patch % 10)


def _read(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return default


def _journal(lines: int = 400) -> str:
    try:
        return subprocess.run(
            ["journalctl", "-u", "rv_collect", "-b", "--no-pager",
             "-n", str(lines), "-o", "cat"],
            capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _live_status():
    """Read only collector-owned state, validating PID/start ticks/boot/exe."""
    try:
        from bt_record_control import live_status
        return live_status()
    except (ImportError, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return None


def _identity_journal(pid: int) -> str:
    """Ready messages survive ordinary log traffic; restrict to this process.

    This is optional firmware display metadata, not left/right authority. No
    glove endpoint is opened and no status/control command is sent.
    """
    if type(pid) is not int or pid <= 1:
        return ''
    try:
        result = subprocess.run(
            ['journalctl', '-u', 'rv_collect', '-b', '_PID=%d' % pid,
             '--grep', 'hand ready on', '-n', '64', '--no-pager', '-o', 'cat'],
            capture_output=True, text=True, timeout=0.5)
        return result.stdout if result.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def _native_identities(actual):
    """Validated serial -> side from the existing native baseline capability.

    The capability already carries authoritative identities even outside a
    baseline operation. Reject conflicting/partial identity schema, never infer
    physical connectivity or a side from a remembered tty name.
    """
    if not isinstance(actual, dict):
        return None
    if (type(actual.get('pid')) is not int or actual['pid'] <= 1 or
            not isinstance(actual.get('instance'), str) or not actual['instance']):
        return None
    if actual.get('persistent_device_owner') is True:
        result={}
        hands=actual.get('glove_init',{})
        for side in ('left','right'):
            hand=hands.get(side,{})
            if type(hand.get('present')) is not bool:return None
            if not hand['present']:continue
            serial=hand.get('serial')
            if not isinstance(serial,str) or not re.fullmatch('[A-Za-z0-9_-]{1,63}',serial):return None
            serial=serial.upper()
            if serial in result:return None
            result[serial]=side
        return result
    baseline = actual.get('adc_baseline')
    if (not isinstance(baseline, dict) or type(baseline.get('version')) is not int or
            baseline['version'] != 1 or baseline.get('supported') is not True):
        return None
    result = {}
    for side in ('left', 'right'):
        hand = baseline.get(side)
        if not isinstance(hand, dict) or type(hand.get('present')) is not bool:
            return None
        serial = hand.get('serial')
        if (not isinstance(serial, str) or len(serial) > 63 or
                (serial and not re.fullmatch('[A-Za-z0-9_-]+', serial)) or
                (hand['present'] != bool(serial))):
            return None
        if hand['present']:
            serial = serial.upper()
            if serial in result:
                return None
            result[serial] = side
    return result


def _gloves(cache: dict, actual) -> dict:
    """Physical tty presence joined to native identities by exact USB serial."""
    devices = []
    for tty in sorted(glob.glob('/dev/ttyACM*')):
        name = os.path.basename(tty)
        base = os.path.dirname(os.path.realpath('/sys/class/tty/%s/device' % name))
        # Exclude UMI ESP32 grip controller (VID 303a) so it is not misreported as an unassigned glove.
        if _read(base + '/idVendor').lower() == '303a':
            continue
        devices.append((tty, _read(base + '/serial')))
    present_serials = {serial.upper() for _, serial in devices if serial}
    identities = _native_identities(actual)
    if identities is None:
        cache.pop('glove_identity', None)
        firmware = {}
    elif actual.get('persistent_device_owner') is True:
        firmware={serial:actual['glove_init'][side].get('firmware','')
                  for serial,side in identities.items() if serial in present_serials}
    else:
        scope = actual['instance']
        saved = cache.get('glove_identity', {})
        if saved.get('instance') != scope:
            saved = {'instance': scope, 'firmware': {}, 'checked_at': None}
        firmware = {serial: version for serial, version in saved['firmware'].items()
                    if serial in present_serials and serial in identities}
        missing = present_serials.intersection(identities).difference(firmware)
        now = time.monotonic()
        checked = saved.get('checked_at')
        if missing and (checked is None or now - checked >= 5.):
            # Parse all retained ready messages for this process, then join by
            # serial rather than tty (which Linux may reassign after a replug).
            for _tty, (serial, version) in _firmware_map(_identity_journal(actual['pid'])).items():
                if serial in present_serials and serial in identities:
                    firmware[serial] = version
            # Back off from completion, so a timeout cannot cause query storms.
            saved['checked_at'] = time.monotonic()
        saved['firmware'] = firmware
        cache['glove_identity'] = saved
    gloves = {'connected': len(devices), 'left': {'connected': False},
              'right': {'connected': False}}
    counts = {}
    for _tty, serial in devices:
        key = serial.upper()
        counts[key] = counts.get(key, 0) + 1
    for tty, serial in devices:
        key = serial.upper()
        side = identities.get(key) if identities is not None and counts[key] == 1 else None
        entry = {'connected': True, 'tty': tty, 'serial': serial,
                 'firmware': firmware.get(key, ''), 'side': side or 'unknown'}
        if side is not None:
            gloves[side] = entry
        else:
            gloves.setdefault('unassigned', []).append(entry)
    return gloves


# --- collectors -------------------------------------------------------------

def _sd() -> dict:
    mounted = os.path.ismount(SDCARD_MOUNT)
    out: dict = {"mounted": False, "mount": SDCARD_MOUNT}
    dev = ""
    fstype = ""
    # The backing device, so a client can tell which card it is.
    for line in _read("/proc/mounts").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == SDCARD_MOUNT:
            dev = parts[0]
            fstype = parts[2]
            break
    if not mounted or not dev or (dev.startswith("/dev/") and not os.path.exists(dev)):
        # statvfs() on a path that is not a mountpoint does not fail: it
        # returns the *parent* filesystem's numbers. Reporting those as the
        # card's free space is worse than reporting nothing.
        return out
    try:
        st = os.statvfs(SDCARD_MOUNT)
        os.listdir(SDCARD_MOUNT)
    except OSError:
        return out
    out["mounted"] = True
    out["device"] = dev
    out["fstype"] = fstype
    fs_lower = fstype.lower()
    is_fat32 = fs_lower in ("vfat", "msdos")
    out["filesystem"] = "FAT32" if is_fat32 else ("exFAT" if fs_lower == "exfat" else fstype)
    out["recording_allowed"] = not is_fat32
    if is_fat32:
        out["block_code"] = "sd_fat32_unsupported"
        out["block_reason"] = (
            "当前 SD 卡为 FAT32 格式，禁止录制（单文件上限 4 GB，连续录制约 30 分钟会失败），"
            "请备份数据后格式化为 exFAT"
        )
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    if total:
        out["total_gb"] = round(total / 1e9, 2)
        out["free_gb"] = round(free / 1e9, 2)
        out["free_pct"] = round(100.0 * free / total, 1)
    return out


def _yctc_serial() -> dict:
    """The camera's own serial, from the YCTC calibration blob.

    The USB iSerial is the UVC gadget's (`0152312181647`), not the camera's --
    the real one looks like `ZXCZ-3346-202609220001` and exists only inside the
    calibration blob the collector reads over the extension unit at boot. It is
    worth being precise about which is which: the gadget serial is stable per
    USB board and means nothing about which camera is attached.
    """
    try:
        with open(CALIBRATION_JSON, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    blob = doc.get("blob") or {}
    out = {
        "serial": blob.get("serial_number", "") or "",
        "magic": blob.get("magic", "") or "",
        "blob_version": blob.get("calibration_version"),
        "schema_version": blob.get("schema_version"),
    }
    # When the blob was read, so a stale calibration is visible as one.
    if doc.get("acquired_at_ms"):
        out["acquired_at"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(doc["acquired_at_ms"] / 1000.0))
    if doc.get("baseline_m") is not None:
        out["baseline_m"] = round(float(doc["baseline_m"]), 6)
    return out


def _camera() -> dict:
    """The UVC camera, from its USB device entry plus the calibration blob."""
    for d in glob.glob("/sys/bus/usb/devices/*/"):
        if _read(d + "idVendor") != CAMERA_VID or \
                _read(d + "idProduct") != CAMERA_PID:
            continue
        out = {
            "connected": True,
            "usb": os.path.basename(d.rstrip("/")),
            # Named `usb_serial` and not `serial`: this is the gadget's, and
            # showing it as the camera's serial was simply wrong.
            "usb_serial": _read(d + "serial"),
            "product": _read(d + "product"),
            "manufacturer": _read(d + "manufacturer"),
            "busnum": _read(d + "busnum"),
            "devnum": _read(d + "devnum"),
        }
        out.update(_yctc_serial())
        out["serial"] = out.get("serial", "")
        return out
    return {"connected": False, "serial": "", "usb_serial": "", "product": ""}


def _firmware_map(text: str) -> dict:
    """tty -> (serial, firmware) from the collector's 'hand ready' lines."""
    found: dict = {}
    for line in text.splitlines():
        m = _READY_RE.search(line)
        if m:
            found[m.group(1)] = (m.group(2).upper(), m.group(3))
    return found


def _state(text: str) -> str:
    last = None
    for line in text.splitlines():
        m = _STATE_RE.search(line)
        if m:
            last = m.group(2)
    return last or "unknown"


def _recordings(root: str = "/mnt/sdcard/rv_collect") -> dict:
    if not isinstance(root, str) or not root.startswith(SDCARD_MOUNT):
        root = "/mnt/sdcard/rv_collect"
    if not os.path.isdir(root):
        return {"count": 0, "latest": None}
    try:
        dirs = sorted(d for d in os.listdir(root)
                      if d.isdigit() and os.path.isdir(os.path.join(root, d)))
    except OSError:
        return {"count": 0, "latest": None}
    return {"count": len(dirs), "latest": dirs[-1] if dirs else None}


def _soc_temp():
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        t = _read(zone + "/temp")
        if t.lstrip("-").isdigit():
            return round(int(t) / 1000.0, 2)
    return None


def _board_identity() -> str:
    env_name = os.environ.get("RV1126_BLE_NAME", "").strip()
    if env_name:
        return env_name
    for path in ("/etc/default/rv_capture_ble", "/etc/default/rv1126-bt-gatt"):
        for line in _read(path).splitlines():
            if line.strip().startswith("RV1126_BLE_NAME="):
                val = line.strip().split("=", 1)[1].strip()
                if val:
                    return val
    return "stouch-conllect-board"


def _bt_state() -> dict:
    name = _read("/sys/class/bluetooth/%s/name" % ADAPTER)
    return {"name": name or _board_identity(), "adapter": ADAPTER}


# --- one snapshot -----------------------------------------------------------

def collect(cache: dict, seq: int) -> dict:
    actual = _live_status()
    now = time.monotonic()
    # A running collector is authoritative. Do not read historical journals
    # for every BLE status tick, especially while the SD card is busy.
    if actual is None and cache.get("journal_at", 0) + 1.0 <= now:
        text = _journal()
        cache["journal"] = text
        cache["journal_at"] = now
    text = cache.get("journal", "") if actual is None else ""
    gloves = _gloves(cache, actual)

    output_root = actual.get("output_root") if isinstance(actual, dict) else None
    state = (actual.get('state') if isinstance(actual, dict) and
             isinstance(actual.get('state'), str) else _state(text))
    is_recording = state in ("ARMING", "RECORDING", "FLUSHING")
    # Use the recorder's asynchronous sample. A slow SD card must not stall BLE.
    sample = (actual or {}).get("recording_sd")
    if is_recording and isinstance(sample, dict) and sample:
        sd_info = {key: sample[key] for key in ("mounted", "device", "fstype", "filesystem",
                   "recording_allowed", "total_gb", "free_gb", "free_pct") if key in sample}
        sd_info["mount"] = SDCARD_MOUNT
        if sample.get("block_code"):
            sd_info.update(block_code=sample["block_code"], block_reason=sample.get("block_reason", ""))
        cache["sd"] = sd_info
        cache["sd_at"] = now
    elif is_recording and "sd" in cache and cache.get("sd_at", 0) + 5.0 > now:
        sd_info = cache["sd"]
    else:
        sd_info = _sd()
        cache["sd"] = sd_info
        cache["sd_at"] = now
    if is_recording and "camera" in cache:
        cam_info = dict(cache["camera"])
    else:
        cam_info = _camera()
        cache["camera"] = dict(cam_info)
        cache["camera_at"] = now
    if is_recording:
        rec_info = cache.get("recordings", {})
    else:
        rec_info = _recordings(output_root if isinstance(output_root, str) else "/mnt/sdcard/rv_collect")
        cache["recordings"] = rec_info
    result = {
        "device": _board_identity(),
        "seq": seq,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uptime_s": round(float(_read("/proc/uptime", "0").split()[0] or 0), 1),
        "state": state,
        "soc_temp_c": _soc_temp(),
        "sd": sd_info,
        "camera": cam_info,
        "gloves": gloves,
        "recordings": rec_info,
        "bluetooth": _bt_state(),
    }
    if isinstance(actual,dict):
        for key in ('selected_profile','hand_rgb','recording_options','extensions_version','preview_version','preview_targets','components','devices','umi_count','selectable_devices','selectable_catalog_rev','custom_selection','output_root','next_take','service_version','sdk_version'):
            if key in actual:result[key]=actual[key]
        ego_dev = (actual.get('devices') or {}).get('ego') if isinstance(actual.get('devices'), dict) else None
        if isinstance(ego_dev, dict) and isinstance(result.get('camera'), dict):
            for ck in ('firmware', 'compat_status', 'compat_reason', 'supported_versions'):
                if ego_dev.get(ck):
                    result['camera'][ck] = ego_dev[ck]
    return result


# --- server -----------------------------------------------------------------

def serve(channel: int, interval: float, verbose: bool) -> int:
    server = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM,
                           socket.BTPROTO_RFCOMM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("00:00:00:00:00:00", channel))
    server.listen(1)
    print("bt_status: listening on RFCOMM channel %d, %g s interval"
          % (channel, interval), flush=True)

    try:
        while True:
            client, addr = server.accept()
            peer = addr[0] if isinstance(addr, tuple) else str(addr)
            print("bt_status: %s connected" % peer, flush=True)
            client.settimeout(interval)
            cache: dict = {}
            seq = 0
            try:
                while True:
                    seq += 1
                    line = json.dumps(collect(cache, seq)) + "\n"
                    client.sendall(line.encode())
                    # A client that sends nothing is the common case; the
                    # timeout is how the update loop keeps its cadence.
                    try:
                        data = client.recv(256)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    cmd = data.decode("utf-8", "replace").strip().lower()
                    if verbose:
                        print("bt_status: <- %r" % cmd, flush=True)
                    if cmd in ("off", "quit", "exit", "bye"):
                        break
                    if cmd == "snapshot":
                        break
            except OSError as exc:
                if verbose:
                    print("bt_status: session ended: %s" % exc, flush=True)
            finally:
                try:
                    client.close()
                except OSError:
                    pass
                print("bt_status: %s disconnected after %d updates"
                      % (peer, seq), flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="device status over Bluetooth SPP")
    ap.add_argument("--channel", type=int, default=SPP_CHANNEL)
    ap.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    ap.add_argument("--once", action="store_true",
                    help="print one status object and exit (no Bluetooth)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    if args.once:
        print(json.dumps(collect({}, 1), indent=2))
        return 0
    return serve(args.channel, args.interval, args.verbose)


if __name__ == "__main__":
    sys.exit(main())
