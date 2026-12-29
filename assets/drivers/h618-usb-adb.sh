#!/usr/bin/env bash
set -euo pipefail

GADGET="/sys/kernel/config/usb_gadget/g1"
FFS_DIR="/dev/usb-ffs/adb"
ADBD_PID=""

cleanup_adb() {
    if [ -w "${GADGET}/UDC" ]; then
        cur_udc="$(cat "${GADGET}/UDC" 2>/dev/null || true)"
        if [ -n "${cur_udc}" ]; then
            printf '\n' > "${GADGET}/UDC"
            cur_udc="$(cat "${GADGET}/UDC")"
            if [ -n "${cur_udc}" ]; then
                echo "[ERROR] USB gadget is still bound to ${cur_udc}" >&2
                return 1
            fi
            echo "[OK] USB gadget unbound"
        fi
    fi
    if [ -n "${ADBD_PID}" ] && kill -0 "${ADBD_PID}" 2>/dev/null; then
        kill "${ADBD_PID}" 2>/dev/null || true
        wait "${ADBD_PID}" 2>/dev/null || true
    fi
    pkill -x adbd 2>/dev/null || true
    if mountpoint -q "${FFS_DIR}" 2>/dev/null; then
        umount "${FFS_DIR}" 2>/dev/null || umount -l "${FFS_DIR}" 2>/dev/null || true
    fi
}

get_serial() {
    local chipid serial
    chipid="$(awk -F: '/sunxi_chipid/{gsub(/[ \t\r]/, "", $2); print $2}' /sys/class/sunxi_info/sys_info 2>/dev/null || true)"
    if [ "${#chipid}" -ge 6 ]; then
        printf "h618-%s\n" "${chipid: -6}"
        return 0
    fi
    serial="$(awk -F: '/sunxi_serial/{gsub(/[ \t\r]/, "", $2); print $2}' /sys/class/sunxi_info/sys_info 2>/dev/null || true)"
    if [ "${#serial}" -ge 6 ]; then
        printf "h618-%s\n" "${serial:0:6}"
        return 0
    fi
    printf "h618-k2b\n"
}

case "${1:-}" in
stop)
    cleanup_adb
    ;;
run)
    mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config
    cleanup_adb
    trap 'cleanup_adb; exit 0' TERM INT

    UDC=""
    for _ in $(seq 1 25); do
        UDC="$(ls /sys/class/udc 2>/dev/null | head -n 1 || true)"
        if [ -n "${UDC}" ]; then
            break
        fi
        # Trigger Allwinner sunxi OTG switch to device mode if present.
        for sw in /sys/devices/platform/soc@3000000/usbc0@0/usb_device /sys/devices/platform/soc/usbc0/usb_device; do
            if [ -r "${sw}" ]; then
                cat "${sw}" >/dev/null 2>&1 || true
            fi
        done
        sleep 0.2
    done
    if [ -z "${UDC}" ]; then
        echo "[ERROR] No UDC controller found under /sys/class/udc" >&2
        exit 1
    fi

    SERIAL="$(get_serial)"
    mkdir -p "${GADGET}"
    printf "0x18d1\n" > "${GADGET}/idVendor"
    printf "0x4ee7\n" > "${GADGET}/idProduct"
    printf "0x0310\n" > "${GADGET}/bcdDevice"
    printf "0x0200\n" > "${GADGET}/bcdUSB"

    mkdir -p "${GADGET}/strings/0x409"
    printf "%s\n" "${SERIAL}" > "${GADGET}/strings/0x409/serialnumber"
    printf "Stouch\n" > "${GADGET}/strings/0x409/manufacturer"
    printf "STOUCH-H618\n" > "${GADGET}/strings/0x409/product"

    mkdir -p "${GADGET}/configs/c.1/strings/0x409"
    printf "500\n" > "${GADGET}/configs/c.1/MaxPower"
    printf "adb\n" > "${GADGET}/configs/c.1/strings/0x409/configuration"

    mkdir -p "${GADGET}/functions/ffs.adb"
    if [ ! -e "${GADGET}/configs/c.1/ffs.adb" ]; then
        ln -s "${GADGET}/functions/ffs.adb" "${GADGET}/configs/c.1/ffs.adb"
    fi

    mkdir -p "${FFS_DIR}"
    chmod 0770 "${FFS_DIR}"
    mountpoint -q "${FFS_DIR}" || mount -t functionfs adb "${FFS_DIR}"

    /usr/bin/adbd &
    ADBD_PID=$!

    ok=0
    for _ in $(seq 1 50); do
        if ! kill -0 "${ADBD_PID}" 2>/dev/null; then
            echo "[ERROR] /usr/bin/adbd exited prematurely" >&2
            wait "${ADBD_PID}" || true
            exit 1
        fi
        if [ -e "${FFS_DIR}/ep1" ] && [ -e "${FFS_DIR}/ep2" ]; then
            ok=1
            break
        fi
        sleep 0.1
    done

    if [ "${ok}" -ne 1 ]; then
        echo "[ERROR] Timed out waiting for ${FFS_DIR}/ep1 and ep2" >&2
        cleanup_adb
        exit 1
    fi

    printf "%s\n" "${UDC}" > "${GADGET}/UDC"
    echo "[OK] Bound ${UDC} with serial=${SERIAL}"
    wait "${ADBD_PID}"
    ;;
*)
    echo "Usage: $0 {run|stop}" >&2
    exit 2
    ;;
esac
