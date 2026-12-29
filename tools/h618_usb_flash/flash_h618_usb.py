#!/usr/bin/env python3
"""KICKPI K2B USB 整盘烧录：原厂 Android / FEL 首刷、Ubuntu 内存救援更新。"""
import argparse
import ctypes
import errno
import json
import os
import queue
import threading
from pathlib import Path
import re
import secrets
import select as _select
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import time

import k2b_boot as boot
from k2b_boot import require
from k2b_image import (CHUNK, NO_WINDOW, WINDOWS, boot_for, default_manifest, metadata,
                       prepare_image, program)
from k2b_network import PROFILE
from k2b_usb import (TARGET, adb_devices, adb_shell, allwinner, board_model, capture,
                     check_adb_target, check_storage, confirm_fel, enter_fel, identify, read_json,
                     select, verify_windows_boot, wait_fel)

ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
SERVICES = 'h618-usb-adb.service rv_board_recorder.service rv1126-bt-gatt.service'


def report(message):
    print(message, file=sys.stderr, flush=True)


def wait_mode(path, expected, serial=None, boot_id=None, timeout=150, notify=report, *, locations=None):
    require(path or serial or locations, '无法确认目标板身份，禁止使用任意在线设备验收')
    label = 'Ubuntu' if expected == 'ubuntu' else '内存救援'
    started = time.monotonic()
    end = started + timeout
    next_update = started + 5
    last = '尚未重新连接'
    while True:
        now = time.monotonic()
        if now >= end:
            break
        try:
            for name, key in adb_devices().items():
                if path is not None and key != path:
                    continue
                if serial and serial != name:
                    continue
                if not re.fullmatch(r'h618-[0-9a-fA-F]{6}', name):
                    continue
                if locations:
                    verify_windows_boot(name, locations)
                state = read_json(name, 'status')
                if state['mode'] == expected and state.get('boot_id') != boot_id:
                    board_model(name)
                    notify(f'已连上 {label}（{name}）')
                    return name, state
                last = '设备尚未切换系统'
        except ERRORS as exc:
            last = str(exc)
        now = time.monotonic()
        if now >= next_update:
            notify(f'等待 {label} 重新连接（已等待 {int(now - started)} 秒，{last}）')
            next_update = now + 5
        time.sleep(1)
    if locations:
        raise ValueError(f'写入已结束，未确认原端口的目标板启动。{last}。请检查 USB 和驱动，勿直接重复写盘')
    raise ValueError(f'等待 {expected} 超时，{last}。请先检查启动情况，不要直接重复写盘')


def check_health(serial, state, meta):
    require(state.get('mode') == 'ubuntu' and state.get('root') == '/dev/mmcblk0p1',
            '系统未从目标 eMMC 根分区启动')
    p = adb_shell(serial, 'systemctl is-active ' + SERVICES)
    require(p.stdout.split() == ['active'] * 3, f'采集、蓝牙或 ADB 尚未就绪 {p.stdout.strip()}')
    p = adb_shell(serial, 'cat /run/rv_capture_hub/status.json')
    status = json.loads(p.stdout)
    versions = status['collector']
    for key, label in [('version', 'service_version'), ('sdk_ref', 'sdk_version')]:
        if meta.get(key):
            require(str(versions[label]).lstrip('v') == meta[key].lstrip('v'), f'{label} 版本不符')
    # Only parse paths from the manifest as data, never as shell syntax.
    fixes = meta.get('local_fixes_sha256', {})
    paths = []
    for name in fixes:
        require(re.fullmatch(r'collector/(\w+/)*\w+\.py', name), '不合法的 SDK 验收路径')
        paths.append('/opt/collector_sdk/' + name)
    if paths:
        result = adb_shell(serial, 'sha256sum ' + shlex.join(paths))
        hashes = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
        require(not result.returncode and hashes == list(fixes.values()), '采集程序文件校验不一致')
    p = adb_shell(serial, 'cat /sys/block/mmcblk0/mmcblk0p1/start /sys/block/mmcblk0/mmcblk0p1/size '
                  '/sys/block/mmcblk0/size')
    start, sectors, capacity = map(int, p.stdout.split())
    require(start == boot.OFFSET and sectors >= capacity * .90 and start + sectors <= capacity,
            '根分区尚未完成扩容')
    result = adb_shell(serial, 'dd if=/dev/mmcblk0 bs=1024 skip=16400 count=944 2>/dev/null | sha256sum')
    require(result.stdout.startswith(boot.BOOT1_SHA), 'eMMC 中的 Ubuntu Boot1 校验不一致')
    checked = {}
    if meta.get('network_profile') == PROFILE:
        p = adb_shell(serial, 'systemctl is-active NetworkManager systemd-resolved hostapd dnsmasq')
        require(p.stdout.split() == ['active', 'active', 'inactive', 'inactive'],
                '普通网络/DNS 未就绪，或热点服务仍在启动')
        p = adb_shell(serial, 'systemctl is-enabled hostapd dnsmasq')
        require(p.stdout.split() == ['disabled', 'disabled'], '热点服务仍会自动启动')
        checked['network_profile'] = PROFILE
    return {'serial': serial, **state, **checked, 'software_services': 'active',
            'service_version': versions['service_version'], 'sdk': versions['sdk_version'],
            'state': status.get('state'), 'verified_sdk_files': len(fixes),
            'root_gib': round(sectors / 2097152, 2), 'boot1_verified': True}


