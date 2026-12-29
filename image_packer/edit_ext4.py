"""Linux helper: edit a regular ext4 image file, without mounting or flashing it."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys

def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(4*1024*1024),b''):h.update(block)
    return h.hexdigest()

def edit(spec):
    image=Path(spec['image'])
    if not image.is_file() or image.suffix!='.img':raise ValueError('a regular scratch .img file is required')
    logs=[]
    def run(argv, allowed=(0,)):
        result=subprocess.run(argv,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        output=result.stdout.decode(errors='replace');logs.append(output)
        if result.returncode not in allowed:raise RuntimeError(output)
        return output
    def debug(request, write=False):
        return run(['debugfs',*(['-w'] if write else []),'-R',request,str(image)])
    def exists(path):
        return 'Inode:' in debug('stat '+path)
    def safe(path):
        p=PurePosixPath(path)
        if not p.is_absolute() or '..' in p.parts or any(c.isspace() for c in path):
            raise ValueError('unsafe ext4 destination')
        return p
    def ensure_dir(path):
        p=safe(path)
        if path=='/' or exists(path):return
        ensure_dir(str(p.parent))
        output=debug('mkdir '+path,True)
        if not exists(path):raise RuntimeError(output)
    def quote(value):return '"'+str(value).replace('\\','\\\\').replace('"','\\"')+'"'
    run(['e2fsck','-fy',str(image)],(0,1))
    if spec['kind']=='userdata':
        run(['resize2fs',str(image),'256M'])
        ensure_dir('/ego-autoinstall')
        debug('set_inode_field /ego-autoinstall mode 040700',True)
        debug('set_inode_field /ego-autoinstall uid 0',True)
        debug('set_inode_field /ego-autoinstall gid 0',True)
    commands=[]
    for item in spec['files']:
        destination=safe(item['destination']); ensure_dir(str(destination.parent))
        if exists(str(destination)):commands.append('rm '+str(destination))
        commands += ['cd '+str(destination.parent),
                     'write '+quote(item['source'])+' '+destination.name,
                     'set_inode_field '+destination.name+' mode '+item['mode'],
                     'set_inode_field '+destination.name+' uid 0',
                     'set_inode_field '+destination.name+' gid 0','cd /']
    for link,target in spec.get('symlinks',[]):
        p=safe(link);ensure_dir(str(p.parent))
        if exists(link):commands.append('rm '+link)
        commands += ['cd '+str(p.parent),'symlink '+p.name+' '+target,'cd /']
    command_file=image.parent/'debugfs-commands.txt'
    command_file.write_text('\n'.join(commands)+'\n')
    output=run(['debugfs','-w','-f',str(command_file),str(image)])
    for bad in ('File not found','File exists','Permission denied','Filesystem not open','Could not allocate','No free space','Usage:','Invalid argument'):
        if bad in output:raise RuntimeError(output)
    checks={}
    for i,item in enumerate(spec['files']):
        dumped=image.parent/('readback-'+str(i))
        dumped.unlink(missing_ok=True)
        debug('dump '+item['destination']+' '+quote(dumped))
        actual=sha(dumped);dumped.unlink()
        if actual!=sha(item['source']):raise ValueError('ext4 readback mismatch')
        checks[item['destination']]=actual
    for link,target in spec.get('symlinks',[]):
        info=debug('stat '+link)
        if 'Type: symlink' not in info or '"'+target+'"' not in info:raise ValueError('timer symlink mismatch')
    final=run(['e2fsck','-fn',str(image)])
    result=dict(image_sha256=sha(image),files=checks,filesystem_check_passed=True,fsck=final)
    Path(spec['result']).write_text(json.dumps(result,indent=2)+'\n')
    Path(spec['result']).with_suffix('.log').write_text('\n'.join(logs))
    print(json.dumps(result,indent=2))

if __name__=='__main__':edit(json.loads(Path(sys.argv[1]).read_text()))
