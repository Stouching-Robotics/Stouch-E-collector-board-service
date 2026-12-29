#!/bin/bash
# Fast AIC8800 Bluetooth UART attach (optimized reset/settle timings for STOUCH-H618).
set +e
RFKILL0=/sys/class/rfkill/rfkill0/state
BTWRITE=/proc/bluetooth/sleep/btwrite

[ -f "$RFKILL0" ] && echo 0 > "$RFKILL0"
[ -f "$BTWRITE" ] && echo 0 > "$BTWRITE"
sleep 0.1
[ -f "$RFKILL0" ] && echo 1 > "$RFKILL0"
[ -f "$BTWRITE" ] && echo 1 > "$BTWRITE"
sleep 0.15

rfkill unblock bluetooth 2>/dev/null || true

if ! hciconfig hci0 2>/dev/null | grep -q "UP RUNNING"; then
    if pgrep -x hciattach >/dev/null 2>&1; then
        killall hciattach 2>/dev/null || true
        sleep 0.1
    fi
    hciattach -s 1500000 /dev/ttyS1 any 1500000 flow nosleep
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        hciconfig hci0 up 2>/dev/null && break
        sleep 0.1
    done
else
    hciconfig hci0 up 2>/dev/null || true
fi

# Run Wi-Fi/BT coexistence PTA tuning asynchronously so bluetoothd starts immediately.
if [ -x /usr/local/sbin/aic8800-pta.sh ]; then
    /usr/local/sbin/aic8800-pta.sh >/dev/null 2>&1 &
fi
exit 0
