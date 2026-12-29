#!/usr/bin/env python3
"""Reproducible builder for Allwinner H618 (KickPi K2B) Unified Collector SDK offline auto-installer.

Produces:
  1. <out_dir>/<release_name>.run          (single-file self-extracting offline auto-installer, recommended)
  2. <out_dir>/<release_name>_deploy.sh    (PC one-click ADB / SSH installer)
  3. <out_dir>/<release_name>.tar.gz       (offline archive for manual inspection/install)
  4. <out_dir>/RELEASE_NOTES.md            (package guide, changelog, and SHA-256 checksums)
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

SCRIPT_DIR = Path(__file__).resolve().parent
SDK_VERSION_FILE = SCRIPT_DIR / 'sdk_version.json'
ASSETS_DIR = SCRIPT_DIR / 'assets'


def _board_service_version() -> str:
    source = (SCRIPT_DIR / 'board_recorder.py').read_text(encoding='utf-8')
    return re.search(r"(?m)^BOARD_SERVICE_VERSION = '([^']+)'$", source)[1]


def _default_local_sdk() -> Path | None:
    sub = SCRIPT_DIR / 'sdk'
    if (sub / 'collector').is_dir():
        return sub
    if (SCRIPT_DIR / '.gitmodules').is_file() and (SCRIPT_DIR / '.git').exists():
        try:
            subprocess.run(
                ['git', '-C', str(SCRIPT_DIR), 'submodule', 'update', '--init', '--recursive', 'sdk'],
                check=True,
            )
            if (sub / 'collector').is_dir():
                return sub
        except Exception:
            pass
    for candidate in (SCRIPT_DIR.parent / 'collector-sdk', SCRIPT_DIR.parent / 'sdk'):
        if (candidate / 'collector').is_dir():
            return candidate
    return None


def _git_head(repo_dir: Path, rev: str = 'HEAD') -> str:
    try:
        return subprocess.check_output(
            ['git', '-C', str(repo_dir), 'rev-parse', '--verify', rev],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except Exception:
        return ''


def _sdk_metadata(sdk_dir: Path, source: str) -> dict[str, str]:
    module = (sdk_dir / 'collector' / '__init__.py').read_text(encoding='utf-8')
    version = re.search(r"""(?m)^__version__\s*=\s*['"]([^'"]+)['"]""", module)
    if version is None:
        raise ValueError(f'Cannot read SDK version from {sdk_dir / "collector" / "__init__.py"}')
    return {
        'sdk_source': source,
        'sdk_ref': 'v' + version[1],
        'sdk_commit': _git_head(sdk_dir) if (sdk_dir / '.git').exists() else '',
    }


def _resolve_sdk(sdk_dir: Path | None, fetch_sdk: bool, tmp_root: Path) -> tuple[Path, dict[str, str]]:
    if sdk_dir is not None and not fetch_sdk:
        resolved = sdk_dir.resolve()
        if not (resolved / 'collector').is_dir():
            raise FileNotFoundError(f'Invalid --sdk-dir (missing collector/): {resolved}')
        return resolved, _sdk_metadata(resolved, 'local')
    lock = json.loads(SDK_VERSION_FILE.read_text(encoding='utf-8')) if SDK_VERSION_FILE.is_file() else {}
    repo = lock.get('repo')
    ref = lock.get('ref')
    expected = _git_head(SCRIPT_DIR, 'HEAD:sdk') if (SCRIPT_DIR / '.git').exists() else lock.get('commit')
    resolved = None if fetch_sdk else _default_local_sdk()
    source = 'local'
    if resolved is None:
        if not repo or not ref:
            raise RuntimeError('No local SDK found and sdk_version.json is missing repo/ref')
        resolved = tmp_root / 'collector-sdk'
        # A maintenance commit can share a release version with the tag.
        # Resolve the actual gitlink before validating the reported version.
        if expected:
            subprocess.run(['git', 'init', '-q', str(resolved)], check=True)
            git = ['git', '-C', str(resolved)]
            subprocess.run([*git, 'fetch', '--depth=1', '--no-tags', repo, expected], check=True)
            subprocess.run([*git, 'checkout', '-q', '--detach', expected], check=True)
        else:
            subprocess.run(['git', 'clone', '--depth', '1', '--branch', ref, repo, str(resolved)],
                           check=True)
        source = repo
    metadata = _sdk_metadata(resolved, source)
    if (expected and metadata['sdk_commit'] != expected) or (ref and metadata['sdk_ref'] != ref):
        raise RuntimeError(
            f"SDK mismatch at {resolved}: found {metadata['sdk_ref']} ({metadata['sdk_commit']}), "
            f"expected {ref or 'locked SDK'} ({expected or 'version lock'}). "
            "Use the board repository's locked SDK checkout."
        )
    return resolved, metadata

EXCLUDE_DIRS = {
    '__pycache__', '.pytest_cache', '.git', '.mypy_cache',
    'tests', 'dist', 'build', 'x86_64', 'win64', 'windows',
}
EXCLUDE_SUFFIXES = {'.pyc', '.pyo', '.pyd', '.dll', '.exe', '.bat'}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _copy_sdk_arm64(src_root: Path, dst_root: Path) -> None:
    """Copy clean headless ARM64 Collector SDK payload without PC/Windows/test bloat."""
    dst_root.mkdir(parents=True, exist_ok=True)

    # Copy pyproject.toml
    pyproject = src_root / 'pyproject.toml'
    if pyproject.is_file():
        shutil.copy2(pyproject, dst_root / 'pyproject.toml')

    def _should_skip(rel_parts: tuple[str, ...], name: str, is_dir: bool) -> bool:
        if name in {'__pycache__', '.pytest_cache', '.git', '.mypy_cache'}:
            return True
        if is_dir:
            # Skip desktop/Windows vendor dirs and RV1126B-only Rockchip MPP BSP on H618.
            if rel_parts and rel_parts[0] == 'vendor' and name in ('x86_64', 'win64', 'win32', 'amd64', 'rockchip'):
                return True
            if rel_parts[:2] == ('collector', 'apps') and name == 'desktop':
                return True
            return False
        if Path(name).suffix.lower() in EXCLUDE_SUFFIXES:
            return True
        # Skip desktop x86_64 vendor libuvc.so at top level of vendor/libuvc/
        if rel_parts == ('vendor', 'libuvc', 'libuvc.so') or rel_parts == ('vendor', 'libuvc', 'source.tar.gz'):
            return True
        return False

    for top in ('collector', 'vendor'):
        base = src_root / top
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            rel_root = Path(root).relative_to(src_root)
            dirs[:] = sorted(d for d in dirs if not _should_skip(rel_root.parts, d, True))
            out_dir = dst_root / rel_root
            out_dir.mkdir(parents=True, exist_ok=True)
            for fn in sorted(files):
                rel_file = rel_root / fn
                if _should_skip(rel_file.parts, fn, False):
                    continue
                shutil.copy2(Path(root) / fn, out_dir / fn)


def _write_readme(dst: Path, release_name: str, version: str) -> None:
    text = f"""# {release_name}

