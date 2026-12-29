#!/usr/bin/python3 -ISB
# Collector fstrim guard v1
"""Require an idle recorder and verify each automatic eMMC target."""
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys

# Keep the existing dpkg diversion across upgrades of earlier RV1126B boards.
REAL = '/usr/lib/rv1126-fstrim/fstrim.real'
STATE = Path('/run/rv_wrist_capture/status.json')
SOCKET = '/run/rv_capture_hub/control.sock'
BOOT = Path('/proc/sys/kernel/random/boot_id')
SYS = Path('/sys/dev/block')
# Use both the mount point and its actual block device, not the filesystem type.
INTERNAL = ('/', '/userdata', '/oem')
VENDOR = ['--listed-in', '/etc/fstab:/proc/self/mountinfo', '--verbose', '--quiet-unsupported']


def internal_targets():
    valid = []
    for mount in INTERNAL:
        try:
            st = os.stat(mount, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or not os.path.ismount(mount):
                continue
            node = SYS / f'{os.major(st.st_dev)}:{os.minor(st.st_dev)}'
            part = node.resolve(strict=True)
            disk = part.parent
            if ((part/'partition').is_file() and
                    (disk/'device/type').read_text().strip() == 'MMC' and
                    (disk/'removable').read_text().strip() == '0'):
                valid.append(mount)
        except (OSError, RuntimeError):
            continue
    return valid


def state_problem(s):
    if s.get('state') != 'IDLE':
        return 'recorder=' + str(s.get('state','unknown'))
    if s.get('preview_busy') or (s.get('adc_baseline') or {}).get('busy'):
        return 'preview or baseline busy'
    return ''


def check_idle():
    # A busy snapshot is sufficient to veto. Never accept an old IDLE file alone.
    try:
        saved = json.loads(STATE.read_bytes())
        reason = state_problem(saved)
        if reason:
            return reason
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.5)
            sock.connect(SOCKET)
            pid, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0 or pid != saved['pid']:
                return 'recorder identity changed'
            sock.sendall(b'{"action":"status"}\n')
            with sock.makefile('rb') as reader:
                reply = json.loads(reader.readline(65536))
        live = reply['status']
        if (reply.get('ok') is not True or live['pid'] != pid or
                live['boot_id'] != BOOT.read_text().strip() or live['boot_id'] != saved['boot_id'] or
                not live['instance'] or live['instance'] != saved['instance'] or
                not live['board']['model'] or live['board']['model'] == 'unknown' or
                live['board']['model'] != saved['board']['model']):
            return 'recorder identity not verified'
        return state_problem(live)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, struct.error):
        return 'recorder status unavailable'


def system_job():
    return any(line.rstrip().endswith('/fstrim.service')
               for line in Path('/proc/self/cgroup').read_text().splitlines())


def run(args, automatic, call, inspect=False):
    why = check_idle()
    if inspect:
        print(json.dumps({'mode':'automatic' if automatic else 'manual',
                          'inhibit':why, 'internal_mounts':internal_targets(),
                          'would_start':not bool(why) and bool(internal_targets())}, ensure_ascii=False))
        return 0
    if why:
        print(f'Collector: fstrim skipped ({why})',file=sys.stderr)
        return 0 if automatic else 1
    if not automatic:
        return call([REAL,*args])
    targets = internal_targets()
    if not targets:
        print('Collector: no verified internal eMMC mounts; skipping fstrim',file=sys.stderr)
        return 0
    status = 0
    for path in targets:
        if path not in internal_targets():
            continue
        why = check_idle()
        if why:
            print(f'Collector: remaining fstrim skipped ({why})',file=sys.stderr)
            break
        result=call([REAL,'--verbose','--quiet-unsupported',path])
        if result:
            status=result
    return status


def main(args):
    if args in (['--collector-inspect'], ['--rv1126-inspect']):
        return run(VENDOR,True,None,inspect=True)
    if args in (['-h'],['--help'],['--version'],['-V']):
        return subprocess.call([REAL,*args])
    # Keep the distribution's service and timer unchanged. Use only verified
    # targets for its exact command, even when invoked outside its cgroup.
    automatic = args == VENDOR or system_job()
    if automatic and args != VENDOR:
        # Never turn unrecognised options (especially --dry-run) into a trim.
        print('Collector: unexpected fstrim.service command, skipping',file=sys.stderr)
        return 0
    return run(args,automatic,subprocess.call)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
