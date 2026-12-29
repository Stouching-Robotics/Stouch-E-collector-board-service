"""Offline tests: only synthetic files/outputs. Never reboot or access hardware."""
import hashlib
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import rv1126b_flash as f
import rv1126b_windows as win

ROW = 'DevNo=1 Vid=0x2207,Pid=0x110f,LocationID=13 Mode=Loader'
DEV = f.Device('ADB', '1234', '1-3')


def firmware():
    head = bytearray(102)
    struct.pack_into('<4sH', head, 0, b'RKFW', 102)
    head[21:25] = b'F011'
    afp = bytearray(6*2048 + 4)
    struct.pack_into('<4sI', afp, 0, b'RKAF', len(afp)-4)
    struct.pack_into('<I', afp, 136, 5)
    for i, name in enumerate(('boot','idblock','userdata','rootfs','uboot')):
        pos = 140 + i*112
        struct.pack_into('<60s', afp, pos+32, (name+'.img').encode())
        struct.pack_into('<4I', afp, pos+96, (i+1)*2048, 0, 1, 2048)
    struct.pack_into('<4I', head, 25, 102, 8, 110, len(afp))
    blob = head + b'0'*8 + afp
    return blob + hashlib.md5(blob).hexdigest().encode()


class Package(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'update.img'
        self.raw = firmware()
        self.sha = hashlib.sha256(self.raw).hexdigest()
        self.path.write_bytes(self.raw)

    def verify(self, path):
        with f.verified(f.describe(path), Mock(), lambda:False) as (file, digest):
            self.assertEqual(file.read_bytes(), self.raw)
            self.assertEqual(digest, self.sha)

    def test_img_and_zip(self):
        self.verify(self.path)
        archive = self.path.with_suffix('.zip')
        with zipfile.ZipFile(archive,'w') as z:
            z.write(self.path, 'release/update.img')
            z.writestr('release/SHA256SUMS', self.sha+'  update.img\n')
        self.verify(archive)

    def test_reject_duplicate_img(self):
        archive = self.path.with_suffix('.zip')
        with zipfile.ZipFile(archive,'w') as z:
            for folder in ('a','b'):
                z.write(self.path, folder+'/update.img')
        with self.assertRaises(ValueError):
            f.describe(archive)

    def test_bad_sha(self):
        Path(str(self.path)+'.sha256').write_text('b'*64+'  update.img\n')
        with self.assertRaisesRegex(ValueError,'SHA-256'):
            self.verify(self.path)

    def test_wrong_chip(self):
        self.raw[21:25] = b'0000'
        self.path.write_bytes(self.raw)
        with self.assertRaisesRegex(ValueError,'型号不符'):
            self.verify(self.path)

    def test_corruption(self):
        self.raw[-44] ^= 0xff
        self.path.write_bytes(self.raw)
        with self.assertRaisesRegex(ValueError, 'MD5'):
            self.verify(self.path)

    def test_offline_does_not_scan(self):
        with patch.object(f,'scan',side_effect=AssertionError):
            self.assertEqual(f.execute(f.describe(self.path),False,Mock(),lambda:False,Mock()),
                             ('verified',self.sha))

    def test_cancel_never_reboots(self):
        with patch.object(f,'scan',return_value=DEV), patch.object(f,'enter_loader') as loader:
            with self.assertRaises(f.Cancelled):
                f.execute(f.describe(self.path),True,Mock(),lambda:False,lambda *_:False)
            loader.assert_not_called()

    def test_changed_device_stops_before_prompt(self):
        with patch.object(f,'scan',return_value=DEV):
            with self.assertRaisesRegex(ValueError,'设备已更换'):
                f.execute(f.describe(self.path), True,Mock(),lambda:False,Mock(side_effect=AssertionError),
                          f.Device('ADB','other','1-2'))

    def test_port_swap_blocks_writing(self):
        target = f.Device('Loader','13','1-3')
        with patch.object(f,'scan',return_value=target), patch.object(f,'scan_rockusb',return_value=None), \
                patch.object(f,'linux_write') as writer:
            with self.assertRaisesRegex(ValueError,'发生变化'):
                f.execute(f.describe(self.path),True,Mock(),lambda:False,lambda *_:True)
            writer.assert_not_called()


class Hardware(unittest.TestCase):
    def test_linux_enum(self):
        self.assertIsNone(f.parse_linux('List of rockusb connected(0)'))
        self.assertEqual(f.parse_linux(ROW).mode,'Loader')
        self.assertEqual(f.parse_linux(ROW.replace('Loader','Maskrom')).mode,'Maskrom')

    def test_wrong_chip_or_multiple(self):
        for text in (ROW.replace('110f','220a'),ROW+'\n'+ROW, 'connected(1)'):
            with self.assertRaises(ValueError):
                f.parse_linux(text)

    def test_win_usb(self):
        good = r'USB\VID_2207&PID_110F\123|OK|PCIROOT(0)#USBROOT(0)#USB(3)'
        with patch.object(win,'run',return_value=Mock(stdout=good,returncode=0)):
            self.assertEqual(win.scan().key,'123')
        with patch.object(win,'run',return_value=Mock(stdout=good+'\n'+good,returncode=0)):
            with self.assertRaises(ValueError):
                win.scan()

    def test_recording_interlock(self):
        with patch.object(f,'scan_rockusb',return_value=None), patch.object(f,'adb_target',return_value=DEV), \
                patch.object(f,'run',return_value=Mock(returncode=0,stdout='{"state":"RECORDING"}')) as run:
            with self.assertRaisesRegex(ValueError,'未空闲'):
                f.enter_loader(DEV,Mock(),lambda:False)
            self.assertEqual(run.call_count,1)

    def test_progress(self):
        self.assertEqual(f.progress('\x1b[1A\x1b[2KDownload Image... (50%)'),('正在写入 eMMC',50))
        self.assertEqual(f.progress('正在校验固件(80%)...'),('正在回读校验',80))

    def test_version_from_running_service(self):
        status='{"collector":{"service_version":"v0.3.11","sdk_version":"v0.3.8"}}'
        with patch.object(f,'run',return_value=Mock(stdout=status)):
            self.assertIn('v0.3.11',f.runtime_version(DEV))
            self.assertIn('v0.3.8',f.runtime_version(DEV))


if __name__ == '__main__':
    unittest.main()
