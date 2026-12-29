"""Offline tests: never touch USB or a board. Run: python3 -B -m unittest test_k2b_offline"""
import itertools
from pathlib import Path
import unittest
from unittest import mock

import flash_h618_usb
import k2b_boot
import k2b_usb

SCAN = 'Found 1 device(s):\n[1] Bus 001, Port 001\n  Mode: FEL\n  Chip: H616 (0x1823)\n'


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class WaitFel(unittest.TestCase):
    def run_wait(self, frames, **kw):
        clock = Clock()
        seq = iter(frames)
        last = {}

        def allwinner():
            nonlocal last
            last = next(seq, last)
            return last
        scan = mock.Mock(return_value=mock.Mock(returncode=0, stdout=SCAN))
        with mock.patch.object(k2b_usb, 'time', clock), \
                mock.patch.object(k2b_usb, 'WINDOWS', False), \
                mock.patch.object(k2b_usb, 'allwinner', allwinner), \
                mock.patch.object(k2b_usb, 'capture', scan), \
                mock.patch.object(k2b_usb, 'read_sid', return_value=None):
            return k2b_usb.wait_fel(kw.pop('path', '1-1'), kw.pop('timeout', 30),
                                    binary='openixcli', notify=lambda _m: None, **kw), scan

    def test_brief_uboot_interface_is_not_fel(self):
        # U-Boot ff.ff appears for a moment and then the board boots back to Ubuntu.
        frames = [{'1-1': ('ffff', 5)}] * 4 + [{}] * 400
        with self.assertRaisesRegex(ValueError, '未等到稳定 FEL'):
            self.run_wait(frames)

    def test_flicker_of_boot_rom_is_ignored(self):
        frames = [{'1-1': ('02b3', 6)}, {}] * 3 + [{}] * 400
        with self.assertRaisesRegex(ValueError, '未等到稳定 FEL'):
            self.run_wait(frames)

    def test_stable_boot_rom_is_accepted(self):
        frames = [{'1-1': ('ffff', 5)}, {}] + [{'1-1': ('02b3', 7)}] * 100
        target, scan = self.run_wait(frames)
        self.assertEqual((target['bus'], target['port'], target['devnum']), (1, 1, 7))
        scan.assert_called_once()

    def test_other_port_is_refused(self):
        with self.assertRaisesRegex(ValueError, '目标端口不同'):
            self.run_wait([{'1-2': ('02b3', 7)}] * 100)

    def test_two_boards_are_refused(self):
        with self.assertRaisesRegex(ValueError, '多个全志设备'):
            self.run_wait([{'1-1': ('02b3', 7), '1-2': ('02b3', 8)}] * 100)

    def test_cancel(self):
        flag = itertools.chain([False] * 5, itertools.repeat(True))
        with self.assertRaisesRegex(ValueError, '用户取消'):
            self.run_wait([{}] * 400, cancelled=lambda: next(flag))


