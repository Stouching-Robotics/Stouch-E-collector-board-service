"""Install the capture interlock on Debian-family boards using dpkg-divert."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

TOOL = Path('/usr/sbin/fstrim')
REAL = Path('/usr/lib/rv1126-fstrim/fstrim.real')
WRAPPER = Path(__file__).with_name('fstrim_guard.py')
LEGACY = '4ae6c8e47f6d7648bb3fef76c2b4d06b3540676ce51d8c8591274592febb55ed'


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def require_regular(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022:
        raise RuntimeError(f'Unexpected owner, type or permissions for {path}')


def install(tool=TOOL, real=REAL, call=command):
    require_regular(tool)
    data = WRAPPER.read_bytes()
    compile(data, str(tool), 'exec')
    diverted = call('dpkg-divert', '--listpackage', str(tool))
    name = call('dpkg-divert', '--truename', str(tool))
    if diverted:
        if diverted != 'LOCAL' or name != str(real):
            raise RuntimeError(f'Unrelated diversion already exists for {tool}')
        require_regular(real)
        previous = tool.read_bytes()
        if previous == data:
            return
        if not (tool.samefile(real) or hashlib.sha256(previous).hexdigest() == LEGACY or
                previous.startswith(b'#!/usr/bin/python3 -ISB\n# Collector fstrim guard ')):
            raise RuntimeError('Existing fstrim wrapper is not managed by Collector')
    elif name != str(tool) or not tool.read_bytes().startswith(b'\x7fELF'):
        raise RuntimeError('Expected the original system fstrim program')
    if call('systemctl', 'show', '-p', 'ActiveState', '--value', 'fstrim.service') not in ('inactive','failed'):
        raise RuntimeError('Refusing to modify an active fstrim service')
    real.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if not stat.S_ISDIR(real.parent.lstat().st_mode) or real.parent.stat().st_uid or real.parent.stat().st_mode & 0o022:
        raise RuntimeError('Unsafe fstrim diversion directory')
    # Keep the original entry usable until the verified wrapper can be renamed.
    divert = ['dpkg-divert', '--local', '--no-rename', '--divert', str(real)]
    linked = registered = False
    with tempfile.NamedTemporaryFile(dir=tool.parent, delete=False) as out:
        candidate = Path(out.name)
    try:
        with candidate.open('wb') as out:
            out.write(data)
            os.fchmod(out.fileno(), 0o755)
            out.flush()
            os.fsync(out.fileno())
        if not diverted:
            if real.exists() and not real.is_symlink() and real.samefile(tool):
                pass  # power loss just after creating the hard link
            else:
                os.link(tool, real)
                linked = True
            call(*divert, '--add', str(tool))
            registered = True
            if call('dpkg-divert', '--truename', str(tool)) != str(real):
                raise RuntimeError('Failed to verify fstrim diversion')
        os.replace(candidate, tool)
    except BaseException:
        if registered and real.samefile(tool):
            call(*divert, '--remove', str(tool))
        if linked and real.samefile(tool):
            real.unlink()
        raise
    finally:
        candidate.unlink(missing_ok=True)


if __name__ == '__main__':
    if not Path('/sbin/fstrim').samefile(TOOL):
        raise RuntimeError('Expected a unified /sbin and /usr/sbin')
    # Ubuntu 22.04 registers /sbin/fstrim even when /sbin links to /usr/sbin.
    # Use the package-owned pathname so future util-linux upgrades honor the diversion.
    legacy_path = Path('/sbin/fstrim')
    owner = subprocess.run(['dpkg-query', '-S', str(legacy_path)], capture_output=True, text=True)
    path = legacy_path if owner.returncode == 0 else TOOL
    for candidate in (TOOL, legacy_path):
        if command('dpkg-divert', '--listpackage', str(candidate)):
            path = candidate
            break
    install(tool=path)
