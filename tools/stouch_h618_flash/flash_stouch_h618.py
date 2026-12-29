#!/usr/bin/env python3
"""STOUCH-H618 USB firmware flasher CLI & engine (Windows / Ubuntu, native Allwinner IMAGEWTY)."""
from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import select as _select
import subprocess
import sys
import tempfile
import threading
import time

from stouch_image import (
    NO_WINDOW,
    WINDOWS,
    load_manifest,
    prepare_firmware,
    program,
    require,
)
from stouch_usb import (
    adb_devices,
    adb_shell,
    allwinner_usb,
    capture,
    check_adb_ready_to_flash,
    check_stouch_board,
    confirm_fel,
    ensure_windows_fel_driver,
    enter_fel_from_adb,
    identify_adb,
    openix_scan_fel,
    select_adb,
    wait_fel,
)

ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
REQUIRED_SERVICES = (
    'rv_board_recorder.service',
    'rv1126-bt-gatt.service',
    'h618-usb-adb.service',
    'aic8800-bt.service',
)
ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07]*\x07)')
OPENIX_BAR_RE = re.compile(r'\[[^\]]*\]\s*(\d{1,3})%\s*(.*)$')
OPENIX_PCT_RE = re.compile(r'(?:^|\s)(\d{1,3})%(?:\s|$)')
_REAL_POPEN = subprocess.Popen


def report(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def parse_openix_progress(line: str) -> tuple[int | None, str]:
    clean = ANSI_RE.sub('', line).strip()
    if not clean:
        return None, ''
    m = OPENIX_BAR_RE.search(clean)
    if m:
        pct = int(m.group(1))
        if 0 <= pct <= 100:
            return pct, m.group(2).strip()
    m = OPENIX_PCT_RE.search(clean)
    if m:
        pct = int(m.group(1))
        if 0 <= pct <= 100:
            return pct, clean
    return None, clean


def _read_proc_io_bytes(proc) -> int | None:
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


def _run_openix_process(cmd: list[str], total_bytes: int, notify) -> int:
    state = {'seen_pct': False, 'last_pct': -1, 'last_stage': ''}

    def emit_line(raw_line: str) -> None:
        pct, detail = parse_openix_progress(raw_line)
        if pct is not None:
            state['seen_pct'] = True
            stage = detail[:36] if detail and not detail.endswith('%') else ''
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
                if read_b is None or read_b < 8 * 1024 * 1024:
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
            import struct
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

    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        creationflags=NO_WINDOW,
    ) as proc:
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


def openix_flash_command(binary: str, firmware: Path, target: dict, mode: str) -> list[str]:
    require(mode in ('full_erase', 'keep_data'), f'不支持的烧录模式: {mode}')
    cmd = [
        binary,
        'flash',
        str(firmware),
        '--mode', mode,
        '--verify', 'true',
        '--post-action', 'reboot',
    ]
    if target.get('bus') and target.get('port'):
        cmd.extend(['--bus', str(target['bus']), '--port', str(target['port'])])
    return cmd


def openix_binary(explicit=None) -> str:
    exe = program('openixcli', explicit)
    res = capture([exe, '--version'])
    require(res.returncode == 0 and 'openixcli' in res.stdout.lower(),
            f'OpenixCLI 不可用: {res.stderr.strip() or res.stdout.strip()}')
    return exe


def wait_for_boot(
    path: str | None,
    previous_boot_id: str | None = None,
    timeout: int = 160,
    notify=report,
    cancelled=None,
) -> tuple[str, dict]:
    """Wait for the freshly flashed STOUCH-H618 board to boot back into Ubuntu ADB."""
    started = time.monotonic()
    deadline = started + timeout
    next_msg = started + 5.0
    last = '等待设备重新枚举 ADB'

    while True:
        if cancelled and cancelled():
            raise ValueError('用户取消等待开机验收')
        now = time.monotonic()
        if now >= deadline:
            raise ValueError(f'写入已完成，但等待新系统启动超时（{last}）。请检查串口/供电，勿直接重复烧录')

        try:
            devs = adb_devices()
            for serial, dev_path in devs.items():
                if not WINDOWS and path and dev_path and dev_path != path:
                    continue
                info = identify_adb(serial)
                if previous_boot_id and info.get('boot_id') == previous_boot_id:
                    last = '设备尚未完成重启'
                    continue
                notify(f'已连上新系统（ADB {serial}，{info["dram_label"]}，eMMC {info["emmc_gib"]} GiB）')
                return serial, info
        except ERRORS as exc:
            last = str(exc)

        if now >= next_msg:
            notify(f'等待 STOUCH-H618 启动并完成首次初始化（已等待 {int(now - started)} 秒，{last}）')
            next_msg = now + 5.0
        time.sleep(1.5)


