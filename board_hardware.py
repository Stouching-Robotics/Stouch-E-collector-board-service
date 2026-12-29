#!/usr/bin/env python3
"""Board status LED and physical GPIO record button controller.

LED patterns preserve the legacy ``rv_collect`` indicator language:
  - INITIALIZING / ARMING / 5s COUNTDOWN : solid ON
  - IDLE                                 : OFF
  - RECORDING                            : slow blink (500 ms ON / 500 ms OFF)
  - FLUSHING (stopping & saving)         : fast blink (80 ms ON / 80 ms OFF, >= 800 ms)
  - ERROR (no SD card / start failed)    : 2 fast pulses (80 ms), then current state

GPIO button state machine (default ``PC7`` active-high on Allwinner H618):
  - In ARMING / RECORDING                : single press -> stop recording immediately
  - In 5s delayed-start COUNTDOWN        : any press    -> cancel this recording
  - In IDLE                              : single press -> start recording immediately
                                           double press -> 5s delayed start (LED ON)
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import mmap
import os
import re
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

# Linux GPIO v1 character device ioctl constants (<linux/gpio.h>, Linux 4.8+ / 5.4 / 6.1).
_GPIO_GET_CHIPINFO_IOCTL = 0x8044B401
_GPIO_GET_LINEHANDLE_IOCTL = 0xC16CB403
_GPIOHANDLE_GET_LINE_VALUES_IOCTL = 0xC040B408
_GPIOHANDLE_SET_LINE_VALUES_IOCTL = 0xC040B409
_GPIOHANDLE_REQUEST_INPUT = 0x01
_GPIOHANDLE_REQUEST_OUTPUT = 0x02
_GPIOHANDLES_MAX = 64
_GPIO_MAX_NAME_SIZE = 32

_ALLWINNER_PIN_RE = re.compile(r'^(?:GPIO_)?P([A-Z])(\d+)$', re.IGNORECASE)
_CHIP_LINE_RE = re.compile(r'^(gpiochip\d+):(\d+)$', re.IGNORECASE)

_LED_PREFERRED_NAMES = (
    'work-led',
    'work',
    'sys_led',
    'status-led',
    'status',
    'green:status',
    'blue:status',
    'act',
    'led0',
    'user-led',
)
_LED_SKIP_PREFIXES = ('mmc', 'rfkill', 'phy', 'usb', 'input', 'kbd')


def parse_gpio_spec(spec: str) -> dict[str, object]:
    """Parse a GPIO pin specification into a structured descriptor.

    Supported formats:
      - Allwinner pin name: ``PC7``, ``gpio_pc7``, ``PL3``
      - Explicit chip/line: ``gpiochip0:71``
      - Raw sysfs / line integer: ``71``, ``179``
    """
    text = (spec or '').strip()
    if not text:
        raise ValueError('Empty GPIO pin specification')

    m = _CHIP_LINE_RE.match(text)
    if m:
        return {'kind': 'chip_line', 'chip': m.group(1), 'line': int(m.group(2)), 'raw': text}

    m = _ALLWINNER_PIN_RE.match(text)
    if m:
        bank = m.group(1).upper()
        pin = int(m.group(2))
        if 'A' <= bank <= 'I' and 0 <= pin < 32:
            offset = (ord(bank) - ord('A')) * 32 + pin
            return {'kind': 'allwinner', 'chip_hint': 'pio', 'bank': bank, 'pin': pin, 'line': offset, 'raw': text}
        if bank in ('L', 'M') and 0 <= pin < 32:
            offset = (ord(bank) - ord('L')) * 32 + pin
            return {'kind': 'allwinner', 'chip_hint': 'r_pio', 'bank': bank, 'pin': pin, 'line': offset, 'raw': text}
        raise ValueError(f'Unsupported Allwinner pin: {text}')

    if text.isdigit():
        return {'kind': 'number', 'line': int(text), 'raw': text}

    raise ValueError(f'Unsupported GPIO specification: {text}')


def _read_chip_info(chip_path: Path) -> tuple[str, str, int] | None:
    fd = -1
    try:
        fd = os.open(str(chip_path), os.O_RDONLY)
        buf = bytearray(68)
        fcntl.ioctl(fd, _GPIO_GET_CHIPINFO_IOCTL, buf, True)
        name_raw, label_raw, lines = struct.unpack('<32s32sI', buf)
        name = name_raw.split(b'\x00', 1)[0].decode('ascii', errors='replace')
        label = label_raw.split(b'\x00', 1)[0].decode('ascii', errors='replace')
        return name, label, int(lines)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _chip_matches_hint(label: str, lines: int, hint: str) -> bool:
    low = label.lower()
    if hint == 'r_pio':
        return ('r_pio' in low or 'r-pio' in low or '7022000' in low)
    # Main Allwinner pio controller: label is typically 'pio', '300b000.pinctrl', or 'sun50i-h616-pinctrl'
    if 'r_pio' in low or 'r-pio' in low or '7022000' in low:
        return False
    if low == 'pio' or '300b000' in low or 'pinctrl' in low or 'sun' in low:
        return True
    return lines >= 224


_SUNXI_H616_PIO_BASE = 0x0300B000
_SUNXI_H616_BANK_STRIDE = 0x24
_SUNXI_H616_PULL0_OFFSET = 0x1C


def _is_sun50iw9_h618() -> bool:
    """Confirm the running SoC is Allwinner H616/H618 (sun50iw9) with 0x0300B000 PIO."""
    if not Path('/sys/firmware/devicetree/base/soc@3000000/pinctrl@300b000').is_dir():
        return False
    try:
        info = Path('/sys/class/sunxi_info/sys_info').read_text(encoding='utf-8', errors='ignore').lower()
        if 'sun50iw9' in info:
            return True
    except OSError:
        pass
    try:
        compat = Path('/proc/device-tree/compatible').read_bytes().lower()
        if b'sun50i-h616' in compat or b'sun50i-h618' in compat or b'sun50iw9' in compat:
            return True
    except OSError:
        pass
    return False


def configure_sunxi_h618_pull(spec: dict[str, object], pull: str) -> bool:
    """Configure internal pull bias ('none', 'up', 'down') on Allwinner H616/H618 PIO.

    Linux 5.4 Allwinner BSP ``gpio_sw`` does not reliably update the hardware
    Px_PULL register through ``/sys/class/gpio_sw/<PIN>/pull``. Updating only
    the 2-bit field for the target pin in ``0x0300B000`` cleanly switches the
    SoC internal bias (verified via ``/sys/kernel/debug/pinctrl/.../pinconf-pins``).
    """
    pull_map = {'none': 0, 'disable': 0, 'up': 1, 'down': 2}
    code = pull_map.get((pull or '').strip().lower())
    if code is None:
        return False
    if spec.get('kind') != 'allwinner' or spec.get('chip_hint') != 'pio':
        return False
    if not _is_sun50iw9_h618():
        return False
    bank = str(spec['bank']).upper()
    pin = int(spec['pin'])
    if not ('A' <= bank <= 'I') or not (0 <= pin < 32):
        return False
    bank_idx = ord(bank) - ord('A')
    reg_off = bank_idx * _SUNXI_H616_BANK_STRIDE + _SUNXI_H616_PULL0_OFFSET + (4 if pin >= 16 else 0)
    bit_shift = (pin % 16) * 2
    fd = -1
    mm = None
    try:
        fd = os.open('/dev/mem', os.O_RDWR | os.O_SYNC)
        mm = mmap.mmap(fd, 0x1000, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=_SUNXI_H616_PIO_BASE)
        cur = struct.unpack_from('<I', mm, reg_off)[0]
        nxt = (cur & ~(0x3 << bit_shift)) | (code << bit_shift)
        if nxt != cur:
            struct.pack_into('<I', mm, reg_off, nxt)
        return True
    except OSError:
        return False
    finally:
        if mm is not None:
            try:
                mm.close()
            except Exception:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class GpioPinReader:
    """Read a Linux GPIO input line via /dev/gpiochip* (v1 ioctl) with sysfs fallback.

    Using GPIO_GET_LINEHANDLE_IOCTL + periodic polling works on both Linux 5.4
    (Allwinner H618) and Linux 6.1 (RV1126B), including pins without hardware
    EINT interrupt support such as Allwinner H618 PC7.
    """

    def __init__(
        self,
        pin_spec: str,
        *,
        active_low: bool | None = False,
        pull: str = 'auto',
        consumer: str = 'collector-btn',
        sysfs_root: Path = Path('/sys'),
    ) -> None:
        self.spec = parse_gpio_spec(pin_spec)
        self.pin_spec = pin_spec
        self._polarity_auto = active_low is None
        self.active_low = False if active_low is None else bool(active_low)
        if pull == 'auto':
            self.pull = 'none' if self._polarity_auto else ('up' if self.active_low else 'down')
        else:
            self.pull = pull
        self.consumer = consumer
        self._sysfs_root = sysfs_root
        self._line_fd: int = -1
        self._sysfs_fd: int = -1
        self._sysfs_value_path: Path | None = None
        self._sysfs_exported_num: int | None = None
        self._backend: str = ''
        self._pull_applied: str = ''

    @property
    def is_open(self) -> bool:
        return self._line_fd >= 0 or self._sysfs_fd >= 0 or self._sysfs_value_path is not None

    @property
    def backend_desc(self) -> str:
        return self._backend or 'closed'

    def _find_gpiochip(self) -> tuple[Path, int] | None:
        kind = self.spec['kind']
        line = int(self.spec['line'])

        if kind == 'chip_line':
            p = Path('/dev') / str(self.spec['chip'])
            if p.exists():
                return p, line
            return None

        chips = sorted(Path('/dev').glob('gpiochip*'), key=lambda p: p.name)
        if kind == 'allwinner':
            hint = str(self.spec['chip_hint'])
            for chip in chips:
                info = _read_chip_info(chip)
                if info is None:
                    continue
                _name, label, lines = info
                if line < lines and _chip_matches_hint(label, lines, hint):
                    return chip, line
            # Fallback: first chip with enough lines (usually gpiochip0 on H618)
            for chip in chips:
                info = _read_chip_info(chip)
                if info is not None and line < info[2]:
                    return chip, line
            return None

        # Numeric spec: try resolving via /sys/class/gpio/gpiochip* ranges first
        sys_chips = sorted(Path('/sys/class/gpio').glob('gpiochip*'))
        for sc in sys_chips:
            try:
                base = int((sc / 'base').read_text().strip())
                ngpio = int((sc / 'ngpio').read_text().strip())
            except (OSError, ValueError):
                continue
            if base <= line < base + ngpio:
                label = ''
                try:
                    label = (sc / 'label').read_text().strip()
                except OSError:
                    pass
                offset = line - base
                for chip in chips:
                    info = _read_chip_info(chip)
                    if info is not None and info[1] == label and offset < info[2]:
                        return chip, offset
        for chip in chips:
            info = _read_chip_info(chip)
            if info is not None and line < info[2]:
                return chip, line
        return None

    def _open_chardev(self) -> bool:
        found = self._find_gpiochip()
        if found is None:
            return False
        chip_path, offset = found
        chip_fd = -1
        try:
            chip_fd = os.open(str(chip_path), os.O_RDONLY)
            lineoffsets = [0] * _GPIOHANDLES_MAX
            lineoffsets[0] = offset
            default_values = [0] * _GPIOHANDLES_MAX
            consumer_bytes = self.consumer.encode('ascii', errors='ignore')[:_GPIO_MAX_NAME_SIZE - 1]
            req = bytearray(struct.pack(
                '<64II64B32sIi',
                *lineoffsets,
                _GPIOHANDLE_REQUEST_INPUT,
                *default_values,
                consumer_bytes,
                1,
                0,
            ))
            fcntl.ioctl(chip_fd, _GPIO_GET_LINEHANDLE_IOCTL, req, True)
            line_fd = struct.unpack_from('<i', req, 360)[0]
            if line_fd < 0:
                return False
            self._line_fd = line_fd
            self._backend = f'{chip_path.name}:line{offset}'
            return True
        except OSError:
            return False
        finally:
            if chip_fd >= 0:
                try:
                    os.close(chip_fd)
                except OSError:
                    pass

    def _resolve_sysfs_num(self) -> int | None:
        kind = self.spec['kind']
        line = int(self.spec['line'])
        if kind == 'number':
            return line
        sys_chips = sorted(Path('/sys/class/gpio').glob('gpiochip*'))
        if kind == 'allwinner':
            hint = str(self.spec['chip_hint'])
            for sc in sys_chips:
                try:
                    base = int((sc / 'base').read_text().strip())
                    ngpio = int((sc / 'ngpio').read_text().strip())
                    label = (sc / 'label').read_text().strip()
                except (OSError, ValueError):
                    continue
                if line < ngpio and _chip_matches_hint(label, ngpio, hint):
                    return base + line
            return line
        return None

    def _open_sysfs(self) -> bool:
        num = self._resolve_sysfs_num()
        if num is None:
            return False
        gpio_dir = Path(f'/sys/class/gpio/gpio{num}')
        exported_here = False
        try:
            if not gpio_dir.exists():
                Path('/sys/class/gpio/export').write_text(f'{num}\n')
                exported_here = True
            direction = gpio_dir / 'direction'
            if direction.exists():
                direction.write_text('in\n')
            val_path = gpio_dir / 'value'
            _ = val_path.read_text().strip()
            self._sysfs_fd = os.open(str(val_path), os.O_RDONLY)
            self._sysfs_value_path = val_path
            self._sysfs_exported_num = num if exported_here else None
            self._backend = f'sysfs:gpio{num}'
            return True
        except OSError:
            if exported_here:
                try:
                    Path('/sys/class/gpio/unexport').write_text(f'{num}\n')
                except OSError:
                    pass
            return False

    def _open_sunxi_gpio_sw(self) -> bool:
        """Use Allwinner BSP /sys/class/gpio_sw/<PIN> when the kernel driver owns the pin."""
        if self.spec.get('kind') != 'allwinner':
            return False
        pin_name = f"P{self.spec['bank']}{self.spec['pin']}"
        sw_dir = self._sysfs_root / 'class/gpio_sw' / pin_name
        data_path = sw_dir / 'data'
        if not data_path.exists():
            return False
        try:
            cfg_path = sw_dir / 'cfg'
            if cfg_path.exists():
                # In Allwinner gpio_sw, cfg=0 configures the pin as INPUT.
                cfg_path.write_text('0\n')
            _ = data_path.read_text().strip()
            self._sysfs_fd = os.open(str(data_path), os.O_RDONLY)
            self._sysfs_value_path = data_path
            self._sysfs_exported_num = None
            self._backend = f'gpio_sw:{pin_name}'
            return True
        except OSError:
            return False

    def _apply_pull(self) -> None:
        if self.pull in ('down', 'up', 'none') and configure_sunxi_h618_pull(self.spec, self.pull):
            self._pull_applied = self.pull
            time.sleep(0.01)

    def _detect_auto_polarity(self) -> None:
        """Sample idle raw level (legacy rv_collect behavior): idle HIGH -> active-low, idle LOW -> active-high."""
        if not self._polarity_auto:
            return
        samples: list[int] = []
        for idx in range(5):
            raw = self._read_raw()
            if raw is not None:
                samples.append(raw)
            if idx < 4:
                time.sleep(0.015)
        if samples and len(set(samples)) == 1:
            self.active_low = (samples[-1] == 1)
        elif samples:
            # Pin moved while opening (e.g. button held); default to active-high on pull-down pins.
            self.active_low = False

    def open(self) -> bool:
        self.close()
        if self._open_sunxi_gpio_sw():
            self._apply_pull()
            self._detect_auto_polarity()
            return True
        if self._open_chardev():
            self._apply_pull()
            self._detect_auto_polarity()
            return True
        if self._open_sysfs():
            self._apply_pull()
            self._detect_auto_polarity()
            return True
        return False

    def _read_raw(self) -> int | None:
        raw: int | None = None
        if self._line_fd >= 0:
            try:
                data = bytearray(_GPIOHANDLES_MAX)
                fcntl.ioctl(self._line_fd, _GPIOHANDLE_GET_LINE_VALUES_IOCTL, data, True)
                raw = 1 if data[0] else 0
            except OSError:
                self.close()
                return None
        elif self._sysfs_fd >= 0:
            try:
                raw_bytes = os.pread(self._sysfs_fd, 8, 0).strip()
                raw = 1 if raw_bytes == b'1' else 0
            except OSError:
                self.close()
                return None
        elif self._sysfs_value_path is not None:
            try:
                txt = self._sysfs_value_path.read_text().strip()
                raw = 1 if txt == '1' else 0
            except OSError:
                self.close()
                return None
        return raw

    def read(self) -> int | None:
        raw = self._read_raw()
        if raw is None:
            return None
        return (0 if raw else 1) if self.active_low else raw

    def close(self) -> None:
        if self._line_fd >= 0:
            try:
                os.close(self._line_fd)
            except OSError:
                pass
            self._line_fd = -1
        if self._sysfs_fd >= 0:
            try:
                os.close(self._sysfs_fd)
            except OSError:
                pass
            self._sysfs_fd = -1
        if self._sysfs_exported_num is not None:
            try:
                Path('/sys/class/gpio/unexport').write_text(f'{self._sysfs_exported_num}\n')
            except OSError:
                pass
            self._sysfs_exported_num = None
        self._sysfs_value_path = None
        self._backend = ''


class IndicatorState:
    """Unified logical indicator states shared by the onboard mono LED and the R/G/Y 3-color lamp."""

    # Normal lifecycle states (Yellow <-> Green transitions when healthy)
    INITIALIZING = 'initializing'
    IDLE_READY = 'idle_ready'
    COUNTDOWN = 'countdown'
    ARMING = 'arming'
    RECORDING = 'recording'
    FLUSHING = 'flushing'

    # System / thermal / resource faults (active even during recording)
    FAULT_OVERHEAT = 'fault_overheat'
    FAULT_LOW_MEMORY = 'fault_low_memory'

    # Storage blocking faults (prevent recording -> solid Red)
    FAULT_SD_MISSING = 'fault_sd_missing'
    FAULT_SD_FAT32 = 'fault_sd_fat32'
    FAULT_SD_READONLY = 'fault_sd_readonly'
    FAULT_SD_FULL = 'fault_sd_full'

    # Sensor / firmware / hardware codec blocking faults (prevent recording -> solid Red)
    FAULT_NO_DEVICE = 'fault_no_device'
    FAULT_DEVICE_MISSING = 'fault_device_missing'
    FAULT_DEVICE_INCOMPATIBLE = 'fault_device_incompatible'
    FAULT_CODEC_UNAVAILABLE = 'fault_codec_unavailable'

    # Recording / flush failure events (sticky Red slow-blink after initial fast pulses)
    FAULT_RECORDING_ABORTED = 'fault_recording_aborted'
    FAULT_FLUSH_FAILED = 'fault_flush_failed'
    FAULT_START_FAILED = 'fault_start_failed'

    # Non-blocking advisory faults (reported in status.json diagnostics; do not override Yellow/Green)
    FAULT_BASELINE_MISSING = 'fault_baseline_missing'
    FAULT_BUTTON_UNAVAILABLE = 'fault_button_unavailable'


@dataclass(frozen=True)
class MonoPattern:
    """Onboard single-color LED pattern (OFF / ON / BLINK / FAST_BLINK)."""

    mode: str
    half_period_s: float = 0.0


@dataclass(frozen=True)
class RygPattern:
    """Red / Green / Yellow 3-color lamp pattern.

    ``phase_a`` and ``phase_b`` are ``(red, green, yellow)`` boolean tuples.
    When ``half_period_s <= 0``, the lamp holds ``phase_a`` steadily.
    When ``half_period_s > 0``, the lamp alternates between ``phase_a`` and ``phase_b``.
    """

    phase_a: tuple[bool, bool, bool]
    phase_b: tuple[bool, bool, bool] = (False, False, False)
    half_period_s: float = 0.0
    label: str = ''


@dataclass(frozen=True)
class IndicatorSpec:
    """One declarative row of the unified collector indicator state table."""

    state: str
    category: str       # 'normal' | 'fault_system' | 'fault_blocking' | 'fault_event' | 'fault_advisory'
    priority: int       # higher wins when multiple faults/states coexist
    overrides_recording: bool
    description: str
    mono: MonoPattern
    ryg: RygPattern


_OFF3 = (False, False, False)
_RED = (True, False, False)
_GRN = (False, True, False)
_YLW = (False, False, True)

# Unified State & Fault Table: single source of truth for BOTH onboard mono LED and R/G/Y 3-color lamp.
# Simplified 6 visual R/G/Y patterns (at most 2 modes per color) while keeping full per-fault diagnostic codes:
#   - Yellow solid         : idle_ready (healthy standby)
#   - Yellow blink (250ms) : initializing / countdown / arming (preparing)
#   - Green slow (500ms)   : recording
#   - Green fast (80ms)    : flushing (saving, do not unplug)
#   - Red solid            : blocking hardware/storage/device faults (cannot record)
#   - Red fast (150ms)     : critical system alerts (overheat/low-mem, override recording) or record/flush failures
INDICATOR_STATE_TABLE: dict[str, IndicatorSpec] = {
    # --- Tier A: System critical alerts (override even RECORDING -> Red fast blink) ---
    IndicatorState.FAULT_OVERHEAT: IndicatorSpec(
        state=IndicatorState.FAULT_OVERHEAT,
        category='fault_system',
        priority=100,
        overrides_recording=True,
        description='板卡过温告警（SoC 温度 >= 90°C）',
        mono=MonoPattern('FAST_BLINK', 0.080),
        ryg=RygPattern(_RED, _OFF3, 0.150, '红灯快闪(150ms)'),
    ),
    IndicatorState.FAULT_LOW_MEMORY: IndicatorSpec(
        state=IndicatorState.FAULT_LOW_MEMORY,
        category='fault_system',
        priority=95,
        overrides_recording=True,
        description='系统可用内存告急（MemAvailable < 100 MB）',
        mono=MonoPattern('FAST_BLINK', 0.080),
        ryg=RygPattern(_RED, _OFF3, 0.150, '红灯快闪(150ms)'),
    ),

    # --- Tier B: Storage blocking faults (cannot record -> solid Red) ---
    IndicatorState.FAULT_SD_MISSING: IndicatorSpec(
        state=IndicatorState.FAULT_SD_MISSING,
        category='fault_blocking',
        priority=85,
        overrides_recording=False,
        description='SD 卡未插入或未挂载（/mnt/sdcard）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_SD_FAT32: IndicatorSpec(
        state=IndicatorState.FAULT_SD_FAT32,
        category='fault_blocking',
        priority=84,
        overrides_recording=False,
        description='SD 卡为 FAT32 禁录格式（需格式化为 exFAT）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_SD_READONLY: IndicatorSpec(
        state=IndicatorState.FAULT_SD_READONLY,
        category='fault_blocking',
        priority=83,
        overrides_recording=True,
        description='SD 卡异常只读或中途掉盘',
        mono=MonoPattern('FAST_BLINK', 0.080),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_SD_FULL: IndicatorSpec(
        state=IndicatorState.FAULT_SD_FULL,
        category='fault_blocking',
        priority=82,
        overrides_recording=False,
        description='SD 卡剩余空间不足（< 512 MB）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),

    # --- Tier C: Sensor / firmware / hardware codec blocking faults (-> solid Red) ---
    IndicatorState.FAULT_NO_DEVICE: IndicatorSpec(
        state=IndicatorState.FAULT_NO_DEVICE,
        category='fault_blocking',
        priority=78,
        overrides_recording=False,
        description='未检测到任何可采集传感器',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_DEVICE_MISSING: IndicatorSpec(
        state=IndicatorState.FAULT_DEVICE_MISSING,
        category='fault_blocking',
        priority=76,
        overrides_recording=False,
        description='当前所选模式/勾选列表缺少必需设备或设备掉线',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_DEVICE_INCOMPATIBLE: IndicatorSpec(
        state=IndicatorState.FAULT_DEVICE_INCOMPATIBLE,
        category='fault_blocking',
        priority=74,
        overrides_recording=False,
        description='外接设备固件版本不兼容被拦截',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),
    IndicatorState.FAULT_CODEC_UNAVAILABLE: IndicatorSpec(
        state=IndicatorState.FAULT_CODEC_UNAVAILABLE,
        category='fault_blocking',
        priority=72,
        overrides_recording=False,
        description='板卡硬件编码器不可用（CedarVE / MPP 异常）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _RED, 0.0, '红灯常亮'),
    ),

    # --- Tier D: Recording / flush failure events (Red fast blink until next start) ---
    IndicatorState.FAULT_RECORDING_ABORTED: IndicatorSpec(
        state=IndicatorState.FAULT_RECORDING_ABORTED,
        category='fault_event',
        priority=65,
        overrides_recording=False,
        description='录制异常中断（断流 / 子进程异常 / 写盘报错）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _OFF3, 0.150, '红灯快闪(150ms,直到下次开录清除)'),
    ),
    IndicatorState.FAULT_FLUSH_FAILED: IndicatorSpec(
        state=IndicatorState.FAULT_FLUSH_FAILED,
        category='fault_event',
        priority=64,
        overrides_recording=False,
        description='停录保存落盘/manifest 写入失败（数据留在 .pending）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _OFF3, 0.150, '红灯快闪(150ms,直到下次开录清除)'),
    ),
    IndicatorState.FAULT_START_FAILED: IndicatorSpec(
        state=IndicatorState.FAULT_START_FAILED,
        category='fault_event',
        priority=62,
        overrides_recording=False,
        description='启动录制失败（相机/串口打开超时或被占用）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_RED, _OFF3, 0.150, '红灯快闪(150ms)'),
    ),

    # --- Normal lifecycle states (Yellow <-> Green transitions when healthy) ---
    IndicatorState.FLUSHING: IndicatorSpec(
        state=IndicatorState.FLUSHING,
        category='normal',
        priority=50,
        overrides_recording=False,
        description='停止录制，正在落盘保存收尾',
        mono=MonoPattern('FAST_BLINK', 0.080),
        ryg=RygPattern(_GRN, _OFF3, 0.080, '绿灯快闪(80ms,>=800ms)'),
    ),
    IndicatorState.RECORDING: IndicatorSpec(
        state=IndicatorState.RECORDING,
        category='normal',
        priority=45,
        overrides_recording=False,
        description='正在正常录制',
        mono=MonoPattern('BLINK', 0.500),
        ryg=RygPattern(_GRN, _OFF3, 0.500, '绿灯慢闪(500ms)'),
    ),
    IndicatorState.ARMING: IndicatorSpec(
        state=IndicatorState.ARMING,
        category='normal',
        priority=40,
        overrides_recording=False,
        description='正在打开设备准备起流',
        mono=MonoPattern('ON', 0.0),
        ryg=RygPattern(_YLW, _OFF3, 0.250, '蓝灯闪烁(250ms)'),
    ),
    IndicatorState.COUNTDOWN: IndicatorSpec(
        state=IndicatorState.COUNTDOWN,
        category='normal',
        priority=35,
        overrides_recording=False,
        description='按键双击进入 5 秒延迟准备中（再按取消）',
        mono=MonoPattern('ON', 0.0),
        ryg=RygPattern(_YLW, _OFF3, 0.250, '蓝灯闪烁(250ms)'),
    ),
    IndicatorState.INITIALIZING: IndicatorSpec(
        state=IndicatorState.INITIALIZING,
        category='normal',
        priority=30,
        overrides_recording=False,
        description='开机初始化与硬件预热中',
        mono=MonoPattern('ON', 0.0),
        ryg=RygPattern(_YLW, _OFF3, 0.250, '蓝灯闪烁(250ms)'),
    ),
    IndicatorState.IDLE_READY: IndicatorSpec(
        state=IndicatorState.IDLE_READY,
        category='normal',
        priority=10,
        overrides_recording=False,
        description='无任何异常、待机准备阶段',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_YLW, _YLW, 0.0, '蓝灯常亮'),
    ),

    # --- Tier E: Non-blocking advisories (exposed in status.json faults, keep Yellow/Green) ---
    IndicatorState.FAULT_BASELINE_MISSING: IndicatorSpec(
        state=IndicatorState.FAULT_BASELINE_MISSING,
        category='fault_advisory',
        priority=5,
        overrides_recording=False,
        description='手套/指套尚未标定零点（非阻断提示）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_YLW, _YLW, 0.0, '不抢占灯效(仅状态上报)'),
    ),
    IndicatorState.FAULT_BUTTON_UNAVAILABLE: IndicatorSpec(
        state=IndicatorState.FAULT_BUTTON_UNAVAILABLE,
        category='fault_advisory',
        priority=4,
        overrides_recording=False,
        description='物理按键 GPIO 不可用（不影响蓝牙控制）',
        mono=MonoPattern('OFF', 0.0),
        ryg=RygPattern(_YLW, _YLW, 0.0, '不抢占灯效(仅状态上报)'),
    ),
}


def resolve_indicator_state(
    recorder_state: str,
    *,
    countdown: bool = False,
    faults: Iterable[str] = (),
) -> IndicatorSpec:
    """Resolve the active indicator state from recorder lifecycle state + active fault codes."""
    st = (recorder_state or '').upper()
    active_faults = [f for f in faults if f in INDICATOR_STATE_TABLE]

    if st == 'INITIALIZING':
        base_key = IndicatorState.INITIALIZING
    elif st == 'FLUSHING':
        base_key = IndicatorState.FLUSHING
    elif st == 'RECORDING':
        base_key = IndicatorState.RECORDING
    elif st == 'ARMING':
        base_key = IndicatorState.ARMING
    elif countdown:
        base_key = IndicatorState.COUNTDOWN
    else:
        base_key = IndicatorState.IDLE_READY

    # During INITIALIZING, keep boot-up yellow slow blink unless hardware already flagged critical overheat.
    in_active_recording = st in ('RECORDING', 'FLUSHING', 'ARMING')
    candidates: list[IndicatorSpec] = [INDICATOR_STATE_TABLE[base_key]]
    for f in active_faults:
        spec = INDICATOR_STATE_TABLE[f]
        if spec.category == 'fault_advisory':
            continue
        if in_active_recording and not spec.overrides_recording:
            continue
        if st == 'INITIALIZING' and not spec.overrides_recording:
            continue
        candidates.append(spec)
    candidates.sort(key=lambda s: s.priority, reverse=True)
    return candidates[0]


def export_indicator_state_table() -> list[dict[str, object]]:
    """Export the state table as JSON-serializable rows sorted by priority."""
    rows = []
    for spec in sorted(INDICATOR_STATE_TABLE.values(), key=lambda s: s.priority, reverse=True):
        rows.append({
            'state': spec.state,
            'category': spec.category,
            'priority': spec.priority,
            'overrides_recording': spec.overrides_recording,
            'description': spec.description,
            'mono_mode': spec.mono.mode,
            'mono_half_period_ms': int(round(spec.mono.half_period_s * 1000)),
            'ryg_label': spec.ryg.label,
            'ryg_phase_a': {'r': spec.ryg.phase_a[0], 'g': spec.ryg.phase_a[1], 'y': spec.ryg.phase_a[2]},
            'ryg_phase_b': {'r': spec.ryg.phase_b[0], 'g': spec.ryg.phase_b[1], 'y': spec.ryg.phase_b[2]},
            'ryg_half_period_ms': int(round(spec.ryg.half_period_s * 1000)),
        })
    return rows


class GpioOutputChannel:
    """Single digital output channel for an LED (supports /sys/class/leds, gpio_sw, chardev, sysfs)."""

    def __init__(
        self,
        spec: str,
        *,
        active_low: bool = False,
        consumer: str = 'collector-led',
        sysfs_root: Path = Path('/sys'),
    ) -> None:
        self.raw_spec = (spec or '').strip()
        self.active_low = bool(active_low)
        self.consumer = consumer
        self._sysfs_root = sysfs_root
        self._line_fd: int = -1
        self._led_brightness: Path | None = None
        self._led_max: int = 1
        self._led_prev_trigger: str | None = None
        self._sysfs_value: Path | None = None
        self._sysfs_exported_num: int | None = None
        self._last_on: bool | None = None
        self._backend: str = ''

    @property
    def is_open(self) -> bool:
        return self._line_fd >= 0 or self._led_brightness is not None or self._sysfs_value is not None

    @property
    def backend_desc(self) -> str:
        return self._backend or 'closed'

    def _open_led_class(self) -> bool:
        s = self.raw_spec
        if s.startswith('/'):
            cand = Path(s)
        elif s.startswith('led:'):
            cand = self._sysfs_root / 'class/leds' / s[4:]
        else:
            cand = self._sysfs_root / 'class/leds' / s
        if not (cand / 'brightness').exists():
            return False
        try:
            trig = cand / 'trigger'
            if trig.exists():
                for tok in trig.read_text().split():
                    if tok.startswith('[') and tok.endswith(']'):
                        self._led_prev_trigger = tok[1:-1]
                        break
                try:
                    trig.write_text('none\n')
                except OSError:
                    pass
            try:
                self._led_max = max(1, int((cand / 'max_brightness').read_text().strip()))
            except (OSError, ValueError):
                self._led_max = 1
            self._led_brightness = cand / 'brightness'
            self._backend = f'led_class:{cand.name}'
            return True
        except OSError:
            return False

    def _open_sunxi_gpio_sw(self, parsed: dict[str, object]) -> bool:
        if parsed.get('kind') != 'allwinner':
            return False
        pin_name = f"P{parsed['bank']}{parsed['pin']}"
        sw_dir = self._sysfs_root / 'class/gpio_sw' / pin_name
        data_path = sw_dir / 'data'
        if not data_path.exists():
            return False
        try:
            cfg_path = sw_dir / 'cfg'
            if cfg_path.exists():
                # In Allwinner gpio_sw, cfg=1 configures the pin as OUTPUT.
                cfg_path.write_text('1\n')
            self._sysfs_value = data_path
            self._backend = f'gpio_sw:{pin_name}'
            return True
        except OSError:
            return False

    def _open_chardev(self, parsed: dict[str, object]) -> bool:
        helper = GpioPinReader(self.raw_spec, active_low=self.active_low, pull='none', sysfs_root=self._sysfs_root)
        found = helper._find_gpiochip()
        if found is None:
            return False
        chip_path, offset = found
        chip_fd = -1
        try:
            chip_fd = os.open(str(chip_path), os.O_RDONLY)
            lineoffsets = [0] * _GPIOHANDLES_MAX
            lineoffsets[0] = offset
            default_values = [0] * _GPIOHANDLES_MAX
            default_values[0] = 1 if self.active_low else 0
            consumer_bytes = self.consumer.encode('ascii', errors='ignore')[:_GPIO_MAX_NAME_SIZE - 1]
            req = bytearray(struct.pack(
                '<64II64B32sIi',
                *lineoffsets,
                _GPIOHANDLE_REQUEST_OUTPUT,
                *default_values,
                consumer_bytes,
                1,
                0,
            ))
            fcntl.ioctl(chip_fd, _GPIO_GET_LINEHANDLE_IOCTL, req, True)
            line_fd = struct.unpack_from('<i', req, 360)[0]
            if line_fd < 0:
                return False
            self._line_fd = line_fd
            self._backend = f'{chip_path.name}:line{offset}'
            return True
        except OSError:
            return False
        finally:
            if chip_fd >= 0:
                try:
                    os.close(chip_fd)
                except OSError:
                    pass

    def _open_sysfs(self, parsed: dict[str, object]) -> bool:
        helper = GpioPinReader(self.raw_spec, active_low=self.active_low, pull='none', sysfs_root=self._sysfs_root)
        num = helper._resolve_sysfs_num()
        if num is None:
            return False
        gpio_dir = self._sysfs_root / f'class/gpio/gpio{num}'
        exported_here = False
        try:
            if not gpio_dir.exists():
                (self._sysfs_root / 'class/gpio/export').write_text(f'{num}\n')
                exported_here = True
            direction = gpio_dir / 'direction'
            if direction.exists():
                direction.write_text('out\n')
            self._sysfs_value = gpio_dir / 'value'
            self._sysfs_exported_num = num if exported_here else None
            self._backend = f'sysfs:gpio{num}'
            return True
        except OSError:
            if exported_here:
                try:
                    (self._sysfs_root / 'class/gpio/unexport').write_text(f'{num}\n')
                except OSError:
                    pass
            return False

    def open(self) -> bool:
        self.close()
        if not self.raw_spec:
            return False
        if self._open_led_class():
            self.write(False)
            return True
        try:
            parsed = parse_gpio_spec(self.raw_spec)
        except ValueError:
            return False
        if self._open_sunxi_gpio_sw(parsed) or self._open_chardev(parsed) or self._open_sysfs(parsed):
            self.write(False)
            return True
        return False

    def write(self, on: bool) -> None:
        if not self.is_open or self._last_on is on:
            return
        level = (0 if on else 1) if self.active_low else (1 if on else 0)
        try:
            if self._led_brightness is not None:
                val = self._led_max if level else 0
                self._led_brightness.write_text(f'{val}\n')
            elif self._line_fd >= 0:
                data = bytearray(_GPIOHANDLES_MAX)
                data[0] = level
                fcntl.ioctl(self._line_fd, _GPIOHANDLE_SET_LINE_VALUES_IOCTL, data, True)
            elif self._sysfs_value is not None:
                self._sysfs_value.write_text(f'{level}\n')
            self._last_on = on
        except OSError:
            pass

    def close(self) -> None:
        if self.is_open:
            self.write(False)
        if self._line_fd >= 0:
            try:
                os.close(self._line_fd)
            except OSError:
                pass
            self._line_fd = -1
        if self._led_brightness is not None and self._led_prev_trigger:
            try:
                (self._led_brightness.parent / 'trigger').write_text(f'{self._led_prev_trigger}\n')
            except OSError:
                pass
        if self._sysfs_exported_num is not None:
            try:
                (self._sysfs_root / 'class/gpio/unexport').write_text(f'{self._sysfs_exported_num}\n')
            except OSError:
                pass
            self._sysfs_exported_num = None
        self._led_brightness = None
        self._led_prev_trigger = None
        self._sysfs_value = None
        self._last_on = None
        self._backend = ''


class RygLedBackend:
    """Drives an external Red / Green / Yellow 3-color indicator lamp."""

    def __init__(
        self,
        *,
        red_spec: str | None = None,
        green_spec: str | None = None,
        yellow_spec: str | None = None,
        active_low: bool | None = None,
        sysfs_root: Path = Path('/sys'),
        channels: dict[str, object] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._log = log or (lambda msg: print(f'[board_ryg] {msg}', flush=True))
        if active_low is None:
            raw_al = os.environ.get('COLLECTOR_RYG_ACTIVE_LOW', '').strip().lower()
            active_low = raw_al in ('1', 'true', 'yes', 'on')
        self.active_low = bool(active_low)

        if channels is not None:
            self._channels = dict(channels)
        else:
            blue_env = (
                os.environ.get('COLLECTOR_RYG_BLUE_GPIO', '').strip()
                or os.environ.get('COLLECTOR_RGB_BLUE_GPIO', '').strip()
                or os.environ.get('COLLECTOR_RYG_YELLOW_GPIO', '').strip()
            )
            specs = {
                'red': (red_spec if red_spec is not None else os.environ.get('COLLECTOR_RYG_RED_GPIO', '')).strip(),
                'green': (green_spec if green_spec is not None else os.environ.get('COLLECTOR_RYG_GREEN_GPIO', '')).strip(),
                'yellow': (yellow_spec if yellow_spec is not None else blue_env).strip(),
            }
            self._channels = {}
            for color, spec in specs.items():
                if not spec or spec.lower() in ('0', 'off', 'none', 'disabled'):
                    continue
                ch_label = 'blue' if color == 'yellow' else color
                ch = GpioOutputChannel(spec, active_low=self.active_low, consumer=f'collector-{ch_label}', sysfs_root=sysfs_root)
                if ch.open():
                    self._channels[color] = ch
                else:
                    self._log(f'failed to open {ch_label} channel ({spec})')
            if self._channels:
                desc = ', '.join(
                    f'{"blue" if k == "yellow" else k}={v.backend_desc}'
                    for k, v in self._channels.items()
                )
                self._log(f'attached R/G/B lamp ({desc}, active_{"low" if self.active_low else "high"})')

    @property
    def available(self) -> bool:
        return bool(self._channels)

    @property
    def target_desc(self) -> str:
        if not self._channels:
            return 'unconfigured'
        return ','.join(f'{k}:{getattr(v, "backend_desc", "custom")}' for k, v in self._channels.items())

    def write(self, rgb_tuple: tuple[bool, bool, bool]) -> None:
        r, g, y = rgb_tuple
        for color, val in (('red', r), ('green', g), ('yellow', y)):
            ch = self._channels.get(color)
            if ch is not None:
                ch.write(bool(val))

    def close(self) -> None:
        for ch in self._channels.values():
            try:
                ch.close()
            except Exception:
                pass
        self._channels.clear()


def discover_status_led(
    sysfs_root: Path = Path('/sys'),
    *,
    env_led: str | None = None,
    env_gpio: str | None = None,
) -> tuple[str, Path] | None:
    """Locate the board's status LED under /sys/class/leds (or fallback sysfs GPIO)."""
    led_spec = (env_led if env_led is not None else os.environ.get('COLLECTOR_STATUS_LED', '')).strip()
    if led_spec.lower() in ('0', 'off', 'none', 'false', 'disabled'):
        return None

    leds_dir = sysfs_root / 'class/leds'
    if led_spec:
        cand = Path(led_spec) if led_spec.startswith('/') else (leds_dir / led_spec)
        if (cand / 'brightness').exists():
            return ('led_class', cand)

    if leds_dir.is_dir():
        for name in _LED_PREFERRED_NAMES:
            cand = leds_dir / name
            if (cand / 'brightness').exists():
                return ('led_class', cand)

        # Fallback scan: pick first user/status LED while skipping kernel subsystem LEDs.
        candidates: list[tuple[int, str, Path]] = []
        for entry in sorted(leds_dir.iterdir(), key=lambda p: p.name):
            name = entry.name.lower()
            if any(name.startswith(p) for p in _LED_SKIP_PREFIXES):
                continue
            if not (entry / 'brightness').exists():
                continue
            priority = 50
            if any(k in name for k in ('work', 'status', 'act', 'user', 'sys')):
                priority = 10
            elif any(k in name for k in ('green', 'blue')):
                priority = 20
            elif 'pwr' in name or 'power' in name:
                priority = 40
            candidates.append((priority, entry.name, entry))
        if candidates:
            candidates.sort()
            return ('led_class', candidates[0][2])

    gpio_spec = (env_gpio if env_gpio is not None else os.environ.get('COLLECTOR_STATUS_LED_GPIO', '')).strip()
    if gpio_spec.isdigit():
        val = sysfs_root / f'class/gpio/gpio{gpio_spec}/value'
        if val.exists():
            return ('sysfs_gpio', val)

    # Legacy RV1126B fallback when leds-gpio was unbound and gpio23 exported.
    gpio23 = sysfs_root / 'class/gpio/gpio23/value'
    if gpio23.exists():
        return ('sysfs_gpio', gpio23)
    return None


