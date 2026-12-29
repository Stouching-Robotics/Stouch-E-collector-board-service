"""Offline network defaults for a K2B collector rootfs. Only edit a build copy."""
import os
from pathlib import Path
import re
import subprocess

PROFILE = 'k2b-client-v1'
WANTS = '/etc/systemd/system/multi-user.target.wants'
UNUSED = ('hostapd', 'dnsmasq')


def inspect(root, command):
    result = subprocess.run(['debugfs', '-R', command, str(root)],
                            text=True, check=True, capture_output=True,
                            env={**os.environ, 'LC_ALL': 'C'})
    errors = [line for line in result.stderr.splitlines() if not line.startswith('debugfs ')]
    if errors:
        raise ValueError(f'{command} failed: {errors}')
    return result.stdout


def listing(root, directory):
    return {line.split('/')[5] for line in inspect(root, 'ls -p ' + directory).splitlines()
            if line.startswith('/') and len(line.split('/')) >= 7} - {'.', '..'}


def link(root, name, expected):
    if f'Fast link dest: "{expected}"' not in inspect(root, 'stat ' + name):
        raise ValueError(f'Unexpected network startup link: {name}')


def startup_changes(root):
    """Match systemctl disable, including Ubuntu's SysV compatibility links."""
    enabled = listing(root, WANTS)
    if not {'NetworkManager.service', 'systemd-resolved.service'} <= enabled:
        raise ValueError('Expected NetworkManager and systemd-resolved in the collector image')
    changes = []
    rc = {f'/etc/rc{level}.d': listing(root, f'/etc/rc{level}.d') for level in range(2, 6)}
    for service in UNUSED:
        unit = service + '.service'
        if unit in enabled:
            link(root, f'{WANTS}/{unit}', '/lib/systemd/system/' + unit)
            changes.append(f'rm {WANTS}/{unit}')
        for directory, entries in rc.items():
            for name in sorted(entries):
                if not re.fullmatch(r'S\d\d' + service, name):
                    continue
                target = '../init.d/' + service
                link(root, directory + '/' + name, target)
                stop = 'K' + name[1:]
                if stop in entries:
                    link(root, directory + '/' + stop, target)
                else:
                    changes.append(f'symlink {directory}/{stop} {target}')
                changes.append(f'rm {directory}/{name}')
    return changes


def configure_client(root):
    root = Path(root)
    if not root.is_file() or root.is_symlink():
        raise ValueError('Expected a regular ext4 staging file')
    changes = startup_changes(root)
    if not changes:
        return
    # A custom access point or DHCP configuration requires an explicit decision.
    if ('hostapd.conf' in listing(root, '/etc/hostapd')
            or listing(root, '/etc/dnsmasq.d') - {'README'}
            or any(line.partition('#')[0].strip() for path in ('/etc/dnsmasq.conf', '/etc/default/hostapd')
                   for line in inspect(root, 'cat ' + path).splitlines())):
        raise ValueError('Custom hotspot or DHCP configuration detected, refusing to disable it')
    subprocess.run(['debugfs', '-w', '-f', '-', str(root)], check=True,
                   text=True, input='\n'.join(changes) + '\n')
    if startup_changes(root):
        raise ValueError('Unexpected hotspot service autostart after applying client defaults')
    for command in changes:
        if command.startswith('symlink '):
            _, name, target = command.split()
            link(root, name, target)
