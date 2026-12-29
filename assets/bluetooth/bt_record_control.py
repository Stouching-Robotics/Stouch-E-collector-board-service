#!/usr/bin/env python3
"""Bounded BLE command handling; explicit start/stop only, never toggle/replay.
Collector owns all storage checks/recording transitions via local root-only IPC.
"""
from __future__ import annotations
import asyncio
import collections
import json
import os
import re
import socket
import stat
import time
import uuid

CONTROL_UUID = '12345678-1234-5678-1234-56789abcdef4'
SOCKET_PATH = '/run/rv_capture_hub/control.sock'
STATUS_PATH = '/run/rv_capture_hub/status.json'
MAX_PENDING = 4
PROFILE_START = {2:'grippers_ego',3:'ego',4:'ego_glove',5:'ego_glove',6:'ego_finger',7:'ego_glove_wrist',8:'ego_wrist'}
HUB_STATUS = '/run/rv_capture_hub/status.json'
PREVIEW_EXECUTABLES = ('/usr/bin/ffmpeg', '/usr/local/sbin/rv-preview-ffmpeg')


def live_status(path=None):
    path = STATUS_PATH if path is None else path
    try:
        with open(path, encoding='utf-8') as file:
            value = json.load(file)
            modified = os.fstat(file.fileno()).st_mtime
        if not isinstance(value, dict):
            return None
        hub = str(path) == STATUS_PATH or 'collector' in value
        actual = value.get('collector') if hub else value
        if not isinstance(actual, dict):
            return None
        pid = int(value['pid'])
        if pid <= 1 or actual.get('pid', pid) != pid:
            return None
        with open('/proc/%s/stat' % pid) as file:
            fields = file.read().rsplit(')', 1)[1].split()
        if fields[0] == 'Z' or str(actual.get('proc_start_ticks')) != fields[19]:
            return None
        with open('/proc/sys/kernel/random/boot_id') as file:
            if value.get('boot_id') != file.read().strip():
                return None
        if hub:
            stamp = value.get('heartbeat_mono_ns')
            if stamp is None:  # Compatibility with older hub releases.
                if abs(time.time() - modified) > 5:
                    return None
            elif type(stamp) is not int or not 0 <= time.monotonic_ns() - stamp <= 5_000_000_000:
                return None
        elif os.path.basename(os.readlink('/proc/%s/exe' % pid)).replace(' (deleted)', '') != 'rv_collect':
            return None
        return actual
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return None


def control_socket_available():
    try:
        return stat.S_ISSOCK(os.stat(SOCKET_PATH).st_mode)
    except OSError:
        return False


def decode_command(value):
    packet = bytes(value)
    if len(packet) == 14 and packet[0] == 3 and packet[1] in (1, 4):
        mask = packet[10] | (packet[11] << 8)
        flags = packet[12]
        catalog_rev = packet[13]
        op = 'start_custom' if packet[1] == 1 else 'select_custom'
        return packet[2:10].hex(), '%s %d %d %d' % (op, mask, flags, catalog_rev)
    if len(packet) == 11 and packet[0] == 2 and packet[1] in (1,4) and packet[10] in PROFILE_START:
        return packet[2:10].hex(), ('start ' if packet[1]==1 else 'select ') + PROFILE_START[packet[10]]
    if len(packet) != 10 or packet[0] != 1:
        raise ValueError('Expected version1 packet with an 8-byte payload')
    if packet[1] in (1, 2, 3):
        return packet[2:].hex(), {1: 'start', 2: 'stop', 3: 'baseline'}[packet[1]]
    if packet[1] == 4:
        # Time sync: the payload is epoch milliseconds, big-endian. The hex
        # payload doubles as the request ID so repeated syncs stay distinct.
        milliseconds = int.from_bytes(packet[2:], 'big')
        if milliseconds <= 0:
            raise ValueError('Time sync needs a positive epoch value')
        return packet[2:].hex(), 'time %d' % milliseconds
    raise ValueError('Unsupported control operation')


