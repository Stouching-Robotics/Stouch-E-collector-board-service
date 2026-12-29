#!/usr/bin/env python3
"""Board caller daemon bridging RV1126B BLE control to the unified Collector SDK.

Architecture boundary:
- This daemon is the board *caller layer* (BLE IPC, status publication, idle
  preview snapshots, take numbering, clock sync).
- All hardware discovery, calibration, baseline acquisition, capture, sync,
  MPP hardware encoding, and reference-format disk storage are delegated to
  the unified Collector SDK (``collector.sdk``).
"""
from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import signal
import socketserver
import subprocess
import sys
import threading
import time
import uuid

SDK_ROOT = Path(os.environ.get('COLLECTOR_SDK_ROOT', '/opt/collector_sdk'))
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from collector.sdk import (  # noqa: E402
    acquire_baselines,
    current_board,
    discover_devices,
    profile_from_devices,
    record as sdk_record,
)
try:
    from board_hardware import (  # noqa: E402
        ButtonRecordController,
        IndicatorState,
        StatusLedController,
    )
except Exception:
    ButtonRecordController = None  # type: ignore[assignment]
    IndicatorState = None  # type: ignore[assignment]
    StatusLedController = None  # type: ignore[assignment]
try:
    from collector import __version__ as _COLLECTOR_SDK_VERSION  # noqa: E402
except Exception:
    _COLLECTOR_SDK_VERSION = ''
try:
    from collector.sdk import evaluate_device_compatibility  # noqa: E402
except Exception:
    def evaluate_device_compatibility(device_type: str, identity: dict | None = None) -> dict:
        ident = identity or {}
        return {
            'status': 'ok',
            'firmware': str(ident.get('firmware') or '').strip(),
            'supported': '',
            'reason': '',
        }

BOARD_SERVICE_VERSION = 'STOUCH-H618-V0.1.1'
SD_FAT32_TYPES = ('vfat', 'msdos')
SD_FAT32_BLOCK_REASON = (
    '当前 SD 卡为 FAT32 格式，禁止录制（单文件上限 4 GB，连续录制约 30 分钟会失败），'
    '请备份数据后格式化为 exFAT'
)


def _sdk_version() -> str:
    raw = str(_COLLECTOR_SDK_VERSION or '').strip()
    if raw and not raw.startswith(('v', 'V')):
        return f'v{raw}'
    return raw

HUB_RUN = Path('/run/rv_capture_hub')
WRIST_RUN = Path('/run/rv_wrist_capture')
SD_MOUNT = Path('/mnt/sdcard')
DEFAULT_RECORD_SUBDIR = 'rv_collect'
RECORD_ROOT = SD_MOUNT / DEFAULT_RECORD_SUBDIR
BASELINE_CACHE_DIR = Path('/var/lib/collector_board_service/baselines')
STORAGE_CONFIG_PATH = Path('/var/lib/collector_board_service/storage.json')
FFMPEG_BIN = '/usr/bin/ffmpeg'
MAX_PREVIEW_BYTES = 51200
CAPTURE_STATES = ('ARMING', 'RECORDING', 'FLUSHING')
HEARTBEAT_SECONDS = 1.0
SD_CHECK_SECONDS = 1.0

_FORBIDDEN_PATH_CHARS = set(':*?"<>|\\')
VALID_PROFILES = ('ego', 'ego_glove', 'ego_finger', 'ego_wrist', 'ego_glove_wrist', 'grippers_ego')


def validate_sd_output_path(raw_path: object, *, sd_mount: Path = SD_MOUNT) -> Path:
    """Validate and normalize a user-requested output directory strictly inside SD card."""
    if not isinstance(raw_path, str):
        raise ValueError('保存目录必须是字符串')
    text = raw_path.strip()
    if not text:
        raise ValueError('保存目录不能为空')
    if len(text) > 240:
        raise ValueError('保存目录路径过长（最多 240 字符）')
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError('保存目录包含非法控制字符')
    if '\\' in text:
        raise ValueError('保存目录不能包含反斜杠')

    mount_str = str(sd_mount).rstrip('/')
    if text == mount_str or text == mount_str + '/':
        rel_parts: list[str] = []
    elif text.startswith(mount_str + '/'):
        suffix = text[len(mount_str) + 1:].rstrip('/')
        rel_parts = [p for p in suffix.split('/')] if suffix else []
    else:
        raise ValueError(f'保存目录必须位于 SD 卡（{mount_str}）内')

    for part in rel_parts:
        if not part or part in ('.', '..'):
            raise ValueError('保存目录不能包含空段、"." 或 ".."')
        if len(part) > 120:
            raise ValueError('单级目录名过长')
        if part.endswith('.') or part.endswith(' '):
            raise ValueError('目录名不能以点号或空格结尾')
        if any(ch in _FORBIDDEN_PATH_CHARS for ch in part):
            raise ValueError('目录名包含非法字符（:*?"<>|\\）')

    candidate = sd_mount.joinpath(*rel_parts) if rel_parts else sd_mount
    sd_resolved = sd_mount.resolve()
    probe = sd_mount
    for part in rel_parts:
        probe = probe / part
        if probe.is_symlink():
            raise ValueError('保存目录不能包含符号链接')
    resolved = candidate.resolve()
    if resolved != sd_resolved and sd_resolved not in resolved.parents:
        raise ValueError(f'保存目录超出 SD 卡范围（{mount_str}）')
    return candidate


def _load_configured_record_root(
    config_path: Path = STORAGE_CONFIG_PATH,
    *,
    sd_mount: Path = SD_MOUNT,
) -> Path:
    default_root = sd_mount / DEFAULT_RECORD_SUBDIR
    try:
        if config_path.is_file():
            doc = json.loads(config_path.read_text(encoding='utf-8'))
            if isinstance(doc, dict) and isinstance(doc.get('output_root'), str):
                return validate_sd_output_path(doc['output_root'], sd_mount=sd_mount)
    except Exception as exc:
        print(f'[board_recorder] ignore invalid storage config: {exc}', flush=True)
    return default_root


def _save_configured_record_root(
    root: Path,
    config_path: Path = STORAGE_CONFIG_PATH,
) -> None:
    atomic_write_json(config_path, {'output_root': str(root)})


