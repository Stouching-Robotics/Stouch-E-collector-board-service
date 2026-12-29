#!/usr/bin/env python3
"""
SD/TF Card Health, Write-Speed & Freeze GUI Tester (Windows + Linux).

Zero third-party dependencies (Python standard library + tkinter).
Bypasses OS page cache on both platforms to expose real NAND speed and
periodic write freezes (4~6s stalls hidden by buffered copy/bench tools):
  - Windows: Win32 CreateFileW + FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH
  - Linux:   os.O_DIRECT + 4096-byte aligned mmap buffer

Usage:
  GUI mode: python3 sd_card_tester.py
  CLI mode: python3 sd_card_tester.py --cli /media/lyldev/1EED-FFE4 --size-mb 200
"""
from __future__ import annotations

import argparse
import csv
import ctypes
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import html
import io
import mmap
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time

APP_TITLE = "SD/TF 卡健康与假死检测工具 v1.0"
BLOCK_BYTES = 1024 * 1024  # 1 MiB per direct chunk
SMALL_BLK_BYTES = 64 * 1024


# ============================================================================
# Platform Direct I/O Abstraction (Windows Win32 NO_BUFFERING / Linux O_DIRECT)
# ============================================================================

class DirectBlockFile:
    """Page-aligned unbuffered file writer/reader bypassing OS write cache."""

    def __init__(self, path: Path, mode: str, block_size: int) -> None:
        self.path = path
        self.mode = mode  # "w" or "r"
        self.block_size = block_size
        self.is_win = sys.platform == "win32"
        self.used_direct = True

        self._fd: int = -1
        self._fio: io.FileIO | None = None
        self._mmap: mmap.mmap | None = None
        self._win_handle: int = 0
        self._win_buf: int = 0
        self._k32 = None

        if self.is_win:
            self._open_windows()
        else:
            self._open_posix()

    def _open_windows(self) -> None:
        k32 = ctypes.windll.kernel32
        self._k32 = k32
        k32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.WriteFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        k32.WriteFile.restype = ctypes.c_int
        k32.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ]
        k32.ReadFile.restype = ctypes.c_int
        k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        k32.FlushFileBuffers.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32]
        k32.VirtualAlloc.restype = ctypes.c_void_p
        k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
        k32.VirtualFree.restype = ctypes.c_int

        GENERIC_WRITE = 0x40000000
        GENERIC_READ = 0x80000000
        CREATE_ALWAYS = 2
        OPEN_EXISTING = 3
        FILE_FLAG_NO_BUFFERING = 0x20000000
        FILE_FLAG_WRITE_THROUGH = 0x80000000
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        MEM_COMMIT_RESERVE = 0x3000
        PAGE_READWRITE = 0x04

        access = GENERIC_WRITE if self.mode == "w" else GENERIC_READ
        disp = CREATE_ALWAYS if self.mode == "w" else OPEN_EXISTING
        flags = FILE_FLAG_NO_BUFFERING | (FILE_FLAG_WRITE_THROUGH if self.mode == "w" else 0)

        h = k32.CreateFileW(str(self.path), access, 0, None, disp, flags, None)
        if not h or h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            raise OSError(f"CreateFileW failed for {self.path} (winerr={err})")
        self._win_handle = h

        buf = k32.VirtualAlloc(None, self.block_size, MEM_COMMIT_RESERVE, PAGE_READWRITE)
        if not buf:
            k32.CloseHandle(h)
            self._win_handle = 0
            raise MemoryError("VirtualAlloc failed")
        self._win_buf = buf

    def _open_posix(self) -> None:
        o_direct = getattr(os, "O_DIRECT", 0)
        if self.mode == "w":
            flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | o_direct
            try:
                self._fd = os.open(str(self.path), flags, 0o644)
            except OSError:
                self.used_direct = False
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_SYNC, 0o644)
        else:
            flags = os.O_RDONLY | o_direct
            try:
                self._fd = os.open(str(self.path), flags)
            except OSError:
                self.used_direct = False
                self._fd = os.open(str(self.path), os.O_RDONLY)
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(self._fd, 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
            self._fio = io.FileIO(self._fd, mode="rb", closefd=False)
        self._mmap = mmap.mmap(-1, self.block_size)

    def write_block(self, data: bytes) -> None:
        if len(data) != self.block_size:
            raise ValueError(f"Expected {self.block_size} bytes, got {len(data)}")
        if self.is_win:
            ctypes.memmove(self._win_buf, data, self.block_size)
            written = ctypes.c_uint32(0)
            ok = self._k32.WriteFile(self._win_handle, self._win_buf, self.block_size, ctypes.byref(written), None)
            if not ok or written.value != self.block_size:
                raise OSError(f"WriteFile failed (written={written.value})")
        else:
            assert self._mmap is not None
            self._mmap.seek(0)
            self._mmap.write(data)
            view = memoryview(self._mmap)
            total = 0
            while total < self.block_size:
                n = os.write(self._fd, view[total:])
                if n <= 0:
                    raise OSError("Short write on direct file")
                total += n

    def read_block(self) -> bytes:
        if self.is_win:
            got = ctypes.c_uint32(0)
            ok = self._k32.ReadFile(self._win_handle, self._win_buf, self.block_size, ctypes.byref(got), None)
            if not ok or got.value != self.block_size:
                raise OSError(f"ReadFile failed (read={got.value})")
            return ctypes.string_at(self._win_buf, self.block_size)
        else:
            assert self._mmap is not None and self._fio is not None
            view = memoryview(self._mmap)
            total = 0
            while total < self.block_size:
                n = self._fio.readinto(view[total:])
                if not n:
                    raise OSError(f"Short read ({total}/{self.block_size})")
                total += n
            return bytes(view)

    def flush(self) -> None:
        if self.is_win:
            if self._win_handle:
                self._k32.FlushFileBuffers(self._win_handle)
        elif self._fd >= 0:
            os.fsync(self._fd)

    def close(self) -> None:
        if self.is_win:
            if self._win_buf:
                self._k32.VirtualFree(self._win_buf, 0, 0x8000)
                self._win_buf = 0
            if self._win_handle:
                self._k32.CloseHandle(self._win_handle)
                self._win_handle = 0
        else:
            if self._fio is not None:
                self._fio.close()
                self._fio = None
            if self._mmap is not None:
                self._mmap.close()
                self._mmap = None
            if self._fd >= 0:
                os.close(self._fd)
                self._fd = -1

    def __enter__(self) -> "DirectBlockFile":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


# ============================================================================
# Drive / Mount Discovery
# ============================================================================

@dataclass
class DriveEntry:
    path: str
    display: str
    device: str = ""
    fs_type: str = ""
    total_gb: float = 0.0
    free_gb: float = 0.0
    removable: bool = False
    align_warn: str = ""


def discover_drives() -> list[DriveEntry]:
    entries: list[DriveEntry] = []
    if sys.platform == "win32":
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        for i in range(26):
            if not (mask & (1 << i)):
                continue
            letter = f"{chr(65 + i)}:\\"
            dtype = k32.GetDriveTypeW(letter)
            # 2 = DRIVE_REMOVABLE, 3 = DRIVE_FIXED
            if dtype not in (2, 3):
                continue
            if dtype == 3 and letter.upper().startswith("C:"):
                continue  # Don't list C:\ by default to avoid accidental OS drive test
            vol_buf = ctypes.create_unicode_buffer(256)
            fs_buf = ctypes.create_unicode_buffer(64)
            k32.GetVolumeInformationW(letter, vol_buf, 256, None, None, None, fs_buf, 64)
            try:
                usage = shutil.disk_usage(letter)
                total_gb = usage.total / (1024 ** 3)
                free_gb = usage.free / (1024 ** 3)
            except OSError:
                continue
            tag = "[可移动盘]" if dtype == 2 else "[本地盘]"
            label = vol_buf.value or "未命名"
            fs = fs_buf.value or "?"
            entries.append(DriveEntry(
                path=letter,
                display=f"{tag} {letter} ({label}, {fs}, 可用 {free_gb:.1f}/{total_gb:.1f} GB)",
                device=letter,
                fs_type=fs,
                total_gb=total_gb,
                free_gb=free_gb,
                removable=(dtype == 2),
            ))
        entries.sort(key=lambda e: (not e.removable, e.path))
    else:
        try:
            with open("/proc/mounts", "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            lines = []
        seen: set[str] = set()
        for line in lines:
            parts = line.split()
            if len(parts) < 3:
                continue
            dev, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
            if not dev.startswith("/dev/") or mnt in seen:
                continue
            if not (mnt.startswith("/media/") or mnt.startswith("/run/media/") or mnt.startswith("/mnt/")):
                continue
            seen.add(mnt)
            try:
                usage = shutil.disk_usage(mnt)
                total_gb = usage.total / (1024 ** 3)
                free_gb = usage.free / (1024 ** 3)
            except OSError:
                continue
            align_warn = _check_linux_alignment(dev)
            entries.append(DriveEntry(
                path=mnt,
                display=f"[外置/卡槽] {mnt} ({Path(dev).name}, {fstype}, 可用 {free_gb:.1f}/{total_gb:.1f} GB)",
                device=dev,
                fs_type=fstype,
                total_gb=total_gb,
                free_gb=free_gb,
                removable=True,
                align_warn=align_warn,
            ))
    return entries


def _check_linux_alignment(dev_path: str) -> str:
    if sys.platform == "win32":
        return ""
    part = Path(dev_path).name
    if part.startswith("mmcblk") and "p" in part:
        disk = part.split("p")[0]
    else:
        disk = part.rstrip("0123456789")
    start_file = Path(f"/sys/block/{disk}/{part}/start")
    try:
        start_sec = int(start_file.read_text().strip())
        if start_sec > 0 and (start_sec % 8192) != 0:
            return f"分区起始扇区 {start_sec}s ({start_sec // 2} KiB) 未对齐 4 MiB"
    except OSError:
        pass
    return ""


# ============================================================================
# Core Benchmark Runner (Pure Logic, UI-Agnostic)
# ============================================================================

@dataclass
class TestParams:
    target_dir: str
    size_mb: int = 200
    stall_ms: float = 200.0
    freeze_ms: float = 1000.0
    min_write_mbps: float = 15.0
    run_read_verify: bool = True
    run_small_sync: bool = False


@dataclass
class TestReport:
    params: TestParams
    started_at: str = ""
    finished_at: str = ""
    used_direct: bool = True
    align_warn: str = ""
    chunk_ms: list[float] = field(default_factory=list)
    chunk_mbps: list[float] = field(default_factory=list)
    stall_events: list[tuple[int, float]] = field(default_factory=list)
    freeze_events: list[tuple[int, float]] = field(default_factory=list)
    avg_write_mbps: float = 0.0
    p50_write_mbps: float = 0.0
    min_ms: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    max_ms: float = 0.0
    freeze_total_s: float = 0.0
    freeze_period_mb: float = 0.0
    read_mbps: float | None = None
    verify_ok: bool | None = None
    small_avg_mbps: float | None = None
    small_max_ms: float | None = None
    small_stalls: int = 0
    small_freezes: int = 0
    verdict: str = "IDLE"  # PASS / WARN / FAIL / CANCELLED / ERROR
    reasons: list[str] = field(default_factory=list)
    error_msg: str = ""


def run_sd_test(
    params: TestParams,
    stop_event: threading.Event,
    on_event,
) -> TestReport:
    """Execute unbuffered write + optional cold read & small sync tests."""
    report = TestReport(params=params, started_at=dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    target = Path(params.target_dir)

    if not target.is_dir():
        report.verdict = "ERROR"
        report.error_msg = f"目标目录不存在或不可访问: {target}"
        return report

    try:
        free_mb = shutil.disk_usage(str(target)).free / (1024 * 1024)
    except OSError as exc:
        report.verdict = "ERROR"
        report.error_msg = f"无法读取磁盘空间: {exc}"
        return report

    if free_mb < params.size_mb + 64:
        report.verdict = "ERROR"
        report.error_msg = f"剩余空间不足（当前 {free_mb:.0f} MB，至少需要 {params.size_mb + 64} MB）"
        return report

    # Check Linux alignment if applicable
    for d in discover_drives():
        if os.path.normpath(d.path) == os.path.normpath(str(target)):
            report.align_warn = d.align_warn
            break

    tmp_dir = target / f".sd_card_tester_tmp_{os.getpid()}"
    seq_file = tmp_dir / "seq_direct_test.bin"
    small_file = tmp_dir / "small_sync_test.bin"

    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        on_event({"type": "log", "text": f"开始直写测试: {target} ({params.size_mb} MB, 1 MB 块, 绕过系统缓存)..."})
        if report.align_warn:
            on_event({"type": "log", "text": f"[提示] {report.align_warn}"})

        # Build incompressible base random block once (header modified per chunk)
        base_rand = bytearray(os.urandom(BLOCK_BYTES))
        write_sha = hashlib.sha256()

        freeze_cluster_pos: list[int] = []
        last_freeze_idx = -100

        t_all = time.monotonic()
        with DirectBlockFile(seq_file, "w", BLOCK_BYTES) as df:
            report.used_direct = df.used_direct
            if not df.used_direct:
                on_event({"type": "log", "text": "[提示] 当前文件系统不支持 O_DIRECT，已回退到 O_SYNC 同步写"})

            for i in range(params.size_mb):
                if stop_event.is_set():
                    report.verdict = "CANCELLED"
                    break
                # Stamp unique 16-byte chunk header so every block is distinct
                base_rand[0:8] = i.to_bytes(8, "little")
                base_rand[8:16] = (i ^ 0xA5A55A5A5A5A5A5A).to_bytes(8, "little")
                chunk_bytes = bytes(base_rand)
                if params.run_read_verify:
                    write_sha.update(chunk_bytes)

                s = time.monotonic()
                df.write_block(chunk_bytes)
                dt_ms = (time.monotonic() - s) * 1000.0
                mbps = 1000.0 / max(dt_ms, 0.05)

                report.chunk_ms.append(dt_ms)
                report.chunk_mbps.append(mbps)

                if dt_ms >= params.freeze_ms:
                    report.freeze_events.append((i + 1, dt_ms))
                    report.freeze_total_s += dt_ms / 1000.0
                    if i - last_freeze_idx > 3:
                        freeze_cluster_pos.append(i + 1)
                    last_freeze_idx = i
                    on_event({
                        "type": "log",
                        "text": f"[假死 FREEZE] 第 {i + 1} MB 耗时 {dt_ms:.1f} ms（瞬时 {mbps:.2f} MB/s）",
                        "level": "freeze",
                    })
                elif dt_ms >= params.stall_ms:
                    report.stall_events.append((i + 1, dt_ms))
                    on_event({
                        "type": "log",
                        "text": f"[卡顿 STALL ] 第 {i + 1} MB 耗时 {dt_ms:.1f} ms（瞬时 {mbps:.2f} MB/s）",
                        "level": "stall",
                    })

                elapsed_total = max(time.monotonic() - t_all, 1e-4)
                avg_so_far = (i + 1) / elapsed_total
                on_event({
                    "type": "chunk",
                    "idx": i + 1,
                    "total": params.size_mb,
                    "ms": dt_ms,
                    "mbps": mbps,
                    "avg_mbps": avg_so_far,
                    "stalls": len(report.stall_events),
                    "freezes": len(report.freeze_events),
                })
            df.flush()

        write_elapsed = max(time.monotonic() - t_all, 1e-4)
        n_done = len(report.chunk_ms)
        if n_done > 0:
            report.avg_write_mbps = n_done / write_elapsed
            sl = sorted(report.chunk_ms)
            report.min_ms = sl[0]
            report.p50_ms = sl[n_done // 2]
            report.p95_ms = sl[int((n_done - 1) * 0.95)]
            report.p99_ms = sl[int((n_done - 1) * 0.99)]
            report.max_ms = sl[-1]
            report.p50_write_mbps = 1000.0 / max(report.p50_ms, 0.05)

        if len(freeze_cluster_pos) >= 2:
            gaps = [freeze_cluster_pos[k] - freeze_cluster_pos[k - 1] for k in range(1, len(freeze_cluster_pos))]
            report.freeze_period_mb = sum(gaps) / len(gaps)

        # Optional Stage 2: Cold Read + SHA-256 Verification
        if params.run_read_verify and report.verdict != "CANCELLED" and n_done == params.size_mb:
            on_event({"type": "log", "text": f"开始冷读与 SHA-256 数据完整性校验 ({params.size_mb} MB)..."})
            read_sha = hashlib.sha256()
            tr0 = time.monotonic()
            r_done = 0
            with DirectBlockFile(seq_file, "r", BLOCK_BYTES) as rf:
                for i in range(params.size_mb):
                    if stop_event.is_set():
                        report.verdict = "CANCELLED"
                        break
                    blk = rf.read_block()
                    read_sha.update(blk)
                    r_done += 1
                    if r_done % 10 == 0 or r_done == params.size_mb:
                        on_event({
                            "type": "read_progress",
                            "done": r_done,
                            "total": params.size_mb,
                            "read_mbps": r_done / max(time.monotonic() - tr0, 1e-4),
                        })
            if report.verdict != "CANCELLED":
                tr = max(time.monotonic() - tr0, 1e-4)
                report.read_mbps = r_done / tr
                report.verify_ok = (r_done == params.size_mb and read_sha.hexdigest() == write_sha.hexdigest())
                on_event({
                    "type": "log",
                    "text": f"冷读完成: {report.read_mbps:.2f} MB/s | SHA-256 校验: {'通过 (一致)' if report.verify_ok else '失败 (数据损坏!)'}",
                    "level": "ok" if report.verify_ok else "freeze",
                })

        if seq_file.exists():
            seq_file.unlink()

        # Optional Stage 3: Small 64 KiB Sync Write Test
        if params.run_small_sync and report.verdict != "CANCELLED":
            ops = 64
            on_event({"type": "log", "text": f"开始小块同步刷盘测试 (64 KiB x {ops} 次 + fsync)..."})
            sbuf = bytearray(os.urandom(SMALL_BLK_BYTES))
            slats: list[float] = []
            ts0 = time.monotonic()
            with open(small_file, "wb") as sf:
                for i in range(ops):
                    if stop_event.is_set():
                        report.verdict = "CANCELLED"
                        break
                    sbuf[0:8] = i.to_bytes(8, "little")
                    t1 = time.monotonic()
                    sf.write(sbuf)
                    sf.flush()
                    os.fsync(sf.fileno())
                    dt_ms = (time.monotonic() - t1) * 1000.0
                    slats.append(dt_ms)
                    if dt_ms >= params.freeze_ms:
                        report.small_freezes += 1
                        on_event({"type": "log", "text": f"[小块假死] 第 {i + 1} 次 64K 刷盘耗时 {dt_ms:.1f} ms", "level": "freeze"})
                    elif dt_ms >= params.stall_ms:
                        report.small_stalls += 1
            if slats and report.verdict != "CANCELLED":
                ts = max(time.monotonic() - ts0, 1e-4)
                report.small_avg_mbps = (len(slats) * SMALL_BLK_BYTES / (1024 * 1024)) / ts
                report.small_max_ms = max(slats)
                on_event({
                    "type": "log",
                    "text": f"小块刷盘完成: 均速 {report.small_avg_mbps:.2f} MB/s, 最大延迟 {report.small_max_ms:.1f} ms, 卡顿 {report.small_stalls} 次, 假死 {report.small_freezes} 次",
                })

        if report.verdict != "CANCELLED":
            _evaluate_verdict(report)

    except Exception as exc:
        report.verdict = "ERROR"
        report.error_msg = str(exc)
        on_event({"type": "log", "text": f"[错误] 测试中断: {exc}", "level": "freeze"})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        report.finished_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    return report


def _evaluate_verdict(r: TestReport) -> None:
    fails: list[str] = []
    warns: list[str] = []

    if r.verify_ok is False:
        fails.append("数据完整性校验失败（写入与冷读 SHA-256 不一致，疑似坏卡或假容量扩容卡）")

    total_freezes = len(r.freeze_events) + r.small_freezes
    if total_freezes > 0:
        msg = f"检测到 {total_freezes} 次写入假死（>={r.params.freeze_ms:.0f} ms，最长单块 {r.max_ms:.0f} ms，累计假死 {r.freeze_total_s:.2f} s）"
        if r.freeze_period_mb > 0:
            msg += f"；常态写缓存 {r.p50_write_mbps:.1f} MB/s，约每 {r.freeze_period_mb:.0f} MB 假死一次（缓存耗尽/颗粒擦写卡死）"
        fails.append(msg)

    if r.avg_write_mbps < r.params.min_write_mbps:
        fails.append(f"平均持续写速 {r.avg_write_mbps:.2f} MB/s 低于合格阈值 {r.params.min_write_mbps:.1f} MB/s")

    total_stalls = len(r.stall_events) + r.small_stalls
    if total_stalls >= 5:
        warns.append(f"卡顿次数偏多（{total_stalls} 次 >={r.params.stall_ms:.0f} ms，最大延迟 {r.max_ms:.0f} ms）")
    elif total_stalls > 0:
        warns.append(f"出现 {total_stalls} 次轻微写卡顿（>={r.params.stall_ms:.0f} ms，最大延迟 {r.max_ms:.0f} ms）")

    if r.align_warn:
        warns.append(r.align_warn + "（建议按 4 MiB / 16 MiB 对齐重新格式化）")

    if fails:
        r.verdict = "FAIL"
        r.reasons = fails + warns
    elif warns:
        r.verdict = "WARN"
        r.reasons = warns
    else:
        r.verdict = "PASS"
        r.reasons = [f"持续写速 {r.avg_write_mbps:.2f} MB/s，无假死无明显卡顿，数据校验通过，适合连续录制。"]


# ============================================================================
# Report Export (TXT + CSV + Self-Contained HTML SVG)
# ============================================================================

def export_report_files(r: TestReport, out_dir: Path) -> tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    txt_path = out_dir / f"sd_test_{stamp}.txt"
    csv_path = out_dir / f"sd_test_{stamp}.csv"
    html_path = out_dir / f"sd_test_{stamp}.html"

    # 1. TXT summary
    lines = [
        f"=== {APP_TITLE} 测试报告 ===",
        f"测试时间: {r.started_at} ~ {r.finished_at}",
        f"目标路径: {r.params.target_dir}",
        f"测试规模: {len(r.chunk_ms)} / {r.params.size_mb} MB (1 MB 直写, direct={r.used_direct})",
        f"判定阈值: 合格写速 >= {r.params.min_write_mbps:.1f} MB/s | 卡顿 >= {r.params.stall_ms:.0f} ms | 假死 >= {r.params.freeze_ms:.0f} ms",
        "",
        f"综合结论: {r.verdict}",
        f"平均写速: {r.avg_write_mbps:.2f} MB/s  |  常态写速(P50): {r.p50_write_mbps:.2f} MB/s",
        f"写入延迟: min={r.min_ms:.1f} ms | p50={r.p50_ms:.1f} ms | p95={r.p95_ms:.1f} ms | p99={r.p99_ms:.1f} ms | max={r.max_ms:.1f} ms",
        f"卡顿次数: {len(r.stall_events)} 次  |  假死次数: {len(r.freeze_events)} 次 (累计 {r.freeze_total_s:.2f} s)",
    ]
    if r.freeze_period_mb > 0:
        lines.append(f"假死周期: 约每 {r.freeze_period_mb:.1f} MB 发生一次")
    if r.read_mbps is not None:
        lines.append(f"冷读速度: {r.read_mbps:.2f} MB/s  |  SHA-256 完整性校验: {'PASS' if r.verify_ok else 'FAIL'}")
    if r.small_avg_mbps is not None:
        lines.append(f"小块刷盘: 均速 {r.small_avg_mbps:.2f} MB/s | max={r.small_max_ms:.1f} ms | 卡顿={r.small_stalls} | 假死={r.small_freezes}")
    lines.append("\n诊断说明:")
    for item in r.reasons:
        lines.append(f"  - {item}")
    if r.freeze_events:
        lines.append("\n假死明细:")
        for mb_pos, ms in r.freeze_events:
            lines.append(f"  - 第 {mb_pos} MB: {ms:.1f} ms")
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 2. CSV per-chunk latency
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["mb_index", "latency_ms", "speed_mbps", "status"])
        for i, (ms, sp) in enumerate(zip(r.chunk_ms, r.chunk_mbps), start=1):
            st = "FREEZE" if ms >= r.params.freeze_ms else ("STALL" if ms >= r.params.stall_ms else "OK")
            w.writerow([i, f"{ms:.2f}", f"{sp:.2f}", st])

    # 3. HTML SVG visual report
    html_path.write_text(_build_html_report(r), encoding="utf-8")
    return txt_path, csv_path, html_path


def _build_html_report(r: TestReport) -> str:
    w, h = 920, 260
    pl, pr, pt, pb = 58, 20, 20, 34
    cw, ch = w - pl - pr, h - pt - pb
    n = max(1, len(r.chunk_ms))

    # Speed SVG
    max_sp = max(max(r.chunk_mbps, default=30.0) * 1.15, r.params.min_write_mbps * 1.3, 10.0)
    sp_pts = []
    for i, sp in enumerate(r.chunk_mbps):
        x = pl + (i / max(1, n - 1)) * cw if n > 1 else pl + cw / 2
        y = pt + ch - (sp / max_sp) * ch
        sp_pts.append(f"{x:.1f},{y:.1f}")
    y_min_line = pt + ch - (r.params.min_write_mbps / max_sp) * ch
    sp_svg = (
        f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" style="background:#fff;border:1px solid #d0d7de;border-radius:6px">'
        f'<line x1="{pl}" y1="{y_min_line:.1f}" x2="{w - pr}" y2="{y_min_line:.1f}" stroke="#cf222e" stroke-dasharray="6,4"/>'
        f'<text x="{w - pr - 4}" y="{y_min_line - 5:.1f}" text-anchor="end" font-size="11" fill="#cf222e">合格线 {r.params.min_write_mbps:.0f} MB/s</text>'
        f'<polyline fill="none" stroke="#0969da" stroke-width="2" points="{" ".join(sp_pts)}"/>'
        f'<text x="{pl - 8}" y="{pt + 10}" text-anchor="end" font-size="11" fill="#57606a">{max_sp:.0f}</text>'
        f'<text x="{pl - 8}" y="{h - pb}" text-anchor="end" font-size="11" fill="#57606a">0 MB/s</text>'
        f'</svg>'
    )

    # Latency bar SVG
    max_lat = max(max(r.chunk_ms, default=200.0) * 1.12, r.params.freeze_ms * 1.1)
    bars = []
    bw = max(2.0, cw / n - 1.0)
    for i, ms in enumerate(r.chunk_ms):
        x = pl + (i / n) * cw
        bh = max(1.5, (ms / max_lat) * ch)
        y = pt + ch - bh
        color = "#cf222e" if ms >= r.params.freeze_ms else ("#d29922" if ms >= r.params.stall_ms else "#2da44e")
        bars.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="{color}"/>')
        if ms >= r.params.freeze_ms:
            bars.append(f'<text x="{x + bw/2:.1f}" y="{max(pt + 11, y - 3):.1f}" text-anchor="middle" font-size="10" fill="#cf222e">{ms:.0f}ms</text>')
    lat_svg = (
        f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" style="background:#fff;border:1px solid #d0d7de;border-radius:6px">'
        + "".join(bars)
        + f'<text x="{pl - 8}" y="{pt + 10}" text-anchor="end" font-size="11" fill="#57606a">{max_lat:.0f}ms</text>'
        + f'<text x="{pl - 8}" y="{h - pb}" text-anchor="end" font-size="11" fill="#57606a">0</text>'
        + "</svg>"
    )

    badge_bg = {"PASS": "#dafbe1", "WARN": "#fff8c5", "FAIL": "#ffebe9"}.get(r.verdict, "#eaeef2")
    badge_fg = {"PASS": "#116329", "WARN": "#9a6700", "FAIL": "#cf222e"}.get(r.verdict, "#24292f")
    reasons_html = "".join(f"<li>{html.escape(x)}</li>" for x in r.reasons)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>SD 卡检测报告 - {r.verdict}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; margin: 24px; background: #f6f8fa; color: #24292f; }}
  .banner {{ padding: 14px 18px; border-radius: 8px; background: {badge_bg}; color: {badge_fg}; font-size: 16px; font-weight: 700; margin-bottom: 16px; }}
  .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 18px; max-width: 920px; }}
  .card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 10px 14px; }}
  .card .k {{ font-size: 12px; color: #57606a; }}
  .card .v {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
  h3 {{ margin: 14px 0 6px; }}
</style>
</head>
<body>
  <h2>{html.escape(APP_TITLE)}</h2>
  <p style="color:#57606a">目标: {html.escape(r.params.target_dir)} | 时间: {r.started_at} ~ {r.finished_at} | 规模: {len(r.chunk_ms)} MB 直写</p>
  <div class="banner">综合结论: {r.verdict}<ul>{reasons_html}</ul></div>
  <div class="grid">
    <div class="card"><div class="k">平均持续写速</div><div class="v">{r.avg_write_mbps:.2f} MB/s</div></div>
    <div class="card"><div class="k">常态写速 (P50)</div><div class="v">{r.p50_write_mbps:.2f} MB/s</div></div>
    <div class="card"><div class="k">最高单块延迟</div><div class="v">{r.max_ms:.1f} ms</div></div>
    <div class="card"><div class="k">卡顿 / 假死次数</div><div class="v">{len(r.stall_events)} / {len(r.freeze_events)}</div></div>
  </div>
  <h3>1. 实时写入速度曲线 (MB/s)</h3>
  {sp_svg}
  <h3>2. 单块写入延迟分布 (ms，红色为假死 ≥{r.params.freeze_ms:.0f}ms)</h3>
  {lat_svg}
</body>
</html>
"""


# ============================================================================
# Tkinter Desktop Window UI
# ============================================================================

def _pick_fonts(tkfont) -> tuple[str, str]:
    """Select the cleanest available CJK UI font and monospace font."""
    avail = set(tkfont.families())
    if sys.platform == "win32":
        ui_candidates = ("Microsoft YaHei UI", "Microsoft YaHei", "SimHei", "Segoe UI")
        mono_candidates = ("Consolas", "Microsoft YaHei Mono", "Courier New")
    else:
        ui_candidates = (
            "Noto Sans CJK SC",
            "Source Han Sans CN",
            "WenQuanYi Micro Hei",
            "WenQuanYi Zen Hei",
            "Droid Sans Fallback",
            "PingFang SC",
            "Ubuntu",
            "DejaVu Sans",
        )
        mono_candidates = (
            "Noto Sans Mono CJK SC",
            "DejaVu Sans Mono",
            "Noto Mono",
            "Ubuntu Mono",
            "Liberation Mono",
        )
    ui_fam = next((f for f in ui_candidates if f in avail), tkfont.nametofont("TkDefaultFont").actual("family"))
    mono_fam = next((f for f in mono_candidates if f in avail), tkfont.nametofont("TkFixedFont").actual("family"))
    return ui_fam, mono_fam


def _maybe_reexec_system_python_for_xft(tkfont) -> None:
    """On Linux, if launched via Conda Tk (no Xft, legacy XLFD bitmap fonts), re-exec /usr/bin/python3."""
    if sys.platform == "win32" or os.environ.get("SD_TESTER_NO_REEXEC") == "1":
        return
    sys_py = "/usr/bin/python3"
    if os.path.realpath(sys.executable) == os.path.realpath(sys_py) or not os.access(sys_py, os.X_OK):
        return
    avail = set(tkfont.families())
    has_modern_font = any(
        f in avail for f in ("Noto Sans CJK SC", "DejaVu Sans", "WenQuanYi Micro Hei", "Droid Sans Fallback", "Ubuntu")
    )
    if has_modern_font:
        return
    env = os.environ.copy()
    env["SD_TESTER_NO_REEXEC"] = "1"
    # Verify system python has tkinter before switching
    import subprocess
    if subprocess.run([sys_py, "-c", "import tkinter"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        os.execve(sys_py, [sys_py, *sys.argv], env)


def launch_gui() -> int:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk

    # Enable crisp DPI scaling on Windows
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    root = tk.Tk()
    root.withdraw()
    _maybe_reexec_system_python_for_xft(tkfont)
    root.deiconify()

    ui_font, mono_font = _pick_fonts(tkfont)
    for fname in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        try:
            tkfont.nametofont(fname).configure(family=ui_font, size=10)
        except Exception:
            pass
    try:
        tkfont.nametofont("TkFixedFont").configure(family=mono_font, size=9)
    except Exception:
        pass

    root.title(APP_TITLE)
    root.geometry("1040x790")
    root.minsize(920, 700)
    root.configure(bg="#f6f8fa")

    style = ttk.Style()
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(".", font=(ui_font, 10))
    style.configure("TFrame", background="#f6f8fa")
    style.configure("Card.TFrame", background="#ffffff", relief="solid", borderwidth=1)
    style.configure("TLabel", background="#f6f8fa", foreground="#24292f", font=(ui_font, 10))
    style.configure("TButton", font=(ui_font, 10))
    style.configure("TCheckbutton", background="#f6f8fa", foreground="#24292f", font=(ui_font, 10))
    style.configure("TCombobox", font=(ui_font, 10))
    style.configure("CardTitle.TLabel", background="#ffffff", foreground="#57606a", font=(ui_font, 9))
    style.configure("CardVal.TLabel", background="#ffffff", foreground="#24292f", font=(ui_font, 14, "bold"))
    style.configure("Primary.TButton", font=(ui_font, 10, "bold"))

    # State
    drives: list[DriveEntry] = []
    event_q: queue.Queue[dict[str, object]] = queue.Queue()
    stop_ev = threading.Event()
    worker_thread: threading.Thread | None = None
    last_report: list[TestReport | None] = [None]

    live_ms: list[float] = []
    live_mbps: list[float] = []

    # ---- Top Controls ----
    ctrl = ttk.Frame(root, padding=(14, 10, 14, 6))
    ctrl.pack(fill="x")

    row1 = ttk.Frame(ctrl)
    row1.pack(fill="x", pady=(0, 6))
    ttk.Label(row1, text="目标 SD 卡 / 目录:").pack(side="left")

    drive_var = tk.StringVar()
    drive_combo = ttk.Combobox(row1, textvariable=drive_var, width=54)
    drive_combo.pack(side="left", padx=(6, 6), fill="x", expand=True)

    def refresh_drives() -> None:
        nonlocal drives
        drives = discover_drives()
        vals = [d.display for d in drives]
        drive_combo["values"] = vals
        if vals and not drive_var.get().strip():
            drive_var.set(vals[0])
        elif vals and drive_var.get() not in vals:
            drive_var.set(vals[0])

    def browse_dir() -> None:
        chosen = filedialog.askdirectory(title="选择 SD/TF 卡挂载目录或盘符")
        if chosen:
            drive_var.set(chosen)

    ttk.Button(row1, text="刷新盘符", command=refresh_drives).pack(side="left", padx=2)
    ttk.Button(row1, text="浏览...", command=browse_dir).pack(side="left", padx=2)

    row2 = ttk.Frame(ctrl)
    row2.pack(fill="x")

    ttk.Label(row2, text="测试量(MB):").pack(side="left")
    size_var = tk.StringVar(value="200")
    ttk.Combobox(row2, textvariable=size_var, values=["100", "200", "500", "1000"], width=6, state="readonly").pack(side="left", padx=(4, 12))

    ttk.Label(row2, text="合格写速(MB/s):").pack(side="left")
    min_sp_var = tk.StringVar(value="15")
    ttk.Entry(row2, textvariable=min_sp_var, width=5).pack(side="left", padx=(4, 12))

    ttk.Label(row2, text="卡顿(ms):").pack(side="left")
    stall_var = tk.StringVar(value="200")
    ttk.Entry(row2, textvariable=stall_var, width=5).pack(side="left", padx=(4, 10))

    ttk.Label(row2, text="假死(ms):").pack(side="left")
    freeze_var = tk.StringVar(value="1000")
    ttk.Entry(row2, textvariable=freeze_var, width=6).pack(side="left", padx=(4, 12))

    read_chk_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(row2, text="冷读校验", variable=read_chk_var).pack(side="left", padx=(0, 8))
    small_chk_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(row2, text="小块刷盘", variable=small_chk_var).pack(side="left", padx=(0, 12))

    btn_start = ttk.Button(row2, text="开始测试", style="Primary.TButton")
    btn_stop = ttk.Button(row2, text="停止", state="disabled")
    btn_export = ttk.Button(row2, text="导出报告", state="disabled")
    btn_export.pack(side="right", padx=2)
    btn_stop.pack(side="right", padx=2)
    btn_start.pack(side="right", padx=4)

    # Progress bar
    prog_frame = ttk.Frame(root, padding=(14, 0, 14, 6))
    prog_frame.pack(fill="x")
    prog_var = tk.DoubleVar(value=0.0)
    prog_bar = ttk.Progressbar(prog_frame, variable=prog_var, maximum=100.0)
    prog_bar.pack(side="left", fill="x", expand=True)
    prog_lbl = ttk.Label(prog_frame, text="就绪", width=26, anchor="e")
    prog_lbl.pack(side="right", padx=(8, 0))

    # ---- KPI Cards ----
    kpi_frame = ttk.Frame(root, padding=(14, 2, 14, 6))
    kpi_frame.pack(fill="x")
    kpi_specs = [
        ("avg_sp", "平均持续写速"),
        ("p50_sp", "常态写速 (P50)"),
        ("read_sp", "冷读 / 校验"),
        ("max_lat", "最高单块延迟"),
        ("stalls", "卡顿次数"),
        ("freezes", "假死次数"),
    ]
    kpi_labels: dict[str, ttk.Label] = {}
    for col_idx, (key, title) in enumerate(kpi_specs):
        kpi_frame.columnconfigure(col_idx, weight=1)
        card = ttk.Frame(kpi_frame, style="Card.TFrame", padding=(10, 6))
        card.grid(row=0, column=col_idx, sticky="nsew", padx=4)
        ttk.Label(card, text=title, style="CardTitle.TLabel").pack(anchor="w")
        vl = ttk.Label(card, text="--", style="CardVal.TLabel")
        vl.pack(anchor="w", pady=(2, 0))
        kpi_labels[key] = vl

    # ---- Verdict Banner ----
    verdict_banner = tk.Label(
        root,
        text="请选择 SD/TF 卡并点击「开始测试」（仅写入临时测试文件，结束后自动删除，不影响卡上已有数据）",
        bg="#eaeef2", fg="#24292f", anchor="w", justify="left",
        padx=14, pady=8, font=(ui_font, 10, "bold"), wraplength=960,
    )
    verdict_banner.pack(fill="x", padx=18, pady=(2, 6))

    # ---- Dual Real-Time Charts ----
    charts_frame = ttk.Frame(root, padding=(14, 0, 14, 6))
    charts_frame.pack(fill="both", expand=True)

    speed_canvas = tk.Canvas(charts_frame, bg="#ffffff", height=165, highlightthickness=1, highlightbackground="#d0d7de")
    speed_canvas.pack(fill="both", expand=True, pady=(0, 6))

    lat_canvas = tk.Canvas(charts_frame, bg="#ffffff", height=165, highlightthickness=1, highlightbackground="#d0d7de")
    lat_canvas.pack(fill="both", expand=True)

    def redraw_charts() -> None:
        # 1. Speed curve
        c = speed_canvas
        c.delete("all")
        w, h = max(c.winfo_width(), 300), max(c.winfo_height(), 120)
        pl, pr, pt, pb = 54, 18, 22, 24
        cw, ch = w - pl - pr, h - pt - pb
        c.create_text(pl, 11, text="实时写入速度曲线 (MB/s)", anchor="w", fill="#24292f", font=(ui_font, 9, "bold"))

        try:
            target_sp = float(min_sp_var.get())
        except ValueError:
            target_sp = 15.0
        max_sp = max(max(live_mbps, default=30.0) * 1.15, target_sp * 1.3, 10.0)

        for i in range(4):
            val = max_sp * i / 3.0
            y = pt + ch - (val / max_sp) * ch
            c.create_line(pl, y, w - pr, y, fill="#eef1f4")
            c.create_text(pl - 6, y, text=f"{val:.0f}", anchor="e", fill="#57606a", font=(ui_font, 8))

        # Target line
        yt = pt + ch - (target_sp / max_sp) * ch
        c.create_line(pl, yt, w - pr, yt, fill="#cf222e", dash=(5, 3))
        c.create_text(w - pr - 2, yt - 7, text=f"合格线 {target_sp:.0f} MB/s", anchor="e", fill="#cf222e", font=(ui_font, 8))

        n = len(live_mbps)
        total_mb = max(int(size_var.get() or 200), n, 1)
        if n >= 2:
            pts: list[float] = []
            for i, sp in enumerate(live_mbps):
                x = pl + (i / max(1, total_mb - 1)) * cw
                y = pt + ch - (min(sp, max_sp) / max_sp) * ch
                pts.extend((x, y))
            c.create_line(*pts, fill="#0969da", width=2)
        elif n == 1:
            x = pl
            y = pt + ch - (min(live_mbps[0], max_sp) / max_sp) * ch
            c.create_oval(x - 3, y - 3, x + 3, y + 3, fill="#0969da", outline="")

        # 2. Latency bar chart
        lc = lat_canvas
        lc.delete("all")
        lw, lh = max(lc.winfo_width(), 300), max(lc.winfo_height(), 120)
        lcw, lch = lw - pl - pr, lh - pt - pb
        try:
            stall_t = float(stall_var.get())
            freeze_t = float(freeze_var.get())
        except ValueError:
            stall_t, freeze_t = 200.0, 1000.0
        lc.create_text(
            pl, 11,
            text=f"逐块写入延迟分布 (ms) — 绿:正常  橙:卡顿>={stall_t:.0f}ms  红:假死>={freeze_t:.0f}ms",
            anchor="w", fill="#24292f", font=(ui_font, 9, "bold"),
        )
        max_lat = max(max(live_ms, default=200.0) * 1.15, freeze_t * 1.1)
        for i in range(4):
            val = max_lat * i / 3.0
            y = pt + lch - (val / max_lat) * lch
            lc.create_line(pl, y, lw - pr, y, fill="#eef1f4")
            lc.create_text(pl - 6, y, text=f"{val:.0f}", anchor="e", fill="#57606a", font=(ui_font, 8))

        yf = pt + lch - (freeze_t / max_lat) * lch
        lc.create_line(pl, yf, lw - pr, yf, fill="#cf222e", dash=(4, 4))

        bw = max(2.0, lcw / max(total_mb, 1) - 1.0)
        for i, ms in enumerate(live_ms):
            x = pl + (i / max(total_mb, 1)) * lcw
            bh = max(1.5, (min(ms, max_lat) / max_lat) * lch)
            y = pt + lch - bh
            color = "#cf222e" if ms >= freeze_t else ("#d29922" if ms >= stall_t else "#2da44e")
            lc.create_rectangle(x, y, x + bw, pt + lch, fill=color, outline="")
            if ms >= freeze_t:
                lc.create_text(x + bw / 2, max(pt + 10, y - 6), text=f"{ms:.0f}ms", fill="#cf222e", font=(ui_font, 8, "bold"))

    speed_canvas.bind("<Configure>", lambda _e: redraw_charts())
    lat_canvas.bind("<Configure>", lambda _e: redraw_charts())

    # ---- Log box ----
    log_frame = ttk.Frame(root, padding=(14, 0, 14, 12))
    log_frame.pack(fill="x")
    log_text = tk.Text(log_frame, height=6, bg="#ffffff", fg="#24292f", relief="solid", borderwidth=1, font=(mono_font, 9))
    log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=log_text.yview)
    log_text.configure(yscrollcommand=log_scroll.set)
    log_scroll.pack(side="right", fill="y")
    log_text.pack(side="left", fill="x", expand=True)
    log_text.tag_configure("freeze", foreground="#cf222e")
    log_text.tag_configure("stall", foreground="#9a6700")
    log_text.tag_configure("ok", foreground="#116329")

    def append_log(text: str, level: str = "") -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        log_text.insert("end", f"[{ts}] {text}\n", level if level in ("freeze", "stall", "ok") else ())
        log_text.see("end")

    def resolve_target_path() -> str:
        sel = drive_var.get().strip()
        for d in drives:
            if sel == d.display:
                return d.path
        return sel

    def start_test() -> None:
        nonlocal worker_thread
        target = resolve_target_path()
        if not target or not Path(target).is_dir():
            messagebox.showwarning("提示", "请先选择一个有效的 SD/TF 卡盘符或挂载目录。")
            return
        try:
            params = TestParams(
                target_dir=target,
                size_mb=int(size_var.get()),
                stall_ms=float(stall_var.get()),
                freeze_ms=float(freeze_var.get()),
                min_write_mbps=float(min_sp_var.get()),
                run_read_verify=bool(read_chk_var.get()),
                run_small_sync=bool(small_chk_var.get()),
            )
        except ValueError:
            messagebox.showerror("参数错误", "请检查测试量、合格写速和延迟阈值是否为有效数字。")
            return

        live_ms.clear()
        live_mbps.clear()
        last_report[0] = None
        log_text.delete("1.0", "end")
        prog_var.set(0.0)
        prog_lbl.configure(text="测试中...")
        for vl in kpi_labels.values():
            vl.configure(text="--", foreground="#24292f")
        verdict_banner.configure(text=f"正在测试 {target}（请勿拔卡）...", bg="#ddf4ff", fg="#0969da")
        redraw_charts()

        stop_ev.clear()
        btn_start.configure(state="disabled")
        btn_stop.configure(state="normal")
        btn_export.configure(state="disabled")

        def worker() -> None:
            rep = run_sd_test(params, stop_ev, lambda ev: event_q.put(ev))
            event_q.put({"type": "done", "report": rep})

        worker_thread = threading.Thread(target=worker, daemon=True)
        worker_thread.start()

    def stop_test() -> None:
        stop_ev.set()
        btn_stop.configure(state="disabled")
        prog_lbl.configure(text="正在停止并清理...")

    def export_report() -> None:
        rep = last_report[0]
        if rep is None:
            return
        chosen = filedialog.askdirectory(title="选择报告保存目录")
        if not chosen:
            return
        try:
            t_p, c_p, h_p = export_report_files(rep, Path(chosen))
            append_log(f"报告已导出: {h_p.name}, {t_p.name}, {c_p.name}", "ok")
            messagebox.showinfo("导出成功", f"已导出 3 份报告到:\n{chosen}\n\n- {h_p.name} (可视化曲线报告)\n- {t_p.name} (文字摘要)\n- {c_p.name} (逐块延迟数据)")
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    btn_start.configure(command=start_test)
    btn_stop.configure(command=stop_test)
    btn_export.configure(command=export_report)

    def poll_queue() -> None:
        dirty_chart = False
        try:
            while True:
                ev = event_q.get_nowait()
                etype = ev.get("type")
                if etype == "log":
                    append_log(str(ev["text"]), str(ev.get("level", "")))
                elif etype == "chunk":
                    ms = float(ev["ms"])
                    sp = float(ev["mbps"])
                    idx = int(ev["idx"])
                    tot = int(ev["total"])
                    live_ms.append(ms)
                    live_mbps.append(sp)
                    dirty_chart = True
                    prog_var.set((idx / max(1, tot)) * 100.0)
                    prog_lbl.configure(text=f"直写 {idx}/{tot} MB ({sp:.1f} MB/s)")
                    kpi_labels["avg_sp"].configure(text=f"{float(ev['avg_mbps']):.2f} MB/s")
                    sl = sorted(live_ms)
                    p50 = sl[len(sl) // 2]
                    kpi_labels["p50_sp"].configure(text=f"{1000.0 / max(p50, 0.05):.2f} MB/s")
                    mx = max(live_ms)
                    kpi_labels["max_lat"].configure(
                        text=f"{mx:.0f} ms",
                        foreground="#cf222e" if mx >= float(freeze_var.get() or 1000) else "#24292f",
                    )
                    st_cnt = int(ev["stalls"])
                    fr_cnt = int(ev["freezes"])
                    kpi_labels["stalls"].configure(text=f"{st_cnt} 次", foreground="#9a6700" if st_cnt else "#116329")
                    kpi_labels["freezes"].configure(text=f"{fr_cnt} 次", foreground="#cf222e" if fr_cnt else "#116329")
                elif etype == "read_progress":
                    done = int(ev["done"])
                    tot = int(ev["total"])
                    rm = float(ev["read_mbps"])
                    prog_lbl.configure(text=f"冷读校验 {done}/{tot} MB ({rm:.1f} MB/s)")
                    kpi_labels["read_sp"].configure(text=f"{rm:.1f} MB/s")
                elif etype == "done":
                    rep: TestReport = ev["report"]  # type: ignore[assignment]
                    last_report[0] = rep
                    btn_start.configure(state="normal")
                    btn_stop.configure(state="disabled")
                    if rep.chunk_ms:
                        btn_export.configure(state="normal")
                    if rep.read_mbps is not None:
                        tag = "PASS" if rep.verify_ok else "FAIL!"
                        kpi_labels["read_sp"].configure(
                            text=f"{rep.read_mbps:.1f} MB/s ({tag})",
                            foreground="#116329" if rep.verify_ok else "#cf222e",
                        )
                    if rep.verdict == "PASS":
                        verdict_banner.configure(text="[PASS] SD 卡状态正常：" + "；".join(rep.reasons), bg="#dafbe1", fg="#116329")
                        prog_lbl.configure(text="测试完成 (PASS)")
                    elif rep.verdict == "WARN":
                        verdict_banner.configure(text="[WARN] 存在风险：" + "；".join(rep.reasons), bg="#fff8c5", fg="#9a6700")
                        prog_lbl.configure(text="测试完成 (WARN)")
                    elif rep.verdict == "FAIL":
                        verdict_banner.configure(text="[FAIL] SD 卡异常不合格：" + "；".join(rep.reasons), bg="#ffebe9", fg="#cf222e")
                        prog_lbl.configure(text="测试完成 (FAIL)")
                    elif rep.verdict == "CANCELLED":
                        verdict_banner.configure(text="已手动停止测试（临时文件已自动清理）", bg="#eaeef2", fg="#57606a")
                        prog_lbl.configure(text="已取消")
                    else:
                        verdict_banner.configure(text=f"测试出错: {rep.error_msg}", bg="#ffebe9", fg="#cf222e")
                        prog_lbl.configure(text="错误")
                    dirty_chart = True
        except queue.Empty:
            pass
        if dirty_chart:
            redraw_charts()
        root.after(80, poll_queue)

    def on_close() -> None:
        if worker_thread is not None and worker_thread.is_alive():
            stop_ev.set()
            worker_thread.join(timeout=2.0)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_drives()
    root.after(100, poll_queue)
    root.mainloop()
    return 0


# ============================================================================
# Optional Headless CLI Mode (for automated testing / quick terminal check)
# ============================================================================

def run_cli(args: argparse.Namespace) -> int:
    params = TestParams(
        target_dir=args.cli,
        size_mb=args.size_mb,
        stall_ms=args.stall_ms,
        freeze_ms=args.freeze_ms,
        min_write_mbps=args.min_mbps,
        run_read_verify=not args.no_read,
        run_small_sync=not args.no_small,
    )
    stop_ev = threading.Event()

    def on_ev(ev: dict[str, object]) -> None:
        if ev.get("type") == "log":
            print(ev["text"], flush=True)

    rep = run_sd_test(params, stop_ev, on_ev)
    print(f"\n=== 结论: {rep.verdict} ===")
    print(f"平均写速: {rep.avg_write_mbps:.2f} MB/s | 常态(P50): {rep.p50_write_mbps:.2f} MB/s | 最大延迟: {rep.max_ms:.1f} ms")
    print(f"卡顿次数: {len(rep.stall_events)} | 假死次数: {len(rep.freeze_events)} (累计 {rep.freeze_total_s:.2f} s)")
    for reason in rep.reasons:
        print(f"  - {reason}")
    if args.export_dir and rep.chunk_ms:
        t_p, c_p, h_p = export_report_files(rep, Path(args.export_dir))
        print(f"已导出报告: {h_p}, {t_p}, {c_p}")
    return 0 if rep.verdict in ("PASS", "WARN") else 2


def main() -> int:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--cli", metavar="DIR", help="无窗口命令行模式测试指定目录")
    parser.add_argument("--size-mb", type=int, default=200, help="顺序直写测试量 MB (默认 200)")
    parser.add_argument("--stall-ms", type=float, default=200.0, help="卡顿阈值 ms (默认 200)")
    parser.add_argument("--freeze-ms", type=float, default=1000.0, help="假死阈值 ms (默认 1000)")
    parser.add_argument("--min-mbps", type=float, default=15.0, help="合格写速 MB/s (默认 15)")
    parser.add_argument("--no-read", action="store_true", help="跳过冷读校验")
    parser.add_argument("--no-small", action="store_true", help="跳过小块刷盘")
    parser.add_argument("--export-dir", help="CLI 模式自动导出报告到此目录")
    args = parser.parse_args()

    if args.cli:
        return run_cli(args)
    return launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
