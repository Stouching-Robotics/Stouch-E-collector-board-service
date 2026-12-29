"""Bounded exposure-delay BLE settings; native collector is the sole authority.

f9 WRITE: version1, op(GET1/SET2), 8-byte ID, SET-only signed i32LE ms.
fa READ: <=1024-byte JSON; BlueZ ATT Read Blob supplies long-read chunking.
No config writes, camera access, service restart, or automatic SET replay.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import json
import os
import re
import socket
import stat
import struct
import time
import uuid

from bt_record_control import live_status

COMMAND_UUID = '12345678-1234-5678-1234-56789abcdef9'
DATA_UUID = '12345678-1234-5678-1234-56789abcdefa'
GET, SET = 1, 2
MIN_MS, MAX_MS = -10000, 10000
MAX_RESPONSE = 1024
MAX_CACHE = 8
CACHE_TTL = 60.0
IPC_TIMEOUT = 5.0
SOCKET_PATH = '/run/rv_collect/control.sock'


def unsupported():
    # The native default is 100ms. Never invent that value for an old board.
    return dict(version=1, supported=False, exposure_delay_ms=None,
                min_ms=MIN_MS, max_ms=MAX_MS)


def camera_timing(actual):
    """Whitelist and type-check the live native root object, not cached config."""
    value = actual.get('camera_timing') if isinstance(actual, dict) else None
    if (not isinstance(value, dict) or type(value.get('version')) is not int or
            value['version'] != 1 or value.get('supported') is not True or
            type(value.get('exposure_delay_ms')) is not int or
            not MIN_MS <= value['exposure_delay_ms'] <= MAX_MS or
            type(value.get('min_ms')) is not int or value['min_ms'] != MIN_MS or
            type(value.get('max_ms')) is not int or value['max_ms'] != MAX_MS):
        return unsupported()
    return dict(version=1, supported=True, exposure_delay_ms=value['exposure_delay_ms'],
                min_ms=MIN_MS, max_ms=MAX_MS)


def decode_command(value):
    if not isinstance(value, (bytes, bytearray, memoryview, list, tuple)):
        raise ValueError('Expected binary camera timing request')
    packet = bytes(value)
    if len(packet) not in (10, 14) or packet[0] != 1 or packet[1] not in (GET, SET):
        raise ValueError('Invalid camera timing version/op/length')
    op = packet[1]
    if len(packet) != (10 if op == GET else 14):
        raise ValueError('Invalid operation length')
    request_id = packet[2:10].hex()
    delay = struct.unpack('<i', packet[10:])[0] if op == SET else None
    if delay is not None and not MIN_MS <= delay <= MAX_MS:
        raise ValueError('Exposure delay outside signed whole-millisecond range')
    return request_id, 'get' if op == GET else 'set', delay


def _native_response(result, request_id, delay):
    if (not isinstance(result, dict) or result.get('id') != request_id or
            result.get('action') != 'exposure' or type(result.get('ok')) is not bool or
            not isinstance(result.get('code'), str) or
            not re.fullmatch('[A-Za-z0-9_:-]{1,64}', result['code'])):
        raise ValueError('Native exposure response ID/action/result mismatch')
    timing = camera_timing(result)
    if result['ok'] and (not timing['supported'] or timing['exposure_delay_ms'] != delay):
        raise ValueError('Native success lacks matching authoritative timing')
    return result


async def exposure_command(request_id, delay, timeout=IPC_TIMEOUT, socket_path=SOCKET_PATH):
    """One root-only IPC request, with bounded receive, no retry, and cleanup.

    A timeout/cancellation does NOT mean native failed to apply the setting.
    Unique client sockets prevent replies for another invocation from matching.
    """
    if (not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{16}', request_id) or
            type(delay) is not int or not MIN_MS <= delay <= MAX_MS or
            not isinstance(timeout, (int, float)) or not 0 < timeout <= IPC_TIMEOUT):
        raise ValueError('Invalid native exposure command')
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise PermissionError('Exposure IPC requires root')
    directory = os.path.dirname(socket_path)
    # Refuse symlinks or externally writable endpoints before trusting replies.
    folder, endpoint = os.lstat(directory), os.lstat(socket_path)
    if (not stat.S_ISDIR(folder.st_mode) or folder.st_uid != 0 or
            stat.S_IMODE(folder.st_mode) != 0o700 or
            not stat.S_ISSOCK(endpoint.st_mode) or endpoint.st_uid != 0 or
            stat.S_IMODE(endpoint.st_mode) != 0o600):
        raise PermissionError('Untrusted collector control endpoint')
    local = os.path.join(directory, 'timing-client-%s.sock' % uuid.uuid4().hex)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    bound = False
    try:
        sock.bind(local)
        bound = True
        os.chmod(local, 0o600)
        sock.connect(socket_path)
        async def exchange():
            loop = asyncio.get_running_loop()
            await loop.sock_sendall(sock, ('%s exposure %d' % (request_id, delay)).encode('ascii'))
            payload = await loop.sock_recv(sock, 8193)
            if len(payload) > 8192:
                raise ValueError('Oversized native exposure response')
            return _native_response(json.loads(payload), request_id, delay)
        return await asyncio.wait_for(exchange(), timeout)
    finally:
        sock.close()
        if bound:
            try:
                os.unlink(local)
            except OSError:
                pass


native_exposure_command = exposure_command


class CameraTimingTransfer:
    """One active native job, eight request dedup entries, one selected READ.

    A busy/conflict reply may select a different ID but never cancels/replaces
    the active job. Its completion stays cached until that original ID is
    explicitly selected again. Apps must match the response ID and operation.
    """
    def __init__(self, executor=exposure_command, status_reader=live_status,
                 clock=time.monotonic):
        self.executor, self.status_reader, self.clock = executor, status_reader, clock
        self.cache = OrderedDict()
        self.active = None
        self.task = None
        self.tasks = set()
        self.closed = False
        self.generation = 0
        self.selected = None
        self.selected_at = self.clock()
        self.response = self._response('0000000000000000', 'get', False, 'unavailable')

    def _actual(self):
        try:
            value = self.status_reader()
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    def capability(self):
        return camera_timing(self._actual())

    def _response(self, rid, op, ok, code, actual=None):
        value = dict(version=1, id=rid, op=op, ok=ok, code=code,
                     camera_timing=camera_timing(actual))
        if isinstance(actual, dict):
            for key, bound in (('state', 32), ('instance', 96)):
                field = actual.get(key)
                if isinstance(field, str) and 0 < len(field) <= bound and all(32 <= ord(c) <= 126 for c in field):
                    value[key] = field
        encoded = json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode('ascii')
        if len(encoded) > MAX_RESPONSE:
            raise ValueError('Camera timing response exceeds bound')
        return encoded

    def _expire(self):
        now = self.clock()
        for rid, entry in list(self.cache.items()):
            if rid != self.active and now - entry['created'] >= CACHE_TTL:
                del self.cache[rid]
        if self.selected is not None and self.selected[0] != self.active and now - self.selected_at >= CACHE_TTL:
            self.selected = None
            self.response = self._response('0000000000000000', 'get', False, 'expired')

    def _remember(self, rid, signature, response):
        self.cache[rid] = dict(signature=signature, response=response, created=self.clock())
        self.cache.move_to_end(rid)
        while len(self.cache) > MAX_CACHE:
            for old in self.cache:
                if old != self.active:
                    del self.cache[old]
                    break

    def _select(self, rid, signature, response):
        self.selected, self.response = (rid, signature), response
        self.selected_at = self.clock()

    def read(self):
        self._expire()
        return self.response

    def submit(self, value):
        self._expire()
        try:
            rid, op, delay = decode_command(value)
        except (ValueError, TypeError, OverflowError, struct.error):
            self.selected = None
            self.response = self._response('0000000000000000', 'get', False, 'bad_request')
            return
        signature = (op, delay)
        if self.closed:
            self._select(rid, signature, self._response(rid, op, False, 'unavailable'))
            return
        previous = self.cache.get(rid)
        if previous:
            if previous['signature'] != signature:
                self._select(rid, signature, self._response(rid, op, False, 'conflict', self._actual()))
            else:
                self._select(rid, signature, previous['response'])
            return
        if self.active is not None:
            response = self._response(rid, op, False, 'busy', self._actual())
            self._remember(rid, signature, response)
            self._select(rid, signature, response)
            return
        actual = self._actual()
        supported = camera_timing(actual)['supported']
        if not supported or op == 'get':
            response = self._response(rid, op, supported, 'ok' if supported else 'unsupported' if actual else 'unavailable', actual)
            self._remember(rid, signature, response)
            self._select(rid, signature, response)
            return
        pending = self._response(rid, op, False, 'pending', actual)
        self._remember(rid, signature, pending)
        self._select(rid, signature, pending)
        self.active = rid
        self.task = asyncio.create_task(self._set(rid, signature, delay, self.generation))
        self.tasks.add(self.task)
        self.task.add_done_callback(self.tasks.discard)

    write = submit

    async def _set(self, rid, signature, delay, generation):
        try:
            result = await asyncio.wait_for(self.executor(rid, delay, timeout=IPC_TIMEOUT), IPC_TIMEOUT)
            _native_response(result, rid, delay)
            response = self._response(rid, 'set', result['ok'], result['code'], result)
        except asyncio.TimeoutError:
            response = self._response(rid, 'set', False, 'timeout', self._actual())
        except asyncio.CancelledError:
            return
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            response = self._response(rid, 'set', False, 'unavailable', self._actual())
        except Exception:
            response = self._response(rid, 'set', False, 'unavailable', self._actual())
        finally:
            if generation == self.generation and self.active == rid:
                self.active = None
        if generation != self.generation or self.closed:
            return
        self._remember(rid, signature, response)
        if self.selected == (rid, signature):
            self.response = response

    def disconnect(self):
        # Native may have applied an in-flight SET: cancel transport work only,
        # discard peer-visible history, and never retry it automatically.
        self.generation += 1
        if self.task and not self.task.done():
            self.task.cancel()
        self.active = None
        self.cache.clear()
        self.selected = None
        self.selected_at = self.clock()
        self.response = self._response('0000000000000000', 'get', False, 'unavailable')

    async def close(self):
        self.closed = True
        tasks = tuple(self.tasks)
        self.disconnect()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
