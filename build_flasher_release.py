#!/usr/bin/env python3
"""Build clean, separated Allwinner H618 (KickPi K2B) release deliverables:

  1. H618_Collector_SDK_Image_<ver>.zip             (pure flashable single-root image + manifest, when --image-dir is provided)
  2. H618_Flasher_Windows_x64_<ver>.zip             (standalone Windows GUI flasher + Python/Tk + ADB + optional OpenixCLI/zstd)
  3. H618_Flasher_Ubuntu_x86_64_<ver>.tar.gz        (standalone Ubuntu 20.04/22.04/24.04 GUI flasher + GLIBC-2.17 Python/Tk + GLIBC-2.16 adb)
  4. RELEASE_NOTES.md                               (clear 3-package table, changelog, bottom SHA-256 table)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import tarfile
import tempfile
import zipfile

SCRIPT_DIR = Path(__file__).resolve().parent
FLASH_DIR = SCRIPT_DIR / 'tools' / 'h618_usb_flash'
SDK_VERSION_FILE = SCRIPT_DIR / 'sdk_version.json'

FLASHER_FILES = (
    'k2b_gui.py',
    'flash_h618_usb.py',
    'k2b_usb.py',
    'k2b_image.py',
    'k2b_boot.py',
    'k2b_network.py',
    'README.md',
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _format_size(path: Path) -> str:
    size = path.stat().st_size
    if size >= 1024 * 1024 * 1024:
        return f'{size / (1024 * 1024 * 1024):.2f} GiB'
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.2f} MiB'
    return f'{size / 1024:.1f} KiB'


def _board_service_version() -> str:
    source = (SCRIPT_DIR / 'board_recorder.py').read_text(encoding='utf-8')
    return re.search(r"(?m)^BOARD_SERVICE_VERSION = '([^']+)'$", source)[1]


def _pinned_sdk_version() -> str:
    if SDK_VERSION_FILE.is_file():
        data = json.loads(SDK_VERSION_FILE.read_text(encoding='utf-8'))
        ver = str(data.get('ref') or data.get('version') or data.get('sdk_version') or '').strip()
        if ver:
            return ver if ver.startswith('v') else f'v{ver}'
    return ''


def _extract_changelog_section(tag_name: str) -> str:
    cl = SCRIPT_DIR / 'CHANGELOG.md'
    if not cl.is_file():
        return ''
    target = tag_name.strip()
    alt = target.lstrip('v')
    collecting = False
    buf: list[str] = []
    for line in cl.read_text(encoding='utf-8').splitlines():
        if line.startswith('## '):
            if collecting:
                break
            if f'[{target}]' in line or f'[{alt}]' in line:
                collecting = True
            continue
        if collecting:
            buf.append(line)
    return '\n'.join(buf).strip()


def _trim_python_runtime(py_root: Path) -> None:
    for rel in (
        'Lib/test', 'Lib/idlelib', 'Lib/ensurepip', 'Lib/tkinter/test',
        'lib/python3.12/test', 'lib/python3.12/idlelib', 'lib/python3.12/ensurepip', 'lib/python3.12/tkinter/test',
        'include', 'share',
    ):
        target = py_root / rel
        if target.exists():
            shutil.rmtree(target)


def _check_linux_elfs(stage: Path, sdk_dir: Path) -> int:
    checker = sdk_dir / 'tools' / 'check_elf.py'
    tools = runpy.run_path(str(checker))
    count = 0
    for path, arch in tools['scan'](stage):
        if arch != 'x86_64':
            raise ValueError(f'Unexpected ELF architecture {arch}: {path}')
        tools['check'](path, arch)
        count += 1
    print(f'[CHECK] {count} x86_64 ELF files in H618 Ubuntu flasher passed GLIBC ABI checks')
    return count


def build_image_zip(image_dir: Path, out_dir: Path, version: str) -> Path:
    manifest = image_dir / 'h618-single-flash.json'
    if not manifest.is_file():
        raise FileNotFoundError(f'Missing h618-single-flash.json in {image_dir}')
    meta = json.loads(manifest.read_text(encoding='utf-8'))
    packed_name = meta.get('compressed_image') or 'H618-KickPi-Ubuntu22.04-Single.img.zst'
    packed = image_dir / packed_name
    if not packed.is_file():
        raise FileNotFoundError(f'Missing compressed image {packed}')
    base_name = f'H618_Collector_SDK_Image_{version}'
    zip_path = out_dir / f'{base_name}.zip'
    with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_STORED) as zf:
        zf.write(packed, arcname=f'{base_name}/{packed.name}')
        zf.write(manifest, arcname=f'{base_name}/{manifest.name}')
        for extra_name in ('image-info.json', 'k2b-ddr3.boot'):
            extra = image_dir / extra_name
            if extra.is_file():
                zf.write(extra, arcname=f'{base_name}/{extra.name}')
    print(f'[BUILT] image   : {zip_path} ({_format_size(zip_path)})')
    return zip_path


def build_windows_flasher(
    win_python: Path,
    win_bin_dir: Path | None,
    boot_bundle: Path | None,
    out_dir: Path,
    version: str,
) -> Path:
    base_name = f'H618_Flasher_Windows_x64_{version}'
    zip_path = out_dir / f'{base_name}.zip'
    with tempfile.TemporaryDirectory(prefix='h618_win_flasher_') as tmp:
        stage = Path(tmp) / base_name
        stage.mkdir(parents=True)
        for fn in (*FLASHER_FILES, 'start.cmd'):
            src = FLASH_DIR / fn
            dst = stage / fn
            if fn.endswith('.cmd'):
                text = src.read_text(encoding='utf-8').replace('\r\n', '\n').replace('\n', '\r\n')
                dst.write_bytes(text.encode('utf-8'))
            else:
                shutil.copy2(src, dst)
        if boot_bundle and boot_bundle.is_file():
            shutil.copy2(boot_bundle, stage / boot_bundle.name)
        bin_win = stage / 'bin' / 'windows'
        bin_win.mkdir(parents=True)
        if win_bin_dir and win_bin_dir.is_dir():
            for item in sorted(win_bin_dir.iterdir()):
                if item.is_file() and item.name.lower() in (
                    'adb.exe', 'adbwinapi.dll', 'adbwinusbapi.dll',
                    'openixcli.exe', 'zstd.exe', 'libusb-1.0.dll',
                ):
                    shutil.copy2(item, bin_win / item.name)
        dst_py = bin_win / 'python'
        shutil.copytree(
            win_python,
            dst_py,
            symlinks=False,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'),
        )
        _trim_python_runtime(dst_py)
        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for root, dirs, files in os.walk(stage):
                dirs.sort()
                for fn in sorted(files):
                    p = Path(root) / fn
                    arc = (Path(base_name) / p.relative_to(stage)).as_posix()
                    zf.write(p, arcname=arc)
    print(f'[BUILT] win_fl  : {zip_path} ({_format_size(zip_path)})')
    return zip_path


def build_ubuntu_flasher(
    linux_python: Path,
    linux_adb: Path | None,
    linux_bin_dir: Path | None,
    linux_lib_dir: Path | None,
    boot_bundle: Path | None,
    sdk_dir: Path,
    out_dir: Path,
    version: str,
) -> Path:
    base_name = f'H618_Flasher_Ubuntu_x86_64_{version}'
    tar_path = out_dir / f'{base_name}.tar.gz'
    with tempfile.TemporaryDirectory(prefix='h618_linux_flasher_') as tmp:
        stage = Path(tmp) / base_name
        stage.mkdir(parents=True)
        for fn in (*FLASHER_FILES, 'start.sh'):
            src = FLASH_DIR / fn
            dst = stage / fn
            shutil.copy2(src, dst)
            if fn.endswith('.sh'):
                os.chmod(dst, 0o755)
        if boot_bundle and boot_bundle.is_file():
            shutil.copy2(boot_bundle, stage / boot_bundle.name)
        bin_lin = stage / 'bin' / 'linux'
        bin_lin.mkdir(parents=True)
        if linux_adb and linux_adb.is_file():
            dst_adb = bin_lin / 'adb'
            shutil.copy2(linux_adb, dst_adb)
            os.chmod(dst_adb, 0o755)
        if linux_bin_dir and linux_bin_dir.is_dir():
            for item in sorted(linux_bin_dir.iterdir()):
                if item.is_file():
                    dst = bin_lin / item.name
                    shutil.copy2(item, dst)
                    os.chmod(dst, 0o755)
        if linux_lib_dir and linux_lib_dir.is_dir():
            bin_lib = stage / 'bin' / 'lib'
            bin_lib.mkdir(parents=True, exist_ok=True)
            for item in sorted(linux_lib_dir.iterdir()):
                if item.is_file():
                    shutil.copy2(item, bin_lib / item.name)
        dst_py = bin_lin / 'python'
        shutil.copytree(
            linux_python,
            dst_py,
            symlinks=True,
            ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'),
        )
        _trim_python_runtime(dst_py)
        _check_linux_elfs(stage, sdk_dir)
        with tarfile.open(tar_path, 'w:gz', compresslevel=6) as tf:
            tf.add(stage, arcname=base_name)
    print(f'[BUILT] lin_fl  : {tar_path} ({_format_size(tar_path)})')
    return tar_path


def render_release_notes(
    *,
    version: str,
    image_zip: Path | None,
    win_flasher: Path | None,
    ubuntu_flasher: Path | None,
) -> str:
    sdk_ver = _pinned_sdk_version()
    sdk_link = f'[Collector SDK {sdk_ver}](https://github.com/Stouching-Robotics/Stouch-E-collector-sdk/tree/v0.3.14)'
    changelog_body = _extract_changelog_section(version)
    notes_block = f'### 更新内容\n\n{changelog_body}\n\n' if changelog_body else ''

    pkg_rows = []
    sha_rows = []
    if image_zip and image_zip.is_file():
        sz = _format_size(image_zip)
        pkg_rows.append(
            f'| `{image_zip.name}` | **H618 (K2B) 整盘镜像** | {sz} | Allwinner H618 (KickPi K2B) | 含单分区压缩系统镜像与校验清单；配合下方烧录软件一键刷入 |'
        )
        sha_rows.append(f'| `{image_zip.name}` | {sz} | `{_sha256(image_zip)}` |')
    else:
        pkg_rows.append(
            f'| `H618_Collector_SDK_Image_{version}.zip` | **H618 (K2B) 整盘镜像** | *待补底包构建* | Allwinner H618 (KickPi K2B) | 提供 KickPi K2B 原厂底包后通过 `build_single_image.py` 生成 |'
        )
    if win_flasher and win_flasher.is_file():
        sz = _format_size(win_flasher)
        pkg_rows.append(
            f'| `{win_flasher.name}` | **镜像烧录软件（Windows 离线版）** | {sz} | Windows 10 / 11（64 位） | 内置便携 Python 3.12 / Tk、ADB、OpenixCLI、`zstd` 及 `k2b-ddr3.boot`，**免装环境，解压双击 `start.cmd` 即用（支持 Android/FEL 首刷与 Ubuntu 在线重刷）** |'
        )
        sha_rows.append(f'| `{win_flasher.name}` | {sz} | `{_sha256(win_flasher)}` |')
    if ubuntu_flasher and ubuntu_flasher.is_file():
        sz = _format_size(ubuntu_flasher)
        pkg_rows.append(
            f'| `{ubuntu_flasher.name}` | **镜像烧录软件（Ubuntu 离线版）** | {sz} | Ubuntu 20.04 / 22.04 / 24.04（x86_64） | 内置 GLIBC 2.17 便携 Python 3.12 / Tk、GLIBC 2.16 `adb`、静态 musl `openixcli`、GLIBC 2.17 `zstd` 及 `k2b-ddr3.boot`，**跨版本兼容、免装环境，解压运行 `./start.sh` 即用（支持 Android/FEL 首刷与 Ubuntu 在线重刷）** |'
        )
        sha_rows.append(f'| `{ubuntu_flasher.name}` | {sz} | `{_sha256(ubuntu_flasher)}` |')

    return (
        f'## H618 (KickPi K2B) 板端采集系统 {version}\n\n'
        '面向 **Allwinner H618（KickPi K2B）**，本版本按「**整盘镜像 + 双端离线烧录软件**」拆分为 3 个独立文件，按需下载即可。\n\n'
        '### 发行包说明（按需下载）\n\n'
        '| 文件名 | 类型 | 大小 | 适用平台 | 说明 |\n'
        '| :--- | :--- | :--- | :--- | :--- |\n'
        + '\n'.join(pkg_rows)
        + '\n\n'
        f'{notes_block}'
        '### 快速烧录步骤\n\n'
        '1. 下载 **H618 (K2B) 整盘镜像** 以及对应电脑系统的 **镜像烧录软件**（Windows 或 Ubuntu 离线版）。\n'
        '2. 解压烧录软件：Windows 双击 `start.cmd`，Ubuntu 运行 `./start.sh`。\n'
        '3. 在界面中选择解压后的镜像目录（含 `h618-single-flash.json`），连接 K2B 开发板后确认设备并开始烧录。\n\n'
        '### 配套组件\n\n'
        f'- **核心 SDK**：{sdk_link}\n'
        f'- **PC 桌面端**：[`Stouch-Collector-PC-UI Releases`](https://github.com/Stouching-Robotics/Stouch-E-collector-pc-ui/releases)\n'
        f'- **Android 控制端**：[`Stouch-Collector-Android-App Releases`](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app/releases)\n\n'
        '### 文件完整性校验（SHA-256）\n\n'
        '为保持发行下载目录整洁，不再单独附带 `.sha256` 文件；如需校验请对照下表：\n\n'
        '| 文件名 | 大小 | SHA-256 |\n'
        '| :--- | :--- | :--- |\n'
        + '\n'.join(sha_rows)
        + '\n'
    )


def main() -> int:
    parser = argparse.ArgumentParser(description='Build clean 3-file H618 (K2B) release (image + Windows/Ubuntu flashers)')
    parser.add_argument('--version', default=_board_service_version())
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--image-dir', type=Path, default=None, help='Directory containing h618-single-flash.json and .img.zst')
    parser.add_argument('--windows-python', type=Path, required=True)
    parser.add_argument('--windows-bin-dir', type=Path, default=None, help='Optional directory containing adb.exe / openixcli.exe / zstd.exe')
    parser.add_argument('--linux-python', type=Path, required=True)
    parser.add_argument('--linux-adb', type=Path, default=None)
    parser.add_argument('--linux-bin-dir', type=Path, default=None, help='Optional directory containing GLIBC-compatible Linux binaries (e.g. zstd)')
    parser.add_argument('--linux-lib-dir', type=Path, default=None, help='Optional directory containing shared libraries for bin/lib ($ORIGIN/../lib)')
    parser.add_argument('--boot-bundle', type=Path, default=None, help='Optional k2b-ddr3.boot bundle copied into flashers')
    parser.add_argument('--sdk-dir', type=Path, default=SCRIPT_DIR / 'sdk')
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    image_zip = build_image_zip(args.image_dir, args.out_dir, args.version) if args.image_dir else None
    win_flasher = build_windows_flasher(
        args.windows_python, args.windows_bin_dir, args.boot_bundle, args.out_dir, args.version
    )
    ubuntu_flasher = build_ubuntu_flasher(
        args.linux_python, args.linux_adb, args.linux_bin_dir, args.linux_lib_dir, args.boot_bundle,
        args.sdk_dir, args.out_dir, args.version,
    )

    notes = render_release_notes(
        version=args.version,
        image_zip=image_zip,
        win_flasher=win_flasher,
        ubuntu_flasher=ubuntu_flasher,
    )
    notes_path = args.out_dir / 'RELEASE_NOTES.md'
    notes_path.write_text(notes, encoding='utf-8')
    print(f'[NOTES] release : {notes_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