def ubuntu_health(path, expected_serial, meta, previous_id=None, notify=report, *, locations=None):
    serial, state = wait_mode(path, 'ubuntu', expected_serial, previous_id, notify=notify, locations=locations)
    notify('正在等待根分区扩容和采集服务就绪…')
    started = time.monotonic()
    deadline = started + 65
    next_update = started + 5
    while True:
        try:
            result = check_health(serial, state, meta)
            if locations:
                verify_windows_boot(serial, locations)
                result['windows_usb_location'] = locations[0]
            return result
        except ERRORS as exc:
            now = time.monotonic()
            if now >= deadline:
                raise ValueError(f'已完成写入，但开机验收未通过：{exc}') from exc
            if now >= next_update:
                notify(f'等待开机验收就绪（已等待 {int(now - started)} 秒）：{exc}')
                next_update = now + 5
            time.sleep(3)


def write_rescue(serial, meta, image, notify=report):
    adb = [program('adb'), '-s', serial]
    proc = subprocess.Popen(adb + ['shell', shlex.join((TARGET, 'receive'))],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                            creationflags=NO_WINDOW)
    forward = None
    try:
        ready_line = queue.Queue()
        threading.Thread(target=lambda: ready_line.put(proc.stdout.readline()), daemon=True).start()
        try:
            line = ready_line.get(timeout=20)
        except queue.Empty as exc:
            raise ValueError('等待内存救援接收端超时，未开始传输') from exc
        require(line, '救援接收程序没有启动')
        ready = json.loads(line)
        require(ready['disk'] == '/dev/mmcblk0' and 0 < ready['port'] < 65536,
                '内存救援目标盘或传输端口异常')
        forward = subprocess.check_output(adb + ['forward', 'tcp:0', f"tcp:{ready['port']}"],
                                          text=True, timeout=10, creationflags=NO_WINDOW).strip()
        require(forward.isdecimal(), 'ADB 端口转发失败')
        with socket.create_connection(('127.0.0.1', int(forward)), timeout=30) as data:
            data.sendall(meta['token'].encode())
            sent = 0
            last = -1
            with image.open('rb') as source:
                for chunk in iter(lambda: source.read(CHUNK), b''):
                    data.sendall(chunk)
                    sent += len(chunk)
                    percent = sent * 100 // meta['compressed_bytes']
                    if percent > last:
                        notify(f'传输压缩镜像 {percent}%')
                        last = percent
            require(sent == meta['compressed_bytes'], '发送过程中镜像长度发生变化')
            notify('等待 eMMC 写入和逐字节回读校验，请不要断电')
            # Older adbd closes both directions on FIN. Keep the socket open.
            out_box = []
            reader = threading.Thread(target=lambda: out_box.append(proc.stdout.read()), daemon=True)
            reader.start()
            started = time.monotonic()
            while True:
                remaining = 420 - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(proc.args, 420)
                try:
                    proc.wait(timeout=min(10, remaining))
                    break
                except subprocess.TimeoutExpired:
                    notify(f'正在写入并回读校验 eMMC（已等待 {int(time.monotonic() - started)} 秒），请勿断电')
            reader.join(timeout=5)
            out = out_box[0] if out_box else ''
        require(not proc.returncode and out.strip(), '写入未确认，保持供电，检查救援模式后重试同一镜像')
        result = json.loads(out.strip().splitlines()[-1])
        require(result.get('verified') is True and result.get('sha256') == meta['sha256'],
                'eMMC 完整回读校验未通过，保持供电')
        return result
    finally:
        if forward and forward.isdecimal():
            capture(adb + ['forward', '--remove', f'tcp:{forward}'])
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def run_rescue(serial, path, state, manifest, image, notify):
    # Preserve the exact on-board protocol. Extra release metadata stays on the host.
    meta = {k: manifest[k] for k in ('format', 'sha256', 'bytes', 'compressed_bytes')}
    meta['token'] = secrets.token_hex(32)
    notify('开始内存救援升级，请保持供电')
    reply = read_json(serial, 'arm', json.dumps(meta, separators=(',', ':')))
    require(reply.get('armed') and reply.get('mode') == state['mode']
            and reply.get('disk') == '/dev/mmcblk0', '救援请求没有正确绑定 eMMC')
    if state['mode'] == 'ubuntu':
        notify('进入一次性内存救援，等待同一台板子重新连接')
        adb_shell(serial, 'systemctl reboot --no-block')
        serial, state = wait_mode(path, 'rescue', serial, state.get('boot_id'), notify=notify)
    require(state.get('sha256') == meta['sha256'], '板上救援任务与所选镜像不一致')
    result = write_rescue(serial, meta, image, notify)
    notify('eMMC 完整回读 SHA-256 通过，等待 Ubuntu 启动')
    try:
        adb_shell(serial, '/usr/bin/busybox reboot -f')
    except subprocess.TimeoutExpired:
        pass
    return {'writer': 'USB ADB RAM rescue', 'write': result,
            'boot': ubuntu_health(path, serial, manifest, state.get('boot_id'), notify=notify)}


ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07]*\x07)')
OPENIX_BAR_RE = re.compile(r'\[[^\]]*\]\s*(\d{1,3})%\s*(.*)$')
OPENIX_PCT_RE = re.compile(r'(?:^|\s)(\d{1,3})%(?:\s|$)')


