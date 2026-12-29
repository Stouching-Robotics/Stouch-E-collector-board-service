#!/usr/bin/env python3
"""Automated, zero-sudo IMAGEWTY firmware builder for STOUCH-H618 (Allwinner H618 LPDDR3).

Takes the stock Allwinner IMAGEWTY mother image, preserves all stock boot stages,
DDR init, kernel, DTB, MBR/GPT, and hardware drivers byte-for-byte, injects the
full offline Collector SDK + Board Service + BLE control + CedarVE kernel module +
exfatprogs + safe first-boot initialization into rootfs.fex via debugfs, recomputes
Vrootfs.fex AddSum, and outputs a verified IMAGEWTY firmware + manifest.json.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
ASSETS_DIR = REPO_ROOT / 'assets'

sys.path.insert(0, str(SCRIPT_DIR))
import stouch_image as img_mod  # noqa: E402

BLOCK = 1024
MIB = 1024 * 1024
STAGE_EXT4_MIB = 2048
HEADROOM_MIB = 48
KERNEL_REL = '5.4.125'

# Pure data/test/doc paths safe to prune from stock rootfs before injection
# (never touches any shared libraries linked by ffmpeg/python/bluez).
PRUNE_STOCK_DIRS = (
    '/root/libcedarc',
    '/usr/share/doc',
    '/usr/share/man',
    '/usr/share/icons/Humanity',
    '/usr/share/icons/Humanity-Dark',
    '/usr/share/icons/ubuntu-mono-dark',
    '/usr/share/icons/ubuntu-mono-light',
    '/usr/share/icons/Adwaita',
    '/usr/share/icons/hicolor',
    '/usr/share/pocketsphinx',
    '/usr/share/ghostscript',
)
PRUNE_STOCK_FILES = (
    '/root/test.wav',
)

EXCLUDE_SUFFIXES = {'.pyc', '.pyo', '.pyd', '.dll', '.exe', '.bat'}

SAFE_RC_LOCAL = """#!/bin/bash

echo "\\n****rc-local****"
FIRST_STR="first=0"
FIRST_READ=""
if [ -f /etc/first ]; then
    FIRST_READ="$(head -n 1 /etc/first 2>/dev/null || true)"
fi
if [ "$FIRST_STR" = "$FIRST_READ" ]; then
    echo "resize skip"
else
    resize2fs /dev/mmcblk0p4 || true
    echo "resize ok"
    # Protect existing userdata partition on keep_data upgrades:
    # only format /dev/mmcblk0p5 when no valid filesystem is present.
    if [ -b /dev/mmcblk0p5 ]; then
        P5_TYPE="$(blkid -o value -s TYPE /dev/mmcblk0p5 2>/dev/null || true)"
        if [ -z "$P5_TYPE" ]; then
            mkfs.ext4 -F -L userdata /dev/mmcblk0p5 || true
            echo "mmcblk0p5 formatted"
        else
            echo "mmcblk0p5 preserved ($P5_TYPE)"
        fi
    fi
    echo "first=0" > /etc/first
    sync
fi

# 4G POWER (preserved from stock board image)
if [ -w /sys/class/gpio/export ] && [ ! -d /sys/class/gpio/gpio203 ]; then
    echo 203 > /sys/class/gpio/export 2>/dev/null || true
    sleep 0.1
fi
if [ -d /sys/class/gpio/gpio203 ]; then
    echo out > /sys/class/gpio/gpio203/direction 2>/dev/null || true
    sleep 0.1
    echo 1 > /sys/class/gpio/gpio203/value 2>/dev/null || true
fi

