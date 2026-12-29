"""Read-only bounded SD take catalog, separate f7-write/f8-read binary pull.

f7 <BB8sIH>: v1, LIST1/CANCEL2/READ3, id8, before-index/byte-offset,
max read value20..512. f8 <BB8sII>: v1, PENDING10/DATA11/CANCELLED13
or error81..88, id8, byte offset, total JSON bytes. LIST before=0 is newest.
Only bounded metadata and pending-marker checks are made; no files are changed.
"""
from __future__ import annotations
import asyncio
from collections import deque
import json
import math
import os
import re
import stat
import struct
import threading
import time

from bt_record_control import live_status

COMMAND_UUID = '12345678-1234-5678-1234-56789abcdef7'
DATA_UUID = '12345678-1234-5678-1234-56789abcdef8'
COMMAND = struct.Struct('<BB8sIH')
HEADER = struct.Struct('<BB8sII')
LIST, CANCEL, READ = 1, 2, 3
PENDING, DATA, CANCELLED = 0x10, 0x11, 0x13
BAD_REQUEST, BUSY, NOT_IDLE, UNMOUNTED, TIMEOUT, SCAN_ERROR, STALE, EXPIRED = range(1, 9)
CONFIG_PATH = '/userdata/rv_collect/rv_collect.conf'
SDCARD_MOUNT = '/mnt/sdcard'
RECORD_ROOT = '/mnt/sdcard/rv_collect'
MAX_METADATA = 65536
MAX_BLOB = 8192
MAX_ENTRIES = 4096
PAGE_SIZE = 10
MAX_INDEX = 2147483647
MAX_SAFE_INTEGER = 9007199254740991
SCAN_TIMEOUT = 10.0
CACHE_TIMEOUT = 30.0


class CatalogError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(str(code))


def decode_command(value):
    packet = bytes(value)
    if len(packet) != COMMAND.size:
        raise ValueError('Expected16-byte catalog request')
    version, op, request_id, offset, value_size = COMMAND.unpack(packet)
    if version != 1 or op not in (LIST, CANCEL, READ) or not any(request_id):
        raise ValueError('Invalid catalog version/op/id')
    if not 20 <= value_size <= 512 or (op == CANCEL and offset):
        raise ValueError('Invalid catalog offset/value-size')
    if op == LIST and offset > MAX_INDEX:
        raise ValueError('Invalid catalog cursor')
    return op, request_id, offset, value_size


def _regular_read(path, limit=MAX_METADATA, *, dir_fd=None):
    flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    if dir_fd is None:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Not regular file')
    fd = os.open(path, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError('Oversized/nonregular metadata')
        data = bytearray()
        while len(data) <= limit:
            piece = os.read(fd, min(4096, limit + 1 - len(data)))
            if not piece:
                break
            data.extend(piece)
        if len(data) > limit:
            raise ValueError('Metadata grew beyond bound')
        return bytes(data)
    finally:
        os.close(fd)


def _take_metadata(child_path=None, *, dir_fd=None):
    """Read root metadata or metadata from the episode's stereo directory.

    Every nested directory is opened without following links. A corrupt or
    symlink legacy metadata file never triggers a fallback to another source.
    The same per-file size/link/nonregular bounds apply to every layout.
    """
    root_meta = 'meta.json' if dir_fd is not None else os.path.join(child_path, 'meta.json')
    try:
        return _regular_read(root_meta, dir_fd=dir_fd)
    except FileNotFoundError:
        pass
    for owner in ('ego', 'gripper1'):
        try:
            if dir_fd is not None:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                parent = os.open(owner, flags, dir_fd=dir_fd)
                try:
                    camera = os.open('yctc', flags, dir_fd=parent)
                    try:
                        return _regular_read('meta.json', dir_fd=camera)
                    finally:
                        os.close(camera)
                finally:
                    os.close(parent)
            camera = child_path
            for component in (owner, 'yctc'):
                camera = os.path.join(camera, component)
                if not stat.S_ISDIR(os.lstat(camera).st_mode):
                    raise ValueError('Metadata directory is not a real directory')
            return _regular_read(os.path.join(camera, 'meta.json'))
        except FileNotFoundError:
            continue
    raise FileNotFoundError('No recording metadata')


def _fingertip_pending(child_path=None, *, dir_fd=None):
    """Check both hands without following directory or marker symlinks."""
    for name in ('finger_1', 'finger_2'):
        try:
            if dir_fd is not None:
                hand = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                               dir_fd=dir_fd)
            else:
                hand = os.path.join(child_path, name)
                if not stat.S_ISDIR(os.lstat(hand).st_mode):
                    raise ValueError('Fingertip directory is not a real directory')
        except FileNotFoundError:
            continue
        try:
            for marker in ('.finger_pack_pending', '.finger_alignment_pending'):
                try:
                    if dir_fd is not None:
                        os.stat(marker, dir_fd=hand, follow_symlinks=False)
                    else:
                        os.lstat(os.path.join(hand, marker))
                except FileNotFoundError:
                    continue
                return True
        finally:
            if dir_fd is not None:
                os.close(hand)
    return False


