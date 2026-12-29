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
    if (sys.version_info.major, sys.version_info.minor) < (3, 10):
        print(f'[WARN] Python >= 3.10 recommended; current is {py_ver}.')

    dt_compat = ''
    compat_path = Path('/proc/device-tree/compatible')
    if compat_path.is_file():
        dt_compat = compat_path.read_bytes().replace(b'\x00', b' ').decode('utf-8', 'replace').strip()
    print(f'[CHECK] DeviceTree   : {dt_compat or "unknown"}')

    for cmd_name in ('systemctl', 'ffmpeg', 'hcitool'):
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
        '--no-index', '--break-system-packages',
        '--find-links', str(wheelhouse),
        *(str(w) for w in to_install),
    ]
    _run(cmd, check=True, env=env)
    print('[OK] Offline Python dependencies installed.')


def _stop_and_clean_legacy_services() -> None:
    print('[INSTALL] Stopping existing & legacy RV1126 capture services...')
    for unit in (*ACTIVE_SERVICES, *LEGACY_SERVICES):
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
        sunxi_info = Path('/sys/class/sunxi_info/sys_info')
        if sunxi_info.is_file():
            for line in sunxi_info.read_text(encoding='utf-8', errors='replace').splitlines():
                if line.strip().startswith('sunxi_chipid'):
                    parts = line.split(':', 1)
                    if len(parts) == 2 and parts[1].strip():
                        serial = parts[1].strip()
                        break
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
    for name in (*ACTIVE_SERVICES, 'rv-sdcard-hotplug@.service', 'rv-sdcard-unmount.service', 'h618-usb-adb.service'):
        src = units_src / name
        if src.is_file():
            shutil.copy2(src, SYSTEMD_DIR / name)
            os.chmod(SYSTEMD_DIR / name, 0o644)

    hotplug_sh = PAYLOAD / 'board_service' / 'drivers' / 'rv-sdcard-hotplug.sh'
    if hotplug_sh.is_file():
        Path('/usr/local/sbin').mkdir(parents=True, exist_ok=True)
        shutil.copy2(hotplug_sh, Path('/usr/local/sbin/rv-sdcard-hotplug.sh'))
        os.chmod('/usr/local/sbin/rv-sdcard-hotplug.sh', 0o755)
    adb_sh = PAYLOAD / 'board_service' / 'drivers' / 'h618-usb-adb.sh'
    if adb_sh.is_file():
        Path('/usr/local/sbin').mkdir(parents=True, exist_ok=True)
        shutil.copy2(adb_sh, Path('/usr/local/sbin/h618-usb-adb.sh'))
        os.chmod('/usr/local/sbin/h618-usb-adb.sh', 0o755)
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


