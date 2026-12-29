"""Read-only enumeration and target binding across ADB, boot ROM and rescue."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import time

from k2b_image import HERE, WINDOWS, NO_WINDOW, program, require

USB = Path('/sys/bus/usb/devices')
TARGET = '/usr/local/sbin/h618-usb-flash'
FEL = ('1f3a', 'efe8')
MODEL = 'KICKPI K2B'


def capture(argv, timeout=10):
    return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=timeout, creationflags=NO_WINDOW)


def adb_devices():
    result = capture([program('adb'), 'devices', '-l'])
    require(not result.returncode, result.stderr.strip() or 'ADB 枚举失败')
    devices = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] != 'device':
            continue
        serial = fields[0]
        port = next((f[4:] for f in fields if f.startswith('usb:')), '')
        if not WINDOWS and re.fullmatch(r'\d+-\d+(\.\d+)*', port):
            devices[serial] = port
        elif WINDOWS and ':' not in serial and not serial.startswith('emulator-'):
            # Windows adb often omits usb:... . Never invent a physical port.
            devices[serial] = None
    return devices


def select(serial=None):
    devices = adb_devices()
    if serial:
        require(serial in devices, f'未发现已授权的 ADB 设备 {serial}')
        return serial, devices[serial]
    require(devices, '没有可用的 USB ADB 设备。若已按键进入 FEL，请选择 FEL 模式')
    require(len(devices) == 1, '多个 ADB 设备，请指定目标序列号 --serial')
    return next(iter(devices.items()))


def adb_shell(serial, command, timeout=10):
    return capture([program('adb'), '-s', serial, 'shell', command], timeout)


def read_json(serial, *args):
    p = adb_shell(serial, shlex.join((TARGET, *args)))
    try:
        obj = json.loads(p.stdout.strip().splitlines()[-1])
        if p.returncode or not isinstance(obj, dict):
            raise ValueError
        return obj
    except (ValueError, IndexError) as exc:
        # Avoid echoing arm metadata (contains a one-time token).
        msg = (p.stderr or p.stdout).strip()[-260:] if args[0] != 'arm' else ''
        raise ValueError(msg or '板端未确认请求，请检查录制状态和救援程序') from exc


def board_model(serial):
    p = adb_shell(serial, 'cat /proc/device-tree/model 2>/dev/null || /usr/bin/busybox cat /proc/device-tree/model')
    require(p.stdout.strip('\0 \r\n').upper() == MODEL, '无法确认板型为 KICKPI K2B，停止操作')


def identify(serial):
    board_model(serial)
    android = adb_shell(serial, 'getprop ro.build.version.release; getprop ro.product.model; getprop ro.product.device')
    fields = android.stdout.splitlines()
    if len(fields) >= 3 and re.fullmatch(r'\d+(\.\d+)*', fields[0].strip()):
        require(re.search(r'h618|kickpi.*k2b|apollo[-_]p2', ' '.join(fields[1:3]), re.I),
                'Android 型号不匹配')
        return {'mode': 'android', 'version': fields[0].strip(), 'model': fields[1].strip()}
    try:
        return read_json(serial, 'status')
    except ValueError:
        os_rel = adb_shell(serial, 'cat /etc/os-release 2>/dev/null').stdout
        if re.search(r'\b(ubuntu|debian|armbian)\b', os_rel, re.I):
            return {'mode': 'ubuntu-without-usb-rescue'}
        raise


def check_storage(serial, size):
    # The transfer uses mmcblk0. Do not infer eMMC capacity from USB names.
    p = adb_shell(serial, 'cat /sys/class/block/mmcblk0/size; cat /sys/class/block/mmcblk0/device/type 2>/dev/null')
    fields = p.stdout.split()
    require(fields and fields[0].isdigit() and int(fields[0]) * 512 >= size,
            '无法确认目标 eMMC 容量足够，未重启')
    if len(fields) > 1:
        require(fields[1] == 'MMC', 'mmcblk0 不是板载 eMMC')
    # On some vendor Android builds the device tree parameters are unreadable.
    p = adb_shell(serial, "od -An -tx1 '/proc/device-tree/dram/dram_para[01]' 2>/dev/null")
    if not p.returncode and re.fullmatch('[0-9a-fA-F]{8}', ''.join(p.stdout.split())):
        require(int(''.join(p.stdout.split()), 16) == 3, '板载 DRAM 类型与 DDR3 引导不符')


def check_adb_target(serial, path, mode, boot_id=None):
    require(select(serial)[1] == path, 'ADB 目标端口发生变化')
    state = identify(serial)
    require(state['mode'] == mode and (not boot_id or boot_id == state.get('boot_id')),
            '目标系统或启动状态已变化，请重新检测')
    if mode == 'ubuntu':
        require(re.fullmatch(r'/dev/mmcblk\d+p1', state.get('root', '')), '根分区不是单分区 eMMC')
        require(not state.get('armed'), '板上已有待执行的升级任务，请先检查原任务')
        p = adb_shell(serial, 'cat /run/rv_capture_hub/status.json')
        require(not p.returncode and p.stdout.strip(), '无法确认板上录制状态')
        require(json.loads(p.stdout).get('state') == 'IDLE', '采集服务不处于 IDLE，不能重刷')
    elif mode == 'ubuntu-without-usb-rescue':
        p = adb_shell(serial, 'cat /run/rv_capture_hub/status.json 2>/dev/null')
        if not p.returncode and p.stdout.strip():
            try:
                status_obj = json.loads(p.stdout)
            except ValueError:
                status_obj = None
            if isinstance(status_obj, dict) and status_obj.get('state'):
                require(status_obj.get('state') == 'IDLE', '采集服务不处于 IDLE，不能重刷')
    return state


def linux_allwinner():
    result = {}
    for entry in USB.iterdir():
        if not re.fullmatch(r'\d+-\d+(\.\d+)*', entry.name):
            continue
        try:
            def read(key):
                return (entry / key).read_text().strip().lower()
            if (read('idVendor'), read('idProduct')) == FEL:
                result[entry.name] = (read('bcdDevice'), int(read('devnum')))
        except FileNotFoundError:
            continue  # USB device vanished between the two sysfs reads.
    return result


# Windows ADB omits the USB path. Match the parent USB node across the
# Android -> FEL -> Ubuntu VID/PID changes, never an interface node (&MI_).
WIN_FEL = r'USB\VID_1F3A&PID_EFE8'
WIN_ANDROID = r'USB\VID_1F3A&PID_1001'
WIN_UBUNTU = r'USB\VID_18D1&PID_D002'


def windows_boards():
    ps = r"""
