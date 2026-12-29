"""RV1126B image validation and single-board upgrade workflow shared by both GUIs."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import time
import zipfile

import rv1126b_monitor as monitor

HERE = Path(__file__).resolve().parent
WIN = os.name == 'nt'
LINUX_TOOL = HERE / 'linux/upgrade_tool_v2.17/upgrade_tool'
WINDOWS_TOOL = HERE / 'windows/RKDevTool_Release_v3.31/RKDevTool.exe'
DRIVER = HERE / 'windows/DriverAssitant_v5.13/DriverInstall.exe'
QUIET = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
CHUNK = 4 * 1024 * 1024
MAX_SIZE = 2**32 + 2**24
CHIP = b'F011'  # Little-endian RKFW chip field for this RV1126B image family.


class UsbNotReady(ValueError):
    """A newly enumerating USB device is not usable yet."""


class Cancelled(Exception):
    pass


def need(ok, message):
    if not ok:
        raise ValueError(message)


@dataclass(frozen=True)
class Device:
    mode: str
    key: str
    port: str = ''
    serial: str = ''

    @property
    def label(self):
        if self.port and not WIN and self.mode != 'ADB':
            return f'{self.mode}   ·   USB {self.port}'
        desc = f'{self.mode}   ·   {self.key}'
        return desc + ('   ·   USB ' + self.port if self.port and not WIN else '')


@dataclass(frozen=True)
class Image:
    path: Path
    size: int
    version: str
    sha: str = ''
    packed: bool = False
    release: str = ''
    payload_sha: str = ''
    sdk_ref: str = ''
    install_id: str = ''


def default_image():
    for folder in (HERE.parent, HERE.parent / 'release', HERE):
        raw = folder / 'update.img'
        if raw.is_file():
            return raw
        found = list(folder.glob('RV1126B_Collector_SDK_Image_*.zip'))
        if len(found) == 1:
            return found[0]
    return None


def expected_hash(text, filename):
    found = []
    for line in text.splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) == 1 or (len(fields) == 2 and fields[1].lstrip('*') in (filename, './' + filename)):
            found.append(fields[0])
    need(len(found) == 1 and re.fullmatch('[a-fA-F0-9]{64}', found[0]), '校验文件中缺少唯一的镜像 SHA-256')
    return found[0].lower()


def info(name, size, sums, report, packed):
    need(2048 < size <= MAX_SIZE, '镜像大小超出整包固件范围')
    expected = expected_hash(sums, name) if sums is not None else ''
    version = release = payload_sha = sdk_ref = install_id = ''
    if report is not None:
        data = json.loads(report)
        need(isinstance(data, dict) and data.get('complete') is True
             and str(data.get('release', '')).startswith('RV1126B')
             and data.get('image_bytes') == size, '构建报告与 RV1126B 完整镜像不符')
        digest = data.get('image_sha256')
        need(isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest) and
             (not expected or expected == digest), '构建报告与校验清单不一致')
        expected = digest
        version = str(data.get('version', ''))[:24]
        release = data['release']
        payload_sha = data.get('installer', {}).get('sha256', '')
        sdk_ref = data.get('sdk_ref', '')
        install_id = data.get('install_id', '')
    if packed:
        need(expected, '发布包缺少 update.img 校验值，请使用完整发布包')
    return size, version, expected, packed, release, payload_sha, sdk_ref, install_id


def text_file(path):
    if path.exists():
        need(path.is_file() and path.stat().st_size <= 1024**2, '镜像校验文件过大或格式错误')
        return path.read_text(encoding='utf-8-sig')
    return None


def zip_info(z):
    images = [f for f in z.infolist() if re.fullmatch(r'(?:[^/\\:]+/)?update\.img', f.filename, re.I)]
    need(len(images) == 1 and not images[0].filename.startswith(('../', './')),
         '请选择只包含一个 update.img 的 RV1126B 镜像发布包')
    member = images[0]
    prefix = member.filename[:-len('update.img')]

    def read(name):
        items = [f for f in z.infolist() if f.filename == prefix + name]
        if not items:
            return None
        need(len(items) == 1 and items[0].file_size <= 1024**2, '发布包校验文件异常')
        return z.read(items[0]).decode('utf-8-sig')
    return member, info('update.img', member.file_size, read('SHA256SUMS'), read('build-report.json'), True)


def describe(path):
    path = Path(path).resolve()
    need(path.is_file(), '请选择现有的 update.img 或镜像发布包')
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as z:
            return Image(path, *zip_info(z)[1])
    need(path.suffix.lower() == '.img', '仅支持 .img 整包镜像或 .zip 发布包')
    sums = text_file(Path(str(path) + '.sha256'))
    if sums is None:
        sums = text_file(path.with_name('SHA256SUMS'))
    report = text_file(path.with_name('build-report.json'))
    return Image(path, *info(path.name, path.stat().st_size, sums, report, False))


def stamp(path):
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def check_headers(path, size):
    with path.open('rb') as f:
        head = f.read(102)
        need(len(head) == 102 and head[:6] == b'RKFW\x66\x00' and head[21:25] == CHIP,
             '镜像型号不符，请选择 RV1126B 的 RKFW 整包镜像')
        boot, boot_size, afp, length = struct.unpack_from('<4I', head, 25)
        need(boot == 102 and boot_size > 0 and afp == boot + boot_size and length > 2052
             and afp + length + 32 == size, 'RKFW 长度错误，镜像可能被截断')
        f.seek(afp)
        table = f.read(2048)
        need(len(table) == 2048 and table[:4] == b'RKAF' and struct.unpack_from('<I', table, 4)[0] + 4 == length,
             'RKAF 分区信息异常')
        count = struct.unpack_from('<I', table, 136)[0]
        need(1 <= count <= 17, '分区数量异常')
        parts, spans = set(), []
        for i in range(count):
            pos = 140 + 112*i
            name = table[pos+32:pos+92].split(b'\0')[0]
            offset, _, blocks, used = struct.unpack_from('<4I', table, pos+96)
            end = offset + blocks*2048
            need(name and name not in parts and 2048 <= offset and not offset % 2048
                 and 0 < used <= blocks*2048 and end <= length-4, '镜像分区范围不正确')
            parts.add(name)
            spans.append((offset, end))
        spans.sort()
        need(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), '镜像分区重叠')
        need({b'boot.img', b'rootfs.img', b'idblock.img', b'userdata.img', b'uboot.img'} <= parts,
             '所选固件缺少 RV1126B 采集镜像必需分区')


@contextmanager
def verified(image, notify, cancelled):
    """Stream only the image from a ZIP. Never run or extract any bundled scripts."""
    with ExitStack() as stack:
        original = stamp(image.path)
        need(image == describe(image.path), '镜像或校验清单已更换，请重新选择')
        if image.packed:
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='rv1126b-')))
            need(shutil.disk_usage(temp).free > image.size + 64*1024**2, '临时磁盘空间不足，请预留 3 GB')
            path = temp / 'update.img'
            z = stack.enter_context(zipfile.ZipFile(image.path))
            member, _ = zip_info(z)
            source = z.open(member)
            dest = path.open('xb')
        else:
            path = image.path
            check_headers(path, image.size)
            source = path.open('rb')
            dest = None
        digest = hashlib.sha256()
        embedded = hashlib.md5()
        tail = bytearray()
        done, last = 0, -1
        try:
            with source:
                while done < image.size:
                    if cancelled():
                        raise Cancelled()
                    data = source.read(min(CHUNK, image.size-done))
                    need(data, '镜像数据不完整')
                    if dest:
                        dest.write(data)
                    digest.update(data)
                    boundary = min(len(data), max(0, image.size-32-done))
                    embedded.update(data[:boundary])
                    tail.extend(data[boundary:])
                    done += len(data)
                    percent = done * 100 // image.size
                    if percent != last:
                        notify('正在解压并校验镜像' if dest else '正在校验镜像', percent)
                        last = percent
        finally:
            if dest:
                dest.close()
        check_headers(path, image.size)
        need(stamp(image.path) == original, '校验过程中镜像发生变化')
        need(tail == embedded.hexdigest().encode(), 'RKFW 内置 MD5 校验失败，请重新获取镜像')
        actual = digest.hexdigest()
        need(not image.sha or actual == image.sha, '镜像 SHA-256 不匹配，请重新获取镜像')
        notify('镜像校验通过', 100)
        yield path, actual


def run(argv, timeout=12):
    return subprocess.run([str(x) for x in argv], capture_output=True, text=True, errors='replace',
                          timeout=timeout, creationflags=QUIET)


def parse_linux(text):
    rows = [line for line in text.splitlines() if re.search(r'\bDevNo\s*=', line, re.I)]
    count = re.search(r'connected\s*\(\s*(\d+)\s*\)', text, re.I)
    need(not count or int(count[1]) == len(rows), 'USB 枚举信息不完整，请重新检测')
    if not rows:
        need(count or re.search('not? found any rockusb|no rockusb|no devices', text, re.I),
             '无法读取 USB 列表，请检查权限和连接')
        return None
    need(len(rows) == 1, '检测到多块瑞芯微设备，请只连接目标板')
    row = rows[0]
    mode = re.search(r'\b(Loader|Maskrom)\b', row, re.I)
    loc = re.search(r'LocationID\s*=\s*([a-z0-9.:-]+)', row, re.I)
    need(re.search(r'Vid\s*=\s*(?:0x)?2207\b', row, re.I) and
         re.search(r'Pid\s*=\s*(?:0x)?110f\b', row, re.I), 'USB 设备与 RV1126B 不匹配')
    need(mode and loc, '未确认 Loader / Maskrom 模式及 USB 端口')
    serial = re.search(r'\bSerialNo\s*=\s*([a-z0-9._-]+)', row, re.I)
    return Device(mode[1].title(), 'USB ' + loc[1], serial=serial[1] if serial else '')


def scan_rockusb():
    if WIN:
        from rv1126b_windows import scan
        return scan()
    need(LINUX_TOOL.is_file() and os.access(LINUX_TOOL, os.X_OK), '缺少 upgrade_tool 或没有执行权限')
    result = run([LINUX_TOOL, 'ld'])
    target = parse_linux(result.stdout + '\n' + result.stderr)
    if target is None:
        return None
    ports = []
    for usb in Path('/sys/bus/usb/devices').glob('*-*'):
        if not (usb / 'idVendor').is_file():
            continue
        if (usb / 'idVendor').read_text().strip() == '2207' and (usb / 'idProduct').read_text().strip().lower() == '110f':
            ports.append(usb.name)
    if not ports:
        raise UsbNotReady('正在等待 RV1126B USB 物理端口就绪')
    need(len(ports) == 1, '未确认唯一的 RV1126B USB 物理端口，请重新检测')
    return Device(target.mode, target.key, ports[0], target.serial)


def adb_tool():
    if WIN:
        local = WINDOWS_TOOL.parent / 'bin/adb.exe'
        return str(local) if local.exists() else shutil.which('adb')
    local_linux = HERE / 'linux/adb'
    if local_linux.is_file() and os.access(local_linux, os.X_OK):
        return str(local_linux)
    return shutil.which('adb')


def adb_target():
    adb = adb_tool()
    if not adb:
        return None
    found = run([adb, 'devices', '-l'])
    if found.returncode:
        raise OSError('ADB 枚举失败，请检查驱动和数据线')
    targets = []
    if WIN and not any(line.split()[1:2] == ['device'] for line in found.stdout.splitlines()):
        return None
    if WIN:
        from rv1126b_windows import rock_ports
        ports = rock_ports()
    for line in found.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] != 'device':
            continue
        serial = fields[0]
        if ':' in serial or serial.startswith('emulator-'):
            continue
        if WIN:
            from rv1126b_windows import adb_location
            port = adb_location(serial, ports)
            if not port:
                continue
        else:
            port = next((f[4:] for f in fields if f.startswith('usb:')), '')
            if not re.fullmatch(r'\d+-\d+(?:\.\d+)*', port):
                continue
            sysfs = Path('/sys/bus/usb/devices') / port
            if (sysfs / 'idVendor').read_text().strip() != '2207':
                continue
        board = run([adb, '-s', serial, 'shell', 'cat /proc/device-tree/compatible /proc/device-tree/model'])
        if not board.returncode and 'rv1126b' in board.stdout.lower() and 'luckfox aura' in board.stdout.lower():
            targets.append(Device('ADB', serial, port))
    need(len(targets) <= 1, '检测到多块 RV1126B，请只连接一块目标板')
    return targets[0] if targets else None


def scan():
    return scan_rockusb() or adb_target()


def runtime_version(dev):
    if not dev or dev.mode != 'ADB':
        return ''
    try:
        reply = run([adb_tool(), '-s', dev.key, 'shell', 'cat /run/rv_capture_hub/status.json'], timeout=5)
        details = json.loads(reply.stdout)['collector']
        service, sdk = details['service_version'], details['sdk_version']
        if all(re.fullmatch(r'v?[0-9]+(?:\.[0-9]+){2}', v) for v in (service, sdk)):
            return f'当前采集服务  {service}      ·      SDK  {sdk}'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return ''


def enter_loader(dev, notify, cancelled):
    need(scan_rockusb() is None and adb_target() == dev, '目标设备已变化，请重新检测')
    adb = adb_tool()
    status = run([adb, '-s', dev.key, 'shell',
                  'if test -f /run/rv_capture_hub/status.json; then cat /run/rv_capture_hub/status.json; else echo NONE; fi'])
    need(not status.returncode and (status.stdout.strip() == 'NONE' or
         json.loads(status.stdout).get('state') == 'IDLE'), '采集服务未空闲，已阻止重启')
    if cancelled():
        raise Cancelled()
    notify('正在重启到 Loader 模式，请保持 USB 连接', None)
    started = time.monotonic()
    # The board can accept the reboot and then keep the ADB client waiting
    # until USB disappears. Send only once and check the device independently.
    try:
        reply = run([adb, '-s', dev.key, 'reboot', 'loader'], timeout=12)
    except subprocess.TimeoutExpired:
        notify('ADB 暂未返回，继续等待原端口的 Loader', None)
    else:
        if reply.returncode:
            error = (reply.stderr or reply.stdout or '').strip()
            need(re.search(r'closed|disconnect|reset by peer|broken pipe|transport error|end of file',
                           error, re.I), 'ADB 重启请求失败，未写盘。' + error[:160])
            notify('ADB 连接已断开，继续等待原端口的 Loader', None)

    deadline = started + 60
    last_report = -5
    reason = '未检测到 Loader'
    while time.monotonic() < deadline:
        if cancelled():
            raise Cancelled()
        elapsed = int(time.monotonic() - started)
        if elapsed - last_report >= 5:
            notify(f'等待 Loader 就绪  ·  已用 {elapsed} 秒，最多 60 秒', None)
            last_report = elapsed
        try:
            target = scan_rockusb()
        except (UsbNotReady, FileNotFoundError, subprocess.TimeoutExpired) as exc:
            target = None
            reason = str(exc) if isinstance(exc, UsbNotReady) else 'USB 枚举暂时无响应'
        if target:
            need(dev.port and dev.port == target.port, 'Loader 与 ADB 的 USB 端口不同，未写盘')
            if target.serial:
                need(target.serial.casefold() == dev.key.casefold(), 'Loader 与 ADB 的序列号不同，未写盘')
            if cancelled():
                raise Cancelled()
            if time.monotonic() >= deadline:
                break
            notify('Loader 已就绪  ' + target.label, None)
            return target
        time.sleep(1)
    raise ValueError(f'等待 Loader 超时，{reason}。未写盘。请刷新设备查看当前模式，勿重复发送重启命令。')


def progress(line):
    line = re.sub(r'\x1b\[[0-9;]*[A-Za-z]', '', line).strip()
    match = re.search(r'(\d{1,3})\s*%', line)
    if match and 0 <= int(match[1]) <= 100:
        return ('正在回读校验' if re.search('校验|check|verify', line, re.I) else '正在写入 eMMC', int(match[1]))
    return line, None


def linux_write(path, target, notify):
    cmd = [str(LINUX_TOOL), 'uf', str(path)]
    # Only the vendor executable needs device access. Never elevate the GUI,
    # archive processing, ADB or any scripts from a release ZIP.
    port = Path('/sys/bus/usb/devices') / target.port
    bus = int((port/'busnum').read_text())
    number = int((port/'devnum').read_text())
    node = f'/dev/bus/usb/{bus:03d}/{number:03d}'
    need(os.path.exists(node), 'USB 设备已断开，未写入')
    if os.geteuid() and not os.access(node, os.R_OK | os.W_OK):
        pkexec = shutil.which('pkexec')
        need(pkexec, '需要 USB 访问权限，请安装 polkit 或配置 RockUSB 访问权限')
        cmd.insert(0, pkexec)
    ok = False
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors='replace', bufsize=1) as proc:
        for line in proc.stdout:
            msg, pct = progress(line)
            if msg:
                notify(msg, pct)
            if re.search(r'Upgrade firmware ok\b', line, re.I):
                ok = True
        code = proc.wait()
    need(code not in (126, 127), '没有获得 USB 写入授权，请检查系统权限')
    need(code == 0 and ok, '烧录工具未确认成功，请保留日志并检查设备。不要直接重复烧录')


def wait_for_install(image, target, notify, cancelled=lambda: False):
    """Follow a single USB port and pin the ADB serial through both boots."""
    acceptance = monitor.Acceptance(image)
    adb = adb_tool()
    need(adb, '未找到 ADB，请安装 ADB 后再验收')
    need(target and target.port, '没有可核对的目标 USB 端口')
    serial = target.key if target.mode == 'ADB' else None
    started = last_contact = time.monotonic()
    stage, deadline = '首次开机', started + 300
    last_pct, last_msg, last_notice = 70, '', None
    msg = '等待原 USB 端口出现 ADB 设备'
    while True:
        if cancelled():
            raise Cancelled()
        now = time.monotonic()
        if now >= deadline or now - last_contact >= 300:
            raise ValueError(f'{stage}超时，{msg}。请检查 USB 数据线、ADB 驱动和板端安装日志')
        try:
            dev = adb_target()
            if dev:
                need(dev.port == target.port and (not serial or dev.key == serial),
                     '目标 USB 端口或序列号已变化，已停止验收')
                serial = dev.key
                reply = run([adb, '-s', serial, 'shell', monitor.PROBE], timeout=16)
                status = monitor.parse_probe(reply)
            else:
                status = None
                msg = ('等待重启后重新连接 ADB' if stage == '自动重启' else
                       '等待原 USB 端口重新连接 ADB，请保持供电')
        except (OSError, subprocess.TimeoutExpired) as exc:
            status = None
            msg = 'ADB 暂时无响应，正在重试' if isinstance(exc, subprocess.TimeoutExpired) else str(exc)[:60]
        now = time.monotonic()
        if status:
            if now >= deadline:
                raise ValueError(f'{stage}超时，请检查 USB 连接和板端状态')
            last_contact = now
            if stage == '首次开机':
                notify('已连接目标板  ' + dev.label, 72)
                stage, deadline = '自动安装', now + 1800
            pct, msg = acceptance.advance(status)
            if acceptance.completed_boot and stage == '自动安装':
                notify('自动安装成功，安装包校验值和批次匹配', 89)
                stage, deadline = '自动重启', now + 300
            if acceptance.rebooted and stage == '自动重启':
                notify('已确认安装后重启，正在核对运行版本和服务', 94)
                stage, deadline = '版本和服务校验', now + 180
            if pct == 100:
                if cancelled():
                    raise Cancelled()
                notify(msg, 100)
                return 'accepted', dev, acceptance.versions
            last_pct = max(last_pct, pct)
        if msg != last_msg or last_notice is None or now - last_notice >= 10:
            notify(f'{msg}  ·  已等待 {int(now-started)} 秒', last_pct)
            last_msg, last_notice = msg, now
        time.sleep(2)


def inspect_installed(image, selected, notify, cancelled):
    """Resume validation from ADB without entering Loader or writing anything."""
    need(describe(image.path) == image, '所选镜像信息已变化，请重新选择')
    monitor.check_image(image)
    dev = adb_target()
    need(dev, '请等待目标板通过 USB ADB 连接后再验收')
    if selected:
        need(dev.port == selected.port and (selected.mode != 'ADB' or selected == dev),
             '目标设备已更换，请先刷新设备')
    notify('只读验收 · 核对板端安装记录', 70)
    return wait_for_install(image, dev, notify, cancelled)


def execute(image, write, notify, cancelled, confirm, selected=None):
    def checking(msg, percent):
        # The image and the vendor tool each have their own 0..100 counters.
        notify(msg, percent // 10 if write else min(99, percent))

    with verified(image, checking, cancelled) as (path, digest):
        notify('SHA-256  ' + digest, None)
        if not write:
            return 'verified', digest
        key = stamp(path)
        notify('正在核对目标设备', 11)
        original = target = scan()
        need(target, '未找到目标板。请使用 Type-C 数据线连接 OTG 接口后刷新')
        need(selected is None or target == selected, '目标设备已更换，请刷新后重新确认')
        if cancelled() or not confirm(target, image, digest):
            raise Cancelled()
        if target.mode != 'ADB':
            need(scan_rockusb() == target, '目标设备或端口发生变化，已停止')
        monitor.check_image(image)
        need(adb_tool(), '未找到 ADB，无法跟踪首次安装。请先安装 ADB，尚未写盘')
        need(target.port, '无法确认目标 USB 端口，尚未写盘')
        if target.mode == 'ADB':
            target = enter_loader(target, lambda msg, _: notify(msg, 13), cancelled)
        if cancelled():
            raise Cancelled()
        need(scan_rockusb() == target, '目标设备或端口发生变化，已停止')
        need(stamp(path) == key, '确认后镜像发生变化，已停止')
        current = 15
        notify('开始烧录，请保持供电和 USB 连接', current)

        def engine(msg, percent):
            nonlocal current
            if percent is not None:
                current = max(current, 15 + min(100, percent) * 53 // 100)
            notify(msg, current)

        if WIN:
            from rv1126b_windows import write_image
            write_image(path, target, key, engine)
        else:
            linux_write(path, target, engine)
    notify('eMMC 写入完成 · 等待首次开机，请勿断电', 70)
    try:
        return wait_for_install(image, original, notify, cancelled)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f'已写入，验收未通过。{exc}。请保持供电，排查后点「只读验收」，无需重复烧录。') from exc
