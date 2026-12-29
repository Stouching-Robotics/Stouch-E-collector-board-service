#!/usr/bin/env python3
"""Device status over BLE GATT.

The counterpart to bt_status_server.py for BLE instead of classic SPP. Same
status payload, same source of truth: the collect() function is imported from
bt_status_server so the two transports cannot drift apart.

Why two characteristics
-----------------------
The obvious design -- one Notify characteristic carrying the JSON -- does not
work with BlueZ's model: a notification's body is whatever the characteristic's
Read returns, and a ~400 byte JSON does not fit in a default 23-byte ATT MTU.
Chunking it means the Read is also chunked, which breaks the simple case of a
client that just wants the current value.

So the value and the signal are separated:

    STATUS (Read)   the full JSON. A read longer than the MTU is handled by
                    the stack as an ATT Read Blob, so length is a non-issue.
    EVENT  (Notify) framed JSON: 4-byte flags/id/index/count header and payload.
                    AcquireNotify sockets use the actual per-ATT negotiated MTU,
                    up to512B per value; compatibility Value mode uses20B.
    INFO   (Read)   what does not change: serials, model. Cheap to re-read.

UUIDs are fixed and documented here rather than randomised, so the host has
something stable to look for.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import platform
import select
import signal
import struct
import subprocess
import sys
import time

sys.path.insert(0, "/usr/local/lib/rv_collect")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from bless import (BlessServer, GATTAttributePermissions,
                       GATTCharacteristicProperties)
except ImportError as exc:
    sys.stderr.write(
        "bless is required:\n"
        "  apt-get install -y python3-dbus python3-gi gir1.2-glib-2.0\n"
        "  pip install --break-system-packages bless\n"
        "(%s)\n" % exc)
    raise SystemExit(1)

# The status collector is shared with the SPP transport.
try:
    import bt_status_server as collector
except ImportError:
    sys.path.insert(0, "/usr/local/sbin")
    import bt_status_server as collector

# Advertised BLE name. Overridable per board via the environment so a rename
# does not need a code edit.
DEVICE_NAME = os.environ.get("RV1126_BLE_NAME", "stouch-conllect-board")


def _seed(read):
    """Characteristic seed value that must never abort registration.

    A half-registered GATT application survives inside bluetoothd, and every
    later client then sees duplicate characteristics with the same UUID. So a
    storage error while seeding is reported but never fatal.
    """
    try:
        return read()
    except Exception as exc:  # noqa: BLE001
        print("bt_gatt: seed failed: %s" % exc, flush=True)
        return b""

# 128-bit UUIDs, one fixed base with a distinguishing last byte.
BASE = "12345678-1234-5678-1234-56789abcde%02x"
SERVICE_UUID = BASE % 0xf0
STATUS_UUID = BASE % 0xf1
EVENT_UUID = BASE % 0xf2
INFO_UUID = BASE % 0xf3
from bt_record_control import RecordingControl, CONTROL_UUID
from bt_mtu import (AcquiredNotifyAdapter, server_class, frames as mtu_frames,
                    capture_summary, event_payload)
from bt_preview import PreviewTransfer, COMMAND_UUID as PREVIEW_COMMAND_UUID, DATA_UUID as PREVIEW_DATA_UUID
from bt_recordings import RecordingsTransfer, COMMAND_UUID as RECORDINGS_COMMAND_UUID, DATA_UUID as RECORDINGS_DATA_UUID
from bt_camera_timing import CameraTimingTransfer, COMMAND_UUID as CAMERA_TIMING_COMMAND_UUID, DATA_UUID as CAMERA_TIMING_DATA_UUID

WRITE = GATTCharacteristicProperties.write
# Public control mode explicitly requested by the owner: any nearby BLE peer
# may record without bonding or administrator receiver authorization.
WRITABLE = GATTAttributePermissions.writeable

READ = GATTCharacteristicProperties.read
NOTIFY = GATTCharacteristicProperties.notify
READABLE = GATTAttributePermissions.readable

MAX_JSON = 4096          # BlueZ handles long reads; this is just a sanity cap

# Compatibility default; BlueZ-authoritative MTU may raise notification size.
# Unknown peers, reconnects and observer failure always retain legal 20B frames.
CHUNK = 20
# Real V2302A RF capture proved 4ms flooded the controller: generation->TX
# latency grew 2s->23s and confirmations timed out. Pace below sustained link
# throughput; large MTU23 records may update at ~0.5-0.7Hz instead of queuing.
FRAME_GAP = 0.020        # seconds between frames; bounded RF backlog

# How long setup may take before we give up and let systemd retry.
SETUP_TIMEOUT = 30.0


def _needs_hci_ext_adv_fix() -> bool:
    env = os.environ.get("COLLECTOR_HCI_EXT_ADV_FIX", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return platform.release().startswith("5.4.")


def _hci_ext_adv_hex_bytes(data: bytes) -> list[str]:
    return [f"0x{b:02x}" for b in data]


def _hci_has_le_connection() -> bool:
    try:
        out = subprocess.check_output(["hcitool", "con"], text=True, stderr=subprocess.DEVNULL, timeout=2)
        return " LE " in out
    except Exception:
        return False


def _hci_adapter_up() -> bool:
    try:
        out = subprocess.check_output(["hciconfig", "hci0"], text=True, stderr=subprocess.DEVNULL, timeout=2)
        return "UP RUNNING" in out
    except Exception:
        return False


def _parse_hci_cmd_status(output: str) -> int | None:
    """Parse HCI status byte from `hcitool cmd` stdout (Event 0x0e / 0x0f)."""
    lines = output.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("> HCI Event:"):
            continue
        is_complete = "0x0e" in stripped.lower()
        is_status = "0x0f" in stripped.lower()
        if not (is_complete or is_status):
            continue
        hex_bytes: list[int] = []
        for follow in lines[i + 1:]:
            fstrip = follow.strip()
            if not fstrip or fstrip.startswith("<") or fstrip.startswith(">"):
                break
            for tok in fstrip.split():
                if len(tok) == 2:
                    try:
                        hex_bytes.append(int(tok, 16))
                    except ValueError:
                        break
        # 0x0e Command Complete: [num_pkts, opcode_lo, opcode_hi, status, ...]
        if is_complete and len(hex_bytes) >= 4:
            return hex_bytes[3]
        # 0x0f Command Status: [status, num_pkts, opcode_lo, opcode_hi]
        if is_status and len(hex_bytes) >= 1:
            return hex_bytes[0]
    return None


def _run_hci_cmd(cmd: list[str], *, timeout: float = 2.0) -> tuple[bool, int | None]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return False, None
    if res.returncode != 0:
        return False, None
    status = _parse_hci_cmd_status(res.stdout or "")
    return (status == 0 or status is None), status


def _hci_configure_ext_adv(device_name: str, service_uuid: str, *, full: bool = True) -> bool:
    """Work around Linux 5.4 hci_request.c LE Extended Advertising bugs on K2B/H618.

    When full=False, only sends LE Set Extended Advertising Enable on Handle 0x01
    (no disable blackout window). If the controller reports a non-zero HCI status
    (e.g. 0x42 Unknown Advertising Identifier after a reset), automatically
    escalates to a full reconfigure.
    """
    enable_cmd = ["hcitool", "cmd", "0x08", "0x0039", "0x01", "0x01", "0x01", "0x00", "0x00", "0x00"]
    try:
        if not full:
            ok, status = _run_hci_cmd(enable_cmd)
            if ok and status == 0:
                return True
            # Controller lost Handle 0x01 or rejected bare enable; fall back to full setup.
        uuid_bytes = bytes.fromhex(service_uuid.replace("-", ""))[::-1]
        name_bytes = device_name.encode("utf-8")[:29]
        adv_data = bytes([0x02, 0x01, 0x06, 0x11, 0x07]) + uuid_bytes
        scan_rsp = bytes([len(name_bytes) + 1, 0x09]) + name_bytes

        # Disable Handle 0x01 before reprogramming params (Bluetooth 5.0 requires 6 bytes:
        # Enable=0x00, NumSets=0x01, Handle=0x01, Duration=0x0000, MaxEvents=0x00; ignore 0x42).
        _run_hci_cmd(["hcitool", "cmd", "0x08", "0x0039", "0x00", "0x01", "0x01", "0x00", "0x00", "0x00"])
        cmds = [
            # LE Set Extended Advertising Parameters: Handle=0x01, ADV_IND=0x0013, 60-100ms
            ["hcitool", "cmd", "0x08", "0x0036",
             "0x01", "0x13", "0x00",
             "0x60", "0x00", "0x00", "0xa0", "0x00", "0x00",
             "0x07", "0x00", "0x00",
             "0x00", "0x00", "0x00", "0x00", "0x00", "0x00",
             "0x00", "0x7f", "0x01", "0x00", "0x01", "0x00", "0x00"],
            # LE Set Extended Advertising Data: Handle=0x01
            ["hcitool", "cmd", "0x08", "0x0037",
             "0x01", "0x03", "0x01", f"0x{len(adv_data):02x}", *_hci_ext_adv_hex_bytes(adv_data)],
            # LE Set Extended Scan Response Data: Handle=0x01
            ["hcitool", "cmd", "0x08", "0x0038",
             "0x01", "0x03", "0x01", f"0x{len(scan_rsp):02x}", *_hci_ext_adv_hex_bytes(scan_rsp)],
        ]
        for cmd in cmds:
            ok, status = _run_hci_cmd(cmd)
            if not ok or (status is not None and status != 0):
                return False
        ok, status = _run_hci_cmd(enable_cmd)
        return ok and (status is None or status == 0)
    except Exception:
        return False


def _recover_h618_adapter() -> bool:
    """Recover a wedged AIC8800 / H618 HCI adapter while idle.

    Restart `aic8800-bt.service` via systemd so the spawned `hciattach` daemon
    stays in `aic8800-bt.service`'s cgroup (not `rv1126-bt-gatt.service`'s, which
    systemd cleans up right after os._exit(4)) and never blocks on inherited pipes.
    """
    if not _hci_adapter_up():
        restarted = False
        try:
            res = subprocess.run(
                ["systemctl", "restart", "aic8800-bt.service"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            restarted = (res.returncode == 0)
        except Exception:
            restarted = False
        init_script = "/usr/local/sbin/aic8800-bt-init.sh"
        if not restarted and not _hci_adapter_up() and os.path.isfile(init_script):
            try:
                subprocess.run(
                    [init_script],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
            except Exception:
                pass
    return _power_cycle_adapter()


async def maybe_await(value):
    """Await `value` only if it is awaitable.

    bless's base class declares start/stop/update_value as returning bool, but
    the BlueZ backend makes some of them coroutines. Which is which differs
    between them, and awaiting a bool raises "object bool can't be used in
    'await' expression" -- so ask rather than assume.
    """
    if asyncio.iscoroutine(value) or asyncio.isfuture(value):
        return await value
    return value


def _read_uptime_seconds() -> float | None:
    try:
        return float(open("/proc/uptime", "r", encoding="ascii").read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


_MGMT_SETTING_BITS = (
    (0, "powered"),
    (1, "connectable"),
    (2, "fast-connectable"),
    (3, "discoverable"),
    (4, "bondable"),
    (5, "link-security"),
    (6, "ssp"),
    (7, "br/edr"),
    (8, "hs"),
    (9, "le"),
    (10, "advertising"),
    (11, "secure-conn"),
    (12, "debug-keys"),
    (13, "privacy"),
    (14, "configuration"),
    (15, "static-addr"),
    (16, "phy-configuration"),
    (17, "wide-band-speech"),
    (18, "cis-central"),
    (19, "cis-peripheral"),
)

_LIBC = None


def _mgmt_call(opcode: int, index: int = 0, params: bytes = b"",
               timeout: float = 1.5) -> tuple[int, bytes] | None:
    """Query the Linux kernel Bluetooth MGMT control channel directly.

    BlueZ 5.82's interactive `btmgmt` CLI hangs until timeout when invoked under
    systemd with stdin=/dev/null (non-TTY). Talking to HCI_CHANNEL_CONTROL
    directly avoids TTY/subprocess issues and responds in <5 ms.
    """
    global _LIBC
    try:
        if _LIBC is None:
            _LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
        # AF_BLUETOOTH=31, SOCK_RAW=3, SOCK_CLOEXEC=0x80000, BTPROTO_HCI=1
        fd = _LIBC.socket(31, 3 | 0x80000, 1)
        if fd < 0:
            return None
        try:
            # struct sockaddr_hci { u16 family=31; u16 dev=0xFFFF (NONE); u16 channel=3 (CONTROL); }
            addr = struct.pack("<HHH", 31, 0xFFFF, 3)
            if _LIBC.bind(fd, addr, len(addr)) < 0:
                return None
            pkt = struct.pack("<HHH", opcode, index, len(params)) + params
            if _LIBC.write(fd, pkt, len(pkt)) != len(pkt):
                return None
            buf = ctypes.create_string_buffer(2048)
            deadline = time.monotonic() + timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                ready, _, _ = select.select([fd], [], [], rem)
                if not ready:
                    return None
                n = _LIBC.read(fd, buf, 2048)
                if n < 6:
                    continue
                data = buf.raw[:n]
                ev, ev_idx, ev_len = struct.unpack_from("<HHH", data, 0)
                payload = data[6:6 + ev_len]
                # 0x0001 = Command Complete, 0x0002 = Command Status
                if ev in (0x0001, 0x0002) and ev_idx == index and len(payload) >= 3:
                    cmd_op, status = struct.unpack_from("<HB", payload, 0)
                    if cmd_op == opcode:
                        return status, (payload[3:] if ev == 0x0001 else b"")
        finally:
            _LIBC.close(fd)
    except OSError:
        return None


def _parse_btmgmt_current_settings(text: str) -> set[str] | None:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("current settings:"):
            return set(stripped.split(":", 1)[1].split())
    return None


def _btmgmt_current_settings(hci_index: int = 0) -> set[str] | None:
    """Return active controller setting names from kernel MGMT_OP_READ_INFO."""
    reply = _mgmt_call(0x0004, hci_index)
    if reply is None:
        return None
    status, payload = reply
    if status != 0 or len(payload) < 18:
        return None
    # struct mgmt_rp_read_info: bdaddr(6), version(1), manufacturer(2),
    # supported_settings(4), current_settings(4), ...
    _ver, _mfg, _supported, current = struct.unpack_from("<BHII", payload, 6)
    return {name for bit, name in _MGMT_SETTING_BITS if current & (1 << bit)}


def _bluez_active_adv_instances() -> int | None:
    try:
        res = subprocess.run(
            ["busctl", "--system", "get-property", "org.bluez",
             "/org/bluez/hci0", "org.bluez.LEAdvertisingManager1",
             "ActiveInstances"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    parts = res.stdout.strip().split()
    if len(parts) >= 2 and parts[-1].isdigit():
        return int(parts[-1])
    return None


def _bluez_adapter_connectable() -> bool | None:
    try:
        res = subprocess.run(
            ["busctl", "--system", "get-property", "org.bluez",
             "/org/bluez/hci0", "org.bluez.Adapter1", "Connectable"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    out = res.stdout.strip().lower()
    if out.endswith("true"):
        return True
    if out.endswith("false"):
        return False
    return None


def _has_connected_ble_peer(hci_index: int = 0) -> bool:
    # 1. Kernel MGMT_OP_GET_CONNECTIONS (0x0015): fast, non-blocking, no TTY needed.
    reply = _mgmt_call(0x0015, hci_index)
    if reply is not None:
        status, payload = reply
        if status == 0 and len(payload) >= 2:
            conn_count, = struct.unpack_from("<H", payload, 0)
            return conn_count > 0
    # 2. BlueZ D-Bus Device1.Connected fallback.
    try:
        tree = subprocess.run(
            ["busctl", "--system", "tree", "--list", "org.bluez"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if tree.returncode == 0:
            for obj_path in tree.stdout.splitlines():
                obj_path = obj_path.strip()
                if not obj_path.startswith("/org/bluez/hci0/dev_"):
                    continue
                if obj_path.count("/") != 4:
                    continue
                prop = subprocess.run(
                    ["busctl", "--system", "get-property", "org.bluez",
                     obj_path, "org.bluez.Device1", "Connected"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if prop.returncode == 0 and "true" in prop.stdout.lower():
                    return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _mgmt_adv_instances(hci_index: int = 0) -> int | None:
    """Return active kernel advertising instance count via MGMT_OP_READ_ADV_FEATURES."""
    reply = _mgmt_call(0x003D, hci_index)
    if reply is None:
        return None
    status, payload = reply
    if status != 0 or len(payload) < 9:
        return None
    # struct mgmt_rp_read_adv_features: supported_flags(4), max_adv_data_len(1),
    # max_scan_rsp_len(1), max_instances(1), num_instances(1), instance[num]...
    _flags, _max_adv, _max_scan, _max_inst, num_inst = struct.unpack_from("<IBBBB", payload, 0)
    return int(num_inst)


def _power_cycle_adapter() -> bool:
    """Reset a wedged HCI controller/BlueZ adapter state via D-Bus Powered toggle."""
    try:
        r1 = subprocess.run(
            ["busctl", "--system", "set-property", "org.bluez",
             "/org/bluez/hci0", "org.bluez.Adapter1", "Powered", "b", "false"],
            capture_output=True, text=True, timeout=5,
        )
        time.sleep(1.0)
        r2 = subprocess.run(
            ["busctl", "--system", "set-property", "org.bluez",
             "/org/bluez/hci0", "org.bluez.Adapter1", "Powered", "b", "true"],
            capture_output=True, text=True, timeout=5,
        )
        time.sleep(1.5)
        return r1.returncode == 0 and r2.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_adapter_connectable() -> None:
    if _bluez_adapter_connectable() is False:
        try:
            subprocess.run(
                ["busctl", "--system", "set-property", "org.bluez",
                 "/org/bluez/hci0", "org.bluez.Adapter1", "Connectable", "b", "true"],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def check_advertising_health() -> tuple[bool, str]:
    """Verify BLE connectable advertising is truly active in BlueZ & HCI.

    Note: BlueZ 5.82 uses multi-instance advertising (MGMT_OP_ADD_ADVERTISING),
    which reports active instances via MGMT_OP_READ_ADV_FEATURES rather than
    setting the legacy MGMT_SETTING_ADVERTISING bit in MGMT_OP_READ_INFO.
    """
    instances = _bluez_active_adv_instances()
    mgmt_adv = _mgmt_adv_instances()
    connectable = _bluez_adapter_connectable()
    settings = _btmgmt_current_settings()
    summary = "ActiveInstances=%s mgmt_adv=%s AdapterConnectable=%s mgmt=%s" % (
        instances,
        mgmt_adv,
        connectable,
        sorted(settings) if settings is not None else "n/a",
    )
    if instances is not None and instances < 1:
        return False, summary
    if mgmt_adv is not None and mgmt_adv < 1:
        return False, summary
    if connectable is False:
        return False, summary
    if settings is not None:
        if "powered" not in settings or "le" not in settings or "connectable" not in settings:
            return False, summary
        if "advertising" not in settings and (mgmt_adv is None or mgmt_adv < 1):
            return False, summary
    return True, summary


def wait_for_bluez(timeout: float = 40.0, verbose: bool = True) -> bool:
    """Block until bluetoothd and the HCI controller are ready for GATT + LE adv.

    Registering a GATT application or LE advertisement before BlueZ and the
    Seekwave btseekwave driver finish cold-boot initialization can either hang
    inside RegisterApplication or silently leave advertising disabled in the
    controller even though D-Bus returned success.
    """
    deadline = time.time() + timeout
    waited = 0.0
    while time.time() < deadline:
        try:
            introspect = subprocess.run(
                ["busctl", "--system", "introspect", "org.bluez",
                 "/org/bluez/hci0"],
                capture_output=True, timeout=10).stdout
            powered = subprocess.run(
                ["busctl", "--system", "get-property", "org.bluez",
                 "/org/bluez/hci0", "org.bluez.Adapter1", "Powered"],
                capture_output=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            introspect, powered = b"", b""
        if (
            b"GattManager1" in introspect
            and b"LEAdvertisingManager1" in introspect
            and b"true" in powered
        ):
            settings = _btmgmt_current_settings()
            if settings is None or ("powered" in settings and "le" in settings):
                # On a fresh cold boot (uptime < 30s), give Seekwave btseekwave
                # a brief settling window after initial power-on before sending
                # LE Set Extended Advertising Enable.
                up = _read_uptime_seconds()
                if up is not None and up < 30.0:
                    settle = min(3.0, max(0.0, deadline - time.time()))
                    if settle > 0:
                        if verbose:
                            print("bt_gatt: cold boot (uptime=%.1fs); settling %.1fs for HCI/NV init"
                                  % (up, settle), flush=True)
                        time.sleep(settle)
                        waited += settle
                if verbose and waited > 0.5:
                    print("bt_gatt: BlueZ ready after %.1f s" % waited, flush=True)
                return True
        time.sleep(0.5)
        waited += 0.5
    return False


class GattStatus:
    def __init__(self, interval: float, verbose: bool):
        self.interval = interval
        self.verbose = verbose
        self.server = None
        self.msg_id = 0
        self.status = b"{}"
        self.capture_status = None
        self.info = b"{}"
        self.reads = 0
        self.notifies = 0
        self.cache: dict = {}
        self.running = True
        self.control = RecordingControl()
        self.preview = PreviewTransfer()
        self.recordings = RecordingsTransfer()
        self.camera_timing = CameraTimingTransfer()
        self.preview_peer_seen = False
        self._adv_recheck_needed = False
        self.mtu_observer = None

    def log(self, text: str) -> None:
        print("%s bt_gatt: %s"
              % (time.strftime("%H:%M:%S"), text), flush=True)

    # -- the GATT callbacks -------------------------------------------------

    @staticmethod
    def _uuid_of(characteristic) -> str:
        """Pull the UUID out of whatever bless handed us.

        bless's base class documents read_request_func as taking a UUID string,
        but backends/server.py:read_request calls it with the characteristic
        *object* (`return self.read_request_func(characteristic)`). Comparing
        str(object) against a UUID never matches, so every read silently
        returned an empty value -- which is exactly what Windows reported as
        "OK, 0 bytes". Accept either shape rather than depend on which one.
        """
        for attr in ("UUID", "uuid"):
            value = getattr(characteristic, attr, None)
            if value is not None:
                return str(value).lower()
        return str(characteristic).lower()

    def read_request(self, characteristic, _options=None) -> bytearray:
        """BlueZ asks for a characteristic's value here, for a Read."""
        uuid = self._uuid_of(characteristic)
        if uuid == STATUS_UUID:
            self.reads += 1
            return bytearray(self.status[:MAX_JSON])
        if uuid == INFO_UUID:
            self.reads += 1
            return bytearray(self.info[:MAX_JSON])
        if uuid == EVENT_UUID:
            return bytearray(struct.pack("<I", self.msg_id))
        if uuid == PREVIEW_DATA_UUID:
            return bytearray(_seed(self.preview.read))
        if uuid == RECORDINGS_DATA_UUID:
            return bytearray(_seed(self.recordings.read))
        if uuid == CAMERA_TIMING_DATA_UUID:
            # Return the complete bounded value, as STATUS does. BlueZ handles
            # ATT Read Blob offsets; do not slice a second time in this callback.
            return bytearray(_seed(self.camera_timing.read))
        return bytearray(b"")

    def write_request(self, characteristic, value) -> None:
        """Route explicit control and independent preview commands; no replay."""
        uuid = self._uuid_of(characteristic)
        if uuid == CONTROL_UUID:
            self.control.submit(value)
            return
        if uuid == PREVIEW_COMMAND_UUID:
            self.preview.submit(value)
            return
        if uuid == RECORDINGS_COMMAND_UUID:
            self.recordings.submit(value)
            return
        if uuid == CAMERA_TIMING_COMMAND_UUID:
            self.camera_timing.submit(value)
            return
        try:
            text = bytes(value).decode("utf-8", "replace").strip()
        except Exception:                                    # noqa: BLE001
            text = repr(value)
        self.log("write to %s: %r" % (uuid, text))
        if text == "status":
            self.msg_id += 1

    def store(self) -> None:
        """Publish the current values into the characteristics.

        update_value() notifies with the characteristic's stored `.value`, not
        with whatever read_request returns -- so the stored value has to be set
        first or every notification carries the seed value forever (observed as
        a counter stuck at 0).
        """
        for uuid, payload in ((STATUS_UUID, self.status),
                              (INFO_UUID, self.info),
                              (EVENT_UUID, struct.pack("<I", self.msg_id))):
            char = self.server.get_characteristic(uuid)
            if char is not None:
                char.value = bytearray(payload)

    # -- chunked notifications ----------------------------------------------

    def frames(self):
        """Split the status JSON into notification-sized frames.

        Reads do not work on this link: the board serves them (its read
        callback is invoked and returns the data) but Windows never receives a
        response and closes the connection with RO_E_CLOSED. Notifications do
        work -- six arrived in six seconds in testing. So the payload goes over
        notifications, chunked.

        Frame layout, 4-byte header then payload:

            0  flags   0x01 first, 0x02 last
            1  message id
            2  chunk index
            3  chunk count

        Default CHUNK=20 works at minimum ATT MTU23. Only authenticated BlueZ
        INFO ReadValue options can raise it, using the minimum across connected
        peers, bounded by characteristic value512. Wire header stays unchanged.
        """
        data = event_payload(self.status, self.capture_status, CHUNK)
        yield from mtu_frames(data, self.msg_id, CHUNK)

    async def notify_frames(self) -> int:
        char = self.server.get_characteristic(EVENT_UUID)
        if char is None:
            return 0
        sent = 0
        channels = self.mtu_observer.channels if self.mtu_observer else None
        if channels and not channels.legacy:
            # Session snapshot: a newly subscribed peer starts next message, a
            # disconnected peer's remaining fragments cannot migrate to a new FD.
            full, brief, message_id = self.status, self.capture_status, self.msg_id
            async def send_session(session):
                data = event_payload(full, brief, session.value_size)
                sent = 0
                for frame in mtu_frames(data, message_id, session.value_size):
                    if channels.legacy or not channels.send(session, frame):
                        break
                    sent += 1
                    await asyncio.sleep(FRAME_GAP)
                return sent
            counts = await asyncio.gather(*(send_session(s) for s in list(channels.sessions)))
            return sum(counts)
        # A StartNotify compatibility peer means one common20B stream for ALL
        # peers; never interleave FD frames and Value frames of different sizes.
        for frame in self.frames():
            char.value = bytearray(frame)
            try:
                await maybe_await(
                    self.server.update_value(SERVICE_UUID, EVENT_UUID))
                sent += 1
            except Exception as exc:                         # noqa: BLE001
                if self.verbose:
                    self.log("frame %d failed: %s" % (sent, exc))
                break
            # Give BlueZ a moment to hand each frame to the controller;
            # back-to-back writes overflow its queue and frames go missing.
            await asyncio.sleep(FRAME_GAP)
        return sent

    # -- setup --------------------------------------------------------------

    async def setup(self) -> None:
        self.log("creating the GATT server as %r" % DEVICE_NAME)
        await asyncio.to_thread(_ensure_adapter_connectable)
        self.server = server_class()(name=DEVICE_NAME, loop=asyncio.get_event_loop())
        self.server.read_request_func = self.read_request
        self.server.write_request_func = self.write_request

        await self.server.add_new_service(SERVICE_UUID)

        # Seed the values before registering so a client that reads
        # immediately does not get an empty characteristic.
        self.refresh()

        await self.server.add_new_characteristic(
            SERVICE_UUID, STATUS_UUID, READ, bytearray(self.status), READABLE)
        # NOTIFY only, deliberately. This is the one configuration in which a
        # Windows client managed to subscribe: with READ|NOTIFY every
        # subscription attempt died writing the CCCD with E_ABORT. The 4-byte
        # liveness read it enabled was not worth losing subscriptions over.
        await self.server.add_new_characteristic(
            SERVICE_UUID, EVENT_UUID, NOTIFY, bytearray(b"\0\0\0\0"),
            READABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, INFO_UUID, READ, bytearray(self.info), READABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, CONTROL_UUID, WRITE, bytearray(), WRITABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, PREVIEW_COMMAND_UUID, WRITE, bytearray(), WRITABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, PREVIEW_DATA_UUID, READ, bytearray(_seed(self.preview.read)), READABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, RECORDINGS_COMMAND_UUID, WRITE, bytearray(), WRITABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, RECORDINGS_DATA_UUID, READ, bytearray(_seed(self.recordings.read)), READABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, CAMERA_TIMING_COMMAND_UUID, WRITE, bytearray(), WRITABLE)
        await self.server.add_new_characteristic(
            SERVICE_UUID, CAMERA_TIMING_DATA_UUID, READ, bytearray(_seed(self.camera_timing.read)), READABLE)
        # Explicitly ensure BlueZ exports ordinary response writes; public
        # control must not trigger SMP pairing or require a phone allowlist.
        for uuid in (CONTROL_UUID, PREVIEW_COMMAND_UUID, RECORDINGS_COMMAND_UUID, CAMERA_TIMING_COMMAND_UUID):
            native = self.server.get_characteristic(uuid).gatt
            native._flags[:] = [flag for flag in native._flags
                               if flag not in ('encrypt-write', 'encrypt-authenticated-write',
                                               'secure-write', 'authorize')]
            if 'write' not in native._flags:
                native._flags.append('write')
        self.store()

        # BlueZ supplies the current ATT MTU on server AcquireNotify. FD HUP
        # invalidates that exact subscription, independent of Device1 BR/EDR.
        adapter = AcquiredNotifyAdapter(self.server, EVENT_UUID, self.log)
        try:
            await asyncio.wait_for(adapter.install(), timeout=5)
            self.mtu_observer = adapter
            original_changed = adapter.channels.changed
            def preview_peer_changed():
                original_changed()
                self._preview_peer_lifetime(adapter.channels)
            adapter.channels.changed = preview_peer_changed
        except Exception as exc:
            await adapter.close()
            self.log('MTU adapter unavailable; retain 20B Value frames: %s' % exc)

        if _needs_hci_ext_adv_fix():
            try:
                ok = await maybe_await(self.server.start())
            except Exception as exc:
                self.log("bless start() note: %s (falling back to direct HCI ext-adv)" % exc)
                ok = False
            self.log("start() -> %s" % ok)
            await asyncio.sleep(0.3)
            hci_ok = _hci_configure_ext_adv(DEVICE_NAME, SERVICE_UUID, full=True)
            self.log("hci ext-adv fix -> %s (handle=0x01, duration=infinite, interval=60-100ms)" % hci_ok)
        else:
            ok = await maybe_await(self.server.start())
            self.log("start() -> %s" % ok)
        self.log("service %s" % SERVICE_UUID)
        self.log("  status %s (read)" % STATUS_UUID)
        self.log("  event  %s (notify)" % EVENT_UUID)
        self.log("  info   %s (read)" % INFO_UUID)
        self.log("  control %s (public write, no pairing required, version 1)" % CONTROL_UUID)

    def _preview_peer_lifetime(self, channels):
        if channels and not channels.legacy:
            if channels.sessions:
                self.preview_peer_seen = True
            elif self.preview_peer_seen:
                # HUP cancels immediately through the existing subscription.
                # Legacy/no-FD clients retain the bounded inactivity deadline.
                self.preview.cancel()
                self.recordings.cancel()
                self.camera_timing.disconnect()
                self.preview_peer_seen = False
                # Re-verify controller advertising promptly after the last peer disconnects,
                # so btseekwave/BlueZ state desync recovers within seconds instead of 15s+.
                self._adv_recheck_needed = True

    def refresh(self, rec=None) -> None:
        self.preview.tick()
        self.recordings.tick()
        channels = self.mtu_observer.channels if self.mtu_observer else None
        self._preview_peer_lifetime(channels)
        if rec is None:
            rec = collector.collect(self.cache, self.msg_id + 1)
        rec['control'] = self.control.capability()
        rec['camera_timing'] = self.camera_timing.capability()
        if rec['control']['supported']:
            rec['state'] = rec['control']['state']
        # Build the identity payload from the *untrimmed* record: encode_status
        # may reduce the camera block to `connected` when the status is large.
        gloves = rec.get("gloves") or {}
        camera = rec.get("camera") or {}
        self.info = json.dumps({
            "protocol": "rvcollect_ble/1",
            "device": rec.get("device"),
            "camera": camera.get("serial", ""),
            "camera_model": camera.get("product", ""),
            "left": (gloves.get("left") or {}).get("serial", ""),
            "right": (gloves.get("right") or {}).get("serial", ""),
        }, separators=(",", ":")).encode()
        # Capture before encode_status trims optional fields for the 4080-byte cap.
        self.capture_status = capture_summary(rec)
        self.status = self.encode_status(rec)

    # The status travels through the fragmented EVENT notify stream (4-byte
    # header, 8-bit frame count, value_size bytes per frame), not through a
    # single GATT read. Keep it well inside that framing bound, but never drop
    # `control`: it carries the recording/baseline capability and the
    # `adc_baseline` report, and clients read its absence as "this board has no
    # control" (bit us on the new board: 1.7 KB status, control popped).
    STATUS_LIMIT = 4080

    def encode_status(self, rec):
        def dumps(value):
            return json.dumps(value, separators=(",", ":")).encode()

        blob = dumps(rec)
        if len(blob) <= self.STATUS_LIMIT:
            return blob
        # Trim optional detail first; control stays until everything else is
        # gone, and command history is shortened before any capability block.
        sd = rec.get('sd')
        if isinstance(sd, dict):
            rec['sd'] = {k: sd[k] for k in ('mounted', 'free_gb') if k in sd}
            blob = dumps(rec)
        cam = rec.get('camera')
        if isinstance(cam, dict) and len(blob) > self.STATUS_LIMIT:
            rec['camera'] = {k: cam[k] for k in ('connected',) if k in cam}
            blob = dumps(rec)
        control = rec.get('control')
        if isinstance(control, dict):
            while len(blob) > self.STATUS_LIMIT and len(control.get('results') or []) > 1:
                control['results'].pop(0)
                blob = dumps(rec)
        for key in ('recordings', 'preview', 'camera_timing'):
            if len(blob) <= self.STATUS_LIMIT:
                break
            if key in rec:
                rec.pop(key)
                blob = dumps(rec)
        # If custom_selection is advertised, drop redundant top-level/control recording_options
        # before risking exceeding the 4080B framed notification cap when many USB devices are attached.
        if len(blob) > self.STATUS_LIMIT and rec.get('selectable_devices') is not None:
            if 'recording_options' in rec:
                rec.pop('recording_options')
                blob = dumps(rec)
            if isinstance(control, dict) and len(blob) > self.STATUS_LIMIT and 'recording_options' in control:
                control.pop('recording_options')
                blob = dumps(rec)
        for key in ('components', 'devices', 'gloves'):
            if len(blob) <= self.STATUS_LIMIT:
                break
            if key in rec:
                rec.pop(key)
                blob = dumps(rec)
        if len(blob) > self.STATUS_LIMIT and isinstance(rec.get('selectable_devices'), list):
            for item in rec['selectable_devices']:
                if isinstance(item, dict):
                    item.pop('sv', None)
                    item.pop('cr', None)
            blob = dumps(rec)
        for key in ('selectable_devices', 'custom_selection'):
            if len(blob) <= self.STATUS_LIMIT:
                break
            if key in rec:
                rec.pop(key)
                blob = dumps(rec)
        if len(blob) > self.STATUS_LIMIT:
            blob = self.capture_status or dumps({
                'device': rec.get('device'), 'state': rec.get('state', 'unknown'), 'seq': rec.get('seq', 0)
            })
        return blob

    # -- the loop -----------------------------------------------------------

    async def run(self) -> None:
        # Bounded on purpose. Without a timeout a stuck registration hangs
        # forever and systemd never restarts it; with one, the process exits
        # non-zero and Restart=always tries again on a BlueZ that is ready.
        try:
            await asyncio.wait_for(self.setup(), timeout=SETUP_TIMEOUT)
        except asyncio.TimeoutError:
            self.log("ERROR: setup did not finish in %.0f s -- BlueZ was "
                     "probably not ready. Exiting so systemd retries."
                     % SETUP_TIMEOUT)
            # A half-registered application must not outlive this process: while
            # it stays registered, bluetoothd keeps the characteristics it
            # already published and every client then sees duplicates. SystemExit
            # can leave the event loop and its D-Bus connection alive, so the
            # process is torn down hard instead.
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(3)
        self.log("advertising as %r, %g s interval" % (DEVICE_NAME,
                                                       self.interval))
        # Verify right after startup (and periodically while idle) that the
        # controller really enabled connectable LE advertising. On RV1126B cold
        # boot, btseekwave can drop the very first advertising enable; exiting
        # non-zero triggers systemd Restart=always to re-register cleanly.
        loop = asyncio.get_running_loop()
        use_hci_ext_adv_fix = _needs_hci_ext_adv_fix()
        was_le_connected = False
        post_disconnect_ticks = 0
        post_hup_checks = 0
        hci_adv_fail_streak = 0
        next_adv_check = loop.time() + 2.5
        adv_fail_streak = 0
        adv_verified_once = False
        deadline = loop.time() + self.interval
        while self.running:
            await asyncio.sleep(max(0.0, deadline - loop.time()))
            self.msg_id += 1
            # Filesystem/USB/status probes must never block ATT write replies
            # or notification FD handling on the BLE event loop.
            rec = await asyncio.to_thread(collector.collect, self.cache, self.msg_id + 1)
            self.refresh(rec)
            if use_hci_ext_adv_fix:
                is_rec = (rec.get("state") == "RECORDING")
                if self._adv_recheck_needed:
                    self._adv_recheck_needed = False
                    # Keep checking every 1s for up to 6s after AcquireNotify HUP,
                    # in case the ACL handle closes slightly after the GATT FD.
                    post_hup_checks = max(post_hup_checks, 6)
                # Check every 1s when idle or right after HUP/disconnect, or every 5s while recording.
                need_check = (
                    (not is_rec)
                    or post_hup_checks > 0
                    or post_disconnect_ticks > 0
                    or (self.msg_id % 5 == 0)
                )
                if need_check:
                    le_conn = await asyncio.to_thread(_hci_has_le_connection)
                    if le_conn:
                        post_disconnect_ticks = 0
                        hci_adv_fail_streak = 0
                        if post_hup_checks > 0:
                            post_hup_checks -= 1
                    else:
                        just_disconnected = was_le_connected or (post_hup_checks > 0)
                        post_hup_checks = 0
                        if just_disconnected:
                            # Schedule lightweight re-enables at +3s and +6s to beat
                            # Linux 5.4 hci_request.c's 2s post-disconnect adv timeout.
                            post_disconnect_ticks = 6
                        elif post_disconnect_ticks > 0:
                            post_disconnect_ticks -= 1
                        need_post_disc_refresh = post_disconnect_ticks in (3, 1)
                        need_periodic = (self.msg_id in (3, 6)) or (self.msg_id % 15 == 0)
                        if just_disconnected or need_post_disc_refresh or need_periodic:
                            # Use full=True only on disconnect; periodic/post-disconnect
                            # refreshes use full=False (no disable blackout; auto-escalates
                            # to full=True only if the controller returns a non-zero status).
                            ok_ext = await asyncio.to_thread(
                                _hci_configure_ext_adv,
                                DEVICE_NAME,
                                SERVICE_UUID,
                                full=just_disconnected,
                            )
                            if ok_ext:
                                hci_adv_fail_streak = 0
                            else:
                                hci_adv_fail_streak += 1
                                self.log(
                                    "WARN: hci ext-adv keepalive failed (%d/3, adapter_up=%s)"
                                    % (hci_adv_fail_streak, _hci_adapter_up())
                                )
                                if hci_adv_fail_streak >= 3 and not is_rec:
                                    self.log(
                                        "ERROR: H618 BLE advertising failed 3x. "
                                        "Recovering hci0 and exiting so systemd restarts."
                                    )
                                    await asyncio.to_thread(_recover_h618_adapter)
                                    sys.stdout.flush()
                                    sys.stderr.flush()
                                    os._exit(4)
                    was_le_connected = le_conn
            # Notify unconditionally, as the one run that worked did.
            #
            # Gating on is_connected() looked tidy and was wrong: the board
            # reported "(no client)" while a Windows client was demonstrably
            # connected, so the gate would have suppressed every notification.
            # The flood it was meant to prevent turned out not to be the cause
            # of the CCCD failure either -- removing it changed nothing.
            sent = await self.notify_frames()
            if sent:
                self.notifies += sent
            if self.verbose and self.msg_id % 10 == 0:
                self.log("id=%d reads=%d frames=%d status=%d bytes"
                         % (self.msg_id, self.reads, self.notifies,
                            len(self.status)))

            now = loop.time()
            if self._adv_recheck_needed:
                self._adv_recheck_needed = False
                next_adv_check = min(next_adv_check, now + 2.5)
            if not use_hci_ext_adv_fix and now >= next_adv_check and rec.get("state") != "RECORDING":
                channels = self.mtu_observer.channels if self.mtu_observer else None
                has_sessions = bool(channels and not channels.legacy and channels.sessions)
                peer_connected = has_sessions or await asyncio.to_thread(_has_connected_ble_peer)
                if peer_connected:
                    adv_fail_streak = 0
                    next_adv_check = now + 10.0
                else:
                    ok_adv, detail = await asyncio.to_thread(check_advertising_health)
                    if ok_adv:
                        if not adv_verified_once:
                            self.log("advertising verified live (%s)" % detail)
                            adv_verified_once = True
                        adv_fail_streak = 0
                        next_adv_check = now + 15.0
                    else:
                        adv_fail_streak += 1
                        self.log("WARN: advertising check failed (%d/2): %s"
                                 % (adv_fail_streak, detail))
                        if adv_fail_streak >= 2:
                            self.log("ERROR: BLE connectable advertising is not active "
                                     "(%s). Power-cycling hci0 and exiting so systemd restarts."
                                     % detail)
                            await asyncio.to_thread(_power_cycle_adapter)
                            sys.stdout.flush()
                            sys.stderr.flush()
                            os._exit(4)
                        next_adv_check = now + 3.0

            deadline += self.interval
            if deadline < loop.time():
                # Never burst to catch up after an expensive probe or RF stall.
                deadline = loop.time() + self.interval

    async def stop(self) -> None:
        self.running = False
        await self.control.close()
        await self.preview.close()
        await self.recordings.close()
        await self.camera_timing.close()
        if self.mtu_observer:
            await self.mtu_observer.close()
        if self.server:
            try:
                await maybe_await(self.server.stop())
            except Exception:                                # noqa: BLE001
                pass


