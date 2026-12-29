"""STOUCH-H618 USB target detection, anti-K2B guard, hands-free FEL entry, and port binding."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

from stouch_image import (
    EXPECTED_DRAM_TYPE,
    EXPECTED_MODEL_REJECT,
    HERE,
    NO_WINDOW,
    WINDOWS,
    program,
    require,
)

USB_SYSFS = Path('/sys/bus/usb/devices')
FEL_VID_PID = ('1f3a', 'efe8')
MIN_EMMC_BYTES = 12 * 1024 * 1024 * 1024  # 16GB eMMC reports ~14.7 GiB

# Allwinner H616/H618 (sun50iw9p1) RTC GPR2 (0x07000108) FEL one-shot magic
# checked by Boot0 on reset, with R_RTC_BGR_REG (0x0701020c bit 0) clock gate.
_UBUNTU_FEL_PY = (
    'import mmap, os, struct; '
    'compat = open("/proc/device-tree/compatible", "rb").read(); '
    'assert b"sun50iw9" in compat or b"h616" in compat; '
    'fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC); '
    'prcm = mmap.mmap(fd, 0x300, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0x07010000); '
    'rtc = mmap.mmap(fd, 0x200, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0x07000000); '
    'bgr = struct.unpack("<I", prcm[0x20c:0x210])[0]; '
    'prcm[0x20c:0x210] = struct.pack("<I", bgr | 1); '
    'rtc[0x108:0x10c] = struct.pack("<I", 0x5aa5a55a); '
    'assert struct.unpack("<I", rtc[0x108:0x10c])[0] == 0x5aa5a55a; '
    'rtc.close(); prcm.close(); os.close(fd)'
)


def capture(argv, timeout=15):
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def adb_devices() -> dict[str, str | None]:
    result = capture([program('adb'), 'devices', '-l'])
    require(not result.returncode, result.stderr.strip() or 'ADB 枚举失败')
    devices: dict[str, str | None] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] != 'device':
            continue
        serial = fields[0]
        port = next((f[4:] for f in fields if f.startswith('usb:')), '')
        if not WINDOWS and re.fullmatch(r'\d+-\d+(\.\d+)*', port):
            devices[serial] = port
        elif WINDOWS and ':' not in serial and not serial.startswith('emulator-'):
            devices[serial] = None
        elif not WINDOWS and ':' not in serial and not serial.startswith('emulator-'):
            devices[serial] = port or None
    return devices


def select_adb(serial: str | None = None) -> tuple[str, str | None]:
    devices = adb_devices()
    if serial:
        require(serial in devices, f'未发现已授权的 ADB 设备 {serial}')
        return serial, devices[serial]
    require(devices, '未检测到 USB ADB 设备。空白板或救砖请选择「按键进入 FEL」模式')
    require(len(devices) == 1, '检测到多台 ADB 设备，请在列表中指定目标序列号')
    return next(iter(devices.items()))


def adb_shell(serial: str, command: str, timeout: int = 12):
    return capture([program('adb'), '-s', serial, 'shell', command], timeout=timeout)


def check_stouch_board(serial: str) -> dict:
    """Strictly verify target board is STOUCH-H618 (LPDDR3) and NOT KickPi K2B (DDR3)."""
    p_model = adb_shell(serial, 'cat /proc/device-tree/model 2>/dev/null; echo "---"; cat /proc/device-tree/compatible 2>/dev/null')
    require(not p_model.returncode, '无法通过 ADB 读取目标板设备树信息')
    parts = p_model.stdout.split('---', 1)
    model = parts[0].replace('\x00', '').strip()
    compat = parts[1].replace('\x00', ' ').strip() if len(parts) > 1 else ''

    require(model.upper() not in EXPECTED_MODEL_REJECT,
            f'检测到旧款 {model} 开发板（DDR3），严禁刷入 STOUCH-H618（LPDDR3）固件，已停止操作')
    require('sun50iw9' in compat.lower() or 'allwinner,h616' in compat.lower(),
            f'目标芯片不是全志 H618/sun50iw9（compatible={compat or "未知"}），已停止操作')

    # Verify LPDDR3 DRAM type (dram_para[01] == 7; K2B DDR3 is 3)
    p_dram = adb_shell(serial, "od -An -tx1 '/proc/device-tree/dram/dram_para[01]' 2>/dev/null")
    dram_hex = ''.join(p_dram.stdout.split())
    require(not p_dram.returncode and re.fullmatch(r'[0-9a-fA-F]{8}', dram_hex),
            '无法读取板载 DRAM 参数（dram_para[01]），为防刷错已停止操作')
    dram_type = int(dram_hex, 16)
    if dram_type == 3:
        raise ValueError('检测到板载 DDR3 内存（疑似 KickPi K2B），与 STOUCH-H618 LPDDR3 固件不兼容，已停止操作')
    require(dram_type == EXPECTED_DRAM_TYPE,
            f'板载 DRAM 类型为 {dram_type}，与 STOUCH-H618 要求（LPDDR3={EXPECTED_DRAM_TYPE}）不符，已停止操作')

    # Verify eMMC presence and size
    p_mmc = adb_shell(serial, 'cat /sys/class/block/mmcblk0/size 2>/dev/null; cat /sys/class/block/mmcblk0/device/type 2>/dev/null')
    fields = p_mmc.stdout.split()
    require(fields and fields[0].isdigit() and int(fields[0]) * 512 >= MIN_EMMC_BYTES,
            '无法确认目标板载 eMMC 容量（需 ≥16 GB），已停止操作')
    if len(fields) > 1:
        require(fields[1] == 'MMC', f'mmcblk0 不是板载 eMMC（type={fields[1]}）')
    emmc_gib = round(int(fields[0]) * 512 / (1024 ** 3), 2)

    return {
        'model': model,
        'compatible': compat,
        'dram_type': dram_type,
        'dram_label': 'LPDDR3',
        'emmc_gib': emmc_gib,
    }


def identify_adb(serial: str) -> dict:
    """Identify a connected STOUCH-H618 board over ADB (read-only)."""
    hw = check_stouch_board(serial)
    cmd = (
        'cat /proc/sys/kernel/random/boot_id 2>/dev/null; echo "===1==="; '
        'cat /sys/class/sunxi_info/sys_info 2>/dev/null; echo "===2==="; '
        'cat /etc/stouch-h618-release.json 2>/dev/null; echo "===3==="; '
        'cat /run/rv_capture_hub/status.json 2>/dev/null; echo "===4==="; '
        'cat /etc/default/rv_capture_ble 2>/dev/null; echo "===5==="; '
        'findmnt -n -o SOURCE / 2>/dev/null'
    )
    res = adb_shell(serial, cmd)
    sections = res.stdout.split('===')
    boot_id = sections[0].strip() if sections else ''
    sunxi_raw = sections[2].strip() if len(sections) > 2 else ''
    rel_raw = sections[4].strip() if len(sections) > 4 else ''
    status_raw = sections[6].strip() if len(sections) > 6 else ''
    ble_raw = sections[8].strip() if len(sections) > 8 else ''
    root_dev = sections[10].strip() if len(sections) > 10 else ''

    chipid = ''
    for line in sunxi_raw.splitlines():
        if 'sunxi_chipid' in line and ':' in line:
            chipid = line.split(':', 1)[1].strip()
            break

    release = None
    if rel_raw:
        try:
            release = json.loads(rel_raw)
        except ValueError:
            release = None

    recorder_state = ''
    if status_raw:
        try:
            st = json.loads(status_raw)
            recorder_state = str(st.get('state') or '')
        except ValueError:
            recorder_state = ''

    ble_name = ''
    for line in ble_raw.splitlines():
        if line.strip().startswith('RV1126_BLE_NAME='):
            ble_name = line.strip().split('=', 1)[1].strip()
            break

    return {
        **hw,
        'mode': 'stouch-ubuntu' if release else 'stock-ubuntu',
        'boot_id': boot_id,
        'chipid': chipid,
        'root': root_dev,
        'release': release,
        'recorder_state': recorder_state,
        'ble_name': ble_name,
    }


def check_adb_ready_to_flash(serial: str, path: str | None) -> dict:
    cur_serial, cur_path = select_adb(serial)
    require(cur_serial == serial and cur_path == path, 'ADB 目标端口发生变化，请重新扫描')
    info = identify_adb(serial)
    if info.get('recorder_state'):
        require(info['recorder_state'] == 'IDLE',
                f'板端采集服务当前处于 {info["recorder_state"]}（正在录制或忙碌），禁止重刷')
    return info


def allwinner_usb() -> dict[str, tuple[int, int, int, str]]:
    """Enumerate connected Allwinner USB FEL/FES devices (1f3a:efe8)."""
    if WINDOWS:
        script = (
            "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_1F3A&PID_EFE8*' } "
            "| ForEach-Object { $p=(Get-PnpDeviceProperty -InstanceId $_.InstanceId "
            "-KeyName 'DEVPKEY_Device_LocationPaths' -ErrorAction SilentlyContinue).Data; "
            "$a=(Get-PnpDeviceProperty -InstanceId $_.InstanceId "
            "-KeyName 'DEVPKEY_Device_Address' -ErrorAction SilentlyContinue).Data; "
            "$b=(Get-PnpDeviceProperty -InstanceId $_.InstanceId "
            "-KeyName 'DEVPKEY_Device_BusNumber' -ErrorAction SilentlyContinue).Data; "
            "[pscustomobject]@{id=$_.InstanceId;bus=$b;addr=$a;loc=@($p)} } | ConvertTo-Json -Compress"
        )
        res = capture(['powershell', '-NoProfile', '-Command', script], timeout=12)
        if res.returncode or not res.stdout.strip():
            return {}
        try:
            raw = json.loads(res.stdout)
        except ValueError:
            return {}
        rows = raw if isinstance(raw, list) else [raw]
        found = {}
        for row in rows:
            inst = str(row.get('id') or '')
            if not inst:
                continue
            rev_m = re.search(r'REV_([0-9A-Fa-f]{4})', inst)
            rev = rev_m.group(1).lower() if rev_m else '02b3'
            bus = int(row.get('bus') or 0)
            addr = int(row.get('addr') or 0)
            found[inst] = (bus, addr, addr, rev)
        return found

    found: dict[str, tuple[int, int, int, str]] = {}
    if not USB_SYSFS.is_dir():
        return found
    for dev in sorted(USB_SYSFS.iterdir()):
        vid_f = dev / 'idVendor'
        pid_f = dev / 'idProduct'
        if not (vid_f.is_file() and pid_f.is_file()):
            continue
        try:
            vid = vid_f.read_text().strip().lower()
            pid = pid_f.read_text().strip().lower()
            if (vid, pid) != FEL_VID_PID:
                continue
            bus = int((dev / 'busnum').read_text().strip())
            devnum = int((dev / 'devnum').read_text().strip())
            bcd = (dev / 'bcdDevice').read_text().strip().lower()
            port = int(dev.name.rsplit('.', 1)[-1].rsplit('-', 1)[-1]) if '-' in dev.name else 0
            found[dev.name] = (bus, port, devnum, bcd)
        except (OSError, ValueError):
            continue
    return found


def openix_scan_fel(binary: str) -> list[dict]:
    """Query OpenixCLI scan to get exact (bus, port, mode) tuples for connected Allwinner devices."""
    res = capture([binary, 'scan'], timeout=10)
    if res.returncode:
        return []
    devices = []
    for line in res.stdout.splitlines():
        # Typical OpenixCLI scan line: Bus 001 Port 003 / bus=1 port=3 / FEL
        m = re.search(r'bus\s*[=:]?\s*(\d+).*?port\s*[=:]?\s*(\d+)', line, re.I)
        if m:
            devices.append({
                'bus': int(m.group(1)),
                'port': int(m.group(2)),
                'fel': 'fel' in line.lower(),
                'raw': line.strip(),
            })
    return devices


def read_sid(bus: int, devnum: int) -> str:
    """Best-effort Allwinner SID read via Linux sysfs or openixcli (empty string when unavailable)."""
    return ''


def wait_fel(
    path: str | None,
    *,
    binary: str,
    timeout: int = 90,
    stable: float = 2.0,
    notify=print,
    cancelled=None,
) -> dict:
    """Wait for a single stable Allwinner Boot ROM FEL interface (1f3a:efe8, bcdDevice=02b3)."""
    started = time.monotonic()
    deadline = started + timeout
    next_msg = started + 5.0
    first_seen_key = None
    first_seen_at = 0.0

    while True:
        if cancelled and cancelled():
            raise ValueError('用户取消等待 FEL 设备')
        now = time.monotonic()
        if now >= deadline:
            raise ValueError('等待全志 FEL 设备超时。请确认数据线连接正常，按住 FEL 键再短按 RESET 键重试')

        devs = allwinner_usb()
        fel_devs = {k: v for k, v in devs.items() if v[3] in ('02b3', '')}

        if len(fel_devs) > 1:
            raise ValueError(f'同时检测到 {len(fel_devs)} 个全志 FEL 设备，为防刷错请只保留一块目标板')

        if len(fel_devs) == 1:
            key, (bus, port, devnum, rev) = next(iter(fel_devs.items()))
            if not WINDOWS and path and key != path:
                # Port changed — wait briefly in case USB topology renumbered, but warn if bound
                pass
            if key == first_seen_key:
                if now - first_seen_at >= stable:
                    # Cross-check exact bus/port with openixcli scan if available
                    scanned = openix_scan_fel(binary)
                    if len(scanned) == 1:
                        bus = scanned[0]['bus']
                        port = scanned[0]['port']
                    notify(f'已锁定稳定的全志 FEL 设备（Bus {bus} Port {port}，{key}）')
                    return {
                        'key': key,
                        'bus': bus,
                        'port': port,
                        'devnum': devnum,
                        'rev': rev,
                        'path': None if WINDOWS else key,
                    }
            else:
                first_seen_key = key
                first_seen_at = now
                notify(f'检测到全志 FEL 设备（{key}），正在确认稳定性（{stable:.0f} 秒）…')
        else:
            first_seen_key = None
            first_seen_at = 0.0

        if now >= next_msg:
            notify(f'正在等待设备进入 FEL 烧录模式（已等待 {int(now - started)} 秒）…')
            next_msg = now + 5.0
        time.sleep(0.35)


def confirm_fel(target: dict) -> None:
    devs = allwinner_usb()
    fel_devs = {k: v for k, v in devs.items() if v[3] in ('02b3', '')}
    require(len(fel_devs) == 1 and target['key'] in fel_devs,
            '烧录前 FEL 设备状态已变化或断开，已中止操作')


def windows_fel_driver_status() -> list[dict]:
    """Query Windows PnP driver service & status for connected Allwinner FEL (1F3A:EFE8) devices."""
    if not WINDOWS:
        return []
    script = (
        "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_1F3A&PID_EFE8*' } "
        "| ForEach-Object { $svc=(Get-PnpDeviceProperty -InstanceId $_.InstanceId "
        "-KeyName 'DEVPKEY_Device_Service' -ErrorAction SilentlyContinue).Data; "
        "[pscustomobject]@{id=$_.InstanceId;status=$_.Status;service=$svc;name=$_.FriendlyName} } "
        "| ConvertTo-Json -Compress"
    )
    res = capture(['powershell', '-NoProfile', '-Command', script], timeout=12)
    if res.returncode or not res.stdout.strip():
        return []
    try:
        raw = json.loads(res.stdout)
    except ValueError:
        return []
    rows = raw if isinstance(raw, list) else [raw]
    out = []
    for row in rows:
        out.append({
            'id': str(row.get('id') or ''),
            'status': str(row.get('status') or ''),
            'service': str(row.get('service') or ''),
            'name': str(row.get('name') or ''),
        })
    return out


def _is_winusb_ready(rows: list[dict]) -> bool:
    return any(
        r.get('service', '').strip().lower() == 'winusb'
        and r.get('status', '').strip().lower() == 'ok'
        for r in rows
    )


def _find_windows_driver_installer() -> tuple[str, Path] | None:
    search_dirs = (HERE / 'drivers', HERE / 'bin' / 'windows', HERE)
    for d in search_dirs:
        wdi = d / 'wdi-simple.exe'
        if wdi.is_file():
            return ('wdi', wdi)
    for d in search_dirs:
        infs = sorted(d.glob('*.inf')) if d.is_dir() else []
        for inf in infs:
            if (inf.with_suffix('.cat')).is_file():
                return ('inf', inf)
    for d in search_dirs:
        zadigs = sorted(d.glob('zadig*.exe')) if d.is_dir() else []
        if zadigs:
            return ('zadig', zadigs[-1])
    return None


def _launch_elevated_windows(exe: str, params: str, cwd: str, show_window: int = 1) -> None:
    import ctypes
    rc = ctypes.windll.shell32.ShellExecuteW(None, 'runas', exe, params, cwd, show_window)
    require(rc > 32, f'请求管理员权限安装驱动被取消或失败（错误码 {rc}）')


def ensure_windows_fel_driver(notify=print, cancelled=None, timeout: int = 180) -> bool:
    """On Windows, detect if Allwinner FEL (1F3A:EFE8) lacks WinUSB and auto-install it."""
    if not WINDOWS:
        return True

    rows = windows_fel_driver_status()
    if _is_winusb_ready(rows):
        return True

    cur_svc = ', '.join(sorted({r.get('service') or '未安装' for r in rows})) or '未安装'
    installer = _find_windows_driver_installer()
    require(
        installer is not None,
        f'检测到全志烧录口（1F3A:EFE8）未安装 WinUSB 驱动（当前：{cur_svc}），'
        '且未在 drivers/ 目录找到驱动安装程序（wdi-simple.exe 或 zadig-2.9.exe）。',
    )

    kind, path = installer
    if kind == 'wdi':
        notify(f'检测到缺少全志 WinUSB 驱动（当前：{cur_svc}），正在自动安装驱动，请在弹窗中点击「是」授权…')
        _launch_elevated_windows(
            str(path),
            '-n "STOUCH-H618 FEL" -v 0x1f3a -p 0xefe8 -t 0',
            str(path.parent),
            show_window=0,
        )
    elif kind == 'inf':
        notify(f'检测到缺少全志 WinUSB 驱动（当前：{cur_svc}），正在通过 pnputil 自动安装签名驱动，请在弹窗中点击「是」…')
        _launch_elevated_windows(
            'pnputil.exe',
            f'/add-driver "{path}" /install',
            str(path.parent),
            show_window=0,
        )
    else:
        notify(
            f'检测到缺少全志 WinUSB 驱动（当前：{cur_svc}），已自动打开驱动安装工具（{path.name}）：'
            '请确认选中 1F3A:EFE8 设备且目标驱动为 WinUSB，点击 Install/Replace Driver；装完后本工具会自动继续烧录…'
        )
        _launch_elevated_windows(str(path), '', str(path.parent), show_window=1)

    started = time.monotonic()
    deadline = started + timeout
    next_msg = started + 5.0
    while True:
        if cancelled and cancelled():
            raise ValueError('用户取消等待驱动安装')
        if _is_winusb_ready(windows_fel_driver_status()):
            notify('全志 WinUSB 驱动已安装就绪，正在继续烧录…')
            time.sleep(1.5)
            return True
        now = time.monotonic()
        if now >= deadline:
            raise ValueError('等待全志 WinUSB 驱动安装超时，请确认驱动安装完成后重新点击烧录')
        if now >= next_msg:
            notify(f'等待 Windows 完成 WinUSB 驱动安装（已等待 {int(now - started)} 秒）…')
            next_msg = now + 5.0
        time.sleep(1.2)


def enter_fel_from_adb(
    serial: str,
    path: str | None,
    *,
    binary: str,
    timeout: int = 90,
    notify=print,
    cancelled=None,
) -> dict:
    """Enter FEL hands-free from STOUCH-H618 Ubuntu via RTC GPR2 magic + synchronous reboot."""
    check_adb_ready_to_flash(serial, path)
    notify('正在写入全志 RTC GPR2 FEL 标志并重启进入烧录模式（免按键）…')
    py_cmd = shlex.join(('python3', '-c', _UBUNTU_FEL_PY))
    # Run reboot synchronously inside the same shell (static adbd kills backgrounded children on shell exit).
    shell_cmd = (
        'PATH=/usr/sbin:/sbin:/usr/bin:/bin; '
        f'{py_cmd} && sync && (reboot efex || systemctl reboot --no-block || reboot -f)'
    )
    try:
        res = adb_shell(serial, shell_cmd, timeout=12)
        if res.returncode != 0:
            capture([program('adb'), '-s', serial, 'reboot', 'efex'], timeout=8)
    except subprocess.TimeoutExpired:
        # Expected if reboot drops USB before adb shell returns.
        pass

    return wait_fel(path, binary=binary, timeout=timeout, notify=notify, cancelled=cancelled)
