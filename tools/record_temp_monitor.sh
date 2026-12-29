#!/usr/bin/env bash
# Ultra-low-overhead Shell Recording Temperature Monitor (RV1126B / K2B H618 / Linux Boards)
#
# Design:
#   - Pure bash built-ins inside the 2s loop (zero python/jq/awk/cat/date forks per sample).
#   - Runs at lowest CPU priority (nice +15), ~2 MB RAM, <0.05% CPU, never affects recording.
#   - Automatically follows /run/rv_capture_hub/status.json: starts sampling every 2s when
#     state enters STARTING/RECORDING, stops & writes summary when returning to IDLE.
#   - Zero SD card I/O during recording: buffers rows in RAM, flushes to local eMMC every 60s,
#     and copies the finished session to /mnt/sdcard/temp_logs/<session>/ only AFTER recording stops.
#
# Usage on board:
#   adb push tools/record_temp_monitor.sh /usr/local/bin/record_temp_monitor.sh
#   adb shell "chmod +x /usr/local/bin/record_temp_monitor.sh"
#   adb shell "nohup /usr/local/bin/record_temp_monitor.sh >/var/log/record_temp_monitor.log 2>&1 &"
#   adb shell "/usr/local/bin/record_temp_monitor.sh --probe"

set -u

INTERVAL=2
POLL=2
FLUSH_EVERY=30   # Flush buffered rows to eMMC every N samples (30 * 2s = 60s)
STATUS_PATH="/run/rv_capture_hub/status.json"
OUT_DIR="/var/log/collector_temp_monitor"
SD_DIR="/mnt/sdcard/temp_logs"
NO_SD_COPY=0
PROBE_ONLY=0

usage() {
    cat <<'EOF'
用法: record_temp_monitor.sh [选项]
  --interval SEC     录制期采样间隔秒数 (默认: 2)
  --poll SEC         空闲期轮询间隔秒数 (默认: 2)
  --out-dir DIR      本地 eMMC 保存根目录 (默认: /var/log/collector_temp_monitor)
  --sd-dir DIR       录制结束后拷贝到 SD 卡的目录 (默认: /mnt/sdcard/temp_logs)
  --status-path FILE status.json 路径 (默认: /run/rv_capture_hub/status.json)
  --no-sd-copy       录制结束后不拷贝到 SD 卡
  --probe            立即探测温区与当前状态，输出一次采样后退出
  -h, --help         显示帮助
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --interval)    INTERVAL="$2"; shift 2 ;;
        --poll)        POLL="$2"; shift 2 ;;
        --out-dir)     OUT_DIR="$2"; shift 2 ;;
        --sd-dir)      SD_DIR="$2"; shift 2 ;;
        --status-path) STATUS_PATH="$2"; shift 2 ;;
        --no-sd-copy)  NO_SD_COPY=1; shift ;;
        --probe)       PROBE_ONLY=1; shift ;;
        -h|--help)     usage; exit 0 ;;
        *)             echo "未知参数: $1" >&2; usage >&2; exit 1 ;;
    esac
done

# Drop to lowest CPU priority so recording is never impacted
renice -n 15 "$$" >/dev/null 2>&1 || true

# ---- Discover thermal zones and optional freq/cooling nodes once ----
ZONE_PATHS=()
ZONE_LABELS=()
ZONE_COLS=()

for zdir in /sys/class/thermal/thermal_zone*; do
    [ -r "$zdir/temp" ] || continue
    ztype=""
    [ -r "$zdir/type" ] && read -r ztype < "$zdir/type"
    [ -n "$ztype" ] || ztype="${zdir##*/}"
    col="${ztype//[^a-zA-Z0-9]/_}_c"
    ZONE_PATHS+=("$zdir/temp")
    ZONE_LABELS+=("$ztype")
    ZONE_COLS+=("$col")
done

CPU_FREQ_PATH=""
[ -r "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq" ] && \
    CPU_FREQ_PATH="/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"

RKVENC_FREQ_PATH=""
for p in /sys/class/devfreq/*rkvenc*/cur_freq; do
    if [ -r "$p" ]; then
        RKVENC_FREQ_PATH="$p"
        break
    fi
done

COOLING_PATH=""
[ -r "/sys/class/thermal/cooling_device0/cur_state" ] && \
    COOLING_PATH="/sys/class/thermal/cooling_device0/cur_state"

# Build CSV header once
CSV_HEADER="timestamp,elapsed_s,state"
for c in "${ZONE_COLS[@]}"; do
    CSV_HEADER="${CSV_HEADER},${c}"
done
[ -n "$CPU_FREQ_PATH" ]    && CSV_HEADER="${CSV_HEADER},cpu_mhz"
[ -n "$RKVENC_FREQ_PATH" ] && CSV_HEADER="${CSV_HEADER},rkvenc_mhz"
[ -n "$COOLING_PATH" ]     && CSV_HEADER="${CSV_HEADER},cooling_state"
CSV_HEADER="${CSV_HEADER},load_1m,mem_avail_mb"