class ParseScan(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(k2b_usb.parse_scan(SCAN), (1, 1))

    def test_not_fel(self):
        with self.assertRaises(ValueError):
            k2b_usb.parse_scan(SCAN.replace('FEL', 'FES'))

    def test_wrong_chip(self):
        with self.assertRaises(ValueError):
            k2b_usb.parse_scan(SCAN.replace('0x1823', '0x1817'))


class CheckStorage(unittest.TestCase):
    def _mock_shell(self, storage_out, dram_out='00 00 00 03\n', dram_rc=0):
        return [
            mock.Mock(returncode=0, stdout=storage_out),
            mock.Mock(returncode=dram_rc, stdout=dram_out),
        ]

    def test_emmc_ddr3_ok(self):
        with mock.patch.object(k2b_usb, 'adb_shell', side_effect=self._mock_shell('30535680\nMMC\n')):
            k2b_usb.check_storage('h618-851b13', 3242196992)

    def test_unreadable_type_still_checks_size(self):
        with mock.patch.object(k2b_usb, 'adb_shell', side_effect=self._mock_shell('30535680\n', '', 1)):
            k2b_usb.check_storage('h618-851b13', 3242196992)

    def test_sd_card_refused(self):
        with mock.patch.object(k2b_usb, 'adb_shell', side_effect=self._mock_shell('30535680\nSD\n')):
            with self.assertRaisesRegex(ValueError, '板载 eMMC'):
                k2b_usb.check_storage('h618-851b13', 3242196992)

    def test_wrong_dram_refused(self):
        with mock.patch.object(k2b_usb, 'adb_shell', side_effect=self._mock_shell('30535680\nMMC\n', '00 00 00 07\n')):
            with self.assertRaisesRegex(ValueError, 'DDR3'):
                k2b_usb.check_storage('h618-851b13', 3242196992)


class RawCommandAndBoot(unittest.TestCase):
    def test_uses_logic_offset_mode(self):
        cmd = flash_h618_usb.raw_command('openixcli', Path('k2b-ddr3.boot'), Path('disk.img'),
                                         {'bus': 1, 'port': 2})
        self.assertEqual(cmd, ['openixcli', 'raw', 'k2b-ddr3.boot', 'disk.img',
                               '--mode', 'logic-offset', '--storage', 'sdmmc',
                               '--logic-offset', str(k2b_boot.OFFSET), '--bus', '1', '--port', '2'])

    def test_compact_boot_bundle_if_present(self):
        bundle = Path(__file__).resolve().parent / k2b_boot.BUNDLE
        if bundle.is_file():
            self.assertEqual(k2b_boot.validate(bundle, compact=True), k2b_boot.BUNDLE_SHA)


class BootProgress(unittest.TestCase):
    def test_wait_mode_emits_heartbeats_and_connect(self):
        clock = Clock()
        devices = iter([{}] * 6 + [{'h618-851b13': '1-1'}])
        logs = []
        with mock.patch.object(flash_h618_usb, 'time', clock), \
                mock.patch.object(flash_h618_usb, 'adb_devices', side_effect=lambda: next(devices)), \
                mock.patch.object(flash_h618_usb, 'read_json',
                                  return_value={'mode': 'ubuntu', 'boot_id': 'new-id', 'root': '/dev/mmcblk0p1'}), \
                mock.patch.object(flash_h618_usb, 'board_model'):
            serial, state = flash_h618_usb.wait_mode('1-1', 'ubuntu', 'h618-851b13', 'old-id',
                                                     timeout=30, notify=logs.append)
        self.assertEqual(serial, 'h618-851b13')
        self.assertEqual(state['boot_id'], 'new-id')
        self.assertTrue(any('等待 Ubuntu 重新连接（已等待 5 秒' in m for m in logs))
        self.assertTrue(any('已连上 Ubuntu（h618-851b13）' in m for m in logs))

    def test_ubuntu_health_emits_waiting_reason_then_succeeds(self):
        clock = Clock()
        logs = []
        calls = iter([ValueError('采集、蓝牙或 ADB 尚未就绪 activating'),
                      ValueError('采集、蓝牙或 ADB 尚未就绪 activating'),
                      ValueError('根分区尚未完成扩容'),
                      {'serial': 'h618-851b13', 'root_gib': 14.39}])

        def fake_check(_sn, _st, _meta):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(flash_h618_usb, 'time', clock), \
                mock.patch.object(flash_h618_usb, 'wait_mode',
                                  return_value=('h618-851b13', {'mode': 'ubuntu', 'root': '/dev/mmcblk0p1'})), \
                mock.patch.object(flash_h618_usb, 'check_health', side_effect=fake_check):
            result = flash_h618_usb.ubuntu_health('1-1', 'h618-851b13', {}, notify=logs.append)
        self.assertEqual(result['serial'], 'h618-851b13')
        self.assertTrue(any('正在等待根分区扩容和采集服务就绪' in m for m in logs))
        self.assertTrue(any('等待开机验收就绪' in m and '根分区尚未完成扩容' in m for m in logs))


class WindowsFel(unittest.TestCase):
    port = 'PCIROOT(0)#PCI(1400)#USBROOT(0)#USB(4)#USB(1)'
    other_port = 'PCIROOT(0)#PCI(1400)#USBROOT(0)#USB(2)#USB(1)'
    fel = k2b_usb.WIN_FEL + r'\6&ABC&0&1'
    sn = 'h618-851b13'
    other = 'h618-aaaaaa'

    def setUp(self):
        self.clock = Clock()
        self.start_patch(k2b_usb, 'WINDOWS', True)
        self.start_patch(flash_h618_usb, 'WINDOWS', True)
        self.start_patch(k2b_usb, 'time', self.clock)
        self.start_patch(flash_h618_usb, 'time', self.clock)
        self.pnp = self.start_patch(k2b_usb, 'capture', mock.Mock(side_effect=self.respond))
        self.adb = self.start_patch(k2b_usb, 'adb_devices', mock.Mock(return_value={}))
        self.start_patch(flash_h618_usb, 'adb_devices', self.adb)
        self.status = self.start_patch(flash_h618_usb, 'read_json', mock.Mock(
            return_value={'mode': 'ubuntu', 'boot_id': 'live', 'root': '/dev/mmcblk0p1'}))
        self.start_patch(flash_h618_usb, 'board_model', mock.Mock())
        self.rows = [self.fel + '|USB\\VID_1F3A&PID_EFE8&REV_02B3|' + self.port]

    def start_patch(self, module, name, value):
        patcher = mock.patch.object(module, name, value)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def respond(self, cmd, timeout):
        if cmd[0] == 'powershell.exe':
            self.assertIn('DEVPKEY_Device_LocationPaths', cmd[-1])
            return mock.Mock(returncode=0, stdout='\r\n'.join(self.rows))
        self.assertEqual(cmd[1:], ['scan', '--detailed'])
        return mock.Mock(returncode=0, stdout=SCAN)

    def row(self, sn, path):
        return k2b_usb.WIN_UBUNTU + '\\' + sn + '|USB\\VID_18D1&PID_D002|' + path

    def detect(self):
        return k2b_usb.wait_fel(None, 10, binary='openixcli', notify=lambda text: None)

    def test_other_board_already_online_before_manual_fel(self):
        self.adb.return_value = {self.other: None}
        self.rows.append(self.row(self.other, self.other_port))
        with self.assertRaisesRegex(ValueError, '一块目标板'):
            self.detect()

    def test_other_adb_during_confirmation(self):
        target = self.detect()
        self.adb.return_value = {self.other: None}
        with self.assertRaisesRegex(ValueError, '其他 ADB'):
            k2b_usb.confirm_fel(target)

    def test_missing_location_blocks_before_write(self):
        self.rows = [self.rows[0].replace(self.port, 'PCIROOT(0)')]
        with self.assertRaisesRegex(ValueError, '物理端口'):
            self.detect()
        with mock.patch.object(flash_h618_usb.subprocess, 'Popen') as writer:
            with self.assertRaisesRegex(ValueError, '未绑定'):
                flash_h618_usb.run_fel_flash(None, None, None, None, {}, None, {}, print)
            writer.assert_not_called()

    def test_same_port_number_different_hub_rejected(self):
        target = self.detect()
        self.rows = [self.rows[0].replace(self.port, self.other_port)]
        with self.assertRaisesRegex(ValueError, '物理端口发生变化'):
            k2b_usb.confirm_fel(target)

    def test_no_unbound_boot_check(self):
        with self.assertRaisesRegex(ValueError, '目标板身份'):
            flash_h618_usb.wait_mode(None, 'ubuntu', timeout=4)
        self.adb.assert_not_called()

    def test_wrong_adb_or_wrong_port_never_polled_for_health(self):
        target = self.detect()
        self.adb.return_value = {self.other: None}
        for rows in ([self.row(self.other, self.other_port)], [self.row(self.sn, self.port)],
                     [self.row(self.other, '')], [self.row(self.sn, self.port), self.row(self.other, self.other_port)]):
            self.rows = rows
            with self.assertRaisesRegex(ValueError, '未确认原端口'):
                flash_h618_usb.wait_mode(None, 'ubuntu', timeout=3, locations=target['locations'])
        self.status.assert_not_called()

    def test_valid_manual_fel_handoff(self):
        target = self.detect()
        self.assertEqual(target['locations'], (self.port,))
        k2b_usb.confirm_fel(target)
        self.rows = [self.row(self.sn, self.port)]
        self.adb.return_value = {self.sn: None}
        with mock.patch.object(flash_h618_usb, 'check_health', return_value={'serial': self.sn}):
            result = flash_h618_usb.ubuntu_health(None, None, {}, locations=target['locations'],
                                                 notify=lambda _msg: None)
        self.assertEqual(result['windows_usb_location'], self.port)
        self.status.assert_called_once_with(self.sn, 'status')

    def test_automatic_android_still_checks_serial(self):
        self.rows = [self.row(self.other, self.port)]
        self.adb.return_value = {self.other: None}
        with self.assertRaisesRegex(ValueError, '未确认原端口'):
            flash_h618_usb.wait_mode(None, 'ubuntu', self.sn, timeout=3, locations=(self.port,))
        self.status.assert_not_called()

    def test_manual_fel_end_to_end_does_not_accept_another_board(self):
        # Reproduce the original failure through execute(), including the
        # handoff after OpenixCLI exits. No real subprocess or USB access.
        f = flash_h618_usb
        args = f.parser().parse_args(['flash-fel', 'auto'])
        with mock.patch.object(f, 'program', return_value='adb'), \
                mock.patch.object(f, 'prepare_image', return_value=({'raw_image':'test.img'}, Path('test.img'))), \
                mock.patch.object(f, 'tool_for', return_value='openixcli'), \
                mock.patch.object(f, 'boot_for', return_value=Path(__file__)), \
                mock.patch.object(f.subprocess, 'Popen') as writer, \
                mock.patch.object(f, 'check_health') as health:
            def after_write():
                self.rows = [self.row(self.other, self.other_port)]
                self.adb.return_value = {self.other: None}
                return 0
            proc = writer.return_value.__enter__.return_value
            proc.stdout = ['simulated write\n']
            proc.wait.side_effect = after_write
            with self.assertRaisesRegex(ValueError, '未确认原端口'):
                f.execute(args, notify=lambda _:None, confirm=lambda _:True)
            writer.assert_called_once()
            self.status.assert_not_called()
            health.assert_not_called()

    def test_android_to_fel_on_another_port_blocked(self):
        android = '0c001040f010c851b13'
        self.adb.return_value = {android: None}
        self.rows = [k2b_usb.WIN_ANDROID + '\\' + android + '|Android|' + self.port]
        with mock.patch.object(k2b_usb, 'program', return_value='adb'), \
                mock.patch.object(k2b_usb, 'check_adb_target'), \
                mock.patch.object(k2b_usb, 'wait_fel', return_value={'locations':(self.other_port,)}):
            self.pnp.side_effect = lambda cmd, *a: self.respond(cmd, 15) if cmd[0] == 'powershell.exe' else None
            with self.assertRaisesRegex(ValueError, 'Android 与 FEL'):
                k2b_usb.enter_fel(android, None, binary='openixcli', timeout=5, notify=lambda _:None)

    def test_ubuntu_without_rescue_enters_fel_and_checks_port_on_windows(self):
        self.adb.return_value = {self.sn: None}
        self.rows = [self.row(self.sn, self.port)]
        shell_mock = mock.Mock(return_value=mock.Mock(returncode=0, stdout='', stderr=''))
        with mock.patch.object(k2b_usb, 'program', return_value='adb'), \
                mock.patch.object(k2b_usb, 'check_adb_target') as chk, \
                mock.patch.object(k2b_usb, 'adb_shell', shell_mock), \
                mock.patch.object(k2b_usb, 'wait_fel', return_value={'locations': (self.port,)}):
            self.pnp.side_effect = lambda cmd, *a: self.respond(cmd, 15) if cmd[0] == 'powershell.exe' else None
            res = k2b_usb.enter_fel(self.sn, None, binary='openixcli', timeout=5,
                                    notify=lambda _: None, mode='ubuntu-without-usb-rescue')
        self.assertEqual(res['locations'], (self.port,))
        chk.assert_called_once_with(self.sn, None, 'ubuntu-without-usb-rescue')
        self.assertIn('reboot efex', shell_mock.call_args[0][1])

    def test_ubuntu_without_rescue_port_mismatch_blocked(self):
        self.adb.return_value = {self.sn: None}
        self.rows = [self.row(self.sn, self.port)]
        with mock.patch.object(k2b_usb, 'program', return_value='adb'), \
                mock.patch.object(k2b_usb, 'check_adb_target'), \
                mock.patch.object(k2b_usb, 'adb_shell', return_value=mock.Mock(returncode=0, stdout='', stderr='')), \
                mock.patch.object(k2b_usb, 'wait_fel', return_value={'locations': (self.other_port,)}):
            self.pnp.side_effect = lambda cmd, *a: self.respond(cmd, 15) if cmd[0] == 'powershell.exe' else None
            with self.assertRaisesRegex(ValueError, 'Ubuntu 与 FEL'):
                k2b_usb.enter_fel(self.sn, None, binary='openixcli', timeout=5,
                                  notify=lambda _: None, mode='ubuntu-without-usb-rescue')


class UbuntuWithoutRescueFel(unittest.TestCase):
    def test_shell_reboot_failure_falls_back_to_adb_reboot_efex(self):
        logs = []
        with mock.patch.object(k2b_usb, 'WINDOWS', False), \
                mock.patch.object(k2b_usb, 'check_adb_target'), \
                mock.patch.object(k2b_usb, 'allwinner', return_value={}), \
                mock.patch.object(k2b_usb, 'program', return_value='adb'), \
                mock.patch.object(k2b_usb, 'adb_shell',
                                  return_value=mock.Mock(returncode=1, stdout='', stderr='denied')) as sh, \
                mock.patch.object(k2b_usb, 'capture') as cap, \
                mock.patch.object(k2b_usb, 'wait_fel', return_value={'bus': 1, 'port': 2, 'sid': None}):
            target = k2b_usb.enter_fel('h618-851b13', '1-2', binary='openixcli', timeout=5,
                                       notify=logs.append, mode='ubuntu-without-usb-rescue')
        self.assertEqual(target['bus'], 1)
        sh.assert_called_once()
        cap.assert_called_once_with(['adb', '-s', 'h618-851b13', 'reboot', 'efex'])
        self.assertTrue(any('正在请求 Ubuntu 进入 FEL' in line for line in logs))

    def test_execute_flashes_ubuntu_without_rescue_via_enter_fel(self):
        f = flash_h618_usb
        args = f.parser().parse_args(['--serial', 'h618-851b13', 'flash', '--yes'])
        target = {'bus': 1, 'port': 2, 'usb_key': '1-2', 'devnum': 5, 'sid': '00000000:00000000:00000000:00851b13'}
        with mock.patch.object(f, 'decide', return_value=('h618-851b13', '1-2', {'mode': 'ubuntu-without-usb-rescue'})), \
                mock.patch.object(f, 'program', return_value='adb'), \
                mock.patch.object(f, 'prepare_image', return_value=({'raw_image': 'test.img', 'bytes': 1024}, Path('test.img'))), \
                mock.patch.object(f, 'tool_for', return_value='openixcli'), \
                mock.patch.object(f, 'boot_for', return_value=Path(__file__)), \
                mock.patch.object(f, 'check_adb_target') as chk, \
                mock.patch.object(f, 'check_storage') as stor, \
                mock.patch.object(f, 'enter_fel', return_value=target) as efel, \
                mock.patch.object(f, 'run_fel_flash', return_value={'writer': 'ok'}) as rfel:
            res = f.execute(args, notify=lambda _: None, confirm=lambda _: True)
        self.assertEqual(res, {'writer': 'ok'})
        chk.assert_called_once_with('h618-851b13', '1-2', 'ubuntu-without-usb-rescue', None)
        stor.assert_called_once_with('h618-851b13', 1024)
        efel.assert_called_once()
        self.assertEqual(efel.call_args.kwargs['mode'], 'ubuntu-without-usb-rescue')
        rfel.assert_called_once()

    def test_check_adb_target_blocks_recording_old_ubuntu_but_allows_stock_ubuntu(self):
        with mock.patch.object(k2b_usb, 'select', return_value=('h618-851b13', '1-2')), \
                mock.patch.object(k2b_usb, 'identify', return_value={'mode': 'ubuntu-without-usb-rescue'}):
            with mock.patch.object(k2b_usb, 'adb_shell',
                                   return_value=mock.Mock(returncode=0, stdout='{"state":"RECORDING"}')):
                with self.assertRaisesRegex(ValueError, '不处于 IDLE'):
                    k2b_usb.check_adb_target('h618-851b13', '1-2', 'ubuntu-without-usb-rescue')
            with mock.patch.object(k2b_usb, 'adb_shell',
                                   return_value=mock.Mock(returncode=1, stdout='')):
                state = k2b_usb.check_adb_target('h618-851b13', '1-2', 'ubuntu-without-usb-rescue')
            self.assertEqual(state['mode'], 'ubuntu-without-usb-rescue')


class NetworkHealth(unittest.TestCase):
    def verify(self, network='active active inactive inactive', enabled='disabled disabled', modern=True):
        replies = ['active active active', '{"collector":{"service_version":"v1","sdk_version":"v2"}}',
                   '40960 30171136 30535680', k2b_boot.BOOT1_SHA, network, enabled]
        shell = mock.Mock(side_effect=[mock.Mock(stdout=text) for text in replies])
        with mock.patch.object(flash_h618_usb, 'adb_shell', shell):
            result = flash_h618_usb.check_health('h618-851b13', {'mode':'ubuntu','root':'/dev/mmcblk0p1'},
                        {'network_profile':flash_h618_usb.PROFILE} if modern else {})
        self.assertEqual(shell.call_count, 6 if modern else 4)
        return result

    def test_client_network_confirmed(self):
        self.assertEqual(self.verify()['network_profile'], flash_h618_usb.PROFILE)

    def test_refuse_hotspot_restart_or_failed_dns(self):
        for status in ('active active activating failed', 'active failed inactive inactive'):
            with self.assertRaisesRegex(ValueError, '普通网络'):
                self.verify(network=status)

    def test_detect_reenabled_service(self):
        with self.assertRaisesRegex(ValueError, '自动启动'):
            self.verify(enabled='disabled enabled')

    def test_legacy_manifest_compatible(self):
        self.assertNotIn('network_profile', self.verify(modern=False))


class ProgressParsing(unittest.TestCase):
    def test_parse_openix_indicatif_ansi_progress(self):
        line = '\x1b[32m⠋\x1b[0m [00:00:42] [\x1b[36m################\x1b[34m--------\x1b[0m]  67% Flashing raw image'
        pct, msg = flash_h618_usb.parse_openix_progress(line)
        self.assertEqual(pct, 67)
        self.assertEqual(msg, 'Flashing raw image')

    def test_parse_openix_plain_line(self):
        pct, msg = flash_h618_usb.parse_openix_progress('\x1b[1;36mDRAM initialized successfully\x1b[0m')
        self.assertIsNone(pct)
        self.assertEqual(msg, 'DRAM initialized successfully')

    def test_run_openix_pty_streams_carriage_return_progress(self):
        import sys
        if flash_h618_usb.WINDOWS:
            self.skipTest('PTY test is Linux-only')
        script = (
            "import sys; "
            "sys.stdout.write('[00:00:01] [####----]  25% Flashing\\r'); sys.stdout.flush(); "
            "sys.stdout.write('[00:00:02] [########] 100% Flashing\\n'); sys.stdout.flush()"
        )
        logs = []
        rc = flash_h618_usb._run_openix_process([sys.executable, '-c', script], 0, logs.append)
        self.assertEqual(rc, 0)
        self.assertIn('正在写入 eMMC 25%（Flashing）', logs)
        self.assertIn('正在写入 eMMC 100%（Flashing）', logs)

    def test_gui_progress_regex_matches_all_stages(self):
        import k2b_gui
        samples = [
            ('正在校验压缩包 40%', '正在校验压缩包', '40'),
            ('正在解压并校验镜像 85%', '正在解压并校验镜像', '85'),
            ('正在写入 eMMC 63%（Flashing raw image）', '正在写入 eMMC', '63'),
            ('正在写入 eMMC 50%（1500 / 3092 MiB，18.5 MiB/s）', '正在写入 eMMC', '50'),
            ('传输压缩镜像 90%', '传输压缩镜像', '90'),
        ]
        for text, stage, pct in samples:
            m = k2b_gui.PROGRESS_RE.fullmatch(text)
            self.assertIsNotNone(m, text)
            self.assertEqual((m[1], m[2]), (stage, pct))


if __name__ == '__main__':
    unittest.main()