def atomic_write_json(path: Path, payload: dict, *, durable: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.{os.getpid()}.{threading.get_ident()}.tmp')
    data = json.dumps(payload, ensure_ascii=False)
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write(data)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _usb_topology_signature() -> tuple:
    """Cheap read-only sysfs fingerprint to avoid polling USB devices when unchanged."""
    items = []
    usb_dir = Path('/sys/bus/usb/devices')
    if usb_dir.is_dir():
        for entry in sorted(usb_dir.iterdir()):
            if ':' in entry.name or not (entry / 'idVendor').is_file():
                continue
            try:
                vid = (entry / 'idVendor').read_text().strip()
                pid = (entry / 'idProduct').read_text().strip()
                devnum = (entry / 'devnum').read_text().strip()
            except OSError:
                continue
            items.append((entry.name, vid, pid, devnum))
    v4l = sorted(p.name for p in Path('/sys/class/video4linux').glob('video*')) if Path('/sys/class/video4linux').is_dir() else []
    ttys = sorted(p.name for p in Path('/dev').glob('ttyACM*')) + sorted(p.name for p in Path('/dev').glob('ttyUSB*'))
    return (tuple(items), tuple(v4l), tuple(ttys))


def _next_take_index(root: Path) -> int:
    highest = 0
    try:
        if root.is_dir():
            for entry in root.iterdir():
                name = entry.name.split('.', 1)[0]
                if name.isdigit():
                    highest = max(highest, int(name))
    except OSError:
        return 1
    return highest + 1


def _sd_mount_info(
    sd_mount: Path = SD_MOUNT,
    mounts_path: Path = Path('/proc/mounts'),
    *,
    check_statvfs: bool = True,
) -> dict:
    out = {
        'mounted': False,
        'device': '',
        'fstype': '',
        'filesystem': '',
        'fat32': False,
        'readonly': False,
        'free_mb': None,
        'recording_allowed': False,
        'block_code': 'sd_unmounted',
        'block_reason': 'SD card is not mounted at /mnt/sdcard',
    }
    try:
        if check_statvfs and not os.path.ismount(str(sd_mount)):
            return out
        dev = ''
        fstype = ''
        opts = ''
        for line in mounts_path.read_text(encoding='utf-8').splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] == str(sd_mount):
                dev = parts[0]
                fstype = parts[2]
                opts = parts[3]
                break
        if not dev or (check_statvfs and dev.startswith('/dev/') and not os.path.exists(dev)):
            return out
        free_mb = None
        capacity = {}
        if check_statvfs:
            st = os.statvfs(str(sd_mount))
            free = st.f_bavail * st.f_frsize
            total = st.f_blocks * st.f_frsize
            free_mb = int(free // (1024 * 1024))
            if total:
                capacity = dict(total_gb=round(total / 1e9, 2), free_gb=round(free / 1e9, 2),
                                free_pct=round(100.0 * free / total, 1))
        readonly = 'ro' in opts.split(',')
        fs_lower = fstype.lower()
        fat32 = fs_lower in SD_FAT32_TYPES
        fs_label = 'FAT32' if fat32 else ('exFAT' if fs_lower == 'exfat' else fstype)
        return {
            'mounted': True,
            'device': dev,
            'fstype': fstype,
            'filesystem': fs_label,
            'fat32': fat32,
            'readonly': readonly,
            'free_mb': free_mb,
            **capacity,
            'recording_allowed': (not fat32) and (not readonly),
            'block_code': 'sd_readonly' if readonly else ('sd_fat32_unsupported' if fat32 else ''),
            'block_reason': (
                'SD 卡处于只读状态或异常掉盘，禁止录制' if readonly
                else (SD_FAT32_BLOCK_REASON if fat32 else '')
            ),
        }
    except OSError:
        return out


def _take_dir_size_bytes(path: Path, *, extra_files: tuple[Path, ...] = (), max_entries: int = 2000) -> int | None:
    """Compute total regular-file bytes inside a take directory (bounded, never follows symlinks)."""
    total = 0
    seen = 0
    stack = [path]
    try:
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        seen += 1
                        if seen > max_entries:
                            return total
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
            except OSError:
                continue
        for extra in extra_files:
            try:
                if extra.is_file() and not extra.is_symlink():
                    total += extra.stat().st_size
            except OSError:
                continue
        return total
    except OSError:
        return None


def _media_duration_ms(meta_path: Path) -> int | None:
    try:
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    timing, video, recording = (meta.get(key) for key in ('timing', 'video', 'recording'))
    timing = timing if isinstance(timing, dict) else {}
    for first_key, last_key, divisor in (
        ('first_device_pts_us', 'last_device_pts_us', 1_000),
        ('first_host_monotonic_ns', 'last_host_monotonic_ns', 1_000_000),
    ):
        first, last = timing.get(first_key), timing.get(last_key)
        if isinstance(first, int) and isinstance(last, int) and last >= first:
            return (last - first) // divisor
    for seconds in (
        timing.get('duration_s'),
        video.get('exposure_span_sec') if isinstance(video, dict) else None,
        recording.get('duration_s') if isinstance(recording, dict) else None,
    ):
        if isinstance(seconds, (int, float)) and 0 <= seconds < float('inf'):
            return round(seconds * 1_000)
    return None


def _pending_stereo_duration_ms(frames_path: Path) -> int | None:
    try:
        with frames_path.open('rb') as frames:
            columns = frames.readline().strip().split(b',')
            timestamp_column = columns.index(b'capture_mono_us')
            data_start = frames.tell()

            def timestamp(row: bytes) -> int | None:
                values = row.strip().split(b',')
                if len(values) == len(columns) and values[timestamp_column].isdigit():
                    return int(values[timestamp_column])
                return None

            first = next((stamp for row in frames if row.endswith(b'\n')
                          if (stamp := timestamp(row)) is not None), None)
            if first is None:
                return None
            # Read the tail without scanning the full frame index of a long take.
            end = frames.seek(0, os.SEEK_END)
            tail_start = max(data_start, end - 4096)
            frames.seek(tail_start)
            if tail_start > data_start:
                frames.readline()
            rows = frames.read().split(b'\n')[:-1]  # Ignore a row cut off by power loss.
            last = next((stamp for row in reversed(rows)
                         if (stamp := timestamp(row)) is not None), None)
    except (OSError, ValueError):
        return None
    return (last - first) // 1_000 if last is not None and last >= first else None


def _take_duration_ms(path: Path, *, is_pending: bool) -> int | None:
    ego = path / 'ego/yctc'
    gripper = path / 'gripper1/yctc'
    for meta in (ego / 'meta.json', path / 'meta.json', gripper / 'meta.json'):
        duration = _media_duration_ms(meta)
        if duration is not None:
            return duration
    if is_pending:
        for stereo in (ego, gripper):
            duration = _pending_stereo_duration_ms(stereo / 'frames.csv')
            if duration is not None:
                return duration
    module_metadata = (
        path / folder / name
        for folder, name in (
            ('hand_rgb1', 'rgb/meta.json'), ('hand_rgb2', 'rgb/meta.json'),
            ('hand_1', 'meta.json'), ('hand_2', 'meta.json'),
            ('finger_1', 'meta.json'), ('finger_2', 'meta.json'),
        )
    )
    return max((duration for meta in module_metadata
                if (duration := _media_duration_ms(meta)) is not None), default=None)


def _max_soc_temp_c() -> float | None:
    best: float | None = None
    try:
        for p in Path('/sys/class/thermal').glob('thermal_zone*/temp'):
            try:
                raw = int(p.read_text(encoding='ascii').strip())
            except (OSError, ValueError):
                continue
            temp_c = raw / 1000.0 if raw > 200 else float(raw)
            if -40.0 < temp_c < 160.0:
                best = temp_c if best is None else max(best, temp_c)
    except OSError:
        pass
    return best


def _mem_available_mb() -> float | None:
    try:
        for line in Path('/proc/meminfo').read_text(encoding='ascii', errors='ignore').splitlines():
            if line.startswith('MemAvailable:'):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return None


def _sd_mounted() -> bool:
    return bool(_sd_mount_info()['mounted'])


def _min_sd_free_mb() -> int:
    try:
        return max(1, int(os.environ.get('COLLECTOR_SD_MIN_FREE_MB', '512')))
    except ValueError:
        return 512


def _sd_recording_gate(info: dict | None = None) -> tuple[bool, str, str]:
    if info is None:
        info = _sd_mount_info()
    if not info['mounted']:
        return False, 'sd_unmounted', 'SD card is not mounted at /mnt/sdcard'
    if info['fat32'] or not info['recording_allowed']:
        return False, info['block_code'] or 'sd_fat32_unsupported', info['block_reason'] or SD_FAT32_BLOCK_REASON
    free_mb = info['free_mb']
    minimum_mb = _min_sd_free_mb()
    if free_mb is not None and free_mb < minimum_mb:
        return False, 'sd_full', f'SD 卡剩余空间不足（{free_mb} MiB，至少需要 {minimum_mb} MiB）'
    return True, '', ''


def _device_compat(dev: dict) -> dict:
    ident = dev.get('identity') or {}
    cached = ident.get('compatibility')
    if isinstance(cached, dict) and cached.get('status') in ('ok', 'legacy', 'unsupported'):
        return cached
    return evaluate_device_compatibility(str(dev.get('type') or ''), ident)


def _boot_id() -> str:
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return ''


def _proc_start_ticks() -> str:
    try:
        return Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return '0'


class UnifiedBoardRecorder:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.quit = threading.Event()
        self.board = current_board()
        self.boot_id = _boot_id()
        self.proc_ticks = _proc_start_ticks()
        self.instance = f'{os.getpid()}:{uuid.uuid4().hex[:16]}'

        self.state = 'INITIALIZING'
        self.selected_profile = 'ego'
        self._user_selected_profile = False
        self.selectable_catalog: list[dict] = []
        self.selectable_catalog_rev: int = 1
        self._selectable_sig: tuple = ()
        self.custom_selection: dict | None = None
        self.current_take = 0
        self._cached_next_take = 1
        self._recording_sd: dict = {}
        self.stop_reason: dict | None = None
        self.record_root: Path = _load_configured_record_root()
        self.path = ''
        self.last_error = ''
        self.last_error_code = ''
        self.recording_start_ns: int | None = None
        self.elapsed_ms: int | None = None

        self.preview_busy = False
        self.preview_target: str | None = None

        self.scan_devices: list[dict] = []
        self.scan_issues: list[dict] = []
        self.last_topology_sig: tuple | None = None
        self._last_scan_mono: float = 0.0
        self.ego_warmed_attachments: set[tuple[str, str]] = set()
        self._ego_warmup_running: bool = False
        self._warmup_lock = threading.Lock()
        self._nori_lock = threading.Lock()
        self._emit_lock = threading.Lock()
        self._warm_nori = None
        self._warm_nori_key: tuple[tuple[str, str], ...] | None = None
        self.stream_counts: dict[str, int] = {}
        self.stream_last_ns: dict[str, int] = {}

        self.baselines: dict[str, dict] = {}
        self.baseline_busy = False
        self.baseline_error = ''

        self.cancel_event: threading.Event | None = None
        self.worker_thread: threading.Thread | None = None
        self.replies: OrderedDict[str, dict] = OrderedDict()

        self.led = None
        self.button = None
        self._sticky_fault: str = ''
        self._media_probe: dict = {}
        self._health_cache_mono: float = 0.0
        self._health_cache_sd: dict = {}
        self._health_cache_temp_c: float | None = None
        self._health_cache_mem_mb: float | None = None
        if StatusLedController is not None and self._should_enable_led():
            try:
                self.led = StatusLedController()
                self.led.set_recorder_state('INITIALIZING')
                self.led.start()
            except Exception as exc:
                print(f'[board_recorder] status LED init warning: {exc}', flush=True)
                self.led = None

        # Pre-import heavy storage/media libraries and warm MPP probe cache once at boot
        # so the very first recording pays 0 ms import / probe overhead.
        for _mod in ('numpy', 'pyarrow', 'yaml', 'av'):
            try:
                __import__(_mod)
            except Exception:
                pass
        # Keep PyArrow Parquet compression on 1 core so the other 3 ARM cores remain
        # dedicated to real-time USB/serial frame acquisition and timestamping.
        try:
            import pyarrow as _pa
            _pa.set_cpu_count(1)
            _pa.set_io_thread_count(1)
        except Exception:
            pass
        if self.board is not None:
            try:
                probe = self.board.probe_media()
                if isinstance(probe, dict):
                    self._media_probe = probe
            except Exception as exc:
                print(f'[board_recorder] initial media probe note: {exc}', flush=True)

        self.refresh(force=False)
        with self.lock:
            self.state = 'IDLE'
        self.emit()
        self._init_button()
        self._maybe_warmup_ego_async()
        self._maybe_warmup_decxin_async()

    def _get_state(self) -> str:
        with self.lock:
            return self.state

    def _collect_active_faults(self, *, recording: bool = False) -> list[str]:
        if IndicatorState is None:
            return []
        faults: list[str] = []
        now = time.monotonic()
        refresh_interval = 5.0 if recording else 2.0
        if not self._health_cache_sd or (now - self._health_cache_mono) >= refresh_interval:
            self._health_cache_sd = self._recording_sd if recording else _sd_mount_info()
            self._health_cache_temp_c = _max_soc_temp_c()
            self._health_cache_mem_mb = _mem_available_mb()
            self._health_cache_mono = now

        sd = self._health_cache_sd
        temp_c = self._health_cache_temp_c
        mem_mb = self._health_cache_mem_mb

        try:
            overheat_c = float(os.environ.get('COLLECTOR_OVERHEAT_C', '90.0'))
        except ValueError:
            overheat_c = 90.0
        try:
            low_mem_mb = float(os.environ.get('COLLECTOR_LOW_MEM_MB', '100.0'))
        except ValueError:
            low_mem_mb = 100.0

        if temp_c is not None and temp_c >= overheat_c:
            faults.append(IndicatorState.FAULT_OVERHEAT)
        if mem_mb is not None and mem_mb < low_mem_mb:
            faults.append(IndicatorState.FAULT_LOW_MEMORY)

        if not sd.get('mounted'):
            faults.append(IndicatorState.FAULT_SD_MISSING)
        else:
            if sd.get('readonly'):
                faults.append(IndicatorState.FAULT_SD_READONLY)
            if sd.get('fat32'):
                faults.append(IndicatorState.FAULT_SD_FAT32)
            free_mb = sd.get('free_mb')
            if isinstance(free_mb, int) and free_mb < _min_sd_free_mb():
                faults.append(IndicatorState.FAULT_SD_FULL)

        with self.lock:
            devices = list(self.scan_devices)
            selected_profile = self.selected_profile
            custom = dict(self.custom_selection) if isinstance(self.custom_selection, dict) else None
            sticky = self._sticky_fault
            opts = self._recording_options() if not recording else []
            cats = self._categorize() if not recording else None

        if not recording:
            if not devices:
                faults.append(IndicatorState.FAULT_NO_DEVICE)
            else:
                if any(_device_compat(d).get('status') == 'unsupported' for d in devices):
                    faults.append(IndicatorState.FAULT_DEVICE_INCOMPATIBLE)
                if custom is None:
                    opt_map = {str(o.get('id')): o for o in opts if isinstance(o, dict)}
                    cur_opt = opt_map.get(selected_profile)
                    if cur_opt is not None and not cur_opt.get('ready', True):
                        faults.append(IndicatorState.FAULT_DEVICE_MISSING)
                needs_hw_enc = selected_profile in ('ego_wrist', 'ego_glove_wrist', 'grippers_ego')
                if needs_hw_enc and self._media_probe and self._media_probe.get('hardware_transcode') is False:
                    faults.append(IndicatorState.FAULT_CODEC_UNAVAILABLE)
                if cats is not None:
                    hands = [*cats['glove'], *cats['fingertip']]
                    if hands and any(self._lookup_baseline_for(h) is None for h in hands):
                        faults.append(IndicatorState.FAULT_BASELINE_MISSING)

        if sticky:
            faults.append(sticky)
        if self.button is not None and not self.button.reader.is_open:
            faults.append(IndicatorState.FAULT_BUTTON_UNAVAILABLE)
        return faults

    def _sync_led(self) -> None:
        if self.led is None:
            return
        with self.lock:
            st = self.state
        countdown = bool(self.button is not None and self.button.countdown_active)
        faults = self._collect_active_faults(recording=(st in CAPTURE_STATES))
        self.led.set_recorder_state(st, countdown=countdown, faults=faults)

    def _signal_led_error(self, *, pulses: int = 2, sticky_fault: str = '') -> None:
        if sticky_fault:
            with self.lock:
                self._sticky_fault = sticky_fault
        if self.led is None:
            return
        self._sync_led()
        self.led.pulse_error(pulses)

    def _should_enable_led(self) -> bool:
        raw_enable = os.environ.get('COLLECTOR_LED_ENABLE', '').strip().lower()
        if raw_enable in ('0', 'false', 'no', 'off', 'disabled'):
            return False
        if raw_enable in ('1', 'true', 'yes', 'on', 'enabled'):
            return True
        if any(
            os.environ.get(name, '').strip()
            for name in (
                'COLLECTOR_LED_PATH',
                'COLLECTOR_RYG_RED_GPIO',
                'COLLECTOR_RYG_GREEN_GPIO',
                'COLLECTOR_RYG_BLUE_GPIO',
                'COLLECTOR_RGB_BLUE_GPIO',
                'COLLECTOR_RYG_YELLOW_GPIO',
            )
        ):
            return True
        board_model = (self.board.info.model if self.board is not None else '').lower()
        return board_model in ('h618', 'rv1126b')

    def _init_button(self) -> None:
        if ButtonRecordController is None:
            return
        raw_enable = os.environ.get('COLLECTOR_BUTTON_ENABLE', '').strip().lower()
        if raw_enable in ('0', 'false', 'no', 'off', 'disabled'):
            return
        raw_pin = os.environ.get('COLLECTOR_BUTTON_GPIO', '').strip()
        if raw_pin.lower() in ('0', 'off', 'none', 'false', 'disabled'):
            return
        board_model = (self.board.info.model if self.board is not None else '').lower()
        if not raw_pin:
            if board_model == 'h618':
                raw_pin = 'PH3'  # KickPi K2B 3.3V bank (UART5_RX freed by overlay)
            elif board_model == 'rv1126b':
                raw_pin = 'gpiochip5:19'  # Luckfox Aura Pin 13 (GPIO5_C3 / Linux GPIO 179)
            else:
                return
        raw_active_low = os.environ.get('COLLECTOR_BUTTON_ACTIVE_LOW', '').strip().lower()
        if raw_active_low in ('1', 'true', 'yes', 'on'):
            active_low: bool | None = True
        elif raw_active_low in ('0', 'false', 'no', 'off'):
            active_low = False
        elif raw_active_low == 'auto':
            active_low = None
        else:
            # H618 PH3 belongs to the 3.3V bank -> explicit active-high (PH3 <-> 3.3V + internal pull-down).
            # RV1126B GPIO5_C3 (Pin 13) -> auto-detect idle polarity (matches legacy rv_collect).
            active_low = False if board_model == 'h618' else None
        try:
            debounce_s = float(os.environ.get('COLLECTOR_BUTTON_DEBOUNCE_MS', '40')) / 1000.0
        except ValueError:
            debounce_s = 0.040
        try:
            double_click_s = float(os.environ.get('COLLECTOR_BUTTON_DOUBLE_CLICK_MS', '450')) / 1000.0
        except ValueError:
            double_click_s = 0.450
        try:
            delay_s = float(os.environ.get('COLLECTOR_BUTTON_DELAY_S', '5.0'))
        except ValueError:
            delay_s = 5.0
        try:
            self.button = ButtonRecordController(
                raw_pin,
                get_state=self._get_state,
                on_start=self._button_start_recording,
                on_stop=lambda: self._stop_recording(wait_s=0.5),
                on_countdown_change=lambda _active: self._sync_led(),
                on_error=lambda _err: self._signal_led_error(),
                active_low=active_low,
                debounce_s=debounce_s,
                double_click_window_s=double_click_s,
                delayed_start_s=delay_s,
            )
            self.button.start()
        except Exception as exc:
            print(f'[board_recorder] button init warning ({raw_pin}): {exc}', flush=True)
            self.button = None

    def _button_start_recording(self) -> dict:
        with self.lock:
            custom = dict(self.custom_selection) if isinstance(self.custom_selection, dict) else None
            rev = self.selectable_catalog_rev
            profile = self.selected_profile
        if custom is not None and custom['rev'] == rev:
            res = self._start_recording_custom(custom['mask'], custom['flags'], rev)
            if res.get('ok') or res.get('code') != 'catalog_changed':
                return res
        return self._start_recording(profile)

    def _ego_attachment_key(self, ego_entry: dict | None) -> tuple[str, str] | None:
        if not ego_entry:
            return None
        usb_path = str(ego_entry.get('usb_path', ''))
        if not usb_path:
            return None
        devnum_file = Path('/sys/bus/usb/devices') / usb_path / 'devnum'
        try:
            devnum = devnum_file.read_text().strip()
        except OSError:
            return None
        return (usb_path, devnum)

    def _warmed_ego_keys(self) -> set[tuple[str, str]]:
        keys = getattr(self, 'ego_warmed_attachments', None)
        if not isinstance(keys, set):
            keys = set()
            self.ego_warmed_attachments = keys
        return keys

    def _prune_warmed_egos(self, egos: list[dict]) -> None:
        attached = set()
        for entry in egos:
            key = self._ego_attachment_key(entry)
            if key is not None:
                attached.add(key)
        self._warmed_ego_keys().intersection_update(attached)

    def _ego_source_entry(self, ego_entry: dict) -> dict:
        key = self._ego_attachment_key(ego_entry)
        opts = dict(ego_entry.get('options', {}))
        if key is not None and key in self._warmed_ego_keys():
            opts['warmup'] = False
        return {**ego_entry, 'options': opts}

    def _maybe_warmup_ego_async(self) -> None:
        with self.lock:
            egos = self._categorize()['ego_yctc']
            self._prune_warmed_egos(egos)
            warmed = self._warmed_ego_keys()
            has_pending = any(
                (key := self._ego_attachment_key(entry)) is not None
                and key not in warmed
                and entry.get('options', {}).get('device')
                for entry in egos
            )
            if not has_pending or getattr(self, '_ego_warmup_running', False):
                return
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return
            self._ego_warmup_running = True

        def _warmup():
            attempted: set[tuple[str, str]] = set()
            try:
                from collector.devices.ego_yctc.device import EgoYctc
                while True:
                    with self.lock:
                        if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                            break
                        egos_now = self._categorize()['ego_yctc']
                        self._prune_warmed_egos(egos_now)
                        warmed_now = self._warmed_ego_keys()
                        target: tuple[tuple[str, str], str] | None = None
                        for entry in egos_now:
                            key = self._ego_attachment_key(entry)
                            dev_path = str(entry.get('options', {}).get('device') or '')
                            if key is not None and dev_path and key not in warmed_now and key not in attempted:
                                target = (key, dev_path)
                                break
                        if target is None:
                            break
                        key, device_path = target
                    attempted.add(key)
                    with self._warmup_lock:
                        with self.lock:
                            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                                break
                            if key in self._warmed_ego_keys():
                                continue
                        try:
                            cam = EgoYctc('idle_warmup_ego', device=device_path, trigger_mode='internal', warmup=True)
                            try:
                                cam.prepare()
                            finally:
                                try:
                                    cam.stop()
                                except Exception:
                                    pass
                            with self.lock:
                                self._warmed_ego_keys().add(key)
                            print(f'[board_recorder] idle ego warmup complete for {key}', flush=True)
                        except Exception as exc:
                            print(f'[board_recorder] idle ego warmup skipped for {key}: {exc}', flush=True)
            except Exception as exc:
                print(f'[board_recorder] idle ego warmup skipped: {exc}', flush=True)
            finally:
                with self.lock:
                    self._ego_warmup_running = False

        threading.Thread(target=_warmup, name='ego-idle-warmup', daemon=True).start()

    def _decxin_attachment_key(self, wrists: list[dict]) -> tuple[tuple[str, str], ...] | None:
        if not wrists:
            return None
        items: list[tuple[str, str]] = []
        for entry in wrists:
            usb_path = str(entry.get('usb_path', ''))
            if not usb_path:
                continue
            devnum_file = Path('/sys/bus/usb/devices') / usb_path / 'devnum'
            try:
                devnum = devnum_file.read_text().strip()
            except OSError:
                continue
            items.append((usb_path, devnum))
        return tuple(sorted(items)) if items else None

    def _release_warm_nori(self) -> None:
        with self._nori_lock:
            sdk = self._warm_nori
            self._warm_nori = None
            self._warm_nori_key = None
        if sdk is not None:
            try:
                from collector.devices.decxin import nori
                nori.release_session(sdk)
            except Exception as exc:
                print(f'[board_recorder] release warm nori note: {exc}', flush=True)

    def _maybe_warmup_decxin_async(self) -> None:
        with self.lock:
            cats = self._categorize()
            key = self._decxin_attachment_key(cats['decxin'])
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return
        if key is None:
            self._release_warm_nori()
            return
        with self._nori_lock:
            if self._warm_nori is not None and self._warm_nori_key == key:
                return

        def _warmup_nori():
            if not self._nori_lock.acquire(blocking=False):
                return
            try:
                with self.lock:
                    if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                        return
                    cats_now = self._categorize()
                    key_now = self._decxin_attachment_key(cats_now['decxin'])
                if key_now is None:
                    return
                if self._warm_nori is not None:
                    if self._warm_nori_key == key_now:
                        return
                    old = self._warm_nori
                    self._warm_nori = None
                    self._warm_nori_key = None
                    try:
                        from collector.devices.decxin import nori
                        nori.release_session(old)
                    except Exception:
                        pass
                from collector.devices.decxin import nori
                sdk = nori.shared_session(str(nori.default_library()))
                # Verify we are still idle; otherwise immediately hand back.
                with self.lock:
                    still_idle = (self.state == 'IDLE' and not self.preview_busy and not self.baseline_busy)
                if still_idle:
                    self._warm_nori = sdk
                    self._warm_nori_key = key_now
                    print(f'[board_recorder] idle nori warmup complete for {key_now}', flush=True)
                else:
                    nori.release_session(sdk)
            except Exception as exc:
                print(f'[board_recorder] idle nori warmup skipped: {exc}', flush=True)
            finally:
                self._nori_lock.release()

        threading.Thread(target=_warmup_nori, name='decxin-nori-warmup', daemon=True).start()

    # ---- Device inventory & profile mapping ---------------------------------

    def _categorize(self) -> dict[str, list[dict]]:
        cats: dict[str, list[dict]] = {
            'ego_yctc': [],
            'decxin': [],
            'glove': [],
            'fingertip': [],
            'umi': [],
        }
        for dev in self.scan_devices:
            t = dev.get('type')
            if t in cats:
                cats[t].append(dev)
        cats['decxin'].sort(key=lambda d: d['id'])
        cats['umi'].sort(key=lambda d: d['id'])
        return cats

    def _selected_ego(self, egos: list[dict]) -> dict | None:
        if not egos:
            return None
        selection = self.custom_selection
        if isinstance(selection, dict):
            selected_ids = selection.get('device_ids')
            if isinstance(selected_ids, (list, tuple)):
                wanted = {str(item) for item in selected_ids if item}
                for dev in egos:
                    if str(dev.get('id') or '') in wanted:
                        return dev
        return egos[0]

    def refresh(self, *, force: bool = False) -> None:
        with self.lock:
            if self.state not in ('INITIALIZING', 'IDLE') or self.preview_busy or self.baseline_busy:
                return
            has_issues = bool(self.scan_issues)
            last_mono = self._last_scan_mono
        sig = _usb_topology_signature()
        now = time.monotonic()
        if not force and sig == self.last_topology_sig:
            if not has_issues or (now - last_mono) < 5.0:
                return
        try:
            report = discover_devices()
        except Exception as exc:
            with self.lock:
                self.scan_issues = [{'error': str(exc)}]
                self._last_scan_mono = time.monotonic()
            return
        with self.lock:
            self.scan_devices = list(report.get('devices', []))
            self.scan_issues = list(report.get('issues', []))
            self._last_scan_mono = time.monotonic()
            self.last_topology_sig = sig
            self._rebuild_selectable_catalog()
            # Auto-select the richest ready profile unless the user explicitly pinned a valid one.
            opts = self._recording_options()
            ready_ids = [o['id'] for o in opts if o['ready']]
            if (self.selected_profile not in ready_ids or not self._user_selected_profile) and ready_ids:
                for preferred in ('grippers_ego', 'ego_glove_wrist', 'ego_wrist', 'ego_finger', 'ego_glove', 'ego'):
                    if preferred in ready_ids:
                        self.selected_profile = preferred
                        break
            state_now = self.state
        if state_now == 'IDLE':
            self._maybe_warmup_ego_async()
            self._maybe_warmup_decxin_async()

    def _rebuild_selectable_catalog(self) -> None:
        """Build a deterministic, compact catalog of discovered devices (max 16 for BLE v3 bitmask)."""
        cats = self._categorize()
        ordered: list[tuple[dict, str, str]] = []
        side_order = {'left': 0, 'right': 1}
        for idx, dev in enumerate(cats['ego_yctc'], 1):
            label = 'Ego 双目' if len(cats['ego_yctc']) == 1 else f'Ego 双目 {idx}'
            ordered.append((dev, label, 'ego' if idx == 1 else ''))
        for dev in sorted(cats['glove'], key=lambda d: (side_order.get(str(d.get('identity', {}).get('side', '')), 9), d['id'])):
            side = str(dev.get('identity', {}).get('side', ''))
            label = {'left': '左手套', 'right': '右手套'}.get(side, '手套')
            ordered.append((dev, label, ''))
        for dev in sorted(cats['fingertip'], key=lambda d: (side_order.get(str(d.get('identity', {}).get('side', '')), 9), d['id'])):
            side = str(dev.get('identity', {}).get('side', ''))
            label = {'left': '左指套', 'right': '右指套'}.get(side, '指套')
            ordered.append((dev, label, ''))
        for idx, dev in enumerate(cats['decxin'], 1):
            label = f'腕部相机 {idx}'
            pg = f'hand_rgb{idx}' if idx <= 2 else ''
            ordered.append((dev, label, pg))
        for idx, dev in enumerate(cats['umi'], 1):
            label = f'夹爪 {idx}'
            pg = f'gripper{idx}' if idx <= 2 else ''
            ordered.append((dev, label, pg))

        catalog: list[dict] = []
        for idx, (dev, label, pg) in enumerate(ordered[:16]):
            ident = dev.get('identity') or {}
            sn = str(ident.get('serial') or ident.get('usb_serial') or '')[:16]
            side = str(ident.get('side') or '')
            compat = _device_compat(dev)
            fw = str(compat.get('firmware') or ident.get('firmware') or '')
            cs = str(compat.get('status') or 'ok')
            cr = str(compat.get('reason') or '')
            sv = str(compat.get('supported') or '')
            wire = {
                'i': idx,
                'id': str(dev['id']),
                't': str(dev['type']),
                'l': label,
                's': side,
                'sn': sn,
                'r': cs != 'unsupported',
                'pg': pg,
            }
            if fw:
                wire['fw'] = fw
            if cs and cs != 'ok':
                wire['cs'] = cs
            if cr:
                wire['cr'] = cr
            if sv:
                wire['sv'] = sv
            catalog.append({
                'index': idx,
                'dev': dev,
                'compat': compat,
                'wire': wire,
            })
        sig = tuple(
            (item['wire']['id'], item['wire']['t'], item['wire']['s'],
             item['wire'].get('fw', ''), item['wire'].get('cs', 'ok'))
            for item in catalog
        )
        if sig != self._selectable_sig:
            self._selectable_sig = sig
            self.selectable_catalog_rev = (self.selectable_catalog_rev % 255) + 1
            if self.custom_selection is not None:
                valid_ids = {item['wire']['id'] for item in catalog}
                kept = [did for did in self.custom_selection.get('device_ids', []) if did in valid_ids]
                if not kept:
                    self.custom_selection = None
                else:
                    self.custom_selection['device_ids'] = kept
        self.selectable_catalog = catalog

    def _decode_custom_flags(self, flags: int) -> tuple[str, str, int | None]:
        sync_mode = {0: 'auto', 1: 'hardware', 2: 'software'}.get(flags & 0x03, 'auto')
        source_mode = {0: 'auto', 1: 'internal_umi', 2: 'explicit'}.get((flags >> 2) & 0x03, 'auto')
        source_index = ((flags >> 4) & 0x0F) if source_mode == 'explicit' else None
        return sync_mode, source_mode, source_index

    def _build_custom_profile(self, device_mask: int, flags: int, catalog_rev: int):
        if not self.selectable_catalog:
            self._rebuild_selectable_catalog()
        if catalog_rev != self.selectable_catalog_rev:
            raise LookupError(f'catalog_changed: 设备列表已变更，请确认勾选项后重试 (rev {catalog_rev} != {self.selectable_catalog_rev})')
        selected_items = [item for item in self.selectable_catalog if device_mask & (1 << item['index'])]
        if not selected_items:
            raise ValueError('请至少勾选一个设备')
        selected_devs = [item['dev'] for item in selected_items]
        for item in selected_items:
            compat = item.get('compat') or _device_compat(item['dev'])
            if compat.get('status') == 'unsupported':
                raise ValueError(compat.get('reason') or f"{item['wire']['l']} 固件版本不支持，禁止录制")
        selected_labels = [item['wire']['l'] for item in selected_items]
        egos = [d for d in selected_devs if d['type'] == 'ego_yctc']
        modules = [d for d in selected_devs if d['type'] != 'ego_yctc']
        umis = [d for d in modules if d['type'] == 'umi']
        decxins = [d for d in modules if d['type'] == 'decxin']

        if len(egos) > 1:
            raise ValueError('单次录制不支持多台 Ego 同时录制，请只勾选 1 台 Ego')

        sync_mode, source_mode, source_index = self._decode_custom_flags(flags)
        source_entry = None
        selected_by_index = {item['index']: item for item in selected_items}
        if source_mode == 'explicit' and source_index is not None:
            chosen = selected_by_index.get(source_index)
            if chosen is None:
                raise ValueError('所选同步源不在已勾选设备中，请重新选择')
            chosen_type = chosen['dev'].get('type')
            if chosen_type == 'ego_yctc':
                source_entry = self._ego_source_entry(chosen['dev'])
            elif chosen_type == 'umi':
                if egos:
                    raise ValueError('已勾选独立 Ego 相机时不能同时把夹爪内置双目设为同步源')
                if len(umis) != 1:
                    raise ValueError('仅单夹爪录制时可使用夹爪内置双目作为同步源')
                source_entry = None
            else:
                raise ValueError(f"{chosen['wire']['l']} 不能作为主同步源")
        elif egos and source_mode != 'internal_umi':
            source_entry = self._ego_source_entry(egos[0])
        elif egos and source_mode == 'internal_umi':
            raise ValueError('单夹爪内置双目模式下不能同时勾选独立 Ego 相机')

        resolved_sync_mode = None
        if umis:
            if len(umis) >= 2 and source_entry is None:
                raise ValueError('多夹爪录制需要勾选 Ego 双目作为共享同步源')
            if sync_mode == 'auto':
                resolved_sync_mode = 'hardware' if source_entry is not None else 'software'
            else:
                resolved_sync_mode = sync_mode
        elif decxins:
            resolved_sync_mode = sync_mode if sync_mode in ('hardware', 'software') else 'hardware'

        prof = profile_from_devices(modules, source=source_entry, sync_mode=resolved_sync_mode)
        if decxins:
            prof.settings.quiet_s = 0.8
        prof.settings.drain_s = 0.35
        prof.settings.fail_fast_on_gap = True
        summary = ' + '.join(selected_labels)
        meta = {
            'version': 1,
            'device_ids': [item['wire']['id'] for item in selected_items],
            'labels': selected_labels,
            'summary': summary,
            'sync_mode': sync_mode,
            'source_mode': source_mode,
            'source_index': source_index,
            'mask': device_mask,
            'flags': flags,
            'rev': catalog_rev,
        }
        return prof, selected_devs, meta

    def _recording_options(self) -> list[dict]:
        cats = self._categorize()
        has_ego = bool(cats['ego_yctc'])
        gloves = cats['glove']
        fingers = cats['fingertip']
        wrists = cats['decxin']
        umis = cats['umi']
        busy = self.baseline_busy or self.preview_busy

        # Never touch the SD card from the heartbeat while the SDK is busy.
        if self.state in CAPTURE_STATES:
            sd_ok, _, sd_err = _sd_recording_gate(self._recording_sd)
        else:
            sd_ok, _, sd_err = _sd_recording_gate()

        def _first_unsupported(devs: list[dict]) -> str:
            for d in devs:
                c = _device_compat(d)
                if c.get('status') == 'unsupported':
                    return str(c.get('reason') or '外设固件版本不支持，禁止录制')
            return ''

        def opt(pid: str, title: str, ready: bool, reason: str = '', devs: list[dict] | None = None) -> dict:
            if busy:
                return {'id': pid, 'title': title, 'ready': False,
                        'reason': '正在采集基线' if self.baseline_busy else '正在预览抓拍'}
            if not sd_ok and sd_err == SD_FAT32_BLOCK_REASON:
                return {'id': pid, 'title': title, 'ready': False, 'reason': sd_err}
            if ready and devs:
                bad = _first_unsupported(devs)
                if bad:
                    return {'id': pid, 'title': title, 'ready': False, 'reason': bad}
            return {'id': pid, 'title': title, 'ready': bool(ready), 'reason': '' if ready else reason}

        options: list[dict] = []
        if has_ego:
            options.append(opt('ego', '单 ego', True, '', cats['ego_yctc']))
        if gloves:
            options.append(opt(
                'ego_glove', 'ego＋手套', has_ego,
                '等待 ego 相机', [*cats['ego_yctc'], *gloves],
            ))
        if fingers:
            options.append(opt(
                'ego_finger', 'ego＋指套', has_ego,
                '等待 ego 相机', [*cats['ego_yctc'], *fingers],
            ))
        if wrists:
            options.append(opt(
                'ego_wrist', 'ego＋腕部', has_ego,
                '等待 ego 相机', [*cats['ego_yctc'], *wrists],
            ))
        if gloves and wrists:
            options.append(opt(
                'ego_glove_wrist', 'ego＋手套＋腕部',
                has_ego,
                '等待 ego 相机', [*cats['ego_yctc'], *gloves, *wrists],
            ))
        if umis:
            umi_ready = (len(umis) == 1) or (len(umis) >= 2 and has_ego)
            if len(umis) >= 2:
                umi_title = '夹爪1＋夹爪2＋ego'
            elif has_ego:
                umi_title = '夹爪1＋ego'
            else:
                umi_title = '单夹爪'
            umi_opt = opt(
                'grippers_ego', umi_title, umi_ready,
                '多夹爪需要外部 ego 同步源',
            )
            umi_opt['ego_source'] = 'ego/yctc' if has_ego else 'gripper1/yctc'
            options.append(umi_opt)
        return options

    def _build_profile(self, profile_id: str):
        cats = self._categorize()
        egos = cats['ego_yctc']
        gloves = cats['glove']
        fingers = cats['fingertip']
        wrists = cats['decxin']
        umis = cats['umi']

        self._prune_warmed_egos(egos)

        def _source_with_warmup(ego_entry: dict) -> dict:
            return self._ego_source_entry(ego_entry)

        def _assert_supported(devs: list[dict]) -> None:
            for d in devs:
                c = _device_compat(d)
                if c.get('status') == 'unsupported':
                    raise RuntimeError(c.get('reason') or '外设固件版本不支持，禁止录制')

        if profile_id == 'ego':
            if not egos:
                raise RuntimeError('未检测到 ego 相机')
            _assert_supported([egos[0]])
            prof = profile_from_devices([], source=_source_with_warmup(egos[0]))
        elif profile_id == 'ego_glove':
            if not egos or not gloves:
                raise RuntimeError('ego＋手套需要 ego 与至少一只手套')
            _assert_supported([egos[0], *gloves])
            prof = profile_from_devices(gloves, source=_source_with_warmup(egos[0]))
        elif profile_id == 'ego_finger':
            if not egos or not fingers:
                raise RuntimeError('ego＋指套需要 ego 与至少一只指套')
            _assert_supported([egos[0], *fingers])
            prof = profile_from_devices(fingers, source=_source_with_warmup(egos[0]))
        elif profile_id == 'ego_wrist':
            if not egos or not wrists:
                raise RuntimeError('ego＋腕部需要 ego 与至少一台腕部 RGB 相机')
            _assert_supported([egos[0], *wrists])
            prof = profile_from_devices(wrists, source=_source_with_warmup(egos[0]))
            # 0.8s still proves >=24 silent 30Hz periods while overlapping ego's 1.3s settle_s.
            prof.settings.quiet_s = 0.8
        elif profile_id == 'ego_glove_wrist':
            if not egos or not gloves or not wrists:
                raise RuntimeError('ego＋手套＋腕部需要 ego、手套与至少一台腕部 RGB 相机')
            _assert_supported([egos[0], *gloves, *wrists])
            prof = profile_from_devices([*gloves, *wrists], source=_source_with_warmup(egos[0]))
            # 0.8s still proves >=24 silent 30Hz periods while overlapping ego's 1.3s settle_s.
            prof.settings.quiet_s = 0.8
        elif profile_id == 'grippers_ego':
            if not umis:
                raise RuntimeError('未检测到 UMI 夹爪')
            if egos:
                prof = profile_from_devices(umis, source=_source_with_warmup(egos[0]), sync_mode='hardware')
            elif len(umis) == 1:
                prof = profile_from_devices(umis, source=None, sync_mode='software')
            else:
                raise RuntimeError('双夹爪需要外部 ego 同步源')
        else:
            raise ValueError(f'未知录制模式: {profile_id}')
        prof.settings.drain_s = 0.35
        prof.settings.fail_fast_on_gap = True
        return prof

    # ---- Status JSON (compatible with bt_gatt_server / phone App) -----------

    def _glove_init_status(self) -> dict:
        cats = self._categorize()
        hands_list = cats['glove'] or cats['fingertip']
        family = 'glove' if cats['glove'] else 'finger' if cats['fingertip'] else 'none'
        by_side: dict[str, dict] = {}
        for dev in hands_list:
            ident = dev.get('identity', {})
            side = ident.get('side')
            if side in ('left', 'right'):
                by_side[side] = dev

        def hand_entry(side: str) -> dict:
            dev = by_side.get(side)
            if dev is None:
                return {
                    'present': False, 'ready': False, 'state': 'absent',
                    'serial': '', 'firmware': '', 'kind': '', 'sync_mode': '',
                    'ready_count': 0, 'fresh_count': 0, 'age_ms': None, 'error': '',
                }
            ident = dev.get('identity', {})
            is_finger = dev['type'] == 'fingertip'
            compat = _device_compat(dev)
            return {
                'present': True, 'ready': compat.get('status') != 'unsupported', 'state': 'ready',
                'serial': str(ident.get('usb_serial', '')),
                'firmware': str(compat.get('firmware') or ident.get('firmware', '')),
                'compat_status': str(compat.get('status') or 'ok'),
                'compat_reason': str(compat.get('reason') or ''),
                'supported_versions': str(compat.get('supported') or ''),
                'kind': 'fingertip' if is_finger else 'tactile_imu',
                'sync_mode': 'fsin' if is_finger else 'software',
                'ready_count': 1 if is_finger else 16,
                'fresh_count': 1 if is_finger else 16,
                'age_ms': 0,
                'error': str(compat.get('reason') or '') if compat.get('status') == 'unsupported' else '',
            }

        left, right = hand_entry('left'), hand_entry('right')
        has_hands = bool(hands_list)
        can_record = (not self.baseline_busy) and (
            has_hands or bool(cats['ego_yctc']) or bool(cats['umi'])
        )
        device_profile = (
            'stereo_glove' if cats['glove'] else
            'stereo_fingertip' if cats['fingertip'] else
            'stereo_only'
        )
        if self.baseline_busy:
            reason = 'initializing'
        elif has_hands:
            reason = 'ready'
        else:
            reason = 'no_gloves'
        return {
            'version': 1,
            'policy': 'sdk75',
            'can_record': can_record,
            'reason': reason,
            'device_profile': device_profile,
            'left': left,
            'right': right,
            'detected_devices': [
                {'id': d['id'], 'type': d['type'], 'side': d.get('identity', {}).get('side', '')}
                for d in hands_list
            ],
        }

    def _lookup_baseline_for(self, dev: dict) -> dict | None:
        side = str(dev.get('identity', {}).get('side', ''))
        serial = str(dev.get('identity', {}).get('usb_serial', ''))
        name = f"{dev['type']}_{side}"
        cached = self.baselines.get(name)
        if cached and cached.get('available'):
            c_serial = str(cached.get('serial') or cached.get('serial_number') or '')
            if not serial or not c_serial or c_serial == serial:
                return cached
        if serial:
            disk_path = BASELINE_CACHE_DIR / f'{serial}.json'
            if disk_path.is_file():
                try:
                    loaded = json.loads(disk_path.read_text(encoding='utf-8'))
                    if isinstance(loaded, dict) and loaded.get('available'):
                        self.baselines[name] = loaded
                        return loaded
                except Exception:
                    pass
        return None

    def _adc_baseline_status(self) -> dict:
        cats = self._categorize()
        hands_list = [*cats['glove'], *cats['fingertip']]
        by_side: dict[str, dict] = {}
        for d in hands_list:
            side = d.get('identity', {}).get('side')
            if side in ('left', 'right') and side not in by_side:
                by_side[side] = d

        def entry(side: str) -> dict:
            dev = by_side.get(side)
            if dev is None:
                return {'present': False, 'serial': '', 'frames': 0, 'saved': False, 'ready': False}
            serial = str(dev.get('identity', {}).get('usb_serial', ''))
            if self.baseline_busy:
                return {
                    'present': True,
                    'serial': serial,
                    'frames': 0,
                    'saved': False,
                    'ready': False,
                }
            cached = self._lookup_baseline_for(dev)
            saved = bool(cached and cached.get('available'))
            return {
                'present': True,
                'serial': serial,
                'frames': 10 if saved else 0,
                'saved': saved,
                'ready': saved,
            }

        return {
            'version': 1,
            'supported': bool(hands_list),
            'busy': bool(self.baseline_busy),
            'target_frames': 10,
            'error': self.baseline_error,
            'left': entry('left'),
            'right': entry('right'),
        }

    def _devices_status(self) -> dict:
        cats = self._categorize()
        active_ego = self._selected_ego(cats['ego_yctc'])
        has_ego = active_ego is not None
        umis = cats['umi']
        ego_compat = _device_compat(active_ego) if active_ego is not None else {}
        ego_supported = ego_compat.get('status') != 'unsupported' if has_ego else False
        ego_state = (
            'recording' if self.state == 'RECORDING' and has_ego
            else ('ready' if (has_ego and ego_supported) else ('unsupported' if has_ego else 'missing'))
        )
        ego_entry: dict = {
            'connected': has_ego,
            'ready': has_ego and ego_supported,
            'state': ego_state,
        }
        if has_ego:
            if ego_compat.get('firmware'):
                ego_entry['firmware'] = str(ego_compat['firmware'])
            ego_entry['compat_status'] = str(ego_compat.get('status') or 'ok')
            if ego_compat.get('reason'):
                ego_entry['compat_reason'] = str(ego_compat['reason'])
            if ego_compat.get('supported'):
                ego_entry['supported_versions'] = str(ego_compat['supported'])
        devices: dict[str, dict] = {
            'ego': ego_entry,
        }
        selected_umi = self.selected_profile in ('grippers', 'grippers_ego')
        for idx in (1, 2):
            if len(umis) >= idx:
                umi = umis[idx - 1]
                comps = umi.get('components') or {}
                all_present = all(
                    bool(comps.get(k))
                    for k in ('stereo', 'rgb', 'tactile_left', 'tactile_right', 'controller')
                )
                state = (
                    'recording' if self.state == 'RECORDING' and selected_umi and all_present
                    else ('ready' if all_present else 'incomplete')
                )
                devices[f'gripper{idx}'] = {
                    'connected': True,
                    'ready': all_present,
                    'state': state,
                }
            else:
                devices[f'gripper{idx}'] = {
                    'connected': False,
                    'ready': False,
                    'state': 'missing',
                }
        return devices

    def _components_status(self) -> dict:
        cats = self._categorize()
        has_ego = bool(cats['ego_yctc'])
        wrists = cats['decxin']
        umis = cats['umi']
        result = {
            'ego/yctc': {
                'connected': has_ego,
                'ready': has_ego,
                'selected': True,
                'state': 'recording' if self.state == 'RECORDING' and has_ego else ('ready' if has_ego else 'disconnected'),
                'received_frames': self.stream_counts.get('ego/stereo', 0),
            }
        }
        if umis:
            selected_umi = self.selected_profile in ('grippers', 'grippers_ego')
            comp_map = (
                ('yctc', 'stereo', 'stereo'),
                ('rgb', 'rgb', 'rgb'),
                ('tactile_left', 'tactile_left', 'tactile_left'),
                ('tactile_right', 'tactile_right', 'tactile_right'),
                ('grip', 'controller', 'state'),
            )
            for idx, umi in enumerate(umis[:2], start=1):
                comps = umi.get('components') or {}
                for comp_key, sdk_key, stream_suffix in comp_map:
                    present = bool(comps.get(sdk_key))
                    stream = f'umi{idx}/{stream_suffix}'
                    received = self.stream_counts.get(stream, 0)
                    if not received and comp_key == 'yctc':
                        received = self.stream_counts.get(f'gripper{idx}/stereo', 0)
                    result[f'gripper{idx}/{comp_key}'] = {
                        'connected': present,
                        'ready': present,
                        'selected': selected_umi,
                        'state': (
                            'recording' if self.state == 'RECORDING' and selected_umi and present
                            else ('ready' if present else 'missing')
                        ),
                        'received_frames': received,
                    }
        if wrists or not umis:
            for idx in (1, 2):
                connected = len(wrists) >= idx
                key = f'hand_rgb{idx}/rgb'
                stream = f'wrist{idx}/image'
                selected = self.selected_profile in ('ego_glove_wrist', 'ego_wrist')
                result[key] = {
                    'connected': connected,
                    'ready': connected,
                    'selected': selected,
                    'state': 'recording' if self.state == 'RECORDING' and selected and connected else ('ready' if connected else 'disconnected'),
                    'sync_mode': 'external_trigger',
                    'received_frames': self.stream_counts.get(stream, 0),
                }
        return result

    def collector_status(self) -> dict:
        with self.lock:
            cats = self._categorize()
            has_ego = bool(cats['ego_yctc'])
            wrists = cats['decxin']
            now = time.monotonic_ns()
            if self.state == 'RECORDING' and self.recording_start_ns is not None:
                elapsed = max(0, (now - self.recording_start_ns) // 1_000_000)
            else:
                elapsed = self.elapsed_ms
            preview_targets = []
            if has_ego:
                preview_targets.append('ego.yctc')
            for idx, umi in enumerate(cats['umi'][:2], start=1):
                comps = umi.get('components') or {}
                for comp_key, sdk_key in (
                    ('yctc', 'stereo'),
                    ('rgb', 'rgb'),
                    ('tactile_left', 'tactile_left'),
                    ('tactile_right', 'tactile_right'),
                ):
                    if comps.get(sdk_key):
                        preview_targets.append(f'gripper{idx}.{comp_key}')
            for idx in range(1, min(2, len(wrists)) + 1):
                preview_targets.append(f'hand_rgb{idx}.rgb')
            if self.state in CAPTURE_STATES:
                next_take = max(self._cached_next_take, self.current_take + 1)
            else:
                next_take = _next_take_index(self.record_root) if _sd_mounted() else 1
                self._cached_next_take = next_take
            return {
                'state': self.state,
                'selected_profile': self.selected_profile,
                'current_take': self.current_take,
                'next_take': next_take,
                'index': self.current_take,
                'path': self.path,
                'output_root': str(self.record_root),
                'last_error': self.last_error,
                'last_error_code': self.last_error_code,
                'pid': os.getpid(),
                'proc_start_ticks': self.proc_ticks,
                'boot_id': self.boot_id,
                'instance': self.instance,
                'recording_clock_id': self.instance,
                'recording_elapsed_ms': elapsed,
                'stop_reason': self.stop_reason,
                'recording_sd': self._recording_sd if self.state in CAPTURE_STATES else None,
                'ego_ready': has_ego,
                'ego_preview_available': has_ego,
                'preview_busy': self.preview_busy,
                'extensions_version': 1,
                'preview_version': 2,
                'preview_targets': preview_targets,
                'devices': self._devices_status(),
                'components': self._components_status(),
                'recording_options': self._recording_options(),
                'selectable_devices': [item['wire'] for item in self.selectable_catalog],
                'selectable_catalog_rev': self.selectable_catalog_rev,
                'custom_selection': self.custom_selection,
                'hand_rgb': {'connected': len(wrists), 'required': 2},
                'umi_count': len(cats['umi']),
                'board': self.board.summary() if self.board is not None else {'model': 'unknown'},
                'indicator': self.led.snapshot() if self.led is not None else {'state': 'disabled', 'faults': []},
                'service_version': BOARD_SERVICE_VERSION,
                'sdk_version': _sdk_version(),
                'glove_init': self._glove_init_status(),
                'adc_baseline': self._adc_baseline_status(),
                'camera_timing': {'version': 1, 'supported': False},
                'persistent_device_owner': True,
                'postprocessing_automatic': False,
                'quality_check_automatic': False,
            }

    def hub_status(self) -> dict:
        collector = self.collector_status()
        cats = self._categorize()
        family = (
            'gripper' if cats['umi'] else
            'glove' if cats['glove'] else
            'finger' if cats['fingertip'] else
            'none'
        )
        return {
            'pid': os.getpid(),
            'boot_id': self.boot_id,
            'backend': 'sdk',
            'sdk_name': 'collector-unified-sdk',
            'heartbeat_mono_ns': time.monotonic_ns(),
            'peripheral_family': family,
            'warning': '; '.join(i.get('error', str(i)) for i in self.scan_issues[:3]),
            'state': collector['state'],
            'recording_options': collector['recording_options'],
            'glove_init': collector['glove_init'],
            'collector': collector,
        }

    def emit(self) -> None:
        self._sync_led()
        with self._emit_lock:
            hub = self.hub_status()
            # These ephemeral snapshots on /run do not need disk barriers.
            atomic_write_json(HUB_RUN / 'status.json', hub, durable=False)
            atomic_write_json(WRIST_RUN / 'status.json', hub['collector'], durable=False)

    # ---- Recording / Baseline / Preview / Time actions ----------------------

    def _prepare_nori_if_needed(self, uses_decxin: bool) -> None:
        if not uses_decxin:
            return
        with self.lock:
            cur_decxin_key = self._decxin_attachment_key(self._categorize()['decxin'])
        with self._nori_lock:
            if self._warm_nori is not None and self._warm_nori_key != cur_decxin_key:
                stale = self._warm_nori
                self._warm_nori = None
                self._warm_nori_key = None
                try:
                    from collector.devices.decxin import nori
                    nori.release_session(stale)
                except Exception:
                    pass
            elif self._warm_nori is None and cur_decxin_key is not None:
                try:
                    from collector.devices.decxin import nori
                    self._warm_nori = nori.shared_session(str(nori.default_library()))
                    self._warm_nori_key = cur_decxin_key
                except Exception:
                    pass

    def _start_recording(self, profile_id: str) -> dict:
        if profile_id not in VALID_PROFILES:
            return {'ok': False, 'code': 'invalid_profile', 'error': f'Unsupported profile {profile_id}'}
        sd_ok, sd_code, sd_err = _sd_recording_gate()
        if not sd_ok:
            self._signal_led_error()
            return {'ok': False, 'code': sd_code, 'error': sd_err}

        # Wait if one-time boot/hotplug idle ego warmup is still finishing.
        with self._warmup_lock:
            pass
        self.refresh(force=False)
        uses_decxin = profile_id in ('ego_glove_wrist', 'ego_wrist')
        self._prepare_nori_if_needed(uses_decxin)
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'error': f'Recorder is busy ({self.state})'}
            try:
                profile = self._build_profile(profile_id)
                egos_now = self._categorize()['ego_yctc']
                ego_source_key = self._ego_attachment_key(egos_now[0]) if egos_now else None
            except Exception as exc:
                return {'ok': False, 'code': 'device_unavailable', 'error': str(exc)}
            self.selected_profile = profile_id
            self.custom_selection = None
        return self._launch_recording(profile, profile_label=profile_id, uses_decxin=uses_decxin, ego_source_key=ego_source_key)

    def _start_recording_custom(self, device_mask: int, flags: int, catalog_rev: int) -> dict:
        sd_ok, sd_code, sd_err = _sd_recording_gate()
        if not sd_ok:
            self._signal_led_error()
            return {'ok': False, 'code': sd_code, 'error': sd_err}
        with self._warmup_lock:
            pass
        self.refresh(force=False)
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'error': f'Recorder is busy ({self.state})'}
            try:
                profile, selected_devs, meta = self._build_custom_profile(device_mask, flags, catalog_rev)
            except LookupError as exc:
                return {'ok': False, 'code': 'catalog_changed', 'error': str(exc)}
            except Exception as exc:
                return {'ok': False, 'code': 'device_unavailable', 'error': str(exc)}
            uses_decxin = any(d.get('type') == 'decxin' for d in selected_devs)
            source_ego = next((d for d in selected_devs if d.get('type') == 'ego_yctc'), None)
            ego_source_key = self._ego_attachment_key(source_ego)
            self.custom_selection = meta
        self._prepare_nori_if_needed(uses_decxin)
        return self._launch_recording(profile, profile_label='custom', uses_decxin=uses_decxin, ego_source_key=ego_source_key)

    def _launch_recording(
        self,
        profile,
        *,
        profile_label: str,
        uses_decxin: bool,
        ego_source_key: tuple[str, str] | None = None,
    ) -> dict:
        # Recheck after discovery and warmup. Cache the initial snapshot for BLE.
        sd = _sd_mount_info()
        sd_ok, sd_code, sd_err = _sd_recording_gate(sd)
        if not sd_ok:
            return {'ok': False, 'code': sd_code, 'error': sd_err}
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'error': f'Recorder is busy ({self.state})'}

            record_root = self.record_root
            record_root.mkdir(parents=True, exist_ok=True)
            take = _next_take_index(record_root)
            pending = record_root / f'{take:03d}.pending'
            final = record_root / f'{take:03d}'

            self.current_take = take
            self._recording_sd = sd
            self.stop_reason = None
            self.path = str(final)
            self.last_error = ''
            self.last_error_code = ''
            self._sticky_fault = ''
            self.stream_counts = {}
            self.recording_start_ns = None
            self.elapsed_ms = 0
            self.state = 'ARMING'
            self.cancel_event = threading.Event()
            cancel = self.cancel_event
            baselines_map: dict[str, dict] = {}
            cats_now = self._categorize()
            for dev in [*cats_now['glove'], *cats_now['fingertip']]:
                side = str(dev.get('identity', {}).get('side', ''))
                matched = self._lookup_baseline_for(dev)
                if matched:
                    baselines_map[f"{dev['type']}_{side}"] = matched
            baselines = baselines_map or None

        self.emit()
        started_signal = threading.Event()
        start_error: list[str] = []

        def on_notify(kind: str, payload: dict) -> None:
            release_nori = False
            should_emit = True
            with self.lock:
                if kind == 'stage':
                    stage = payload.get('stage', '')
                    if stage == 'modules' and uses_decxin:
                        release_nori = True
                    elif stage == 'recording' and not cancel.is_set():
                        self.state = 'RECORDING'
                        if self.recording_start_ns is None:
                            self.recording_start_ns = time.monotonic_ns()
                        started_signal.set()
                    elif stage in ('stopping', 'finished'):
                        self.state = 'FLUSHING'
                elif kind == 'counts':
                    counts = payload.get('counts')
                    if isinstance(counts, dict):
                        self.stream_counts = {str(k): int(v) for k, v in counts.items()}
                    was_arming = (self.state == 'ARMING')
                    if was_arming:
                        self.state = 'RECORDING'
                        if self.recording_start_ns is None:
                            self.recording_start_ns = time.monotonic_ns()
                        started_signal.set()
                    # The heartbeat publishes counts independently of frame arrival.
                    should_emit = was_arming
                elif kind == 'error':
                    msg = str(payload.get('message') or '').strip()
                    if msg:
                        self.last_error = msg[:240]
                        self.last_error_code = 'recording_failed'
                        if not started_signal.is_set() and not start_error:
                            start_error.append(self.last_error)
            if release_nori:
                self._release_warm_nori()
            if should_emit:
                self.emit()

        def worker() -> None:
            manifest = None
            error_text = ''
            try:
                # Ensure any idle ego warmup spawned just before state left IDLE has exited.
                with self._warmup_lock:
                    pass
                manifest = sdk_record(
                    profile,
                    pending,
                    duration_s=86400.0,
                    cancel=cancel,
                    notify=on_notify,
                    log=lambda msg: print(f'[sdk] {msg}', flush=True),
                    output_format='reference',
                    baselines=baselines,
                )
                with self.lock:
                    self.state = 'FLUSHING'
                    if self.stop_reason:
                        manifest['stop_reason'] = dict(self.stop_reason)
                if manifest.get('status') == 'complete':
                    os.replace(pending, final)
                    atomic_write_json(record_root / f'{take:03d}.session.manifest.json', manifest)
                    if ego_source_key is not None:
                        with self.lock:
                            self._warmed_ego_keys().add(ego_source_key)
                else:
                    errs = manifest.get('errors') or ['recording did not complete']
                    error_text = '; '.join(str(e) for e in errs)
            except Exception as exc:
                error_text = f'{type(exc).__name__}: {exc}'
                if not started_signal.is_set():
                    start_error.append(error_text)
            finally:
                try:
                    os.sync()
                except OSError as exc:
                    error_text = error_text or f'sync failed: {exc}'
                if uses_decxin:
                    self._release_warm_nori()
                started_signal.set()
                with self.lock:
                    if self.recording_start_ns is not None and not self.elapsed_ms:
                        self.elapsed_ms = max(0, (time.monotonic_ns() - self.recording_start_ns) // 1_000_000)
                    if error_text:
                        self.last_error = error_text[:240]
                        self.last_error_code = 'recording_failed'
                    self.state = 'IDLE'
                    self.cancel_event = None
                    self.worker_thread = None
                self.emit()
                if error_text:
                    abort_fault = (
                        IndicatorState.FAULT_FLUSH_FAILED
                        if (manifest is not None and manifest.get('status') == 'complete')
                        else IndicatorState.FAULT_RECORDING_ABORTED
                    ) if IndicatorState is not None else ''
                    self._signal_led_error(pulses=3, sticky_fault=abort_fault)
                self._maybe_warmup_ego_async()
                if uses_decxin:
                    self._maybe_warmup_decxin_async()

        thread = threading.Thread(target=worker, name=f'sdk-take-{take:03d}', daemon=True)
        with self.lock:
            self.worker_thread = thread
        thread.start()

        # Wait briefly for arming to either enter RECORDING or fail fast.
        started_signal.wait(timeout=15.0)
        if start_error:
            self._signal_led_error()
            return {'ok': False, 'code': 'start_failed', 'error': start_error[0], 'state': self.state}
        return {
            'ok': True,
            'state': self.state,
            'profile': profile_label,
            'take': take,
            'path': str(final),
        }

    def _stop_recording(self, *, wait_s: float = 0.5, expected_cancel=None, reason=None) -> dict:
        with self.lock:
            # A slow statvfs may return after manual stop, even during a later take.
            if expected_cancel is not None:
                if self.cancel_event is not expected_cancel or self.state != 'RECORDING':
                    return {'ok': True, 'already_stopped': True}
                self.stop_reason = reason
            if self.state not in CAPTURE_STATES or self.cancel_event is None:
                return {
                    'ok': True,
                    'code': 'ok',
                    'state': self.state,
                    'current_take': self.current_take,
                    'path': self.path,
                    'last_error': self.last_error,
                    'already_stopped': True,
                }
            if self.recording_start_ns is not None and not self.elapsed_ms:
                self.elapsed_ms = max(0, (time.monotonic_ns() - self.recording_start_ns) // 1_000_000)
            self.state = 'FLUSHING'
            self.cancel_event.set()
            thread = self.worker_thread
        self.emit()
        if thread is not None and wait_s > 0:
            thread.join(timeout=wait_s)
        with self.lock:
            if self.state == 'FLUSHING':
                return {
                    'ok': True,
                    'code': 'cancelling',
                    'state': self.state,
                    'current_take': self.current_take,
                    'take': self.current_take,
                    'path': self.path,
                    'last_error': '',
                    'error': '',
                }
            ok = not bool(self.last_error) and self.state == 'IDLE'
            return {
                'ok': ok,
                'code': 'ok' if ok else 'stop_failed',
                'state': self.state,
                'current_take': self.current_take,
                'take': self.current_take,
                'path': self.path,
                'last_error': self.last_error,
                'error': self.last_error,
            }

    def _run_baseline(self) -> dict:
        self.refresh(force=False)
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'error': f'Recorder is busy ({self.state})'}
            cats = self._categorize()
            hands = [*cats['glove'], *cats['fingertip']]
            if not hands:
                return {'ok': False, 'code': 'no_hands', 'error': '未检测到手套或指套'}
            egos = cats['ego_yctc']
            source = egos[0] if egos else None
            profile = profile_from_devices(hands, source=source)
            self.baseline_busy = True
            self.baseline_error = ''
        self.emit()
        try:
            with self._warmup_lock:
                pass
            acquired = acquire_baselines(profile, samples=30, log=lambda m: print(f'[baseline] {m}', flush=True))
            BASELINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            for dev_name, doc in acquired.items():
                serial = str(doc.get('serial') or doc.get('serial_number') or '')
                if serial and doc.get('available'):
                    try:
                        atomic_write_json(BASELINE_CACHE_DIR / f'{serial}.json', doc)
                    except Exception:
                        pass
            with self.lock:
                self.baselines.update(acquired)
                take = self.current_take
                path = self.path
            return {
                'ok': True,
                'code': 'baseline_saved',
                'state': 'IDLE',
                'current_take': take,
                'path': path,
                'last_error': '',
                'last_error_code': '',
                'devices': list(acquired.keys()),
            }
        except Exception as exc:
            with self.lock:
                self.baseline_error = str(exc)[:200]
            return {'ok': False, 'code': 'baseline_failed', 'error': str(exc)}
        finally:
            with self.lock:
                self.baseline_busy = False
            self.emit()

    def _capture_preview(self, request_id: str, target: str) -> dict:
        valid_targets = {
            'ego.yctc',
            'hand_rgb1.rgb', 'hand_rgb2.rgb',
            'gripper1.yctc', 'gripper1.rgb', 'gripper1.tactile_left', 'gripper1.tactile_right',
            'gripper2.yctc', 'gripper2.rgb', 'gripper2.tactile_left', 'gripper2.tactile_right',
        }
        if target not in valid_targets:
            return {'ok': False, 'code': 'invalid_target', 'error': f'Unsupported target {target}'}
        self.refresh(force=False)
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'error': f'Recorder is busy ({self.state})'}
            cats = self._categorize()
            kind = ''
            dev_path = ''
            if target == 'ego.yctc':
                ego = self._selected_ego(cats['ego_yctc'])
                if ego is None:
                    return {'ok': False, 'code': 'ego_unavailable', 'error': '未检测到 ego 相机'}
                kind = 'yctc'
                dev_path = str(ego['options']['device'])
            elif target in ('hand_rgb1.rgb', 'hand_rgb2.rgb'):
                slot = 0 if target == 'hand_rgb1.rgb' else 1
                if len(cats['decxin']) <= slot:
                    return {'ok': False, 'code': 'rgb_unavailable', 'error': f'未检测到 {target}'}
                kind = 'decxin'
                dev_path = str(cats['decxin'][slot]['options']['device'])
            else:
                group, cam_name = target.split('.', 1)
                slot = 0 if group == 'gripper1' else 1
                if len(cats['umi']) <= slot:
                    return {'ok': False, 'code': 'gripper_unavailable', 'error': f'未检测到 {group}'}
                umi = cats['umi'][slot]
                comps = umi.get('components') or {}
                opts = umi.get('options') or {}
                if cam_name == 'yctc':
                    stereo = comps.get('stereo') or {}
                    dev_path = str(stereo.get('path') or stereo.get('device') or '')
                    kind = 'yctc'
                elif cam_name == 'rgb':
                    rgb = comps.get('rgb') or {}
                    dev_path = str(opts.get('rgb_device') or rgb.get('path') or rgb.get('device') or '')
                    kind = 'decxin'
                elif cam_name in ('tactile_left', 'tactile_right'):
                    tac = comps.get(cam_name) or {}
                    dev_path = str(opts.get(cam_name) or tac.get('path') or tac.get('device') or '')
                    kind = 'tactile'
                if not dev_path:
                    return {'ok': False, 'code': 'camera_unavailable', 'error': f'未检测到 {target}'}
            self.preview_busy = True
            self.preview_target = target
        self.emit()

        captured_at = time.monotonic_ns()
        preview_name = 'preview_' + target.replace('.', '_')
        tmp_raw = WRIST_RUN / f'preview-{request_id}.raw'
        tmp_glob_prefix = f'preview-{request_id}-f'
        try:
            if kind == 'yctc':
                # Avoid colliding with one-time boot/hotplug idle ego warmup.
                with self._warmup_lock:
                    pass
                from collector.devices.ego_yctc.device import EgoYctc
                cam = EgoYctc(preview_name, device=dev_path, trigger_mode='internal', warmup=False)
                packets: list[bytes] = []
                try:
                    cam.prepare()
                    cam.start()
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() < deadline and len(packets) < 8:
                        try:
                            pkt = cam.read(0.5)
                            packets.append(pkt.payload)
                            captured_at = pkt.host_ns
                        except TimeoutError:
                            continue
                finally:
                    cam.stop()
                if not packets:
                    raise TimeoutError('preview_timeout')
                raw_bytes = b''.join(packets)
                width, codec, vf, max_frames = 800, 'h264', 'scale=800:300', 2
            elif kind == 'decxin':
                from collector.devices.decxin.device import Decxin
                cam = Decxin(
                    preview_name,
                    device=dev_path,
                    sync_mode='software',
                    mode_fps=30.0,
                    nominal_hz=30.0,
                    exposure_us=5000,
                )
                frame_bytes = b''
                try:
                    try:
                        cam.prepare()
                    finally:
                        self._release_warm_nori()
                    cam.start()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        try:
                            pkt = cam.read(0.5)
                            if pkt.payload:
                                frame_bytes = pkt.payload
                                captured_at = pkt.host_ns
                                break
                        except TimeoutError:
                            continue
                finally:
                    cam.stop()
                if not frame_bytes:
                    raise TimeoutError('preview_timeout')
                raw_bytes = frame_bytes
                width, codec, vf, max_frames = 400, 'mjpeg', 'scale=400:300', 1
            else:
                from collector.platforms.camera import tactile_capture
                cap = tactile_capture(dev_path, 640, 480, 30)
                frame_bytes = b''
                try:
                    cap.prepare()
                    cap.start()
                    deadline = time.monotonic() + 5.0
                    got = 0
                    while time.monotonic() < deadline:
                        raw = cap.read(0.5)
                        if raw is not None and raw.payload:
                            frame_bytes = raw.payload
                            captured_at = raw.received_monotonic_ns
                            got += 1
                            if got >= 2:
                                break
                finally:
                    cap.close()
                if not frame_bytes:
                    raise TimeoutError('preview_timeout')
                raw_bytes = frame_bytes
                width, codec, vf, max_frames = 400, 'mjpeg', 'scale=400:300', 1

            # Board's minimal /usr/bin/ffmpeg enables only file protocol, image2 muxer,
            # and scale filter (no pipe:, no image2pipe, no select filter). Use tmpfs files.
            tmp_raw.write_bytes(raw_bytes)
            os.chmod(tmp_raw, 0o600)
            frame_pattern = WRIST_RUN / f'{tmp_glob_prefix}%02d.jpg'
            jpeg = None
            for quality in (5, 12, 20, 28):
                for stale in WRIST_RUN.glob(f'{tmp_glob_prefix}*.jpg'):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
                proc = subprocess.run(
                    [
                        FFMPEG_BIN, '-y', '-v', 'error', '-threads', '1',
                        '-f', codec, '-i', str(tmp_raw),
                        '-vf', vf, '-frames:v', str(max_frames), '-q:v', str(quality),
                        '-f', 'image2', str(frame_pattern),
                    ],
                    capture_output=True, timeout=8,
                )
                if proc.returncode:
                    raise RuntimeError('preview_decode: ' + proc.stderr.decode(errors='replace')[-240:])
                decoded_files = sorted(WRIST_RUN.glob(f'{tmp_glob_prefix}*.jpg'))
                if not decoded_files:
                    raise RuntimeError('preview_decode: ffmpeg produced no output frame')
                candidate = decoded_files[-1].read_bytes()
                if 4 <= len(candidate) <= MAX_PREVIEW_BYTES:
                    jpeg = candidate
                    break
            if jpeg is None or not jpeg.startswith(b'\xff\xd8') or not jpeg.endswith(b'\xff\xd9'):
                raise ValueError('preview_image_bounds')
            out_path = WRIST_RUN / f'preview-{request_id}.jpg'
            out_path.write_bytes(jpeg)
            os.chmod(out_path, 0o600)
            print(f'[board_recorder] preview {target} ({dev_path}) ok ({len(jpeg)} bytes)', flush=True)
            return {
                'ok': True,
                'backend': 'sdk',
                'preview': {
                    'file': str(out_path),
                    'width': width,
                    'height': 300,
                    'bytes': len(jpeg),
                    'target': target,
                    'source_age_ms': max(0, (time.monotonic_ns() - captured_at) // 1_000_000),
                },
            }
        except Exception as exc:
            print(f'[board_recorder] preview {target} failed: {exc}', flush=True)
            return {'ok': False, 'code': 'preview_failed', 'error': str(exc)}
        finally:
            try:
                tmp_raw.unlink()
            except OSError:
                pass
            for stale in WRIST_RUN.glob(f'{tmp_glob_prefix}*.jpg'):
                try:
                    stale.unlink()
                except OSError:
                    pass
            with self.lock:
                self.preview_busy = False
                self.preview_target = None
            self.emit()
            if kind == 'decxin':
                self._maybe_warmup_decxin_async()

    def _catalog_recordings(self, before: int = 0) -> dict:
        with self.lock:
            record_root = self.record_root
        if not _sd_mounted() or not record_root.is_dir():
            return {'ok': True, 'data': {'version': 1, 'items': [], 'has_more': False, 'next_before': None}}
        entries: list[tuple[int, str, Path, bool]] = []
        try:
            for entry in record_root.iterdir():
                if not entry.is_dir():
                    continue
                name = entry.name
                is_pending = name.endswith('.pending')
                stem = name[:-8] if is_pending else name
                if not stem.isdigit():
                    continue
                idx = int(stem)
                if idx <= 0:
                    continue
                if before > 0 and idx >= before:
                    continue
                entries.append((idx, stem, entry, is_pending))
        except OSError as exc:
            return {'ok': False, 'code': 'catalog_failed', 'message': str(exc)}

        # Deduplicate by index (prefer finalized directory over .pending)
        by_idx: dict[int, tuple[int, str, Path, bool]] = {}
        for item in entries:
            idx, _stem, _path, is_pending = item
            if idx not in by_idx or (by_idx[idx][3] and not is_pending):
                by_idx[idx] = item
        ordered = [by_idx[k] for k in sorted(by_idx.keys(), reverse=True)]
        page = ordered[:10]
        has_more = len(ordered) > 10
        with self.lock:
            active_take = self.current_take if self.state in ('ARMING', 'RECORDING', 'FLUSHING') else 0

        items = []
        for idx, stem, path, is_pending in page:
            is_active = (idx == active_take and is_pending)
            profile = 'ego'
            completion = 'active' if is_active else ('failed' if is_pending else 'complete')
            manifest_path = record_root / f'{stem}.session.manifest.json'
            if manifest_path.is_file():
                try:
                    m = json.loads(manifest_path.read_text(encoding='utf-8'))
                    status = m.get('status')
                    if status in ('complete', 'failed'):
                        completion = status
                    comb = m.get('combination') or {}
                    mod_type = comb.get('module_type')
                    if mod_type == 'umi':
                        profile = 'grippers_ego'
                    elif mod_type == 'wrist_capture':
                        profile = 'ego_glove_wrist'
                    elif mod_type == 'decxin':
                        profile = 'ego_wrist'
                    elif mod_type == 'glove':
                        profile = 'ego_glove'
                    elif mod_type == 'fingertip':
                        profile = 'ego_finger'
                except Exception:
                    pass
            duration_ms = _take_duration_ms(path, is_pending=is_pending)
            size_bytes = _take_dir_size_bytes(path, extra_files=(manifest_path,))
            items.append({
                'directory': stem,
                'index': idx,
                'duration_ms': duration_ms,
                'size_bytes': size_bytes,
                'profile': profile,
                'path': str(path),
                'active': is_active,
                'partial': is_pending,
                'completion': completion,
            })
        return {
            'ok': True,
            'data': {
                'version': 1,
                'items': items,
                'has_more': has_more,
                'next_before': items[-1]['index'] if (has_more and items) else None,
            },
        }

    def _set_output_root(self, raw_path: object) -> dict:
        try:
            target = validate_sd_output_path(raw_path, sd_mount=SD_MOUNT)
        except ValueError as exc:
            return {'ok': False, 'code': 'invalid_output_path', 'message': str(exc)}
        if not _sd_mounted():
            return {'ok': False, 'code': 'sd_unmounted', 'message': 'SD 卡未挂载，无法修改保存目录'}
        with self.lock:
            if self.state != 'IDLE' or self.preview_busy or self.baseline_busy:
                return {'ok': False, 'code': 'busy', 'message': f'当前状态（{self.state}）不允许修改保存目录'}
            try:
                target.mkdir(parents=True, exist_ok=True)
                probe = target / f'.rv_write_probe_{os.getpid()}'
                probe.write_bytes(b'ok')
                probe.unlink()
                _save_configured_record_root(target)
                self.record_root = target
                next_take = _next_take_index(target)
            except OSError as exc:
                return {'ok': False, 'code': 'output_unwritable', 'message': f'SD 卡目录不可写：{exc}'}
        print(f'[board_recorder] output_root updated -> {target} (next_take={next_take})', flush=True)
        self.emit()
        return {
            'ok': True,
            'data': {
                'output_root': str(target),
                'next_take': next_take,
            },
        }

    def _sync_time(self, milliseconds: int) -> dict:
        if type(milliseconds) is not int or milliseconds <= 0:
            return {'ok': False, 'code': 'invalid_clock', 'error': 'Invalid epoch milliseconds'}
        with self.lock:
            if self.state in CAPTURE_STATES:
                return {'ok': False, 'code': 'busy', 'error': '录制和保存期间禁止校时'}
            try:
                time.clock_settime(time.CLOCK_REALTIME, milliseconds / 1000.0)
                return {'ok': True, 'milliseconds': milliseconds}
            except (OSError, OverflowError, ValueError) as exc:
                return {'ok': False, 'code': 'clock_failed', 'error': str(exc)}

    # ---- Command dispatcher (idempotent by request_id) ----------------------

    def handle_command(self, request: dict) -> dict:
        req_id = str(request.get('id', ''))
        action = str(request.get('action', ''))
        with self.lock:
            if req_id and req_id in self.replies:
                return self.replies[req_id]

        if action == 'status':
            result = {'ok': True, 'status': self.collector_status()}
        elif action == 'select':
            profile = str(request.get('profile', 'ego'))
            if profile not in VALID_PROFILES:
                result = {'ok': False, 'code': 'invalid_profile', 'error': f'Invalid profile {profile}'}
            else:
                with self.lock:
                    self.selected_profile = profile
                    self._user_selected_profile = True
                self.emit()
                result = {'ok': True, 'selected_profile': profile}
        elif action == 'select_custom':
            mask = int(request.get('device_mask', 0))
            flags = int(request.get('flags', 0))
            rev = int(request.get('catalog_rev', 0))
            with self.lock:
                try:
                    _prof, _devs, meta = self._build_custom_profile(mask, flags, rev)
                    self.custom_selection = meta
                    self._user_selected_profile = True
                    result = {'ok': True, 'custom_selection': meta}
                except LookupError as exc:
                    result = {'ok': False, 'code': 'catalog_changed', 'error': str(exc)}
                except Exception as exc:
                    result = {'ok': False, 'code': 'invalid_selection', 'error': str(exc)}
            if result.get('ok'):
                self.emit()
        elif action == 'start':
            if self.button is not None:
                self.button.cancel_countdown()
            profile = str(request.get('profile') or self.selected_profile)
            result = self._start_recording(profile)
        elif action == 'start_custom':
            if self.button is not None:
                self.button.cancel_countdown()
            mask = int(request.get('device_mask', 0))
            flags = int(request.get('flags', 0))
            rev = int(request.get('catalog_rev', 0))
            result = self._start_recording_custom(mask, flags, rev)
        elif action == 'stop':
            if self.button is not None:
                self.button.cancel_countdown()
            result = self._stop_recording()
        elif action == 'baseline':
            result = self._run_baseline()
        elif action == 'preview':
            target = str(request.get('target', 'ego.yctc'))
            result = self._capture_preview(req_id, target)
        elif action == 'catalog':
            before_raw = request.get('before', 0)
            before = int(before_raw) if isinstance(before_raw, int) and before_raw > 0 else 0
            result = self._catalog_recordings(before=before)
        elif action == 'output':
            result = self._set_output_root(request.get('path'))
        elif action == 'time':
            result = self._sync_time(request.get('milliseconds'))
        else:
            result = {'ok': False, 'code': 'unsupported', 'error': f'Unknown action {action}'}

        reply = {'id': req_id, 'action': action, **result}
        if req_id:
            with self.lock:
                self.replies[req_id] = reply
                while len(self.replies) > 64:
                    self.replies.popitem(last=False)
        return reply

    # ---- Loops & socket servers ---------------------------------------------

    def _check_recording_space(self) -> None:
        with self.lock:
            cancel = self.cancel_event
            if self.state != 'RECORDING' or cancel is None:
                return
        # Filesystem probes may block. Never hold the recorder lock while polling.
        sd = _sd_mount_info()
        with self.lock:
            if self.cancel_event is not cancel or self.state != 'RECORDING':
                return
            self._recording_sd = sd
        free = sd.get('free_mb')
        reserve = _min_sd_free_mb()
        if sd.get('mounted') and isinstance(free, int) and free <= reserve:
            reason = {'code': 'sd_low_space', 'free_mb': free, 'reserve_mb': reserve,
                      'message': f'SD 卡剩余 {free} MiB，已触发保护停录'}
            result = self._stop_recording(wait_s=0, expected_cancel=cancel, reason=reason)
            if not result.get('already_stopped'):
                print(f"[board_recorder] {reason['message']}", flush=True)

    def storage_loop(self) -> None:
        while not self.quit.wait(SD_CHECK_SECONDS):
            try:
                self._check_recording_space()
            except Exception as exc:
                print(f'[board_recorder] storage monitor error: {exc}', flush=True)

    def refresh_loop(self) -> None:
        while not self.quit.wait(HEARTBEAT_SECONDS):
            try:
                if self._get_state() not in CAPTURE_STATES:
                    self.refresh(force=False)
                self.emit()
            except Exception as exc:
                print(f'[board_recorder] refresh error: {exc}', flush=True)

    def shutdown(self) -> None:
        self.quit.set()
        if self.button is not None:
            try:
                self.button.close()
            except Exception:
                pass
        try:
            self._stop_recording(wait_s=35.0)
        except Exception:
            pass
        self._release_warm_nori()
        if self.led is not None:
            try:
                self.led.close()
            except Exception:
                pass


def _serve_unix_socket(socket_path: Path, recorder: UnifiedBoardRecorder) -> socketserver.ThreadingUnixStreamServer:
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        socket_path.unlink()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            raw = self.rfile.readline(16384)
            if not raw:
                return
            try:
                req = json.loads(raw.decode('utf-8'))
                if not isinstance(req, dict):
                    raise ValueError('JSON object required')
                reply = recorder.handle_command(req)
            except Exception as exc:
                reply = {'id': '', 'action': '', 'ok': False, 'error': str(exc)}
            self.wfile.write((json.dumps(reply, ensure_ascii=False) + '\n').encode('utf-8'))
            self.wfile.flush()

    server = socketserver.ThreadingUnixStreamServer(str(socket_path), Handler)
    os.chmod(socket_path, 0o600)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main() -> int:
    HUB_RUN.mkdir(parents=True, exist_ok=True)
    WRIST_RUN.mkdir(parents=True, exist_ok=True)
    os.chmod(HUB_RUN, 0o700)
    os.chmod(WRIST_RUN, 0o700)

    recorder = UnifiedBoardRecorder()
    hub_srv = _serve_unix_socket(HUB_RUN / 'control.sock', recorder)
    wrist_srv = _serve_unix_socket(WRIST_RUN / 'control.sock', recorder)

    def handle_signal(_signum, _frame) -> None:
        recorder.quit.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handle_signal)

    refresher = threading.Thread(target=recorder.refresh_loop, name='status-heartbeat', daemon=True)
    refresher.start()
    threading.Thread(target=recorder.storage_loop, name='sd-space', daemon=True).start()
    print(f'[board_recorder] ready: board={recorder.board.info.model if recorder.board else "unknown"}', flush=True)

    try:
        while not recorder.quit.is_set():
            recorder.quit.wait(0.5)
    finally:
        hub_srv.shutdown()
        wrist_srv.shutdown()
        recorder.shutdown()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
