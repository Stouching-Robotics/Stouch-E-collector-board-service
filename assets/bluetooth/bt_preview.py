"""Independent single-JPEG BLE preview, v1 bounded binary read-pull protocol.

f5 WRITE: <BB8sIH> version, op, request-id, offset, maximum read value bytes.
SDK wrist START: version2, same16-byte header plus target byte1/2;
the subsequent META/CHUNK/CANCEL and response framing remain version1.
f6 READ:  <BB8sII> version, kind, request-id, offset, total followed by bytes.
Ops START=1 CANCEL=2 META=3 CHUNK=4. Value size20..512; payload=size-18.
Kinds PENDING=0x10 META=0x11 CHUNK=0x12 CANCELLED=0x13; errors0x80+code.
META is <HHI32s>: width, height, JPEG bytes, SHA256, sliced by offset.
All multibyte integers little endian. START is explicit and never replayed.
This module never opens camera/tty or writes recordings. Native IPC arbitrates
camera ownership against GPIO/BLE starts. JPEG buffers <=50KiB; no Base64.
"""
from __future__ import annotations
import asyncio
import base64
from collections import deque
import hashlib
import json
import os
import re
import socket
import stat
import struct
import time
import uuid

from bt_record_control import live_status

COMMAND_UUID = '12345678-1234-5678-1234-56789abcdef5'
DATA_UUID = '12345678-1234-5678-1234-56789abcdef6'
COMMAND = struct.Struct('<BB8sIH')
HEADER = struct.Struct('<BB8sII')
MANIFEST = struct.Struct('<HHI32s')
START, CANCEL, META, CHUNK = 1, 2, 3, 4
PENDING, META_DATA, IMAGE_DATA, CANCELLED = 0x10, 0x11, 0x12, 0x13
BAD_REQUEST, BUSY, NOT_IDLE, UNAVAILABLE, TIMEOUT, BAD_IMAGE, STALE, EXPIRED = range(1, 9)
MAX_IMAGE = 51200
CAPTURE_TIMEOUT = 25.0  # Camera preparation, a bounded snapshot and JPEG decode.
IDLE_TIMEOUT = 10.0
TRANSFER_TIMEOUT = 60.0
SOCKET_PATH = '/run/rv_collect/control.sock'
DIRECTORY = '/run/rv_collect'


def decode_command(value):
    packet = bytes(value)
    if len(packet) != COMMAND.size:
        raise ValueError('Expected 16-byte preview request')
    version, op, request_id, offset, value_size = COMMAND.unpack(packet)
    if version != 1 or op not in (START, CANCEL, META, CHUNK) or not any(request_id):
        raise ValueError('Invalid preview version/op/id')
    if not 20 <= value_size <= 512 or (op in (START, CANCEL) and offset):
        raise ValueError('Invalid preview offset/value size')
    return op, request_id, offset, value_size


async def preview_command(request_id, timeout=CAPTURE_TIMEOUT, socket_path=SOCKET_PATH, target='ego.yctc'):
    """Do not extend/retry a request whose capture outcome is uncertain."""
    if not re.fullmatch('[0-9a-f]{16}', request_id):
        raise ValueError('Invalid preview ID')
    actual=live_status() or {}
    if actual.get('persistent_device_owner') is True:
        reader,writer=await asyncio.wait_for(asyncio.open_unix_connection('/run/rv_wrist_capture/control.sock'),timeout=3)
        try:
            writer.write((json.dumps(dict(id=request_id,action='preview',target=target))+'\n').encode())
            await writer.drain()
            result=json.loads(await asyncio.wait_for(reader.readline(),timeout=timeout))
            if result.get('id')!=request_id or result.get('action')!='preview':raise ValueError('Snapshot reply mismatch')
            return result
        finally:writer.close();await writer.wait_closed()
    if target!='ego.yctc':return dict(id=request_id,action='preview',ok=False,code='unsupported')
    local = os.path.join(os.path.dirname(socket_path), 'preview-client-%s.sock' % uuid.uuid4().hex)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        sock.bind(local)
        os.chmod(local, 0o600)
        sock.connect(socket_path)
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, ('%s preview' % request_id).encode('ascii'))
        payload = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout)
        result = json.loads(payload)
        if result.get('id') != request_id or result.get('action') != 'preview' or type(result.get('ok')) is not bool:
            raise ValueError('Preview IPC ID/action mismatch')
        return result
    finally:
        sock.close()
        try:
            os.unlink(local)
        except OSError:
            pass


