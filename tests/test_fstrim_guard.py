"""No test can execute the real discard program."""
import importlib.machinery
import importlib.util
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

def load(path):
    loader=importlib.machinery.SourceFileLoader('guard',str(path))
    spec=importlib.util.spec_from_loader(loader.name,loader)
    obj=importlib.util.module_from_spec(spec)
    loader.exec_module(obj)
    return obj

g=load(Path(__file__).resolve().parents[1]/'assets/drivers/fstrim_guard.py')

class Policy(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name)
        self.live=dict(state='IDLE',pid=os.getpid(),instance='abc',boot_id='b',board={'model':'rv1126b'})
        for name,value in [('BOOT',self.base/'boot'),('SOCKET',str(self.base/'socket')),
                           ('STATE',self.base/'status'),('SYS',self.base/'sys')]:
            p=patch.object(g,name,value);p.start();self.addCleanup(p.stop)
        g.BOOT.write_text('b')
        g.STATE.write_text(json.dumps(self.live))
        mock=patch.object(g.subprocess,'call',return_value=0)
        self.call=mock.start();self.addCleanup(mock.stop)
        ctx=redirect_stderr(io.StringIO());ctx.__enter__();self.addCleanup(ctx.__exit__,None,None,None)
        self.args=['--listed-in','/etc/fstab:/proc/self/mountinfo','--verbose','--quiet-unsupported']

    def test_busy_fail_closed(self):
        for phase in ('ARMING','RECORDING','FLUSHING','INITIALIZING','UNKNOWN',None):
            g.STATE.write_text(json.dumps(dict(self.live,state=phase)))
            self.assertEqual(g.main(self.args),0)
            self.assertEqual(g.main(['/mnt/sdcard']),1)
            self.assertEqual(g.main(['-av']),1)
        self.call.assert_not_called()

    def test_snapshot_or_socket_invalid(self):
        for text in (g.STATE.read_text(),'{','null','{}'):
            g.STATE.write_text(text)
            self.assertTrue(g.check_idle())
        g.STATE.unlink()
        self.assertTrue(g.check_idle())
        self.call.assert_not_called()

    def test_busy_auxiliary(self):
        for obj in (dict(preview_busy=True),dict(adc_baseline={'busy':True})):
            g.STATE.write_text(json.dumps(dict(self.live,**obj)))
            self.assertTrue(g.check_idle())

    def test_live_state(self):
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(g.SOCKET);listener.listen()
            for override,blocked in [({},False),({'state':'ARMING'},True),
                                     ({'state':'RECORDING'},True),({'boot_id':'old'},True),
                                     ({'board':{'model':'h618'}},True),({'instance':'changed'},True),({'pid':1},True)]:
                def reply():
                    conn,_=listener.accept()
                    with conn:
                        assert json.loads(conn.recv(4096))==dict(action='status')
                        conn.sendall(json.dumps(dict(ok=True,status=dict(self.live,**override))).encode()+b'\n')
                t=threading.Thread(target=reply,daemon=True);t.start()
                with patch.object(g.struct,'unpack',return_value=(os.getpid(),0,0)):
                    self.assertEqual(bool(g.check_idle()),blocked)
                t.join(1);self.assertFalse(t.is_alive())

    def test_allowed_devices_only(self):
        base=self.base/'mmcblk2'
        g.SYS.mkdir()
        (base/'device').mkdir(parents=True)
        (base/'device/type').write_text('MMC')
        (base/'removable').write_text('0')
        dev=base/'mmcblk2p1'
        dev.mkdir()
        (dev/'partition').write_text('1')
        number = self.base.stat().st_dev
        (g.SYS/f'{os.major(number)}:{os.minor(number)}').symlink_to(dev)
        with patch.object(g,'INTERNAL',[str(self.base)]),patch.object(g.os.path,'ismount',return_value=True):
            self.assertEqual(g.internal_targets(),[str(self.base)])
            (base/'removable').write_text('1')
            self.assertEqual(g.internal_targets(),[])
            (base/'removable').write_text('0')
            (base/'device/type').write_text('SD')
            self.assertEqual(g.internal_targets(),[])

    def test_exact_service_and_recheck(self):
        with patch.object(g,'internal_targets',return_value=['/','/userdata','/oem']), \
             patch.object(g,'check_idle',side_effect=['','','','recorder=ARMING']):
            self.assertEqual(g.main(self.args),0)
            self.assertEqual([c.args[0][-1] for c in self.call.call_args_list],['/','/userdata'])
        for c in self.call.call_args_list:
            self.assertEqual(c.args[0][1:3],['--verbose','--quiet-unsupported'])

    def test_empty_allowlist(self):
        with patch.object(g,'internal_targets',return_value=[]),patch.object(g,'check_idle',return_value=''):
            self.assertEqual(g.main(self.args),0)
        self.call.assert_not_called()

    def test_idle_manual(self):
        with patch.object(g,'check_idle',return_value=''),patch.object(g,'system_job',return_value=False):
            self.assertEqual(g.main(['--dry-run','/mnt/sdcard']),0)
        self.call.assert_called_once_with([g.REAL,'--dry-run','/mnt/sdcard'])

    def test_changed_service_command(self):
        with patch.object(g,'system_job',return_value=True):
            self.assertEqual(g.main(['--all','--dry-run']),0)
        self.call.assert_not_called()



class InstallPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.inst = load(Path(__file__).resolve().parents[1]/'assets/drivers/install_fstrim_guard.py')
        self.tool, self.real = root/'trim', root/'bin/trim.real'
        self.tool.write_bytes(b'\x7fELFvendor')
        self.tool.chmod(0o755)
        self.owner = ''
        self.active = 'inactive'
        self.events = []

    def call(self,*args):
        if args[0] == 'systemctl':
            return self.active
        if '--listpackage' in args:
            return self.owner
        if '--truename' in args:
            return str(self.real if self.owner else self.tool)
        if '--add' in args:
            self.events.append('register')
            self.owner = 'LOCAL'
        if '--remove' in args:
            self.events.append('unregister')
            self.owner = ''

    def apply(self):
        # Use only the temporary file tree, with simulated root ownership.
        original = Path.stat
        def simulated_stat(path, **kwargs):
            st = list(original(path, **kwargs))
            st[4] = 0
            return os.stat_result(st)
        with patch.object(Path, 'stat', simulated_stat):
            self.inst.install(self.tool, self.real, self.call)

    def test_install_and_update(self):
        self.apply()
        self.apply()
        self.assertEqual(self.events, ['register'])
        self.assertEqual(self.tool.read_bytes(),self.inst.WRAPPER.read_bytes())
        self.assertEqual(self.real.read_bytes(),b'\x7fELFvendor')

    def test_unrelated_diversion_and_active_service(self):
        self.owner = 'other'
        with self.assertRaises(RuntimeError):
            self.apply()
        self.owner = ''
        self.active = 'active'
        with self.assertRaises(RuntimeError):
            self.apply()
        self.assertFalse(self.real.exists())
        self.assertEqual(self.tool.read_bytes(),b'\x7fELFvendor')

    def test_failed_activation_rolls_back(self):
        with patch.object(self.inst.os,'replace',side_effect=OSError('test')):
            with self.assertRaises(OSError):
                self.apply()
        self.assertEqual(self.events,['register','unregister'])
        self.assertFalse(self.real.exists())
        self.assertEqual(self.tool.read_bytes(),b'\x7fELFvendor')
