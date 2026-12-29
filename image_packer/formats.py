"""Preserve vendor RKFW/RKAF headers while replacing partition contents with minimal scratch space."""
from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import struct

BLOCK = 4 * 1024 * 1024


def sha(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for data in iter(lambda: stream.read(BLOCK), b''):
            h.update(data)
    return h.hexdigest()


def copy_range(source, destination, offset: int, length: int) -> None:
    source.seek(offset)
    while length:
        data = source.read(min(length, BLOCK))
        if not data:
            raise ValueError('truncated image')
        destination.write(data)
        length -= len(data)


def verify_outer(image: Path | str) -> tuple[bytes, int]:
    path = Path(image)
    total_size = path.stat().st_size
    with path.open('rb') as stream:
        header = stream.read(102)
        if header[:4] != b'RKFW' or struct.unpack_from('<H', header, 4)[0] != 102:
            raise ValueError('unsupported RKFW header')
        boot_off, boot_size, afp_off, afp_size = struct.unpack_from('<IIII', header, 25)
        if afp_off != boot_off + boot_size or afp_off + afp_size + 32 != total_size:
            raise ValueError('invalid RKFW lengths')
        stream.seek(0)
        h = hashlib.md5()
        remaining = afp_off + afp_size
        while remaining:
            data = stream.read(min(remaining, BLOCK))
            if not data:
                raise ValueError('truncated RKFW')
            h.update(data)
            remaining -= len(data)
        if stream.read(32) != h.hexdigest().encode():
            raise ValueError('RKFW MD5 mismatch')
        stream.seek(0)
        return stream.read(afp_off), afp_size


def afp_members(image: Path | str, *, base_offset: int = 0, afp_size: int | None = None) -> tuple[bytearray, list[dict]]:
    path = Path(image)
    total_afp_size = afp_size if afp_size is not None else path.stat().st_size - base_offset
    with path.open('rb') as stream:
        stream.seek(base_offset)
        header = bytearray(stream.read(2048))
    if len(header) != 2048 or header[:4] != b'RKAF':
        raise ValueError('unsupported RKAF header')
    size = struct.unpack_from('<I', header, 4)[0]
    if size + 4 != total_afp_size:
        raise ValueError(f'RKAF length mismatch: header={size + 4}, actual={total_afp_size}')
    count = struct.unpack_from('<I', header, 136)[0]
    if not 1 <= count <= 17:
        raise ValueError('invalid RKAF member count')
    members = []
    used = set()
    spans = []
    for i in range(count):
        pos = 140 + i * 112
        name = bytes(header[pos:pos + 32]).split(b'\0')[0].decode('ascii')
        mpath = bytes(header[pos + 32:pos + 92]).split(b'\0')[0].decode('ascii')
        capacity, offset, flash, padded, length = struct.unpack_from('<IIIII', header, pos + 92)
        if not mpath or mpath in ('.', '..') or '/' in mpath or '\\' in mpath or ':' in mpath or mpath in used:
            raise ValueError('unsafe RKAF path: ' + mpath)
        if offset < 2048 or offset % 2048 or offset + padded * 2048 > size or length > padded * 2048:
            raise ValueError('invalid RKAF member range')
        spans.append((offset, offset + padded * 2048))
        used.add(mpath)
        members.append(dict(
            name=name,
            path=mpath,
            capacity=capacity,
            flash=flash,
            offset=offset,
            length=length,
            pos=pos,
        ))
    ordered = sorted(spans)
    if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
        raise ValueError('overlapping RKAF members')
    return header, members


def member_digest(image: Path | str, member: dict, *, base_offset: int = 0) -> str:
    h = hashlib.sha256()
    remaining = member['length']
    with Path(image).open('rb') as stream:
        stream.seek(base_offset + member['offset'])
        while remaining:
            data = stream.read(min(remaining, BLOCK))
            if not data:
                raise ValueError('truncated partition')
            h.update(data)
            remaining -= len(data)
    return h.hexdigest()


def extract_member(image: Path | str, member: dict, output: Path | str, *, base_offset: int = 0) -> None:
    with Path(image).open('rb') as src, Path(output).open('wb') as dst:
        copy_range(src, dst, base_offset + member['offset'], member['length'])


def write_afp_from_header(
    template_header: bytearray,
    template_members: list[dict],
    inputs: dict[str, Path],
    output: Path | str,
    append_crc,
) -> list[dict]:
    header = bytearray(template_header)
    offset = 2048
    records = []
    for member in template_members:
        path = Path(inputs[member['path']])
        length = path.stat().st_size
        if member['capacity'] not in (0, 0xffffffff) and length > member['capacity'] * 512:
            raise ValueError('partition exceeds flash capacity: ' + member['path'])
        padded = (length + 2047) // 2048
        if offset + padded * 2048 >= 2**32:
            raise ValueError('RKAF exceeds 32-bit size')
        pos = member['pos']
        struct.pack_into('<I', header, pos + 96, offset)
        struct.pack_into('<II', header, pos + 104, padded, length)
        records.append(dict(
            path=member['path'],
            sha256=sha(path),
            bytes=length,
            flash_offset_sectors=member['flash'],
            capacity_sectors=member['capacity'],
        ))
        offset += padded * 2048
    struct.pack_into('<I', header, 4, offset)
    with Path(output).open('wb') as dst:
        dst.write(header)
        for member in template_members:
            path = Path(inputs[member['path']])
            with path.open('rb') as src:
                shutil.copyfileobj(src, dst, BLOCK)
            pad = (-path.stat().st_size) % 2048
            if pad:
                dst.write(b'\0' * pad)
    append_crc(output)
    return records


def write_outer(prefix: bytes, afp: Path | str, output: Path | str) -> None:
    pref = bytearray(prefix)
    struct.pack_into('<I', pref, 37, Path(afp).stat().st_size)
    h = hashlib.md5()
    h.update(pref)
    with Path(output).open('wb') as dst, Path(afp).open('rb') as src:
        dst.write(pref)
        for data in iter(lambda: src.read(BLOCK), b''):
            h.update(data)
            dst.write(data)
        dst.write(h.hexdigest().encode())
