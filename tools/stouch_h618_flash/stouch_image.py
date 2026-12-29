"""STOUCH-H618 IMAGEWTY firmware parser, verifier, and manifest helper (cross-platform)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

WINDOWS = os.name == 'nt'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if WINDOWS else 0
HERE = Path(__file__).resolve().parent
CHUNK = 4 * 1024 * 1024
BLOCK = 1024

EXPECTED_MODEL_REJECT = ('KICKPI K2B',)
EXPECTED_DRAM_TYPE = 7  # LPDDR3 on STOUCH-H618 (K2B DDR3 is 3)
EXPECTED_PARTITIONS = ('boot-resource', 'env', 'boot', 'rootfs', 'UDISK')
REQUIRED_EMBEDDED = (
    'board.fex',
    'config.fex',
    'sunxi.fex',
    'boot0_sdcard.fex',
    'u-boot.fex',
    'fes1.fex',
    'boot_package.fex',
    'sunxi_mbr.fex',
    'boot-resource.fex',
    'Vboot-resource.fex',
    'env.fex',
    'Venv.fex',
    'boot.fex',
    'Vboot.fex',
    'rootfs.fex',
    'Vrootfs.fex',
)


def require(value, message):
    if not value:
        raise ValueError(message)


def sha256_file(path: Path, notify=None, label: str = '正在校验镜像') -> str:
    total = path.stat().st_size
    done = 0
    last = -1
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(CHUNK), b''):
            h.update(chunk)
            done += len(chunk)
            if notify and total:
                pct = done * 100 // total
                if pct > last:
                    notify(f'{label} {pct}%')
                    last = pct
    return h.hexdigest()


def addsum32(fh, offset: int, length: int) -> int:
    """Compute Allwinner 32-bit unsigned little-endian word AddSum (V*.fex checksum)."""
    fh.seek(offset)
    total = 0
    remaining = length
    while remaining > 0:
        chunk = fh.read(min(remaining, CHUNK))
        if not chunk:
            raise ValueError('固件文件截断，无法完成校验和计算')
        remaining -= len(chunk)
        if len(chunk) % 4:
            chunk += b'\x00' * (4 - len(chunk) % 4)
        total = (total + sum(memoryview(chunk).cast('I'))) & 0xFFFFFFFF
    return total


def parse_imagewty(path: Path) -> dict:
    """Parse an IMAGEWTY v0x300 header and embedded item table without reading payloads."""
    size = path.stat().st_size
    require(size >= 2 * BLOCK, '镜像文件过小，不是有效的全志 IMAGEWTY 固件')
    with path.open('rb') as f:
        hdr = f.read(BLOCK)
        require(hdr[:8] == b'IMAGEWTY', '镜像头不是 IMAGEWTY，可能误选了 K2B 单分区 Raw 镜像')
        version = struct.unpack_from('<I', hdr, 8)[0]
        require(version == 0x300, f'不支持的 IMAGEWTY 版本 0x{version:x}')
        img_len = struct.unpack_from('<Q', hdr, 24)[0]
        count = struct.unpack_from('<I', hdr, 60)[0]
        require(0 < count <= 256, f'IMAGEWTY 文件条目数异常: {count}')
        require(img_len == size, f'镜像长度不匹配（头部 {img_len} != 实际 {size}）')
        entries = {}
        ordered = []
        for idx in range(1, count + 1):
            raw = f.read(BLOCK)
            require(len(raw) == BLOCK, 'IMAGEWTY 文件表截断')
            main_type = raw[8:16].split(b'\x00', 1)[0].decode('ascii', 'replace')
            sub_type = raw[16:32].split(b'\x00', 1)[0].decode('ascii', 'replace')
            name = raw[36:292].split(b'\x00', 1)[0].decode('ascii', 'replace')
            stored, orig, offset = struct.unpack_from('<QQQ', raw, 292)
            item = {
                'index': idx,
                'entry_offset': idx * BLOCK,
                'name': name,
                'main_type': main_type,
                'sub_type': sub_type,
                'stored': stored,
                'length': orig,
                'offset': offset,
            }
            entries[name] = item
            ordered.append(item)
    return {
        'size': size,
        'version': version,
        'count': count,
        'entries': entries,
        'ordered': ordered,
    }


def parse_sunxi_mbr(mbr_bytes: bytes) -> list[dict]:
    """Parse 4x16KiB Allwinner softw411 MBR and return partition descriptors."""
    import zlib
    require(len(mbr_bytes) == 65536, f'sunxi_mbr.fex 长度异常: {len(mbr_bytes)}')
    for copy_idx in range(4):
        part = mbr_bytes[copy_idx * 16384:(copy_idx + 1) * 16384]
        require(part[8:16] == b'softw411', 'Sunxi MBR 魔数校验失败')
        crc_stored = int.from_bytes(part[:4], 'little')
        require(zlib.crc32(part[4:]) == crc_stored, f'Sunxi MBR 第 {copy_idx} 份 CRC32 校验失败')
    first = mbr_bytes[:16384]
    part_count = struct.unpack_from('<I', first, 24)[0]
    require(1 <= part_count <= 32, f'Sunxi MBR 分区数量异常: {part_count}')
    parts = []
    # Each sunxi_partition entry is 128 bytes starting at offset 32 (0x20):
    # addrhi(4), addrlo(4), lenhi(4), lenlo(4), classname(16), name(16), ...
    for i in range(part_count):
        base = 32 + i * 128
        addr_hi, addr_lo, len_hi, len_lo = struct.unpack_from('<IIII', first, base)
        classname = first[base + 16:base + 32].split(b'\x00', 1)[0].decode('ascii', 'replace')
        name = first[base + 32:base + 48].split(b'\x00', 1)[0].decode('ascii', 'replace')
        parts.append({
            'name': name,
            'classname': classname,
            'address': (addr_hi << 32) | addr_lo,
            'length': (len_hi << 32) | len_lo,
        })
    return parts


def verify_imagewty(path: Path, *, check_checksums: bool = True, notify=None) -> dict:
    """Verify a STOUCH-H618 IMAGEWTY firmware (structure, MBR, V-checksums, ext4 rootfs)."""
    info = parse_imagewty(path)
    entries = info['entries']
    missing = [name for name in REQUIRED_EMBEDDED if name not in entries]
    require(not missing, f'镜像缺少关键全志分区/引导组件: {", ".join(missing)}')

    with path.open('rb') as f:
        # 1. Verify Sunxi MBR and 5-partition STOUCH-H618 layout
        mbr_e = entries['sunxi_mbr.fex']
        f.seek(mbr_e['offset'])
        mbr_parts = parse_sunxi_mbr(f.read(mbr_e['length']))
        part_names = tuple(p['name'] for p in mbr_parts)
        require(part_names == EXPECTED_PARTITIONS,
                f'MBR 分区表与 STOUCH-H618 不符: {part_names}')

        # 2. Verify rootfs.fex is a valid raw ext4 filesystem
        r_e = entries['rootfs.fex']
        f.seek(r_e['offset'] + 1080)
        require(f.read(2) == b'\x53\xef', 'rootfs.fex 不是有效的 ext4 文件系统')

        # 3. Verify all 4 partition V*.fex AddSum checksums
        v_results = {}
        if check_checksums:
            pairs = (
                ('boot-resource.fex', 'Vboot-resource.fex'),
                ('env.fex', 'Venv.fex'),
                ('boot.fex', 'Vboot.fex'),
                ('rootfs.fex', 'Vrootfs.fex'),
            )
            for idx, (data_name, v_name) in enumerate(pairs, 1):
                if notify:
                    notify(f'正在校验固件分区 {idx}/{len(pairs)}（{data_name}）')
                de = entries[data_name]
                ve = entries[v_name]
                require(ve['length'] == 4, f'{v_name} 校验文件长度异常')
                f.seek(ve['offset'])
                expected = struct.unpack('<I', f.read(4))[0]
                actual = addsum32(f, de['offset'], de['length'])
                require(actual == expected,
                        f'{data_name} 校验和失败 (0x{actual:08x} != 0x{expected:08x})')
                v_results[data_name] = f'0x{actual:08x}'

    return {
        'size': info['size'],
        'count': info['count'],
        'partitions': mbr_parts,
        'rootfs_bytes': entries['rootfs.fex']['length'],
        'v_checksums': v_results,
    }


def program(name: str, explicit=None) -> str:
    if explicit:
        return str(explicit)
    ext = '.exe' if WINDOWS else ''
    folder = 'windows' if WINDOWS else 'linux'
    candidates = [
        HERE / 'bin' / folder / (name + ext),
        HERE / 'runtime' / (name + ext),
        HERE / (name + ext),
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    found = shutil.which(name)
    require(found, f'找不到 {name}，请使用完整发布包或将其加入 PATH')
    return found


def default_manifest() -> Path:
    candidates = [
        HERE.parent / 'firmware' / 'manifest.json',
        HERE / 'firmware' / 'manifest.json',
        HERE / 'manifest.json',
    ]
    for c in candidates:
        if c.is_file():
            return c
    for folder in (HERE.parent / 'firmware', HERE.parent, HERE):
        if folder.is_dir():
            imgs = sorted(folder.glob('STOUCH-H618-*.img'))
            if imgs:
                return imgs[-1]
            zsts = sorted(folder.glob('STOUCH-H618-*.img.zst'))
            if zsts:
                return zsts[-1]
    return candidates[0]


def load_manifest(source: Path) -> tuple[Path, dict]:
    """Resolve a manifest.json, .img, .img.zst, or release directory into (image_path, meta)."""
    p = Path(source).resolve()
    if p.is_dir():
        if (p / 'manifest.json').is_file():
            p = p / 'manifest.json'
        elif (p / 'firmware' / 'manifest.json').is_file():
            p = p / 'firmware' / 'manifest.json'
        else:
            imgs = sorted(p.glob('STOUCH-H618-*.img')) + sorted((p / 'firmware').glob('STOUCH-H618-*.img') if (p / 'firmware').is_dir() else [])
            require(imgs, f'目录中未找到 manifest.json 或 STOUCH-H618-*.img: {p}')
            p = imgs[-1]

    require(p.is_file(), f'镜像或清单文件不存在: {p}')
    if p.suffix.lower() == '.json':
        meta = json.loads(p.read_text(encoding='utf-8'))
        require(meta.get('format') == 'stouch-h618-imagewty/1',
                '清单格式不是 STOUCH-H618 固件（请勿误用 K2B 清单）')
        img_name = meta.get('image') or ''
        img_path = p.parent / img_name
        if not img_path.is_file() and meta.get('compressed_image'):
            img_path = p.parent / meta['compressed_image']
        require(img_path.is_file(), f'缺少固件文件: {img_path}')
        return img_path, meta

    if p.name.endswith('.img.zst') or p.suffix.lower() == '.img':
        sibling = p.parent / 'manifest.json'
        if sibling.is_file():
            meta = json.loads(sibling.read_text(encoding='utf-8'))
            if meta.get('format') == 'stouch-h618-imagewty/1' and p.name in (meta.get('image'), meta.get('compressed_image')):
                return p, meta
        # Standalone .img without manifest.json
        require(p.suffix.lower() == '.img', '单独选择 .img.zst 时需要同目录的 manifest.json')
        return p, {
            'format': 'stouch-h618-imagewty/1',
            'board': 'stouch-h618',
            'image': p.name,
            'bytes': p.stat().st_size,
            'sha256': '',
            'version': p.stem,
            'sdk_version': '',
        }

    raise ValueError(f'不支持的文件类型: {p.name}')


def prepare_firmware(source: Path, temp_dir: Path, notify=None) -> tuple[Path, dict]:
    """Verify (and decompress if .zst) firmware image, returning (raw_img_path, meta)."""
    img_path, meta = load_manifest(source)
    if img_path.name.endswith('.zst'):
        expected_zst = meta.get('compressed_sha256')
        if expected_zst:
            actual_zst = sha256_file(img_path, notify, '正在校验压缩包')
            require(actual_zst == expected_zst, '压缩固件 SHA-256 校验失败')
        out_img = temp_dir / (meta.get('image') or img_path.name[:-4])
        zstd_bin = program('zstd')
        if notify:
            notify('正在解压固件镜像…')
        res = subprocess.run([zstd_bin, '-d', '-f', '-q', '-o', str(out_img), str(img_path)],
                             capture_output=True, text=True, creationflags=NO_WINDOW)
        if res.returncode != 0 or not out_img.is_file():
            sys_zstd = shutil.which('zstd')
            if sys_zstd and os.path.abspath(sys_zstd) != os.path.abspath(zstd_bin):
                res = subprocess.run([sys_zstd, '-d', '-f', '-q', '-o', str(out_img), str(img_path)],
                                     capture_output=True, text=True, creationflags=NO_WINDOW)
        require(res.returncode == 0 and out_img.is_file(), f'zstd 解压失败: {res.stderr.strip()}')
        raw_img = out_img
    else:
        raw_img = img_path

    if meta.get('bytes'):
        require(raw_img.stat().st_size == int(meta['bytes']), '固件文件大小与清单不符')

    expected_sha = meta.get('sha256')
    actual_sha = sha256_file(raw_img, notify, '正在校验镜像')
    if expected_sha:
        require(actual_sha == expected_sha, '固件 SHA-256 校验失败，请重新下载')
    else:
        meta = {**meta, 'sha256': actual_sha, 'bytes': raw_img.stat().st_size}

    vinfo = verify_imagewty(raw_img, check_checksums=True, notify=notify)
    meta = {**meta, 'verified_partitions': [p['name'] for p in vinfo['partitions']], 'v_checksums': vinfo['v_checksums']}
    return raw_img, meta
