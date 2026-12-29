#!/usr/bin/env bash
# STOUCH-H618 first-boot & per-board identity initialization (idempotent).
set -euo pipefail

BLE_ENV="/etc/default/rv_capture_ble"

derive_board_code() {
    local serial=""
    if [ -r /proc/device-tree/serial-number ]; then
        serial="$(tr -d '\0\r\n' < /proc/device-tree/serial-number 2>/dev/null || true)"
    fi
    if [ -z "${serial}" ] && [ -r /sys/class/sunxi_info/sys_info ]; then
        serial="$(awk -F: '/sunxi_chipid/{gsub(/[ \t\r]/, "", $2); print $2; exit}' /sys/class/sunxi_info/sys_info 2>/dev/null || true)"
    fi
    if [ -z "${serial}" ] && [ -r /etc/machine-id ]; then
        serial="$(tr -d ' \t\r\n' < /etc/machine-id 2>/dev/null || true)"
    fi
    serial="$(printf '%s' "${serial}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
    if [ "${#serial}" -ge 6 ]; then
        printf '%s\n' "${serial: -6}"
    elif [ -n "${serial}" ]; then
        printf '%s\n' "${serial}"
    else
        printf 'board\n'
    fi
}

# 1. Ensure unique per-board BLE identity before rv1126-bt-gatt.service starts.
if [ ! -s "${BLE_ENV}" ] || ! grep -q '^RV1126_BLE_NAME=.\+' "${BLE_ENV}" 2>/dev/null; then
    code="$(derive_board_code)"
    mkdir -p "$(dirname "${BLE_ENV}")"
    printf 'RV1126_BLE_NAME=stouch-conllect-%s\n' "${code}" > "${BLE_ENV}"
    chmod 0644 "${BLE_ENV}"
fi

# 2. Ensure cedar_heap.ko is registered in depmod and loaded.
krel="$(uname -r)"
if [ -f "/lib/modules/${krel}/extra/cedar_heap.ko" ]; then
    if [ ! -f "/lib/modules/${krel}/modules.dep" ] || ! grep -q 'cedar_heap.ko' "/lib/modules/${krel}/modules.dep" 2>/dev/null; then
        depmod -a "${krel}" 2>/dev/null || true
    fi
fi
if [ -x /opt/collector_board_service/drivers/load_cedar_heap.sh ]; then
    /opt/collector_board_service/drivers/load_cedar_heap.sh || true
fi

# 3. Install recording-aware fstrim guard once on real OS (dpkg-divert).
if [ -f /usr/sbin/fstrim ] && [ -f /opt/collector_board_service/drivers/install_fstrim_guard.py ]; then
    if head -c 4 /usr/sbin/fstrim 2>/dev/null | grep -q $'\x7fELF'; then
        /usr/bin/python3 -ISB /opt/collector_board_service/drivers/install_fstrim_guard.py || true
    fi
fi

# 4. Ensure SD mount point exists and trigger hotplug if a card is inserted.
mkdir -p /mnt/sdcard
udevadm control --reload-rules 2>/dev/null || true
if [ -b /dev/mmcblk1p1 ] && [ -x /usr/local/sbin/rv-sdcard-hotplug.sh ]; then
    /usr/local/sbin/rv-sdcard-hotplug.sh add mmcblk1p1 || true
fi

# Mark first-boot initialization complete so subsequent boots skip this unit (saves ~3.3s).
mkdir -p /var/lib
touch /var/lib/stouch-firstboot.done