def _configuration(config_path):
    mount, root = SDCARD_MOUNT, RECORD_ROOT
    try:
        data = _regular_read(config_path).decode('utf-8', errors='strict')
    except FileNotFoundError:
        return mount, root
    except (OSError, ValueError, UnicodeError):
        raise CatalogError(SCAN_ERROR)
    for line in data.splitlines():
        if len(line) > 1023:
            raise CatalogError(SCAN_ERROR)
        line = line.strip()
        if not line or line.startswith(('#', ';')) or '=' not in line:
            continue
        key, value = [x.strip() for x in line.split('=', 1)]
        if key not in ('sd_mount', 'record_root'):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('\"', "'"):
            value = value[1:-1]
        if not value or len(value) > 1023 or '\x00' in value:
            raise CatalogError(SCAN_ERROR)
        if key == 'sd_mount': mount = value
        else: root = value
    return mount, root


def _safe_directory(path):
    """Reject symlinks in every component. Linux callers retain open directory FDs."""
    if not os.path.isabs(path) or '..' in path.replace('\\', '/').split('/'):
        raise CatalogError(SCAN_ERROR)
    absolute = os.path.abspath(path)
    current = os.path.splitdrive(absolute)[0] + os.sep
    for piece in os.path.splitdrive(absolute)[1].split(os.sep):
        if not piece: continue
        current = os.path.join(current, piece)
        if not stat.S_ISDIR(os.lstat(current).st_mode):
            raise CatalogError(SCAN_ERROR)
    return absolute


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and 0 <= value <= MAX_SAFE_INTEGER else None
    except OverflowError:
        return None


def metadata_item(name, index, meta, actual, valid=True, size_bytes=None):
    duration, source = None, 'unknown'
    timing_valid = 'timing' not in meta or isinstance(meta.get('timing'), dict)
    timing = meta.get('timing') if isinstance(meta.get('timing'), dict) else {}
    # Invalid authoritative duration is explicitly unknown, not replaced by a
    # different clock. Fallback only when duration_s is genuinely absent.
    if 'duration_s' in timing:
        number = _number(timing['duration_s'])
        if number is not None and number <= MAX_SAFE_INTEGER / 1000:
            duration, source = int(round(number * 1000)), 'timing'
    elif timing_valid:
        gloves = meta.get('gloves')
        hands = gloves.get('hands') if isinstance(gloves, dict) else None
        numbers = [_number(hand.get('duration_ms')) for hand in hands if isinstance(hand, dict)] if isinstance(hands, list) else []
        numbers = [n for n in numbers if n is not None]
        if numbers:
            duration, source = int(round(max(numbers))), 'glove'
        else:
            # A take that finished through the streaming muxer records the
            # measured exposure span instead of timing.duration_s; without this
            # fallback the app showed "时长未知" for otherwise complete takes.
            video = meta.get('video')
            span = _number(video.get('exposure_span_sec')) if isinstance(video, dict) else None
            if span is not None and span <= MAX_SAFE_INTEGER / 1000:
                duration, source = int(round(span * 1000)), 'video'
    wall = _number(timing.get('started_wall_ms'))
    started = int(wall) if wall is not None and wall == int(wall) else None
    # Native current_take may retain the previous take in IDLE: compare state
    # and full path; do not mistake an old index for active capture.
    active = (actual.get('state') in ('RECORDING', 'FLUSHING') and
              actual.get('current_take') == index and
              os.path.basename(str(actual.get('path', '')).rstrip('/')) == name)
    integrity = meta.get('integrity')
    bad_write = isinstance(integrity, dict) and any(_number(integrity.get(k)) not in (None, 0) for k in ('write_errors', 'queue_dropped_frames'))
    reason = meta.get('stop_reason')
    partial = bool(active or not valid or duration is None or meta.get('partial') is True or
                   meta.get('complete') is False or
                   (meta.get('format') == 'rv_collect_recording/2' and meta.get('complete') is not True) or bad_write or
                   (isinstance(reason, str) and reason not in ('user', 'shutdown', 'button', 'stop', 'requested')))
    directory=name
    complete=meta.get('capture_complete',meta.get('complete'))
    completion='active' if active else ('complete' if complete is True and not partial else
                                       'failed' if complete is False else 'unknown')
    return dict(directory=directory, index=index, duration_ms=duration, size_bytes=size_bytes, source=source,
                started_wall_ms=started, active=active, partial=partial,
                profile=meta.get('profile',''),path=os.path.join(RECORD_ROOT,name),completion=completion)