async def collector_command(request_id, action, timeout=20, socket_path=SOCKET_PATH):
    if socket_path == SOCKET_PATH:
        if not re.fullmatch('[0-9a-f]{16}',request_id):
            raise ValueError('Invalid request ID')
        parts=action.split()
        request=dict(id=request_id,action=parts[0])
        if parts[0] in ('start','select'):
            request['profile']=parts[1] if len(parts)>1 else (live_status() or {}).get('selected_profile','ego')
            if request['profile'] not in PROFILE_START.values():raise ValueError('Invalid profile')
        elif parts[0] in ('start_custom','select_custom'):
            if len(parts)!=4 or not all(p.isdigit() for p in parts[1:]):
                raise ValueError('Invalid custom selection payload')
            mask,flags,rev=int(parts[1]),int(parts[2]),int(parts[3])
            if not (0<=mask<=65535 and 0<=flags<=255 and 0<=rev<=255):
                raise ValueError('Custom selection value out of range')
            request.update(device_mask=mask,flags=flags,catalog_rev=rev)
        elif parts[0]=='time':
            if len(parts)!=2 or not parts[1].isdigit():raise ValueError('Invalid clock')
            request['milliseconds']=int(parts[1])
        elif parts[0] not in ('stop','status','baseline'):raise ValueError('Invalid action')
        reader,writer=await asyncio.wait_for(asyncio.open_unix_connection(socket_path),timeout=5)
        try:
            writer.write((json.dumps(request)+'\n').encode());await writer.drain()
            result=json.loads(await asyncio.wait_for(reader.readline(),timeout=38))
            if (not isinstance(result, dict) or result.get('id') != request_id or
                    result.get('action') != parts[0] or type(result.get('ok')) is not bool):
                raise ValueError('Hub reply ID/action mismatch')
            result['action']=action
            return result
        finally:
            writer.close();await writer.wait_closed()
    if (not re.fullmatch('[0-9a-f]{16}', request_id) or
            not re.fullmatch(r'(start(?: (?:ego|ego_glove|ego_finger))?|stop|status|baseline|time \d{1,20})', action)):
        raise ValueError('Invalid IPC request')
    directory = os.path.dirname(socket_path)
    local = os.path.join(directory, 'client-%s.sock' % uuid.uuid4().hex)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        sock.bind(local)
        os.chmod(local, 0o600)
        sock.connect(socket_path)
        loop = asyncio.get_running_loop()
        await loop.sock_sendall(sock, ('%s %s' % (request_id, action)).encode('ascii'))
        payload = await asyncio.wait_for(loop.sock_recv(sock, 16384), timeout)
        result = json.loads(payload)
        if result.get('id') != request_id or result.get('action') != action or type(result.get('ok')) is not bool:
            raise ValueError('Collector response ID/action mismatch')
        return result
    finally:
        sock.close()
        try: os.unlink(local)
        except OSError: pass


