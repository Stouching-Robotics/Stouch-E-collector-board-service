#!/usr/bin/env python3
"""
KickPi K2B (Allwinner H618) Recording Temperature Curve Monitor.
Automatically starts sampling when rv_board_recorder enters STARTING/RECORDING,
and generates CSV + SVG curve + HTML report + TXT summary when recording stops.
Saves to /var/log/k2b_temp_monitor/<session>/ and copies to /mnt/sdcard/temp_logs/<session>/.
"""

import csv
import datetime
import html
import json
import os
import shutil
import signal
import sys
import time
from pathlib import Path

STATUS_PATH = Path("/run/rv_capture_hub/status.json")
LOCAL_LOG_ROOT = Path("/var/log/k2b_temp_monitor")
SD_LOG_ROOT = Path("/mnt/sdcard/temp_logs")
POLL_INTERVAL_S = 1.0
SAMPLE_INTERVAL_S = 2.0
FSYNC_INTERVAL_S = 30.0

THERMAL_ZONES = [
    ("cpu_c", "CPU", "/sys/class/thermal/thermal_zone0/temp", "#e53935"),
    ("ddr_c", "DDR", "/sys/class/thermal/thermal_zone1/temp", "#1e88e5"),
    ("gpu_c", "GPU", "/sys/class/thermal/thermal_zone2/temp", "#fb8c00"),
    ("ve_c",  "VE",  "/sys/class/thermal/thermal_zone3/temp", "#43a047"),
]

CPU_FREQ_PATH = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"
ACTIVE_STATES = {"STARTING", "RECORDING"}

_STOP = False


def _handle_sig(signum, _frame):
    global _STOP
    _STOP = True


def _read_float_file(path: str, scale: float = 1.0):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return round(float(f.read().strip()) * scale, 2)
    except Exception:
        return None


def _read_mem_avail_mb():
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 1)
    except Exception:
        pass
    return None


def _read_cpu_stat():
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = f.readline().split()
            if parts and parts[0] == "cpu":
                vals = [int(x) for x in parts[1:]]
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                total = sum(vals)
                return idle, total
    except Exception:
        pass
    return None, None


def _read_status():
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _extract_state(status: dict):
    if not isinstance(status, dict):
        return "UNKNOWN", 0, "", 0
    col = status.get("collector") or {}
    state = str(col.get("state") or status.get("state") or "UNKNOWN").upper()
    take = int(col.get("current_take") or 0)
    path = str(col.get("path") or "")
    comps = col.get("components") or {}
    ego = comps.get("ego/yctc") or {}
    frames = int(ego.get("received_frames") or 0)
    return state, take, path, frames


def _is_sdcard_mounted():
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "/mnt/sdcard":
                    return True
    except Exception:
        pass
    return False