def _strip_ansi(text):
    return ANSI_RE.sub('', text)


def parse_openix_progress(line):
    """Parse an OpenixCLI status/progress line into (percent_or_None, clean_text)."""
    clean = _strip_ansi(line).strip()
    if not clean:
        return None, ''
    m = OPENIX_BAR_RE.search(clean)
    if m:
        pct = int(m.group(1))
        if 0 <= pct <= 100:
            msg = m.group(2).strip()
            return pct, msg
    m = OPENIX_PCT_RE.search(clean)
    if m:
        pct = int(m.group(1))
        if 0 <= pct <= 100:
            return pct, clean
    return None, clean


def _read_proc_io_bytes(proc):
    """Best-effort bytes read by a child process (Linux /proc/<pid>/io or Windows GetProcessIoCounters)."""
    if not isinstance(proc, subprocess.Popen):
        return None
    if WINDOWS:
        try:
            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ('ReadOperationCount', ctypes.c_uint64),
                    ('WriteOperationCount', ctypes.c_uint64),
                    ('OtherOperationCount', ctypes.c_uint64),
                    ('ReadTransferCount', ctypes.c_uint64),
                    ('WriteTransferCount', ctypes.c_uint64),
                    ('OtherTransferCount', ctypes.c_uint64),
                ]
            counters = IO_COUNTERS()
            handle = getattr(proc, '_handle', None)
            if handle and ctypes.windll.kernel32.GetProcessIoCounters(handle, ctypes.byref(counters)):
                return int(counters.ReadTransferCount)
        except Exception:
            return None
        return None
    try:
        for row in Path(f'/proc/{proc.pid}/io').read_text(encoding='ascii').splitlines():
            if row.startswith('rchar:'):
                return int(row.split(':', 1)[1].strip())
    except OSError:
        return None
    return None


