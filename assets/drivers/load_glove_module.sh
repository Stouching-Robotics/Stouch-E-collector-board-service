#!/bin/sh
set -eu
[ ! -d /sys/module/cdc_acm ] || exit 0
[ -f /opt/collector_board_service/drivers/cdc_acm.ko ] || exit 0
exec /usr/sbin/insmod /opt/collector_board_service/drivers/cdc_acm.ko