class StatusLedController:
    """Drives both the onboard single-color LED and optional Red/Green/Yellow 3-color lamp
    from the unified ``INDICATOR_STATE_TABLE``.
    """

    MODE_OFF = 'OFF'
    MODE_ON = 'ON'
    MODE_BLINK = 'BLINK'           # 500 ms ON / 500 ms OFF (1 s period)
    MODE_FAST_BLINK = 'FAST_BLINK' # 80 ms ON / 80 ms OFF

    def __init__(
        self,
        *,
        sysfs_root: Path = Path('/sys'),
        env_led: str | None = None,
        env_gpio: str | None = None,
        ryg_backend: RygLedBackend | None = None,
        blink_s: float = 0.500,
        fast_blink_s: float = 0.080,
        flush_min_s: float = 0.800,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._sysfs_root = sysfs_root
        self._env_led = env_led
        self._env_gpio = env_gpio
        self._blink_s = max(0.05, float(blink_s))
        self._fast_blink_s = max(0.02, float(fast_blink_s))
        self._flush_min_s = max(0.0, float(flush_min_s))
        self._log = log or (lambda msg: print(f'[board_led] {msg}', flush=True))

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self._thread: threading.Thread | None = None
        self._update_id = 0

        self._backend: str = ''
        self._target: Path | None = None
        self._max_brightness: int = 1
        self._prev_trigger: str | None = None
        self._last_written: int | None = None

        self.ryg = ryg_backend if ryg_backend is not None else RygLedBackend(sysfs_root=sysfs_root, log=self._log)

        self._spec: IndicatorSpec = INDICATOR_STATE_TABLE[IndicatorState.INITIALIZING]
        self._active_faults: tuple[str, ...] = ()
        self._recorder_state: str = 'INITIALIZING'
        self._countdown: bool = False
        self._state_mode: str = self.MODE_ON
        self._flush_hold_until: float = 0.0
        self._pulse_toggles_left: int = 0
        self._mono_phase_on: bool = False
        self._mono_next_toggle: float = 0.0
        self._ryg_phase_a: bool = True
        self._ryg_next_toggle: float = 0.0

        self._attach()

    @property
    def available(self) -> bool:
        return self._target is not None or self.ryg.available

    @property
    def target_desc(self) -> str:
        mono = f'{self._backend}:{self._target}' if self._target is not None else 'none'
        return f'mono={mono} ryg={self.ryg.target_desc}'

    @property
    def current_state(self) -> str:
        with self._lock:
            return self._spec.state

    @property
    def current_mode(self) -> str:
        with self._lock:
            if self._pulse_toggles_left > 0:
                return self.MODE_FAST_BLINK
            if self._flush_hold_until > time.monotonic() and self._state_mode == self.MODE_OFF:
                return self.MODE_FAST_BLINK
            return self._state_mode

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            spec = self._spec
            return {
                'state': spec.state,
                'category': spec.category,
                'description': spec.description,
                'faults': list(self._active_faults),
                'mono_mode': self._state_mode,
                'ryg_label': spec.ryg.label,
                'ryg_connected': self.ryg.available,
            }

    def _read_active_trigger(self, trigger_path: Path) -> str | None:
        try:
            text = trigger_path.read_text()
        except OSError:
            return None
        for token in text.split():
            if token.startswith('[') and token.endswith(']'):
                return token[1:-1]
        return None

    def _attach(self) -> None:
        found = discover_status_led(
            self._sysfs_root,
            env_led=self._env_led,
            env_gpio=self._env_gpio,
        )
        if found is None:
            if not self.ryg.available:
                self._log('no status LED detected; indicator disabled')
            return
        self._backend, self._target = found
        if self._backend == 'led_class':
            trigger_path = self._target / 'trigger'
            self._prev_trigger = self._read_active_trigger(trigger_path)
            try:
                max_b = int((self._target / 'max_brightness').read_text().strip())
                self._max_brightness = max(1, max_b)
            except (OSError, ValueError):
                self._max_brightness = 1
            try:
                trigger_path.write_text('none\n')
            except OSError:
                pass
        self._log(f'attached {self._backend} {self._target} (prev_trigger={self._prev_trigger or "n/a"})')

    def _write_hw(self, on: bool) -> None:
        val = self._max_brightness if (on and self._backend == 'led_class') else (1 if on else 0)
        if self._target is None or self._last_written == val:
            return
        try:
            if self._backend == 'led_class':
                (self._target / 'brightness').write_text(f'{val}\n')
            else:
                self._target.write_text(f'{val}\n')
            self._last_written = val
        except OSError:
            pass

    def start(self) -> None:
        if not self.available:
            return
        with self._lock:
            if self._thread is not None:
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run, name='board-status-led', daemon=True)
            self._thread.start()

    def _mono_half_period(self, mode: str, spec_half: float) -> float:
        if mode == self.MODE_FAST_BLINK:
            return self._fast_blink_s
        if mode == self.MODE_BLINK:
            return self._blink_s
        return spec_half if spec_half > 0 else self._blink_s

    def set_recorder_state(
        self,
        state: str,
        *,
        countdown: bool = False,
        faults: Iterable[str] = (),
    ) -> None:
        now = time.monotonic()
        st = (state or '').upper()
        fault_tuple = tuple(dict.fromkeys(str(f) for f in faults if f))
        spec = resolve_indicator_state(st, countdown=countdown, faults=fault_tuple)
        next_mode = spec.mono.mode

        with self._cond:
            prev_spec = self._spec
            prev_mode = self._state_mode
            self._recorder_state = st
            self._countdown = bool(countdown)
            self._active_faults = fault_tuple
            self._spec = spec
            self._state_mode = next_mode

            if st == 'FLUSHING':
                self._flush_hold_until = max(self._flush_hold_until, now + self._flush_min_s)
            elif next_mode != self.MODE_OFF:
                self._flush_hold_until = 0.0

            if next_mode != prev_mode and self._pulse_toggles_left == 0:
                if next_mode in (self.MODE_BLINK, self.MODE_FAST_BLINK):
                    self._mono_phase_on = True
                    self._mono_next_toggle = now + self._mono_half_period(next_mode, spec.mono.half_period_s)
            if spec.state != prev_spec.state and self._pulse_toggles_left == 0:
                self._ryg_phase_a = True
                if spec.ryg.half_period_s > 0:
                    half = self._fast_blink_s if spec.state == IndicatorState.FLUSHING else (
                        self._blink_s if spec.state == IndicatorState.RECORDING else spec.ryg.half_period_s
                    )
                    self._ryg_next_toggle = now + half
                else:
                    self._ryg_next_toggle = 0.0
            self._update_id += 1
            self._cond.notify_all()

    def pulse_error(self, count: int = 2) -> None:
        if count <= 0:
            return
        now = time.monotonic()
        with self._cond:
            self._pulse_toggles_left = count * 2
            self._mono_phase_on = True
            self._mono_next_toggle = now + self._fast_blink_s
            self._ryg_phase_a = True
            self._ryg_next_toggle = now + self._fast_blink_s
            self._update_id += 1
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stop:
                    return
                update_id = self._update_id
                now = time.monotonic()
                waits: list[float] = []

                if self._pulse_toggles_left > 0:
                    if now >= self._mono_next_toggle:
                        self._pulse_toggles_left -= 1
                        if self._pulse_toggles_left > 0:
                            self._mono_phase_on = not self._mono_phase_on
                            self._mono_next_toggle = now + self._fast_blink_s
                        else:
                            # Pulse finished; re-evaluate steady/blink state immediately.
                            self._mono_next_toggle = 0.0
                            self._ryg_next_toggle = 0.0
                            continue
                    mono_on = self._mono_phase_on
                    ryg_out = _RED if self._mono_phase_on else _OFF3
                    waits.append(max(0.005, self._mono_next_toggle - now))
                else:
                    flush_holding = (self._flush_hold_until > now and self._state_mode == self.MODE_OFF)
                    spec = INDICATOR_STATE_TABLE[IndicatorState.FLUSHING] if flush_holding else self._spec
                    effective_mono = self.MODE_FAST_BLINK if flush_holding else self._state_mode

                    # 1. Evaluate onboard single-color LED
                    if effective_mono == self.MODE_OFF:
                        mono_on = False
                    elif effective_mono == self.MODE_ON:
                        mono_on = True
                    else:
                        half = self._mono_half_period(effective_mono, spec.mono.half_period_s)
                        if self._mono_next_toggle <= 0.0:
                            self._mono_phase_on = True
                            self._mono_next_toggle = now + half
                        elif now >= self._mono_next_toggle:
                            self._mono_phase_on = not self._mono_phase_on
                            self._mono_next_toggle = now + half
                        mono_on = self._mono_phase_on
                        waits.append(max(0.005, self._mono_next_toggle - now))

                    # 2. Evaluate Red / Green / Yellow 3-color lamp
                    ryg_pat = spec.ryg
                    if ryg_pat.half_period_s <= 0.0:
                        ryg_out = ryg_pat.phase_a
                    else:
                        ryg_half = (
                            self._fast_blink_s if spec.state == IndicatorState.FLUSHING
                            else (self._blink_s if spec.state == IndicatorState.RECORDING else ryg_pat.half_period_s)
                        )
                        if self._ryg_next_toggle <= 0.0:
                            self._ryg_phase_a = True
                            self._ryg_next_toggle = now + ryg_half
                        elif now >= self._ryg_next_toggle:
                            self._ryg_phase_a = not self._ryg_phase_a
                            self._ryg_next_toggle = now + ryg_half
                        ryg_out = ryg_pat.phase_a if self._ryg_phase_a else ryg_pat.phase_b
                        waits.append(max(0.005, self._ryg_next_toggle - now))

                    if flush_holding:
                        waits.append(max(0.005, self._flush_hold_until - now))

                wait_s = min(waits) if waits else None

            self._write_hw(mono_on)
            if self.ryg.available:
                self.ryg.write(ryg_out)
            with self._cond:
                if self._stop:
                    return
                if self._update_id == update_id:
                    self._cond.wait(timeout=wait_s)

    def close(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=1.5)
        if self._target is not None:
            self._write_hw(False)
            if self._backend == 'led_class' and self._prev_trigger:
                try:
                    (self._target / 'trigger').write_text(f'{self._prev_trigger}\n')
                except OSError:
                    pass
        self.ryg.close()


