"""Preflight for raw and compressed disk images. Does not talk to a board."""
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import k2b_boot as boot
from k2b_boot import require, sha256
from k2b_network import PROFILE

HERE = Path(__file__).resolve().parent
WINDOWS = os.name == 'nt'
MANIFEST = 'h618-single-flash.json'
CHUNK = 1024 * 1024
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def program(name, custom=None):
    if custom:
        exe = shutil.which(str(custom))
    else:
        filename = name + ('.exe' if WINDOWS else '')
        candidates = [HERE / 'bin' / ('windows' if WINDOWS else 'linux') / filename,
                      HERE / filename]
        exe = next((str(p) for p in candidates if p.is_file()), None) or shutil.which(filename)
    require(exe and os.access(exe, os.X_OK), f'找不到可执行的 {name}，请检查工具包和 PATH')
    return str(Path(exe).resolve())


def default_manifest():
    for folder in (HERE, HERE.parent / 'release', Path.cwd()):
        if (folder / MANIFEST).is_file():
            return folder / MANIFEST
    return HERE / MANIFEST


def metadata(selected):
    path = Path(selected).expanduser().resolve()
    if path.is_dir():
        path /= MANIFEST
    manifest = path if path.suffix == '.json' else path.parent / MANIFEST
    require(manifest.is_file(), f'缺少镜像校验清单 {manifest}')
    m = json.loads(manifest.read_text(encoding='utf-8-sig'))
    require(isinstance(m, dict) and m.get('format') == 'h618-single-raw/1', '不支持的镜像清单')
    for kind, prefix, suffix in (('raw', '', '.img'), ('compressed', 'compressed_', '.img.zst')):
        name = m[kind + '_image']
        require(isinstance(name, str) and name.endswith(suffix) and not re.search(r'[/\\:\0]', name),
                '清单中的镜像名无效')
        size = m[prefix + 'bytes']
        require(type(size) is int and size > 0 and re.fullmatch('[a-f0-9]{64}', m[prefix + 'sha256']),
                '清单长度或摘要不合法')
    require(path in (manifest, manifest.parent / m['raw_image'], manifest.parent / m['compressed_image']),
            '所选文件与旁边的清单不匹配')
    require(path.exists(), f'文件不存在 {path}')
    require(boot.PREFIX < m['bytes'] <= 16 * 1024**3, '不支持的 K2B 镜像长度')
    if 'network_profile' in m:
        require(m['network_profile'] == PROFILE, '镜像指定了不支持的网络配置')
    info = manifest.parent / 'image-info.json'
    if info.exists():
        details = json.loads(info.read_text(encoding='utf-8'))
        require(details['sha256'] == m['sha256'] and details['image'] == m['raw_image'],
                'image-info.json 和镜像清单不匹配')
        if 'network_profile' in details:
            require(details['network_profile'] == m.get('network_profile'), '镜像网络配置与清单不符')
        for key in ('version', 'sdk_ref', 'local_fixes_sha256'):
            if key in details:
                m[key] = details[key]
    return manifest, m


def verify_file(path, size, digest, notify=None, label=None):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size == size,
            f'镜像缺失、长度不符或是符号链接 {path.name}')
    h = hashlib.sha256()
    done = 0
    last = -1
    show = notify is not None and label and size >= 16 * CHUNK
    with path.open('rb') as f:
        for data in iter(lambda: f.read(CHUNK), b''):
            h.update(data)
            done += len(data)
            if show:
                pct = min(100, done * 100 // size)
                if pct > last:
                    notify(f'{label} {pct}%')
                    last = pct
    require(h.hexdigest() == digest, f'SHA-256 校验不通过 {path.name}')


def verify_zstd(path, m, dest=None, notify=None):
    """Verify expanded bytes before arming rescue; materialize only for FEL."""
    import contextlib
    verify_file(path, m['compressed_bytes'], m['compressed_sha256'],
                notify=notify, label='正在校验压缩包')
    h = hashlib.sha256()
    count = 0
    last = -1
    label = '正在解压并校验镜像' if dest else '正在解压校验镜像'
    total = m['bytes']
    header = bytearray()
    with contextlib.ExitStack() as stack:
        dst = stack.enter_context(dest.open('xb')) if dest else None
        proc = stack.enter_context(subprocess.Popen(
            [program('zstd'), '-qdc', str(path)], stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW))
        try:
            for data in iter(lambda: proc.stdout.read(CHUNK), b''):
                count += len(data)
                require(count <= total, '解压后数据超出声明长度')
                if len(header) < boot.PREFIX + 2048:
                    header.extend(data)
                h.update(data)
                if dst:
                    dst.write(data)
                if notify:
                    pct = min(100, count * 100 // total)
                    if pct > last:
                        notify(f'{label} {pct}%')
                        last = pct
            require(proc.wait() == 0 and count == total and h.hexdigest() == m['sha256'],
                    '压缩镜像解压后的长度或 SHA-256 校验失败')
        finally:
            if proc.poll() is None:
                proc.kill()
    boot.check_image(header, count)


def prepare_image(selected, work, rescue=False, notify=None):
    """Return verified source and manifest for the requested transport."""
    manifest, m = metadata(selected)
    raw = manifest.parent / m['raw_image']
    packed = manifest.parent / m['compressed_image']
    use_packed = Path(selected).suffix == '.zst' or not raw.exists() or (
        rescue and packed.is_file() and Path(selected).suffix != '.img')
    if use_packed:
        if not rescue:
            require(shutil.disk_usage(work).free > m['bytes'], '临时目录空间不足，无法展开镜像')
            raw = work / 'disk.img'
        verify_zstd(packed, m, None if rescue else raw, notify=notify)
    else:
        verify_file(raw, m['bytes'], m['sha256'], notify=notify, label='正在校验镜像')
        boot.read_image_boot(raw)
        if rescue:
            packed = work / 'transfer.zst'
            if notify:
                notify('正在压缩镜像以供内存救援传输…')
            subprocess.run([program('zstd'), '-q', '-3', '-o', str(packed), str(raw)],
                           check=True, creationflags=NO_WINDOW)
            m['compressed_bytes'] = packed.stat().st_size
            m['compressed_sha256'] = sha256(packed)
            verify_zstd(packed, m, notify=notify)
    return m, packed if rescue else raw


def boot_for(raw, work, stock=None, bundle=None):
    if stock:
        # The previous --android-boot-firmware option accepts a tested full
        # Android firmware, but its Android Boot1 must never be installed.
        path = work / 'k2b-full.boot'
        boot.prepare(Path(stock), raw, path, compact=False)
    else:
        path = Path(bundle) if bundle else HERE / boot.BUNDLE
        require(path.is_file(), f'缺少 {path.name}，请使用带引导文件的完整工具包')
        boot.validate(path)
    return path.resolve()