def scan_catalog(before=0, actual=None, *, config_path=CONFIG_PATH, ismount=os.path.ismount,
                 stop=None, clock=time.monotonic, timeout=SCAN_TIMEOUT):
    """At most4096 directory entries, at most10 bounded metadata reads per page.

    Duplicate numeric indices are never split between pages; a duplicate group
    larger than10 is an explicit scan error. Names preserve zero padding.
    """
    deadline = clock() + timeout
    def check():
        if (stop is not None and stop.is_set()) or clock() > deadline:
            raise CatalogError(TIMEOUT)
    if type(before) is not int or not 0 <= before <= MAX_INDEX:
        raise CatalogError(BAD_REQUEST)
    mount, root = _configuration(config_path)
    try:
        if not ismount(mount):
            raise CatalogError(UNMOUNTED)
        mount = _safe_directory(mount)
        if not os.path.isabs(root) or '..' in root.replace('\\', '/').split('/'):
            raise CatalogError(SCAN_ERROR)
        if os.path.commonpath([os.path.abspath(root), mount]) != mount:
            raise CatalogError(SCAN_ERROR)
        try:
            root = _safe_directory(root)
        except FileNotFoundError:
            # A mounted fresh card has no take root yet. Never create it.
            return b'{"version":1,"items":[],"next_before":null,"has_more":false}'
        # Retain root FD on Linux. Entry/meta openat never follows links, even
        # if another process renames an entry after scandir.
        use_fd = os.name == 'posix'
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC) if use_fd else None
        try:
            groups = {}
            with os.scandir(root_fd if use_fd else root) as entries:
                for count, entry in enumerate(entries, 1):
                    check()
                    if count > MAX_ENTRIES: raise CatalogError(SCAN_ERROR)
                    name = entry.name
                    match=re.fullmatch(r'(?:episode_)?([0-9]{1,10})(?:_noproc)?',name)
                    if not match or not entry.is_dir(follow_symlinks=False): continue
                    index = int(match[1])
                    if not 1 <= index <= MAX_INDEX or (before and index >= before): continue
                    groups.setdefault(index, []).append(name)
            chosen = []
            indices = sorted(groups, reverse=True)
            for index in indices:
                check()
                group = sorted(groups[index])
                if len(group) > PAGE_SIZE: raise CatalogError(SCAN_ERROR)
                if len(chosen) + len(group) > PAGE_SIZE: break
                chosen.extend((index, name) for name in group)
            has_more = len(chosen) < sum(len(v) for v in groups.values())
            items = []
            for index, name in chosen:
                check(); valid = True; meta = {}; child = None; child_path = None
                try:
                    if use_fd:
                        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
                        data = _take_metadata(dir_fd=child)
                    else:
                        child_path = os.path.join(root, name)
                        if not stat.S_ISDIR(os.lstat(child_path).st_mode): raise ValueError('Directory replaced')
                        data = _take_metadata(child_path)
                    meta = json.loads(data.decode('utf-8'), parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
                    if not isinstance(meta, dict): raise ValueError('Metadata is not object')
                    if _fingertip_pending(child_path, dir_fd=child):
                        meta['partial'] = True
                except (OSError, ValueError, UnicodeError, RecursionError):
                    meta = {}; valid = False
                finally:
                    if child is not None: os.close(child)
                take_dir = os.path.join(root, name)
                size_bytes = 0
                try:
                    stack = [take_dir]
                    seen = 0
                    while stack and seen < 2000:
                        cur = stack.pop()
                        with os.scandir(cur) as it:
                            for e in it:
                                seen += 1
                                if seen > 2000:
                                    break
                                if e.is_symlink():
                                    continue
                                if e.is_dir(follow_symlinks=False):
                                    stack.append(e.path)
                                elif e.is_file(follow_symlinks=False):
                                    size_bytes += e.stat(follow_symlinks=False).st_size
                except OSError:
                    size_bytes = None
                items.append(metadata_item(name, index, meta, actual or {}, valid, size_bytes=size_bytes))
            check()
            result = dict(version=1, items=items, next_before=chosen[-1][0] if has_more and chosen else None, has_more=has_more)
            blob = json.dumps(result, separators=(',', ':'), allow_nan=False).encode('utf-8')
            if len(blob) > MAX_BLOB: raise CatalogError(SCAN_ERROR)
            return blob
        finally:
            if root_fd is not None: os.close(root_fd)
    except CatalogError: raise
    except (OSError, ValueError): raise CatalogError(SCAN_ERROR)


class RecordingsTransfer:
    def __init__(self, scanner=scan_catalog, status_reader=live_status, clock=time.monotonic):
        self.scanner, self.status_reader, self.clock = scanner, status_reader, clock
        self.active = None
        self.workers = set()
        self.tasks = set()
        self.used = deque(maxlen=256)
        self.closed = False
        self.task = None
        self.response = HEADER.pack(1, 0x80 + STALE, bytes(8), 0, 0)

    def _actual(self):
        try:
            actual = self.status_reader()
            if not isinstance(actual, dict) or actual.get('state') != 'IDLE': return None
            baseline = actual.get('adc_baseline')
            if baseline is not None and (not isinstance(baseline, dict) or baseline.get('busy') is not False): return None
            return actual
        except Exception: return None

    def _error(self, request_id, code):
        self.response = HEADER.pack(1, 0x80 + code, request_id, 0, 0)

    def cancel(self, code=CANCELLED):
        if self.active is None: return
        active, self.active = self.active, None
        active['stop'].set(); active['blob'] = b''
        self.response = HEADER.pack(1, code if code == CANCELLED else 0x80 + code, active['id'], 0, 0)

    def tick(self):
        active = self.active
        if active is None: return
        if self._actual() is None: self.cancel(NOT_IDLE)
        elif self.clock() - active['created'] > CACHE_TIMEOUT: self.cancel(EXPIRED)

    def read(self):
        self.tick()
        return self.response

    def submit(self, packet):
        self.tick()
        try: op, request_id, offset, size = decode_command(packet)
        except (ValueError, TypeError, struct.error):
            self._error(bytes(8), BAD_REQUEST); return
        if self.closed:
            self._error(request_id, STALE); return
        if op == LIST:
            if self.active is not None or any(not worker.done() for worker in self.workers):
                self._error(request_id, BUSY); return
            if request_id in self.used:
                self._error(request_id, STALE); return
            actual = self._actual()
            if actual is None:
                self._error(request_id, NOT_IDLE); return
            self.used.append(request_id)
            active = {'id': request_id, 'created': self.clock(), 'stop': threading.Event(), 'blob': b'', 'error': None}
            self.active = active
            self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
            self.task = asyncio.create_task(self._load(active, offset, actual))
            self.tasks.add(self.task); self.task.add_done_callback(self.tasks.discard)
            return
        active = self.active
        if active is None or request_id != active['id']:
            self._error(request_id, STALE); return
        if op == CANCEL:
            self.cancel(); return
        if active['error'] is not None:
            self._error(request_id, active['error']); return
        blob = active['blob']
        if not blob:
            self.response = HEADER.pack(1, PENDING, request_id, 0, 0); return
        if offset >= len(blob):
            self._error(request_id, BAD_REQUEST); return
        self.response = HEADER.pack(1, DATA, request_id, offset, len(blob)) + blob[offset:offset + size - HEADER.size]

    async def _load(self, active, before, actual):
        worker = asyncio.create_task(asyncio.to_thread(self.scanner, before, actual, stop=active['stop']))
        self.workers.add(worker)
        def done(task):
            self.workers.discard(task)
            if not task.cancelled(): task.exception()  # observe late failed worker
        worker.add_done_callback(done)
        try:
            blob = await asyncio.wait_for(asyncio.shield(worker), SCAN_TIMEOUT)
            if not isinstance(blob, bytes) or not 0 < len(blob) <= MAX_BLOB: raise CatalogError(SCAN_ERROR)
            if self.active is active and not active['stop'].is_set():
                if self._actual() is None: self.cancel(NOT_IDLE)
                else: active['blob'] = blob
        except asyncio.TimeoutError:
            active['stop'].set()
            if self.active is active: active['error'] = TIMEOUT
        except CatalogError as error:
            if self.active is active: active['error'] = error.code
        except Exception:
            if self.active is active: active['error'] = SCAN_ERROR

    async def close(self):
        self.closed = True
        self.cancel()
        for task in tuple(self.tasks): task.cancel()
        if self.tasks: await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