面向 **Allwinner H618（KickPi K2B, Ubuntu 22.04 ARM64 / Linux 5.4.125 / Python 3.10）** 的统一 Collector SDK 一体化离线自动安装包。

> 注：本包为**离线自动安装程序**（包含完整 ARM64 `collector-sdk`、H618 适配层与全套 18 个 CedarC 用户态 `.so` + `collector-cedar-transcode`、内核模块 `cedar_heap.ko` 及源码/udev/开机自动加载规则、Nori SDK、兼容 `GLIBC 2.17` 的原生手套串口程序、与 `main v0.3.1` 同步的板端服务及 BLE v3 协议栈），不会覆盖 `/mnt/sdcard/rv_collect/*` 录制数据，也不会抹掉已有蓝牙设备名。

## 包含特性

- 统一 Collector SDK 无头板端运行环境（`/opt/collector_sdk` + `/usr/bin/collector`）
- 全设备组合支持：单 `ego`、`ego + 手套`、`ego + 同步指套`、`ego + 腕部`、`ego + 手套 + 双腕部 RGB`、单/双 `UMI 夹爪 + ego` 及 BLE v3 自由设备选择
- 全志 H618 CedarVE 硬件转码：单 Ego 零重编码（`ffmpeg copy`），腕部 MJPEG 自动走 CedarVE 零拷贝硬解硬编（`libawmjpeg` → `libvencoder_h264`）
- 自动安装并加载 `cedar_heap.ko` + 权限规则，安装完成后自动执行 `collector board --probe` 与服务自检

