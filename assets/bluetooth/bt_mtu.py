"""Bearer-scoped BlueZ AcquireNotify adapter for Bless0.3/BlueZ5.82.

BlueZ calls server AcquireNotify on normal phone CCCD subscription. Each
SOCK_SEQPACKET endpoint belongs to that ATT session; MTU cannot survive HUP.
Do not cache Device1.Connected (it aggregates BR/EDR and LE connections).
"""
import asyncio
import json
import socket
from dataclasses import dataclass

MIN_MTU=23
MAX_MTU=517
MAX_VALUE=512


# With the default 20 ms frame gap the sender may also wait one full
# second after an overrun. Leave margin below the phone's 3 s deadline.
CAPTURE_FRAMES = 64
CAPTURE_BYTES = CAPTURE_FRAMES * (MIN_MTU - 3 - 4)


def capture_summary(record):
    """Small-MTU update for an active take. Keep command IDs, timing and STOP."""
    control = record.get('control')
    if record.get('state') not in ('ARMING', 'RECORDING', 'FLUSHING') or not isinstance(control, dict):
        return None

    def subset(value, *keys):
        return {k: value[k] for k in keys if k in value} if isinstance(value, dict) else {}

    def encode():
        return json.dumps(summary, ensure_ascii=False, separators=(',', ':')).encode()

    summary = subset(record, 'device', 'seq', 'state', 'state_source', 'runtime_version', '_test_sender')
    brief = subset(control, 'version', 'supported', 'state', 'current_take',
                   'recording_clock_id', 'recording_elapsed_ms', 'last_error_code')
    summary['control'] = brief
    summary['sd'] = subset(record.get('sd'), 'mounted', 'free_gb', 'recording_allowed', 'block_code')
    if isinstance(control.get('adc_baseline'), dict):
        brief['adc_baseline'] = subset(control['adc_baseline'], 'busy')
    recent = [item for item in (control.get('results') or [])[-2:] if isinstance(item, dict)]
    brief['results'] = [subset(item, 'id', 'action', 'ok', 'code') for item in recent]
    # Never drop the newest ACK or replace a real error with a success.
    if len(encode()) > CAPTURE_BYTES and len(recent) > 1:
        brief['results'] = brief['results'][-1:]
    if len(encode()) > CAPTURE_BYTES:
        return None

    def add(target, key, value):
        if value is not None and value != '':
            target[key] = value
            if len(encode()) > CAPTURE_BYTES:
                del target[key]

    if recent:
        add(brief['results'][-1], 'last_error', (recent[-1].get('last_error') or '')[:72])
    add(brief, 'last_error', (control.get('last_error') or '')[:72])
    add(brief, 'path', control.get('path'))
    add(summary, 'selected_profile', record.get('selected_profile'))
    add(summary, 'hand_rgb', record.get('hand_rgb'))
    devices = record.get('devices')
    if isinstance(devices, dict):
        add(summary, 'devices', {k: subset(v, 'connected', 'ready', 'state') for k, v in devices.items()})
    gloves = record.get('gloves')
    if isinstance(gloves, dict):
        add(summary, 'gloves', {k: subset(gloves.get(k), 'connected') for k in ('left', 'right')})
    for key in ('umi_count', 'ts', 'service_version', 'sdk_version', 'soc_temp_c', 'uptime_s'):
        add(summary, key, record.get(key))
    return encode()


def event_payload(full, brief, value_size):
    if brief is not None and len(full) > CAPTURE_FRAMES * (value_size - 4):
        return brief
    return full


def unwrap(value):
    return getattr(value,'value',value)


def valid_mtu(value):
    value=unwrap(value)
    return value if type(value) is int and MIN_MTU<=value<=MAX_MTU else MIN_MTU