def managed_options():
    # Only the hub-owned main collector can execute explicit profile commands.
    try:
        with open(HUB_STATUS, encoding='utf-8') as source:
            report = json.load(source)
        options = report['recording_options']
        if report.get('backend') not in ('legacy','sdk','umi') or not isinstance(options, list):
            return None
        result = [option for option in options if isinstance(option, dict) and
                  option.get('id') in PROFILE_START.values()]
        family = report.get('peripheral_family')
        family_id = {'glove': 'ego_glove', 'finger': 'ego_finger'}.get(family)
        if family_id and not any(option['id'] == family_id for option in result):
            result.append(dict(id=family_id, ready=False,
                               reason='等待左右设备和双目就绪'))
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def glove_initialization(actual):
    """Bounded collector-owned readiness; missing/invalid data never enables start.

    Do not open tty devices here: the collector is their sole reader and gates
    GPIO and BLE starts alike. Counts refer to the latest non-empty 0x05 mask,
    not sixteen cached channels. State is forwarded, not inferred from journal.
    """
    value = (actual or {}).get('glove_init')
    fallback = dict(version=1, policy='sdk75', can_record=False, reason='unknown')
    absent = dict(present=False, state='absent', ready=False,
                  ready_count=0, fresh_count=0, age_ms=None)
    fallback.update(left=dict(absent), right=dict(absent))
    if not isinstance(value, dict) or type(value.get('version')) is not int or value.get('version') != 1 or value.get('policy') != 'sdk75':
        return fallback
    result = dict(version=1, policy='sdk75', can_record=False, reason='unknown')
    for side in ('left', 'right'):
        hand = value.get(side)
        if not isinstance(hand, dict): return fallback
        present, ready = hand.get('present'), hand.get('ready')
        count, total, age = hand.get('ready_count'), hand.get('fresh_count'), hand.get('age_ms')
        state = hand.get('state')
        if (type(present) is not bool or type(ready) is not bool or
                type(count) is not int or type(total) is not int or
                not 0 <= count <= total <= 16 or
                (age is not None and (type(age) is not int or age < 0)) or
                state not in ('absent', 'unknown', 'initializing', 'ready', 'stale')):
            return fallback
        kind, sync_mode = hand.get('kind'), hand.get('sync_mode')
        layout_ready = (kind == 'fingertip' and sync_mode in ('fsin', 'free_running') and
                        type(age) is int and (sync_mode == 'fsin' or age <= 5000))
        effective_ready = (present and ready and state == 'ready' and (layout_ready or (
                           type(age) is int and age <= 5000 and total > 0 and count * 4 >= total * 3)))
        if ready and not effective_ready: return fallback
        if not present and (state != 'absent' or ready or count or total or age is not None): return fallback
        if present and state == 'absent': return fallback
        result[side] = dict(present=present, state=state, ready=effective_ready,
                            ready_count=count, fresh_count=total,
                            age_ms=min(age, 2147483647) if age is not None else None)
        kind = hand.get('kind')
        result[side]['kind'] = kind if kind in ('tactile', 'tactile_imu', 'fingertip',
                                                'sync_pulse') else None
        if sync_mode in ('unknown', 'free_running', 'fsin'):
            result[side]['sync_mode'] = sync_mode
    reason = value.get('reason')
    profile = value.get('device_profile')
    if profile in ('stereo_only', 'stereo_glove', 'stereo_fingertip', 'unsupported', 'unresolved'):
        result['device_profile'] = profile
    if reason not in ('ready', 'no_gloves', 'initializing', 'unknown', 'stale', 'unresolved', 'device_mix_unsupported'):
        return fallback
    result['reason'] = reason
    if type(value.get('can_record')) is not bool: return fallback
    left_only = value.get('record_left_only', False)
    if type(left_only) is not bool: return fallback
    result['record_left_only'] = left_only
    available = value.get('record_available', False)
    if type(available) is not bool: return fallback
    result['record_available'] = available
    mask = value.get('selected_mask', 0)
    if available:
        if type(mask) is not int or mask not in range(4): return fallback
        result['selected_mask'] = mask
        for i, side in enumerate(('left', 'right')):
            result[side]['selected'] = bool(mask & (1 << i))
        if any(mask & (1 << i) and not result[side]['present']
               for i, side in enumerate(('left', 'right'))): return result
        hands = [result[side] for i, side in enumerate(('left', 'right')) if mask & (1 << i)]
    else:
        hands = [result[side] for side in (('left',) if left_only else ('left', 'right')) if result[side]['present']]
    if left_only and not result['left']['present']: return result
    result['can_record'] = (value['can_record'] and
                            ((reason == 'no_gloves' and not hands) or
                             (reason == 'ready' and bool(hands) and all(h['ready'] for h in hands))))
    return result


