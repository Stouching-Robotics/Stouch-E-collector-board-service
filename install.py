#!/usr/bin/env python3
"""Offline auto-installer for Unified Collector SDK on Luckfox Aura RV1126B (ARM64).

Usage on board:
    python3 install.py --verify     # verify SHA-256 of every file in package
    sudo python3 install.py --check # check target board compatibility & deps
    sudo python3 install.py         # full unattended install + self-check
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import time

BUNDLE_ROOT = Path(__file__).resolve().parent
PAYLOAD = BUNDLE_ROOT / 'payload'
MANIFEST_PATH = BUNDLE_ROOT / 'MANIFEST.sha256'
META_PATH = BUNDLE_ROOT / 'RELEASE.json'

SDK_DEST = Path('/opt/collector_sdk')
SVC_DEST = Path('/opt/collector_board_service')
CLI_DEST = Path('/usr/bin/collector')
SYSTEMD_DIR = Path('/etc/systemd/system')
BLE_ENV_FILE = Path('/etc/default/rv_capture_ble')

LEGACY_SERVICES = (
    'rv_capture_hub.service',
    'rv_wrist_capture.service',
    'rv_collect.service',
    'rv_collect-sync.service',
    'rv_collect_umi.service',
    'rv1126-bt-gatt-sync.service',
)
ACTIVE_SERVICES = (
    'rv_board_recorder.service',
    'rv1126-bt-gatt.service',
)
WATCHDOG_SERVICES = (
    'adb-usb-watchdog.service',
    'bt-hci-watchdog.service',
)

# (import_name, wheel_prefix, required_for_core)
PYTHON_DEPS = (
    ('serial', 'pyserial', True),
    ('yaml', 'PyYAML', True),
    ('numpy', 'numpy', True),
    ('pyarrow', 'pyarrow', True),
    ('av', 'av', True),
    ('dbus_fast', 'dbus_fast', False),
    ('dbus_next', 'dbus_next', False),
    ('bleak', 'bleak', False),
    ('bless', 'bless', False),
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def verify_manifest() -> bool:
    if not MANIFEST_PATH.is_file():
        print(f'[ERROR] Missing manifest: {MANIFEST_PATH}')
        return False
    lines = [ln.strip() for ln in MANIFEST_PATH.read_text(encoding='utf-8').splitlines() if ln.strip()]
    checked = 0
    errors: list[str] = []
    for ln in lines:
        expected, rel = ln.split('  ', 1)
        target = BUNDLE_ROOT / rel
        if not target.is_file():
            errors.append(f'missing file: {rel}')
            continue
        actual = _sha256(target)
        if actual != expected:
            errors.append(f'checksum mismatch: {rel}')
        checked += 1
    if errors:
        print(f'[FAIL] Package verification failed ({len(errors)} errors):')
        for err in errors[:20]:
            print(f'  - {err}')
        return False
    print(f'[OK] Verified {checked} package files against MANIFEST.sha256')
    return True


def _module_importable(mod_name: str) -> bool:
    proc = subprocess.run(
        [sys.executable, '-c', f'import {mod_name}'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def check_environment() -> bool:
    ok = True
    arch = platform.machine().lower()
    py_ver = f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'
    print(f'[CHECK] Architecture : {arch}')
    print(f'[CHECK] Python       : {py_ver} ({sys.executable})')
    print(f'[CHECK] Kernel       : {platform.release()}')
    if arch not in ('aarch64', 'arm64'):
        print('[ERROR] Target machine is not aarch64/arm64.')
        ok = False
    if (sys.version_info.major, sys.version_info.minor) != (3, 13):
        print(f'[WARN] Bundled native wheels target Python 3.13; current is {py_ver}.')

    dt_compat = ''
    compat_path = Path('/proc/device-tree/compatible')
    if compat_path.is_file():
        dt_compat = compat_path.read_bytes().replace(b'\x00', b' ').decode('utf-8', 'replace').strip()
    print(f'[CHECK] DeviceTree   : {dt_compat or "unknown"}')

    for cmd_name in ('systemctl', 'ffmpeg', 'gst-launch-1.0'):
        found = shutil.which(cmd_name)
        if found:
            print(f'[CHECK] {cmd_name:14s}: {found}')
        else:
            print(f'[WARN] {cmd_name} not found in PATH')

    for sys_mod in ('dbus', 'gi'):
        present = _module_importable(sys_mod)
        print(f'[CHECK] system {sys_mod:6s}: {"ok" if present else "missing (BLE needs python3-dbus/python3-gi)"}')

    missing_py = []
    for mod_name, pkg_name, _req in PYTHON_DEPS:
        present = _module_importable(mod_name)
        if not present:
            missing_py.append(pkg_name)
    if missing_py:
        print(f'[CHECK] Missing Python packages (will install offline): {", ".join(missing_py)}')
    else:
        print('[CHECK] Python deps  : all present')

    sd_mounted = os.path.ismount('/mnt/sdcard')
    print(f'[CHECK] /mnt/sdcard  : {"mounted" if sd_mounted else "not mounted yet (non-fatal)"}')
    return ok


def _run(cmd: list[str], *, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, env=env)


def _install_offline_wheels() -> None:
    wheelhouse = PAYLOAD / 'wheelhouse'
    if not wheelhouse.is_dir():
        return
    to_install: list[Path] = []
    for mod_name, pkg_prefix, _req in PYTHON_DEPS:
        if _module_importable(mod_name):
            continue
        matches = sorted(
            p for p in wheelhouse.glob('*.whl')
            if p.name.lower().startswith(pkg_prefix.lower() + '-')
        )
        if matches:
            to_install.append(matches[-1])
        else:
            print(f'[WARN] No offline wheel found for {pkg_prefix}')
    if not to_install:
        print('[OK] All Python dependencies already installed; skipping offline wheel install.')
        return

    pip_wheels = sorted(wheelhouse.glob('pip-*.whl'))
    env = dict(os.environ)
    if pip_wheels:
        existing = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = str(pip_wheels[-1]) + (f':{existing}' if existing else '')
    print(f'[INSTALL] Installing {len(to_install)} offline Python wheel(s)...')
    cmd = [
        sys.executable, '-m', 'pip', 'install',
        '--no-index', '--no-deps', '--break-system-packages',
        '--find-links', str(wheelhouse),
        *(str(w) for w in to_install),
    ]
    _run(cmd, check=True, env=env)
    print('[OK] Offline Python dependencies installed.')


def _stop_and_clean_legacy_services() -> None:
    print('[INSTALL] Stopping existing & legacy RV1126 capture services...')
    for unit in (*WATCHDOG_SERVICES, *ACTIVE_SERVICES, *LEGACY_SERVICES):
        subprocess.run(['systemctl', 'stop', unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for unit in LEGACY_SERVICES:
        subprocess.run(['systemctl', 'disable', unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        unit_file = SYSTEMD_DIR / unit
        if unit_file.exists() or unit_file.is_symlink():
            unit_file.unlink()
            print(f'  removed legacy unit: {unit_file}')


def _atomic_replace_tree(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.parent / f'.{dest.name}.staging.{os.getpid()}'
    backup = dest.parent / f'.{dest.name}.old.{os.getpid()}'
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(src, staging, symlinks=True)
    try:
        if dest.exists():
            if backup.exists():
                shutil.rmtree(backup)
            os.replace(dest, backup)
        os.replace(staging, dest)
    except Exception:
        if backup.exists() and not dest.exists():
            os.replace(backup, dest)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _default_board_code() -> str:
    serial = ''
    sn_path = Path('/proc/device-tree/serial-number')
    if sn_path.is_file():
        serial = sn_path.read_bytes().split(b'\x00', 1)[0].decode('utf-8', 'replace').strip()
    if not serial:
        mid = Path('/etc/machine-id')
        if mid.is_file():
            serial = mid.read_text(encoding='utf-8', errors='replace').strip()
    cleaned = ''.join(ch for ch in serial.lower() if ch.isalnum())
    return cleaned[-6:] if len(cleaned) >= 6 else (cleaned or 'board')


def _ensure_ble_env() -> str:
    if BLE_ENV_FILE.is_file():
        text = BLE_ENV_FILE.read_text(encoding='utf-8', errors='replace')
        for line in text.splitlines():
            if line.strip().startswith('RV1126_BLE_NAME='):
                name = line.strip().split('=', 1)[1].strip()
                if name.lower().startswith('stouch-conllect-'):
                    print(f'[OK] Preserved existing BLE identity: {name}')
                    return name
                if name.lower().startswith('rv1126_'):
                    suffix = ''.join(ch for ch in name[7:].lower() if ch.isalnum())
                    code = suffix[-6:] if len(suffix) >= 6 else (suffix or _default_board_code())
                    migrated = f'stouch-conllect-{code}'
                    BLE_ENV_FILE.write_text(f'RV1126_BLE_NAME={migrated}\n', encoding='utf-8')
                    print(f'[INSTALL] Migrated BLE identity {name} -> {migrated}')
                    return migrated
                if name:
                    print(f'[OK] Preserved custom BLE identity: {name}')
                    return name
    ble_name = f'stouch-conllect-{_default_board_code()}'
    BLE_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    BLE_ENV_FILE.write_text(f'RV1126_BLE_NAME={ble_name}\n', encoding='utf-8')
    print(f'[INSTALL] Created {BLE_ENV_FILE}: RV1126_BLE_NAME={ble_name}')
    return ble_name


def _install_systemd_units() -> None:
    units_src = PAYLOAD / 'systemd'
    for name in (*ACTIVE_SERVICES, *WATCHDOG_SERVICES, 'rv-sdcard-hotplug@.service', 'rv-sdcard-unmount.service'):
        src = units_src / name
        if src.is_file():
            shutil.copy2(src, SYSTEMD_DIR / name)
            os.chmod(SYSTEMD_DIR / name, 0o644)

    hotplug_sh = PAYLOAD / 'board_service' / 'drivers' / 'rv-sdcard-hotplug.sh'
    if hotplug_sh.is_file():
        Path('/usr/local/sbin').mkdir(parents=True, exist_ok=True)
        shutil.copy2(hotplug_sh, Path('/usr/local/sbin/rv-sdcard-hotplug.sh'))
        os.chmod('/usr/local/sbin/rv-sdcard-hotplug.sh', 0o755)
    for watchdog_name in ('adb-usb-watchdog.py', 'bt-hci-watchdog.py'):
        watchdog_src = PAYLOAD / 'board_service' / 'drivers' / watchdog_name
        if watchdog_src.is_file():
            Path('/usr/local/bin').mkdir(parents=True, exist_ok=True)
            watchdog_dst = Path('/usr/local/bin') / watchdog_name
            shutil.copy2(watchdog_src, watchdog_dst)
            os.chmod(watchdog_dst, 0o755)
    dwc3_hook = PAYLOAD / 'board_service' / 'drivers' / '10-dwc3-stability.sh'
    if dwc3_hook.is_file():
        Path('/etc/usbdevice.d').mkdir(parents=True, exist_ok=True)
        dwc3_dst = Path('/etc/usbdevice.d/10-dwc3-stability.sh')
        shutil.copy2(dwc3_hook, dwc3_dst)
        os.chmod(dwc3_dst, 0o644)
    hotplug_rule = PAYLOAD / 'board_service' / 'drivers' / '99-rv-sdcard-hotplug.rules'
    if hotplug_rule.is_file():
        Path('/etc/udev/rules.d').mkdir(parents=True, exist_ok=True)
        shutil.copy2(hotplug_rule, Path('/etc/udev/rules.d/99-rv-sdcard-hotplug.rules'))
        os.chmod('/etc/udev/rules.d/99-rv-sdcard-hotplug.rules', 0o644)
        subprocess.run(['udevadm', 'control', '--reload-rules'], check=False)
    sysctl_conf = PAYLOAD / 'board_service' / 'drivers' / '99-rv-collect.conf'
    if sysctl_conf.is_file():
        Path('/etc/sysctl.d').mkdir(parents=True, exist_ok=True)
        shutil.copy2(sysctl_conf, Path('/etc/sysctl.d/99-rv-collect.conf'))
        os.chmod('/etc/sysctl.d/99-rv-collect.conf', 0o644)
        subprocess.run(['sysctl', '--system'], check=False)

    # Only install mnt-sdcard.mount if /mnt/sdcard is not already configured.
    fstab_text = Path('/etc/fstab').read_text(encoding='utf-8', errors='replace') if Path('/etc/fstab').is_file() else ''
    sd_mount_unit = SYSTEMD_DIR / 'mnt-sdcard.mount'
    src_mount = units_src / 'mnt-sdcard.mount'
    if src_mount.is_file() and '/mnt/sdcard' not in fstab_text and not sd_mount_unit.exists():
        shutil.copy2(src_mount, sd_mount_unit)
        os.chmod(sd_mount_unit, 0o644)
        print('[INSTALL] Installed mnt-sdcard.mount')
    else:
        print('[OK] Preserved existing /mnt/sdcard mount configuration')


def _query_recorder_status(timeout_s: float = 12.0) -> dict | None:
    sock_path = '/run/rv_capture_hub/control.sock'
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if os.path.exists(sock_path):
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(3.0)
                    s.connect(sock_path)
                    s.sendall(b'{"action":"status"}\n')
                    buf = b''
                    while not buf.endswith(b'\n'):
                        chunk = s.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                reply = json.loads(buf.decode('utf-8'))
                st = reply.get('status', {})
                if st.get('state') in ('IDLE', 'RECORDING'):
                    return st
            except OSError:
                pass
        time.sleep(0.3)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description='RV1126B Unified Collector SDK offline auto-installer')
    parser.add_argument('--verify', action='store_true', help='Verify package SHA-256 manifest and exit')
    parser.add_argument('--check', action='store_true', help='Check target board compatibility and exit')
    parser.add_argument('--skip-verify', action='store_true', help='Skip SHA-256 check during install')
    parser.add_argument('--no-start', action='store_true', help='Install files & enable units without starting services')
    args = parser.parse_args()

    if META_PATH.is_file():
        meta = json.loads(META_PATH.read_text(encoding='utf-8'))
        print(f"=== {meta.get('name', 'RV1126B Collector SDK')} ({meta.get('version', '')}) ===")

    if args.verify:
        return 0 if verify_manifest() else 1

    if args.check:
        ok_v = True if args.skip_verify else verify_manifest()
        ok_e = check_environment()
        return 0 if (ok_v and ok_e) else 1

    if os.geteuid() != 0:
        print('[ERROR] Installation must be run as root (use sudo).')
        return 1

    if not args.skip_verify and not verify_manifest():
        return 1
    if not check_environment():
        return 1

    _stop_and_clean_legacy_services()
    _install_offline_wheels()

    print(f'[INSTALL] Installing Collector SDK -> {SDK_DEST}')
    _atomic_replace_tree(PAYLOAD / 'collector_sdk', SDK_DEST)
    for rel_bin in (
        'vendor/serial_reader/bin/aarch64/collector-serial-reader',
        'vendor/rockchip/bin/aarch64/collector-mpp-worker',
    ):
        bin_path = SDK_DEST / rel_bin
        if bin_path.is_file():
            os.chmod(bin_path, 0o755)

    print(f'[INSTALL] Installing Board Service -> {SVC_DEST}')
    _atomic_replace_tree(PAYLOAD / 'board_service', SVC_DEST)
    os.chmod(SVC_DEST / 'board_recorder.py', 0o755)
    load_script = SVC_DEST / 'drivers' / 'load_glove_module.sh'
    if load_script.is_file():
        os.chmod(load_script, 0o755)

    cli_src = PAYLOAD / 'bin' / 'collector'
    shutil.copy2(cli_src, CLI_DEST)
    os.chmod(CLI_DEST, 0o755)
    print(f'[INSTALL] Installed CLI -> {CLI_DEST}')

    ffmpeg_src = PAYLOAD / 'bin' / 'ffmpeg'
    ffmpeg_dst = Path('/usr/bin/ffmpeg')
    if ffmpeg_src.is_file() and not (ffmpeg_dst.is_file() and os.access(ffmpeg_dst, os.X_OK)):
        shutil.copy2(ffmpeg_src, ffmpeg_dst)
        os.chmod(ffmpeg_dst, 0o755)
        print(f'[INSTALL] Installed bundled ARM64 ffmpeg -> {ffmpeg_dst}')

    # Install cdc_acm.ko into kernel extra modules directory if matching kernel dir exists.
    krel = platform.release()
    cdc_src = SVC_DEST / 'drivers' / 'cdc_acm.ko'
    kmod_dir = Path('/lib/modules') / krel
    if cdc_src.is_file() and kmod_dir.is_dir():
        extra_dir = kmod_dir / 'extra'
        extra_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cdc_src, extra_dir / 'cdc_acm.ko')

    ble_name = _ensure_ble_env()
    _install_systemd_units()
    # The system timer and manual fstrim commands share the same interlock.
    trim_setup = SVC_DEST / 'drivers' / 'install_fstrim_guard.py'
    if Path('/usr/sbin/fstrim').is_file():
        _run([sys.executable, '-ISB', str(trim_setup)], check=True)
        print('[OK] Installed recording-aware fstrim guard.')
    else:
        print('[INFO] No system fstrim program installed.')

    # Apply validated SWT6621S SHARE/TDD +8 dBm Bluetooth radio config on Luckfox Aura boards.
    bt_cfg = SVC_DEST / 'bluetooth' / 'configure_bluetooth.py'
    bt_nv = PAYLOAD / 'firmware' / 'SWT6621S_NV_SDIO_SHARE.bin'
    if bt_cfg.is_file() and bt_nv.is_file():
        fw_root = Path('/lib/firmware')
        has_swt = any((fw_root / n).exists() for n in (
            'SWT6621S_NV_SDIO.bin', 'SWT6621S_NV_SDIO_ALONE.bin', 'SWT6621S_NV_SDIO_SHARE.bin',
        ))
        if has_swt:
            print('[INSTALL] Applying SWT6621S SHARE/TDD +8 dBm Bluetooth config...')
            _run([sys.executable, str(bt_cfg), 'apply', '--payload', str(bt_nv)], check=True)
            _run([sys.executable, str(bt_cfg), 'verify', '--payload', str(bt_nv)], check=True)
            print('[OK] Bluetooth SHARE/TDD +8 dBm verified.')
        else:
            print('[INFO] SWT6621S firmware not found under /lib/firmware; skipping radio NV patch.')

    if load_script.is_file():
        _run([str(load_script)], check=False)

    _run(['systemctl', 'daemon-reload'], check=True)
    for unit in (*ACTIVE_SERVICES, *WATCHDOG_SERVICES):
        _run(['systemctl', 'enable', unit], check=True)

    if args.no_start:
        print('[OK] Installation complete (--no-start requested).')
        return 0

    for unit in (*ACTIVE_SERVICES, *WATCHDOG_SERVICES):
        _run(['systemctl', 'restart', unit], check=True)

    print('[SELF-CHECK] Probing board & MPP media backend...')
    probe = subprocess.run([str(CLI_DEST), 'board', '--probe', '--json'], capture_output=True, text=True)
    if probe.returncode == 0:
        try:
            info = json.loads(probe.stdout)
            print(
                f"[SELF-CHECK] Board    : {info.get('display_name') or info.get('model')} | "
                f"MPP available: {info.get('media_probe', {}).get('available')}"
            )
        except Exception:
            print(probe.stdout.strip())
    else:
        print(f'[WARN] collector board --probe returned {probe.returncode}: {probe.stderr.strip()}')

    status = _query_recorder_status(timeout_s=15.0)
    svc_states = {}
    for unit in ACTIVE_SERVICES:
        p = subprocess.run(['systemctl', 'is-active', unit], capture_output=True, text=True)
        svc_states[unit] = p.stdout.strip() or 'unknown'

    print(f'[SELF-CHECK] Services : {svc_states}')
    print(f'[SELF-CHECK] BLE Name : {ble_name}')
    if status is not None:
        print(f"[SELF-CHECK] Recorder : state={status.get('state')} profile={status.get('selected_profile')} "
              f"ego_ready={status.get('ego_ready')} hand_rgb={status.get('hand_rgb', {}).get('connected', 0)} "
              f"umi={status.get('umi_count', 0)}")
        try:
            with open('/dev/kmsg', 'wb') as kmsg:
                kmsg.write(b'<6>ego_install_sccess\n')
        except OSError:
            pass
        print('\n[SUCCESS] RV1126B Collector SDK auto-installation complete and verified!')
        return 0

    print('[ERROR] Board recorder did not reach IDLE within 15s. Check: journalctl -u rv_board_recorder.service -n 50')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