$ErrorActionPreference = 'Stop'
Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -match '^USB\\VID_(1F3A&PID_(EFE8|1001)|18D1&PID_D002)\\'
} | ForEach-Object {
    $id = $_.InstanceId
    $paths = Get-PnpDeviceProperty -InstanceId $id -KeyName DEVPKEY_Device_LocationPaths -ErrorAction SilentlyContinue
    $id + '|' + ($_.HardwareID -join ',') + '|' + ($paths.Data -join ',')
}
"""
    r = capture(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps], 15)
    require(not r.returncode, 'Windows USB 枚举失败，请检查 PowerShell 和驱动')
    boards = {}
    for line in r.stdout.upper().splitlines():
        if not line.strip():
            continue
        fields = line.strip().split('|')
        require(len(fields) == 3, 'Windows 未返回完整的 USB 设备信息')
        key, hardware, paths = fields
        parent, _, serial = key.rpartition('\\')
        require(parent in (WIN_FEL, WIN_ANDROID, WIN_UBUNTU) and serial and key not in boards,
                'Windows USB 设备身份不明确')
        revision = re.search(r'REV_([A-F0-9]{4})', hardware)
        # Require a physical hub/port path. A bare VID/PID or a controller
        # name alone cannot establish that this is the device that rebooted.
        locations = tuple(sorted({x for x in paths.split(',') if re.search(r'#USB\(\d+\)$', x)}))
        boards[key] = (revision[1].lower() if revision else 'unknown', locations)
    return boards


def windows_allwinner():
    return {key: (rev, None) for key, (rev, _) in windows_boards().items()
            if key.rpartition('\\')[0] == WIN_FEL}


def windows_location(parent, serial=None, *, fel_key=None):
    boards = windows_boards()
    require(len(boards) == 1, 'Windows FEL 需且仅需一块目标板，请检查连接并断开其他开发板')
    key, (rev, paths) = next(iter(boards.items()))
    if parent == WIN_FEL:
        require(key == fel_key and rev == '02b3', 'FEL 目标设备发生变化')
        require(not adb_devices(), 'Windows FEL 请先断开其他 ADB 设备')
    else:
        parents = parent if isinstance(parent, tuple) else (parent,)
        expected_keys = {item + '\\' + serial.upper() for item in parents}
        require(key in expected_keys, 'Windows USB 序列号与 ADB 目标不一致')
    require(paths, '无法确定 Windows USB 物理端口，请检查驱动并使用原接口')
    return paths


def verify_windows_boot(serial, locations):
    require(windows_location(WIN_UBUNTU, serial) == locations,
            '已连接的板子与烧录时的 USB 物理端口不同')


def allwinner():
    return windows_allwinner() if WINDOWS else linux_allwinner()


def parse_scan(output):
    clean = re.sub(r'\x1b\[[0-9;]*m', '', output)
    ports = re.findall(r'Bus\s+(\d+),\s*Port\s+(\d+)', clean)
    require(len(ports) == 1, '烧录工具必须且只能识别一块板，请检查驱动或 USB 权限')
    require(re.search(r'Mode:\s*FEL\b', clean), '未确认 FEL 握手，请检查驱动、权限和烧录模式')
    chip = re.search(r'Chip:.*?\(0x([a-f0-9]+)\)', clean, re.I)
    require(chip and int(chip[1], 16) in (0x1823, 0x182300), '芯片编号与 H618 系列不匹配')
    return tuple(map(int, ports[0]))


def read_sid(bus, devnum):
    """Cross-check a Linux handoff when the sunxi-tools helper is installed."""
    if WINDOWS:
        return None
    helper = HERE / 'bin/linux/sunxi-fel'
    if not helper.exists():
        try:
            helper = Path(program('sunxi-fel'))
        except ValueError:
            return None
    env = os.environ.copy()
    if helper.parent == HERE / 'bin/linux':
        env['LD_LIBRARY_PATH'] = str(helper.parent)
    p = subprocess.run([str(helper), '-d', f'{bus}:{devnum}', 'sid'], env=env,
                       text=True, capture_output=True, timeout=8)
    sid = p.stdout.strip().lower()
    require(not p.returncode and re.fullmatch(r'[0-9a-f]{8}(:[0-9a-f]{8}){3}', sid)
            and int(sid.replace(':', ''), 16), '读取烧录芯片 SID 失败')
    return sid


def wait_fel(path, timeout=90, *, binary, serial=None, notify=print, stable=2.0, cancelled=None):
    """Wait for a stable Boot ROM, not the brief ff.ff U-Boot interface."""
    deadline = time.monotonic() + timeout
    candidate = None
    seen_at = 0
    hinted = False
    began = time.monotonic()
    next_update = began + 10
    while time.monotonic() < deadline:
        if cancelled and cancelled():
            raise ValueError('用户取消等待，未写盘')
        devices = allwinner()
        require(len(devices) <= 1, '检测到多个全志设备，停止以防误刷')
        current = None
        if devices:
            key, (rev, number) = next(iter(devices.items()))
            if not WINDOWS and path:
                require(key == path, '检测到的全志设备与目标端口不同')
            if rev == '02b3':
                current = key, number
            elif not hinted:
                notify(f'检测到短暂启动接口或非 FEL 接口 ({rev})，继续等待稳定 FEL')
                hinted = True
        now = time.monotonic()
        if current != candidate:
            candidate, seen_at = current, now
        if current and now - seen_at >= stable:
            p = capture([binary, 'scan', '--detailed'], 12)
            require(not p.returncode, 'FEL 探测失败，请检查 USB 权限或驱动')
            bus, port = parse_scan(p.stdout)
            if not WINDOWS:
                require((int(key.split('-')[0]), int(key.split('-')[1].split('.')[-1])) == (bus, port),
                        'OpenixCLI 与系统枚举的 USB 端口不一致')
            elif path:
                require(path == f'{bus}-{port}', 'Windows 设备地址与指定端口不一致')
            sid = read_sid(bus, number)
            if serial and sid and (re.fullmatch('[0-9a-fA-F]{16,32}', serial)
                                   or re.fullmatch(r'h618-[0-9a-fA-F]{6}', serial, re.I)):
                require(serial[-6:].lower() == sid[-6:], 'ADB 设备与 FEL 芯片序列号不符')
            require(allwinner() == devices, 'FEL 设备在握手过程中发生变化')
            target = {'bus': bus, 'port': port, 'usb_key': key, 'devnum': number, 'sid': sid}
            if WINDOWS:
                target['locations'] = windows_location(WIN_FEL, fel_key=key)
            return target
        if now >= next_update:
            notify(f'等待 FEL 握手，剩余 {int(deadline-now)} 秒。尚未写盘')
            next_update = now + 10
        if began is not None and now - began > 12:
            notify('还在等待。请按住 FEL，短按 RESET，再按住 FEL 约 10 秒后松开，保持原 USB 口')
            began = None
        time.sleep(0.25 if not WINDOWS else 0.6)
    raise ValueError('未等到稳定 FEL，未写盘。请按住 FEL 再短按 RESET，或在 Ubuntu 下选择自动升级')


def confirm_fel(target):
    require(allwinner() == {target['usb_key']: ('02b3', target['devnum'])},
            '烧录前设备发生变化，请重新检测')
    if WINDOWS:
        require(windows_location(WIN_FEL, fel_key=target['usb_key']) == target.get('locations'),
                '确认后 Windows USB 物理端口发生变化，已停止')
    if target['sid']:
        require(target['sid'] == read_sid(target['bus'], target['devnum']), '烧录前目标芯片已变化')


# Allwinner H616/H618 (sun50iw9p1) RTC GPR2 (0x07000108) FEL one-shot magic
# checked by K2B boot0, gated by R_RTC_BGR_REG (0x0701020c bit 0) when the
# Ubuntu kernel has CONFIG_RTC_DRV_SUNXI disabled.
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


def _ubuntu_enter_fel_command():
    py_cmd = shlex.join(('python3', '-c', _UBUNTU_FEL_PY))
    # Fallback when python3 is absent: use devmem/busybox devmem if available.
    devmem_cmd = (
        '(command -v devmem >/dev/null 2>&1 && DM=devmem || '
        '(command -v busybox >/dev/null 2>&1 && DM="busybox devmem")) && '
        '$DM 0x0701020c 32 0x1 && $DM 0x07000108 32 0x5aa5a55a'
    )
    arm_root = f'({py_cmd} 2>/dev/null || ({devmem_cmd}) 2>/dev/null || true)'
    arm_sudo = f'(sudo -n {py_cmd} 2>/dev/null || sudo -n sh -c {shlex.quote(devmem_cmd)} 2>/dev/null || true)'
    return (
        'PATH=/usr/sbin:/sbin:/usr/bin:/bin; '
        f'if [ "$(id -u)" -eq 0 ]; then {arm_root}; (reboot efex || reboot); '
        f'else {arm_sudo}; (sudo -n reboot efex || sudo -n reboot); fi'
    )


def enter_fel(serial, path, *, binary, timeout, notify, cancelled=None, mode='android'):
    require(mode in ('android', 'ubuntu-without-usb-rescue'), '仅支持从 Android 或无内存救援的 Ubuntu 进入 FEL')
    check_adb_target(serial, path, mode)
    require(not allwinner(), '已有全志设备处于烧录模式，请先断开其他设备')
    if WINDOWS:
        require(len(adb_devices()) == 1, 'Windows 首刷请只连接目标板')
        win_parent = WIN_ANDROID if mode == 'android' else (WIN_UBUNTU, WIN_ANDROID)
        original = windows_location(win_parent, serial)
    label = 'Android' if mode == 'android' else 'Ubuntu'
    notify(f'正在请求 {label} 进入 FEL。若板子回到 {label}，请按住 FEL，再短按 RESET')
    try:
        if mode == 'ubuntu-without-usb-rescue':
            # On old K2B Ubuntu images, CONFIG_RTC_DRV_SUNXI is disabled so the kernel ignores
            # `reboot efex` and leaves r-ahb-rtc gated off. Arm RTC GPR2 (0x07000108 = 0x5aa5a55a)
            # directly so boot0 jumps into FEL on reboot without any button press.
            res = adb_shell(serial, _ubuntu_enter_fel_command())
            if res.returncode:
                capture([program('adb'), '-s', serial, 'reboot', 'efex'])
        else:
            capture([program('adb'), '-s', serial, 'reboot', 'efex'])
    except subprocess.TimeoutExpired:
        notify('重启命令超时，等待原 USB 接口重新枚举')
    target = wait_fel(path, timeout, binary=binary, serial=serial, notify=notify, cancelled=cancelled)
    if WINDOWS:
        require(original == target.get('locations'), f'{label} 与 FEL 物理端口不一致，未写盘')
    return target