def main() -> int:
    ap = argparse.ArgumentParser(description="device status over BLE GATT")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--seconds", type=float, default=0,
                    help="stop after this long (0 = run until signalled)")
    ap.add_argument("--wait-bluez", type=float, default=60.0,
                    help="seconds to wait for BlueZ's GATT manager at start")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--once", action="store_true",
                    help="print the payloads and exit, no Bluetooth")
    args = ap.parse_args()

    if args.once:
        app = GattStatus(args.interval, args.verbose)
        app.refresh()
        print("STATUS %d bytes:" % len(app.status))
        print(" ", app.status.decode())
        print("INFO %d bytes:" % len(app.info))
        print(" ", app.info.decode())
        return 0

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = GattStatus(args.interval, args.verbose)

    # Wait for BlueZ before touching D-Bus, or the registration blocks forever.
    if not wait_for_bluez(timeout=args.wait_bluez, verbose=True):
        app.log("ERROR: no GattManager1 after %.0f s; is bluetoothd running?"
                % args.wait_bluez)
        return 3

    def bye(*_a):
        app.running = False

    try:
        signal.signal(signal.SIGTERM, bye)
        signal.signal(signal.SIGINT, bye)
    except ValueError:
        pass

    async def runner():
        task = asyncio.ensure_future(app.run())
        deadline = loop.time() + args.seconds if args.seconds else None
        try:
            # A failed run must not leave a healthy-looking process advertising
            # a dead GATT app forever. Propagate failure so systemd restarts it.
            while app.running and not task.done():
                if deadline is not None and loop.time() >= deadline:
                    app.running = False
                    break
                await asyncio.sleep(0.5)
            app.running = False
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            app.running = False
            await app.stop()

    try:
        loop.run_until_complete(runner())
    except KeyboardInterrupt:
        pass
    finally:
        loop.close()
    app.log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