def _fmt_duration(sec: float) -> str:
    sec = max(0, int(round(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _downsample(points, max_pts=900):
    if len(points) <= max_pts:
        return points
    step = len(points) / max_pts
    out = [points[int(i * step)] for i in range(max_pts - 1)]
    out.append(points[-1])
    return out


def generate_outputs(session_dir: Path, session_name: str, rows: list, start_dt: str, end_dt: str, take_num: int):
    if not rows:
        return

    duration_s = rows[-1]["elapsed_s"]
    stats = {}
    for key, label, _, color in THERMAL_ZONES:
        vals = [(r["elapsed_s"], r[key]) for r in rows if r[key] is not None]
        if vals:
            temps = [v[1] for v in vals]
            max_pair = max(vals, key=lambda x: x[1])
            stats[key] = {
                "label": label,
                "color": color,
                "min": min(temps),
                "avg": round(sum(temps) / len(temps), 2),
                "max": max_pair[1],
                "max_t": max_pair[0],
            }

    freqs = [r["cpu_freq_mhz"] for r in rows if r["cpu_freq_mhz"] is not None]
    utils = [r["cpu_util_pct"] for r in rows if r["cpu_util_pct"] is not None]
    mems = [r["mem_avail_mb"] for r in rows if r["mem_avail_mb"] is not None]
    max_frames = max((r["ego_frames"] for r in rows if r["ego_frames"] is not None), default=0)

    # 1. Summary TXT
    summary_lines = [
        "KickPi K2B (H618) Recording Temperature Report",
        "==============================================",
        f"Session    : {session_name}",
        f"Take       : {take_num:03d}" if take_num else "Take       : N/A",
        f"Start Time : {start_dt}",
        f"End Time   : {end_dt}",
        f"Duration   : {_fmt_duration(duration_s)} ({duration_s:.1f}s, {len(rows)} samples)",
        f"Ego Frames : {max_frames}",
        "",
        "Thermal Zones (deg C):",
    ]
    for key, label, _, _ in THERMAL_ZONES:
        st = stats.get(key)
        if st:
            summary_lines.append(
                f"  {label:<4s}: min={st['min']:5.2f}  avg={st['avg']:5.2f}  max={st['max']:5.2f}  (peak at {_fmt_duration(st['max_t'])})"
            )
    if freqs:
        peak_f = max(freqs)
        throttled = sum(1 for f in freqs if f < peak_f * 0.92)
        summary_lines.append(
            f"\nCPU Freq   : min={min(freqs):.0f} MHz  avg={sum(freqs)/len(freqs):.0f} MHz  max={peak_f:.0f} MHz  (below 92% peak: {throttled}/{len(freqs)} samples, {100.0*throttled/len(freqs):.1f}%)"
        )
    if utils:
        summary_lines.append(
            f"CPU Util   : avg={sum(utils)/len(utils):.1f}%  max={max(utils):.1f}%"
        )
    if mems:
        summary_lines.append(
            f"Mem Avail  : min={min(mems):.1f} MB  avg={sum(mems)/len(mems):.1f} MB"
        )
    summary_text = "\n".join(summary_lines) + "\n"
    (session_dir / "temp_summary.txt").write_text(summary_text, encoding="utf-8")

    # 2. SVG Curve
    W, H = 1200, 660
    ML, MR, MT, MB = 72, 82, 76, 84
    PW = W - ML - MR
    PH = H - MT - MB

    all_temps = [r[k] for r in rows for k, _, _, _ in THERMAL_ZONES if r[k] is not None]
    t_min_raw = min(all_temps) if all_temps else 30.0
    t_max_raw = max(all_temps) if all_temps else 80.0
    y_min = max(0.0, (int(t_min_raw // 5) - 1) * 5.0)
    y_max = max(y_min + 20.0, (int(t_max_raw // 5) + 2) * 5.0)
    x_max = max(duration_s, 1.0)

    def sx(t):
        return ML + (t / x_max) * PW

    def sy(temp):
        return MT + PH - ((temp - y_min) / (y_max - y_min)) * PH

    f_max_axis = max(freqs) * 1.1 if freqs else 1600.0
    f_max_axis = max(f_max_axis, 1600.0)

    def sy_freq(freq):
        return MT + PH - (freq / f_max_axis) * PH

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" style="background:#ffffff;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif">',
        f'<rect x="0" y="0" width="{W}" height="{H}" fill="#ffffff"/>',
        f'<rect x="{ML}" y="{MT}" width="{PW}" height="{PH}" fill="#fafafa" stroke="#d0d7de" stroke-width="1"/>',
        f'<text x="{ML}" y="30" font-size="18" font-weight="600" fill="#1f2328">KickPi K2B (H618) Recording Temperature Curve — {html.escape(session_name)}</text>',
        f'<text x="{ML}" y="52" font-size="12" fill="#57606a">Start: {html.escape(start_dt)} | Duration: {_fmt_duration(duration_s)} | Samples: {len(rows)} | Ego Frames: {max_frames}</text>',
    ]

    # Horizontal grid & left Y-axis ticks (temperature)
    y_step = 5.0 if (y_max - y_min) <= 50 else 10.0
    y_val = y_min
    while y_val <= y_max + 0.01:
        yy = sy(y_val)
        svg.append(f'<line x1="{ML}" y1="{yy:.1f}" x2="{ML+PW}" y2="{yy:.1f}" stroke="#e6e9ec" stroke-width="1"/>')
        svg.append(f'<text x="{ML-10}" y="{yy+4:.1f}" text-anchor="end" font-size="11" fill="#57606a">{y_val:.0f}°C</text>')
        y_val += y_step

    # Thermal warning guide lines (80C, 90C) if in range
    for warn_t, warn_col, warn_lbl in [(80.0, "#f57c00", "80°C"), (90.0, "#c62828", "90°C")]:
        if y_min < warn_t < y_max:
            yy = sy(warn_t)
            svg.append(f'<line x1="{ML}" y1="{yy:.1f}" x2="{ML+PW}" y2="{yy:.1f}" stroke="{warn_col}" stroke-width="1" stroke-dasharray="6,4" opacity="0.65"/>')
            svg.append(f'<text x="{ML+PW-4}" y="{yy-4:.1f}" text-anchor="end" font-size="10" fill="{warn_col}">{warn_lbl}</text>')

    # Right Y-axis ticks (CPU freq MHz)
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        fv = f_max_axis * frac
        yy = sy_freq(fv)
        svg.append(f'<text x="{ML+PW+10}" y="{yy+4:.1f}" text-anchor="start" font-size="11" fill="#8c959f">{fv:.0f} MHz</text>')

    # Vertical grid & X-axis ticks (elapsed time)
    n_xticks = 10
    for i in range(n_xticks + 1):
        tv = (x_max * i) / n_xticks
        xx = sx(tv)
        svg.append(f'<line x1="{xx:.1f}" y1="{MT}" x2="{xx:.1f}" y2="{MT+PH}" stroke="#eef0f2" stroke-width="1"/>')
        svg.append(f'<text x="{xx:.1f}" y="{MT+PH+20}" text-anchor="middle" font-size="11" fill="#57606a">{_fmt_duration(tv)}</text>')

    # Axis titles
    svg.append(f'<text x="18" y="{MT + PH/2:.1f}" transform="rotate(-90 18 {MT + PH/2:.1f})" text-anchor="middle" font-size="12" fill="#24292f">Temperature (°C)</text>')
    svg.append(f'<text x="{W-16}" y="{MT + PH/2:.1f}" transform="rotate(90 {W-16} {MT + PH/2:.1f})" text-anchor="middle" font-size="12" fill="#8c959f">CPU Frequency (MHz)</text>')
    svg.append(f'<text x="{ML + PW/2:.1f}" y="{MT+PH+42}" text-anchor="middle" font-size="12" fill="#24292f">Elapsed Recording Time</text>')

    # CPU Freq dashed line (background)
    freq_pts = [(r["elapsed_s"], r["cpu_freq_mhz"]) for r in rows if r["cpu_freq_mhz"] is not None]
    if len(freq_pts) >= 2:
        pts_str = " ".join(f"{sx(t):.1f},{sy_freq(v):.1f}" for t, v in _downsample(freq_pts))
        svg.append(f'<polyline fill="none" stroke="#9aa4b2" stroke-width="1.4" stroke-dasharray="4,3" opacity="0.85" points="{pts_str}"/>')

    # Temperature polylines
    for key, label, _, color in THERMAL_ZONES:
        pts = [(r["elapsed_s"], r[key]) for r in rows if r[key] is not None]
        if len(pts) >= 2:
            pts_str = " ".join(f"{sx(t):.1f},{sy(v):.1f}" for t, v in _downsample(pts))
            sw = "2.4" if key == "cpu_c" else "1.8"
            svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="{sw}" points="{pts_str}"/>')
        elif len(pts) == 1:
            t0, v0 = pts[0]
            svg.append(f'<circle cx="{sx(t0):.1f}" cy="{sy(v0):.1f}" r="3.5" fill="{color}"/>')

    # Peak CPU marker
    if "cpu_c" in stats:
        st = stats["cpu_c"]
        px, py = sx(st["max_t"]), sy(st["max"])
        svg.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="#e53935" stroke="#ffffff" stroke-width="1.5"/>')
        anchor = "end" if px > ML + PW * 0.78 else "start"
        dx = -8 if anchor == "end" else 8
        svg.append(
            f'<text x="{px+dx:.1f}" y="{max(MT+14, py-8):.1f}" text-anchor="{anchor}" font-size="11" font-weight="600" fill="#c62828">'
            f'CPU Peak: {st["max"]:.1f}°C @ {_fmt_duration(st["max_t"])}</text>'
        )

    # Legend bar at bottom
    lx = ML
    ly = H - 18
    for key, label, _, color in THERMAL_ZONES:
        st = stats.get(key)
        if not st:
            continue
        svg.append(f'<line x1="{lx}" y1="{ly-4}" x2="{lx+18}" y2="{ly-4}" stroke="{color}" stroke-width="2.5"/>')
        txt = f'{label}: {st["min"]:.1f}/{st["avg"]:.1f}/{st["max"]:.1f}°C'
        svg.append(f'<text x="{lx+24}" y="{ly}" font-size="11" fill="#24292f">{txt}</text>')
        lx += 205
    svg.append(f'<line x1="{lx}" y1="{ly-4}" x2="{lx+18}" y2="{ly-4}" stroke="#9aa4b2" stroke-width="1.8" stroke-dasharray="4,3"/>')
    svg.append(f'<text x="{lx+24}" y="{ly}" font-size="11" fill="#57606a">CPU Freq (MHz)</text>')

    svg.append("</svg>")
    svg_text = "\n".join(svg)
    (session_dir / "temp_curve.svg").write_text(svg_text, encoding="utf-8")

    # 3. Standalone HTML report
    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>K2B Temperature Report - {html.escape(session_name)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; background: #f6f8fa; color: #1f2328; }}
  .card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 20px; max-width: 1240px; margin: 0 auto 20px auto; }}
  svg {{ width: 100%; height: auto; display: block; }}
  pre {{ background: #f6f8fa; padding: 14px; border-radius: 6px; overflow-x: auto; font-size: 13px; line-height: 1.5; }}
</style>
</head>
<body>
  <div class="card">
    {svg_text}
  </div>
  <div class="card">
    <h3>Summary</h3>
    <pre>{html.escape(summary_text)}</pre>
  </div>
</body>
</html>
"""
    (session_dir / "temp_report.html").write_text(html_doc, encoding="utf-8")


def sync_to_sdcard(session_dir: Path, session_name: str):
    if not _is_sdcard_mounted():
        print("[temp_monitor] /mnt/sdcard not mounted, skipping SD copy", flush=True)
        return
    try:
        dst_dir = SD_LOG_ROOT / session_name
        dst_dir.mkdir(parents=True, exist_ok=True)
        for name in ("temp_log.csv", "temp_curve.svg", "temp_report.html", "temp_summary.txt"):
            src = session_dir / name
            if src.exists():
                dst = dst_dir / name
                shutil.copy2(src, dst)
                with open(dst, "rb") as f:
                    os.fsync(f.fileno())
        os.sync()
        print(f"[temp_monitor] Copied report to {dst_dir}", flush=True)
    except Exception as exc:
        print(f"[temp_monitor] Failed copying report to SD card: {exc}", flush=True)


def run_self_test():
    tmp_dir = Path("/tmp/k2b_temp_monitor_selftest")
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    t0 = time.monotonic()
    prev_idle, prev_total = _read_cpu_stat()
    start_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for i in range(3):
        time.sleep(0.5 if i > 0 else 0.1)
        idle, total = _read_cpu_stat()
        util = None
        if prev_idle is not None and idle is not None and total > prev_total:
            util = round(100.0 * (1.0 - (idle - prev_idle) / (total - prev_total)), 1)
        prev_idle, prev_total = idle, total
        row = {
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "elapsed_s": round(time.monotonic() - t0, 2),
            "cpu_c": _read_float_file(THERMAL_ZONES[0][2], 0.001),
            "ddr_c": _read_float_file(THERMAL_ZONES[1][2], 0.001),
            "gpu_c": _read_float_file(THERMAL_ZONES[2][2], 0.001),
            "ve_c":  _read_float_file(THERMAL_ZONES[3][2], 0.001),
            "cpu_freq_mhz": _read_float_file(CPU_FREQ_PATH, 0.001),
            "cpu_util_pct": util,
            "mem_avail_mb": _read_mem_avail_mb(),
            "ego_frames": i * 30,
        }
        rows.append(row)
    end_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(tmp_dir / "temp_log.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    generate_outputs(tmp_dir, "selftest", rows, start_dt, end_dt, 0)
    print((tmp_dir / "temp_summary.txt").read_text(encoding="utf-8"), end="")
    for fn in ("temp_log.csv", "temp_curve.svg", "temp_report.html", "temp_summary.txt"):
        p = tmp_dir / fn
        assert p.exists() and p.stat().st_size > 0, f"missing {fn}"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    print("[temp_monitor] SELFTEST OK")


def main():
    if "--self-test" in sys.argv:
        run_self_test()
        return

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    LOCAL_LOG_ROOT.mkdir(parents=True, exist_ok=True)
    print("[temp_monitor] Watching /run/rv_capture_hub/status.json ...", flush=True)

    recording = False
    session_dir = None
    session_name = ""
    csv_file = None
    csv_writer = None
    rows = []
    start_mono = 0.0
    start_dt = ""
    last_sample_mono = 0.0
    last_fsync_mono = 0.0
    prev_idle = None
    prev_total = None
    active_take = 0

    fieldnames = [
        "timestamp", "elapsed_s",
        "cpu_c", "ddr_c", "gpu_c", "ve_c",
        "cpu_freq_mhz", "cpu_util_pct", "mem_avail_mb", "ego_frames",
    ]

    def finalize_session():
        nonlocal recording, session_dir, session_name, csv_file, csv_writer, rows
        if not recording:
            return
        end_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            if csv_file:
                csv_file.flush()
                os.fsync(csv_file.fileno())
                csv_file.close()
        except Exception:
            pass
        csv_file = None
        csv_writer = None
        if rows and session_dir:
            try:
                generate_outputs(session_dir, session_name, rows, start_dt, end_dt, active_take)
                print(
                    f"[temp_monitor] Stopped {session_name}: {len(rows)} samples, "
                    f"duration={_fmt_duration(rows[-1]['elapsed_s'])}, saved to {session_dir}",
                    flush=True,
                )
                sync_to_sdcard(session_dir, session_name)
            except Exception as exc:
                print(f"[temp_monitor] Error generating outputs: {exc}", flush=True)
        recording = False
        rows = []
        session_dir = None
        session_name = ""

    while not _STOP:
        status = _read_status()
        state, take_num, rec_path, ego_frames = _extract_state(status)
        now = time.monotonic()

        if not recording and state in ACTIVE_STATES:
            recording = True
            active_take = take_num
            start_mono = now
            last_sample_mono = 0.0
            last_fsync_mono = now
            start_dt = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            take_tag = f"take_{take_num:03d}" if take_num > 0 else "take_unknown"
            session_name = f"{take_tag}_{ts_tag}"
            session_dir = LOCAL_LOG_ROOT / session_name
            session_dir.mkdir(parents=True, exist_ok=True)
            csv_file = open(session_dir / "temp_log.csv", "w", newline="", encoding="utf-8")
            csv_writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            csv_writer.writeheader()
            csv_file.flush()
            rows = []
            prev_idle, prev_total = _read_cpu_stat()
            print(f"[temp_monitor] Started monitoring {session_name} (state={state}, path={rec_path})", flush=True)

        if recording:
            if take_num > 0 and active_take == 0:
                active_take = take_num

            if state not in ACTIVE_STATES:
                if now - last_sample_mono >= 0.5:
                    idle, total = _read_cpu_stat()
                    util = None
                    if prev_idle is not None and idle is not None and total > prev_total:
                        util = round(100.0 * (1.0 - (idle - prev_idle) / (total - prev_total)), 1)
                    row = {
                        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "elapsed_s": round(now - start_mono, 2),
                        "cpu_c": _read_float_file(THERMAL_ZONES[0][2], 0.001),
                        "ddr_c": _read_float_file(THERMAL_ZONES[1][2], 0.001),
                        "gpu_c": _read_float_file(THERMAL_ZONES[2][2], 0.001),
                        "ve_c":  _read_float_file(THERMAL_ZONES[3][2], 0.001),
                        "cpu_freq_mhz": _read_float_file(CPU_FREQ_PATH, 0.001),
                        "cpu_util_pct": util,
                        "mem_avail_mb": _read_mem_avail_mb(),
                        "ego_frames": ego_frames,
                    }
                    csv_writer.writerow(row)
                    rows.append(row)
                finalize_session()
            elif now - last_sample_mono >= SAMPLE_INTERVAL_S:
                idle, total = _read_cpu_stat()
                util = None
                if prev_idle is not None and idle is not None and total > prev_total:
                    util = round(100.0 * (1.0 - (idle - prev_idle) / (total - prev_total)), 1)
                prev_idle, prev_total = idle, total
                row = {
                    "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_s": round(now - start_mono, 2),
                    "cpu_c": _read_float_file(THERMAL_ZONES[0][2], 0.001),
                    "ddr_c": _read_float_file(THERMAL_ZONES[1][2], 0.001),
                    "gpu_c": _read_float_file(THERMAL_ZONES[2][2], 0.001),
                    "ve_c":  _read_float_file(THERMAL_ZONES[3][2], 0.001),
                    "cpu_freq_mhz": _read_float_file(CPU_FREQ_PATH, 0.001),
                    "cpu_util_pct": util,
                    "mem_avail_mb": _read_mem_avail_mb(),
                    "ego_frames": ego_frames,
                }
                csv_writer.writerow(row)
                csv_file.flush()
                rows.append(row)
                last_sample_mono = now
                if now - last_fsync_mono >= FSYNC_INTERVAL_S:
                    try:
                        os.fsync(csv_file.fileno())
                    except Exception:
                        pass
                    last_fsync_mono = now

        time.sleep(POLL_INTERVAL_S)

    finalize_session()
    print("[temp_monitor] Exited cleanly.", flush=True)


if __name__ == "__main__":
    main()
