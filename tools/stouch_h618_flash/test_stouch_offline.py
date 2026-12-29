"""Offline unit tests for STOUCH-H618 IMAGEWTY parser, anti-K2B guard, and OpenixCLI workflow."""
from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flash_stouch_h618 as flash  # noqa: E402
import stouch_image as simg  # noqa: E402
import stouch_usb as susb  # noqa: E402


def _make_fake_sunxi_mbr(part_names=simg.EXPECTED_PARTITIONS) -> bytes:
    block = bytearray(16384)
    struct.pack_into('<I', block, 4, 0x200)
    block[8:16] = b'softw411'
    struct.pack_into('<III', block, 16, 4, 0, len(part_names))
    for idx, name in enumerate(part_names):
        base = 32 + idx * 128
        struct.pack_into('<IIII', block, base, 0, 32768 * (idx + 1), 0, 32768)
        block[base + 16:base + 20] = b'DISK'
        nb = name.encode('ascii')
        block[base + 32:base + 32 + len(nb)] = nb
    out = bytearray()
    for copy_idx in range(4):
        copy = bytearray(block)
        struct.pack_into('<I', copy, 20, copy_idx)
        crc = zlib.crc32(copy[4:]) & 0xFFFFFFFF
        struct.pack_into('<I', copy, 0, crc)
        out.extend(copy)
    return bytes(out)


def _make_fake_imagewty(dest: Path, *, bad_vrootfs: bool = False) -> None:
    items: list[tuple[str, bytes]] = []
    mbr = _make_fake_sunxi_mbr()
    rootfs = bytearray(4096)
    rootfs[1080:1082] = b'\x53\xef'

    payloads = {
        'sunxi_mbr.fex': mbr,
        'boot-resource.fex': b'BRES' * 16,
        'env.fex': b'ENV0' * 16,
        'boot.fex': b'BOOT' * 16,
        'rootfs.fex': bytes(rootfs),
    }

    def addsum(data: bytes) -> bytes:
        buf = data if len(data) % 4 == 0 else data + b'\x00' * (4 - len(data) % 4)
        s = sum(memoryview(buf).cast('I')) & 0xFFFFFFFF
        return struct.pack('<I', s)

    for name in simg.REQUIRED_EMBEDDED:
        if name.startswith('V') and (name[1:] in payloads):
            v = addsum(payloads[name[1:]])
            if bad_vrootfs and name == 'Vrootfs.fex':
                v = struct.pack('<I', (struct.unpack('<I', v)[0] ^ 1))
            items.append((name, v))
        else:
            items.append((name, payloads.get(name, b'DATA' * 8)))

    count = len(items)
    blob = bytearray((1 + count) * 1024)
    blob[0:8] = b'IMAGEWTY'
    struct.pack_into('<I', blob, 8, 0x300)
    struct.pack_into('<I', blob, 60, count)
    for idx, (name, data) in enumerate(items, 1):
        off = len(blob)
        pos = idx * 1024
        nb = name.encode('ascii')
        blob[pos + 36:pos + 36 + len(nb)] = nb
        struct.pack_into('<QQQ', blob, pos + 292, len(data), len(data), off)
        blob.extend(data)
        pad = (-len(blob)) % 1024
        if pad:
            blob.extend(b'\x00' * pad)
    struct.pack_into('<Q', blob, 24, len(blob))
    dest.write_bytes(blob)


