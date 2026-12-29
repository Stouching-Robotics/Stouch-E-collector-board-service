#!/bin/sh
set -eu
[ ! -c /dev/cedar_heap ] || exit 0
if modprobe cedar_heap 2>/dev/null; then
    exit 0
fi
[ -f /opt/collector_board_service/drivers/cedar_heap.ko ] || exit 0
exec /usr/sbin/insmod /opt/collector_board_service/drivers/cedar_heap.ko