## 方式一：单文件自解压自动安装（推荐）

将 `{release_name}.run` 拷到开发板任意目录，执行：

```sh
chmod +x {release_name}.run
sudo ./{release_name}.run
```

常用参数：
- 仅校验包完整性：`./{release_name}.run --verify`
- 仅检查板子兼容性：`sudo ./{release_name}.run --check`
- 仅安装不立即启动服务：`sudo ./{release_name}.run --no-start`

## 方式二：在电脑上一键通过 SSH 推送并自动安装

```sh
chmod +x {release_name}_deploy.sh
./{release_name}_deploy.sh --ssh kickpi@<板子IP>
```

## 常用验证命令（板端）

```sh
collector board --probe --json
systemctl status rv_board_recorder.service rv1126-bt-gatt.service --no-pager
journalctl -u rv_board_recorder.service -n 50 --no-pager
```

## 附带内部测试工具（`tools/`）

- **板端录制期温度记录脚本**：`tools/record_temp_monitor.sh`（纯 Shell 脚本，零 Python 依赖，手动推到板端运行，默认每 2s 跟随录制自动采样温度并生成 CSV 与摘要，录制期间零 SD 卡 I/O，不抢占录制资源）
  ```sh
  adb push tools/record_temp_monitor.sh /usr/local/bin/record_temp_monitor.sh
  adb shell "chmod +x /usr/local/bin/record_temp_monitor.sh && nohup /usr/local/bin/record_temp_monitor.sh >/var/log/record_temp_monitor.log 2>&1 &"
  ```
- **SD/TF 卡写速与假死检测窗口工具（Windows / Linux）**：`tools/sd_card_tester/`（插读卡器选盘符一键测试写速曲线、卡顿/假死次数与 PASS/FAIL 结论）

构建版本：`{version}`
"""
    dst.write_text(text, encoding='utf-8')


def _make_self_extracting_run(tar_gz_path: Path, run_path: Path) -> None:
    header = """#!/bin/sh
set -eu
TMPDIR="$(mktemp -d /tmp/rv1126b_collector_install.XXXXXX)"
cleanup() { rm -rf "$TMPDIR"; }
trap cleanup EXIT INT TERM
ARCHIVE_LINE="$(awk '/^__ARCHIVE_BELOW__$/ {print NR + 1; exit 0}' "$0")"
tail -n +"$ARCHIVE_LINE" "$0" | tar -xmzf - -C "$TMPDIR"
code=0
python3 "$TMPDIR/install.py" "$@" || code=$?
exit "$code"
__ARCHIVE_BELOW__
""".encode('utf-8')
    with run_path.open('wb') as out:
        out.write(header)
        with tar_gz_path.open('rb') as src:
            shutil.copyfileobj(src, out, length=1024 * 1024)
    os.chmod(run_path, 0o755)


def _make_deploy_script(deploy_path: Path, run_filename: str) -> None:
    script = f"""#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_FILE="${{SCRIPT_DIR}}/{run_filename}"

usage() {{
    echo "Usage:"
    echo "  $0 --adb [adb_serial]          # Push & auto-install via USB ADB"
    echo "  $0 --ssh root@192.168.50.2     # Push & auto-install via SSH"
    exit 1
}}