class ButtonStateMachine:
    """Pure deterministic state machine for single-click / double-click / cancel button."""

    def __init__(
        self,
        *,
        debounce_s: float = 0.040,
        double_click_window_s: float = 0.450,
        delayed_start_s: float = 5.0,
    ) -> None:
        self.debounce_s = max(0.0, float(debounce_s))
        self.double_click_window_s = max(0.05, float(double_click_window_s))
        self.delayed_start_s = max(0.1, float(delayed_start_s))

        self._initialized = False
        self._last_raw = 0
        self._last_raw_change = 0.0
        self._stable_pressed = 0

        self.pending_single_deadline: float | None = None
        self.countdown_active: bool = False
        self.countdown_deadline: float | None = None

    def cancel_countdown(self) -> bool:
        """Cancel any pending click or 5-second countdown. Returns True if countdown was active."""
        was_countdown = self.countdown_active
        self.pending_single_deadline = None
        self.countdown_active = False
        self.countdown_deadline = None
        return was_countdown

    def step(self, now: float, raw_pressed: int | None, recorder_state: str) -> list[str]:
        """Advance debounce and timers at timestamp ``now``.

        Returns a list of emitted actions from:
          - ``'start'``            : launch recording now
          - ``'stop'``             : stop current recording now
          - ``'countdown_start'``  : entered delayed-start preparation window
          - ``'countdown_cancel'`` : cancelled delayed-start preparation window
        """
        actions: list[str] = []
        st = (recorder_state or '').upper()

        # If recording started externally (e.g. via Bluetooth App), drop pending button timers.
        if st != 'IDLE':
            self.pending_single_deadline = None
            if self.countdown_active:
                self.countdown_active = False
                self.countdown_deadline = None
                actions.append('countdown_cancel')

        # 1. Debounce raw pin level -> rising-edge press detection (0 -> 1).
        press_event = False
        if raw_pressed is not None:
            level = 1 if raw_pressed else 0
            if not self._initialized:
                self._initialized = True
                self._last_raw = level
                self._stable_pressed = level
                self._last_raw_change = now
            else:
                if level != self._last_raw:
                    self._last_raw = level
                    self._last_raw_change = now
                if level != self._stable_pressed and (now - self._last_raw_change) >= self.debounce_s:
                    prev = self._stable_pressed
                    self._stable_pressed = level
                    if prev == 0 and level == 1:
                        press_event = True

        # 2. Handle rising-edge press event.
        if press_event:
            if self.countdown_active:
                # Any press during the 5-second preparation window cancels this recording.
                self.countdown_active = False
                self.countdown_deadline = None
                self.pending_single_deadline = None
                actions.append('countdown_cancel')
            elif st in ('ARMING', 'RECORDING'):
                self.pending_single_deadline = None
                actions.append('stop')
            elif st == 'IDLE':
                if self.pending_single_deadline is None:
                    self.pending_single_deadline = now + self.double_click_window_s
                else:
                    # Second press within double-click window -> 5-second delayed start.
                    self.pending_single_deadline = None
                    self.countdown_active = True
                    self.countdown_deadline = now + self.delayed_start_s
                    actions.append('countdown_start')

        # 3. Handle timer expirations.
        if self.pending_single_deadline is not None and now >= self.pending_single_deadline:
            self.pending_single_deadline = None
            if st == 'IDLE':
                actions.append('start')

        if self.countdown_active and self.countdown_deadline is not None and now >= self.countdown_deadline:
            self.countdown_active = False
            self.countdown_deadline = None
            if st == 'IDLE':
                actions.append('start')

        return actions


