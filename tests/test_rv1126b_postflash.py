"""Exercise the entire progress contract without opening a USB device."""
from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from test_rv1126b_gui import DEV, firmware
import rv1126b_flash as flash
import rv1126b_monitor as monitor
import rv1126b_windows as windows

Loader = flash.Device('Loader', 'USB 13', DEV.port)
IMAGE = flash.Image(Path('update.img'), 9999, 'v0.3.12', release='RV1126B_image',
                    payload_sha='a'*64, sdk_ref='v0.3.9', install_id='RV1126B_image-20261216-181530')


def installed(boot='first', **kwargs):
    snapshot = dict(boot=boot, done=dict(complete=True, release=IMAGE.install_id, payload_sha256=IMAGE.payload_sha),
                    manifest=dict(version=IMAGE.version, sdk_ref=IMAGE.sdk_ref), service=IMAGE.version,
                    sdk=IMAGE.sdk_ref, active=['active']*3, powered='b true', advertising='y 1', state='IDLE',
                    status_boot=boot, collector_boot=boot)
    return dict(snapshot, **kwargs)


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.check = monitor.Acceptance(IMAGE).advance

    def test_firstboot_and_reboot(self):
        self.assertEqual(self.check(dict(boot='first', unit='activating'))[0], 75)
        self.assertEqual(self.check(dict(boot='first', expanded=True))[0], 79)
        self.assertEqual(self.check(dict(boot='first', package=True))[0], 81)
        self.assertEqual(self.check(dict(boot='first', tail='[SELF-CHECK] Board'))[0], 87)
        # systemd can interrupt the installer as the board starts rebooting.
        self.assertEqual(self.check(installed(unit='failed'))[0], 90)
        self.assertEqual(self.check(installed())[0], 90)
        self.assertEqual(self.check(installed('second', collector_boot='first'))[0], 94)
        self.assertEqual(self.check(installed('second', sdk=None))[0], 95)
        self.assertEqual(self.check(installed('second', active=['active', 'activating', 'active']))[0], 97)
        self.assertEqual(self.check(installed('second', state='FAILED'))[0], 97)
        self.assertEqual(self.check(installed('second', advertising='y 0'))[0], 99)
        self.assertEqual(self.check(installed('second'))[0], 100)

    def test_boot_before_install_is_not_postinstall_reboot(self):
        self.check(dict(boot='first', unit='activating'))
        self.assertEqual(self.check(installed('unexpected-restart'))[0], 90)

    def test_late_adb_requires_current_boot_proof(self):
        self.assertLess(self.check(installed())[0], 100)
        self.assertEqual(self.check(installed(skipped=True))[0], 100)

    def test_obsolete_or_missing_install(self):
        with self.assertRaisesRegex(ValueError, '磁盘空间'):
            self.check(dict(boot='first', failed={'error':'磁盘空间不足'}))
        with self.assertRaisesRegex(ValueError, '服务失败'):
            self.check(dict(boot='first', unit='failed'))
        for bad in (dict(complete=False), dict(release='RV1126B_image-20261215-100000'),
                    dict(payload_sha256='b'*64)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.check(installed(done=dict(installed()['done'], **bad), skipped=True))

    def test_manifest_and_runtime_must_both_match(self):
        for bad in (dict(service='v0.3.11'), dict(sdk='v0.3.8'), dict(manifest={}),
                    dict(manifest=dict(version=IMAGE.version,sdk_ref='v0.3.8'))):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError,'版本'):
                self.check(installed(skipped=True, **bad))

    def test_old_report_uses_bound_manifest(self):
        check = monitor.Acceptance(replace(IMAGE, sdk_ref='', install_id='')).advance
        with self.assertRaisesRegex(ValueError, '运行版本'):
            check(installed(skipped=True, sdk='v0.3.8'))
        self.assertEqual(check(installed(skipped=True))[0], 100)

    def test_probe_reply_interrupted(self):
        for args in [(1,''),(0,'bad json'),(0,'{}')]:
            with self.assertRaises(OSError):
                monitor.parse_probe(subprocess.CompletedProcess([], *args))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        path = self.tmp/'update.img'
        path.write_bytes(firmware())
        import hashlib
        self.report = dict(complete=True, image_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                           image_bytes=path.stat().st_size, version=IMAGE.version, sdk_ref=IMAGE.sdk_ref,
                           installer=dict(sha256=IMAGE.payload_sha), release=IMAGE.release, install_id=IMAGE.install_id)
        (self.tmp/'build-report.json').write_text(json.dumps(self.report))
        self.image = flash.describe(path)
        self.entries = []
        self.clock = 0
        self.patch(flash, 'WIN', new=False)
        self.patch(flash.time, 'monotonic', side_effect=lambda: self.clock)
        self.patch(flash.time, 'sleep', side_effect=self.tick)
        self.adb = self.patch(flash, 'adb_tool', return_value='test-adb')
        self.enumerate_adb = flash.adb_target
        self.target = self.patch(flash, 'adb_target', return_value=DEV)
        self.scan = self.patch(flash, 'scan', return_value=Loader)
        self.rock = self.patch(flash, 'scan_rockusb', return_value=Loader)
        self.run = self.patch(flash, 'run')
        self.linux = self.patch(flash, 'linux_write', side_effect=self.engine)
        self.win = self.patch(windows, 'write_image', side_effect=self.engine)

    def patch(self, module, name, **kwargs):
        return self.stack.enter_context(patch.object(module, name, **kwargs))

    def tick(self, delay):
        self.clock += delay

    def engine(self, *args):
        notify = args[-1]
        for msg, progress in [('正在写入', 100), ('回读', 0), ('回读', 100), ('重启设备成功', None)]:
            notify(msg, progress)
        self.assertLessEqual(max(self.values()), 68)

    def notify(self, message, pct):
        self.entries.append((message, pct))

    def values(self):
        return [v for _, v in self.entries if v is not None]

    @staticmethod
    def reply(snapshot):
        return Mock(returncode=0, stdout=json.dumps(snapshot))

    def execute(self):
        return flash.execute(self.image, True, self.notify, lambda:False, lambda *_:True)

    def prepare_loader(self, scan, reboot):
        self.scan.return_value = DEV
        self.rock.side_effect = scan

        def run(args, timeout=12):
            if args[3:] == ['reboot', 'loader']:
                if reboot == 'timeout':
                    self.tick(timeout)
                    raise subprocess.TimeoutExpired(args, timeout)
                return reboot
            if args[3:] == ['shell', monitor.PROBE]:
                return self.reply(installed(skipped=True))
            self.assertIn('status.json', args[-1])
            return Mock(returncode=0, stdout='{"state":"IDLE"}')
        self.run.side_effect = run

    def test_loader_replays_12_second_timeout_and_19_second_enumeration(self):
        serial = DEV.key
        loader = replace(Loader, serial=serial)
        for win in (False, True):
            self.clock = 0
            self.entries.clear()
            self.run.reset_mock()
            self.prepare_loader(lambda: loader if self.clock >= 19 else None, 'timeout')
            with self.subTest(win=win), patch.object(flash,'WIN',win):
                self.assertEqual(self.execute()[0], 'accepted')
                self.assertEqual(self.clock,19)
                requests = [c.args[0] for c in self.run.call_args_list if 'reboot' in c.args[0]]
                self.assertEqual(requests, [['test-adb', '-s', serial, 'reboot', 'loader']])
                self.assertTrue(any('ADB 暂未返回' in m and p == 13 for m,p in self.entries))
                self.assertEqual(self.values(), sorted(self.values()))
                self.assertEqual(self.values().count(100),1)
                (self.win if win else self.linux).assert_called_once()

    def test_loader_missing_after_timeout_never_writes(self):
        self.prepare_loader(lambda:None,'timeout')
        with self.assertRaisesRegex(ValueError, '等待 Loader 超时.*未写盘'):
            self.execute()
        self.assertEqual(self.clock,60)
        self.assertEqual(max(self.values()),13)
        self.assertEqual(self.run.call_count,2)
        self.linux.assert_not_called()
        self.win.assert_not_called()

    def test_loader_timeout_does_not_allow_another_port_or_serial(self):
        for bad in (replace(Loader,port='1-4'),replace(Loader,serial='different')):
            self.prepare_loader([None,bad], 'timeout')
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError,'端口不同|序列号不同'):
                self.execute()
            self.linux.assert_not_called()

    def test_loader_unplugged_or_transient_windows_driver_state(self):
        self.prepare_loader([None, FileNotFoundError(), flash.UsbNotReady('USB not ready'),
                             subprocess.TimeoutExpired('ld', 12), Loader, Loader],
                            Mock(returncode=1,stderr='error: closed'))
        self.assertEqual(self.execute()[0],'accepted')
        self.linux.assert_called_once()

    def test_loader_reboot_denied_does_not_fall_through(self):
        self.prepare_loader([None,Loader],Mock(returncode=1,stderr='error: unauthorized'))
        with self.assertRaisesRegex(ValueError,'unauthorized'):
            self.execute()
        self.assertEqual(self.rock.call_count,1)
        self.linux.assert_not_called()

    def test_loader_multiple_boards_stops_even_after_adb_timeout(self):
        self.prepare_loader([None,ValueError('多块瑞芯微设备')],'timeout')
        with self.assertRaisesRegex(ValueError,'多块瑞芯微设备'):
            self.execute()
        self.linux.assert_not_called()

    def test_loader_cancel_during_reboot(self):
        self.prepare_loader([None,Loader],'timeout')
        with self.assertRaises(flash.Cancelled):
            flash.execute(self.image,True,self.notify,lambda:self.clock>=12,lambda *_:True)
        self.linux.assert_not_called()

    def test_loader_parses_serial_and_windows_location_fallback(self):
        row = 'DevNo=1 Vid=0x2207,Pid=0x110f,LocationID=13 Mode=Loader SerialNo=96d89669f1cdb885'
        self.assertEqual(flash.parse_linux(row).serial, '96d89669f1cdb885')
        for key,serial in [('96D89669F1CDB885','96D89669F1CDB885'), ('6&abcd&0&3','')]:
            port = 'PCIROOT(0)#USBROOT(0)#USB(3)'
            row = ('USB\\VID_2207&PID_110F\\'+key,'OK',port)
            with patch.object(windows,'rock_ports',return_value=[row]):
                self.assertEqual(windows.scan().serial,serial)

    def test_both_platforms_full_path_once_only(self):
        for win in (True, False):
            with self.subTest(win=win), patch.object(flash, 'WIN', win):
                self.entries.clear()
                self.target.side_effect = [None, DEV, DEV, None, DEV, DEV, DEV]
                self.run.side_effect = [self.reply(dict(boot='1', expanded=True)), self.reply(installed()),
                                        subprocess.TimeoutExpired('adb', 1), self.reply(installed('second', powered='b false')),
                                        self.reply(installed('second'))]
                self.assertEqual(self.execute()[0], 'accepted')
                values = self.values()
                self.assertEqual(values, sorted(values))
                self.assertEqual(values.count(100), 1)
                self.assertTrue({10,15,68,70,79,89,90,94,99,100}.issubset(values))
                (self.win if win else self.linux).assert_called_once()

    def test_stop_after_write_only_cancels_monitor(self):
        with self.assertRaises(flash.Cancelled):
            flash.execute(self.image, True, self.notify, lambda: 70 in self.values(), lambda *_:True)
        self.linux.assert_called_once()
        self.assertEqual(self.values()[-1], 70)
        self.target.assert_not_called()

    def test_failed_check_stops_no_repeat(self):
        self.run.return_value = self.reply(installed(skipped=True, service='v0.3.11'))
        with self.assertRaisesRegex(ValueError, '已写入.*运行版本'):
            self.execute()
        self.linux.assert_called_once()
        self.assertNotIn(100,self.values())

    def test_missing_adb_prevents_write(self):
        self.adb.return_value = None
        with self.assertRaisesRegex(ValueError, '未找到 ADB'):
            self.execute()
        self.linux.assert_not_called()

    def test_no_manifest_prevents_write(self):
        (self.tmp/'build-report.json').unlink()
        self.image = flash.describe(self.image.path)
        with self.assertRaisesRegex(ValueError, 'build-report'):
            self.execute()
        self.linux.assert_not_called()

    def test_early_wrong_port_and_serial_after_reboot(self):
        for wrong in (replace(DEV,port='1-2'), replace(DEV,key='other')):
            self.target.side_effect = [DEV, None, wrong]
            self.run.return_value = self.reply(installed())
            with self.assertRaisesRegex(ValueError, '端口或序列号'):
                flash.wait_for_install(self.image, Loader, self.notify)
            self.assertNotIn(100, self.values())

    def test_initial_adb_serial_stays_bound(self):
        self.scan.return_value = DEV
        self.patch(flash, 'enter_loader', return_value=Loader)
        self.target.return_value = replace(DEV,key='wrong')
        with self.assertRaisesRegex(ValueError,'序列号'):
            self.execute()
        self.run.assert_not_called()

    def test_disconnect_and_reconnect_same_boot_does_not_pass(self):
        import itertools
        self.target.side_effect = itertools.cycle([DEV, None])
        self.run.return_value = self.reply(installed())
        with self.assertRaisesRegex(ValueError, '自动重启超时'):
            self.execute()
        self.assertNotIn(100, self.values())

    def test_timeouts_never_show_complete(self):
        for stage, snapshot in [('首次开机',None),('自动安装',dict(boot='first', unit='activating')),
                                ('版本和服务校验',installed(skipped=True,advertising='y 0'))]:
            self.entries.clear()
            self.target.return_value = DEV if snapshot else None
            self.run.return_value = self.reply(snapshot)
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError,stage+'超时'):
                self.execute()
            self.assertNotIn(100, self.values())

    def test_zip_read_only_no_loader_or_write(self):
        archive = self.tmp/'release.zip'
        with zipfile.ZipFile(archive,'w') as z:
            for name in ('update.img', 'build-report.json'):
                z.write(self.tmp/name,'root/'+name)
        self.run.return_value = self.reply(installed(skipped=True))
        result = flash.inspect_installed(flash.describe(archive), None, self.notify, lambda:False)
        self.assertEqual(result[0],'accepted')
        self.assertEqual(self.values()[-1],100)
        self.scan.assert_not_called()
        self.linux.assert_not_called()
        self.win.assert_not_called()
        for call in self.run.call_args_list:
            self.assertEqual(call.args[0],['test-adb','-s',DEV.key,'shell',monitor.PROBE])

    def test_windows_usb_with_another_adb_board(self):
        rows = r'USB\VID_2207&PID_0006\1234|OK|PCIROOT(0)#USBROOT(0)#USB(3)'
        with patch.object(flash,'WIN',True), patch.object(windows,'run',return_value=Mock(returncode=0,stdout=rows)):
            self.run.side_effect = [Mock(returncode=0, stdout='h618 device\n1234 device\n'),
                                    Mock(returncode=0, stdout='rockchip,rv1126b Luckfox Aura')]
            self.assertEqual(self.enumerate_adb(),replace(DEV,port='PCIROOT(0)#USBROOT(0)#USB(3)'))
            self.assertEqual(self.run.call_count,2)


if __name__ == '__main__':
    unittest.main()