[ -f "$RUN_FILE" ] || {{ echo "[ERROR] Missing $RUN_FILE"; exit 1; }}
[ $# -ge 1 ] || usage

MODE="$1"
shift || true
REMOTE_TMP="/tmp/{run_filename}"

if [ "$MODE" = "--adb" ]; then
    ADB_ARGS=()
    if [ $# -ge 1 ] && [ "${{1#-}}" = "$1" ]; then
        ADB_ARGS=(-s "$1")
        shift
    fi
    echo "[DEPLOY] Pushing {run_filename} via ADB..."
    adb "${{ADB_ARGS[@]}}" push "$RUN_FILE" "$REMOTE_TMP"
    echo "[DEPLOY] Running offline auto-installer on board..."
    adb "${{ADB_ARGS[@]}}" shell "chmod +x '$REMOTE_TMP' && '$REMOTE_TMP' $*; rc=\\$?; rm -f '$REMOTE_TMP'; exit \\$rc"
elif [ "$MODE" = "--ssh" ]; then
    [ $# -ge 1 ] || usage
    TARGET="$1"
    shift
    echo "[DEPLOY] Pushing {run_filename} to $TARGET via SCP..."
    scp "$RUN_FILE" "$TARGET:$REMOTE_TMP"
    echo "[DEPLOY] Running offline auto-installer on $TARGET..."
    SSH_TTY=()
    [ -t 0 ] && SSH_TTY=(-t)
    ssh "${{SSH_TTY[@]}}" "$TARGET" "chmod +x '$REMOTE_TMP' && if [ \\$(id -u) -eq 0 ]; then '$REMOTE_TMP' $*; else sudo '$REMOTE_TMP' $*; fi; rc=\\$?; rm -f '$REMOTE_TMP'; exit \\$rc"
else
    usage
fi
"""
    deploy_path.write_text(script, encoding='utf-8')
    os.chmod(deploy_path, 0o755)


def build(
    out_dir: Path,
    release_name: str,
    *,
    sdk_dir: Path | None = None,
    fetch_sdk: bool = False,
    write_sha256_files: bool = False,
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    version = _board_service_version()

    with tempfile.TemporaryDirectory(prefix='rv1126b_pkg_') as tmp:
        tmp_path = Path(tmp)
        resolved_sdk, sdk_meta = _resolve_sdk(sdk_dir, fetch_sdk, tmp_path)
        stage = tmp_path / release_name
        payload = stage / 'payload'
        (payload / 'bin').mkdir(parents=True, exist_ok=True)

        # 1. Headless ARM64 Collector SDK
        _copy_sdk_arm64(resolved_sdk, payload / 'collector_sdk')

        # 2. Board caller service (board_recorder.py + bluetooth + drivers)
        svc_dst = payload / 'board_service'
        svc_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPT_DIR / 'board_recorder.py', svc_dst / 'board_recorder.py')
        os.chmod(svc_dst / 'board_recorder.py', 0o755)
        if (SCRIPT_DIR / 'board_hardware.py').is_file():
            shutil.copy2(SCRIPT_DIR / 'board_hardware.py', svc_dst / 'board_hardware.py')
            os.chmod(svc_dst / 'board_hardware.py', 0o644)
        shutil.copytree(ASSETS_DIR / 'bluetooth', svc_dst / 'bluetooth')
        shutil.copytree(ASSETS_DIR / 'drivers', svc_dst / 'drivers',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        if (ASSETS_DIR / 'overlays').is_dir():
            shutil.copytree(ASSETS_DIR / 'overlays', svc_dst / 'overlays')
        load_cedar = svc_dst / 'drivers' / 'load_cedar_heap.sh'
        if load_cedar.is_file():
            os.chmod(load_cedar, 0o755)
        hotplug_sh = svc_dst / 'drivers' / 'rv-sdcard-hotplug.sh'
        if hotplug_sh.is_file():
            os.chmod(hotplug_sh, 0o755)
        adb_sh = svc_dst / 'drivers' / 'h618-usb-adb.sh'
        if adb_sh.is_file():
            os.chmod(adb_sh, 0o755)
        tools_src = SCRIPT_DIR / 'tools'
        if tools_src.is_dir():
            # Board-side internal test scripts (installed into /opt/collector_board_service/tools, not auto-enabled)
            board_tools_dst = svc_dst / 'tools'
            board_tools_dst.mkdir(parents=True, exist_ok=True)
            for item in sorted(tools_src.iterdir()):
                if item.is_file() and item.suffix in ('.py', '.sh', '.service'):
                    shutil.copy2(item, board_tools_dst / item.name)
                    if item.suffix in ('.py', '.sh'):
                        os.chmod(board_tools_dst / item.name, 0o755)
            # Full tools/ directory in release bundle root (board temp script + PC SD card GUI tester)
            shutil.copytree(
                tools_src,
                stage / 'tools',
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.pytest_cache', 'build', 'dist'),
            )

        # 3. Systemd units + CLI wrapper + offline wheelhouse
        shutil.copytree(ASSETS_DIR / 'systemd', payload / 'systemd')
        wheelhouse = ASSETS_DIR / 'wheelhouse'
        manifest = wheelhouse / 'WHEELHOUSE_MANIFEST.txt'
        for entry in manifest.read_text(encoding='utf-8').splitlines():
            checksum, filename = entry.split(maxsplit=1)
            wheel = wheelhouse / filename
            if not wheel.is_file() or _sha256(wheel) != checksum:
                raise ValueError(f'Missing or invalid H618 offline dependency: {wheel}')
        shutil.copytree(wheelhouse, payload / 'wheelhouse')
        cli_wrapper = payload / 'bin' / 'collector'
        cli_wrapper.write_text(
            '#!/bin/sh\n'
            'export PYTHONPATH=/opt/collector_sdk${PYTHONPATH:+:$PYTHONPATH}\n'
            'exec /usr/bin/python3 -m collector.apps.cli "$@"\n',
            encoding='utf-8',
        )
        os.chmod(cli_wrapper, 0o755)

        # 4. Installer + shell wrapper + README + RELEASE.json
        shutil.copy2(SCRIPT_DIR / 'install.py', stage / 'install.py')
        os.chmod(stage / 'install.py', 0o755)
        install_sh = stage / 'install.sh'
        install_sh.write_text('#!/bin/sh\nset -eu\nexec python3 "$(dirname "$0")/install.py" "$@"\n', encoding='utf-8')
        os.chmod(install_sh, 0o755)
        _write_readme(stage / 'README.md', release_name, version)

        meta = {
            'name': 'Allwinner H618 Unified Collector SDK Auto-Installer',
            'release': release_name,
            'version': version,
            'target_arch': 'aarch64',
            'target_board': 'Allwinner H618 (KickPi K2B)',
            'target_os': 'Ubuntu 22.04 ARM64 Linux 5.4.125 Python 3.10',
            'built_at': datetime.now().isoformat(timespec='seconds'),
            'board_service_commit': _git_head(SCRIPT_DIR),
            **sdk_meta,
        }
        (stage / 'RELEASE.json').write_text(json.dumps(meta, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

        # 5. Generate deterministic MANIFEST.sha256 for every file inside the bundle
        manifest_lines = []
        for root, dirs, files in os.walk(stage):
            dirs.sort()
            for fn in sorted(files):
                p = Path(root) / fn
                rel = p.relative_to(stage).as_posix()
                if rel == 'MANIFEST.sha256':
                    continue
                manifest_lines.append(f'{_sha256(p)}  {rel}')
        (stage / 'MANIFEST.sha256').write_text('\n'.join(manifest_lines) + '\n', encoding='utf-8')

        # 6. Create .tar.gz archive
        tar_path = out_dir / f'{release_name}.tar.gz'
        with tarfile.open(tar_path, 'w:gz', compresslevel=6) as tf:
            for item in sorted(stage.iterdir()):
                tf.add(item, arcname=item.name)

        # 7. Create single-file self-extracting .run installer
        run_path = out_dir / f'{release_name}.run'
        _make_self_extracting_run(tar_path, run_path)

        # 8. Optional SHA-256 sidecars (off by default to keep download folder clean) & PC one-click deploy script
        tar_sha = out_dir / f'{release_name}.tar.gz.sha256'
        run_sha = out_dir / f'{release_name}.run.sha256'
        if write_sha256_files:
            tar_sha.write_text(f'{_sha256(tar_path)}  {tar_path.name}\n', encoding='utf-8')
            run_sha.write_text(f'{_sha256(run_path)}  {run_path.name}\n', encoding='utf-8')
        else:
            tar_sha.unlink(missing_ok=True)
            run_sha.unlink(missing_ok=True)

        deploy_path = out_dir / f'{release_name}_deploy.sh'
        _make_deploy_script(deploy_path, run_path.name)
        readme_out = out_dir / 'README.md'
        shutil.copy2(stage / 'README.md', readme_out)
        tools_out = out_dir / 'tools'
        if (stage / 'tools').is_dir():
            if tools_out.exists():
                shutil.rmtree(tools_out)
            shutil.copytree(stage / 'tools', tools_out)

        result: dict[str, Path] = {
            'run': run_path,
            'tar_gz': tar_path,
            'deploy': deploy_path,
            'readme': readme_out,
        }
        if write_sha256_files:
            result['run_sha'] = run_sha
            result['tar_sha'] = tar_sha
        if tools_out.is_dir():
            result['tools'] = tools_out
        return result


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


def _format_size(path: Path) -> str:
    size = path.stat().st_size
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.2f} MiB'
    return f'{size / 1024:.1f} KiB'


def _pinned_sdk_version() -> str:
    if SDK_VERSION_FILE.is_file():
        data = json.loads(SDK_VERSION_FILE.read_text(encoding='utf-8'))
        ver = str(data.get('ref') or data.get('version') or data.get('sdk_version') or '').strip()
        if ver:
            return ver if ver.startswith('v') else f'v{ver}'
    return ''


def render_release_notes(
    *,
    release_name: str,
    version: str,
    outputs: dict[str, Path],
) -> str:
    sdk_ver = _pinned_sdk_version()
    sdk_link = f'[Collector SDK {sdk_ver}](https://github.com/Stouching-Robotics/Stouch-E-collector-sdk/tree/v0.3.14)'
    changelog_body = _extract_changelog_section(version)
    notes_block = f'### 更新内容\n\n{changelog_body}\n\n' if changelog_body else ''

    run_path = outputs['run']
    deploy_path = outputs['deploy']
    tar_path = outputs['tar_gz']

    pkg_rows = [
        f'| `{run_path.name}` | **H618 (K2B) 板端单文件离线安装包（推荐）** | {_format_size(run_path)} | 内置 ARM64 SDK、CedarVE 硬编与全志驱动、板端守护与蓝牙服务及离线依赖；拷入板端直接执行即可完成安装或升级 |',
        f'| `{deploy_path.name}` | **开发机一键推送脚本** | {_format_size(deploy_path)} | 与 `.run` 放同一目录，在 PC 端通过 `--ssh` 或 `--adb` 自动推送并安装到 KickPi K2B 板端 |',
        f'| `{tar_path.name}` | **标准压缩归档包（手动拆包用）** | {_format_size(tar_path)} | 内容与 `.run` 完全一致，仅在需要人工解压查看或手动执行 `install.py` 时使用 |',
    ]
    sha_rows = [
        f'| `{p.name}` | {_format_size(p)} | `{_sha256(p)}` |'
        for p in (run_path, deploy_path, tar_path)
    ]

    return (
        f'## {release_name}\n\n'
        '面向 **Allwinner H618（KickPi K2B）** 的多传感器采集系统离线自动安装包（`H618` 分支，内置 CedarVE 硬编与全志驱动）。\n\n'
        '### 发行包说明（按需下载）\n\n'
        '| 文件名 | 类型 | 大小 | 说明 |\n'
        '| :--- | :--- | :--- | :--- |\n'
        + '\n'.join(pkg_rows)
        + '\n\n'
        f'{notes_block}'
        '### 配套组件\n\n'
        f'- **核心 SDK**：{sdk_link}\n'
        f'- **PC 桌面端**：[`Stouch-Collector-PC-UI Releases`](https://github.com/Stouching-Robotics/Stouch-E-collector-pc-ui/releases)\n'
        f'- **Android 控制端**：[`Stouch-Collector-Android-App Releases`](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app/releases)\n'
        f'- **RV1126B 板端镜像**：[`Stouch-Collector-Service Releases`](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases)\n\n'
        '### 安装方式\n\n'
        f'- **板端直接安装**：`chmod +x {run_path.name} && sudo ./{run_path.name} && sudo sync`\n'
        f'- **开发机一键推送**：`chmod +x {deploy_path.name} && ./{deploy_path.name} --ssh root@<板端IP>`（或 `--adb`）\n'
        f'- **仅校验包内完整性**：`./{run_path.name} --verify`\n'
        '- **重要提示**：KickPi K2B 根分区默认挂载参数为 `commit=600`，安装完成后请务必执行 `sudo sync` 再重启或断电。\n\n'
        '### 文件完整性校验（SHA-256）\n\n'
        '为保持发行下载目录整洁，本版本不再单独附带 `.sha256` 文件；如需核对下载完整性，请对照下表或执行 `--verify`：\n\n'
        '| 文件名 | 大小 | SHA-256 |\n'
        '| :--- | :--- | :--- |\n'
        + '\n'.join(sha_rows)
        + '\n'
    )


def main() -> int:
    parser = argparse.ArgumentParser(description='Build Allwinner H618 (KickPi K2B) offline auto-installer release package')
    parser.add_argument(
        '--out-dir',
        type=Path,
        default=SCRIPT_DIR / 'dist',
        help='Output directory for release artifacts',
    )
    parser.add_argument(
        '--version',
        default=_board_service_version(),
        help='Release version/tag (e.g. STOUCH-H618-V0.1.1)',
    )
    parser.add_argument(
        '--name',
        default=None,
        help='Base release name (default: H618_Collector_SDK_AutoInstall_<version>)',
    )
    parser.add_argument(
        '--sdk-dir',
        type=Path,
        default=None,
        help='Local collector-sdk checkout path (for local dev/co-testing)',
    )
    parser.add_argument(
        '--fetch-sdk',
        action='store_true',
        help='Fetch the pinned SDK commit (version tag fallback for source archives)',
    )
    parser.add_argument(
        '--write-sha256-files',
        action='store_true',
        help='Also write separate .sha256 sidecar files next to archives (off by default)',
    )
    args = parser.parse_args()
    release_name = args.name or f'H618_Collector_SDK_AutoInstall_{args.version}'
    outputs = build(
        args.out_dir,
        release_name,
        sdk_dir=args.sdk_dir,
        fetch_sdk=args.fetch_sdk,
        write_sha256_files=args.write_sha256_files,
    )
    for key, path in outputs.items():
        size_mb = path.stat().st_size / (1024 * 1024)
        print(f'[BUILT] {key:8s}: {path} ({size_mb:.2f} MiB)')

    desc = render_release_notes(
        release_name=release_name,
        version=args.version,
        outputs=outputs,
    )
    notes_path = args.out_dir / 'RELEASE_NOTES.md'
    notes_path.write_text(desc, encoding='utf-8')
    print(f'[NOTES] release : {notes_path}')

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