class ButtonRecordController:
    """Background polling thread wiring a GPIO button to UnifiedBoardRecorder."""

    def __init__(
        self,
        pin_spec: str,
        *,
        get_state: Callable[[], str],
        on_start: Callable[[], dict],
        on_stop: Callable[[], dict],
        on_countdown_change: Callable[[bool], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        active_low: bool | None = False,
        debounce_s: float = 0.040,
        double_click_window_s: float = 0.450,
        delayed_start_s: float = 5.0,
        poll_interval_s: float = 0.020,
        reader: GpioPinReader | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.pin_spec = pin_spec
        self._get_state = get_state
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_countdown_change = on_countdown_change
        self._on_error = on_error
        self._poll_interval_s = max(0.005, float(poll_interval_s))
        self._log = log or (lambda msg: print(f'[board_button] {msg}', flush=True))

        self.reader = reader or GpioPinReader(pin_spec, active_low=active_low)
        self.fsm = ButtonStateMachine(
            debounce_s=debounce_s,
            double_click_window_s=double_click_window_s,
            delayed_start_s=delayed_start_s,
        )
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._action_busy = False
        self._last_open_attempt = 0.0

    @property
    def countdown_active(self) -> bool:
        with self._lock:
            return self.fsm.countdown_active

    def cancel_countdown(self) -> bool:
        with self._lock:
            was = self.fsm.cancel_countdown()
        if was and self._on_countdown_change is not None:
            self._on_countdown_change(False)
        return was

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name='board-gpio-button', daemon=True)
            self._thread.start()

    def _dispatch(self, action: str) -> None:
        def _worker() -> None:
            try:
                if action == 'start':
                    self._log('button triggered START recording')
                    res = self._on_start()
                    if not isinstance(res, dict) or not res.get('ok'):
                        err = str((res or {}).get('error') or (res or {}).get('code') or 'start_failed')
                        self._log(f'button START rejected: {err}')
                        if self._on_error is not None:
                            self._on_error(err)
                elif action == 'stop':
                    self._log('button triggered STOP recording')
                    res = self._on_stop()
                    if not isinstance(res, dict) or not res.get('ok'):
                        err = str((res or {}).get('error') or (res or {}).get('code') or 'stop_failed')
                        self._log(f'button STOP error: {err}')
            except Exception as exc:
                self._log(f'button {action} exception: {exc}')
                if self._on_error is not None:
                    self._on_error(str(exc))
            finally:
                with self._lock:
                    self._action_busy = False

        with self._lock:
            if self._action_busy and action == 'start':
                return
            self._action_busy = True
        threading.Thread(target=_worker, name=f'board-button-{action}', daemon=True).start()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            if not self.reader.is_open:
                if (now - self._last_open_attempt) >= 5.0:
                    self._last_open_attempt = now
                    if self.reader.open():
                        init_lvl = self.reader.read()
                        pull_note = f', pull={self.reader._pull_applied}' if getattr(self.reader, '_pull_applied', '') else ''
                        auto_note = '(auto)' if getattr(self.reader, '_polarity_auto', False) else ''
                        self._log(
                            f'listening on {self.pin_spec} ({self.reader.backend_desc}, '
                            f'active_{"low" if self.reader.active_low else "high"}{auto_note}{pull_note}, '
                            f'initial={init_lvl}, delay={self.fsm.delayed_start_s:.1f}s)'
                        )
                    else:
                        self._log(f'GPIO {self.pin_spec} unavailable; retrying in 5s')
                raw = None
            else:
                raw = self.reader.read()

            state = self._get_state()
            with self._lock:
                actions = self.fsm.step(now, raw, state)

            for act in actions:
                if act == 'countdown_start':
                    self._log(f'double press -> starting in {self.fsm.delayed_start_s:.1f}s (press again to cancel)')
                    if self._on_countdown_change is not None:
                        self._on_countdown_change(True)
                elif act == 'countdown_cancel':
                    self._log('delayed start cancelled by button press')
                    if self._on_countdown_change is not None:
                        self._on_countdown_change(False)
                elif act == 'start':
                    self._dispatch('start')
                elif act == 'stop':
                    self._dispatch('stop')

            self._stop_event.wait(self._poll_interval_s)

    def close(self) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None:
            thread.join(timeout=1.5)
        self.reader.close()