def _run_openix_process(cmd, total_bytes, notify):
    """Run OpenixCLI and forward real-time 0-100% progress on Linux (PTY) and Windows (pipe + I/O monitor)."""
    state = {'seen_pct': False, 'last_pct': -1, 'last_stage': ''}

    def emit_line(raw_line):
        pct, detail = parse_openix_progress(raw_line)
        if pct is not None:
            state['seen_pct'] = True
            stage = detail[:32] if detail and not detail.endswith('%') else ''
            if pct != state['last_pct'] or stage != state['last_stage']:
                state['last_pct'] = pct
                state['last_stage'] = stage
                suffix = f'（{stage}）' if stage else ''
                notify(f'正在写入 eMMC {pct}%{suffix}')
        elif detail:
            notify(detail)

    stop_io = threading.Event()
    io_thread = None

    def start_io_monitor(proc):
        nonlocal io_thread
        if not total_bytes or total_bytes <= 0 or not isinstance(proc, subprocess.Popen):
            return

        def monitor():
            last_pct = -1
            last_emit = 0.0
            started = time.monotonic()
            while not stop_io.wait(0.5):
                if proc.poll() is not None or state['seen_pct']:
                    return
                read_b = _read_proc_io_bytes(proc)
                if read_b is None:
                    continue
                # Ignore initial small reads (boot firmware / headers) until raw image streaming starts.
                if read_b < 8 * 1024 * 1024:
                    continue
                pct = min(99, int(read_b * 100 // total_bytes))
                now = time.monotonic()
                if pct > last_pct or (now - last_emit >= 4.0 and pct > 0):
                    last_pct = pct
                    last_emit = now
                    elapsed = max(now - started, 0.1)
                    mb_done = read_b / (1024 * 1024)
                    mb_total = total_bytes / (1024 * 1024)
                    speed = mb_done / elapsed
                    notify(f'正在写入 eMMC {pct}%（{mb_done:.0f} / {mb_total:.0f} MiB，{speed:.1f} MiB/s）')

        io_thread = threading.Thread(target=monitor, daemon=True)
        io_thread.start()

    use_pty = not WINDOWS and subprocess.Popen is _REAL_POPEN
    if use_pty:
        try:
            import fcntl
            import pty
            import termios
            master, slave = pty.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 120, 0, 0))
            except OSError:
                pass
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave, close_fds=True)
            except BaseException:
                os.close(master)
                os.close(slave)
                raise
            os.close(slave)
            start_io_monitor(proc)
            buf = ''
            try:
                while True:
                    r, _, _ = _select.select([master], [], [], 0.25)
                    if r:
                        try:
                            chunk = os.read(master, 4096)
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                break
                            raise
                        if not chunk:
                            break
                        buf += chunk.decode('utf-8', errors='replace')
                        while True:
                            pos_r = buf.find('\r')
                            pos_n = buf.find('\n')
                            cuts = [p for p in (pos_r, pos_n) if p >= 0]
                            if not cuts:
                                break
                            cut = min(cuts)
                            emit_line(buf[:cut])
                            buf = buf[cut + 1:]
                    elif proc.poll() is not None:
                        break
                if buf.strip():
                    emit_line(buf)
                rc = proc.wait()
            finally:
                stop_io.set()
                if io_thread:
                    io_thread.join(timeout=1.0)
                os.close(master)
            return rc
        except ImportError:
            pass

    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding='utf-8', errors='replace',
                          creationflags=NO_WINDOW) as proc:
        start_io_monitor(proc)
        try:
            for line in proc.stdout:
                for segment in line.replace('\r', '\n').splitlines():
                    emit_line(segment)
            return proc.wait()
        finally:
            stop_io.set()
            if io_thread:
                io_thread.join(timeout=1.0)


_REAL_POPEN = subprocess.Popen


def raw_command(binary, firmware, image, target):
    return [binary, 'raw', str(firmware), str(image), '--mode', 'logic-offset',
            '--storage', 'sdmmc', '--logic-offset', str(boot.OFFSET),
            '--bus', str(target['bus']), '--port', str(target['port'])]


