"""Standalone RV1126B USB flasher. All USB work runs off the Tk thread."""
from __future__ import annotations

import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import rv1126b_flash as flash

BG, WHITE, LINE = '#edf2f7', '#ffffff', '#d7e1ea'
INK, SUB, NAVY = '#182f44', '#516980', '#112d43'
TEAL, MINT, PALE = '#00796d', '#72e1cd', '#e4f6f2'
FONT = 'Microsoft YaHei UI' if flash.WIN else 'Noto Sans CJK SC'
MONO = 'Consolas' if flash.WIN else 'DejaVu Sans Mono'


def font(size, bold=False):
    return (FONT, -size, 'bold' if bold else 'normal')


def label(parent, text, size=14, color=INK, bold=False, **kw):
    return tk.Label(parent, text=text, font=font(size, bold), fg=color, bg=parent['bg'],
                    anchor='w', bd=0, padx=0, pady=0, **kw)


def pill(parent, text, fg=TEAL, bg=PALE):
    return tk.Label(parent, text=text, bg=bg, fg=fg, font=font(13, True), padx=10, pady=3, bd=0)


def icon(parent, kind):
    c = tk.Canvas(parent, width=42, height=42, bd=0, highlightthickness=0, bg=parent['bg'])
    color = MINT if kind == 'chip' else TEAL
    def line(*pts):
        c.create_line(*pts, fill=color, width=2, capstyle='round', joinstyle='round')
    def rect(*pts):
        c.create_rectangle(*pts, outline=color, width=2)
    if kind == 'chip':
        for i in [12, 18, 24, 30]:
            line(i, 2, i, 7)
            line(i, 35, i, 40)
            line(2, i, 7, i)
            line(35, i, 40, i)
        rect(7,7,35,35)
        rect(14,14,28,28)
        c.create_oval(17,17,20,20,fill=color,outline='')
    elif kind == 'file':
        line(11,5,25,5,33,13,33,36,11,36,11,5)
        line(25,6,25,13,32,13)
        line(22,18,22,28)
        line(17,23,22,28,27,23)
    elif kind == 'usb':
        line(21,33,21,7)
        line(16,12,21,6,26,12)
        line(21,28,12,22,12,17)
        line(21,23,30,17,30,14)
        rect(28,11,32,15)
        c.create_oval(10,14,14,18,fill=color,outline='')
        c.create_oval(18,31,24,37,fill=color,outline='')
    return c


