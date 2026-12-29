#!/usr/bin/env python3
"""STOUCH-H618 native Tk GUI flasher (Windows / Ubuntu, shares all checks with CLI)."""
from __future__ import annotations

from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import flash_stouch_h618 as flash
from stouch_image import WINDOWS, default_manifest, load_manifest
from stouch_usb import adb_devices, allwinner_usb

INK, MUTED, WHITE = '#13263b', '#52667b', '#ffffff'
TEAL, PALE, LINE = '#006b63', '#eef3f7', '#d1dde6'
WARN = '#9a4316'
FONT = 'Microsoft YaHei UI' if WINDOWS else 'Noto Sans CJK SC'

AUTO_ADB = '自动连接（正常开机的板子，插线即可）'
MANUAL_FEL = '强制烧录模式（新板首刷 / 无法开机救砖，需按键）'
PROGRESS_RE = re.compile(r'^(正在校验压缩包|正在校验镜像|正在写入 eMMC)\s+(\d{1,3})%(.*)$')


class FlasherApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title('STOUCH-H618 固件烧录工具')
        root.geometry('880x740')
        root.minsize(800, 680)
        root.configure(bg=PALE)

        self.busy = False
        self.cancel = threading.Event()
        self.events: queue.Queue = queue.Queue()
        self.controls: list[tk.Widget] = []
        self.choices: dict[str, str | None] = {AUTO_ADB: None, MANUAL_FEL: 'auto'}
        self.selected = tk.StringVar(value=AUTO_ADB)
        self.flash_mode = tk.StringVar(value='full_erase')
        self.image = default_manifest()

        self.name_var = tk.StringVar()
        self.info_var = tk.StringVar()
        self.status_var = tk.StringVar(value='准备就绪')
        self.percent_var = tk.StringVar(value='0%')
        self.elapsed_var = tk.StringVar(value='')
        self.hint_var = tk.StringVar(value='插上 USB 数据线后点击「刷新设备」，确认无误后点击右下角「开始一键烧录」。')
        self.started_at = 0.0
        self.last_logged_pct = -1
        self.last_stage = ''

        # Header
        head = tk.Frame(root, bg=INK, padx=26, pady=14)
        head.pack(fill='x')
        self._label(head, 'STOUCH-H618 固件烧录工具', 16, WHITE, True).pack(side='left')
        self._label(head, 'STOUCH-H618 自研板专用  ·  防误刷 K2B', 10, '#b9d8de').pack(side='right')

        body = tk.Frame(root, bg=PALE, padx=22, pady=16)
        body.pack(fill='both', expand=True)

        # Card 1: Firmware
        card1 = self._card(body)
        self._label(card1, '1. 固件文件', 11, INK, True).pack(anchor='w')
        row1 = tk.Frame(card1, bg=WHITE)
        row1.pack(fill='x', pady=(5, 0))
        self._button(row1, '更换固件', self.browse).pack(side='right')
        self._label(row1, self.name_var, 10).pack(side='left')
        self._label(card1, self.info_var, 9, MUTED).pack(anchor='w', pady=(4, 0))
        self.describe_image()

        # Card 2: Target device & flash mode
        card2 = self._card(body)
        self._label(card2, '2. 连接设备与烧录方式', 11, INK, True).pack(anchor='w')
        row2 = tk.Frame(card2, bg=WHITE)
        row2.pack(fill='x', pady=(6, 0))
        self._button(row2, '刷新设备', self.scan).pack(side='right')
        self.device_box = ttk.Combobox(
            row2, textvariable=self.selected, state='readonly',
            values=list(self.choices), font=(FONT, 10),
        )
        self.device_box.pack(side='left', fill='x', expand=True, padx=(0, 12), ipady=4)
        self.device_box.bind('<<ComboboxSelected>>', self.update_hint)

        mode_row = tk.Frame(card2, bg=WHITE)
        mode_row.pack(fill='x', pady=(8, 0))
        self._label(mode_row, '烧录方式：', 10, INK, True).pack(side='left')
        rb1 = tk.Radiobutton(
            mode_row, text='完全重装（清空板内数据，推荐新板/救砖）', variable=self.flash_mode,
            value='full_erase', bg=WHITE, fg=INK, font=(FONT, 10), activebackground=WHITE,
        )
        rb2 = tk.Radiobutton(
            mode_row, text='保留数据升级（仅更新系统镜像，保留板内用户数据）', variable=self.flash_mode,
            value='keep_data', bg=WHITE, fg=INK, font=(FONT, 10), activebackground=WHITE,
        )
        rb1.pack(side='left', padx=(4, 18))
        rb2.pack(side='left')
        self.controls.extend([rb1, rb2])
        self._label(card2, self.hint_var, 9, MUTED).pack(anchor='w', pady=(5, 0))

        # Card 3: Progress & Log
        card3 = self._card(body, expand=True)
        row3 = tk.Frame(card3, bg=WHITE)
        row3.pack(fill='x')
        self._label(row3, self.status_var, 11, TEAL, True).pack(side='left')
        save_lbl = self._label(row3, '导出日志', 10, TEAL)
        save_lbl.pack(side='right')
        save_lbl.configure(cursor='hand2')
        save_lbl.bind('<Button-1>', self.save_log)
        self._label(row3, self.percent_var, 13, TEAL, True).pack(side='right', padx=(0, 14))
        self._label(row3, self.elapsed_var, 10, MUTED).pack(side='right', padx=(0, 12))

        style = ttk.Style()
        if 'clam' in style.theme_names():
            style.theme_use('clam')
        style.configure(
            'Stouch.Horizontal.TProgressbar',
            thickness=10, borderwidth=0,
            bordercolor='#e2ecf1', troughcolor='#e2ecf1',
            background=TEAL, lightcolor=TEAL, darkcolor=TEAL,
        )
        self.progress = ttk.Progressbar(
            card3, style='Stouch.Horizontal.TProgressbar', mode='determinate', maximum=100,
        )
        self.progress.pack(fill='x', pady=(8, 8))

        log_box = tk.Frame(card3, bg=WHITE)
        log_box.pack(fill='both', expand=True)
        scroll = ttk.Scrollbar(log_box)
        scroll.pack(side='right', fill='y')
        self.log = tk.Text(
            log_box, wrap='word', height=8, font=(FONT, 10), padx=10, pady=6,
            bg='#f6f9fb', fg=INK, relief='flat', state='disabled',
            yscrollcommand=scroll.set,
        )
        self.log.pack(fill='both', expand=True)
        scroll.configure(command=self.log.yview)

        self.write('本工具专用于 STOUCH-H618 自研板，插线后会自动识别板型，防止误刷旧款 K2B。')
        self._label(
            body,
            '提醒：仅限 STOUCH-H618 自研板使用（勿刷旧款 K2B）；烧录过程中请勿拔线或断电，建议先拔出 TF 卡。',
            10, WARN, True,
        ).pack(anchor='w', pady=(0, 9))

        btn_row = tk.Frame(body, bg=PALE)
        btn_row.pack(fill='x')
        self._button(btn_row, '检查固件文件', lambda: self.start('check')).pack(side='left')
        self._button(btn_row, '检测设备连接', lambda: self.start('dry')).pack(side='left', padx=10)
        self._button(btn_row, '开始一键烧录', lambda: self.start('flash'), primary=True).pack(side='right')
        self.stop_btn = tk.Button(btn_row, text='取消等待', font=(FONT, 10), command=self.cancel.set)

        root.protocol('WM_DELETE_WINDOW', self.on_close)
        root.after(80, self.pump)

    @staticmethod
    def _label(parent, content, size=10, color=INK, bold=False):
        key = 'textvariable' if isinstance(content, tk.Variable) else 'text'
        return tk.Label(
            parent, **{key: content}, anchor='w', bg=parent.cget('bg'),
            fg=color, font=(FONT, size, 'bold' if bold else 'normal'),
        )

    @staticmethod
    def _card(parent, expand=False):
        frame = tk.Frame(parent, bg=WHITE, padx=16, pady=11, highlightbackground=LINE, highlightthickness=1)
        frame.pack(fill='both' if expand else 'x', expand=expand, pady=(0, 12))
        return frame

    def _button(self, parent, text, command, primary=False):
        b = tk.Button(
            parent, text=text, font=(FONT, 10, 'bold'),
            bg=TEAL if primary else '#dce8ef',
            fg=WHITE if primary else INK,
            padx=15, pady=6, bd=0, cursor='hand2',
            activebackground='#badad6', activeforeground=INK,
            command=command,
        )
        self.controls.append(b)
        return b

    def describe_image(self):
        try:
            img_path, meta = load_manifest(self.image)
            self.name_var.set(img_path.name)
            size_str = ''
            if img_path.name.endswith('.zst') and meta.get('compressed_bytes'):
                size_str = f"压缩包 {meta['compressed_bytes'] / 2**20:.0f} MiB（解压后 {meta['bytes'] / 2**30:.2f} GiB）"
            elif meta.get('bytes'):
                size_str = f"{meta['bytes'] / 2**30:.2f} GiB"
            parts = [
                meta.get('version') or 'STOUCH-H618',
                f"SDK {meta['sdk_version']}" if meta.get('sdk_version') else 'SDK 待核验',
                size_str,
                f"SHA-256 {meta['sha256'][:16]}…" if meta.get('sha256') else '',
            ]
            self.info_var.set('   ·   '.join(p for p in parts if p))
        except flash.ERRORS as exc:
            self.name_var.set('请选择 manifest.json 或 STOUCH-H618-*.img(.zst)')
            self.info_var.set(str(exc)[:80])

    def write(self, msg: str):
        self.log.config(state='normal')
        self.log.insert('end', time.strftime('%H:%M:%S  ') + msg + '\n')
        self.log.see('end')
        self.log.config(state='disabled')

    def save_log(self, _event=None):
        path = filedialog.asksaveasfilename(defaultextension='.log', initialfile='stouch-h618-flash.log')
        if path:
            Path(path).write_text(self.log.get('1.0', 'end'), encoding='utf-8')

    def browse(self):
        initial = self.image.parent if self.image.parent.is_dir() else Path.cwd()
        chosen = filedialog.askopenfilename(
            initialdir=initial,
            filetypes=[('STOUCH-H618 固件和清单', '*.json *.img *.img.zst'), ('所有文件', '*.*')],
        )
        if chosen:
            self.image = Path(chosen)
            self.describe_image()
            self.status_var.set('已切换固件，请先校验')
            self.percent_var.set('0%')
            self.progress['value'] = 0

    def update_hint(self, *_):
        if self.selected.get() == MANUAL_FEL:
            self.hint_var.set('仅连接一块 STOUCH-H618：先按住板上 FEL 键不放，再短按一下 RESET 键，等待识别后松开。')
        else:
            self.hint_var.set('适用于能正常开机的板子：自动校验型号（防止误刷 K2B），无需按键自动完成烧录和开机自检。')

    def scan(self):
        def task():
            return {'adb': adb_devices(), 'fel': allwinner_usb()}
        self.launch(task, '正在扫描 USB 设备…')

    def start(self, action: str):
        val = self.choices.get(self.selected.get())
        if action == 'check':
            argv = ['check', str(self.image)]
        elif self.selected.get() == MANUAL_FEL:
            argv = ['flash-fel', 'auto', str(self.image), '--mode', self.flash_mode.get()]
            if action == 'dry':
                argv.append('--dry-run')
        else:
            argv = (['--serial', val] if val else []) + ['flash', str(self.image), '--mode', self.flash_mode.get()]
            if action == 'dry':
                argv.append('--dry-run')
        args = flash.parser().parse_args(argv)
        self.launch(lambda: flash.execute(args, self.notify, self.confirm, self.cancel.is_set), '正在执行…')

    def notify(self, text: str):
        self.events.put(('log', text))

    def confirm(self, prompt: str) -> bool:
        q: queue.Queue = queue.Queue()
        self.events.put(('confirm', (prompt, q)))
        return bool(q.get())

    def launch(self, task, title: str):
        if self.busy:
            return
        self.cancel.clear()
        self.busy = True
        self.started_at = time.monotonic()
        self.elapsed_var.set('00:00')
        self.last_logged_pct = -1
        self.last_stage = ''
        for c in self.controls:
            c.config(state='disabled')
        self.device_box.config(state='disabled')
        self.status_var.set(title)
        self.percent_var.set('…')
        self.progress.config(mode='indeterminate', value=0)
        self.progress.start(16)

        def worker():
            try:
                self.events.put(('ok', task()))
            except Exception as exc:
                self.events.put(('error', str(exc)))

        threading.Thread(target=worker, daemon=False).start()

    def finish(self, kind: str, data):
        self.busy = False
        self.stop_btn.pack_forget()
        for c in self.controls:
            c.config(state='normal')
        self.device_box.config(state='readonly')
        self.progress.stop()
        self.progress.config(mode='determinate', value=0)

        if kind == 'error':
            self.status_var.set('已取消' if str(data).startswith('用户取消') else '操作失败')
            self.percent_var.set('—')
            self.write(str(data))
            return

        if isinstance(data, dict) and 'adb' in data and 'fel' in data:
            adbs = data['adb']
            fels = data['fel']
            self.choices = {AUTO_ADB: None, MANUAL_FEL: 'auto'}
            for serial, port in adbs.items():
                self.choices[f'ADB    {serial}    {port or ""}'] = serial
            self.device_box.config(values=list(self.choices))
            self.selected.set(AUTO_ADB)
            msg = f'扫描完成：发现 {len(adbs)} 台 ADB 设备，{len(fels)} 个全志 FEL 接口。'
            self.hint_var.set(msg)
            self.status_var.set('扫描完成')
            self.percent_var.set('就绪')
            self.write(msg)
            return

        self.progress['value'] = 100
        self.percent_var.set('100%')
        self.status_var.set('完成')
        if isinstance(data, dict) and data.get('boot'):
            b = data['boot']
            self.write(
                f'全部完成！版本={b.get("version")} SDK={b.get("sdk_version")} '
                f'BLE={b.get("ble_name")} CedarVE=OK 根分区={b.get("root_gib")} GiB'
            )

    def pump(self):
        if self.busy and self.started_at:
            secs = int(time.monotonic() - self.started_at)
            self.elapsed_var.set(f'{secs // 60:02d}:{secs % 60:02d}')
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'log':
                text = str(data)
                if '等待' in text and 'FEL' in text and not self.stop_btn.winfo_ismapped():
                    self.stop_btn.pack(side='right', padx=(0, 10))
                elif '正在写入 eMMC' in text and self.stop_btn.winfo_ismapped():
                    self.stop_btn.pack_forget()
                m = PROGRESS_RE.match(text)
                if m:
                    stage, pct_s, extra = m.group(1), m.group(2), m.group(3)
                    pct = int(pct_s)
                    self.progress.stop()
                    self.progress.config(mode='determinate', value=pct)
                    self.percent_var.set(f'{pct}%')
                    self.status_var.set(f'{stage}{extra}')
                    if stage != self.last_stage or pct in (0, 100) or pct - self.last_logged_pct >= 10:
                        self.last_stage = stage
                        self.last_logged_pct = pct
                        self.write(text)
                else:
                    self.status_var.set(text[:64])
                    self.write(text)
            elif kind == 'confirm':
                prompt, q = data
                q.put(messagebox.askyesno('确认烧录 STOUCH-H618', prompt, parent=self.root))
            else:
                self.finish(kind, data)
        self.root.after(80, self.pump)

    def on_close(self):
        if self.busy and not messagebox.askyesno('正在操作', '烧录或检查尚未结束，确认强行关闭窗口？', parent=self.root):
            return
        self.cancel.set()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    FlasherApp(root)
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