def run_fel_flash(binary, firmware, image, path, target, serial, meta, notify):
    if WINDOWS:
        require(target.get('locations'), '未绑定 Windows 物理端口，未写盘')
    confirm_fel(target)
    notify('开始整盘写入 eMMC，请勿拔线或断电')
    cmd = raw_command(binary, firmware, image, target)
    total_bytes = meta.get('bytes', 0) if isinstance(meta, dict) else 0
    if not total_bytes and image is not None:
        try:
            total_bytes = Path(image).stat().st_size
        except OSError:
            total_bytes = 0
    rc = _run_openix_process(cmd, total_bytes, notify)
    require(rc == 0, 'OpenixCLI 写入失败。请保留日志，确认板子模式后再操作')
    notify('正在写入 eMMC 100%')
    notify('写入工具已退出，等待采集系统启动并核对 Boot1 和服务')
    expected = None
    if target['sid']:
        expected = 'h618-' + target['sid'][-6:]
    elif serial and re.fullmatch('[0-9a-fA-F]{16,32}', serial):
        expected = 'h618-' + serial[-6:].lower()
    elif serial and re.fullmatch(r'h618-[0-9a-fA-F]{6}', serial, re.I):
        expected = serial.lower()
    return {'writer': 'OpenixCLI raw logic-offset', 'full_readback': False,
            'boot': ubuntu_health(path, expected, meta, notify=notify, locations=target.get('locations'))}


def tool_for(args):
    executable = program('openixcli', args.openixcli)
    result = capture([executable, '--version'])
    require(result.returncode == 0 and result.stdout.strip() == 'openixcli 0.2.4',
            '请使用本工具配套的 OpenixCLI 0.2.4')
    return executable


def decide(args):
    if args.action == 'flash-fel':
        path = args.usb_port
        require(path == 'auto' or re.fullmatch(r'\d+-\d+(\.\d+)*', path), 'USB 端口格式应为 1-1')
        require(not args.serial, '手动 FEL 请用物理端口指定目标，不能指定 ADB 序列号')
        return None, None if path == 'auto' else path, {'mode': 'fel'}
    serial, path = select(args.serial)
    state = identify(serial)
    return serial, path, state


def console_confirm(prompt):
    if not sys.stdin.isatty():
        raise ValueError('写盘需要交互确认。自动化执行请明确指定目标和 --yes')
    return input(prompt + '\n请输入 K2B 确认：').strip() == 'K2B'


