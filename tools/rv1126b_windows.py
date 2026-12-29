"""Adapter for the bundled, Chinese-language RKDevTool 3.31.

Only operate on controls owned by the child we started. Do not rely on screen
coordinates, focus, global keyboard input, or the user's clipboard.
"""
from __future__ import annotations
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import subprocess
import time

from rv1126b_flash import Device, WINDOWS_TOOL, UsbNotReady, need, progress, run, stamp


def rock_ports():
    cmd = r"""
$ErrorActionPreference='Stop'
Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^USB\\VID_2207&PID_[0-9A-F]{4}\\' } |
ForEach-Object {
    $id = $_.InstanceId
    $locations = Get-PnpDeviceProperty -InstanceId $id -KeyName DEVPKEY_Device_LocationPaths -ErrorAction SilentlyContinue
    $id + '|' + $_.Status + '|' + ($locations.Data -join ',')
}
"""
    p = run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', cmd], 18)
    need(p.returncode == 0, 'Windows 无法枚举 USB，请检查 PowerShell 和瑞芯微驱动')
    rows = []
    for line in p.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.strip().upper().split('|')
        need(len(parts) == 3, 'USB 设备信息不完整')
        key, status, paths = parts
        port = next((x for x in paths.split(',') if re.search(r'#USB\(\d+\)$', x)), '')
        rows.append((key,status,port))
    need(len(rows) <= 1, '检测到多个瑞芯微 USB 设备，请只保留目标板')
    return rows


def adb_location(serial, ports):
    return next((port for key, _, port in ports
                 if key.rsplit('\\',1)[-1] == serial.upper()), '')


def scan():
    rows = rock_ports()
    if not rows:
        return None
    key, status, port = rows[0]
    if not key.startswith('USB\\VID_2207&PID_110F\\'):
        return None
    if status != 'OK' or not port:
        raise UsbNotReady('RockUSB 驱动未就绪，请检查驱动和连接')
    instance = key.rsplit('\\', 1)[-1]
    # Windows generates a location-based instance ID when USB has no serial.
    return Device('RockUSB', instance, port, '' if '&' in instance else instance)