class App:
    def __init__(self, root, initial=None):
        self.root = root
        root.title('RV1126B 烧录工具')
        root.configure(bg=BG)
        root.geometry('908x718')
        root.minsize(828,680)
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.busy = False
        self.action = ''
        self.buttons = []
        self.image = None
        self.target = None
        self.progress_last = ''
        self.head()
        main = tk.Frame(root, bg=BG)
        main.pack(fill='both', expand=True, padx=24, pady=(18,18))
        # Reserve room for the actions even on small screens.
        footer = tk.Frame(main, bg=BG)
        footer.pack(fill='x', side='bottom', pady=(16,0))
        self.flash_btn = self.button(footer, '开始烧录', lambda:self.start(True), primary=True)
        self.flash_btn.pack(side='right')
        self.check_btn = self.button(footer, '校验镜像', lambda:self.start(False))
        self.check_btn.pack(side='right', padx=(0,12))
        self.cancel_btn = tk.Button(footer, text='取消校验', command=self.cancelled.set, font=font(14),
                                    bg=WHITE, fg=INK, bd=0, padx=14, pady=8, cursor='hand2')
        label(footer, '烧录将清空板载 eMMC，请先备份数据。', 14, '#99551a', True).pack(side='left')

        card = self.card(main)
        row = self.row(card)
        label(row, '采集镜像', 17, INK, True).pack(side='left')
        self.version = pill(row, 'RV1126B')
        self.version.pack(side='left', padx=12)
        self.state = pill(row, '待选择', SUB, '#eef3f8')
        self.state.pack(side='right')
        row = self.row(card, 12)
        self.button(row, '选择镜像', self.browse).pack(side='right', padx=(10,0))
        icon(row, 'file').pack(side='left', padx=(0,10))
        info = tk.Frame(row, bg=WHITE)
        info.pack(side='left', fill='x', expand=True)
        self.name = label(info, '选择 update.img 或镜像发布包', 15, INK, True)
        self.name.pack(anchor='w')
        self.description = label(info, '支持 .img 和 .zip 文件', 13, SUB)
        self.description.pack(anchor='w', pady=(4,0))

        card = self.card(main)
        row = self.row(card)
        label(row, '目标设备', 17, INK, True).pack(side='left')
        self.device_status = pill(row, '待检测', SUB, '#eef3f8')
        self.device_status.pack(side='right')
        row = self.row(card, 12)
        self.inspect_btn = self.button(row, '只读验收', self.inspect)
        self.inspect_btn.pack(side='right', padx=(8,0))
        self.button(row, '刷新设备', self.scan).pack(side='right', padx=(8,0))
        if flash.WIN:
            self.button(row, '安装驱动', self.driver).pack(side='right')
        icon(row, 'usb').pack(side='left', padx=(0,10))
        info = tk.Frame(row, bg=WHITE)
        info.pack(side='left', fill='x', expand=True)
        self.device = label(info, '等待连接 RV1126B', 15, INK, True)
        self.device.pack(anchor='w')
        self.hint = label(info, '按住 BOOT 键接入 Type-C 数据线，或连接已开启 ADB 的板子。', 13, SUB)
        self.hint.pack(anchor='w', pady=(4,0))

        card = self.card(main, True)
        row = self.row(card)
        self.stage = label(row, '操作进度', 17, INK, True)
        self.stage.pack(side='left')
        self.phase = label(row, '等待操作', 14, SUB)
        self.phase.pack(side='left', padx=14)
        self.percent = label(row, '0%', 16, TEAL, True)
        self.percent.pack(side='right')
        self.elapsed = label(row, '', 13, SUB)
        self.elapsed.pack(side='right', padx=14)
        style = ttk.Style()
        if 'clam' in style.theme_names():
            style.theme_use('clam')
        style.configure('Rv.Horizontal.TProgressbar', thickness=9, borderwidth=0, bordercolor='#e6edf3',
                        background=TEAL, troughcolor='#e6edf3', lightcolor=TEAL, darkcolor=TEAL)
        self.bar = ttk.Progressbar(card, style='Rv.Horizontal.TProgressbar', maximum=100)
        self.bar.pack(fill='x', pady=(9,7))
        row = self.row(card)
        self.steps = []
        for i, (threshold, name) in enumerate(((0,'校验镜像'), (11,'确认设备'), (15,'写入系统'),
                                                (70,'首次开机'), (75,'自动安装'), (89,'自动重启'),
                                                (94,'版本与服务'))):
            row.columnconfigure(i, weight=1, uniform='step')
            step = pill(row, name, SUB, '#eef3f8')
            step.grid(row=0, column=i, sticky='ew', padx=(0,4 if i < 6 else 0), pady=(0,7))
            self.steps.append((threshold, step))
        row = self.row(card)
        label(row, '操作日志', 14, SUB, True).pack(side='left')
        save = label(row, '保存日志', 13, TEAL, True, cursor='hand2')
        save.pack(side='right')
        save.bind('<Button-1>', self.save)
        logbox = tk.Frame(card, bg='#f4f7fa')
        logbox.pack(fill='both', expand=True, pady=(7,0))
        scroll = ttk.Scrollbar(logbox)
        scroll.pack(side='right', fill='y')
        self.log = tk.Text(logbox, height=3, font=font(13), state='disabled', bd=0,
                           highlightthickness=0, padx=12, pady=7, bg=logbox['bg'], fg=INK,
                           wrap='char', spacing1=1, spacing3=1, yscrollcommand=scroll.set)
        self.log.tag_configure('time', font=(MONO,-12), foreground='#637b8f')
        self.log.tag_configure('ok', foreground=TEAL)
        self.log.tag_configure('fail', foreground='#b63b26')
        self.log.pack(fill='both', expand=True)
        scroll.configure(command=self.log.yview)
        self.write('工具已就绪。校验镜像时无需连接开发板。')
        initial = initial or flash.default_image()
        if initial:
            self.select(initial)
        self.ready()
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(60, self.pump)

    def head(self):
        band = tk.Frame(self.root, bg=NAVY, padx=28, pady=15)
        band.pack(fill='x')
        icon(band, 'chip').pack(side='left', padx=(0,16))
        label(band, 'RV1126B 烧录工具  ·  R3', 23, WHITE, True).pack(side='left')
        pill(band, 'Windows' if flash.WIN else 'Linux', MINT, '#1e4557').pack(side='right')
        label(band, 'Luckfox Aura   /   eMMC', 14, '#c3d5e1').pack(side='right', padx=18)

    @staticmethod
    def card(parent, expand=False):
        frame = tk.Frame(parent, bg=WHITE, padx=19, pady=11, highlightthickness=1, highlightbackground=LINE)
        frame.pack(fill='both' if expand else 'x', expand=expand, pady=(0,0 if expand else 12))
        return frame

    @staticmethod
    def row(parent, top=0):
        row = tk.Frame(parent, bg=parent['bg'])
        row.pack(fill='x', pady=(top,0))
        return row

    def button(self, parent, text, command, primary=False):
        b = tk.Button(parent, text=text, command=command, padx=25 if primary else 18,
                      pady=9, font=font(15,True), fg=WHITE if primary else '#255167',
                      bg=TEAL if primary else '#e1ecf3', activeforeground=WHITE if primary else INK,
                      activebackground='#00695f' if primary else '#cddfe9', disabledforeground='#91a9b5',
                      bd=0, highlightthickness=0, cursor='hand2', relief='flat')
        self.buttons.append(b)
        return b

    def write(self, text, tag=''):
        self.log.configure(state='normal')
        self.log.insert('end', time.strftime('%H:%M:%S')+'   ', 'time')
        self.log.insert('end', str(text)+'\n', tag)
        self.log.see('end')
        self.log.configure(state='disabled')

    def save(self, event=None):
        path = filedialog.asksaveasfilename(initialfile='RV1126B-'+time.strftime('%Y%m%d-%H%M%S')+'.log',
                                            defaultextension='.log', parent=self.root)
        if path:
            try:
                Path(path).write_text(self.log.get('1.0','end'), encoding='utf-8')
            except OSError as exc:
                messagebox.showerror('保存失败', str(exc), parent=self.root)

    def ready(self):
        for b in self.buttons:
            b.configure(state='normal')
        if not self.image:
            self.flash_btn.configure(state='disabled')
            self.check_btn.configure(state='disabled')
            self.inspect_btn.configure(state='disabled')

    def browse(self):
        path = filedialog.askopenfilename(parent=self.root,
                 filetypes=[('RV1126B 整包镜像或发布包','*.img *.zip'),('整包镜像','*.img'),('发布包','*.zip')])
        if path:
            self.select(path)
            self.ready()

    def select(self, path):
        self.action = ''
        self.elapsed.config(text='')
        self.stage.config(text='操作进度')
        self.show_progress('等待校验', 0)
        self.state.config(text='待校验', fg=SUB, bg='#eef3f8')
        self.version.config(text='RV1126B')
        self.name.config(text=Path(path).name[:62])
        self.image = None
        try:
            img = flash.describe(path)
            self.image = img
            self.version.config(text=img.version or 'RV1126B')
            if img.sdk_ref:
                self.version.config(text=f'{img.version}  ·  SDK {img.sdk_ref}')
            sha = (img.sha[:14]+'…'+img.sha[-8:]) if img.sha else '无外部校验值'
            self.description.config(text=f"整包大小  {img.size/2**30:.2f} GiB     ·     SHA-256  {sha}")
            self.write('已选择镜像  '+img.path.name)
        except Exception as exc:
            self.state.config(text='镜像无效', fg='#a33324', bg='#fcebe7')
            self.description.config(text=str(exc)[:48])
            self.write(exc,'fail')

    def driver(self):
        if messagebox.askokcancel('安装 USB 驱动','打开随包的瑞芯微 DriverAssitant 5.13 安装程序？',
                                  default='cancel',parent=self.root):
            try:
                os.startfile(flash.DRIVER, cwd=flash.DRIVER.parent)
            except OSError as exc:
                self.write(exc,'fail')

    def target_info(self, dev, error=False):
        self.target = dev
        self.device_status.configure(text='已识别' if dev else ('请检查' if error else '未连接'),
                                     fg=TEAL if dev else SUB, bg=PALE if dev else '#eef3f8')
        self.device.configure(text=('RV1126B   ·   '+dev.label[:44]) if dev else '未检测到可用的 RV1126B')
        self.hint.configure(text=('确认后会自动重启到 Loader 模式。' if dev and dev.mode=='ADB' else
                                  '请保持连接，烧录期间不要断电。' if dev else
                                  '按住 BOOT 键接入 Type-C 数据线，再点击刷新设备。'))

    def scan(self):
        def detect():
            dev = flash.scan()
            return dev, flash.runtime_version(dev)
        self.launch('scan', detect)

    def start(self, write):
        img = self.image
        if not img or self.busy:
            return
        if write:
            try:
                flash.monitor.check_image(img)
                flash.need(flash.adb_tool(), '未找到 ADB，请先安装 ADB 以跟踪首次安装')
            except ValueError as exc:
                self.write(exc, 'fail')
                self.show_progress('未开始烧录，请查看日志', 0)
                return
        self.stage.config(text='烧录进度' if write else '校验进度')
        self.state.config(text='校验中',fg=SUB,bg='#eef3f8')
        self.write('开始检查镜像完整性。')
        self.cancel_btn.config(text='取消校验')
        self.cancel_btn.pack(side='right',padx=(0,8))
        self.launch('write' if write else 'check',
                    lambda:flash.execute(img,write,self.notify,self.cancelled.is_set,self.confirm,self.target))

    def inspect(self):
        if not self.image or self.busy:
            return
        self.stage.config(text='只读验收')
        self.write('核对已安装系统与所选镜像的构建报告，不写盘、不重启。')
        self.cancel_btn.config(text='停止验收')
        self.cancel_btn.pack(side='right',padx=(0,8))
        self.launch('inspect', lambda:flash.inspect_installed(self.image, self.target, self.notify,
                                                              self.cancelled.is_set))

    def confirm(self, target, img, sha):
        answer = queue.Queue()
        self.events.put(('confirm',(target,img,sha,answer)))
        return answer.get()

    def notify(self, msg, percent=None):
        self.events.put(('notify',(msg,percent)))

    def launch(self, action, task):
        if self.busy:
            return
        self.action, self.busy = action, True
        self.cancelled.clear()
        self.progress_last = ''
        for b in self.buttons:
            b.configure(state='disabled')
        if action == 'scan':
            self.device_status.configure(text='正在检测')
        else:
            self.started = time.monotonic()
            self.elapsed.config(text='00:00')
            if action == 'inspect':
                self.show_progress('正在检测 ADB 设备', 0)
            else:
                self.show_progress('正在校验镜像', 0)
        def work():
            try:
                self.events.put(('done',task()))
            except flash.Cancelled:
                self.events.put(('cancel',None))
            except Exception as exc:
                self.events.put(('error',str(exc) or type(exc).__name__))
        threading.Thread(target=work, daemon=False).start()

    def show_progress(self, message, value):
        self.phase.configure(text=message[:38])
        if value is None:
            return
        self.bar.configure(value=value)
        self.percent.configure(text=f'{value}%')
        current = max(i for i, (threshold, _) in enumerate(self.steps) if threshold <= value)
        for i, (_, step) in enumerate(self.steps):
            if self.action == 'check':
                step.config(bg=TEAL if i == 0 else '#eef3f8', fg=WHITE if i == 0 else SUB)
            elif (self.action == 'inspect' and i < 4) or not value or i > current:
                step.config(bg='#eef3f8', fg=SUB)
            elif i == current and value < 100:
                step.config(bg=TEAL, fg=WHITE)
            else:
                step.config(bg=PALE, fg=TEAL)

    def update(self, msg, pct):
        if self.action in ('write', 'inspect') and pct is not None and 70 <= pct < 100:
            if self.action == 'write' and pct == 70 and not self.cancel_btn.winfo_manager():
                self.cancel_btn.config(text='停止验收')
                self.cancel_btn.pack(side='right',padx=(0,8))
            if msg.startswith('已连接目标板'):
                self.device.config(text='RV1126B   ·   '+msg.split('  ',1)[1][:44])
            self.device_status.config(text='验收中' if pct >= 94 else '等待重启' if pct >= 89 else
                                      '安装中' if pct >= 75 else '连接中', fg=TEAL, bg=PALE)
            self.hint.config(text='自动跟踪原 USB 端口，重启时短暂断开正常。请保持供电。')
        if self.action == 'write' and pct == 13:
            self.device_status.configure(text='切换中')
            self.hint.configure(text='正在核对原 USB 端口，切换时 ADB 暂时断开正常，请勿拔线。')
        if msg.startswith('Loader 已就绪'):
            self.device.configure(text='RV1126B   ·   '+msg.split('  ',1)[1])
            self.device_status.configure(text='烧录模式')
            self.hint.configure(text='设备已进入烧录模式，请保持供电和 USB 连接。')
        if msg.startswith('SHA-256'):
            self.cancel_btn.pack_forget()
            self.state.config(text='校验通过',fg=TEAL,bg=PALE)
            self.write(msg,'ok')
            return
        if msg != self.progress_last or (pct in (25,50,75,100) and self.bar['value'] != pct):
            self.write(msg + (f'  {pct}%' if pct is not None and pct else ''))
        self.progress_last = msg
        self.show_progress(msg if not msg.isascii() else '烧录引擎正在运行',pct)

    def ask(self, dev, img, sha, answer):
        self.target_info(dev)
        if self.cancelled.is_set():
            answer.put(False)
            return
        warning = '确认后将重启到 Loader 并清空板载 eMMC。' if dev.mode=='ADB' else '确认后将清空板载 eMMC。'
        text = (f'目标板    Luckfox Aura RV1126B\n设备       {dev.label}\n镜像       {img.path.name}\n'
                f'版本       {img.version or "未知"}\nSHA-256   {sha[:20]}…{sha[-8:]}\n\n'
                + ('' if img.sha else '缺少外部 SHA-256，仅验证了固件内置校验值。\n')
                + warning + '\n请确认只连接一块目标板，并已备份数据。')
        ok = False
        try:
            ok = messagebox.askokcancel('确认整盘烧录',text,icon='warning',default='cancel',parent=self.root)
        finally:
            answer.put(ok)

    def complete(self, event, result):
        self.busy = False
        self.cancel_btn.pack_forget()
        self.ready()
        if self.action == 'scan':
            version = ''
            if event == 'done':
                result, version = result
            if self.target != result:
                self.show_progress('请核对目标设备', 0)
                self.stage.config(text='操作进度')
                self.elapsed.config(text='')
            self.target_info(result if event=='done' else None,event=='error')
            if version:
                self.hint.configure(text=version)
                self.write(version,'ok')
            self.write(result if event=='error' else ('已找到 '+result.label if result else '未发现可用的 RV1126B。'),
                       'fail' if event=='error' else '')
        elif event == 'cancel':
            if self.action == 'inspect' or (self.action == 'write' and self.bar['value'] >= 70):
                self.phase.config(text='已停止验收，请保持供电')
                self.device_status.config(text='已停止验收',fg=SUB,bg='#eef3f8')
                self.hint.config(text='已停止读取板端状态，不影响板子上的安装。')
                self.write(('已写入系统。' if self.action == 'write' else '') +
                           '已停止验收，板端安装可能仍在进行。请保持供电，稍后可只读验收。')
                return
            self.show_progress('已取消，未写盘',0)
            self.write('本次操作已取消，未写盘。')
            if self.state['text']=='校验中':
                self.state.config(text='待校验')
        elif event == 'error':
            self.phase.config(text='未通过 · 请查看下方日志')
            if self.action == 'inspect' or (self.bar['value'] >= 70 and self.action == 'write'):
                self.device_status.config(text='验收未通过',fg='#a33324',bg='#fcebe7')
                self.hint.config(text='请保留日志，检查连接和安装状态后可只读验收。')
                self.write(result, 'fail')
                return
            if self.state['text']=='校验中':
                self.state.config(text='校验失败',fg='#a33324',bg='#fcebe7')
            else:
                self.target_info(None,True)
            self.write(result,'fail')
        elif result[0]=='verified':
            self.show_progress('镜像校验通过，未写盘',0)
            self.percent.config(text='通过')
            self.steps[0][1].config(bg=PALE,fg=TEAL)
            self.write('校验完成。可连接目标板进行烧录。' if self.image.sha else
                       '缺少外部 SHA-256 校验值，已核对固件内置 MD5。','ok')
        elif result[0]=='accepted':
            _, dev, versions = result
            self.target_info(dev)
            self.device_status.config(text='验收通过')
            self.hint.config(text=versions + '  ·  蓝牙广播正常')
            self.show_progress('只读验收通过' if self.action == 'inspect' else '烧录完成 · 安装、重启和版本验收通过',100)
            self.write('已确认自动安装、重启、运行版本和蓝牙广播。' + versions,'ok')

    def pump(self):
        if self.busy and self.action != 'scan':
            minutes, seconds = divmod(int(time.monotonic() - self.started), 60)
            self.elapsed.config(text=f'{minutes:02d}:{seconds:02d}')
        while not self.events.empty():
            name, data = self.events.get()
            if name=='notify':
                self.update(*data)
            elif name=='confirm':
                self.ask(*data)
            else:
                self.complete(name,data)
        self.root.after(60,self.pump)

    def close(self):
        if self.busy:
            messagebox.showwarning('操作进行中','请等待当前操作结束。若正在烧录，请勿拔线或断电。',parent=self.root)
        else:
            self.root.destroy()


if __name__ == '__main__':
    window = tk.Tk()
    App(window, sys.argv[1] if len(sys.argv)>1 else None)
    window.mainloop()