def execute(args, notify=report, confirm=console_confirm, cancelled=None):
    if args.action == 'check':
        with tempfile.TemporaryDirectory(prefix='k2b-check-') as tmp:
            meta, image = prepare_image(args.manifest, Path(tmp), notify=notify)
            firmware = boot_for(image, Path(tmp), args.android_boot_firmware, args.boot_bundle)
            binary = tool_for(args)
            inspected = capture([binary, 'inspect', str(firmware)], 30)
            require(not inspected.returncode and 'boot_package.fex' in inspected.stdout
                    and 'sunxi_mbr.fex' in inspected.stdout, 'OpenixCLI 无法解析引导文件')
            return {'mode': 'offline', 'raw': meta['raw_image'], 'sha256': meta['sha256'],
                    'boot_bytes': firmware.stat().st_size, 'boot_sha256': boot.sha256(firmware),
                    'logic_offset': boot.OFFSET, 'write': False}
    serial, path, state = decide(args)
    mode = state['mode']
    if args.action == 'status':
        return {'serial': serial, 'usb_port': path, **state}
    if args.action == 'enter-fel':
        require(mode in ('android', 'ubuntu-without-usb-rescue'),
                '仅供 Android 或无内存救援的 Ubuntu 使用，新版 Ubuntu 请走内存救援')
        return enter_fel(serial, path, binary=tool_for(args), timeout=args.wait, notify=notify, mode=mode)
    require(mode in ('fel', 'android', 'ubuntu', 'rescue', 'ubuntu-without-usb-rescue'),
            '无法识别目标系统模式，请使用 FEL 首刷')
    rescue = mode in ('ubuntu', 'rescue')
    program('adb')
    if args.yes:
        require(args.serial or (mode == 'fel' and path), '--yes 必须明确指定序列号或物理端口')
    route = 'USB 内存救援' if rescue else 'FEL 首刷'
    notify(f'目标 {serial or path or "手动 FEL"}，方式 {route}。正在校验镜像')
    with tempfile.TemporaryDirectory(prefix='k2b-usb-') as tmp:
        work = Path(tmp)
        meta, image = prepare_image(args.manifest, work, rescue, notify=notify)
        if not rescue:
            binary = tool_for(args)
            firmware = boot_for(image, work, args.android_boot_firmware, args.boot_bundle)
            notify(f'Ubuntu Boot1 和 4 份分区表校验通过。引导包 {firmware.stat().st_size:,} 字节')
        if mode == 'fel':
            notify('请按住 FEL 再短按 RESET，等待 USB 稳定握手')
            target = wait_fel(path, args.wait, binary=binary, notify=notify, cancelled=cancelled)
            path = None if WINDOWS else target['usb_key']
            label = f"USB {target['bus']}-{target['port']}"
            if WINDOWS:
                label += '  ' + target['locations'][0]
            else:
                label += f"  SID {target['sid'] or '无法读取'}"
        else:
            label = f'{serial}  {path or ""}'
            check_adb_target(serial, path, mode, state.get('boot_id'))
            if mode != 'rescue':
                check_storage(serial, meta['bytes'])
            elif state.get('sha256') != meta['sha256']:
                raise ValueError('当前内存救援任务绑定了另一份镜像')
        summary = f"K2B DDR3  {label}\n{meta['raw_image']}\n{route}"
        if cancelled and cancelled():
            raise ValueError('用户取消，未写盘')
        if args.dry_run:
            return {'mode': mode, 'plan': summary, 'write': False}
        prompt = summary + '\n会清空目标板 eMMC 上的系统和数据。请确认是 K2B DDR3 测试板并拔出 TF 卡。'
        require(args.yes or confirm(prompt), '用户取消，未重启或写入')
        if rescue:
            check_adb_target(serial, path, mode, state.get('boot_id'))
            return run_rescue(serial, path, state, meta, image, notify)
        if mode in ('android', 'ubuntu-without-usb-rescue'):
            target = enter_fel(serial, path, binary=binary, timeout=args.wait, notify=notify,
                               cancelled=cancelled, mode=mode)
        if cancelled and cancelled():
            raise ValueError('用户取消，未写盘')
        return run_fel_flash(binary, firmware, image, path, target, serial, meta, notify)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--serial', help='ADB 序列号')
    sub = p.add_subparsers(dest='action', required=True)
    sub.add_parser('status', help='只读查看 ADB 设备')
    enter = sub.add_parser('enter-fel', help='只请求 Android 或无内存救援的 Ubuntu 重启到 FEL，不写盘')
    check = sub.add_parser('check', help='离线校验，不访问设备')
    auto = sub.add_parser('flash', help='自动选择 Android 或 Ubuntu 升级方式')
    fel = sub.add_parser('flash-fel', help='按键进入 FEL 首刷')
    fel.add_argument('usb_port', help='物理端口，例如 1-1，或 auto 等待唯一设备')
    for cmd in (check, auto, fel):
        cmd.add_argument('manifest', nargs='?', type=Path, default=default_manifest(),
                         help='h618-single-flash.json 或同目录下的 .img / .img.zst')
        options = cmd.add_mutually_exclusive_group()
        options.add_argument('--android-boot-firmware', type=Path, help='指定原厂完整包，自动替换 Ubuntu Boot1')
        options.add_argument('--boot-bundle', type=Path, help='指定经过校验的精简包')
    for cmd in (enter, check, auto, fel):
        cmd.add_argument('--openixcli', help='OpenixCLI 0.2.4 路径')
    for cmd in (auto, fel, enter):
        cmd.add_argument('--wait', type=int, default=90, help='等待 FEL 的秒数')
    for cmd in (auto, fel):
        group = cmd.add_mutually_exclusive_group()
        group.add_argument('--yes', action='store_true', help='确认清空指定目标的 eMMC')
        group.add_argument('--dry-run', action='store_true', help='只检查，不重启、不写盘')
    return p


def main():
    args = parser().parse_args()
    try:
        result = execute(args)
    except ERRORS as exc:
        raise SystemExit(f'H618 USB: {exc}') from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