async def auxiliary_command(request_id, payload, timeout=CAPTURE_TIMEOUT):
    if not re.fullmatch('[0-9a-f]{16}', request_id):
        raise ValueError('Invalid auxiliary ID')
    reader, writer = await asyncio.wait_for(
        asyncio.open_unix_connection('/run/rv_wrist_capture/control.sock'), timeout=3)
    try:
        req = dict(payload)
        req['id'] = request_id
        writer.write((json.dumps(req, ensure_ascii=False) + '\n').encode('utf-8'))
        await writer.drain()
        result = json.loads(await asyncio.wait_for(reader.readline(), timeout=timeout))
        if result.get('id') != request_id:
            raise ValueError('Auxiliary reply mismatch')
        return result
    finally:
        writer.close()
        await writer.wait_closed()


def read_image(result, request_id, directory=DIRECTORY):
    """Strict native path + no-follow regular-file open; never accept arbitrary paths."""
    preview = result.get('preview')
    if not isinstance(preview, dict):
        raise ValueError('Missing preview manifest')
    if result.get('backend') == 'sdk':
        directory = '/run/rv_wrist_capture'
    expected = os.path.join(directory, 'preview-%s.jpg' % request_id)
    if preview.get('file') != expected:
        raise ValueError('Unexpected native preview path')
    width, height, size = (preview.get(k) for k in ('width', 'height', 'bytes'))
    if result.get('backend') == 'sdk':
        dims_ok = (type(width) is int and type(height) is int and 64 <= width <= 1600 and 64 <= height <= 1200)
    else:
        dims_ok = ((width, height) == ((400, 300) if preview.get('target') in ('hand_rgb1.rgb', 'hand_rgb2.rgb') else (800, 300)))
    if (type(width) is not int or type(height) is not int or type(size) is not int or
            not dims_ok or not 4 <= size <= MAX_IMAGE):
        raise ValueError('Invalid native preview bounds')
    fd = os.open(expected, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError('Invalid preview file type/length')
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            image = handle.read(MAX_IMAGE + 1)
        if len(image) != size or not image.startswith(b'\xff\xd8') or not image.endswith(b'\xff\xd9'):
            raise ValueError('Invalid JPEG framing/length')
    finally:
        os.close(fd)
    return image, MANIFEST.pack(width, height, size, hashlib.sha256(image).digest())


class PreviewTransfer:
    """One bounded transfer. read() is pure; a write selects an id+offset slice.

    Repeated CHUNK/META operations are idempotent; repeated START never invokes
    IPC twice. A client must reject mismatching IDs/offsets/lengths and verify
    SHA256+JPEG before displaying. No data is carried by the status stream.
    """
    def __init__(self, executor=preview_command, status_reader=live_status,
                 clock=time.monotonic, image_reader=read_image, cleanup=None):
        self.executor, self.status_reader = executor, status_reader
        self.clock, self.image_reader = clock, image_reader
        self.cleanup = cleanup or self._cleanup
        self.active = None
        self.task = None
        self.tasks = set()
        self.used = deque(maxlen=256)
        self.response = HEADER.pack(1, 0x80 + UNAVAILABLE, bytes(8), 0, 0)
        self.closed = False

    @staticmethod
    def _cleanup(request_id):
        for directory in (DIRECTORY,'/run/rv_wrist_capture'):
            try:os.unlink(os.path.join(directory, 'preview-%s.jpg' % request_id.hex()))
            except OSError:pass

    def _idle(self):
        try:
            actual = self.status_reader()
            if not isinstance(actual, dict) or actual.get('state') != 'IDLE':
                return False
            baseline = actual.get('adc_baseline')
            return baseline is None or (isinstance(baseline, dict) and baseline.get('busy') is False)
        except Exception:
            return False

    def _error(self, request_id, code):
        self.response = HEADER.pack(1, 0x80 + code, request_id, 0, 0)

    def read(self):
        self.tick()
        return self.response

    def cancel(self, code=CANCELLED):
        active = self.active
        if active is None:
            return
        self.active = None
        active['cancelled'] = True
        active['image'] = active['manifest'] = b''
        self.cleanup(active['id'])
        kind = code if code == CANCELLED else 0x80 + code
        self.response = HEADER.pack(1, kind, active['id'], 0, 0)

    def tick(self):
        active = self.active
        if active is None:
            return
        now = self.clock()
        if not self._idle():
            self.cancel(NOT_IDLE)
        elif now - active['touched'] > IDLE_TIMEOUT or now - active['created'] > TRANSFER_TIMEOUT:
            self.cancel(EXPIRED)

    def submit(self, value):
        self.tick()
        packet = bytes(value)
        # Auxiliary v1 JSON request chunk: version=1, op=1, 16-byte header + UTF-8 JSON bytes
        if len(packet) > COMMAND.size and packet[0] == 1 and packet[1] == START:
            try:
                version, op, request_id, offset, value_size = COMMAND.unpack_from(packet, 0)
                if version != 1 or not any(request_id) or not 20 <= value_size <= 512:
                    raise ValueError('Invalid auxiliary header')
                payload = packet[COMMAND.size:]
                if offset + len(payload) > 1024:
                    raise ValueError('Auxiliary request too large')
            except (ValueError, TypeError, struct.error):
                self._error(bytes(8), BAD_REQUEST)
                return
            if self.closed:
                self._error(request_id, UNAVAILABLE)
                return
            now = self.clock()
            if offset == 0:
                if (self.active is not None and self.active.get('mode') == 'aux'
                        and self.active.get('aux_response') is not None
                        and not any(not t.done() for t in self.tasks)):
                    self.active = None
                if self.active is not None or any(not t.done() for t in self.tasks):
                    self._error(request_id, BUSY)
                    return
                if request_id in self.used:
                    self._error(request_id, STALE)
                    return
                if not self._idle():
                    self._error(request_id, NOT_IDLE)
                    return
                self.active = {
                    'mode': 'aux', 'id': request_id, 'created': now, 'touched': now,
                    'req_buf': bytearray(payload), 'committed': False,
                    'aux_response': None, 'cancelled': False, 'error': None,
                    'image': b'', 'manifest': b'',
                }
                self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
                return
            active = self.active
            if (active is None or active.get('mode') != 'aux' or active['id'] != request_id
                    or active.get('committed') or offset != len(active['req_buf'])):
                self._error(request_id, BAD_REQUEST)
                return
            active['touched'] = now
            active['req_buf'].extend(payload)
            return

        # Auxiliary v1 control ops (COMMIT=4, READ=3, CANCEL=2) on an active aux session
        if (len(packet) == COMMAND.size and self.active is not None
                and self.active.get('mode') == 'aux'):
            try:
                version, op, request_id, offset, value_size = COMMAND.unpack(packet)
                if version != 1 or op not in (CANCEL, META, CHUNK) or not any(request_id) or not 20 <= value_size <= 512:
                    raise ValueError('Invalid auxiliary op')
            except (ValueError, TypeError, struct.error):
                self._error(bytes(8), BAD_REQUEST)
                return
            active = self.active
            if request_id != active['id']:
                self._error(request_id, STALE)
                return
            active['touched'] = self.clock()
            if op == CANCEL:
                self.cancel()
                return
            if op == CHUNK:  # op == 4: COMMIT
                if active.get('committed') or offset != len(active['req_buf']):
                    self._error(request_id, BAD_REQUEST)
                    return
                try:
                    req_obj = json.loads(bytes(active['req_buf']).decode('utf-8'))
                    if not isinstance(req_obj, dict):
                        raise ValueError('Auxiliary request must be JSON object')
                except Exception:
                    self.active = None
                    self._error(request_id, BAD_REQUEST)
                    return
                active['committed'] = True
                self.used.append(request_id)
                self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
                self.task = asyncio.create_task(self._run_auxiliary(active, req_obj))
                self.tasks.add(self.task)
                self.task.add_done_callback(self.tasks.discard)
                return
            if op == META:  # op == 3: READ response chunk
                data = active.get('aux_response')
                if data is None:
                    self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
                    return
                if offset >= len(data):
                    self._error(request_id, BAD_REQUEST)
                    return
                piece = data[offset:offset + value_size - HEADER.size]
                self.response = HEADER.pack(1, META_DATA, request_id, offset, len(data)) + piece
                return

        try:
            target='ego.yctc'
            if len(packet)==17 and packet[:2]==bytes([2,START]):
                target={1:'hand_rgb1.rgb',2:'hand_rgb2.rgb'}[packet[16]]
                value=bytes([1])+packet[1:16]
            op, request_id, offset, value_size = decode_command(value)
        except (ValueError, TypeError, KeyError, struct.error):
            self._error(bytes(8), BAD_REQUEST)
            return
        if self.closed:
            self._error(request_id, UNAVAILABLE)
            return
        if op == START:
            if self.active is not None or any(not t.done() for t in self.tasks):
                self._error(request_id, BUSY)
                return
            if request_id in self.used:
                self._error(request_id, STALE)
                return
            if not self._idle():
                self._error(request_id, NOT_IDLE)
                return
            self.used.append(request_id)
            now = self.clock()
            active = {'mode': 'legacy', 'id': request_id, 'created': now, 'touched': now, 'target': target,
                      'image': b'', 'manifest': b'', 'cancelled': False, 'error': None}
            self.active = active
            self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
            self.task = asyncio.create_task(self._capture(active))
            self.tasks.add(self.task)
            self.task.add_done_callback(self.tasks.discard)
            return
        active = self.active
        if active is None or request_id != active['id']:
            self._error(request_id, STALE)
            return
        active['touched'] = self.clock()
        if op == CANCEL:
            self.cancel()
            return
        if active['error'] is not None:
            self._error(request_id, active['error'])
            return
        if not active['image']:
            self.response = HEADER.pack(1, PENDING, request_id, 0, 0)
            return
        data = active['manifest'] if op == META else active['image']
        if offset >= len(data):
            self._error(request_id, BAD_REQUEST)
            return
        piece = data[offset:offset + value_size - HEADER.size]
        kind = META_DATA if op == META else IMAGE_DATA
        self.response = HEADER.pack(1, kind, request_id, offset, len(data)) + piece

    async def _run_auxiliary(self, active, req_obj):
        request_id = active['id']
        action = str(req_obj.get('action') or '')
        try:
            if action == 'preview':
                target = str(req_obj.get('target') or 'ego.yctc')
                result = await asyncio.wait_for(
                    self.executor(request_id.hex(), timeout=CAPTURE_TIMEOUT, target=target),
                    CAPTURE_TIMEOUT,
                )
                if active['cancelled'] or self.active is not active:
                    return
                if not isinstance(result, dict) or result.get('ok') is not True:
                    code = str((result or {}).get('code') or 'preview_failed')
                    msg = str((result or {}).get('error') or (result or {}).get('message') or '预览抓拍失败')
                    reply = {'ok': False, 'code': code, 'message': msg}
                else:
                    image, _manifest = await asyncio.to_thread(self.image_reader, result, request_id.hex())
                    if active['cancelled'] or self.active is not active:
                        return
                    if not self._idle():
                        reply = {'ok': False, 'code': 'not_idle', 'message': '板端不在空闲状态'}
                    else:
                        preview_info = result.get('preview') or {}
                        reply = {
                            'ok': True,
                            'data': {
                                'target': str(preview_info.get('target') or target),
                                'jpeg_base64': base64.b64encode(image).decode('ascii'),
                                'sha256': hashlib.sha256(image).hexdigest(),
                                'source_age_ms': max(0, int(preview_info.get('source_age_ms') or 0)),
                            },
                        }
            elif action == 'catalog':
                before = req_obj.get('before', 0)
                before_int = int(before) if isinstance(before, int) and before > 0 else 0
                result = await asyncio.wait_for(
                    auxiliary_command(request_id.hex(), {'action': 'catalog', 'before': before_int}, timeout=10.0),
                    10.0,
                )
                if active['cancelled'] or self.active is not active:
                    return
                if isinstance(result, dict) and result.get('ok') is True:
                    reply = {'ok': True, 'data': result.get('data') or {'version': 1, 'items': [], 'has_more': False, 'next_before': None}}
                else:
                    reply = {
                        'ok': False,
                        'code': str((result or {}).get('code') or 'catalog_failed'),
                        'message': str((result or {}).get('message') or (result or {}).get('error') or '读取录制列表失败'),
                    }
            elif action == 'output':
                path = str(req_obj.get('path') or '')
                result = await asyncio.wait_for(
                    auxiliary_command(request_id.hex(), {'action': 'output', 'path': path}, timeout=8.0),
                    8.0,
                )
                if active['cancelled'] or self.active is not active:
                    return
                if isinstance(result, dict) and result.get('ok') is True:
                    reply = {'ok': True, 'data': result.get('data') or {'output_root': path}}
                else:
                    reply = {
                        'ok': False,
                        'code': str((result or {}).get('code') or 'output_failed'),
                        'message': str((result or {}).get('message') or (result or {}).get('error') or '保存目录设置失败'),
                    }
            else:
                reply = {'ok': False, 'code': 'unsupported', 'message': '当前板端不支持该扩展操作'}
        except asyncio.TimeoutError:
            reply = {'ok': False, 'code': 'timeout', 'message': '板端取图超时'}
        except Exception as exc:
            reply = {'ok': False, 'code': 'auxiliary_failed', 'message': str(exc)[:180]}
        finally:
            self.cleanup(request_id)
        if not active['cancelled'] and self.active is active:
            active['aux_response'] = json.dumps(reply, separators=(',', ':'), ensure_ascii=False).encode('utf-8')

    async def _capture(self, active):
        request_id = active['id']
        try:
            options={'timeout':CAPTURE_TIMEOUT}
            if active['target']!='ego.yctc':options['target']=active['target']
            result = await asyncio.wait_for(self.executor(request_id.hex(), **options), CAPTURE_TIMEOUT)
            if active['cancelled'] or self.active is not active:
                return
            if not isinstance(result, dict) or result.get('id') != request_id.hex() or result.get('action') != 'preview':
                raise ValueError('Mismatched preview result')
            if result.get('ok') is not True:
                reason = result.get('code') or result.get('error')
                active['error'] = (NOT_IDLE if reason in ('busy', 'not_idle', 'baseline_busy', 'recording', 'preview_busy')
                                   else TIMEOUT if reason == 'preview_timeout'
                                   else BAD_IMAGE if reason == 'preview_failed' else UNAVAILABLE)
                return
            if result.get('backend')=='sdk' and (result.get('preview') or {}).get('target')!=active['target']:
                raise ValueError('Snapshot target mismatch')
            image, manifest = await asyncio.to_thread(self.image_reader, result, request_id.hex())
            if active['cancelled'] or self.active is not active:
                return
            if not self._idle():
                self.cancel(NOT_IDLE)
                return
            active['image'], active['manifest'] = image, manifest
        except asyncio.TimeoutError:
            if self.active is active:
                active['error'] = TIMEOUT
        except (OSError, ValueError, TypeError, KeyError):
            if self.active is active:
                active['error'] = BAD_IMAGE
        except Exception:
            if self.active is active:
                active['error'] = UNAVAILABLE
        finally:
            self.cleanup(request_id)

    async def close(self):
        self.closed = True
        self.cancel()
        for task in tuple(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