def adc_baseline_status(actual):
    """Forward bounded collector-owned metadata; matrices remain local only.

    Missing/invalid/old native support must never advertise a usable button.
    Identity is the actual USB serial, not hand position or a cached MAC.
    """
    absent = dict(present=False, serial='', frames=0, saved=False)
    fallback = dict(version=1, supported=False, busy=False, target_frames=10,
                    left=dict(absent), right=dict(absent))
    value = (actual or {}).get('adc_baseline')
    if not isinstance(value, dict): return fallback
    # Preserve a true busy bit even if the rest of the native report is invalid;
    # a malformed capability must not make recording appear safe to dispatch.
    fallback['busy'] = value.get('busy') is True
    if (type(value.get('version')) is not int or value['version'] != 1 or
            type(value.get('supported')) is not bool or
            type(value.get('busy')) is not bool or
            type(value.get('target_frames')) is not int or value['target_frames'] != 10):
        return fallback
    result = dict(version=1, supported=value['supported'], busy=value['busy'], target_frames=10)
    for side in ('left', 'right'):
        hand = value.get(side)
        if not isinstance(hand, dict): return fallback
        present, serial, frames, saved = (hand.get(key) for key in ('present', 'serial', 'frames', 'saved'))
        if (type(present) is not bool or type(saved) is not bool or
                type(frames) is not int or not 0 <= frames <= 10 or
                not isinstance(serial, str) or len(serial) > 63 or
                (serial and not re.fullmatch('[A-Za-z0-9_-]+', serial)) or
                (present and not serial) or
                (not present and (serial or frames or saved))):
            return fallback
        result[side] = dict(present=present, serial=serial, frames=frames, saved=saved)
    return result


def recording_clock(actual):
    """Forward only collector-owned monotonic elapsed; never derive wall/fps time.

    Clock identity changes on process restart, allowing the app to invalidate
    locally advancing elapsed values. Missing/old/malformed fields stay unknown.
    """
    actual = actual if isinstance(actual, dict) else {}
    elapsed, clock_id = actual.get('recording_elapsed_ms'), actual.get('recording_clock_id')
    if (not isinstance(clock_id, str) or not 0 < len(clock_id) <= 96 or
            any(ord(c) < 32 or ord(c) > 126 for c in clock_id) or
            clock_id != actual.get('instance')):
        return dict(recording_elapsed_ms=None, recording_clock_id=None)
    if type(elapsed) is not int or not 0 <= elapsed <= 9007199254740991:
        elapsed = None
    return dict(recording_elapsed_ms=elapsed, recording_clock_id=clock_id)


def error_code(value):
    return value if isinstance(value, str) and re.fullmatch('[a-z0-9_]{1,31}', value) else ''


