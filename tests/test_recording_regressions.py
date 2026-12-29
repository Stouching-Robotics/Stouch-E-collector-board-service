import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, RLock
import unittest
from unittest.mock import Mock, patch

from board_hardware import StatusLedController
import build_board_installer as installer

with patch.dict('os.environ', {'COLLECTOR_SDK_ROOT': str(Path(__file__).resolve().parents[1] / 'sdk')}):
    import board_recorder
with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'assets/bluetooth'), *sys.path]):
    from bt_record_control import RecordingControl


class RecordingRegressionsTest(unittest.TestCase):
    def test_sd_space_gate_blocks_fixed_and_custom_start(self):
        recorder = board_recorder.UnifiedBoardRecorder.__new__(board_recorder.UnifiedBoardRecorder)
        recorder._signal_led_error = Mock()
        sd = {'mounted': True, 'fat32': False, 'recording_allowed': True, 'free_mb': 0}
        with patch.dict('os.environ', {'COLLECTOR_SD_MIN_FREE_MB': '512'}):
            with patch.object(board_recorder, '_sd_mount_info', return_value=sd):
                self.assertEqual(recorder._start_recording('ego')['code'], 'sd_full')
                self.assertEqual(recorder._start_recording_custom(1, 9, 2)['code'], 'sd_full')
                sd['free_mb'] = 512
                self.assertTrue(board_recorder._sd_recording_gate()[0])

    def test_control_reply_retains_the_board_error_and_logs_it(self):
        log = Mock()
        control = RecordingControl(log=log)
        request_id = '0123456789abcdef'
        control.remember({
            'id': request_id, 'action': 'start_custom 1 9 2',
            'ok': False, 'code': 'device_unavailable', 'error': 'Ego calibration probe timed out',
        })
        reply = control.results[request_id]
        self.assertEqual(reply['last_error'], 'Ego calibration probe timed out')
        logged = log.call_args.args[0]
        self.assertIn(request_id, logged)
        self.assertIn('device_unavailable', logged)
        self.assertIn(reply['last_error'], logged)

    def test_button_starts_saved_custom_profile(self):
        recorder = board_recorder.UnifiedBoardRecorder.__new__(board_recorder.UnifiedBoardRecorder)
        recorder.lock = RLock()
        recorder.selectable_catalog_rev = 4
        recorder.selected_profile = 'ego'
        wrist = {'type': 'decxin', 'id': 'wrist', 'options': {'device': '/dev/video0'}}
        recorder.selectable_catalog = [{
            'index': 0, 'dev': wrist, 'compat': {'status': 'ok'},
            'wire': {'id': 'wrist', 'l': '腕部相机'},
        }]
        _, _, recorder.custom_selection = recorder._build_custom_profile(1, 2, 4)
        recorder._start_recording_custom = Mock(return_value={'ok': True})
        recorder._start_recording = Mock()

        self.assertEqual(recorder._button_start_recording(), {'ok': True})
        recorder._start_recording_custom.assert_called_once_with(1, 2, 4)
        recorder._start_recording.assert_not_called()

    def test_catalog_uses_saved_data_duration(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            complete = root / '001' / 'ego' / 'yctc'
            complete.mkdir(parents=True)
            (complete / 'meta.json').write_text(json.dumps({
                'timing': {'first_device_pts_us': 1_000_000, 'last_device_pts_us': 1_200_000},
            }))
            (root / '001.session.manifest.json').write_text(json.dumps({
                'status': 'complete', 'started_monotonic_ns': 0, 'finished_monotonic_ns': 1_200_000_000,
            }))
            pending = root / '002.pending' / 'ego' / 'yctc'
            pending.mkdir(parents=True)
            with (pending / 'frames.csv').open('w') as frames:
                frames.write('frame_index,capture_mono_us\n')
                for index in range(1000):
                    frames.write(f'{index},{1_000_000 + index * 33_000}\n')
                frames.write('1000,999999')  # Power loss cut off the last row.
            hand = root / '003' / 'hand_1'
            hand.mkdir(parents=True)
            (hand / 'meta.json').write_text(json.dumps({'recording': {'duration_s': 1.2}}))

            recorder = board_recorder.UnifiedBoardRecorder.__new__(board_recorder.UnifiedBoardRecorder)
            recorder.lock = RLock()
            recorder.record_root, recorder.state, recorder.current_take = root, 'IDLE', 0
            with patch.object(board_recorder, '_sd_mounted', return_value=True):
                items = recorder._catalog_recordings()['data']['items']
            self.assertEqual([item['duration_ms'] for item in items], [1200, 32_967, 200])
            self.assertTrue(items[1]['partial'])
            self.assertEqual(items[1]['completion'], 'failed')

    def test_single_gripper_catalog_uses_stereo_metadata_and_pending_frames(self):
        with TemporaryDirectory() as temp:
            take = Path(temp)
            stereo = take / 'gripper1/yctc'
            stereo.mkdir(parents=True)
            (stereo / 'frames.csv').write_text('frame_index,capture_mono_us\n0,1000000\n1,1200000\n')
            self.assertEqual(board_recorder._take_duration_ms(take, is_pending=True), 200)
            (stereo / 'meta.json').write_text(json.dumps({'timing': {'duration_s': 1.25}}))
            self.assertEqual(board_recorder._take_duration_ms(take, is_pending=False), 1250)

    def test_led_applies_a_state_change_received_during_a_write(self):
        first_write, resume, recording_lit = Event(), Event(), Event()

        def write_light(on):
            if not first_write.is_set():
                first_write.set()
                resume.wait(2)
            if on:
                recording_lit.set()

        with TemporaryDirectory() as temp:
            led = StatusLedController(sysfs_root=Path(temp), ryg_backend=Mock(available=True))
            led._write_hw = write_light
            led.set_recorder_state('IDLE')
            led.start()
            try:
                self.assertTrue(first_write.wait(1))
                led.set_recorder_state('RECORDING')
                resume.set()
                self.assertTrue(recording_lit.wait(1))
            finally:
                resume.set()
                led.close()

    def test_default_packaging_rejects_stale_sdk_and_override_reports_its_version(self):
        with TemporaryDirectory() as temp:
            sdk = Path(temp) / 'sdk'
            (sdk / 'collector').mkdir(parents=True)
            (sdk / 'collector' / '__init__.py').write_text('__version__ = "0.3.2"\n')
            with patch.object(installer, '_default_local_sdk', return_value=sdk):
                with self.assertRaisesRegex(RuntimeError, 'found v0.3.2'):
                    installer._resolve_sdk(None, False, Path(temp))
            _, metadata = installer._resolve_sdk(sdk, False, Path(temp))
            self.assertEqual(metadata['sdk_ref'], 'v0.3.2')

    def test_multi_ego_warmup_tracks_every_attached_camera_and_prunes_unplugged(self):
        import time
        recorder = board_recorder.UnifiedBoardRecorder.__new__(board_recorder.UnifiedBoardRecorder)
        recorder.lock = RLock()
        recorder._warmup_lock = RLock()
        recorder.state = 'IDLE'
        recorder.preview_busy = False
        recorder.baseline_busy = False
        recorder.ego_warmed_attachments = set()
        recorder._ego_warmup_running = False
        recorder.selectable_catalog_rev = 3

        ego1 = {'type': 'ego_yctc', 'id': 'ego1', 'usb_path': '1-1', 'options': {'device': '/dev/video0'}}
        ego2 = {'type': 'ego_yctc', 'id': 'ego2', 'usb_path': '2-1', 'options': {'device': '/dev/video2'}}
        recorder.scan_devices = [ego1, ego2]
        recorder.selectable_catalog = [
            {'index': 0, 'dev': ego1, 'compat': {'status': 'ok'}, 'wire': {'id': 'ego1', 'l': 'Ego 双目 1'}},
            {'index': 1, 'dev': ego2, 'compat': {'status': 'ok'}, 'wire': {'id': 'ego2', 'l': 'Ego 双目 2'}},
        ]
        recorder._ego_attachment_key = lambda entry: (entry['usb_path'], '1') if entry else None

        warmed_devices = []

        class FakeEgo:
            def __init__(self, _name, *, device, trigger_mode, warmup):
                self.device = device
                self.warmup = warmup

            def prepare(self):
                warmed_devices.append((self.device, self.warmup))

            def stop(self):
                pass

        with patch('collector.devices.ego_yctc.device.EgoYctc', FakeEgo):
            recorder._maybe_warmup_ego_async()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and recorder._ego_warmup_running:
                time.sleep(0.01)

        self.assertEqual(warmed_devices, [('/dev/video0', True), ('/dev/video2', True)])
        self.assertEqual(recorder.ego_warmed_attachments, {('1-1', '1'), ('2-1', '1')})

        def _fake_profile(modules, *, source=None, sync_mode=None):
            prof = Mock()
            prof.source = source
            prof.settings = Mock()
            return prof

        with patch.object(board_recorder, 'profile_from_devices', side_effect=_fake_profile):
            prof2, _, _ = recorder._build_custom_profile(1 << 1, 1 | (2 << 2) | (1 << 4), 3)
            self.assertIs(prof2.source['options'].get('warmup'), False)

            recorder.ego_warmed_attachments = {('1-1', '1')}
            prof2_cold, _, _ = recorder._build_custom_profile(1 << 1, 1 | (2 << 2) | (1 << 4), 3)
            self.assertNotIn('warmup', prof2_cold.source['options'])

        recorder.ego_warmed_attachments = {('1-1', '1'), ('2-1', '1')}
        recorder._prune_warmed_egos([ego2])
        self.assertEqual(recorder.ego_warmed_attachments, {('2-1', '1')})

    def test_ego_preview_and_status_follow_selected_custom_ego(self):
        recorder = board_recorder.UnifiedBoardRecorder.__new__(board_recorder.UnifiedBoardRecorder)
        recorder.lock = RLock()
        recorder._warmup_lock = RLock()
        recorder.state = 'IDLE'
        recorder.preview_busy = False
        recorder.baseline_busy = False
        recorder.preview_target = None
        recorder.custom_selection = None
        recorder.selected_profile = 'ego'
        recorder._user_selected_profile = False
        recorder.ego_warmed_attachments = set()
        recorder.selectable_catalog_rev = 0
        recorder._selectable_sig = None
        recorder.selectable_catalog = []
        recorder.replies = {}
        recorder.refresh = Mock()
        recorder.emit = Mock()

        ego1 = {
            'type': 'ego_yctc',
            'id': 'yctc:ego1',
            'usb_path': '1-1',
            'identity': {'serial': 'S1', 'compatibility': {'status': 'ok', 'firmware': 'V8'}},
            'options': {'device': '/dev/video-ego1'},
        }
        ego2 = {
            'type': 'ego_yctc',
            'id': 'yctc:ego2',
            'usb_path': '2-1',
            'identity': {'serial': 'S2', 'compatibility': {'status': 'ok', 'firmware': 'V7'}},
            'options': {'device': '/dev/video-ego2'},
        }
        recorder.scan_devices = [ego1, ego2]
        recorder._rebuild_selectable_catalog()

        opened_devices = []

        class FakePreviewEgo:
            def __init__(self, _name, *, device, trigger_mode='internal', warmup=False):
                self.device = device
                self.trigger_mode = trigger_mode
                self.warmup = warmup

            def prepare(self):
                opened_devices.append(self.device)

            def start(self):
                pass

            def read(self, _timeout):
                pkt = Mock()
                pkt.payload = b'\x00\x00\x00\x01h264'
                pkt.host_ns = 123_456
                return pkt

            def stop(self):
                pass

        def _fake_ffmpeg(cmd, **_kwargs):
            Path(cmd[-1].replace('%02d', '01')).write_bytes(b'\xff\xd8PREVIEW\xff\xd9')
            return Mock(returncode=0, stderr=b'')

        def _fake_profile(modules, *, source=None, sync_mode=None):
            prof = Mock()
            prof.source = source
            prof.settings = Mock()
            return prof

        with TemporaryDirectory() as temp:
            run_dir = Path(temp)
            with patch.object(board_recorder, 'WRIST_RUN', run_dir), \
                 patch.object(board_recorder, 'profile_from_devices', side_effect=_fake_profile), \
                 patch('collector.devices.ego_yctc.device.EgoYctc', FakePreviewEgo), \
                 patch.object(board_recorder.subprocess, 'run', side_effect=_fake_ffmpeg):
                self.assertEqual(recorder._devices_status()['ego']['firmware'], 'V8')
                res_default = recorder._capture_preview('1111111111111111', 'ego.yctc')
                self.assertTrue(res_default['ok'], res_default)
                self.assertEqual(opened_devices[-1], '/dev/video-ego1')

                sel_res = recorder.handle_command({
                    'action': 'select_custom',
                    'device_mask': 1 << 1,
                    'flags': 1 | (2 << 2) | (1 << 4),
                    'catalog_rev': recorder.selectable_catalog_rev,
                })
                self.assertTrue(sel_res['ok'], sel_res)
                self.assertEqual(recorder._devices_status()['ego']['firmware'], 'V7')

                res_ego2 = recorder._capture_preview('2222222222222222', 'ego.yctc')
                self.assertTrue(res_ego2['ok'], res_ego2)
                self.assertEqual(res_ego2['preview']['target'], 'ego.yctc')
                self.assertEqual(opened_devices[-1], '/dev/video-ego2')

                recorder.scan_devices = [ego1]
                recorder._rebuild_selectable_catalog()
                self.assertIsNone(recorder.custom_selection)
                self.assertEqual(recorder._devices_status()['ego']['firmware'], 'V8')

                res_fallback = recorder._capture_preview('3333333333333333', 'ego.yctc')
                self.assertTrue(res_fallback['ok'], res_fallback)
                self.assertEqual(opened_devices[-1], '/dev/video-ego1')
