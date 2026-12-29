"""Native Tk front end. The CLI and GUI share all target and write checks."""
from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import flash_h618_usb as flash
from k2b_image import default_manifest, metadata
from k2b_usb import adb_devices, allwinner

INK, MUTED, WHITE = '#152940', '#52667b', '#ffffff'
TEAL, PALE, LINE = '#006e68', '#eff4f7', '#d3dfe7'
FONT = 'Microsoft YaHei UI' if flash.WINDOWS else 'Noto Sans CJK SC'
AUTO = '自动识别（Android / Ubuntu）'
MANUAL = '按键进入 FEL（仅 K2B DDR3）'


class Window:
    def __init__(self, root):
        self.root = root
        root.title('K2B USB 烧录工具')
        root.geometry('860x704')
        root.minsize(780, 660)
        root.configure(bg=PALE)
        self.busy = False
        self.cancel = threading.Event()
        self.events = queue.Queue()
        self.controls = []
        self.choices = {AUTO: None, MANUAL: 'auto'}
        self.selected = tk.StringVar(value=AUTO)
        self.image = default_manifest()
        self.name = tk.StringVar()
        self.info = tk.StringVar()
        self.message = tk.StringVar(value='等待检查')
        self.hint = tk.StringVar(value='连接 USB 后刷新设备，或先离线检查镜像。')
        head = tk.Frame(root, bg=INK, padx=26, pady=14)
        head.pack(fill='x')
        self.label(head, 'K2B USB 烧录工具', 16, WHITE, True).pack(side='left')
        self.label(head, 'H618    /    DDR3    /    eMMC', 10, '#bfdae0').pack(side='right')
        host = tk.Frame(root, bg=PALE, padx=22, pady=16)
        host.pack(fill='both', expand=True)

        card = self.card(host)
        self.label(card, '采集镜像', 11, INK, True).pack(anchor='w')
        row = tk.Frame(card, bg=WHITE)
        row.pack(fill='x', pady=(5, 0))
        self.button(row, '选择文件', self.browse).pack(side='right')
        self.label(row, self.name, 10).pack(side='left')
        self.label(card, self.info, 9, MUTED).pack(anchor='w', pady=(5, 0))
        self.describe()

        card = self.card(host)
        self.label(card, '目标设备', 11, INK, True).pack(anchor='w')
        row = tk.Frame(card, bg=WHITE)
        row.pack(fill='x', pady=(6, 0))
        self.button(row, '刷新设备', self.scan).pack(side='right')
        self.device = ttk.Combobox(row, textvariable=self.selected, state='readonly',
                                   values=list(self.choices), font=(FONT, 10))
        self.device.pack(side='left', fill='x', expand=True, padx=(0, 12), ipady=4)
        self.device.bind('<<ComboboxSelected>>', self.device_hint)
        self.label(card, self.hint, 9, MUTED).pack(anchor='w', pady=(6, 0))

        card = self.card(host, expand=True)
        row = tk.Frame(card, bg=WHITE)
        row.pack(fill='x')
        self.label(row, self.message, 11, TEAL, True).pack(side='left')
        link = self.label(row, '保存日志', 10, TEAL)
        link.pack(side='right')
        link.configure(cursor='hand2')
        link.bind('<Button-1>', self.save_log)
        self.progress = ttk.Progressbar(card, mode='determinate')
        self.progress.pack(fill='x', pady=(9, 8))
        box = tk.Frame(card, bg=WHITE)
        box.pack(fill='both', expand=True)
        scroll = ttk.Scrollbar(box)
        scroll.pack(side='right', fill='y')
        self.log = tk.Text(box, wrap='word', height=5, font=(FONT, 10), padx=10, pady=6,
                           bg='#f6f9fb', fg=INK, relief='flat', state='disabled',
                           yscrollcommand=scroll.set)
        self.log.pack(fill='both', expand=True)
        scroll.configure(command=self.log.yview)
        self.write('自动识别会根据板上系统选择升级方式。已进入 FEL 时，请选择按键模式。')
        self.label(host, '整盘烧录会清空目标板 eMMC，请先备份数据并拔出 TF 卡。', 10,
                   '#994718', True).pack(anchor='w', pady=(0, 9))
        row = tk.Frame(host, bg=PALE)
        row.pack(fill='x')
        self.button(row, '离线检查镜像', lambda: self.start('check')).pack(side='left')
        self.button(row, '设备预检', lambda: self.start('dry')).pack(side='left', padx=10)
        self.button(row, '检查并烧录…', lambda: self.start('flash'), True).pack(side='right')
        self.stop_wait = tk.Button(row, text='取消等待', font=(FONT, 10), command=self.cancel.set)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(80, self.pump)

    @staticmethod
    def label(parent, content, size=10, color=INK, bold=False):
        key = 'textvariable' if isinstance(content, tk.Variable) else 'text'
        return tk.Label(parent, **{key: content}, anchor='w', bg=parent.cget('bg'),
                        fg=color, font=(FONT, size, 'bold' if bold else 'normal'))

    @staticmethod
    def card(parent, expand=False):
        frame = tk.Frame(parent, bg=WHITE, padx=16, pady=11, highlightbackground=LINE,
                         highlightthickness=1)
        frame.pack(fill='both' if expand else 'x', expand=expand, pady=(0, 12))
        return frame

    def button(self, parent, text, command, primary=False):
        b = tk.Button(parent, text=text, font=(FONT, 10, 'bold'), bg=TEAL if primary else '#dfeaf0',
                      fg=WHITE if primary else INK, padx=15, pady=6, bd=0, cursor='hand2',
                      activebackground='#bddedb', activeforeground=INK, command=command)
        self.controls.append(b)
        return b

    def describe(self):
        try:
            _, m = metadata(self.image)
            self.name.set(m['raw_image'])
            self.info.set('   ·   '.join([m.get('version', 'K2B'), 'SDK ' + m.get('sdk_ref', '待核实'),
                                         f"{m['bytes']/2**30:.2f} GiB", 'SHA-256  ' + m['sha256'][:16] + '…']))
        except flash.ERRORS as exc:
            self.name.set('请选择镜像或 h618-single-flash.json')
            self.info.set(str(exc)[:75])

    def write(self, msg):
        self.log.config(state='normal')
        self.log.insert('end', time.strftime('%H:%M:%S  ') + msg + '\n')
        self.log.see('end')
        self.log.config(state='disabled')

    def save_log(self, _event):
        path = filedialog.asksaveasfilename(defaultextension='.log', initialfile='k2b-flash.log')
        if path:
            Path(path).write_text(self.log.get('1.0', 'end'), encoding='utf-8')

    def browse(self):
        file = filedialog.askopenfilename(initialdir=self.image.parent,
            filetypes=[('采集镜像和清单', '*.img *.img.zst *.json')])
        if file:
            self.image = Path(file)
            self.describe()
            self.message.set('已更换镜像，请重新检查')
            self.progress['value'] = 0

    def device_hint(self, *_):
        if self.selected.get() == MANUAL:
            self.hint.set('只连接一块 K2B，全程保持原 USB 口。按住 FEL 再短按 RESET，约 10 秒后松开。')
        else:
            self.hint.set('Ubuntu 走内存救援。Android 会先尝试软件重启，必要时提示按键。')

    def scan(self):
        def task():
            found = adb_devices()
            devices = allwinner()
            return {'devices': found, 'fel': devices}
        self.launch(task, '扫描设备')

    def start(self, action):
        value = self.choices[self.selected.get()]
        if action == 'check':
            argv = ['check']
        elif self.selected.get() == MANUAL:
            argv = ['flash-fel', 'auto']
        else:
            argv = (['--serial', value] if value else []) + ['flash']
        argv.append(str(self.image))
        if action == 'dry':
            argv.append('--dry-run')
        args = flash.parser().parse_args(argv)
        self.launch(lambda: flash.execute(args, self.notify, self.confirm, self.cancel.is_set), '正在校验')

    def notify(self, text):
        self.events.put(('log', text))

    def confirm(self, prompt):
        result = queue.Queue()
        self.events.put(('confirm', (prompt, result)))
        return result.get()

    def launch(self, task, title):
        if self.busy:
            return
        self.cancel.clear()
        self.busy = True
        for control in self.controls:
            control.config(state='disabled')
        self.device.config(state='disabled')
        self.message.set(title)
        self.progress.config(mode='indeterminate', value=0)
        self.progress.start(16)

        def worker():
            try:
                self.events.put(('ok', task()))
            except Exception as exc:
                self.events.put(('error', str(exc)))
        threading.Thread(target=worker, daemon=False).start()

    def complete(self, event, data):
        self.busy = False
        self.stop_wait.pack_forget()
        for control in self.controls:
            control.config(state='normal')
        self.device.config(state='readonly')
        self.progress.stop()
        self.progress.config(mode='determinate', value=0)
        if event == 'error':
            self.message.set('已取消' if data.startswith('用户取消') else '操作未完成')
            self.write(data)
            return
        if 'devices' in data:
            devices = data['devices']
            self.choices = {AUTO: None, MANUAL: 'auto'}
            for serial, port in devices.items():
                label = f'ADB    {serial}    {port or ""}'
                self.choices[label] = serial
            self.device.config(values=list(self.choices))
            self.selected.set(AUTO)
            self.hint.set(f"发现 {len(devices)} 台 ADB 设备，{len(data['fel'])} 个全志 USB 接口。多板时请选择序列号。")
            self.message.set('扫描完成')
            self.write(self.hint.get())
            return
        self.progress['value'] = 100
        if 'boot' in data:
            self.message.set('已完成烧录和开机验收')
        elif 'plan' in data:
            self.message.set('设备预检通过，未写盘')
        else:
            self.message.set('镜像与引导校验通过，未写盘')
        if 'boot' in data:
            b = data['boot']
            detail = f"{b['serial']}   {b['service_version']}   SDK {b['sdk']}   根分区 {b['root_gib']} GiB"
            if b.get('windows_usb_location'):
                detail += '\n已核对 USB 物理端口  ' + b['windows_usb_location']
            if b.get('network_profile'):
                detail += '\n网络管理和系统 DNS 正常，热点服务自启已关闭'
        elif 'plan' in data:
            detail = data['plan']
        else:
            detail = f"{data['raw']}\nSHA-256  {data['sha256']}\n引导包 {data['boot_bytes']:,} 字节，逻辑偏移 {data['logic_offset']} 扇区"
        self.write(self.message.get() + '\n' + detail)

    def pump(self):
        while not self.events.empty():
            event, data = self.events.get()
            if event == 'confirm':
                self.stop_wait.pack_forget()
                prompt, answer = data
                answer.put(messagebox.askokcancel('确认清空 eMMC', prompt,
                                                  icon='warning', default='cancel', parent=self.root))
            elif event == 'log':
                if '等待 USB 稳定握手' in data or '正在请求 Android' in data or '等待 FEL 握手' in data:
                    self.stop_wait.pack(side='right', padx=10)
                elif '开始整盘写入' in data:
                    self.stop_wait.pack_forget()
                match = re.fullmatch(r'传输压缩镜像 (\d+)%', data)
                if match:
                    self.progress.stop()
                    self.progress.config(mode='determinate', value=int(match[1]))
                    self.message.set(data)
                    if int(match[1]) % 10:
                        continue
                else:
                    if str(self.progress['mode']) == 'determinate':
                        self.progress.config(mode='indeterminate')
                        self.progress.start(16)
                    if re.search(r'[\u4e00-\u9fff]', data):
                        self.message.set(data if len(data) <= 38 else data[:37] + '…')
                    else:
                        self.message.set('正在执行底层写入，请查看日志')
                self.write(data)
            else:
                self.complete(event, data)
        self.root.after(80, self.pump)

    def close(self):
        if self.busy:
            messagebox.showwarning('正在执行', '请等待本次操作结束，写入时不要断电。')
        else:
            self.root.destroy()


if __name__ == '__main__':
    window = tk.Tk()
    Window(window)
    window.mainloop()