def check_post_boot_health(serial: str, meta: dict) -> dict:
    """Verify services, rootfs expansion, release version, BLE identity, and CedarVE hardware codec."""
    hw = check_stouch_board(serial)

    # 1. Verify active services & disabled legacy BLE demo
    svc_cmd = 'systemctl is-active ' + ' '.join(REQUIRED_SERVICES)
    p_svc = adb_shell(serial, svc_cmd)
    states = p_svc.stdout.split()
    require(states == ['active'] * len(REQUIRED_SERVICES),
            f'核心服务尚未全部就绪: {dict(zip(REQUIRED_SERVICES, states))}')

    p_old_ble = adb_shell(serial, 'systemctl is-active aic8800-ble-uart.service 2>/dev/null || true')
    require(p_old_ble.stdout.strip() != 'active', '原厂冲突服务 aic8800-ble-uart.service 仍在运行')

    # 2. Verify release metadata
    p_rel = adb_shell(serial, 'cat /etc/stouch-h618-release.json 2>/dev/null')
    require(not p_rel.returncode and p_rel.stdout.strip(), '缺少 /etc/stouch-h618-release.json 固件版本标记')
    rel = json.loads(p_rel.stdout)
    if meta.get('version'):
        require(rel.get('version') == meta['version'],
                f'板端固件版本不符: {rel.get("version")} != {meta["version"]}')

    # 3. Verify recorder status is IDLE and versions match
    p_st = adb_shell(serial, 'cat /run/rv_capture_hub/status.json 2>/dev/null')
    require(not p_st.returncode and p_st.stdout.strip(), '采集服务状态文件尚未生成')
    st = json.loads(p_st.stdout)
    require(st.get('state') == 'IDLE', f'采集服务未进入 IDLE（当前 {st.get("state")}）')

    # 4. Verify BLE unique identity
    p_ble = adb_shell(serial, 'cat /etc/default/rv_capture_ble 2>/dev/null')
    ble_name = ''
    for line in p_ble.stdout.splitlines():
        if line.strip().startswith('RV1126_BLE_NAME='):
            ble_name = line.strip().split('=', 1)[1].strip()
    require(ble_name.startswith('stouch-conllect-'), f'BLE 设备名未正确初始化: {ble_name!r}')

    # 5. Verify rootfs (/dev/mmcblk0p4) expanded (>= 6.0 GiB)
    p_df = adb_shell(serial, "df -B1 / | awk 'NR==2 {print $2}'")
    root_bytes = int(p_df.stdout.strip()) if p_df.stdout.strip().isdigit() else 0
    require(root_bytes >= 6 * 1024 * 1024 * 1024,
            f'根分区尚未完成首次扩容（当前 {root_bytes / 1024**3:.2f} GiB）')

    # 6. Verify CedarVE hardware transcode
    p_probe = adb_shell(serial, 'collector board --probe --json 2>/dev/null', timeout=15)
    require(not p_probe.returncode and p_probe.stdout.strip(), 'collector board --probe 执行失败')
    probe = json.loads(p_probe.stdout)
    cedar = probe.get('media_probe', {}).get('cedar', {})
    require(cedar.get('available') is True, f'CedarVE 硬件编解码未就绪: {cedar.get("reason", "unknown")}')

    # 7. Verify exFAT formatting tool exists
    p_exfat = adb_shell(serial, 'command -v mkfs.exfat')
    require(not p_exfat.returncode and p_exfat.stdout.strip(), '缺少 mkfs.exfat 工具')

    return {
        'serial': serial,
        **hw,
        'version': rel.get('version'),
        'sdk_version': rel.get('sdk_version'),
        'ble_name': ble_name,
        'recorder_state': st.get('state'),
        'root_gib': round(root_bytes / (1024 ** 3), 2),
        'cedar_ve': True,
        'services': 'all_active',
    }


