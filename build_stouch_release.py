#!/usr/bin/env python3
"""Package STOUCH-H618 release deliverables: firmware + offline Ubuntu & Windows GUI flashers."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parent
FLASH_SRC = REPO_ROOT / 'tools' / 'stouch_h618_flash'

FLASHER_PY = (
    'stouch_gui.py',
    'flash_stouch_h618.py',
    'stouch_usb.py',
    'stouch_image.py',
    'README.md',
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def build_ubuntu_bundle(release_dir: Path, linux_bin_src: Path) -> Path:
    dst = release_dir / 'Ubuntu'
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for fn in (*FLASHER_PY, 'start.sh'):
        shutil.copy2(FLASH_SRC / fn, dst / fn)
    os.chmod(dst / 'start.sh', 0o755)
    os.chmod(dst / 'flash_stouch_h618.py', 0o755)
    os.chmod(dst / 'stouch_gui.py', 0o755)
    shutil.copytree(linux_bin_src, dst / 'bin' / 'linux', symlinks=True)
    # Ensure bundled Linux zstd does not depend on conda's libzstd.so.1 (use system /usr/bin/zstd)
    bundled_zstd = dst / 'bin' / 'linux' / 'zstd'
    sys_zstd = Path('/usr/bin/zstd') if Path('/usr/bin/zstd').is_file() else (
        Path(shutil.which('zstd')) if shutil.which('zstd') else None
    )
    if sys_zstd and sys_zstd.is_file():
        clean_env = {'PATH': '/usr/bin:/bin'}
        zstd_ok = False
        if bundled_zstd.is_file():
            chk = subprocess.run([str(bundled_zstd), '--version'], capture_output=True, env=clean_env)
            zstd_ok = chk.returncode == 0
        if not zstd_ok:
            shutil.copy2(sys_zstd, bundled_zstd)
            os.chmod(bundled_zstd, 0o755)
    print(f'[BUILT] Ubuntu flasher  : {dst}')
    return dst


def build_windows_bundle(release_dir: Path, win_flasher_zip: Path, win_drivers_dir: Path | None = None) -> Path:
    dst = release_dir / 'Windows'
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for fn in (*FLASHER_PY, 'start.cmd'):
        src = FLASH_SRC / fn
        if fn.endswith('.cmd'):
            text = src.read_text(encoding='utf-8').replace('\r\n', '\n').replace('\n', '\r\n')
            (dst / fn).write_bytes(text.encode('utf-8'))
        else:
            shutil.copy2(src, dst / fn)

    # Reuse bundled Windows offline runtime (Python/Tk + adb.exe + openixcli.exe + zstd.exe + DLLs)
    bin_win = dst / 'bin' / 'windows'
    bin_win.mkdir(parents=True)
    with zipfile.ZipFile(win_flasher_zip, 'r') as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            marker = '/bin/windows/'
            pos = info.filename.find(marker)
            if pos < 0:
                continue
            rel = info.filename[pos + len(marker):]
            if not rel:
                continue
            target = bin_win / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, 'r') as src_f, target.open('wb') as dst_f:
                shutil.copyfileobj(src_f, dst_f)

    # Bundle Windows driver auto-installer binaries (wdi-simple.exe / signed inf+cat / zadig-2.9.exe)
    drv_doc = dst / 'drivers'
    drv_doc.mkdir(exist_ok=True)
    if win_drivers_dir and win_drivers_dir.is_dir():
        for item in sorted(win_drivers_dir.iterdir()):
            if item.is_file() and item.suffix.lower() in ('.exe', '.inf', '.cat', '.sys'):
                shutil.copy2(item, drv_doc / item.name)

    (drv_doc / 'README_WINDOWS_DRIVERS.txt').write_text(
        'STOUCH-H618 Windows 驱动自动检测与安装说明\r\n'
        '===========================================\r\n'
        '1. 烧录工具会自动检测全志 FEL 烧录口（VID_1F3A&PID_EFE8）是否已安装 WinUSB 驱动。\r\n'
        '2. 若未安装：\r\n'
        '   - 如本目录放入了 wdi-simple.exe（libwdi 命令行版），工具会自动申请管理员权限静默装完并继续烧录；\r\n'
        '   - 如本目录仅有 zadig-2.9.exe，工具会自动弹出 Zadig 窗口并持续等待，装完 WinUSB 后自动继续烧录。\r\n'
        '3. 只需在首次使用这台电脑时安装一次，之后所有新板均免驱直接烧录。\r\n',
        encoding='utf-8',
    )
    print(f'[BUILT] Windows flasher : {dst}')
    return dst


def main() -> int:
    parser = argparse.ArgumentParser(description='Package STOUCH-H618 Ubuntu & Windows offline flashers')
    parser.add_argument('--release-dir', type=Path, required=True, help='Release root dir (contains firmware/)')
    parser.add_argument('--linux-bin-dir', type=Path, required=True, help='Path to bundled linux bin/ (python, adb, openixcli, zstd)')
    parser.add_argument('--win-runtime-zip', type=Path, required=True, help='Existing Windows flasher zip providing bin/windows runtime')
    parser.add_argument('--win-drivers-dir', type=Path, help='Optional dir containing wdi-simple.exe / zadig-2.9.exe / signed inf+cat')
    args = parser.parse_args()

    rel = args.release_dir.resolve()
    rel.mkdir(parents=True, exist_ok=True)
    build_ubuntu_bundle(rel, args.linux_bin_dir.resolve())
    build_windows_bundle(rel, args.win_runtime_zip.resolve(), args.win_drivers_dir.resolve() if args.win_drivers_dir else None)

    docs_dir = rel / 'docs'
    docs_dir.mkdir(exist_ok=True)
    shutil.copy2(FLASH_SRC / 'README.md', docs_dir / '烧录操作手册.md')
    print(f'[BUILT] Docs            : {docs_dir}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
