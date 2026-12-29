#!/usr/bin/env python3
"""Install the validated SWT6621S SHARE profile and Bless +8 dBm default."""
import argparse
import ast
import copy
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath

SHARE_SHA256 = '13e120659acd80066ea71db418cf8518e47086fa4c08cde2b28e63d41672f6ae'
ALONE_SHA256 = '8a3875ca90672ae87a28c5a629a218a98cbf3377a09757525601e3fb279b1693'
NV_PATH = '/lib/firmware/SWT6621S_NV_SDIO.bin'
STATE_DIR = '/var/lib/rv_collect-bluetooth'
POWER = re.compile(r'(?m)^(\s*self\._tx_power\s*:\s*int\s*=\s*)([+-]?\d+)\b')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_write(path, data, mode=0o644, uid=None, gid=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if hasattr(os, 'geteuid') and os.geteuid() == 0 and uid is not None:
            os.chown(temporary, uid, gid)
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def snapshot(path):
    if not os.path.lexists(path):
        return dict(existed=False, data=b'')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError('Expected a regular file: ' + str(path))
    return dict(existed=True, data=path.read_bytes(), mode=stat.S_IMODE(info.st_mode),
                uid=info.st_uid, gid=info.st_gid,
                symlink=os.readlink(path) if path.is_symlink() else None)


def restore(path, original):
    if not original['existed']:
        if os.path.lexists(path):
            path.unlink()
    elif original.get('symlink') is not None:
        fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
        os.close(fd)
        os.unlink(temporary)
        try:
            os.symlink(original['symlink'], temporary)
            os.replace(temporary, path)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    else:
        atomic_write(path, original['data'], original['mode'], original['uid'], original['gid'])


def patched_power(data):
    text = data.decode('utf-8')
    ast.parse(text)
    matches = list(POWER.finditer(text))
    if len(matches) != 1:
        raise RuntimeError('Expected exactly one literal Bless self._tx_power default')
    match = matches[0]
    result = text[:match.start(2)] + '8' + text[match.end(2):]
    ast.parse(result)
    return result.encode('utf-8')


class Setup:
    def __init__(self, payload, root='/', bless_file=None):
        self.root = Path(root).resolve()
        self.payload = Path(payload)
        self.bless_file = bless_file
        self.state_dir = self.path(STATE_DIR)
        self.state_path = self.state_dir / 'state.json'

    def path(self, name):
        value = PurePosixPath(str(name))
        if not value.is_absolute() or '..' in value.parts or '\\' in str(name):
            raise RuntimeError('Expected an absolute board path: ' + str(name))
        return self.root.joinpath(*value.parts[1:])

    def library_path(self):
        if self.bless_file is not None:
            return self.bless_file
        if self.root != Path('/').resolve():
            raise RuntimeError('--bless-file is required with a test --rootfs')
        spec = importlib.util.find_spec('bless')
        if spec is None or not spec.submodule_search_locations:
            raise RuntimeError('Bless is missing; install the bundled wheels first')
        return str(Path(next(iter(spec.submodule_search_locations))) /
                   'backends/bluezdbus/dbus/advertisement.py')

    def preflight(self):
        data = self.payload.read_bytes()
        if len(data) != 220 or digest(data) != SHARE_SHA256:
            raise RuntimeError('Bundled SWT6621S SHARE payload failed SHA256 validation')
        current = self.path(NV_PATH)
        if os.path.lexists(current):
            if digest(current.read_bytes()) not in (ALONE_SHA256, SHARE_SHA256):
                raise RuntimeError('Unrecognized SWT6621S NV; refusing to overwrite a different calibration')
        else:
            known = False
            for name, expected in [('ALONE', ALONE_SHA256), ('SHARE', SHARE_SHA256)]:
                candidate = current.with_name('SWT6621S_NV_SDIO_' + name + '.bin')
                if candidate.is_file() and digest(candidate.read_bytes()) == expected:
                    known = True
            if not known:
                raise RuntimeError('Expected SWT6621S firmware is absent on this board')
        return dict(profile='SHARE/TDD', payload_sha256=SHARE_SHA256)

    def save_state(self, state):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        atomic_write(self.state_path, (json.dumps(state, indent=2) + '\n').encode(), 0o600)

    def load_state(self, targets):
        if not self.state_path.exists():
            return None
        state = json.loads(self.state_path.read_text())
        if state.get('schema') != 1 or set(state.get('entries', {})) != set(targets):
            raise RuntimeError('Unrecognized Bluetooth backup state')
        for key, name in targets.items():
            record = state['entries'][key]
            if record['path'] != name or record['backup'] != 'original-' + key:
                raise RuntimeError('Bluetooth backup paths do not match this environment')
            backup = self.state_dir / record['backup']
            if digest(backup.read_bytes()) != record['sha256']:
                raise RuntimeError('Bluetooth backup checksum failed: ' + key)
        return state

    def apply(self):
        self.preflight()
        targets = dict(nv=NV_PATH, bless=self.library_path())
        current = {key: snapshot(self.path(name)) for key, name in targets.items()}
        if not current['bless']['existed']:
            raise RuntimeError('Bless advertisement.py is absent')
        desired = dict(nv=self.payload.read_bytes(), bless=patched_power(current['bless']['data']))
        previous = self.load_state(targets)
        state = copy.deepcopy(previous)
        if state is None:
            state = dict(schema=1, entries={})
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            for key, name in targets.items():
                original = current[key]
                record = {k: v for k, v in original.items() if k != 'data'}
                record.update(path=name, backup='original-' + key, sha256=digest(original['data']))
                atomic_write(self.state_dir / record['backup'], original['data'], 0o600)
                state['entries'][key] = record
        state.update(installed={key: digest(value) for key, value in desired.items()}, complete=False)
        self.save_state(state)
        changed = []
        try:
            for key, name in targets.items():
                if current[key]['data'] != desired[key] or not current[key]['existed']:
                    original = current[key]
                    atomic_write(self.path(name), desired[key], original.get('mode', 0o644),
                                 original.get('uid'), original.get('gid'))
                    changed.append(key)
            result = self.verify()
            state.update(complete=True, last_operation='apply')
            self.save_state(state)
        except BaseException:
            for key in reversed(changed):
                restore(self.path(targets[key]), current[key])
            if previous is not None:
                self.save_state(previous)
            raise
        result.update(changed=changed, backup_directory=STATE_DIR,
                      reboot_required_for_nv=bool('nv' in changed))
        return result

    def verify(self):
        nv = self.path(NV_PATH).read_bytes()
        library_name = self.library_path()
        library = self.path(library_name).read_bytes()
        if digest(nv) != SHARE_SHA256:
            raise RuntimeError('Active NV file does not match SHARE')
        if patched_power(library) != library:
            raise RuntimeError('Bless default is not +8 dBm')
        return dict(profile='SHARE/TDD', nv_sha256=digest(nv),
                    bless_file=library_name, bless_sha256=digest(library), tx_power_request_dbm=8)

    def rollback(self):
        targets = dict(nv=NV_PATH, bless=self.library_path())
        state = self.load_state(targets)
        if state is None:
            raise RuntimeError('No installer Bluetooth backup exists')
        originals = {}
        for key, name in targets.items():
            original = dict(state['entries'][key])
            original['data'] = (self.state_dir / original['backup']).read_bytes()
            current = snapshot(self.path(name))
            if digest(current['data']) not in (state['installed'][key], original['sha256']):
                raise RuntimeError('File changed outside this installer; not overwriting: ' + name)
            originals[key] = original
        for key, name in targets.items():
            restore(self.path(name), originals[key])
        state.update(complete=True, last_operation='rollback')
        self.save_state(state)
        return dict(restored=list(targets.values()), reboot_required_for_nv=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['preflight', 'apply', 'verify', 'rollback'])
    parser.add_argument('--payload', default=str(Path(__file__).resolve().parent.parent /
                                               'system/firmware/SWT6621S_NV_SDIO_SHARE.bin'))
    parser.add_argument('--rootfs', default='/', help='isolated root filesystem for tests')
    parser.add_argument('--bless-file', help='absolute board path; required for isolated tests')
    args = parser.parse_args()
    if Path(args.rootfs).resolve() == Path('/').resolve():
        if not hasattr(os, 'geteuid') or os.geteuid() != 0:
            parser.error('run as root on the target board')
    setup = Setup(args.payload, args.rootfs, args.bless_file)
    try:
        result = getattr(setup, args.action)()
    except (OSError, ValueError, RuntimeError, SyntaxError) as exc:
        print('Bluetooth configuration failed: ' + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
