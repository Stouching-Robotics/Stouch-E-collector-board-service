#!/usr/bin/env python3
"""Unit tests for board_hardware.py (status LED + H618 PC7 button state machine)."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from board_hardware import (  # noqa: E402
    INDICATOR_STATE_TABLE,
    ButtonRecordController,
    ButtonStateMachine,
    GpioPinReader,
    IndicatorState,
    RygLedBackend,
    StatusLedController,
    discover_status_led,
    export_indicator_state_table,
    parse_gpio_spec,
    resolve_indicator_state,
)


class FakePinReader:
    def __init__(self, initial: int = 0) -> None:
        self.level = initial
        self.active_low = False
        self.is_open = False
        self.backend_desc = 'fake:PC7'

    def open(self) -> bool:
        self.is_open = True
        return True

    def read(self) -> int:
        return self.level

    def close(self) -> None:
        self.is_open = False


class TestGpioSpec(unittest.TestCase):
    def test_parse_allwinner_pc7(self) -> None:
        spec = parse_gpio_spec('PC7')
        self.assertEqual(spec['kind'], 'allwinner')
        self.assertEqual(spec['chip_hint'], 'pio')
        self.assertEqual(spec['line'], 2 * 32 + 7)

        spec2 = parse_gpio_spec('gpio_pc7')
        self.assertEqual(spec2['line'], 71)
        self.assertEqual(spec2['chip_hint'], 'pio')

    def test_parse_r_pio_and_chip_line(self) -> None:
        spec = parse_gpio_spec('PL3')
        self.assertEqual(spec['chip_hint'], 'r_pio')
        self.assertEqual(spec['line'], 3)

        spec2 = parse_gpio_spec('gpiochip0:71')
        self.assertEqual(spec2['kind'], 'chip_line')
        self.assertEqual(spec2['chip'], 'gpiochip0')
        self.assertEqual(spec2['line'], 71)

    def test_sunxi_gpio_sw_reader(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sw = root / 'class/gpio_sw/PC7'
            sw.mkdir(parents=True)
            (sw / 'cfg').write_text('1\n')
            (sw / 'data').write_text('0\n')
            reader = GpioPinReader('PC7', active_low=False, sysfs_root=root)
            self.assertTrue(reader.open())
            self.assertEqual(reader.backend_desc, 'gpio_sw:PC7')
            self.assertEqual((sw / 'cfg').read_text().strip(), '0')
            self.assertEqual(reader.read(), 0)
            (sw / 'data').write_text('1\n')
            self.assertEqual(reader.read(), 1)
            reader.close()

    def test_sunxi_gpio_sw_active_low_reader(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sw = root / 'class/gpio_sw/PC7'
            sw.mkdir(parents=True)
            (sw / 'cfg').write_text('1\n')
            (sw / 'data').write_text('1\n')
            reader = GpioPinReader('PC7', active_low=True, sysfs_root=root)
            self.assertEqual(reader.pull, 'up')
            self.assertTrue(reader.open())
            self.assertEqual(reader.read(), 0)  # idle high -> released (0)
            (sw / 'data').write_text('0\n')
            self.assertEqual(reader.read(), 1)  # shorted to GND -> pressed (1)
            reader.close()


class TestButtonStateMachine(unittest.TestCase):
    def _press(self, fsm: ButtonStateMachine, t: float, state: str, hold_s: float = 0.08) -> tuple[float, list[str]]:
        """Simulate a clean debounced high-level press (0 -> 1 -> 0)."""
        actions: list[str] = []
        # Rise to 1
        actions.extend(fsm.step(t, 1, state))
        actions.extend(fsm.step(t + 0.05, 1, state))
        # Hold while high should never retrigger
        actions.extend(fsm.step(t + hold_s, 1, state))
        # Release back to 0
        actions.extend(fsm.step(t + hold_s + 0.01, 0, state))
        actions.extend(fsm.step(t + hold_s + 0.06, 0, state))
        return t + hold_s + 0.06, actions

    def test_debounce_rejects_glitch_and_hold_no_retrigger(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        self.assertEqual(fsm.step(0.00, 0, 'IDLE'), [])
        # 20 ms glitch must be ignored
        self.assertEqual(fsm.step(0.10, 1, 'IDLE'), [])
        self.assertEqual(fsm.step(0.12, 0, 'IDLE'), [])
        self.assertEqual(fsm.step(0.20, 0, 'IDLE'), [])
        self.assertIsNone(fsm.pending_single_deadline)

        # Long hold triggers exactly one press (after 450 ms window)
        self.assertEqual(fsm.step(1.00, 1, 'IDLE'), [])
        self.assertEqual(fsm.step(1.05, 1, 'IDLE'), [])
        self.assertIsNotNone(fsm.pending_single_deadline)
        self.assertEqual(fsm.step(1.30, 1, 'IDLE'), [])
        self.assertEqual(fsm.step(1.51, 1, 'IDLE'), ['start'])
        # Continuing to hold while recording must NOT trigger stop
        self.assertEqual(fsm.step(1.60, 1, 'RECORDING'), [])
        self.assertEqual(fsm.step(2.00, 1, 'RECORDING'), [])

    def test_single_press_starts_and_stops_recording(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        fsm.step(0.0, 0, 'IDLE')

        t, acts = self._press(fsm, 1.0, 'IDLE')
        self.assertEqual(acts, [])
        self.assertEqual(fsm.step(1.49, 0, 'IDLE'), [])
        self.assertEqual(fsm.step(1.51, 0, 'IDLE'), ['start'])

        # Single press during RECORDING immediately stops (no double-click wait)
        t2, acts2 = self._press(fsm, 3.0, 'RECORDING')
        self.assertEqual(acts2, ['stop'])
        self.assertIsNone(fsm.pending_single_deadline)

        # Single press during ARMING also stops immediately
        t3, acts3 = self._press(fsm, 5.0, 'ARMING')
        self.assertEqual(acts3, ['stop'])

    def test_double_press_delayed_5s_start(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        fsm.step(0.0, 0, 'IDLE')

        t, acts1 = self._press(fsm, 1.0, 'IDLE')
        self.assertEqual(acts1, [])
        t, acts2 = self._press(fsm, 1.25, 'IDLE')
        self.assertEqual(acts2, ['countdown_start'])
        self.assertTrue(fsm.countdown_active)

        # Still waiting at +4.9s
        self.assertEqual(fsm.step(6.20, 0, 'IDLE'), [])
        self.assertTrue(fsm.countdown_active)

        # Fires at +5.0s (press2 debounced at t=1.30 -> deadline 6.30)
        self.assertEqual(fsm.step(6.31, 0, 'IDLE'), ['start'])
        self.assertFalse(fsm.countdown_active)

    def test_extra_press_during_5s_countdown_cancels_recording(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        fsm.step(0.0, 0, 'IDLE')

        # Double press enters 5s countdown
        self._press(fsm, 1.0, 'IDLE')
        _, acts2 = self._press(fsm, 1.25, 'IDLE')
        self.assertEqual(acts2, ['countdown_start'])
        self.assertTrue(fsm.countdown_active)

        # Extra press at t=2.5s (during preparation) cancels immediately!
        _, acts3 = self._press(fsm, 2.5, 'IDLE')
        self.assertEqual(acts3, ['countdown_cancel'])
        self.assertFalse(fsm.countdown_active)
        self.assertIsNone(fsm.pending_single_deadline)

        # Past original 5s deadline -> must NOT start recording
        self.assertEqual(fsm.step(7.0, 0, 'IDLE'), [])
        self.assertEqual(fsm.step(10.0, 0, 'IDLE'), [])

    def test_triple_press_rapid_cancels_recording(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        fsm.step(0.0, 0, 'IDLE')

        self._press(fsm, 1.0, 'IDLE')
        _, a2 = self._press(fsm, 1.20, 'IDLE')
        self.assertEqual(a2, ['countdown_start'])
        _, a3 = self._press(fsm, 1.40, 'IDLE')
        self.assertEqual(a3, ['countdown_cancel'])
        self.assertFalse(fsm.countdown_active)
        self.assertEqual(fsm.step(8.0, 0, 'IDLE'), [])

    def test_external_recording_cancels_countdown(self) -> None:
        fsm = ButtonStateMachine(debounce_s=0.04, double_click_window_s=0.45, delayed_start_s=5.0)
        fsm.step(0.0, 0, 'IDLE')
        self._press(fsm, 1.0, 'IDLE')
        self._press(fsm, 1.25, 'IDLE')
        self.assertTrue(fsm.countdown_active)
        # App starts recording externally
        acts = fsm.step(2.0, 0, 'ARMING')
        self.assertEqual(acts, ['countdown_cancel'])
        self.assertFalse(fsm.countdown_active)


class TestStatusLedController(unittest.TestCase):
    def _make_fake_sysfs(self, tmp: Path, led_name: str = 'work-led') -> Path:
        led_dir = tmp / 'class/leds' / led_name
        led_dir.mkdir(parents=True)
        (led_dir / 'trigger').write_text('none [heartbeat] default-on\n')
        (led_dir / 'brightness').write_text('0\n')
        (led_dir / 'max_brightness').write_text('255\n')
        return led_dir

    def test_discover_and_patterns_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            led_dir = self._make_fake_sysfs(root, 'work-led')
            # Add noisy subsystem LED that must be ignored
            (root / 'class/leds/mmc0::').mkdir(parents=True)
            (root / 'class/leds/mmc0::/brightness').write_text('0\n')

            found = discover_status_led(root, env_led='')
            self.assertEqual(found, ('led_class', led_dir))

            led = StatusLedController(
                sysfs_root=root,
                env_led='',
                blink_s=0.06,
                fast_blink_s=0.02,
                flush_min_s=0.10,
                log=lambda _m: None,
            )
            self.assertTrue(led.available)
            self.assertEqual((led_dir / 'trigger').read_text().strip(), 'none')

            led.start()
            try:
                # INITIALIZING -> solid ON (255)
                led.set_recorder_state('INITIALIZING')
                time.sleep(0.04)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '255')

                # IDLE -> OFF (0)
                led.set_recorder_state('IDLE')
                time.sleep(0.04)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '0')

                # 5s COUNTDOWN in IDLE -> solid ON (255)
                led.set_recorder_state('IDLE', countdown=True)
                time.sleep(0.04)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '255')

                # RECORDING -> toggles between 255 and 0
                led.set_recorder_state('RECORDING')
                seen = set()
                for _ in range(15):
                    v = (led_dir / 'brightness').read_text().strip()
                    if v:
                        seen.add(v)
                    time.sleep(0.02)
                self.assertEqual(seen, {'0', '255'})

                # FLUSHING -> fast blink holds >= flush_min_s even after IDLE
                led.set_recorder_state('FLUSHING')
                led.set_recorder_state('IDLE')
                time.sleep(0.04)
                self.assertEqual(led.current_mode, StatusLedController.MODE_FAST_BLINK)
                time.sleep(0.12)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '0')

                # Error pulse -> blinks then returns to OFF
                led.pulse_error(2)
                seen_err = set()
                for _ in range(15):
                    v = (led_dir / 'brightness').read_text().strip()
                    if v:
                        seen_err.add(v)
                    time.sleep(0.015)
                self.assertEqual(seen_err, {'0', '255'})
                time.sleep(0.05)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '0')
            finally:
                led.close()

            # Original trigger restored on shutdown
            self.assertEqual((led_dir / 'trigger').read_text().strip(), 'heartbeat')

    def test_discover_h618_generic_led(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'class/leds/mmc1::').mkdir(parents=True)
            (root / 'class/leds/mmc1::/brightness').write_text('0\n')
            k2b_led = root / 'class/leds/kickpi:green:status'
            k2b_led.mkdir(parents=True)
            (k2b_led / 'brightness').write_text('0\n')
            found = discover_status_led(root, env_led='')
            self.assertEqual(found, ('led_class', k2b_led))

    def test_state_table_and_fault_priority_resolution(self) -> None:
        rows = export_indicator_state_table()
        self.assertGreaterEqual(len(rows), 20)
        # Normal workflow: Yellow (ready/countdown/arming) <-> Green (recording/flushing)
        idle_spec = resolve_indicator_state('IDLE')
        self.assertEqual(idle_spec.state, IndicatorState.IDLE_READY)
        self.assertEqual(idle_spec.ryg.phase_a, (False, False, True))  # solid Yellow
        self.assertEqual(idle_spec.ryg.half_period_s, 0.0)

        cd_spec = resolve_indicator_state('IDLE', countdown=True)
        self.assertEqual(cd_spec.state, IndicatorState.COUNTDOWN)
        self.assertEqual(cd_spec.ryg.phase_a, (False, False, True))  # blinking Yellow
        self.assertGreater(cd_spec.ryg.half_period_s, 0.0)

        rec_spec = resolve_indicator_state('RECORDING')
        self.assertEqual(rec_spec.state, IndicatorState.RECORDING)
        self.assertEqual(rec_spec.ryg.phase_a, (False, True, False))  # slow blink Green
        self.assertEqual(rec_spec.ryg.half_period_s, 0.500)

        # Blocking faults -> solid Red in IDLE
        for fault in (
            IndicatorState.FAULT_SD_MISSING,
            IndicatorState.FAULT_SD_FAT32,
            IndicatorState.FAULT_SD_FULL,
            IndicatorState.FAULT_NO_DEVICE,
            IndicatorState.FAULT_DEVICE_MISSING,
            IndicatorState.FAULT_DEVICE_INCOMPATIBLE,
            IndicatorState.FAULT_CODEC_UNAVAILABLE,
        ):
            sp = resolve_indicator_state('IDLE', faults=[fault])
            self.assertEqual(sp.state, fault)
            self.assertEqual(sp.ryg.phase_a, (True, False, False))
            self.assertEqual(sp.ryg.half_period_s, 0.0)

        # Advisory faults do NOT override Yellow ready state
        adv = resolve_indicator_state(
            'IDLE',
            faults=[IndicatorState.FAULT_BASELINE_MISSING, IndicatorState.FAULT_BUTTON_UNAVAILABLE],
        )
        self.assertEqual(adv.state, IndicatorState.IDLE_READY)

        # Critical system faults override even active RECORDING
        oh = resolve_indicator_state('RECORDING', faults=[IndicatorState.FAULT_OVERHEAT])
        self.assertEqual(oh.state, IndicatorState.FAULT_OVERHEAT)
        self.assertEqual(oh.ryg.phase_a, (True, False, False))

        # Priority: OVERHEAT > SD_MISSING > NO_DEVICE > RECORDING_ABORTED
        multi = resolve_indicator_state(
            'IDLE',
            faults=[
                IndicatorState.FAULT_RECORDING_ABORTED,
                IndicatorState.FAULT_NO_DEVICE,
                IndicatorState.FAULT_SD_MISSING,
            ],
        )
        self.assertEqual(multi.state, IndicatorState.FAULT_SD_MISSING)

    def test_dual_mono_and_ryg_backends_lockstep(self) -> None:
        class FakeOut:
            def __init__(self) -> None:
                self.value = False
                self.history: list[bool] = []
                self.backend_desc = 'fake'

            def write(self, on: bool) -> None:
                self.value = bool(on)
                self.history.append(bool(on))

            def close(self) -> None:
                self.value = False

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            led_dir = self._make_fake_sysfs(root, 'sys_led')
            r, g, y = FakeOut(), FakeOut(), FakeOut()
            ryg = RygLedBackend(channels={'red': r, 'green': g, 'yellow': y}, log=lambda _m: None)
            ctrl = StatusLedController(
                sysfs_root=root,
                env_led='sys_led',
                ryg_backend=ryg,
                blink_s=0.04,
                fast_blink_s=0.02,
                flush_min_s=0.08,
                log=lambda _m: None,
            )
            ctrl.start()
            try:
                # Healthy IDLE -> mono OFF, RYG solid Yellow
                ctrl.set_recorder_state('IDLE')
                time.sleep(0.05)
                self.assertEqual((led_dir / 'brightness').read_text().strip(), '0')
                self.assertEqual((r.value, g.value, y.value), (False, False, True))

                # SD missing -> mono OFF, RYG solid Red
                ctrl.set_recorder_state('IDLE', faults=[IndicatorState.FAULT_SD_MISSING])
                time.sleep(0.05)
                self.assertEqual((r.value, g.value, y.value), (True, False, False))

                # Healthy RECORDING -> mono blinks, RYG Green blinks (Red & Yellow stay off)
                r.history.clear(); g.history.clear(); y.history.clear()
                ctrl.set_recorder_state('RECORDING')
                time.sleep(0.14)
                self.assertIn(True, g.history)
                self.assertIn(False, g.history)
                self.assertFalse(r.value)
                self.assertFalse(y.value)
            finally:
                ctrl.close()


class TestButtonControllerIntegration(unittest.TestCase):
    def test_live_thread_double_click_then_cancel(self) -> None:
        reader = FakePinReader(0)
        state = {'s': 'IDLE'}
        events: list[str] = []
        started = threading.Event()

        def on_start() -> dict:
            events.append('start')
            state['s'] = 'RECORDING'
            started.set()
            return {'ok': True}

        def on_stop() -> dict:
            events.append('stop')
            state['s'] = 'IDLE'
            return {'ok': True}

        ctrl = ButtonRecordController(
            'PC7',
            get_state=lambda: state['s'],
            on_start=on_start,
            on_stop=on_stop,
            on_countdown_change=lambda on: events.append(f'cd:{on}'),
            debounce_s=0.02,
            double_click_window_s=0.20,
            delayed_start_s=0.25,
            poll_interval_s=0.005,
            reader=reader,
            log=lambda _m: None,
        )
        ctrl.start()
        try:
            time.sleep(0.03)
            # Double press -> enters countdown
            for _ in range(2):
                reader.level = 1
                time.sleep(0.04)
                reader.level = 0
                time.sleep(0.04)
            time.sleep(0.03)
            self.assertTrue(ctrl.countdown_active)
            # Press again during countdown -> cancels
            reader.level = 1
            time.sleep(0.04)
            reader.level = 0
            time.sleep(0.30)
            self.assertFalse(ctrl.countdown_active)
            self.assertNotIn('start', events)

            # Now double press and let countdown expire -> starts!
            for _ in range(2):
                reader.level = 1
                time.sleep(0.04)
                reader.level = 0
                time.sleep(0.04)
            self.assertTrue(started.wait(timeout=1.0))
            self.assertEqual(state['s'], 'RECORDING')

            # Single press -> stops!
            reader.level = 1
            time.sleep(0.04)
            reader.level = 0
            time.sleep(0.08)
            self.assertEqual(state['s'], 'IDLE')
            self.assertIn('stop', events)
        finally:
            ctrl.close()


if __name__ == '__main__':
    unittest.main()
