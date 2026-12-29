"""K2B eMMC boot profile for OpenixCLI raw. No device access."""
import hashlib
import shutil
import struct
import zlib
from pathlib import Path

STOCK_SHA = '4ad6c6822cc310fe38b7909a973d72e5facdeb9747bb14719fc6d83b447fd205'
BOOT0_SHA = '4dca6bbf9e206fcbbd45d4205bc5294ac7b880966b29da945b232f02ce8e2106'
BOOT1_SHA = '880dd4962e7903659fb0c7a406a4d11d548e8417eadd9feb9e4047dcf50e653e'
FULL_SHA = '98fc959bc423fb7f37caedbd677d97a8f9e73d97ade66cd7b745fbb284cdc07c'
BUNDLE_SHA = "5bbce0bd72e7617cedb6ee3769bcaecd8b880d7ebd3b6a7c5009d8e3bd461235"
BUNDLE = 'k2b-ddr3.boot'
OFFSET = 40960
PREFIX = OFFSET * 512
BOOT1_OFFSET = 32800 * 512
BLOCK = 1024
# Inputs read by OpenixCLI 0.2.4 when initializing DRAM, starting FES,
# preparing a virtual raw MBR and installing the two boot stages on eMMC.
FILES = ('board.fex', 'config.fex', 'sunxi.fex', 'boot0_sdcard.fex',
         'u-boot.fex', 'fes1.fex', 'boot_package.fex', 'sunxi_mbr.fex')


def require(value, message):
    if not value:
        raise ValueError(message)


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(1024 * 1024), b''):
            h.update(data)
    return h.hexdigest()


def check_image(header, size):
    """Accept changes to the Ubuntu partition, not an untested bootloader."""
    require(len(header) >= PREFIX + 1082 and header[510:512] == b'\x55\xaa'
            and header[450] == 0x83 and not any(header[462:510]),
            '需要完整的 K2B 单分区 Raw 镜像')
    start, length = struct.unpack_from('<II', header, 454)
    require(start == OFFSET and (start + length) * 512 == size
            and header[PREFIX+1080:PREFIX+1082] == b'\x53\xef', '分区偏移、长度或 ext4 标志不符')
    boot0 = header[8192:8192+61440]
    require(hashlib.sha256(boot0).hexdigest() == BOOT0_SHA, 'Boot0 与已验证的 K2B DDR3 版本不一致')
    n = struct.unpack_from('<I', header, BOOT1_OFFSET + 36)[0]
    pkg = header[BOOT1_OFFSET:BOOT1_OFFSET+n]
    require(BOOT1_OFFSET + n <= PREFIX and hashlib.sha256(pkg).hexdigest() == BOOT1_SHA,
            'Ubuntu Boot1 与当前 K2B 引导配置不匹配')
    return pkg


def read_image_boot(raw):
    with raw.open('rb') as src:
        return check_image(src.read(PREFIX + 2048), raw.stat().st_size)


def entries(blob):
    require(blob[:8] == b'IMAGEWTY' and struct.unpack_from('<I', blob, 8)[0] == 0x300,
            '引导文件格式不匹配')
    count = struct.unpack_from('<I', blob, 60)[0]
    require(0 < count <= 256, '引导文件数量异常')
    result = {}
    for index in range(1, count + 1):
        pos = index * BLOCK
        entry = blob[pos:pos+BLOCK]
        name = entry[36:292].split(b'\0', 1)[0].decode('ascii')
        if name not in FILES:
            continue
        stored, length, start = struct.unpack_from('<QQQ', entry, 292)
        require(name not in result and length == stored and length > 0
                and (count + 1) * BLOCK <= start <= len(blob) - length, f'引导文件异常 {name}')
        result[name] = (pos, entry, blob[start:start+length])
    require(set(result) == set(FILES), '缺少 K2B 引导文件')
    mbr = result['sunxi_mbr.fex'][2]
    require(len(mbr) == 65536, '需要 4 份 Sunxi MBR')
    for i in range(4):
        part = mbr[i*16384:(i+1)*16384]
        require(part[8:16] == b'softw411' and struct.unpack_from('<II', part, 16) == (4, i)
                and zlib.crc32(part[4:]) == int.from_bytes(part[:4], 'little'), 'Sunxi MBR 校验失败')
    return result


def prepare(stock, raw, dest, *, compact=True):
    """Derive boot material without ever opening the stock or raw image for writing."""
    require(sha256(stock) == STOCK_SHA, '原厂包不是已验证的 K2B Android 12 TV 2025112414 版本')
    boot = read_image_boot(raw)
    with stock.open('rb') as f:
        head = f.read(4 * 1024**2)
    files = entries(head)
    if compact:
        blob = bytearray(head[:BLOCK])
        blob.extend(bytes(len(FILES) * BLOCK))
        struct.pack_into('<I', blob, 60, len(FILES))
        for i, name in enumerate(FILES, 1):
            _, entry, data = files[name]
            if name == 'boot_package.fex':
                data = boot
            pos = i * BLOCK
            blob[pos:pos+BLOCK] = entry
            struct.pack_into('<QQQ', blob, pos + 292, len(data), len(data), len(blob))
            blob.extend(data)
            blob.extend(bytes(-len(blob) % BLOCK))
        struct.pack_into('<Q', blob, 24, len(blob))
        with dest.open('xb') as f:
            f.write(blob)
    else:
        # Legacy full-size IMAGEWTY, same bytes as the hardware trial.
        pos, entry, previous = files['boot_package.fex']
        offset = struct.unpack_from('<Q', entry, 308)[0]
        require(len(boot) <= len(previous), 'Ubuntu Boot1 超出预留区')
        with stock.open('rb') as src, dest.open('xb') as f:
            shutil.copyfileobj(src, f, 2**20)
            f.seek(pos + 292)
            f.write(struct.pack('<QQ', len(boot), len(boot)))
            f.seek(offset)
            f.write(boot.ljust(len(previous), b'\0'))
    return validate(dest, compact=compact)


def validate(path, *, compact=True):
    digest = sha256(path)
    require(digest == (BUNDLE_SHA if compact else FULL_SHA), 'K2B 引导包校验失败，请重新生成')
    with path.open('rb') as f:
        files = entries(f.read(4 * 1024**2))
    require(hashlib.sha256(files['boot_package.fex'][2]).hexdigest() == BOOT1_SHA,
            '缺少 Ubuntu Boot1')
    return digest


if __name__ == '__main__':
    import argparse
    cli = argparse.ArgumentParser(description=__doc__)
    for arg in ('stock', 'raw', 'dest'):
        cli.add_argument(arg, type=Path)
    cli.add_argument('--full', action='store_true', help='重建原实刷版本使用的完整引导包')
    params = cli.parse_args()
    print(prepare(params.stock, params.raw, params.dest, compact=not params.full))