# ---- Zero-fork helpers (pure bash built-ins) ----
CUR_STATE="UNKNOWN"
CUR_TAKE="unknown"
CUR_PROFILE=""
CUR_BOARD="board"

read_status() {
    CUR_STATE="UNKNOWN"
    [ -r "$STATUS_PATH" ] || return 0
    local content=""
    IFS= read -r -d '' content < "$STATUS_PATH" || true
    # Extract collector state / top-level state using pure bash regex (no jq/python fork)
    if [[ "$content" =~ \"state\"[[:space:]]*:[[:space:]]*\"([A-Z_]+)\" ]]; then
        CUR_STATE="${BASH_REMATCH[1]}"
    fi
    if [[ "$content" =~ \"current_take\"[[:space:]]*:[[:space:]]*([0-9]+) ]]; then
        printf -v CUR_TAKE '%03d' "${BASH_REMATCH[1]}"
    fi
    if [[ "$content" =~ \"selected_profile\"[[:space:]]*:[[:space:]]*\"([^\"]+)\" ]]; then
        CUR_PROFILE="${BASH_REMATCH[1]}"
    fi
    if [[ "$content" =~ \"model\"[[:space:]]*:[[:space:]]*\"([^\"]+)\" ]]; then
        CUR_BOARD="${BASH_REMATCH[1]}"
    fi
}

fmt_temp() {
    local raw="$1"
    if [[ ! "$raw" =~ ^-?[0-9]+$ ]]; then
        REPLY=""
        return
    fi
    if [ "$raw" -gt 200 ] || [ "$raw" -lt -200 ]; then
        local neg=""
        if [ "$raw" -lt 0 ]; then
            neg="-"
            raw=$(( -raw ))
        fi
        printf -v REPLY '%s%d.%02d' "$neg" $(( raw / 1000 )) $(( (raw % 1000) / 10 ))
    else
        REPLY="$raw"
    fi
}

read_mem_avail_mb() {
    REPLY=""
    local k v _rest
    while read -r k v _rest; do
        if [ "$k" = "MemAvailable:" ]; then
            REPLY=$(( v / 1024 ))
            return
        fi
    done < /proc/meminfo
}

SAMPLE_LINE=""
take_sample() {
    local elapsed="$1"
    local ts=""
    printf -v ts '%(%Y-%m-%d %H:%M:%S)T' -1
    local line="${ts},${elapsed},${CUR_STATE}"

    local i raw
    for (( i = 0; i < ${#ZONE_PATHS[@]}; i++ )); do
        raw=""
        read -r raw < "${ZONE_PATHS[$i]}" 2>/dev/null || true
        fmt_temp "$raw"
        line="${line},${REPLY}"
    done

    if [ -n "$CPU_FREQ_PATH" ]; then
        raw=""
        read -r raw < "$CPU_FREQ_PATH" 2>/dev/null || true
        if [[ "$raw" =~ ^[0-9]+$ ]]; then
            line="${line},$(( raw / 1000 ))"
        else
            line="${line},"
        fi
    fi

    if [ -n "$RKVENC_FREQ_PATH" ]; then
        raw=""
        read -r raw < "$RKVENC_FREQ_PATH" 2>/dev/null || true
        if [[ "$raw" =~ ^[0-9]+$ ]]; then
            line="${line},$(( raw / 1000000 ))"
        else
            line="${line},"
        fi
    fi

    if [ -n "$COOLING_PATH" ]; then
        raw=""
        read -r raw < "$COOLING_PATH" 2>/dev/null || true
        line="${line},${raw}"
    fi

    local load1="" _rest=""
    read -r load1 _rest < /proc/loadavg 2>/dev/null || true
    read_mem_avail_mb
    line="${line},${load1},${REPLY}"

    SAMPLE_LINE="$line"
}

if [ "$PROBE_ONLY" -eq 1 ]; then
    read_status
    take_sample 0
    echo "Zones (${#ZONE_LABELS[@]}): ${ZONE_LABELS[*]}"
    echo "Status: board=${CUR_BOARD} state=${CUR_STATE} take=${CUR_TAKE} profile=${CUR_PROFILE}"
    echo "Header: ${CSV_HEADER}"
    echo "Sample: ${SAMPLE_LINE}"
    exit 0
fi

# ---- Session State ----
STOP=0
RECORDING=0
SESSION_DIR=""
CSV_FILE=""
SESSION_BOARD=""
SESSION_PROFILE=""
SESSION_TAKE=""
REC_START_S=0
SAMPLE_COUNT=0
BUF_COUNT=0
ROW_BUF=""
WROTE_HEADER=0

flush_buffer() {
    [ "$BUF_COUNT" -gt 0 ] || return 0
    mkdir -p "$SESSION_DIR"
    if [ "$WROTE_HEADER" -eq 0 ]; then
        printf '%s\n%s' "$CSV_HEADER" "$ROW_BUF" > "$CSV_FILE"
        WROTE_HEADER=1
    else
        printf '%s' "$ROW_BUF" >> "$CSV_FILE"
    fi
    ROW_BUF=""
    BUF_COUNT=0
}

write_summary() {
    [ -f "$CSV_FILE" ] || return 0
    local sum_file="${SESSION_DIR}/summary.txt"
    local num_zones="${#ZONE_LABELS[@]}"
    {
        echo "Session:  ${SESSION_DIR##*/}"
        echo "Board:    ${SESSION_BOARD}"
        echo "Profile:  ${SESSION_PROFILE}"
        echo "Take:     ${SESSION_TAKE}"
        echo "Samples:  ${SAMPLE_COUNT} (interval=${INTERVAL}s)"
        echo ""
        echo "Thermal Summary (C):"
        awk -F',' -v nz="$num_zones" -v labels="${ZONE_LABELS[*]}" '
            BEGIN { split(labels, L, " ") }
            NR == 1 { next }
            {
                dur = $2
                for (i = 1; i <= nz; i++) {
                    v = $(3 + i)
                    if (v != "") {
                        val = v + 0
                        if (!(i in cnt) || val < mn[i]) mn[i] = val
                        if (!(i in cnt) || val > mx[i]) mx[i] = val
                        sm[i] += val
                        cnt[i]++
                    }
                }
            }
            END {
                printf "  Duration: %ss\n", dur
                for (i = 1; i <= nz; i++) {
                    if (cnt[i] > 0) {
                        printf "  - %-16s min=%.2f C  avg=%.2f C  max=%.2f C\n", L[i], mn[i], sm[i]/cnt[i], mx[i]
                    }
                }
            }
        ' "$CSV_FILE"
    } > "$sum_file"
}

copy_to_sd() {
    [ "$NO_SD_COPY" -eq 0 ] || return 0
    local sd_mnt="${SD_DIR%/*}"
    [ -d "$sd_mnt" ] || return 0
    # Ensure SD card is actually mounted (not writing into rootfs /mnt/sdcard dir)
    if command -v mountpoint >/dev/null 2>&1; then
        mountpoint -q "$sd_mnt" || return 0
    fi
    if mkdir -p "$SD_DIR" 2>/dev/null; then
        local dst="${SD_DIR}/${SESSION_DIR##*/}"
        rm -rf "$dst" 2>/dev/null || true
        if cp -r "$SESSION_DIR" "$dst" 2>/dev/null; then
            echo "[temp_monitor] copied report -> $dst"
            return 0
        fi
    fi
    echo "[temp_monitor] WARN: SD copy skipped/failed; report kept at $SESSION_DIR"
}

finish_session() {
    [ "$RECORDING" -eq 1 ] || return 0
    flush_buffer
    if [ "$SAMPLE_COUNT" -gt 0 ]; then
        write_summary
        echo "[temp_monitor] finished ${SESSION_DIR##*/}: samples=${SAMPLE_COUNT} saved=${SESSION_DIR}"
        copy_to_sd
    fi
    RECORDING=0
    SESSION_DIR=""
    CSV_FILE=""
    SAMPLE_COUNT=0
    BUF_COUNT=0
    ROW_BUF=""
    WROTE_HEADER=0
}

on_signal() {
    STOP=1
}
trap on_signal INT TERM

echo "[temp_monitor] started (pid=$$, interval=${INTERVAL}s, zones=[${ZONE_LABELS[*]}], out=${OUT_DIR})"

while [ "$STOP" -eq 0 ]; do
    read_status
    is_active=0
    if [ "$CUR_STATE" = "STARTING" ] || [ "$CUR_STATE" = "RECORDING" ]; then
        is_active=1
    fi

    if [ "$is_active" -eq 1 ] && [ "$RECORDING" -eq 0 ]; then
        printf -v stamp '%(%Y%m%d_%H%M%S)T' -1
        SESSION_DIR="${OUT_DIR}/take_${CUR_TAKE}_${stamp}"
        CSV_FILE="${SESSION_DIR}/temp_data.csv"
        SESSION_BOARD="$CUR_BOARD"
        SESSION_PROFILE="$CUR_PROFILE"
        SESSION_TAKE="$CUR_TAKE"
        REC_START_S=$SECONDS
        SAMPLE_COUNT=0
        BUF_COUNT=0
        ROW_BUF=""
        WROTE_HEADER=0
        RECORDING=1
        echo "[temp_monitor] recording detected -> ${SESSION_DIR##*/} (state=${CUR_STATE}, profile=${CUR_PROFILE})"
    elif [ "$is_active" -eq 0 ] && [ "$RECORDING" -eq 1 ]; then
        finish_session
    fi

    if [ "$RECORDING" -eq 1 ]; then
        elapsed=$(( SECONDS - REC_START_S ))
        take_sample "$elapsed"
        ROW_BUF="${ROW_BUF}${SAMPLE_LINE}"$'\n'
        SAMPLE_COUNT=$(( SAMPLE_COUNT + 1 ))
        BUF_COUNT=$(( BUF_COUNT + 1 ))
        if [ "$BUF_COUNT" -ge "$FLUSH_EVERY" ]; then
            flush_buffer
        fi
        sleep "$INTERVAL"
    else
        sleep "$POLL"
    fi
done

finish_session
echo "[temp_monitor] exited cleanly"
exit 0