def _setup_h618_usb_adb(start_now: bool) -> str:
    """Enable (and safely start if inactive) persistent USB Gadget ADB on H618."""
    unit_file = SYSTEMD_DIR / 'h618-usb-adb.service'
    script_file = Path('/usr/local/sbin/h618-usb-adb.sh')
    if not Path('/usr/bin/adbd').is_file() or not unit_file.is_file() or not script_file.is_file():
        return 'skipped'

    subprocess.run(['systemctl', 'disable', 'usbdevice.service'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _run(['systemctl', 'enable', 'h618-usb-adb.service'], check=True)

    if not start_now:
        return 'enabled'

    res = subprocess.run(['systemctl', 'is-active', 'h618-usb-adb.service'], capture_output=True, text=True)
    if res.stdout.strip() == 'active':
        print('[OK] h618-usb-adb.service already active (unit updated, kept live for current session)')
        return 'active'

    subprocess.run(['systemctl', 'stop', 'usbdevice.service'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _run(['systemctl', 'start', 'h618-usb-adb.service'], check=True)
    res_after = subprocess.run(['systemctl', 'is-active', 'h618-usb-adb.service'], capture_output=True, text=True)
    return res_after.stdout.strip() or 'unknown'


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


def _install_cedar_driver() -> None:
    """Install Allwinner H618 cedar_heap.ko kernel module, autoload conf & udev rules."""
    drv_dir = SVC_DEST / 'drivers'
    ko_src = drv_dir / 'cedar_heap.ko'
    src_dir = drv_dir / 'cedar-heap'
    krel = platform.release()
    kmod_dir = Path('/lib/modules') / krel
    if kmod_dir.is_dir():
        extra_dir = kmod_dir / 'extra'
        extra_dir.mkdir(parents=True, exist_ok=True)
        built_ko: Path | None = None
        if krel != '5.4.125' and (kmod_dir / 'build').is_dir() and src_dir.is_dir():
            print(f'[INSTALL] Kernel {krel} != 5.4.125; building cedar_heap.ko from source...')
            import tempfile
            with tempfile.TemporaryDirectory(prefix='cedar_heap_build_') as btmp:
                btmp_p = Path(btmp)
                for fn in ('cedar_heap.c', 'Makefile'):
                    if (src_dir / fn).is_file():
                        shutil.copy2(src_dir / fn, btmp_p / fn)
                res = subprocess.run(
                    ['make', '-C', str(kmod_dir / 'build'), f'M={btmp_p}', 'modules'],
                    check=False,
                )
                if res.returncode == 0 and (btmp_p / 'cedar_heap.ko').is_file():
                    shutil.copy2(btmp_p / 'cedar_heap.ko', extra_dir / 'cedar_heap.ko')
                    built_ko = extra_dir / 'cedar_heap.ko'
                    print(f'[OK] Built and installed cedar_heap.ko -> {built_ko}')
        if built_ko is None and ko_src.is_file():
            shutil.copy2(ko_src, extra_dir / 'cedar_heap.ko')
            os.chmod(extra_dir / 'cedar_heap.ko', 0o644)
            print(f'[INSTALL] Installed cedar_heap.ko -> {extra_dir / "cedar_heap.ko"}')
        subprocess.run(['depmod', '-a', krel], check=False)

    mod_conf = drv_dir / 'h618-codec.conf'
    if mod_conf.is_file():
        Path('/etc/modules-load.d').mkdir(parents=True, exist_ok=True)
        shutil.copy2(mod_conf, Path('/etc/modules-load.d/h618-codec.conf'))
        os.chmod('/etc/modules-load.d/h618-codec.conf', 0o644)

    udev_rule = drv_dir / '70-h618-codec.rules'
    if udev_rule.is_file():
        Path('/etc/udev/rules.d').mkdir(parents=True, exist_ok=True)
        shutil.copy2(udev_rule, Path('/etc/udev/rules.d/70-h618-codec.rules'))
        os.chmod('/etc/udev/rules.d/70-h618-codec.rules', 0o644)
        subprocess.run(['udevadm', 'control', '--reload-rules'], check=False)

    load_script = drv_dir / 'load_cedar_heap.sh'
    if load_script.is_file():
        os.chmod(load_script, 0o755)
        _run([str(load_script)], check=False)
    else:
        subprocess.run(['modprobe', 'cedar_heap'], check=False)
    subprocess.run(['udevadm', 'trigger', '--subsystem-match=misc'], check=False)


def _install_h618_ryg_overlay() -> None:
    """Install KickPi K2B DT overlay disabling unused spi1/uart5 so PH7/PH8/PH9 are free for the R/G/Y lamp."""
    overlay_dir = Path('/boot/dtb/sunxi/overlay')
    uenv_path = Path('/boot/uEnv.txt')
    if not overlay_dir.is_dir() or not uenv_path.is_file():
        return
    overlay_name = 'h618-ryg-gpio-overlay.dtbo'
    dst_dtbo = overlay_dir / overlay_name
    src_dtbo = SVC_DEST / 'overlays' / overlay_name
    src_dts = SVC_DEST / 'overlays' / 'h618-ryg-gpio-overlay.dts'

    installed = False
    if src_dts.is_file() and shutil.which('dtc'):
        res = subprocess.run(
            ['dtc', '-@', '-I', 'dts', '-O', 'dtb', '-o', str(dst_dtbo), str(src_dts)],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and dst_dtbo.is_file():
            os.chmod(dst_dtbo, 0o644)
            installed = True
            print(f'[INSTALL] Compiled & installed H618 RYG GPIO overlay -> {dst_dtbo}')
        else:
            print(f'[WARN] dtc failed compiling {src_dts}: {res.stderr.strip()}')
    if not installed and src_dtbo.is_file():
        shutil.copy2(src_dtbo, dst_dtbo)
        os.chmod(dst_dtbo, 0o644)
        installed = True
        print(f'[INSTALL] Installed precompiled H618 RYG GPIO overlay -> {dst_dtbo}')
    if not installed:
        print('[WARN] Could not install H618 RYG GPIO overlay (missing dts/dtc/dtbo); PH7/PH8/PH9 may stay claimed by spi1.')
        return

    try:
        uenv_bak = Path('/boot/uEnv.txt.bak')
        if not uenv_bak.exists():
            shutil.copy2(uenv_path, uenv_bak)
        lines = uenv_path.read_text(encoding='utf-8', errors='replace').splitlines()
        updated = False
        new_lines: list[str] = []
        for line in lines:
            if line.strip().startswith('overlays='):
                existing = line.strip().split('=', 1)[1].split()
                if overlay_name not in existing:
                    existing.append(overlay_name)
                new_lines.append('overlays=' + ' '.join(existing))
                updated = True
            else:
                new_lines.append(line)
        if not updated:
            new_lines.append(f'overlays={overlay_name}')
        uenv_path.write_text('\n'.join(new_lines) + '\n', encoding='utf-8')
        print(f'[OK] Enabled {overlay_name} in {uenv_path} (reboot required if PH7/PH8/PH9 are still claimed by spi1)')
    except OSError as exc:
        print(f'[WARN] Failed updating {uenv_path}: {exc}')


def _patch_h618_sdcard_automount() -> None:
    """Ensure KickPi K2B udev auto_mount.sh passes --fsck=no so exFAT TF cards hot-mount cleanly."""
    auto_mount = Path('/etc/udev/rules.d/auto_mount.sh')
    if not auto_mount.is_file():
        return
    try:
        text = auto_mount.read_text(encoding='utf-8', errors='replace')
        if 'systemd-mount' not in text or '--fsck=no' in text:
            return
        patched = text.replace('systemd-mount ', 'systemd-mount --fsck=no ')
        if patched != text:
            bak = Path('/etc/udev/rules.d/auto_mount.sh.bak')
            if not bak.exists():
                shutil.copy2(auto_mount, bak)
            auto_mount.write_text(patched, encoding='utf-8')
            os.chmod(auto_mount, 0o755)
            print(f'[INSTALL] Patched {auto_mount} with --fsck=no for reliable exFAT SD hot-mount')
    except OSError as exc:
        print(f'[WARN] Could not patch {auto_mount}: {exc}')


def main() -> int:
    parser = argparse.ArgumentParser(description='Allwinner H618 Unified Collector SDK offline auto-installer')
    parser.add_argument('--verify', action='store_true', help='Verify package SHA-256 manifest and exit')
    parser.add_argument('--check', action='store_true', help='Check target board compatibility and exit')
    parser.add_argument('--skip-verify', action='store_true', help='Skip SHA-256 check during install')
    parser.add_argument('--no-start', action='store_true', help='Install files & enable units without starting services')
    args = parser.parse_args()

    if META_PATH.is_file():
        meta = json.loads(META_PATH.read_text(encoding='utf-8'))
        print(f"=== {meta.get('name', 'H618 Collector SDK')} ({meta.get('version', '')}) ===")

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
        'vendor/allwinner/bin/aarch64/collector-cedar-transcode',
    ):
        bin_path = SDK_DEST / rel_bin
        if bin_path.is_file():
            os.chmod(bin_path, 0o755)

    print(f'[INSTALL] Installing Board Service -> {SVC_DEST}')
    _atomic_replace_tree(PAYLOAD / 'board_service', SVC_DEST)
    os.chmod(SVC_DEST / 'board_recorder.py', 0o755)

    cli_src = PAYLOAD / 'bin' / 'collector'
    shutil.copy2(cli_src, CLI_DEST)
    os.chmod(CLI_DEST, 0o755)
    print(f'[INSTALL] Installed CLI -> {CLI_DEST}')

    _install_cedar_driver()
    _install_h618_ryg_overlay()
    _patch_h618_sdcard_automount()
    ble_name = _ensure_ble_env()
    _install_systemd_units()
    # The system timer and manual fstrim commands share the same interlock.
    trim_setup = SVC_DEST / 'drivers' / 'install_fstrim_guard.py'
    if Path('/usr/sbin/fstrim').is_file():
        _run([sys.executable, '-ISB', str(trim_setup)], check=True)
        print('[OK] Installed recording-aware fstrim guard.')
    else:
        print('[INFO] No system fstrim program installed.')

    _run(['systemctl', 'daemon-reload'], check=True)
    if Path('/usr/local/sbin/rv-sdcard-hotplug.sh').is_file():
        subprocess.run(
            ['udevadm', 'trigger', '--action=change', '--subsystem-match=block', '--sysname-match=mmcblk1*'],
            check=False,
        )
    for unit in ACTIVE_SERVICES:
        _run(['systemctl', 'enable', unit], check=True)
    adb_state = _setup_h618_usb_adb(start_now=False)

    # Flush ext4 metadata (KickPi K2B mounts rootfs with commit=600).
    os.sync()

    if args.no_start:
        print(f'[OK] Installation complete (--no-start requested, h618-usb-adb.service={adb_state}).')
        return 0

    for unit in ACTIVE_SERVICES:
        _run(['systemctl', 'restart', unit], check=True)
    adb_state = _setup_h618_usb_adb(start_now=True)

    print('[SELF-CHECK] Probing board & H618 CedarVE media backend...')
    probe = subprocess.run([str(CLI_DEST), 'board', '--probe', '--json'], capture_output=True, text=True)
    if probe.returncode == 0:
        try:
            info = json.loads(probe.stdout)
            mp = info.get('media_probe', {})
            cedar = mp.get('cedar', {})
            print(
                f"[SELF-CHECK] Board    : {info.get('display_name') or info.get('model')} | "
                f"ffmpeg={mp.get('available')} | cedar_ve={cedar.get('available')} "
                f"(ve_mhz={cedar.get('ve_mhz')})"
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
    if adb_state != 'skipped':
        svc_states['h618-usb-adb.service'] = adb_state

    os.sync()
    print(f'[SELF-CHECK] Services : {svc_states}')
    print(f'[SELF-CHECK] BLE Name : {ble_name}')
    if status is not None:
        print(f"[SELF-CHECK] Recorder : state={status.get('state')} profile={status.get('selected_profile')} "
              f"ego_ready={status.get('ego_ready')} hand_rgb={status.get('hand_rgb', {}).get('connected', 0)} "
              f"umi={status.get('umi_count', 0)}")
        print('\n[SUCCESS] Allwinner H618 Collector SDK auto-installation complete and verified!')
        return 0

    print('[ERROR] Board recorder did not reach IDLE within 15s. Check: journalctl -u rv_board_recorder.service -n 50')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
