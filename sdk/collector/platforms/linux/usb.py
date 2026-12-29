"""Restore only the kernel interfaces displaced by this capture after USB close."""
import fcntl
import os
from pathlib import Path
import struct

from ...core.packet import CaptureError

_IOCTL = struct.Struct('@iiP')  # struct usbdevfs_ioctl, linux/usbdevice_fs.h
USBDEVFS_IOCTL = (3<<30)|(_IOCTL.size<<16)|(ord('U')<<8)|18
USBDEVFS_CONNECT = (ord('U')<<8)|23


class KernelDriverLease:
    def __init__(self, usb_path):
        usb = Path(usb_path).resolve(strict=True)
        bus,address = int((usb/'busnum').read_text()),int((usb/'devnum').read_text())
        self.device = f'/dev/bus/usb/{bus:03d}/{address:03d}'
        self.interfaces = []
        for path in sorted(usb.glob(usb.name+':*')):
            driver = path/'driver'
            if driver.exists():
                self.interfaces.append((path,int((path/'bInterfaceNumber').read_text(),16),driver.resolve().name))

    def restore(self):
        if not self.interfaces:
            return
        fd = os.open(self.device,os.O_RDWR|os.O_CLOEXEC)
        try:
            for path,index,expected in self.interfaces:
                driver = path/'driver'
                if not driver.exists():
                    # libuvc's early attach returns BUSY while its USB handle is
                    # open. Restore after uvc_close/uvc_exit released that handle.
                    fcntl.ioctl(fd,USBDEVFS_IOCTL,bytearray(_IOCTL.pack(index,USBDEVFS_CONNECT,0)),True)
                if not driver.exists():
                    probe = Path('/sys/bus/usb/drivers_probe')
                    if probe.exists():
                        try:
                            probe.write_bytes(path.name.encode('ascii'))
                        except OSError:
                            pass
                if not driver.exists() or driver.resolve().name != expected:
                    raise CaptureError(f'{path.name}: expected kernel driver {expected} after capture close')
        finally:
            os.close(fd)
