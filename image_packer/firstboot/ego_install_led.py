"""Blink the Aura work LED during installation, including collector startup."""
from pathlib import Path
import threading
import time


class InstallationLed:
    # This board's work-led is GPIO0_C7, active high. Each phase lasts 100 ms.
    HALF_PERIOD = 0.100

    def __init__(self, sysfs=Path('/sys'), log=None):
        self.sysfs = Path(sysfs)
        self.led = self.sysfs / 'class/leds/work-led'
        self.gpio = self.sysfs / 'class/gpio/gpio23'
        self.log = log or (lambda message: print(message, flush=True))
        self.stop = threading.Event()
        self.thread = None
        self.previous_gpio = None
        self.previous_brightness = None
        self.previous_trigger = None
        self.class_controlled = False
        self.warned = False

    @staticmethod
    def read(path):
        try:
            return path.read_text(encoding='ascii').strip()
        except OSError:
            return None

    @staticmethod
    def write(path, value):
        path.write_text(str(value) + '\n', encoding='ascii')

    def set_value(self, on):
        # rv_collect unbinds leds-gpio and exports GPIO23 when it starts.
        # Follow that handoff without rebinding the driver or racing an unexport.
        if (self.gpio / 'value').exists():
            self.write(self.gpio / 'value', int(on))
            return
        if (self.led / 'brightness').exists():
            if not self.class_controlled:
                self.write(self.led / 'trigger', 'none')
                self.class_controlled = True
            self.write(self.led / 'brightness', int(on))
            return
        raise OSError('work-led and GPIO23 are unavailable')

    def update(self, on):
        try:
            self.set_value(on)
        except OSError as exc:
            # A missing indicator must not invalidate an otherwise good install.
            # Keep retrying in case the collector is in the middle of the handoff.
            self.class_controlled = False
            if not self.warned:
                self.log('ego install LED: ' + str(exc) + '; retrying')
                self.warned = True

    def blink(self):
        on = True
        deadline = time.monotonic() + self.HALF_PERIOD
        while not self.stop.wait(max(0, deadline - time.monotonic())):
            on = not on
            self.update(on)
            deadline += self.HALF_PERIOD
            if deadline <= time.monotonic():
                deadline = time.monotonic() + self.HALF_PERIOD

    def __enter__(self):
        self.previous_gpio = self.read(self.gpio / 'value')
        self.previous_brightness = self.read(self.led / 'brightness')
        triggers = self.read(self.led / 'trigger') or ''
        self.previous_trigger = next((x[1:-1] for x in triggers.split()
                                      if x.startswith('[') and x.endswith(']')), None)
        self.log('ego install LED: ON 100ms / OFF 100ms')
        self.update(True)
        self.thread = threading.Thread(target=self.blink, name='ego-install-led', daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *unused):
        self.stop.set()
        self.thread.join()
        try:
            if (self.gpio / 'value').exists():
                self.write(self.gpio / 'value', self.previous_gpio or '0')
            elif (self.led / 'brightness').exists():
                self.write(self.led / 'brightness', self.previous_brightness or '0')
                if self.previous_trigger:
                    self.write(self.led / 'trigger', self.previous_trigger)
        except OSError as exc:
            self.log('ego install LED: restore failed: ' + str(exc))
        self.log('ego install LED: stopped')