class Engine:
    """One instance, a fresh log and the exact v3.31 control IDs per job."""
    def __init__(self, exe=WINDOWS_TOOL):
        self.exe = Path(exe).resolve()
        self.api = c.WinDLL('user32', use_last_error=True)
        self.api.SendMessageTimeoutW.argtypes = [w.HWND,w.UINT,w.WPARAM,w.LPARAM,
                                                w.UINT,w.UINT,c.POINTER(c.c_size_t)]
        self.callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.main = self.proc = None
        self.writing = False

    def send(self, h, msg, wp=0, lp=0):
        value = c.c_size_t()
        need(self.api.SendMessageTimeoutW(h, msg, wp, lp, 2, 5000, c.byref(value)),
             '烧录引擎没有响应，请保留供电并查看日志')
        return value.value

    def text(self, h):
        data = c.create_unicode_buffer(4096)
        self.send(h, 13, len(data), c.addressof(data))  # WM_GETTEXT
        return data.value.strip()

    def kind(self, h):
        data = c.create_unicode_buffer(128)
        self.api.GetClassNameW(h, data, len(data))
        return data.value

    def owns(self, h):
        pid = w.DWORD()
        self.api.GetWindowThreadProcessId(h, c.byref(pid))
        return pid.value == self.proc.pid and self.proc.poll() is None

    def windows(self, parent=None):
        result = []
        def collect(h, _):
            if self.owns(h):
                result.append(h)
            return True
        if parent:
            self.api.EnumChildWindows(parent, self.callback(collect), 0)
        else:
            self.api.EnumWindows(self.callback(collect), 0)
        return result

    def controls(self, parent, kind, ids):
        return [h for h in self.windows(parent) if self.kind(h) == kind
                and self.api.GetDlgCtrlID(h) in ids]

    def control(self, number, kind):
        found = self.controls(self.main, kind, [number])
        need(len(found) == 1, '配套烧录引擎界面版本不匹配')
        return found[0]

    def until(self, find, timeout, failure):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            need(self.proc.poll() is None, '瑞芯微烧录引擎意外退出')
            item = find()
            if item:
                return item
            time.sleep(.06)
        raise ValueError(failure)

    def popup(self):
        return next((h for h in self.windows() if h != self.main and self.kind(h) == '#32770'
                     and self.api.IsWindowVisible(h)), None)

    def click(self, h, title):
        need(self.owns(h) and self.api.IsWindowEnabled(h) and self.text(h) == title,
             f'无法确认“{title}”控件，请使用配套中文版 RKDevTool 3.31')
        need(self.api.PostMessageW(h, 0x00F5, 0, 0), '无法发送烧录操作')  # BM_CLICK

    def __enter__(self):
        need(self.exe.is_file(), '未找到配套 RKDevTool 3.31')
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        try:
            self.proc = subprocess.Popen([str(self.exe)], cwd=self.exe.parent, startupinfo=si)
        except OSError as exc:
            if getattr(exc, 'winerror', 0) == 740:
                raise ValueError('系统要求权限，请右键以管理员身份启动本程序') from exc
            raise
        try:
            def ready():
                return next((h for h in self.windows() if self.kind(h) == '#32770'
                             and '3.31' in self.text(h) and self.api.GetDlgItem(h, 1000)), None)
            self.main = self.until(ready, 15, '无法启动引擎。请先关闭另一个 RKDevTool 实例')
            status = self.control(1004, 'Static')
            self.until(lambda: self.text(status), 12, '引擎尚未完成设备枚举')
            self.api.ShowWindowAsync(self.main, 0)
            tab = self.control(1000, 'SysTabControl32')
            need(self.api.PostMessageW(tab, 0x1330, 1, 0), '无法切换固件页')
            self.until(lambda: self.send(tab, 0x130B) == 1, 5, '无法进入整包固件升级页')
            self.log = self.control(1003, 'ListBox')
            return self
        except Exception:
            self.close()
            raise

    def close(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        if self.writing:
            # Never close a vendor process whose write outcome is still unknown.
            if self.main and self.owns(self.main):
                self.api.ShowWindowAsync(self.main, 5)
            return
        if self.main and self.owns(self.main):
            self.api.PostMessageW(self.main, 16, 0, 0)
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if not self.main or self.api.IsWindowEnabled(self.main):
                self.proc.terminate()  # only a pre-write failure or a confirmed finished job

    def __exit__(self, *_):
        self.close()

    def load(self, image):
        path = str(Path(image).resolve())
        self.click(self.control(1011, 'Button'), '固件')
        dialog = self.until(self.popup, 12, '固件选择窗口未响应')
        def filename():
            # Legacy common dialog uses edt1=1152 or cmb13=1148. Newer
            # Explorer dialogs can expose one nested Edit with control ID 0.
            edits = [h for h in self.windows(dialog) if self.kind(h) == 'Edit'
                     and self.api.IsWindowVisible(h)]
            matching = [h for h in edits if self.api.GetDlgCtrlID(h) in (1148,1152)]
            candidates = matching or edits
            return candidates[0] if len(candidates) == 1 else None
        edit = self.until(filename, 6, '无法识别文件名输入框')
        self.api.ShowWindowAsync(dialog, 0)
        data = c.create_unicode_buffer(path)
        need(self.send(edit, 12, 0, c.addressof(data)) and self.text(edit) == path, '固件路径传递失败')
        ok = self.api.GetDlgItem(dialog, 1)
        need(ok and self.owns(ok) and self.kind(ok) == 'Button', '无法确认文件对话框')
        need(self.api.PostMessageW(dialog, 273, 1, ok), '固件加载请求失败')
        name = self.control(1017, 'Edit')
        chip = self.control(1016, 'Edit')
        def loaded():
            if self.api.IsWindow(dialog):
                return False
            self.check_popup()
            return self.text(name) and self.text(chip)
        self.until(loaded, 90, '加载镜像超时，未开始写入')
        need(os.path.samefile(self.text(name), path) and self.text(chip).upper() == 'RK110F',
             '引擎返回的镜像路径或芯片型号错误，未开始写入')
        return self.text(chip)

    def check_popup(self):
        popup = self.popup()
        if popup:
            parts = [self.text(h) for h in self.windows(popup) if self.kind(h) == 'Static']
            reason = ' '.join(s for s in parts if s)
            raise ValueError(reason[:280] or '引擎返回了未知提示，无法确认写入结果')

    def rows(self, start):
        count = self.send(self.log, 0x18B)  # LB_GETCOUNT
        need(0 <= count < 200000, '无法读取引擎进度')
        for i in range(start, count):
            size = self.send(self.log, 0x18A, i)
            need(size < 32768, '引擎输出长度异常')
            data = c.create_unicode_buffer(max(size+1, 4096))
            self.send(self.log, 0x189, i, c.addressof(data))
            yield data.value.strip()

    def upgrade(self, path, target, key, notify):
        status = self.control(1004, 'Static')
        start = self.control(1013, 'Button')
        need(scan() == target, '设备已断开或端口已变化，未写盘')
        need(stamp(path) == key, '加载期间镜像发生变化，未写盘')
        self.check_popup()
        found = self.text(status)
        need(re.fullmatch(r'发现一个\s*(?:LOADER|MASKROM)\s*设备', found, re.I),
             '未确认唯一的 Loader / Maskrom 设备，请检查驱动和 BOOT 按键')
        notify(found, None)
        seen = self.send(self.log, 0x18B)
        # This is the sole Windows write trigger. No blind retries, no erase command.
        self.click(start, '升级')
        self.writing = True
        last = ''
        finished = False
        started = time.monotonic()
        while time.monotonic() - started < 1200:
            time.sleep(.3)
            need(self.proc.poll() is None and self.owns(self.main), '写入结果未知，烧录引擎已退出')
            self.check_popup()
            count = self.send(self.log, 0x18B)
            if count < seen:
                seen = 0
            for row in self.rows(max(0, seen-1)):  # the last row is updated in place
                if not row or row == last:
                    continue
                last = row
                notify(*progress(row))
                need(not re.search('失败|错误|中止|取消|fail|error', row, re.I), '瑞芯微引擎报告异常，' + row)
                if '下载固件成功' in row:
                    finished = True
                if finished and '重启设备成功' in row:
                    self.writing = False
                    return
            seen = count
        raise ValueError('未收到引擎的写入及重启成功回执，请保持供电并检查日志')


def write_image(path, target, key, notify):
    notify('正在加载整包固件', None)
    with Engine() as engine:
        chip = engine.load(path)
        notify('已确认固件和芯片  ' + chip, None)
        engine.upgrade(path, target, key, notify)
