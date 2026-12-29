#!/usr/bin/env python3
"""Build the KickPi single-root Ubuntu image and its RAM-rescue update bundle."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import zlib

from k2b_network import PROFILE, configure_client

SOURCE_DIR=Path(__file__).resolve().parent
SECTOR=512
MIB=1024*1024
ROOT_SIZE=3*1024*MIB
CHUNK=2*MIB
UIMAGE=struct.Struct('>7I4B32s')
PREFIX=20*MIB

def call(*args):
    return subprocess.check_output(args,text=True)

def debugfs(image,command):
    return call('debugfs','-R',command,str(image))

def get(image,path):
    text=debugfs(image,'cat '+path)
    if not text:
        raise ValueError(f'Expected {path} in {image}')
    return text

def sha256(path):
    digest=hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(CHUNK),b''):
            digest.update(block)
    return digest.hexdigest()

def pour(source,target,length):
    while length:
        block=source.read(min(CHUNK,length))
        if not block:
            raise ValueError('Source image is truncated')
        if block.count(0)==len(block):
            target.seek(len(block),1)
        else:
            target.write(block)
        length-=len(block)

def read_uimage(path):
    data=path.read_bytes()
    header=list(UIMAGE.unpack_from(data))
    payload=data[UIMAGE.size:]
    original=header[1]
    header[1]=0
    if (header[0]!=0x27051956 or header[3]!=len(payload)
            or header[6]!=zlib.crc32(payload) or original!=zlib.crc32(UIMAGE.pack(*header))):
        raise ValueError(f'Invalid U-Boot legacy image: {path}')
    return header,payload

def write_uimage(path,header,data,name=None):
    fields=header.copy()
    fields[1]=0
    fields[3]=len(data)
    fields[6]=zlib.crc32(data)
    if name is not None:
        fields[-1]=name
    fields[1]=zlib.crc32(UIMAGE.pack(*fields))
    path.write_bytes(UIMAGE.pack(*fields)+data)

def stock_partition(image):
    tab=json.loads(call('sfdisk','--json',str(image)))['partitiontable']
    if tab['label']!='dos' or tab['sectorsize']!=SECTOR or len(tab['partitions'])!=1:
        raise ValueError('Expected the stock single-partition KickPi Raw image')
    part=tab['partitions'][0]
    if part['start']*SECTOR!=PREFIX or PREFIX+part['size']*SECTOR!=image.stat().st_size:
        raise ValueError('Unsupported stock KickPi partition geometry')
    return part['size']*SECTOR

def patch_boot(text):
    anchor='setenv bootargs "root=${rootdev}'
    if text.count(anchor)!=1:
        raise ValueError('Unsupported stock boot.cmd')
    text=text.replace('rootwait rootfstype=${rootfstype}',
                      'rootwait rootfstype=${rootfstype} fsck.repair=yes',1)
    standard='load ${devtype} ${devnum} ${ramdisk_addr_r} ${prefix}uInitrd'
    old='\n'+standard+'\n'
    if text.count(old)!=1:
        raise ValueError('Stock ramdisk command not found')
    arm_script='''if test -e ${devtype} ${devnum} ${prefix}h618-usb-flash.request && load ${devtype} ${devnum} ${ramdisk_addr_r} ${prefix}h618-usb-flash.uInitrd; then
    setenv bootargs "${bootargs} rdinit=/h618-ram-rescue-init h618.flash=1"
    echo "H618 USB RAM rescue"
else
    if '''+standard+'''; then true; else exit 1; fi
fi'''
    return text.replace(old,'\n'+arm_script+'\n')

def make_rescue(stock_ramdisk,runtime,work):
    tree=work/'rescue'
    tree.mkdir()
    # This tar contains only the /usr ARM binaries and libraries collected from
    # the matching Ubuntu 22.04 H618 build environment.
    subprocess.run(['tar','-xzf',str(runtime),'--no-same-owner','-C',str(tree)],check=True)
    if not all((tree/'usr/bin'/name).is_file() for name in ('adbd','bash','python3.10')):
        raise ValueError('Missing rescue ARM64 runtime')
    init=tree/'h618-ram-rescue-init'
    shutil.copy2(SOURCE_DIR/init.name,init)
    init.chmod(0o755)
    helper=tree/'usr/local/sbin/h618-usb-flash'
    helper.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(SOURCE_DIR/'h618-usb-flash.py',helper)
    helper.chmod(0o755)
    paths=sorted(p.relative_to(tree).as_posix() for p in tree.rglob('*'))
    entries=''.join(path+'\0' for path in paths).encode()
    overlay=subprocess.check_output(['cpio','--null','--quiet','-o','-H','newc','--owner=0:0'],
                                    input=entries,cwd=tree)
    fields,base=read_uimage(stock_ramdisk)
    if base[:2]!=b'\x1f\x8b':
        raise ValueError('Expected a gzip-compressed vendor initramfs')
    # The kernel's initramfs loader accepts concatenated gzip/newc archives.
    rescue=work/'h618-usb-flash.uInitrd'
    write_uimage(rescue,fields,base+gzip.compress(overlay,compresslevel=5,mtime=0),b'H618 USB RAM Rescue')
    return rescue

def e2fsck(path,fix):
    result=subprocess.run(['e2fsck','-f','-p' if fix else '-n',str(path)])
    if result.returncode not in ((0,1) if fix else (0,)):
        raise ValueError(f'Filesystem check failed: {path}')

def compose(stock,prepared,runtime,output):
    if any((output/n).exists() for n in ('H618-KickPi-Ubuntu22.04-Single.img',
                                         'H618-KickPi-Ubuntu22.04-Single.img.zst','h618-single-flash.json')):
        raise ValueError('Output already exists in this release directory')
    length=stock_partition(stock)
    with tempfile.TemporaryDirectory(prefix='.h618-single-',dir=output) as temp:
        work=Path(temp)
        original=work/'stock.ext4'
        with stock.open('rb') as source,original.open('wb') as dest:
            source.seek(PREFIX)
            pour(source,dest,length)
            dest.truncate(length)
        root=work/'root.ext4'
        subprocess.run(['cp','--reflink=auto','--sparse=always',str(prepared),str(root)],check=True)
        for path,name in (('/boot/uInitrd-modules','vendor.uInitrd'),('/boot/boot.scr','vendor.boot.scr')):
            debugfs(original,f'dump {path} "{work/name}"')
        rescue=make_rescue(work/'vendor.uInitrd',runtime,work)
        boot_cmd=work/'boot.cmd'
        boot_cmd.write_text(patch_boot(get(original,'/boot/boot.cmd')))
        stock_header,stock_script=read_uimage(work/'vendor.boot.scr')
        script=boot_cmd.read_bytes()
        if struct.unpack_from('>II',stock_script)!=(len(stock_script)-8,0):
            raise ValueError('Unsupported legacy boot script format')
        compiled=work/'boot.scr'
        write_uimage(compiled,stock_header,struct.pack('>II',len(script),0)+script)
        fstab=work/'fstab'
        text=get(original,'/etc/fstab')
        text=text.replace('commit=600','commit=5')
        fstab.write_text(text)
        dst={
            '/boot/boot.cmd':boot_cmd,'/boot/boot.scr':compiled,'/etc/fstab':fstab,
            '/boot/h618-usb-flash.uInitrd':rescue,'/usr/local/sbin/h618-usb-flash':SOURCE_DIR/'h618-usb-flash.py',
        }
        commands=['rm /usr/local/sbin/h618-ab','rm /etc/h618-ab-layout','rmdir /h618-ab']
        for target,source in dst.items():
            if target in ('/boot/boot.cmd','/boot/boot.scr','/etc/fstab'):
                commands.append(f'rm {target}')
            commands.append(f'write "{source}" {target}')
            mode='0100755' if target=='/usr/local/sbin/h618-usb-flash' else '0100644'
            commands.append(f'sif {target} mode {mode}')
        batch=work/'changes.debugfs'
        batch.write_text('\n'.join(commands)+'\n')
        subprocess.run(['debugfs','-w','-f',str(batch),str(root)],check=True)
        assert get(root,'/boot/boot.cmd')==boot_cmd.read_text()
        assert get(root,'/etc/fstab')==fstab.read_text()
        assert get(root,'/usr/local/sbin/h618-usb-flash')==(SOURCE_DIR/'h618-usb-flash.py').read_text()
        assert 'h618-usb-adb.service' in debugfs(root,'stat /etc/systemd/system/multi-user.target.wants/h618-usb-adb.service')
        configure_client(root)
        e2fsck(root,True)
        subprocess.run(['resize2fs',str(root),'3G'],check=True)
        with root.open('r+b') as f:
            f.truncate(ROOT_SIZE)
        e2fsck(root,False)
        image=output/'H618-KickPi-Ubuntu22.04-Single.img'
        with stock.open('rb') as source,image.open('xb') as dest:
            mbr=bytearray(source.read(SECTOR))
            if mbr[510:]!=b'\x55\xaa' or struct.unpack_from('<I',mbr,454)[0]!=PREFIX//SECTOR:
                raise ValueError('Unexpected stock MBR')
            struct.pack_into('<I',mbr,458,ROOT_SIZE//SECTOR)
            dest.write(mbr)
            pour(source,dest,PREFIX-SECTOR)
            with root.open('rb') as filesystem:
                pour(filesystem,dest,ROOT_SIZE)
            dest.truncate(PREFIX+ROOT_SIZE)
        raw_hash=sha256(image)
        (output/(image.name+'.sha256')).write_text(f'{raw_hash}  {image.name}\n')
        compressed=output/(image.name+'.zst')
        subprocess.run(['zstd','-q','-T2','-3','-o',str(compressed),str(image)],check=True)
        manifest={
            'network_profile':PROFILE,
            'format':'h618-single-raw/1','raw_image':image.name,'bytes':image.stat().st_size,
            'sha256':raw_hash,'compressed_image':compressed.name,'compressed_bytes':compressed.stat().st_size,
            'compressed_sha256':sha256(compressed),
        }
        (output/'h618-single-flash.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print(image)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('stock','prepared_root','arm_runtime','output'):
        parser.add_argument(name,type=lambda s:Path(s).resolve())
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    compose(args.stock,args.prepared_root,args.arm_runtime,args.output)

if __name__=='__main__':
    main()