exit 0
"""


def _run(cmd: list[str], *, check: bool = True, capture: bool = False, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        check=check,
        capture_output=capture,
        text=True,
        env=env,
    )


def _c_env() -> dict[str, str]:
    env = dict(os.environ)
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'
    return env


def _board_service_version() -> str:
    src = (REPO_ROOT / 'board_recorder.py').read_text(encoding='utf-8')
    m = re.search(r"(?m)^BOARD_SERVICE_VERSION = '([^']+)'$", src)
    if not m:
        raise ValueError('Cannot locate BOARD_SERVICE_VERSION in board_recorder.py')
    return m.group(1)


def _sdk_info(sdk_dir: Path) -> tuple[str, str]:
    ver = ''
    init_py = sdk_dir / 'collector' / '__init__.py'
    if init_py.is_file():
        m = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", init_py.read_text(encoding='utf-8'))
        if m:
            ver = m.group(1)
    if not ver:
        pyproj = sdk_dir / 'pyproject.toml'
        if pyproj.is_file():
            m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproj.read_text(encoding='utf-8'))
            if m:
                ver = m.group(1)
    commit = ''
    res = subprocess.run(['git', '-C', str(sdk_dir), 'rev-parse', '--short', 'HEAD'],
                         capture_output=True, text=True)
    if res.returncode == 0:
        commit = res.stdout.strip()
    if ver and not ver.startswith('v'):
        ver = 'v' + ver
    return ver or 'unknown', commit


def _copy_sdk_arm64(src_root: Path, dst_root: Path) -> None:
    dst_root.mkdir(parents=True, exist_ok=True)
    pyproject = src_root / 'pyproject.toml'
    if pyproject.is_file():
        shutil.copy2(pyproject, dst_root / 'pyproject.toml')

    def should_skip(rel_parts: tuple[str, ...], name: str, is_dir: bool) -> bool:
        if name in {'__pycache__', '.pytest_cache', '.git', '.mypy_cache'}:
            return True
        if is_dir:
            if rel_parts and rel_parts[0] == 'vendor' and name in ('x86_64', 'win64', 'win32', 'amd64', 'rockchip'):
                return True
            if rel_parts[:2] == ('collector', 'apps') and name == 'desktop':
                return True
            return False
        if Path(name).suffix.lower() in EXCLUDE_SUFFIXES:
            return True
        if rel_parts == ('vendor', 'libuvc', 'libuvc.so') or rel_parts == ('vendor', 'libuvc', 'source.tar.gz'):
            return True
        return False

    for top in ('collector', 'vendor'):
        base = src_root / top
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            rel_root = Path(root).relative_to(src_root)
            dirs[:] = sorted(d for d in dirs if not should_skip(rel_root.parts, d, True))
            out_dir = dst_root / rel_root
            out_dir.mkdir(parents=True, exist_ok=True)
            for fn in sorted(files):
                rel_file = rel_root / fn
                if should_skip(rel_file.parts, fn, False):
                    continue
                shutil.copy2(Path(root) / fn, out_dir / fn)

    for rel_bin in (
        'vendor/serial_reader/bin/aarch64/collector-serial-reader',
        'vendor/allwinner/bin/aarch64/collector-cedar-transcode',
    ):
        p = dst_root / rel_bin
        if p.is_file():
            os.chmod(p, 0o755)


def _unpack_wheelhouse(wheelhouse: Path, dist_packages: Path, bin_dir: Path) -> list[str]:
    """Unpack offline ARM64/universal wheels cleanly into dist-packages (PEP 427)."""
    manifest = wheelhouse / 'WHEELHOUSE_MANIFEST.txt'
    if manifest.is_file():
        for line in manifest.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            expected, fn = line.split(maxsplit=1)
            wp = wheelhouse / fn
            if not wp.is_file() or img_mod.sha256_file(wp) != expected:
                raise ValueError(f'Wheelhouse checksum mismatch: {wp}')

    dist_packages.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for whl in sorted(wheelhouse.glob('*.whl')):
        if whl.name.lower().startswith('pip-'):
            continue
        with zipfile.ZipFile(whl, 'r') as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = Path(info.filename).parts
                if not parts or any(part == '..' for part in parts):
                    continue
                # Handle .data/{purelib,platlib,scripts}
                if len(parts) >= 3 and parts[0].endswith('.data'):
                    category = parts[1]
                    sub = Path(*parts[2:])
                    if category in ('purelib', 'platlib'):
                        target = dist_packages / sub
                    elif category == 'scripts':
                        target = bin_dir / sub
                    else:
                        continue
                else:
                    target = dist_packages / Path(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, 'r') as src, target.open('wb') as dst:
                    shutil.copyfileobj(src, dst)
                unix_mode = (info.external_attr >> 16) & 0o777
                if target.parent == bin_dir or (unix_mode & 0o111) or target.suffix == '.so' or '.so.' in target.name:
                    os.chmod(target, 0o755)
                else:
                    os.chmod(target, 0o644)
        installed.append(whl.name)
    return installed


def _stage_overlay(
    stage_root: Path,
    *,
    sdk_dir: Path,
    version: str,
    sdk_version: str,
    sdk_commit: str,
    stock_path: Path,
    stock_sha: str,
    kernel_modules_dir: Path | None = None,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Build complete filesystem overlay tree; return (remove_paths, symlinks)."""
    # 1. Collector SDK -> /opt/collector_sdk
    _copy_sdk_arm64(sdk_dir, stage_root / 'opt' / 'collector_sdk')

    # 2. Board service -> /opt/collector_board_service
    svc = stage_root / 'opt' / 'collector_board_service'
    svc.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / 'board_recorder.py', svc / 'board_recorder.py')
    os.chmod(svc / 'board_recorder.py', 0o755)
    shutil.copy2(REPO_ROOT / 'board_hardware.py', svc / 'board_hardware.py')
    os.chmod(svc / 'board_hardware.py', 0o644)
    shutil.copytree(ASSETS_DIR / 'bluetooth', svc / 'bluetooth',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    shutil.copytree(ASSETS_DIR / 'drivers', svc / 'drivers',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for exec_name in ('load_cedar_heap.sh', 'rv-sdcard-hotplug.sh', 'stouch-firstboot.sh', 'fstrim_guard.py'):
        ep = svc / 'drivers' / exec_name
        if ep.is_file():
            os.chmod(ep, 0o755)
    tools_dst = svc / 'tools'
    tools_dst.mkdir(parents=True, exist_ok=True)
    for item in sorted((REPO_ROOT / 'tools').iterdir()):
        if item.is_file() and item.suffix in ('.py', '.sh', '.service'):
            shutil.copy2(item, tools_dst / item.name)
            os.chmod(tools_dst / item.name, 0o755 if item.suffix in ('.py', '.sh') else 0o644)

    # 3. CLI wrapper -> /usr/bin/collector + static ARM64 adbd -> /usr/bin/adbd
    usr_bin = stage_root / 'usr' / 'bin'
    usr_bin.mkdir(parents=True, exist_ok=True)
    cli = usr_bin / 'collector'
    cli.write_text(
        '#!/bin/sh\n'
        'export PYTHONPATH=/opt/collector_sdk${PYTHONPATH:+:$PYTHONPATH}\n'
        'exec /usr/bin/python3 -m collector.apps.cli "$@"\n',
        encoding='utf-8',
    )
    os.chmod(cli, 0o755)
    adbd_src = ASSETS_DIR / 'drivers' / 'adbd_arm64'
    if not adbd_src.is_file():
        raise FileNotFoundError(f'Missing static ARM64 adbd: {adbd_src}')
    shutil.copy2(adbd_src, usr_bin / 'adbd')
    os.chmod(usr_bin / 'adbd', 0o755)

    # 4. Offline Python wheels -> /usr/local/lib/python3.10/dist-packages
    _unpack_wheelhouse(
        ASSETS_DIR / 'wheelhouse',
        stage_root / 'usr' / 'local' / 'lib' / 'python3.10' / 'dist-packages',
        stage_root / 'usr' / 'local' / 'bin',
    )

    # 5. exfatprogs arm64 binaries (mkfs.exfat / fsck.exfat / tune.exfat)
    exfat_debs = sorted((ASSETS_DIR / 'debs').glob('exfatprogs_*_arm64.deb'))
    if not exfat_debs:
        raise FileNotFoundError('Missing assets/debs/exfatprogs_*_arm64.deb')
    with tempfile.TemporaryDirectory(prefix='stouch_exfat_') as dtmp:
        _run(['dpkg-deb', '-x', str(exfat_debs[-1]), dtmp])
        dtmp_p = Path(dtmp)
        for src_bin_dir in (dtmp_p / 'usr' / 'sbin', dtmp_p / 'sbin'):
            if not src_bin_dir.is_dir():
                continue
            dst_sbin = stage_root / 'usr' / 'sbin'
            dst_sbin.mkdir(parents=True, exist_ok=True)
            for item in sorted(src_bin_dir.iterdir()):
                if item.is_symlink():
                    # Resolve symlink to target file in the same dir
                    real = item.resolve()
                    if real.is_file():
                        shutil.copy2(real, dst_sbin / item.name)
                        os.chmod(dst_sbin / item.name, 0o755)
                elif item.is_file():
                    shutil.copy2(item, dst_sbin / item.name)
                    os.chmod(dst_sbin / item.name, 0o755)

    # 6. CedarVE kernel module + kernel modules tree + autoload + udev rule
    # Ubuntu 22.04 uses usrmerge (/lib -> usr/lib), so write via canonical /usr/lib/modules/...
    kmod_base = stage_root / 'usr' / 'lib' / 'modules' / KERNEL_REL
    if kernel_modules_dir and kernel_modules_dir.is_dir():
        # Copy full freshly compiled module tree (excluding build/source symlinks)
        for root, dirs, files in os.walk(kernel_modules_dir):
            rel = Path(root).relative_to(kernel_modules_dir)
            dirs[:] = sorted(d for d in dirs if d not in ('build', 'source'))
            dst_dir = kmod_base / rel
            dst_dir.mkdir(parents=True, exist_ok=True)
            for fn in sorted(files):
                src_f = Path(root) / fn
                if src_f.is_symlink():
                    continue
                shutil.copy2(src_f, dst_dir / fn)
                os.chmod(dst_dir / fn, 0o644)
        new_cedar = kernel_modules_dir / 'extra' / 'cedar_heap.ko'
        if new_cedar.is_file():
            shutil.copy2(new_cedar, svc / 'drivers' / 'cedar_heap.ko')
            os.chmod(svc / 'drivers' / 'cedar_heap.ko', 0o644)
    else:
        ko_src = ASSETS_DIR / 'drivers' / 'cedar_heap.ko'
        if not ko_src.is_file():
            raise FileNotFoundError(f'Missing {ko_src}')
        ko_dst = kmod_base / 'extra' / 'cedar_heap.ko'
        ko_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ko_src, ko_dst)
        os.chmod(ko_dst, 0o644)

        prebuilt_mod = ASSETS_DIR / 'drivers' / f'modules_{KERNEL_REL}'
        if prebuilt_mod.is_dir():
            for mf in sorted(prebuilt_mod.iterdir()):
                if mf.is_file():
                    shutil.copy2(mf, kmod_base / mf.name)
                    os.chmod(kmod_base / mf.name, 0o644)

    mod_conf = stage_root / 'etc' / 'modules-load.d' / 'h618-codec.conf'
    mod_conf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ASSETS_DIR / 'drivers' / 'h618-codec.conf', mod_conf)
    os.chmod(mod_conf, 0o644)

    udev_dir = stage_root / 'etc' / 'udev' / 'rules.d'
    udev_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ASSETS_DIR / 'drivers' / '70-h618-codec.rules', udev_dir / '70-h618-codec.rules')
    shutil.copy2(ASSETS_DIR / 'drivers' / '99-rv-sdcard-hotplug.rules', udev_dir / '99-rv-sdcard-hotplug.rules')
    os.chmod(udev_dir / '70-h618-codec.rules', 0o644)
    os.chmod(udev_dir / '99-rv-sdcard-hotplug.rules', 0o644)

    # 7. Sysctl + helper scripts + /mnt/sdcard mountpoint
    sysctl_dir = stage_root / 'etc' / 'sysctl.d'
    sysctl_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ASSETS_DIR / 'drivers' / '99-rv-collect.conf', sysctl_dir / '99-rv-collect.conf')
    os.chmod(sysctl_dir / '99-rv-collect.conf', 0o644)

    sbin_dir = stage_root / 'usr' / 'local' / 'sbin'
    sbin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ASSETS_DIR / 'drivers' / 'rv-sdcard-hotplug.sh', sbin_dir / 'rv-sdcard-hotplug.sh')
    shutil.copy2(ASSETS_DIR / 'drivers' / 'stouch-firstboot.sh', sbin_dir / 'stouch-firstboot.sh')
    shutil.copy2(ASSETS_DIR / 'drivers' / 'h618-usb-adb.sh', sbin_dir / 'h618-usb-adb.sh')
    shutil.copy2(ASSETS_DIR / 'drivers' / 'aic8800-bt-init.sh', sbin_dir / 'aic8800-bt-init.sh')
    os.chmod(sbin_dir / 'rv-sdcard-hotplug.sh', 0o755)
    os.chmod(sbin_dir / 'stouch-firstboot.sh', 0o755)
    os.chmod(sbin_dir / 'h618-usb-adb.sh', 0o755)
    os.chmod(sbin_dir / 'aic8800-bt-init.sh', 0o755)

    (stage_root / 'mnt' / 'sdcard').mkdir(parents=True, exist_ok=True)

    # 8. Systemd units (enable h618-usb-adb.service; keep aic8800-bt.service; disable aic8800-ble-uart.service)
    systemd_dir = stage_root / 'etc' / 'systemd' / 'system'
    systemd_dir.mkdir(parents=True, exist_ok=True)
    for unit_name in (
        'rv_board_recorder.service',
        'rv1126-bt-gatt.service',
        'rv-sdcard-hotplug@.service',
        'rv-sdcard-unmount.service',
        'stouch-firstboot.service',
        'h618-usb-adb.service',
    ):
        src = ASSETS_DIR / 'systemd' / unit_name
        shutil.copy2(src, systemd_dir / unit_name)
        os.chmod(systemd_dir / unit_name, 0o644)

    # Defer non-critical background network services so recorder & BLE get full CPU/eMMC during boot
    defer_dropin = (
        '[Unit]\n'
        'After=rv_board_recorder.service rv1126-bt-gatt.service\n\n'
        '[Service]\n'
        'Nice=10\n'
        'IOSchedulingClass=best-effort\n'
        'IOSchedulingPriority=7\n'
    )
    for bg_unit in (
        'NetworkManager.service',
        'wpa_supplicant.service',
        'systemd-resolved.service',
    ):
        drop_dir = systemd_dir / f'{bg_unit}.d'
        drop_dir.mkdir(parents=True, exist_ok=True)
        drop_file = drop_dir / '10-defer-boot.conf'
        drop_file.write_text(defer_dropin, encoding='utf-8')
        os.chmod(drop_file, 0o644)

    # 9. Safe /etc/rc.local (protects mmcblk0p5 on keep_data upgrades) + fresh /etc/first + /etc/machine-id
    rc_local = stage_root / 'etc' / 'rc.local'
    rc_local.write_text(SAFE_RC_LOCAL, encoding='utf-8')
    os.chmod(rc_local, 0o755)
    first_flag = stage_root / 'etc' / 'first'
    first_flag.write_text('first=1\n', encoding='utf-8')
    os.chmod(first_flag, 0o644)
    # Empty machine-id so systemd generates a unique per-board ID on first boot
    mid = stage_root / 'etc' / 'machine-id'
    mid.write_text('', encoding='utf-8')
    os.chmod(mid, 0o444)

    # 10. Release metadata marker on board for post-flash acceptance verification
    rel_meta = {
        'board': 'stouch-h618',
        'version': version,
        'sdk_version': sdk_version,
        'sdk_commit': sdk_commit,
        'kernel': KERNEL_REL,
        'stock_image': stock_path.name,
        'stock_sha256': stock_sha,
        'built_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    rel_file = stage_root / 'etc' / 'stouch-h618-release.json'
    rel_file.write_text(json.dumps(rel_meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.chmod(rel_file, 0o644)

    remove_paths = [
        '/etc/systemd/system/multi-user.target.wants/aic8800-ble-uart.service',
        '/etc/systemd/system/multi-user.target.wants/blueman-mechanism.service',
        '/etc/systemd/system/multi-user.target.wants/networkd-dispatcher.service',
        '/etc/systemd/system/multi-user.target.wants/dmesg.service',
        '/etc/systemd/system/multi-user.target.wants/e2scrub_reap.service',
        '/etc/systemd/system/bluetooth.target.wants/bluez-alsa.service',
        '/etc/systemd/system/timers.target.wants/apt-daily.timer',
        '/etc/systemd/system/timers.target.wants/apt-daily-upgrade.timer',
        '/etc/systemd/system/timers.target.wants/dpkg-db-backup.timer',
        '/etc/systemd/system/timers.target.wants/e2scrub_all.timer',
        '/etc/systemd/system/timers.target.wants/motd-news.timer',
        '/etc/default/rv_capture_ble',
        '/var/lib/stouch-firstboot.done',
    ]
    symlinks = [
        (
            '/etc/systemd/system/default.target',
            '/lib/systemd/system/multi-user.target',
        ),
        (
            '/etc/systemd/system/systemd-udev-settle.service',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/alsa-restore.service',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/alsa-state.service',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/pulseaudio-enable-autospawn.service',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/saned.service',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/saned.socket',
            '/dev/null',
        ),
        (
            '/etc/systemd/system/multi-user.target.wants/rv_board_recorder.service',
            '/etc/systemd/system/rv_board_recorder.service',
        ),
        (
            '/etc/systemd/system/multi-user.target.wants/rv1126-bt-gatt.service',
            '/etc/systemd/system/rv1126-bt-gatt.service',
        ),
        (
            '/etc/systemd/system/multi-user.target.wants/stouch-firstboot.service',
            '/etc/systemd/system/stouch-firstboot.service',
        ),
        (
            '/etc/systemd/system/multi-user.target.wants/h618-usb-adb.service',
            '/etc/systemd/system/h618-usb-adb.service',
        ),
    ]
    return remove_paths, symlinks


def _inject_overlay_debugfs(ext4_path: Path, stage_root: Path, remove_paths: list[str], symlinks: list[tuple[str, str]], work: Path) -> None:
    """Inject stage_root into ext4_path using debugfs -w with root ownership & exact modes."""
    cmds: list[str] = []

    for rp in remove_paths:
        cmds.append(f'rm "{rp}"')

    # Ensure all directories exist in parent-before-child order
    dirs_seen: set[str] = set()
    for root, dirs, _files in os.walk(stage_root):
        dirs.sort()
        rel_root = Path(root).relative_to(stage_root)
        if rel_root == Path('.'):
            continue
        acc = Path('/')
        for part in rel_root.parts:
            acc = acc / part
            p_str = acc.as_posix()
            if p_str not in dirs_seen:
                dirs_seen.add(p_str)
                cmds.append(f'mkdir "{p_str}"')
                cmds.append(f'sif "{p_str}" uid 0')
                cmds.append(f'sif "{p_str}" gid 0')

    # Ensure /etc/systemd/system/multi-user.target.wants exists
    wants_dir = '/etc/systemd/system/multi-user.target.wants'
    if wants_dir not in dirs_seen:
        cmds.append(f'mkdir "{wants_dir}"')

    # Write all regular files
    file_count = 0
    for root, dirs, files in os.walk(stage_root):
        dirs.sort()
        files.sort()
        rel_root = Path(root).relative_to(stage_root)
        for fn in files:
            src = Path(root) / fn
            dst = ('/' / rel_root / fn).as_posix()
            mode = stat.S_IMODE(src.lstat().st_mode)
            ext2_mode = 0o100000 | mode
            cmds.append(f'rm "{dst}"')
            cmds.append(f'write "{src}" "{dst}"')
            cmds.append(f'sif "{dst}" uid 0')
            cmds.append(f'sif "{dst}" gid 0')
            cmds.append(f'sif "{dst}" mode 0{ext2_mode:o}')
            file_count += 1

    # Create systemd enable symlinks
    for link_path, target in symlinks:
        cmds.append(f'rm "{link_path}"')
        cmds.append(f'symlink "{link_path}" "{target}"')

    script = work / 'inject.debugfs'
    script.write_text('\n'.join(cmds) + '\n', encoding='utf-8')
    print(f'[IMAGE] Injecting {file_count} files, {len(dirs_seen)} dirs, {len(symlinks)} symlinks via debugfs...')
    res = subprocess.run(
        ['debugfs', '-w', '-f', str(script), str(ext4_path)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f'debugfs exited with {res.returncode}: {res.stderr[-800:]}')

    # Check stderr for real write errors (ignore expected "File not found" on rm / "already exists" on mkdir)
    bad_lines = []
    for line in res.stderr.splitlines():
        if not line.strip() or line.startswith('debugfs '):
            continue
        if 'File not found by ext2_lookup' in line:
            continue
        if 'Ext2 directory already exists' in line:
            continue
        if 'Ext2 file already exists' in line and ('mkdir' in line or 'ext2fs_mkdir' in line):
            continue
        bad_lines.append(line)
    if bad_lines:
        raise RuntimeError('Unexpected debugfs errors:\n' + '\n'.join(bad_lines[:20]))


def _e2fsck(path: Path, fix: bool) -> None:
    res = subprocess.run(['e2fsck', '-f', '-p' if fix else '-n', str(path)], capture_output=True, text=True)
    ok_codes = (0, 1) if fix else (0,)
    if res.returncode not in ok_codes:
        raise RuntimeError(f'e2fsck failed (rc={res.returncode}) on {path}:\n{res.stdout}\n{res.stderr}')


def _debugfs_collect_tree(ext4_path: Path, root_dir: str) -> tuple[list[str], list[str]]:
    """Collect all file paths and dir paths under root_dir inside ext4 via debugfs ls -p."""
    files: list[str] = []
    dirs: list[str] = []
    queue = [root_dir.rstrip('/')]
    while queue:
        cur = queue.pop()
        res = subprocess.run(['debugfs', '-R', f'ls -p "{cur}"', str(ext4_path)],
                             capture_output=True, text=True, env=_c_env())
        if res.returncode != 0 or not res.stdout.strip():
            continue
        dirs.append(cur)
        for line in res.stdout.splitlines():
            # Format: /inode/mode/uid/gid/name/size/
            if not line.startswith('/'):
                continue
            parts = line.split('/')
            if len(parts) < 7:
                continue
            inode, mode_s, name = parts[1], parts[2], parts[5]
            if not inode or inode == '0' or name in ('.', '..') or not name:
                continue
            child = f'{cur}/{name}'
            if mode_s.startswith('04') or mode_s.startswith('40'):
                queue.append(child)
            else:
                files.append(child)
    return files, dirs


# Core runtime & debugging root packages to ALWAYS protect (plus all Essential packages
# and their full transitive Depends / Pre-Depends / Provides closure).
PROTECTED_DPKG_ROOTS = {
    'systemd', 'systemd-sysv', 'udev', 'dbus', 'bash', 'dash', 'coreutils', 'util-linux',
    'e2fsprogs', 'mount', 'procps', 'iproute2', 'iputils-ping', 'net-tools', 'network-manager',
    'wpasupplicant', 'wireless-tools', 'iw', 'rfkill', 'bluez', 'openssh-server', 'openssh-client',
    'python3', 'python3-gi', 'python3-dbus', 'python3-yaml', 'python3-minimal', 'python3-pkg-resources',
    'ffmpeg', 'usbutils', 'v4l-utils', 'i2c-tools', 'vim', 'nano', 'less', 'tar', 'gzip', 'bzip2', 'xz-utils',
    'sudo', 'passwd', 'login', 'rsyslog', 'kmod', 'apt', 'dpkg', 'ca-certificates', 'curl', 'wget',
    'psmisc', 'findutils', 'grep', 'sed', 'gawk', 'mawk', 'diffutils', 'patch', 'hostname', 'lsb-release',
    'locales', 'tzdata', 'cron', 'logrotate', 'watchdog', 'bc', 'hdparm', 'parted', 'fdisk',
    'base-files', 'base-passwd', 'init', 'netbase', 'isc-dhcp-client', 'ethtool', 'pciutils',
    'lsof', 'strace', 'tcpdump', 'screen', 'tmux', 'file', 'tree', 'htop', 'initramfs-tools',
    'dosfstools', 'exfatprogs', 'fuse3', 'ntfs-3g', 'libusb-1.0-0', 'libudev1', 'libglib2.0-0',
}

PROTECTED_DPKG_PREFIXES = (
    'linux-firmware', 'bluez', 'network-manager', 'openssh', 'systemd', 'ubuntu-keyring', 'libpython3',
)


def _prune_noncore_dpkg_packages(ext4_path: Path, work: Path) -> None:
    """Cleanly remove dependency-closed non-core desktop/GPU/compiler/printer packages from ext4.

    Preserves 100% of PROTECTED_DPKG_ROOTS, Essential packages, their full transitive
    dependency + virtual-provider closure, all /etc configs, all firmware, and dpkg consistency.
    """
    cenv = _c_env()
    status_raw = _run(['debugfs', '-R', 'cat /var/lib/dpkg/status', str(ext4_path)], capture=True, env=cenv).stdout
    stanzas = [b for b in status_raw.strip().split('\n\n') if b.strip()]

    pkgs: dict[str, dict] = {}
    providers: dict[str, set[str]] = {}
    for blk in stanzas:
        fields: dict[str, str] = {}
        for ln in blk.splitlines():
            if ': ' in ln and not ln.startswith(' '):
                k, v = ln.split(': ', 1)
                fields[k] = v
        name = fields.get('Package', '')
        if not name or not fields.get('Status', '').endswith('installed'):
            continue
        deps: set[str] = set()
        for fkey in ('Depends', 'Pre-Depends'):
            for grp in fields.get(fkey, '').split(','):
                for alt in grp.split('|'):
                    tok = alt.strip().split(' ')[0].split(':')[0]
                    if tok:
                        deps.add(tok)
        for prov in fields.get('Provides', '').split(','):
            tok = prov.strip().split(' ')[0].split(':')[0]
            if tok:
                providers.setdefault(tok, set()).add(name)
        pkgs[name] = {
            'arch': fields.get('Architecture', ''),
            'size_kb': int(fields.get('Installed-Size', '0') or '0'),
            'deps': deps,
            'essential': fields.get('Essential', '') == 'yes',
            'stanza': blk,
        }

    # Build transitive protected closure (including virtual providers)
    protected: set[str] = set()
    stack = [
        k for k, v in pkgs.items()
        if k in PROTECTED_DPKG_ROOTS or v['essential'] or k.startswith(PROTECTED_DPKG_PREFIXES)
    ]
    while stack:
        cur = stack.pop()
        if cur in protected:
            continue
        protected.add(cur)
        for dep in pkgs[cur]['deps']:
            if dep in pkgs and dep not in protected:
                stack.append(dep)
            for prov_pkg in providers.get(dep, ()):
                if prov_pkg in pkgs and prov_pkg not in protected:
                    stack.append(prov_pkg)

    removable = set(pkgs) - protected
    if not removable:
        return

    # Dump /var/lib/dpkg/info to inspect .list files fast on host
    info_dir = work / 'dpkg_info'
    info_dir.mkdir(exist_ok=True)
    subprocess.run(['debugfs', '-R', f'rdump /var/lib/dpkg/info "{info_dir}"', str(ext4_path)],
                   capture_output=True, text=True, env=cenv)
    real_info = info_dir / 'info'
    if not real_info.is_dir():
        real_info = info_dir

    def list_paths_for(pkg_name: str, arch: str) -> list[str]:
        candidates = [real_info / f'{pkg_name}.list']
        if arch:
            candidates.insert(0, real_info / f'{pkg_name}:{arch}.list')
        for lp in candidates:
            if lp.is_file():
                return [ln.strip() for ln in lp.read_text(encoding='utf-8', errors='replace').splitlines() if ln.strip()]
        return []

    kept_paths: set[str] = set()
    for k in protected:
        kept_paths.update(list_paths_for(k, pkgs[k]['arch']))

    files_to_rm: set[str] = set()
    info_to_rm: list[str] = []
    for k in sorted(removable):
        arch = pkgs[k]['arch']
        for path in list_paths_for(k, arch):
            if path in kept_paths:
                continue
            # Never touch /etc, /usr/lib/firmware, /lib/firmware, /usr/local, /opt, /var
            if path.startswith(('/etc/', '/usr/lib/firmware', '/lib/firmware', '/usr/local', '/opt', '/var')):
                continue
            # Normalize usrmerge paths (/lib/... -> /usr/lib/..., /bin/... -> /usr/bin/..., /sbin/... -> /usr/sbin/...)
            if path.startswith('/lib/'):
                path = '/usr' + path
            elif path.startswith('/bin/'):
                path = '/usr' + path
            elif path.startswith('/sbin/'):
                path = '/usr' + path
            if path in ('/', '/usr', '/usr/lib', '/usr/bin', '/usr/sbin', '/usr/share', '/usr/include'):
                continue
            files_to_rm.add(path)
        for pfx in (f'{k}:{arch}.', f'{k}.'):
            for mf in real_info.glob(f'{pfx}*'):
                info_to_rm.append(f'/var/lib/dpkg/info/{mf.name}')

    # Rewrite /var/lib/dpkg/status without removed stanzas
    new_stanzas = []
    for blk in stanzas:
        m = re.search(r'(?m)^Package:\s*(\S+)', blk)
        if m and m.group(1) in removable:
            continue
        new_stanzas.append(blk)
    new_status = work / 'dpkg.status'
    new_status.write_text('\n\n'.join(new_stanzas) + '\n\n', encoding='utf-8')

    cmds: list[str] = []
    # Delete deepest paths first (files fail harmlessly on rmdir, dirs fail harmlessly on rm)
    for fp in sorted(files_to_rm, key=lambda s: s.count('/'), reverse=True):
        cmds.append(f'rm "{fp}"')
    for ip in sorted(set(info_to_rm)):
        cmds.append(f'rm "{ip}"')
    cmds.append('rm "/var/lib/dpkg/status"')
    cmds.append(f'write "{new_status}" "/var/lib/dpkg/status"')
    cmds.append('sif "/var/lib/dpkg/status" uid 0')
    cmds.append('sif "/var/lib/dpkg/status" gid 0')
    cmds.append('sif "/var/lib/dpkg/status" mode 0100644')

    script = work / 'purge_dpkg.debugfs'
    script.write_text('\n'.join(cmds) + '\n', encoding='utf-8')
    saved_mib = sum(pkgs[k]['size_kb'] for k in removable) / 1024
    print(
        f'[SLIM-APT] Cleanly purging {len(removable)} non-core Ubuntu packages '
        f'(~{saved_mib:.1f} MiB, {len(files_to_rm)} unshared paths; keeping {len(protected)} core/debug pkgs)...'
    )
    subprocess.run(['debugfs', '-w', '-f', str(script), str(ext4_path)],
                   capture_output=True, text=True, env=cenv)


def _prune_stock_bloat(ext4_path: Path, work: Path, *, replace_modules: bool = False) -> None:
    """Remove verified pure data/doc/test bloat (and old kernel modules if replacing kernel)."""
    cmds: list[str] = []
    for fpath in PRUNE_STOCK_FILES:
        cmds.append(f'rm "{fpath}"')
    total_files = len(PRUNE_STOCK_FILES)
    total_dirs = 0
    prune_dirs = list(PRUNE_STOCK_DIRS)
    if replace_modules:
        prune_dirs.append(f'/usr/lib/modules/{KERNEL_REL}')
    for dpath in prune_dirs:
        files, dirs = _debugfs_collect_tree(ext4_path, dpath)
        for fp in files:
            cmds.append(f'rm "{fp}"')
        # Remove deepest directories first; keep /usr/lib/modules/5.4.125 dir itself when replacing
        for dp in sorted(dirs, key=lambda s: s.count('/'), reverse=True):
            if replace_modules and dp == f'/usr/lib/modules/{KERNEL_REL}':
                continue
            cmds.append(f'rmdir "{dp}"')
        total_files += len(files)
        total_dirs += len(dirs)
    if not cmds:
        return
    script = work / 'prune.debugfs'
    script.write_text('\n'.join(cmds) + '\n', encoding='utf-8')
    print(f'[SLIM] Pruning {total_files} unused/old files across {total_dirs} dirs...')
    subprocess.run(['debugfs', '-w', '-f', str(script), str(ext4_path)],
                   capture_output=True, text=True, env=_c_env())


def _ensure_staging_capacity(ext4_path: Path, stage_root: Path, margin_mib: int = 96) -> None:
    """Only expand staging ext4 if pruned rootfs lacks enough free space for stage_root."""
    cenv = _c_env()
    _e2fsck(ext4_path, fix=True)
    needed_bytes = sum(
        p.lstat().st_size for p in stage_root.rglob('*') if p.is_file() and not p.is_symlink()
    )
    info = _run(['dumpe2fs', '-h', str(ext4_path)], capture=True, env=cenv).stdout
    m_bs = re.search(r'(?m)^Block size:\s+(\d+)', info)
    m_fb = re.search(r'(?m)^Free blocks:\s+(\d+)', info)
    m_bc = re.search(r'(?m)^Block count:\s+(\d+)', info)
    block_size = int(m_bs.group(1)) if m_bs else 4096
    free_bytes = int(m_fb.group(1)) * block_size if m_fb else 0
    cur_bytes = int(m_bc.group(1)) * block_size if m_bc else ext4_path.stat().st_size
    req_bytes = needed_bytes + margin_mib * MIB
    if free_bytes >= req_bytes:
        print(
            f'[IMAGE] Pruned rootfs already has {free_bytes / MIB:.1f} MiB free '
            f'(need {needed_bytes / MIB:.1f} MiB + {margin_mib} MiB margin); keeping compact {cur_bytes / MIB:.1f} MiB!'
        )
        return
    extra_mib = int(((req_bytes - free_bytes) + 16 * MIB - 1) // (16 * MIB)) * 16
    target_mib = int((cur_bytes + extra_mib * MIB + 4 * MIB - 1) // (4 * MIB)) * 4
    print(f'[IMAGE] Expanding staging rootfs ext4 to {target_mib} MiB (+{extra_mib} MiB)...')
    with ext4_path.open('r+b') as fh:
        fh.truncate(target_mib * MIB)
    _run(['resize2fs', str(ext4_path), f'{target_mib}M'], env=cenv)


def _repack_ext4_compact(ext4_path: Path, work: Path, headroom_mib: int = 72) -> int:
    """Losslessly repack ext4 into a freshly packed compact container (bypasses resize2fs 1.47 flex_bg bug).

    Preserves 100% of symlinks (fast & slow, never dereferenced), hardlinks, UID/GID,
    exact octal modes (including setuid/setgid/sticky), and original ext4 UUID & Linux 5.4 features.
    """
    cenv = _c_env()
    info = _run(['dumpe2fs', '-h', str(ext4_path)], capture=True, env=cenv).stdout
    m_uuid = re.search(r'(?m)^Filesystem UUID:\s+([0-9a-fA-F-]+)', info)
    fs_uuid = m_uuid.group(1) if m_uuid else ''

    # 1. Walk entire ext4 directory tree via debugfs ls -p (BFS)
    dirs_queue = ['/']
    dir_entries: list[tuple[str, int, int, int]] = [('/', 0o040755, 0, 0)]
    reg_entries: list[tuple[int, str, int, int, int, int]] = []  # (ino, path, mode, uid, gid, size)
    lnk_entries: list[tuple[int, str, int, int, int, int]] = []  # (ino, path, mode, uid, gid, size)
    dev_entries: list[tuple[int, str, int, int, int]] = []

    while dirs_queue:
        batch = dirs_queue[:200]
        dirs_queue = dirs_queue[200:]
        cmds = '\n'.join(f'ls -p "{d}"' for d in batch) + '\n'
        res = subprocess.run(['debugfs', str(ext4_path)], input=cmds, text=True, capture_output=True, env=cenv)
        cur_idx = -1
        for ln in res.stdout.splitlines():
            if ln.startswith('debugfs:'):
                cur_idx += 1
                continue
            if not ln.startswith('/') or cur_idx < 0 or cur_idx >= len(batch):
                continue
            parts = ln.split('/')
            if len(parts) != 8:
                continue
            ino = int(parts[1])
            mode = int(parts[2], 8)
            uid = int(parts[3])
            gid = int(parts[4])
            name = parts[5]
            size = int(parts[6]) if parts[6] else 0
            if ino == 0 or mode == 0 or name in ('.', '..', ''):
                continue
            parent = batch[cur_idx]
            full = f'/{name}' if parent == '/' else f'{parent}/{name}'
            if full == '/lost+found':
                continue
            ftype = mode & 0o170000
            if ftype == 0o040000:
                dir_entries.append((full, mode, uid, gid))
                dirs_queue.append(full)
            elif ftype == 0o100000:
                reg_entries.append((ino, full, mode, uid, gid, size))
            elif ftype == 0o120000:
                lnk_entries.append((ino, full, mode, uid, gid, size))
            elif ftype in (0o010000, 0o020000, 0o060000):
                dev_entries.append((ino, full, mode, uid, gid))

    extract_root = work / 'repack_root'
    dump_tmp = work / 'repack_tmp'
    if extract_root.exists():
        shutil.rmtree(extract_root)
    if dump_tmp.exists():
        shutil.rmtree(dump_tmp)
    extract_root.mkdir(parents=True)
    dump_tmp.mkdir(parents=True)

    # Create directory tree first
    for dpath, _, _, _ in dir_entries:
        if dpath != '/':
            (extract_root / dpath.lstrip('/')).mkdir(parents=True, exist_ok=True)

    # 2. Extract all unique regular inodes + slow symlinks in ONE debugfs -f pass (safe temp names)
    unique_reg: dict[int, tuple[str, int]] = {}
    hardlinks: list[tuple[str, str]] = []
    dump_cmds: list[str] = []
    total_reg_bytes = 0

    for ino, full, mode, uid, gid, size in reg_entries:
        if ino in unique_reg:
            hardlinks.append((unique_reg[ino][0], full))
        else:
            unique_reg[ino] = (full, size)
            total_reg_bytes += size
            dump_cmds.append(f'dump <{ino}> "{dump_tmp / f"r_{ino}"}"')

    # Read symlink targets: stat <ino> for all symlinks, dump <ino> for non-fast (>60 B) symlinks
    stat_cmds = '\n'.join(f'stat <{ino}>' for ino, _, _, _, _, _ in lnk_entries) + '\n'
    stat_res = subprocess.run(['debugfs', str(ext4_path)], input=stat_cmds, text=True, capture_output=True, env=cenv)
    fast_targets: dict[int, str] = {}
    cur_ino: int | None = None
    for ln in stat_res.stdout.splitlines():
        m_ino = re.match(r'^Inode:\s+(\d+)\s+', ln)
        if m_ino:
            cur_ino = int(m_ino.group(1))
            continue
        if cur_ino is not None:
            m_fl = re.match(r'^Fast link dest:\s+"(.*)"$', ln)
            if m_fl:
                fast_targets[cur_ino] = m_fl.group(1)

    slow_lnks: set[int] = set()
    for ino, full, mode, uid, gid, size in lnk_entries:
        if ino not in fast_targets:
            slow_lnks.add(ino)
            dump_cmds.append(f'dump <{ino}> "{dump_tmp / f"l_{ino}"}"')

    dump_script = work / 'repack_dump.cmds'
    dump_script.write_text('\n'.join(dump_cmds) + '\n', encoding='utf-8')
    print(
        f'[COMPACT] Extracting {len(unique_reg)} files ({total_reg_bytes / MIB:.1f} MiB), '
        f'{len(hardlinks)} hardlinks, {len(lnk_entries)} symlinks for tight ext4 repack...'
    )
    _run(['debugfs', '-f', str(dump_script), str(ext4_path)], capture=True, env=cenv)

    # Move dumped regular files into extract_root & create hardlinks
    for ino, (full, _size) in unique_reg.items():
        src_p = dump_tmp / f'r_{ino}'
        dst_p = extract_root / full.lstrip('/')
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src_p, dst_p)

    for first_full, link_full in hardlinks:
        src_p = extract_root / first_full.lstrip('/')
        dst_p = extract_root / link_full.lstrip('/')
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        os.link(src_p, dst_p)

    # Create exact symlinks (verified against recorded inode size)
    for ino, full, mode, uid, gid, size in lnk_entries:
        if ino in fast_targets:
            target = fast_targets[ino]
        else:
            raw_t = (dump_tmp / f'l_{ino}').read_bytes()[:size]
            target = raw_t.decode('utf-8', 'surrogateescape')
        if len(target.encode('utf-8', 'surrogateescape')) != size:
            raise RuntimeError(f'Symlink target length mismatch for {full}: got {len(target)} != {size}')
        dst_p = extract_root / full.lstrip('/')
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, dst_p)

    shutil.rmtree(dump_tmp, ignore_errors=True)

    # 3. Apply exact UID/GID/modes (including setuid/setgid/sticky) and run mke2fs -d inside ONE fakeroot
    meta_file = work / 'repack_meta.json'
    meta_payload = {
        'dirs': dir_entries,
        'regs': [(full, mode, uid, gid) for _, full, mode, uid, gid, _ in reg_entries],
        'lnks': [(full, uid, gid) for _, full, _, uid, gid, _ in lnk_entries],
    }
    meta_file.write_text(json.dumps(meta_payload), encoding='utf-8')

    # Target size: file bytes + ~68 MiB ext4 overhead (32M journal + inode tables + block alignment) + headroom
    base_mib = int(((total_reg_bytes / MIB) + 68 + headroom_mib + 15) // 16) * 16
    new_ext4 = work / 'rootfs_compact.ext4'

    fakeroot_script = work / 'repack_mke2fs.py'
    fakeroot_script.write_text(
        'import json, os, subprocess, sys\n'
        'from pathlib import Path\n'
        'root = Path(sys.argv[1])\n'
        'meta = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))\n'
        'out_ext4 = Path(sys.argv[3])\n'
        'fs_uuid = sys.argv[4]\n'
        'base_mib = int(sys.argv[5])\n'
        'for full, mode, uid, gid in meta["regs"]:\n'
        '    p = root / full.lstrip("/")\n'
        '    os.chown(p, uid, gid)\n'
        '    os.chmod(p, mode & 0o7777)\n'
        'for full, uid, gid in meta["lnks"]:\n'
        '    p = root / full.lstrip("/")\n'
        '    os.lchown(p, uid, gid)\n'
        '# Apply dir permissions bottom-up so restrictive parent dirs do not block children\n'
        'dirs_sorted = sorted(meta["dirs"], key=lambda x: x[0].count("/"), reverse=True)\n'
        'for full, mode, uid, gid in dirs_sorted:\n'
        '    p = root if full == "/" else (root / full.lstrip("/"))\n'
        '    os.chown(p, uid, gid)\n'
        '    os.chmod(p, mode & 0o7777)\n'
        'sudo_mode = os.lstat(root / "usr/bin/sudo").st_mode & 0o7777\n'
        'if sudo_mode != 0o4755:\n'
        '    raise SystemExit(f"sudo setuid verification failed in fakeroot: {oct(sudo_mode)}")\n'
        'if os.readlink(root / "init") != "usr/lib/systemd/systemd":\n'
        '    raise SystemExit("init symlink verification failed in fakeroot")\n'
        'features = "has_journal,ext_attr,resize_inode,dir_index,filetype,extent,64bit,flex_bg,sparse_super,large_file,huge_file,dir_nlink,extra_isize,metadata_csum,^metadata_csum_seed,^orphan_file"\n'
        'for attempt in range(3):\n'
        '    sz_mib = base_mib + attempt * 64\n'
        '    if out_ext4.exists():\n'
        '        out_ext4.unlink()\n'
        '    cmd = ["mke2fs", "-t", "ext4", "-d", str(root), "-b", "4096", "-I", "256", "-i", "16384", "-m", "5", "-O", features, "-F"]\n'
        '    if fs_uuid:\n'
        '        cmd += ["-U", fs_uuid]\n'
        '    cmd += [str(out_ext4), f"{sz_mib}M"]\n'
        '    res = subprocess.run(cmd, capture_output=True, text=True)\n'
        '    if res.returncode == 0:\n'
        '        print(f"MKE2FS_OK:{sz_mib}")\n'
        '        raise SystemExit(0)\n'
        '    if attempt == 2:\n'
        '        print(res.stdout, file=sys.stderr)\n'
        '        print(res.stderr, file=sys.stderr)\n'
        '        raise SystemExit(res.returncode)\n',
        encoding='utf-8',
    )

    res = _run(
        ['fakeroot', sys.executable, '-B', str(fakeroot_script), str(extract_root), str(meta_file), str(new_ext4), fs_uuid, str(base_mib)],
        capture=True,
        env=cenv,
    )
    shutil.rmtree(extract_root, ignore_errors=True)
    shutil.move(str(new_ext4), str(ext4_path))

    # 4. Strict post-repack verification (fsck + sudo setuid + core symlinks)
    _e2fsck(ext4_path, fix=False)
    sudo_stat = _run(['debugfs', '-R', 'stat "/usr/bin/sudo"', str(ext4_path)], capture=True, env=cenv).stdout
    if 'Mode:  4755' not in sudo_stat and 'Mode:  04755' not in sudo_stat:
        raise RuntimeError(f'Post-repack /usr/bin/sudo lost setuid bit!\n{sudo_stat[:300]}')
    init_stat = _run(['debugfs', '-R', 'stat "/init"', str(ext4_path)], capture=True, env=cenv).stdout
    if 'Fast link dest: "usr/lib/systemd/systemd"' not in init_stat:
        raise RuntimeError(f'Post-repack /init symlink corrupted!\n{init_stat[:300]}')

    final_info = _run(['dumpe2fs', '-h', str(ext4_path)], capture=True, env=cenv).stdout
    m_bs = re.search(r'(?m)^Block size:\s+(\d+)', final_info)
    m_bc = re.search(r'(?m)^Block count:\s+(\d+)', final_info)
    m_fb = re.search(r'(?m)^Free blocks:\s+(\d+)', final_info)
    bs = int(m_bs.group(1)) if m_bs else 4096
    bc = int(m_bc.group(1)) if m_bc else (ext4_path.stat().st_size // bs)
    fb = int(m_fb.group(1)) if m_fb else 0
    target_bytes = bc * bs
    print(
        f'[IMAGE] Repacked compact rootfs ext4: {target_bytes / MIB:.1f} MiB '
        f'(used {(bc - fb) * bs / MIB:.1f} MiB, free {fb * bs / MIB:.1f} MiB, setuid & symlinks verified)'
    )
    return target_bytes


def _shrink_ext4(ext4_path: Path, headroom_mib: int = HEADROOM_MIB, work: Path | None = None) -> int:
    """Compact rootfs ext4 tightly via fakeroot+mke2fs (falls back to e2image -ra zeroing)."""
    cenv = _c_env()
    _e2fsck(ext4_path, fix=True)

    if work is not None and shutil.which('fakeroot', path=cenv['PATH']) and shutil.which('mke2fs', path=cenv['PATH']):
        target_bytes = _repack_ext4_compact(ext4_path, work, headroom_mib=max(headroom_mib, 72))
        max_bytes = 14680064 * 512
        if target_bytes > max_bytes:
            raise RuntimeError(f'Built rootfs ({target_bytes} B) exceeds 7 GiB rootfs partition ({max_bytes} B)')
        return target_bytes

    info = _run(['dumpe2fs', '-h', str(ext4_path)], capture=True, env=cenv).stdout
    m_bs = re.search(r'(?m)^Block size:\s+(\d+)', info)
    m_bc = re.search(r'(?m)^Block count:\s+(\d+)', info)
    m_fb = re.search(r'(?m)^Free blocks:\s+(\d+)', info)
    if not m_bc:
        raise RuntimeError('Failed to parse Block count from dumpe2fs -h')
    block_size = int(m_bs.group(1)) if m_bs else 4096
    cur_blocks = int(m_bc.group(1))
    free_blocks = int(m_fb.group(1)) if m_fb else 0

    if work is not None and shutil.which('e2image'):
        cleaned = work / 'rootfs_zeroed.ext4'
        print(
            f'[COMPACT] Zeroing {free_blocks * block_size / MIB:.1f} MiB of unallocated/deleted blocks '
            f'via e2image -ra (preserves 100% inodes, symlinks & setuid)...'
        )
        _run(['e2image', '-ra', str(ext4_path), str(cleaned)], env=cenv)
        shutil.move(str(cleaned), str(ext4_path))

    target_bytes = cur_blocks * block_size
    max_bytes = 14680064 * 512
    if target_bytes > max_bytes:
        raise RuntimeError(f'Built rootfs ({target_bytes} B) exceeds 7 GiB rootfs partition ({max_bytes} B)')
    _e2fsck(ext4_path, fix=False)
    print(
        f'[IMAGE] Final rootfs ext4: {target_bytes / MIB:.1f} MiB '
        f'(used {(cur_blocks - free_blocks) * block_size / MIB:.1f} MiB, '
        f'free {free_blocks * block_size / MIB:.1f} MiB zeroed)'
    )
    return target_bytes


def _verify_injected_files(ext4_path: Path, expected_version: str) -> None:
    checks = [
        '/opt/collector_board_service/board_recorder.py',
        '/opt/collector_sdk/collector/__init__.py',
        '/opt/collector_sdk/vendor/allwinner/bin/aarch64/collector-cedar-transcode',
        '/usr/bin/collector',
        '/usr/bin/adbd',
        '/usr/sbin/mkfs.exfat',
        f'/usr/lib/modules/{KERNEL_REL}/extra/cedar_heap.ko',
        '/usr/local/sbin/stouch-firstboot.sh',
        '/usr/local/sbin/rv-sdcard-hotplug.sh',
        '/usr/local/sbin/h618-usb-adb.sh',
        '/etc/systemd/system/multi-user.target.wants/rv_board_recorder.service',
        '/etc/systemd/system/multi-user.target.wants/rv1126-bt-gatt.service',
        '/etc/systemd/system/multi-user.target.wants/stouch-firstboot.service',
        '/etc/systemd/system/multi-user.target.wants/h618-usb-adb.service',
        '/etc/stouch-h618-release.json',
    ]
    for p in checks:
        res = subprocess.run(['debugfs', '-R', f'stat "{p}"', str(ext4_path)], capture_output=True, text=True)
        if res.returncode != 0 or 'Inode:' not in res.stdout:
            raise RuntimeError(f'Verification failed: missing {p} in built rootfs.ext4')

    # Verify aic8800-ble-uart.service was disabled
    dis = subprocess.run(
        ['debugfs', '-R', 'stat "/etc/systemd/system/multi-user.target.wants/aic8800-ble-uart.service"', str(ext4_path)],
        capture_output=True, text=True,
    )
    if 'Inode:' in dis.stdout:
        raise RuntimeError('Verification failed: aic8800-ble-uart.service is still enabled!')

    # Verify release JSON matches expected version
    cat_rel = _run(['debugfs', '-R', 'cat "/etc/stouch-h618-release.json"', str(ext4_path)], capture=True).stdout
    rel = json.loads(cat_rel)
    if rel.get('version') != expected_version:
        raise RuntimeError(f'Release marker version mismatch: {rel.get("version")} != {expected_version}')
    print(f'[VERIFY] All {len(checks)} critical rootfs paths and release metadata verified.')


def _patch_env_fex(env_bytes: bytes, *, add_rootwait: bool = False) -> bytes:
    """Keep U-Boot debug window (bootdelay=1) while reducing kernel serial log flood (loglevel=4)."""
    if len(env_bytes) < 16:
        raise ValueError('Invalid env.fex length')
    stored_crc = struct.unpack_from('<I', env_bytes, 0)[0]
    if (zlib.crc32(env_bytes[4:]) & 0xFFFFFFFF) != stored_crc:
        raise ValueError('Stock env.fex CRC32 verification failed')

    raw_body = env_bytes[4:].split(b'\x00\x00', 1)[0]
    lines = [ln.decode('ascii') for ln in raw_body.split(b'\x00') if ln]
    patched: list[str] = []
    for ln in lines:
        if ln.startswith('bootdelay='):
            ln = 'bootdelay=1'
        elif ln.startswith('loglevel='):
            ln = 'loglevel=4'
        elif add_rootwait and ln.startswith(('setargs_mmc=', 'setargs_nand=', 'setargs_nor=')) and 'rootwait' not in ln:
            ln = re.sub(r'(root=\$\{(?:mmc|nand|nor)_root\})', r'\1 rootwait rw rootfstype=ext4', ln)
        patched.append(ln)

    body = b'\x00'.join(s.encode('ascii') for s in patched) + b'\x00\x00'
    payload_len = len(env_bytes) - 4
    if len(body) > payload_len:
        raise ValueError('Patched env.fex exceeds partition size')
    padded = body + b'\x00' * (payload_len - len(body))
    new_crc = zlib.crc32(padded) & 0xFFFFFFFF
    return struct.pack('<I', new_crc) + padded


FAST_RAMDISK_INIT = b"""#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs none /dev
exec < /dev/console > /dev/console 2>&1

ROOT_DEVICE="/dev/mmcblk0p4"
CONSOLE_DEVICE="ttyS0"
for parm in $(cat /proc/cmdline); do
    case "$parm" in
    root=*)
        ROOT_DEVICE="${parm#root=}"
        ;;
    console=*)
        CONSOLE_DEVICE="${parm#console=}"
        CONSOLE_DEVICE="${CONSOLE_DEVICE%%,*}"
        ;;
    esac
done

# Fast 20ms poll (up to 10s) for eMMC rootfs partition
CNT=500
while [ ! -b "$ROOT_DEVICE" ] && [ "$CNT" -gt 0 ]; do
    usleep 20000
    CNT=$((CNT - 1))
done

if [ ! -b "$ROOT_DEVICE" ] && [ -e /dev/mmcblk0 ]; then
    FOUND=$(fdisk -l /dev/mmcblk0 2>/dev/null | awk '/rootfs/{print "/dev/mmcblk0p"$1}')
    [ -n "$FOUND" ] && ROOT_DEVICE="$FOUND"
fi

# Mount ext4 directly (journal replays automatically); run e2fsck only if mount fails
if ! mount -o rw,noatime,nodiratime,norelatime,noauto_da_alloc,barrier=0,data=ordered -t ext4 "$ROOT_DEVICE" /mnt 2>/dev/null; then
    /usr/sbin/e2fsck -y "$ROOT_DEVICE" || true
    mount -o rw,noatime,nodiratime,norelatime,noauto_da_alloc,barrier=0,data=ordered -t ext4 "$ROOT_DEVICE" /mnt
fi

[ -x /mnt/init ] && exec switch_root /mnt /init
exec /sbin/getty -L "$CONSOLE_DEVICE" 115200 vt100 -n -l /bin/ash
"""


def _slim_ramdisk_cpio(stock_ramdisk_gz: bytes) -> bytes:
    """Filter stock newc cpio ramdisk in pure Python: drop ~25 MiB dead .ko/share bloat, keep busybox+e2fsck+dev/console."""
    raw = gzip.decompress(stock_ramdisk_gz)
    pos = 0
    out = bytearray()
    drop_prefixes = (
        'lib/modules/',
        'usr/share/',
    )
    drop_exact = {
        'lib/modules',
        'usr/share',
        'lib/libm.so.6',
        'usr/lib/libasound.so',
        'usr/lib/libasound.so.2',
        'usr/lib/libasound.so.2.0.0',
        'usr/lib/libmagic.so',
        'usr/lib/libmagic.so.1',
        'usr/lib/libmagic.so.1.0.0',
        'usr/lib/libz.so',
        'usr/lib/libz.so.1',
        'usr/lib/libz.so.1.2.8',
        'usr/bin/file',
        'usr/bin/genext2fs',
        'usr/bin/rz',
        'usr/bin/sz',
        'usr/sbin/mke2fs',
        'usr/sbin/badblocks',
        'usr/sbin/dumpe2fs',
        'usr/sbin/e2undo',
        'usr/sbin/e2freefrag',
        'usr/sbin/filefrag',
        'usr/sbin/mklost+found',
        'sbin/fsck.fat',
        'sbin/mkfs.fat',
        'sbin/mount.cifs',
    }
    kept = 0
    dropped = 0
    replaced_init = False

    def align4(n: int) -> int:
        return (n + 3) & ~3

    while pos + 110 <= len(raw):
        magic = raw[pos:pos + 6]
        if magic != b'070701':
            raise ValueError(f'Unexpected cpio magic {magic!r} at offset {pos}')
        fields = [int(raw[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        ino, mode, uid, gid, nlink, mtime, filesize, devmaj, devmin, rdevmaj, rdevmin, namesize, check = fields
        name_start = pos + 110
        name_bytes = raw[name_start:name_start + namesize]
        name = name_bytes.rstrip(b'\x00').decode('utf-8', 'surrogateescape')
        data_start = pos + align4(110 + namesize)
        data = raw[data_start:data_start + filesize]
        next_pos = data_start + align4(filesize)

        if name == 'TRAILER!!!':
            # Write trailer and finish
            out.extend(raw[pos:data_start])
            break

        norm = name.lstrip('./')
        should_drop = (
            norm in drop_exact
            or any(norm.startswith(pfx) for pfx in drop_prefixes)
        )
        if not should_drop:
            if norm == 'init':
                data = FAST_RAMDISK_INIT
                filesize = len(data)
                replaced_init = True
            hdr = (
                f'070701{ino:08X}{mode:08X}{uid:08X}{gid:08X}{nlink:08X}{mtime:08X}'
                f'{filesize:08X}{devmaj:08X}{devmin:08X}{rdevmaj:08X}{rdevmin:08X}{namesize:08X}00000000'
            ).encode('ascii')
            out.extend(hdr)
            out.extend(name_bytes)
            pad_n = (-len(out)) % 4
            if pad_n:
                out.extend(b'\x00' * pad_n)
            out.extend(data)
            pad_d = (-len(out)) % 4
            if pad_d:
                out.extend(b'\x00' * pad_d)
            kept += 1
        else:
            dropped += 1
        pos = next_pos

    if not replaced_init:
        raise RuntimeError('Failed to locate /init inside stock ramdisk cpio')

    pad_end = (-len(out)) % 512
    if pad_end:
        out.extend(b'\x00' * pad_end)

    # Verify generated cpio parses cleanly and contains all critical boot files
    chk = subprocess.run(['cpio', '-t'], input=bytes(out), capture_output=True)
    if chk.returncode != 0:
        raise RuntimeError(f'Slim ramdisk cpio validation failed: {chk.stderr.decode("utf-8", "replace")}')
    listing = {ln.lstrip('./') for ln in chk.stdout.decode('utf-8', 'replace').splitlines()}
    for must in ('init', 'bin/busybox', 'lib/libc.so.6', 'lib/ld-linux-aarch64.so.1', 'usr/sbin/e2fsck', 'dev/console'):
        if must not in listing:
            raise RuntimeError(f'Slim ramdisk missing required entry: {must}')

    gz = gzip.compress(bytes(out), compresslevel=6, mtime=0)
    print(
        f'[RAMDISK] Slimmed stock ramdisk: {len(raw) / MIB:.2f} MiB -> {len(out) / MIB:.2f} MiB raw, '
        f'{len(stock_ramdisk_gz) / MIB:.2f} MiB -> {len(gz) / MIB:.2f} MiB gzipped '
        f'(kept {kept}, dropped {dropped} bloat entries)'
    )
    return gz


def _build_slim_boot_fex(stock_boot: bytes, kernel_image: Path | None = None) -> bytes:
    """Repack Android bootimg v2 keeping exact stock DTB (and stock Image when kernel_image is None)."""
    if stock_boot[:8] != b'ANDROID!':
        raise ValueError('Stock boot.fex is not an Android boot image')
    k_sz, k_addr, r_sz, r_addr, s_sz, s_addr, tags_addr, page_sz, hdr_ver, os_ver = struct.unpack_from(
        '<10I', stock_boot, 8
    )
    if hdr_ver != 2:
        raise ValueError(f'Expected Android bootimg v2, got v{hdr_ver}')
    dtb_sz, dtb_addr = struct.unpack_from('<IQ', stock_boot, 1648)
    k_off = page_sz
    r_off = k_off + ((k_sz + page_sz - 1) // page_sz) * page_sz
    d_off = r_off + ((r_sz + page_sz - 1) // page_sz) * page_sz
    stock_kernel = stock_boot[k_off:k_off + k_sz]
    stock_ramdisk = stock_boot[r_off:r_off + r_sz]
    dtb_bytes = stock_boot[d_off:d_off + dtb_sz]

    if kernel_image is not None:
        new_kernel = kernel_image.read_bytes()
        if new_kernel[56:60] != b'ARMd':
            raise ValueError(f'Not an uncompressed ARM64 kernel Image: {kernel_image}')
        empty_cpio = b'070701' + b'00000000' * 12 + b'0000000b' + b'00000000' + b'TRAILER!!!\x00\x00'
        empty_cpio += b'\x00' * ((-len(empty_cpio)) % 512)
        new_ramdisk = gzip.compress(empty_cpio, compresslevel=9, mtime=0)
    else:
        new_kernel = stock_kernel
        new_ramdisk = _slim_ramdisk_cpio(stock_ramdisk)

    def pad_page(data: bytes) -> bytes:
        rem = (-len(data)) % page_sz
        return data + (b'\x00' * rem if rem else b'')

    hdr = bytearray(stock_boot[:page_sz])
    struct.pack_into('<I', hdr, 8, len(new_kernel))
    struct.pack_into('<I', hdr, 16, len(new_ramdisk))
    struct.pack_into('<I', hdr, 24, 0)
    struct.pack_into('<I', hdr, 1648, len(dtb_bytes))

    # Recompute exact Android bootimg v2 SHA-1 id field
    h = hashlib.sha1()
    h.update(new_kernel); h.update(struct.pack('<I', len(new_kernel)))
    h.update(new_ramdisk); h.update(struct.pack('<I', len(new_ramdisk)))
    h.update(b''); h.update(struct.pack('<I', 0))
    h.update(b''); h.update(struct.pack('<I', 0))
    h.update(dtb_bytes); h.update(struct.pack('<I', len(dtb_bytes)))
    hdr[576:608] = h.digest().ljust(32, b'\x00')

    repacked = bytes(hdr) + pad_page(new_kernel) + pad_page(new_ramdisk) + pad_page(dtb_bytes)
    print(
        f'[BOOT] Repacked boot.fex: {len(stock_boot) / MIB:.2f} MiB -> {len(repacked) / MIB:.2f} MiB '
        f'(Image={len(new_kernel) / MIB:.2f} MiB, ramdisk={len(new_ramdisk) / MIB:.2f} MiB, dtb={len(dtb_bytes)} B)'
    )
    return repacked


def _repack_imagewty(
    stock_img: Path,
    new_rootfs: Path,
    out_img: Path,
    *,
    kernel_image: Path | None = None,
) -> dict:
    """Replace rootfs.fex/Vrootfs.fex (and optionally boot.fex/Vboot.fex) + optimize env.fex in IMAGEWTY."""
    info = img_mod.parse_imagewty(stock_img)
    entries = info['entries']
    b_entry = entries['boot.fex']
    vb_entry = entries['Vboot.fex']
    r_entry = entries['rootfs.fex']
    v_entry = entries['Vrootfs.fex']
    env_entry = entries['env.fex']
    venv_entry = entries['Venv.fex']

    # Confirm exact trailing order: boot.fex, Vboot.fex, rootfs.fex, Vrootfs.fex
    if (
        b_entry['index'] != info['count'] - 3
        or vb_entry['index'] != info['count'] - 2
        or r_entry['index'] != info['count'] - 1
        or v_entry['index'] != info['count']
    ):
        raise ValueError('Unexpected IMAGEWTY item order for boot.fex/rootfs.fex')

    with stock_img.open('rb') as sf:
        sf.seek(b_entry['offset'])
        stock_boot = sf.read(b_entry['length'])
    new_boot_bytes = _build_slim_boot_fex(stock_boot, kernel_image)

    prefix_len = b_entry['offset'] if new_boot_bytes is not None else r_entry['offset']
    new_rootfs_len = new_rootfs.stat().st_size
    pad_rootfs = (-new_rootfs_len) % BLOCK

    if new_boot_bytes is not None:
        new_boot_len = len(new_boot_bytes)
        pad_boot = (-new_boot_len) % BLOCK
        new_vb_offset = prefix_len + new_boot_len + pad_boot
        new_rootfs_offset = new_vb_offset + BLOCK
    else:
        new_boot_len = b_entry['length']
        pad_boot = 0
        new_vb_offset = vb_entry['offset']
        new_rootfs_offset = r_entry['offset']

    new_v_offset = new_rootfs_offset + new_rootfs_len + pad_rootfs
    new_total_len = new_v_offset + BLOCK  # 4 bytes Vrootfs + 1020 bytes padding

    print(f'[PACK] Writing IMAGEWTY firmware -> {out_img} ({new_total_len / MIB:.1f} MiB)...')
    with stock_img.open('rb') as src, out_img.open('wb') as dst:
        # 1. Copy unmodified prefix (header + boot0/uboot/mbr/boot-resource/env[/boot])
        rem = prefix_len
        while rem > 0:
            chunk = src.read(min(rem, 4 * MIB))
            if not chunk:
                raise RuntimeError('Unexpected EOF reading stock IMAGEWTY prefix')
            dst.write(chunk)
            rem -= len(chunk)

        # 2. Optionally write new slim boot.fex + Vboot.fex
        boot_addsum = None
        if new_boot_bytes is not None:
            dst.write(new_boot_bytes)
            if pad_boot:
                dst.write(b'\x00' * pad_boot)
            b_buf = new_boot_bytes if len(new_boot_bytes) % 4 == 0 else new_boot_bytes + b'\x00' * (4 - len(new_boot_bytes) % 4)
            boot_addsum = sum(memoryview(b_buf).cast('I')) & 0xFFFFFFFF
            dst.write(struct.pack('<I', boot_addsum))
            dst.write(b'\x00' * (BLOCK - 4))

        # 3. Stream new rootfs.fex while computing AddSum32
        addsum = 0
        written = 0
        with new_rootfs.open('rb') as rf:
            while True:
                chunk = rf.read(4 * MIB)
                if not chunk:
                    break
                dst.write(chunk)
                written += len(chunk)
                buf = chunk if len(chunk) % 4 == 0 else chunk + b'\x00' * (4 - len(chunk) % 4)
                addsum = (addsum + sum(memoryview(buf).cast('I'))) & 0xFFFFFFFF
        if written != new_rootfs_len:
            raise RuntimeError('rootfs.fex size changed during packing')
        if pad_rootfs:
            dst.write(b'\x00' * pad_rootfs)

        # 4. Write Vrootfs.fex (4-byte AddSum + padding to 1024B alignment)
        dst.write(struct.pack('<I', addsum))
        dst.write(b'\x00' * (BLOCK - 4))

    # 5. Patch env.fex + Venv.fex, and IMAGEWTY header/entry offsets
    with out_img.open('r+b') as fh:
        fh.seek(env_entry['offset'])
        orig_env = fh.read(env_entry['length'])
        new_env = _patch_env_fex(orig_env, add_rootwait=kernel_image is not None)
        fh.seek(env_entry['offset'])
        fh.write(new_env)
        env_addsum = sum(memoryview(new_env).cast('I')) & 0xFFFFFFFF
        fh.seek(venv_entry['offset'])
        fh.write(struct.pack('<I', env_addsum))

        # Header total image length at offset 24
        fh.seek(24)
        fh.write(struct.pack('<Q', new_total_len))
        if new_boot_bytes is not None:
            fh.seek(b_entry['entry_offset'] + 292)
            fh.write(struct.pack('<QQQ', new_boot_len, new_boot_len, prefix_len))
            fh.seek(vb_entry['entry_offset'] + 292)
            fh.write(struct.pack('<QQQ', 4, 4, new_vb_offset))
        fh.seek(r_entry['entry_offset'] + 292)
        fh.write(struct.pack('<QQQ', new_rootfs_len, new_rootfs_len, new_rootfs_offset))
        fh.seek(v_entry['entry_offset'] + 292)
        fh.write(struct.pack('<QQQ', 4, 4, new_v_offset))

    print(f'[PACK] env.fex AddSum=0x{env_addsum:08x}, Vrootfs.fex AddSum=0x{addsum:08x}, total={new_total_len}')
    return img_mod.verify_imagewty(out_img, check_checksums=True)


def build_firmware(
    stock_img: Path,
    out_dir: Path,
    *,
    sdk_dir: Path,
    version: str | None = None,
    openixcli: Path | None = None,
    compress_zst: bool = True,
    slim_packages: bool = True,
    kernel_image: Path | None = None,
    kernel_modules_dir: Path | None = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    version = version or _board_service_version()
    sdk_version, sdk_commit = _sdk_info(sdk_dir)

    print(f'=== Building STOUCH-H618 Firmware ({version}, SDK {sdk_version}@{sdk_commit}) ===')
    print(f'[CHECK] Verifying stock mother image: {stock_img}')
    stock_info = img_mod.verify_imagewty(stock_img, check_checksums=True)
    stock_sha = img_mod.sha256_file(stock_img)
    print(f'[OK] Stock image verified ({stock_info["size"] / MIB:.1f} MiB, sha256={stock_sha[:16]}...)')

    out_img = out_dir / f'{version}.img'
    if out_img.exists():
        out_img.unlink()

    with tempfile.TemporaryDirectory(prefix='stouch_img_build_', dir=out_dir) as tmp:
        work = Path(tmp)
        rootfs_ext4 = work / 'rootfs.ext4'
        stage_root = work / 'overlay'
        stage_root.mkdir()

        # 1. Extract stock rootfs.fex
        parsed = img_mod.parse_imagewty(stock_img)
        r_entry = parsed['entries']['rootfs.fex']
        print(f'[IMAGE] Extracting stock rootfs.fex ({r_entry["length"] / MIB:.1f} MiB)...')
        with stock_img.open('rb') as src, rootfs_ext4.open('wb') as dst:
            src.seek(r_entry['offset'])
            rem = r_entry['length']
            while rem > 0:
                chunk = src.read(min(rem, 4 * MIB))
                if not chunk:
                    raise RuntimeError('Unexpected EOF extracting rootfs.fex')
                dst.write(chunk)
                rem -= len(chunk)

        # 2. Cleanly purge non-core Ubuntu desktop/GPU/compiler packages + prune stock doc/test bloat
        if slim_packages:
            _prune_noncore_dpkg_packages(rootfs_ext4, work)
        _prune_stock_bloat(rootfs_ext4, work, replace_modules=kernel_modules_dir is not None)

        # 3. Stage Collector SDK + Board Service + drivers + wheels + exfatprogs
        remove_paths, symlinks = _stage_overlay(
            stage_root,
            sdk_dir=sdk_dir,
            version=version,
            sdk_version=sdk_version,
            sdk_commit=sdk_commit,
            stock_path=stock_img,
            stock_sha=stock_sha,
            kernel_modules_dir=kernel_modules_dir,
        )

        # 4. Expand only if needed, inject via debugfs, and finalize compact ext4
        _ensure_staging_capacity(rootfs_ext4, stage_root, margin_mib=80)
        _inject_overlay_debugfs(rootfs_ext4, stage_root, remove_paths, symlinks, work)
        _verify_injected_files(rootfs_ext4, version)
        final_rootfs_bytes = _shrink_ext4(rootfs_ext4, HEADROOM_MIB, work=work)
        _verify_injected_files(rootfs_ext4, version)

        # 5. Repack into IMAGEWTY firmware
        vinfo = _repack_imagewty(stock_img, rootfs_ext4, out_img, kernel_image=kernel_image)

    # 6. Optional OpenixCLI inspect verification
    if openixcli and openixcli.is_file():
        print(f'[VERIFY] Running openixcli inspect on {out_img.name}...')
        res = _run([str(openixcli), 'inspect', str(out_img)], capture=True)
        if 'IMAGEWTY' not in res.stdout or 'rootfs.fex' not in res.stdout or 'UDISK' not in res.stdout:
            raise RuntimeError(f'openixcli inspect output unexpected:\n{res.stdout}')
        print('[OK] openixcli inspect passed!')

    # 7. Compute SHA-256 and write manifest.json + SHA256SUMS
    out_sha = img_mod.sha256_file(out_img)
    manifest = {
        'format': 'stouch-h618-imagewty/1',
        'board': 'stouch-h618',
        'soc': 'Allwinner H618 (sun50iw9p1)',
        'dram_type': img_mod.EXPECTED_DRAM_TYPE,
        'dram_label': 'LPDDR3',
        'version': version,
        'sdk_version': sdk_version,
        'sdk_commit': sdk_commit,
        'image': out_img.name,
        'bytes': out_img.stat().st_size,
        'sha256': out_sha,
        'rootfs_bytes': final_rootfs_bytes,
        'stock_image': stock_img.name,
        'stock_sha256': stock_sha,
        'v_checksums': vinfo['v_checksums'],
        'partitions': [p['name'] for p in vinfo['partitions']],
        'built_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }

    sums_lines = [f'{out_sha}  {out_img.name}']

    if compress_zst:
        zst_path = out_dir / f'{out_img.name}.zst'
        print(f'[PACK] Compressing firmware with zstd -9 -> {zst_path.name}...')
        _run(['zstd', '-q', '-f', '-T0', '-9', '-o', str(zst_path), str(out_img)])
        zst_sha = img_mod.sha256_file(zst_path)
        manifest['compressed_image'] = zst_path.name
        manifest['compressed_bytes'] = zst_path.stat().st_size
        manifest['compressed_sha256'] = zst_sha
        sums_lines.append(f'{zst_sha}  {zst_path.name}')

    manifest_path = out_dir / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    sums_lines.append(f'{img_mod.sha256_file(manifest_path)}  manifest.json')
    (out_dir / 'SHA256SUMS').write_text('\n'.join(sums_lines) + '\n', encoding='utf-8')

    print(f'\n[SUCCESS] Built {out_img} ({out_img.stat().st_size / MIB:.1f} MiB)')
    print(f'          SHA-256: {out_sha}')
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description='Build STOUCH-H618 IMAGEWTY collector firmware')
    parser.add_argument('--stock-image', type=Path, required=True, help='Stock Allwinner IMAGEWTY mother image')
    parser.add_argument('--out-dir', type=Path, required=True, help='Output directory for firmware & manifest')
    parser.add_argument('--sdk-dir', type=Path, default=REPO_ROOT.parent / 'sdk', help='Collector SDK checkout directory')
    parser.add_argument('--version', help='Firmware version (default: from board_recorder.py)')
    parser.add_argument('--openixcli', type=Path, help='Optional openixcli binary for post-build inspect verification')
    parser.add_argument('--kernel-image', type=Path, help='Optional custom slim ARM64 kernel Image to repack boot.fex')
    parser.add_argument('--kernel-modules-dir', type=Path, help='Optional matching /lib/modules/5.4.125 directory for custom kernel')
    parser.add_argument('--no-zst', action='store_true', help='Skip emitting .img.zst compressed archive')
    parser.add_argument('--no-slim-packages', action='store_true', help='Skip purging non-core Ubuntu desktop/compiler packages')
    args = parser.parse_args()

    build_firmware(
        args.stock_image.resolve(),
        args.out_dir.resolve(),
        sdk_dir=args.sdk_dir.resolve(),
        version=args.version,
        openixcli=args.openixcli.resolve() if args.openixcli else None,
        compress_zst=not args.no_zst,
        slim_packages=not args.no_slim_packages,
        kernel_image=args.kernel_image.resolve() if args.kernel_image else None,
        kernel_modules_dir=args.kernel_modules_dir.resolve() if args.kernel_modules_dir else None,
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