def wait_post_boot_acceptance(
    path: str | None,
    meta: dict,
    previous_boot_id: str | None = None,
    notify=report,
    cancelled=None,
) -> dict:
    serial, _ = wait_for_boot(path, previous_boot_id=previous_boot_id, notify=notify, cancelled=cancelled)
    notify('正在等待首次启动扩容、CedarVE 驱动加载与采集服务验收…')
    started = time.monotonic()
    deadline = started + 90.0
    next_msg = started + 5.0
    while True:
        if cancelled and cancelled():
            raise ValueError('用户取消开机验收')
        try:
            result = check_post_boot_health(serial, meta)
            notify(
                f'自动验收通过：{result["version"]}（SDK {result["sdk_version"]}）| '
                f'BLE={result["ble_name"]} | CedarVE=OK | 根分区={result["root_gib"]} GiB'
            )
            return result
        except ERRORS as exc:
            now = time.monotonic()
            if now >= deadline:
                raise ValueError(f'固件已烧录完成，但开机自动验收未通过：{exc}') from exc
            if now >= next_msg:
                notify(f'等待开机验收就绪（已等待 {int(now - started)} 秒）：{exc}')
                next_msg = now + 5.0
            time.sleep(3.0)


def execute(args, notify=report, confirm=None, cancelled=None) -> dict:
    if args.action == 'status':
        adbs = adb_devices()
        fels = allwinner_usb()
        details = {}
        for serial, port in adbs.items():
            try:
                details[serial] = {'port': port, **identify_adb(serial)}
            except ERRORS as exc:
                details[serial] = {'port': port, 'error': str(exc)}
        return {'adb': details, 'fel': list(fels.keys())}

    if args.action == 'check':
        with tempfile.TemporaryDirectory(prefix='stouch-check-') as tmp:
            _, meta = prepare_firmware(Path(args.image), Path(tmp), notify=notify)
        notify(f'镜像校验通过：{meta["version"]}（{meta["bytes"]/1024**3:.2f} GiB，4 个分区校验和全部一致）')
        return meta

    # Flash / Flash-FEL
    binary = openix_binary(args.openixcli)
    mode = args.mode
    mode_label = '完全重装（清空板内数据）' if mode == 'full_erase' else '保留数据升级（仅更新系统镜像，保留板内用户数据）'

    serial = None
    path = None
    previous_boot_id = None

    if args.action == 'flash-fel':
        path = None if args.usb_port == 'auto' else args.usb_port
        if path:
            require(re.fullmatch(r'\d+-\d+(\.\d+)*', path), 'USB 端口格式应为 1-1')
    else:
        serial, path = select_adb(args.serial)
        info = check_adb_ready_to_flash(serial, path)
        previous_boot_id = info.get('boot_id')
        notify(
            f'目标板确认通过：STOUCH-H618（{info["model"]} / {info["dram_label"]} / '
            f'eMMC {info["emmc_gib"]} GiB / ADB {serial}）'
        )

    with tempfile.TemporaryDirectory(prefix='stouch-flash-') as tmp:
        raw_img, meta = prepare_firmware(Path(args.image), Path(tmp), notify=notify)

        if args.dry_run:
            notify('设备与固件预检全部通过（--dry-run，未执行写盘）')
            return {'dry_run': True, 'mode': mode, 'serial': serial, 'firmware': meta}

        if not args.yes:
            warn_fel = (
                '\n【防误刷提醒】手动 FEL 模式下无法区分 K2B(DDR3) 与 STOUCH-H618(LPDDR3)，'
                '请务必肉眼确认当前连接的是 STOUCH-H618 自研板！'
                if args.action == 'flash-fel' else ''
            )
            prompt = (
                f'目标设备：{("ADB " + serial) if serial else "USB FEL 手动模式"}\n'
                f'烧录固件：{meta["image"]}（{meta.get("version", "")} / SDK {meta.get("sdk_version", "")}）\n'
                f'烧录模式：{mode_label}\n'
                f'SHA-256：{meta["sha256"][:24]}…'
                f'{warn_fel}\n\n'
                '确认开始烧录？（烧录期间请勿断电或拔线）'
            )
            if confirm is not None:
                require(confirm(prompt), '用户取消烧录')
            else:
                ans = input(prompt + '\n请输入 STOUCH 确认：').strip()
                require(ans == 'STOUCH', '用户取消烧录')

        if args.action == 'flash-fel':
            notify('请只连接一块 STOUCH-H618 开发板：按住 FEL 键不放，短按 RESET 键进入烧录模式…')
            target = wait_fel(path, binary=binary, timeout=args.timeout, notify=notify, cancelled=cancelled)
        else:
            target = enter_fel_from_adb(
                serial, path, binary=binary, timeout=args.timeout, notify=notify, cancelled=cancelled
            )

        ensure_windows_fel_driver(notify=notify, cancelled=cancelled)
        if WINDOWS:
            scanned = openix_scan_fel(binary)
            if len(scanned) == 1:
                target['bus'] = scanned[0]['bus']
                target['port'] = scanned[0]['port']
        confirm_fel(target)
        cmd = openix_flash_command(binary, raw_img, target, mode)
        notify(f'开始烧录固件（{mode_label}），请勿拔线或断电…')
        rc = _run_openix_process(cmd, meta['bytes'], notify)
        require(rc == 0, 'OpenixCLI 烧录失败，请保存日志并检查连接后重试')
        notify('正在写入 eMMC 100%')
        notify('烧录与校验完成，设备正在自动重启…')

    boot_result = wait_post_boot_acceptance(
        target.get('path') or path,
        meta,
        previous_boot_id=previous_boot_id,
        notify=notify,
        cancelled=cancelled,
    )
    return {
        'writer': f'OpenixCLI IMAGEWTY ({mode})',
        'firmware': meta['version'],
        'boot': boot_result,
    }


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='STOUCH-H618 USB 固件烧录工具（原生全志 IMAGEWTY）')
    p.add_argument('--serial', help='指定目标 ADB 序列号')
    p.add_argument('--openixcli', help='指定 OpenixCLI 可执行文件路径')
    p.add_argument('--timeout', type=int, default=120, help='等待 FEL 超时秒数')
    sub = p.add_subparsers(dest='action', required=True)

    sub.add_parser('status', help='只读查看当前连接的 STOUCH-H618 / FEL 设备')

    p_chk = sub.add_parser('check', help='离线校验固件 SHA-256 与 IMAGEWTY 分区校验和')
    p_chk.add_argument('image', help='manifest.json、STOUCH-H618-*.img 或固件目录')

    p_fl = sub.add_parser('flash', help='通过 ADB 识别自研板（防误刷 K2B）并免按键进 FEL 烧录')
    p_fl.add_argument('image', help='manifest.json、STOUCH-H618-*.img 或固件目录')
    p_fl.add_argument('--mode', choices=('full_erase', 'keep_data'), default='full_erase')
    p_fl.add_argument('--dry-run', action='store_true', help='仅做设备与镜像预检，不重启不写盘')
    p_fl.add_argument('--yes', action='store_true', help='跳过交互确认')

    p_fel = sub.add_parser('flash-fel', help='空白板首刷 / 救砖（按键进入 FEL 模式）')
    p_fel.add_argument('usb_port', help='USB 物理端口（如 1-1）或 auto')
    p_fel.add_argument('image', help='manifest.json、STOUCH-H618-*.img 或固件目录')
    p_fel.add_argument('--mode', choices=('full_erase', 'keep_data'), default='full_erase')
    p_fel.add_argument('--dry-run', action='store_true', help='仅校验镜像，不写盘')
    p_fel.add_argument('--yes', action='store_true', help='跳过交互确认')

    return p


def main() -> int:
    args = parser().parse_args()
    try:
        result = execute(args)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except ERRORS as exc:
        report(f'[ERROR] {exc}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