class StouchOfflineTests(unittest.TestCase):
    def test_verify_imagewty_valid_and_corrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / 'STOUCH-H618-V0.1.0.img'
            _make_fake_imagewty(good)
            info = simg.verify_imagewty(good, check_checksums=True)
            self.assertEqual([p['name'] for p in info['partitions']], list(simg.EXPECTED_PARTITIONS))
            self.assertEqual(len(info['v_checksums']), 4)

            bad = Path(tmp) / 'bad.img'
            _make_fake_imagewty(bad, bad_vrootfs=True)
            with self.assertRaisesRegex(ValueError, 'rootfs.fex 校验和失败'):
                simg.verify_imagewty(bad, check_checksums=True)

    def test_reject_k2b_model_and_ddr3(self):
        def fake_shell_k2b_model(_serial, cmd, timeout=12):
            if 'device-tree/model' in cmd:
                return subprocess.CompletedProcess([], 0, 'KICKPI K2B\n---\nallwinner,h616', '')
            return subprocess.CompletedProcess([], 0, '', '')

        with mock.patch.object(susb, 'adb_shell', side_effect=fake_shell_k2b_model):
            with self.assertRaisesRegex(ValueError, 'KICKPI K2B'):
                susb.check_stouch_board('h618-123456')

        def fake_shell_ddr3(_serial, cmd, timeout=12):
            if 'device-tree/model' in cmd:
                return subprocess.CompletedProcess([], 0, 'sun50iw9\n---\nallwinner,h616 arm,sun50iw9p1', '')
            if 'dram_para[01]' in cmd:
                return subprocess.CompletedProcess([], 0, ' 00 00 00 03\n', '')
            return subprocess.CompletedProcess([], 0, '', '')

        with mock.patch.object(susb, 'adb_shell', side_effect=fake_shell_ddr3):
            with self.assertRaisesRegex(ValueError, 'DDR3'):
                susb.check_stouch_board('08941f9301051701')

    def test_accept_stouch_lpddr3(self):
        def fake_shell_stouch(_serial, cmd, timeout=12):
            if 'device-tree/model' in cmd:
                return subprocess.CompletedProcess([], 0, 'sun50iw9\n---\nallwinner,h616 arm,sun50iw9p1', '')
            if 'dram_para[01]' in cmd:
                return subprocess.CompletedProcess([], 0, ' 00 00 00 07\n', '')
            if 'mmcblk0/size' in cmd:
                return subprocess.CompletedProcess([], 0, '30777344\nMMC\n', '')
            return subprocess.CompletedProcess([], 0, '', '')

        with mock.patch.object(susb, 'adb_shell', side_effect=fake_shell_stouch):
            hw = susb.check_stouch_board('08941f9301051701')
            self.assertEqual(hw['dram_type'], 7)
            self.assertEqual(hw['dram_label'], 'LPDDR3')
            self.assertGreater(hw['emmc_gib'], 14.0)

    def test_openix_flash_command_modes(self):
        cmd_full = flash.openix_flash_command(
            '/bin/openixcli', Path('/tmp/fw.img'), {'bus': 1, 'port': 3}, 'full_erase'
        )
        self.assertEqual(
            cmd_full,
            ['/bin/openixcli', 'flash', '/tmp/fw.img', '--mode', 'full_erase',
             '--verify', 'true', '--post-action', 'reboot', '--bus', '1', '--port', '3'],
        )
        cmd_keep = flash.openix_flash_command(
            '/bin/openixcli', Path('/tmp/fw.img'), {'bus': 1, 'port': 3}, 'keep_data'
        )
        self.assertIn('keep_data', cmd_keep)

    def test_progress_parser(self):
        pct, msg = flash.parse_openix_progress('\x1b[32m[####------] 42% Writing rootfs\x1b[0m')
        self.assertEqual(pct, 42)
        self.assertEqual(msg, 'Writing rootfs')

    def test_windows_driver_skip_when_ready(self):
        ready = [{'id': 'USB\\VID_1F3A&PID_EFE8\\1', 'status': 'OK', 'service': 'WinUSB', 'name': 'FEL'}]
        with mock.patch.object(susb, 'WINDOWS', True), \
             mock.patch.object(susb, 'windows_fel_driver_status', return_value=ready), \
             mock.patch.object(susb, '_launch_elevated_windows') as launch:
            self.assertTrue(susb.ensure_windows_fel_driver(notify=lambda _m: None))
            launch.assert_not_called()

    def test_windows_driver_auto_install_wdi_and_zadig(self):
        missing = [{'id': 'USB\\VID_1F3A&PID_EFE8\\1', 'status': 'Error', 'service': '', 'name': 'Unknown'}]
        ready = [{'id': 'USB\\VID_1F3A&PID_EFE8\\1', 'status': 'OK', 'service': 'WinUSB', 'name': 'FEL'}]
        with tempfile.TemporaryDirectory() as tmp:
            wdi = Path(tmp) / 'wdi-simple.exe'
            wdi.write_bytes(b'MZ')
            with mock.patch.object(susb, 'WINDOWS', True), \
                 mock.patch.object(susb, 'windows_fel_driver_status', side_effect=[missing, ready]), \
                 mock.patch.object(susb, '_find_windows_driver_installer', return_value=('wdi', wdi)), \
                 mock.patch.object(susb, '_launch_elevated_windows') as launch, \
                 mock.patch.object(susb.time, 'sleep'):
                self.assertTrue(susb.ensure_windows_fel_driver(notify=lambda _m: None))
                launch.assert_called_once()
                args = launch.call_args[0]
                self.assertEqual(args[0], str(wdi))
                self.assertIn('-v 0x1f3a -p 0xefe8 -t 0', args[1])

            zadig = Path(tmp) / 'zadig-2.9.exe'
            zadig.write_bytes(b'MZ')
            with mock.patch.object(susb, 'WINDOWS', True), \
                 mock.patch.object(susb, 'windows_fel_driver_status', side_effect=[missing, ready]), \
                 mock.patch.object(susb, '_find_windows_driver_installer', return_value=('zadig', zadig)), \
                 mock.patch.object(susb, '_launch_elevated_windows') as launch, \
                 mock.patch.object(susb.time, 'sleep'):
                self.assertTrue(susb.ensure_windows_fel_driver(notify=lambda _m: None))
                launch.assert_called_once()
                self.assertEqual(launch.call_args[0][0], str(zadig))


if __name__ == '__main__':
    unittest.main()
