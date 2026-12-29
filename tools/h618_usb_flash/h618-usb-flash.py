#!/usr/bin/python3.10
"""Arm the next RAM-rescue boot and receive a whole-disk USB update there."""
import argparse
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import tempfile
import threading

REQUEST = Path('/boot/h618-usb-flash.request')
ARMED = Path('/run/h618-usb-flash.json')
LOCK = Path('/run/h618-usb-flash.lock')
CHUNK = 1024 * 1024
HELPER = '/usr/local/sbin/h618-usb-flash'

def rescue_mode():
    return 'h618.flash=1' in Path('/proc/cmdline').read_text().split()

def emmc():
    choices = []
    for p in Path('/sys/block').glob('mmcblk*'):
        kind = p/'device/type'
        if kind.is_file() and kind.read_text().strip() == 'MMC' and re.fullmatch(r'mmcblk\d+',p.name):
            choices.append(Path('/dev')/p.name)
    if len(choices) != 1:
        raise ValueError('Expected exactly one onboard eMMC')
    disk=choices[0]
    if not stat.S_ISBLK(disk.stat().st_mode):
        raise ValueError('Target eMMC is not a block device')
    return disk

def validate(meta):
    if meta.get('format') != 'h618-single-raw/1':
        raise ValueError('Unsupported H618 image format')
    for name in ('bytes','compressed_bytes'):
        if type(meta.get(name)) is not int or meta[name] <= 0:
            raise ValueError(f'Invalid {name}')
    for name in ('sha256','token'):
        if not re.fullmatch('[0-9a-f]{64}',str(meta.get(name,''))):
            raise ValueError(f'Invalid {name}')
    return meta

def capacity(disk):
    return int((Path('/sys/block')/disk.name/'size').read_text()) * 512

def armed_spec():
    return validate(json.loads(ARMED.read_text()))

def normal_root():
    path=subprocess.check_output(['findmnt','-nro','SOURCE','--mountpoint','/'],text=True).strip()
    return Path(path).resolve()

def check_idle():
    control=Path('/run/rv_capture_hub/control.sock')
    if not control.exists():
        return
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(control))
        sock.sendall(b'{"action":"status"}\n')
        state=json.loads(sock.makefile('rb').readline()).get('status',{}).get('state')
    if state!='IDLE':
        raise ValueError(f'Collector is {state}; stop recording before arming an update')

def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def store_request(path,meta):
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as file:
        name=Path(file.name)
        try:
            json.dump(meta,file)
            file.write('\n')
            file.flush()
            os.fsync(file.fileno())
            os.replace(name,path)
            sync_dir(path.parent)
        finally:
            name.unlink(missing_ok=True)

def arm(meta):
    disk=emmc()
    if meta['bytes'] > capacity(disk):
        raise ValueError('Image is larger than eMMC')
    if rescue_mode():
        spec=armed_spec()
        for key in ('format','bytes','compressed_bytes','sha256'):
            if spec[key] != meta[key]:
                raise ValueError('The rescue session was armed for a different image')
        store_request(ARMED,meta)
        return {'armed':True,'disk':str(disk),'mode':'rescue'}
    if normal_root()!=Path(str(disk)+'p1'):
        raise ValueError('Expected single-partition Ubuntu running from eMMC')
    if not Path('/boot/h618-usb-flash.uInitrd').is_file():
        raise ValueError('The installed Ubuntu image lacks USB RAM rescue')
    check_idle()
    store_request(REQUEST,meta)
    return {'armed':True,'disk':str(disk),'mode':'ubuntu'}

def check_unmounted(disk):
    numbers=set()
    device=Path('/sys/class/block')/disk.name
    for member in (device,*device.glob(disk.name+'p*')):
        number=member/'dev'
        if number.is_file():
            numbers.add(number.read_text().strip())
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        if line.split()[2] in numbers:
            raise ValueError('eMMC is still mounted in rescue')
    swaps=Path('/proc/swaps')
    if swaps.is_file():
        for line in swaps.read_text().splitlines()[1:]:
            path=Path(line.split()[0]).resolve()
            try:
                st=path.stat()
            except FileNotFoundError:
                continue
            if f'{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}' in numbers:
                raise ValueError('A partition on eMMC is used as swap')