class RecordingControl:
    def __init__(self, executor=collector_command, status_reader=live_status, *, log=None):
        self.execute = executor
        self.read_status = status_reader
        self.log = log
        self.results = collections.OrderedDict()
        self.pending = {}
        self.pending_actions = {}
        self.closed = False

    def capability(self):
        actual = self.read_status()
        is_socket = control_socket_available()
        # Keep only the newest start/stop pair on air. Eight historical full
        # results made >150 MTU23 fragments and exceeded real phone assembly
        # latency; local dedup still retains 64 IDs independently.
        recent = list(self.results.values())[-2:]
        while len(recent) > 1 and len(json.dumps(recent, separators=(',', ':')).encode()) > 600:
            recent.pop(0)
        options = managed_options() if actual and is_socket else None
        on_air_results = [dict(result, action='start')
                          if result.get('action', '').startswith(('start ', 'start_custom'))
                          else (dict(result, action='select')
                                if result.get('action', '').startswith(('select ', 'select_custom'))
                                else result)
                          for result in recent]
        capability = dict(supported=bool(actual and is_socket), version=1,
                    encrypted_write=False, access='public', pairing_required=False, state=(actual or {}).get('state', 'UNAVAILABLE'),
                    current_take=(actual or {}).get('current_take'), path=str((actual or {}).get('path', ''))[:160],
                    last_error=str((actual or {}).get('last_error', ''))[:160],
                    last_error_code=error_code((actual or {}).get('last_error_code')),
                    glove_init=glove_initialization(actual), adc_baseline=adc_baseline_status(actual),
                    **recording_clock(actual), results=on_air_results)
        # Older Android builds already display these two fields.
        reason = (actual or {}).get('stop_reason')
        if isinstance(reason, dict) and reason.get('code') == 'sd_low_space' and not capability['last_error']:
            capability['last_error_code'] = 'sd_low_space'
            capability['last_error'] = str(reason.get('message', ''))[:160]
        if options is not None:
            capability.update(profiles=True, profile_version=2, recording_options=options)
        if isinstance(actual, dict) and isinstance(actual.get('selectable_devices'), list):
            capability.update(custom_selection=True, control_v3=True)
        capability['legacy_preview'] = bool(
            capability['supported'] and
            actual.get('ego_preview_available', actual.get('ego_ready')) and
            any(os.access(path, os.X_OK) for path in PREVIEW_EXECUTABLES))
        return capability

    def remember(self, result):
        # Only command outcome fields belong over the air; native PID/boot
        # identity is local validation metadata, not app command provenance.
        reason = result.get('last_error') or result.get('error') or ''
        result = {key: result[key] for key in
                  ('id', 'action', 'ok', 'code', 'state', 'current_take', 'path', 'last_error', 'last_error_code')
                  if key in result}
        # Avoid unbounded native error/path payloads; keep the entire state
        # snapshot under the 255*16-byte legacy notification framing limit.
        result['path'] = str(result.get('path', ''))[:160]
        result['last_error'] = str(reason)[:160]
        result['last_error_code'] = error_code(result.get('last_error_code'))
        self.results[result['id']] = result
        self.results.move_to_end(result['id'])
        while len(self.results) > 64: self.results.popitem(last=False)
        if self.log is not None:
            self.log(f"control id={result['id']} action={result['action']!r} "
                     f"ok={result['ok']} code={result.get('code', '')!r} error={result['last_error']!r}")

    def reject(self, request_id, action, code, message):
        actual = self.read_status() or {}
        self.remember(dict(id=request_id, action=action, ok=False, code=code,
                           state=actual.get('state', 'UNAVAILABLE'), current_take=actual.get('current_take'),
                           path=actual.get('path', ''), last_error=message))

    def submit(self, packet):
        if self.closed: return
        try: request_id, action = decode_command(packet)
        except (ValueError, TypeError): return
        previous = self.results.get(request_id)
        if previous:
            if previous['action'] != action: self.reject(request_id, action, 'conflict', 'Request ID reused for a different action')
            return
        if request_id in self.pending:
            # Same-ID retries never execute a second recording transition.
            if self.pending_actions[request_id] != action:
                self.reject(request_id, action, 'conflict', 'Request ID reused while command pending')
            return
        if len(self.pending) >= MAX_PENDING:
            self.reject(request_id, action, 'busy', 'Too many pending commands')
            return
        task = asyncio.create_task(self.run(request_id, action))
        self.pending[request_id] = task
        self.pending_actions[request_id] = action

    async def run(self, request_id, action):
        try:
            capability = self.capability()
            # STOP is idempotent. On stale status, ask the live socket and require its ACK.
            if not capability['supported'] and not (action == 'stop' and control_socket_available()):
                self.reject(request_id, action, 'unavailable', 'Collector control endpoint unavailable')
                return
            if action.startswith('start '):
                profile = action.split(' ', 1)[1]
                if not any(option.get('id') == profile and option.get('ready') is True
                           for option in capability.get('recording_options', ())):
                    self.reject(request_id, action, 'profile_not_ready', 'Recording profile is not ready')
                    return
            if action == 'baseline' and not adc_baseline_status(self.read_status())['supported']:
                self.reject(request_id, action, 'unsupported', 'Collector has no ADC baseline capability')
                return
            result = await self.execute(request_id, action)
            self.remember(result)
        except asyncio.TimeoutError:
            self.reject(request_id, action, 'timeout', 'Execution outcome unknown; check actual state before retrying')
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.reject(request_id, action, 'unavailable', 'Execution outcome unknown: %s' % error)
        finally:
            self.pending.pop(request_id, None)
            self.pending_actions.pop(request_id, None)

    async def close(self):
        self.closed = True
        tasks = list(self.pending.values())
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