def frames(data,message_id,value_size=20):
    if type(value_size) is not int or not 20<=value_size<=MAX_VALUE:
        raise ValueError('invalid notification value size')
    if len(data)>4080:
        raise ValueError('status exceeds legacy 255 * 16 bound')
    payload=value_size-4
    count=max(1,(len(data)+payload-1)//payload)
    for index in range(count):
        flags=(1 if index==0 else 0)|(2 if index==count-1 else 0)
        yield bytes((flags,message_id&255,index,count))+data[index*payload:(index+1)*payload]


@dataclass(eq=False)
class NotifySession:
    sock: object
    mtu: int
    serial: int
    active: bool=True

    @property
    def value_size(self):return min(self.mtu-3,MAX_VALUE)


class NotifyChannels:
    """Bounded live socket set, no queued historical status or inherited MTU."""
    def __init__(self,log=lambda _:None,changed=lambda:None):
        self.log=log;self.changed=changed;self.sessions=[];self.serial=0
        self.legacy=False;self.closed=False

    def acquire(self,mtu):
        if self.closed or len(self.sessions)>=8:raise RuntimeError('notification session limit')
        local,remote=socket.socketpair(socket.AF_UNIX,socket.SOCK_SEQPACKET)
        local.setblocking(False)
        local.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,4096)
        self.serial+=1
        session=NotifySession(local,valid_mtu(mtu),self.serial)
        self.sessions.append(session)
        asyncio.get_running_loop().add_reader(local.fileno(),self.readable,session)
        self.changed()
        self.log('MTU acquired=%d value_bytes=%d session=%d' % (session.mtu,session.value_size,session.serial))
        return session,remote

    def readable(self,session):
        if not session.active:return
        try:
            # HUP returns zero. A confirmation byte is ignored (NOTIFY only).
            data=session.sock.recv(64)
            if not data:self.drop(session)
        except BlockingIOError:pass
        except OSError:self.drop(session)

    def drop(self,session):
        if not session.active:return
        session.active=False
        asyncio.get_running_loop().remove_reader(session.sock.fileno())
        session.sock.close()
        if session in self.sessions:self.sessions.remove(session)
        self.changed()
        self.log('MTU session closed=%d' % session.serial)

    def send(self,session,frame):
        if self.closed or not session.active:return False
        if len(frame)>session.value_size:raise ValueError('frame exceeds session MTU')
        try:
            # One packet per ATT notification. Never stream/sendall or enqueue
            # old status on EAGAIN; abandon this message and try latest next tick.
            if session.sock.send(frame)!=len(frame):raise OSError('partial packet')
            return True
        except BlockingIOError:
            self.log('MTU socket backpressure: abandon current status')
            return False
        except OSError:
            self.drop(session);return False

    def close(self):
        self.closed=True
        for session in list(self.sessions):self.drop(session)


# Imports stay in this factory so framing/socket tests do not require Bless.
def server_class():
    from bless.backends.bluezdbus.server import BlessServerBlueZDBus
    from bless.backends.bluezdbus.dbus.application import BlueZGattApplication
    from bless.backends.bluezdbus.dbus.utils import get_adapter
    from dbus_next.aio import MessageBus
    from dbus_next.constants import BusType

    class MtuBlessServer(BlessServerBlueZDBus):
        async def setup(self):
            self.bus=await MessageBus(bus_type=BusType.SYSTEM,negotiate_unix_fd=True).connect()
            self.app=BlueZGattApplication(self.name,'org.bluez',self.bus)
            self.app.Read=self.read;self.app.Write=self.write
            self.app.StartNotify=lambda x:None;self.app.StopNotify=lambda x:None
            self.adapter=await get_adapter(self.bus,self._adapter)
            if self.adapter is None:raise RuntimeError('No BlueZ adapter')
    return MtuBlessServer