def write_image(wire,disk,wire_length,length,expected):
    decoder=subprocess.Popen(['/usr/bin/zstd','-qdc'],stdin=subprocess.PIPE,stdout=subprocess.PIPE)
    feed_errors=[]
    def feed():
        try:
            with decoder.stdin:
                remaining=wire_length
                while remaining:
                    block=wire.recv(min(CHUNK,remaining))
                    if not block:
                        raise ValueError('USB transfer ended before declared byte count')
                    decoder.stdin.write(block)
                    remaining-=len(block)
        except (OSError,ValueError) as exc:
            feed_errors.append(exc)
    feeder=threading.Thread(target=feed,daemon=True)
    feeder.start()
    digest=hashlib.sha256()
    try:
        with disk.open('r+b') as target:
            remaining=length
            while remaining:
                block=decoder.stdout.read(min(CHUNK,remaining))
                if not block:
                    raise ValueError('Incomplete raw image')
                target.write(block)
                digest.update(block)
                remaining-=len(block)
            if decoder.stdout.read(1) or decoder.wait():
                raise ValueError('Raw image size mismatch or invalid Zstandard stream')
            feeder.join()
            if feed_errors:
                raise feed_errors[0]
            if digest.hexdigest()!=expected:
                raise ValueError('Stream SHA-256 mismatch')
            target.flush()
            os.fsync(target.fileno())
            os.posix_fadvise(target.fileno(),0,length,os.POSIX_FADV_DONTNEED)
            target.seek(0)
            readback=hashlib.sha256()
            remaining=length
            while remaining:
                block=target.read(min(CHUNK,remaining))
                if not block:
                    raise ValueError('Incomplete eMMC read-back')
                readback.update(block)
                remaining-=len(block)
            if readback.hexdigest()!=expected:
                raise ValueError('eMMC read-back SHA-256 mismatch')
    finally:
        if decoder.poll() is None:
            decoder.kill()
            decoder.wait()
        decoder.stdout.close()
        feeder.join()

def receive():
    if not rescue_mode():
        raise ValueError('Whole-disk write is only enabled in RAM rescue')
    spec=armed_spec()
    disk=emmc()
    if spec['bytes']>capacity(disk):
        raise ValueError('Image is larger than eMMC')
    check_unmounted(disk)
    with socket.socket() as server:
        server.bind(('127.0.0.1',0))
        server.settimeout(30)
        server.listen(1)
        print(json.dumps({'port':server.getsockname()[1],'disk':str(disk)}),flush=True)
        connected,_=server.accept()
        with connected:
            connected.settimeout(30)
            token=spec['token'].encode()
            received_token=bytearray()
            while len(received_token)<len(token):
                block=connected.recv(len(token)-len(received_token))
                if not block:
                    break
                received_token.extend(block)
            if not hmac.compare_digest(received_token,token):
                raise ValueError('USB transfer token mismatch')
            write_image(connected,disk,spec['compressed_bytes'],spec['bytes'],spec['sha256'])
    return {'verified':True,'sha256':spec['sha256']}

def status():
    result={'mode':'rescue' if rescue_mode() else 'ubuntu',
            'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip()}
    file=ARMED if rescue_mode() else REQUEST
    if file.is_file():
        meta=json.loads(file.read_text())
        result.update({'armed':True,'sha256':meta.get('sha256')})
    if not rescue_mode():
        result['root']=str(normal_root())
    return result

def main():
    parser=argparse.ArgumentParser()
    actions=parser.add_subparsers(dest='action',required=True)
    actions.add_parser('status')
    actions.add_parser('receive')
    actions.add_parser('cancel')
    setup=actions.add_parser('arm')
    setup.add_argument('metadata')
    args=parser.parse_args()
    try:
        if args.action=='status':
            result=status()
        else:
            with LOCK.open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                if args.action=='arm':
                    result=arm(validate(json.loads(args.metadata)))
                elif args.action=='receive':
                    result=receive()
                else:
                    if rescue_mode():
                        raise ValueError('Resume the pending write or reboot RAM rescue')
                    REQUEST.unlink(missing_ok=True)
                    sync_dir(REQUEST.parent)
                    result={'armed':False}
        print(json.dumps(result),flush=True)
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
        parser.exit(1,f'H618 USB flash: {exc}\n')

if __name__=='__main__':
    main()
