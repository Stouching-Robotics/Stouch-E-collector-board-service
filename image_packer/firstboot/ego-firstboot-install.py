#!/usr/bin/python3
"""Install the embedded, hash-pinned Collector SDK offline bundle once on first boot."""
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time
from ego_install_led import InstallationLed

DATA = Path('/userdata/ego-autoinstall')
PAYLOAD_SHA256 = '@PAYLOAD_SHA256@'
RELEASE = '@RELEASE@'


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def wait_for_vendor_setup(timeout=300):
    # Wait for stock rockchip.service to finish (even if its setcap step fails)
    # so we never race first-boot initialization or hang forever waiting for a flag.
    deadline = time.monotonic() + timeout
    while True:
        result = subprocess.run(
            [
                'systemctl', 'show', 'rockchip.service',
                '--property=LoadState', '--property=ActiveState', '--property=SubState',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        state = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        if (
            state.get('LoadState') == 'not-found'
            or state.get('ActiveState') in ('inactive', 'failed')
            or state.get('SubState') == 'exited'
        ):
            print('ego installer: vendor startup ended: ' + str(state), flush=True)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('vendor startup is still running; refusing to overlap installation')
        time.sleep(2)


def ensure_root_space(path=Path('/usr/local/lib'), minimum=1024**3):
    """Grow mounted rootfs if the stock first-boot helper skipped resizing."""
    if shutil.disk_usage(path).free >= minimum:
        return
    root = Path('/dev/block/by-name/rootfs')
    device = root.stat()
    if not stat.S_ISBLK(device.st_mode) or device.st_rdev != Path('/').stat().st_dev:
        raise RuntimeError('low disk space and rootfs device does not match mounted /')
    print('ego installer: growing mounted rootfs before installing dependencies', flush=True)
    subprocess.run(['resize2fs', str(root)], check=True)
    if shutil.disk_usage(path).free < minimum:
        raise RuntimeError('rootfs has less than 1 GiB free after resize; refusing partial installation')


def storage_snapshot(data):
    snapshot = {}
    for path in (Path('/usr/local/lib'), data, Path('/tmp')):
        try:
            usage = shutil.disk_usage(path)
            item = dict(total_bytes=usage.total, used_bytes=usage.used, free_bytes=usage.free)
            if hasattr(os, 'statvfs'):
                vfs = os.statvfs(path)
                item.update(inodes=vfs.f_files, free_inodes=vfs.f_favail)
            try:
                mount = subprocess.run(
                    ['findmnt', '-n', '-o', 'SOURCE,TARGET,FSTYPE,OPTIONS', '-T', str(path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=5,
                )
                item['mount'] = mount.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
            snapshot[str(path)] = item
        except OSError as exc:
            snapshot[str(path)] = {'error': str(exc)}
    return snapshot


def atomic_json(path, data):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8') as f:
        os.chmod(temporary, 0o600)
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def invoke(argv, cwd, env, log):
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as child:
        for line in iter(child.stdout.readline, b''):
            log.write(line)
            log.flush()
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        result = child.wait()
    if result:
        raise RuntimeError('installer exited with status ' + str(result))


def install(data, expected, reboot, require_mount=True):
    if require_mount and not os.path.ismount(data.parent):
        raise RuntimeError('/userdata is not mounted')
    data.mkdir(mode=0o700, exist_ok=True)
    os.chmod(data, 0o700)
    with (data / 'install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        complete = data / 'completed.json'
        try:
            previous = json.loads(complete.read_text(encoding='utf-8'))
            if previous.get('payload_sha256') == expected and previous.get('complete') is True:
                print('ego installer: already completed; skipping', flush=True)
                return False
        except (OSError, ValueError):
            pass
        log_path = data / 'install.log'
        with log_path.open('ab', buffering=0) as log:
            os.chmod(log_path, 0o600)
            log.write(('\nSTART ' + RELEASE + ' ' + time.strftime('%Y-%m-%d %H:%M:%S') + '\n').encode())
            log.write(('SPACE before ' + json.dumps(storage_snapshot(data)) + '\n').encode())
            try:
                with InstallationLed(log=lambda message: log.write((message + '\n').encode())):
                    if require_mount:
                        ensure_root_space()
                    log.write(('SPACE prepared ' + json.dumps(storage_snapshot(data)) + '\n').encode())
                    payload = data / 'installer.tar.gz'
                    if digest(payload) != expected:
                        raise RuntimeError('embedded installer SHA256 mismatch')
                    pending = data / 'unpacked.tmp'
                    current = data / 'package'
                    if pending.exists():
                        shutil.rmtree(pending)
                    pending.mkdir(mode=0o700)
                    with tarfile.open(payload, 'r:gz') as tar:
                        for member in tar.getmembers():
                            p = PurePosixPath(member.name)
                            if p.is_absolute() or '..' in p.parts or not p.parts:
                                raise RuntimeError('unexpected archive member: ' + member.name)
                            if not (member.isfile() or member.isdir()):
                                raise RuntimeError('unexpected archive member type: ' + member.name)
                        tar.extractall(pending, filter='data')
                    invoke(['sha256sum', '-c', 'MANIFEST.sha256'], pending, None, log)
                    if current.exists():
                        shutil.rmtree(current)
                    pending.rename(current)
                    env = os.environ.copy()
                    env['EGO_INSTALL_DEFER_REBOOT'] = '1'
                    invoke(['/usr/bin/python3', str(current / 'install.py')], current, env, log)
                    atomic_json(
                        complete,
                        dict(
                            complete=True,
                            release=RELEASE,
                            payload_sha256=expected,
                            finished_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                        ),
                    )
                    (data / 'failed.json').unlink(missing_ok=True)
                    os.sync()
                print('ego installer: completion saved; rebooting', flush=True)
                reboot()
                return True
            except Exception as exc:
                atomic_json(
                    data / 'failed.json',
                    dict(
                        complete=False,
                        error=str(exc),
                        release=RELEASE,
                        payload_sha256=expected,
                        failed_at=time.strftime('%Y-%m-%d %H:%M:%S'),
                        storage=storage_snapshot(data),
                    ),
                )
                log.write(('FAILED ' + str(exc) + '\n').encode())
                raise


def main():
    if os.geteuid() != 0:
        raise RuntimeError('root is required')

    def interrupted(signum, frame):
        raise InterruptedError('installation interrupted by signal ' + str(signum))

    signal.signal(signal.SIGTERM, interrupted)
    wait_for_vendor_setup()
    install(DATA, PAYLOAD_SHA256, lambda: subprocess.run(['/sbin/reboot'], check=True))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ego installer failed: ' + str(exc), file=sys.stderr, flush=True)
        sys.exit(1)