class AcquiredNotifyAdapter:
    def __init__(self,server,event_uuid,log=lambda _:None):
        self.server=server;self.uuid=event_uuid;self.log=log
        self.channels=NotifyChannels(log,self.changed)
        self.native=None;self.owner=None;self.active=False;self.tasks=set()
        self.transfers=set()

    def changed(self):
        if self.native:
            self.native.emit_properties_changed({'NotifyAcquired':bool(self.channels.sessions)})

    async def install(self):
        from dbus_next import Message,MessageType
        from dbus_next.service import dbus_property,method
        from dbus_next.constants import PropertyAccess
        from dbus_next.errors import DBusError
        from bless.backends.bluezdbus.dbus.characteristic import BlueZGattCharacteristic
        adapter=self
        class EventCharacteristic(BlueZGattCharacteristic):
            @dbus_property(access=PropertyAccess.READ)
            def NotifyAcquired(self)->'b':return bool(adapter.channels.sessions)
            @method()
            def AcquireNotify(self,options:'a{sv}')->'hq':
                # Authenticated lowlevel handler below sends the actual FD reply
                # and awaits sendmsg completion before closing its local copy.
                raise DBusError('org.bluez.Error.NotSupported','Acquire handler unavailable')
            @method()
            def StartNotify(self):
                adapter.channels.legacy=True
                adapter.log('MTU compatibility StartNotify: use common20B Value stream')
            @method()
            def StopNotify(self):
                adapter.channels.legacy=False

        char=self.server.get_characteristic(self.uuid)
        old=char.gatt
        replacement=EventCharacteristic(old._uuid,[],1,old._service)
        replacement.path=old.path;replacement._flags=old._flags[:];replacement._value=old._value
        self.server.bus.unexport(old.path,old)
        old._service.characteristics[old._service.characteristics.index(old)]=replacement
        self.server.bus.export(replacement.path,replacement)
        char.gatt=replacement;char.obj=replacement
        self.native=replacement
        reply=await self.server.bus.call(Message(destination='org.freedesktop.DBus',
            path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='GetNameOwner',
            signature='s',body=['org.bluez']))
        if reply.message_type==MessageType.ERROR or not reply.body:raise RuntimeError('No BlueZ owner')
        self.owner=reply.body[0]
        self.active=True
        self.server.bus.add_message_handler(self.handle)

    def handle(self,message):
        from dbus_next import Message,MessageType
        if (message.message_type!=MessageType.METHOD_CALL or not self.native or
            message.path!=self.native.path or message.interface!='org.bluez.GattCharacteristic1' or
            message.member!='AcquireNotify'):return None
        if message.sender!=self.owner or not self.active:
            return Message.new_error(message,'org.bluez.Error.NotPermitted','BlueZ caller required')
        task=asyncio.create_task(self.reply(message))
        self.tasks.add(task);task.add_done_callback(self.tasks.discard)
        return True

    async def reply(self,message):
        from dbus_next import Message
        remote=None;session=None;queued=False
        try:
            if message.signature!='a{sv}' or len(message.body)!=1 or not isinstance(message.body[0],dict):
                raise ValueError('invalid AcquireNotify options')
            session,remote=self.channels.acquire(message.body[0].get('mtu'))
            response=Message.new_method_return(message,signature='hq',
                body=[0,session.mtu],unix_fds=[remote.fileno()])
            # dbus-next queues integer FDs immediately. Canceling its Future
            # does NOT dequeue sendmsg. Keep endpoint owned until the actual
            # send settles, including when reply timeout/cancellation fires.
            transfer=asyncio.ensure_future(self.server.bus.send(response))
            self.transfers.add(transfer)
            endpoint=remote
            def transferred(done):
                self.transfers.discard(done)
                endpoint.close()
                if not done.cancelled():done.exception()  # observe late failure
            transfer.add_done_callback(transferred)
            remote=None;queued=True
            await asyncio.wait_for(asyncio.shield(transfer),timeout=2)
        except asyncio.CancelledError:
            if session:self.channels.drop(session)
            raise
        except Exception as exc:
            if session:self.channels.drop(session)
            if queued:
                # Never queue a second reply. This bus is no longer suitable
                # for GATT service; terminate process so systemd re-registers.
                self.log('FATAL: queued AcquireNotify reply stalled: %s' % exc)
                self.active=False
                try:self.server.bus.disconnect()
                finally:asyncio.get_running_loop().call_soon(self.fatal_exit)
            else:
                self.log('AcquireNotify fallback20: %s' % exc)
                try:
                    await asyncio.wait_for(self.server.bus.send(Message.new_error(message,
                        'org.bluez.Error.NotSupported','Use standard notifications')),timeout=.5)
                except Exception:pass
        finally:
            if remote:remote.close()

    @staticmethod
    def fatal_exit():
        import os
        os._exit(1)  # OS closes retained FDs only after removing queued writer.

    async def close(self):
        self.active=False
        self.server.bus.remove_message_handler(self.handle)
        self.channels.close()
        tasks=list(self.tasks)
        for task in tasks:task.cancel()
        if tasks:await asyncio.gather(*tasks,return_exceptions=True)
