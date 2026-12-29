#!/bin/bash
# Hotplug mount/unmount helper for RV1126B external SD card (/dev/mmcblk1*).
# Always invoked via systemd units so mount/umount executes in the root mount
# namespace (systemd-udevd uses PrivateMounts=yes).
set -euo pipefail

MOUNT_POINT="/mnt/sdcard"
LOCK_FILE="/run/rv-sdcard-hotplug.lock"

exec 9>"$LOCK_FILE"
flock -w 10 9

current_mount_source() {
    awk -v mp="$MOUNT_POINT" '$2 == mp { print $1; exit }' /proc/mounts 2>/dev/null || true
}

mount_healthy() {
    local src
    src="$(current_mount_source)"
    [[ -n "$src" ]] || return 1
    [[ -b "$src" ]] || return 1
    stat -f "$MOUNT_POINT" >/dev/null 2>&1 || return 1
    ls "$MOUNT_POINT" >/dev/null 2>&1 || return 1
    return 0
}

do_cleanup() {
    local src
    src="$(current_mount_source)"
    [[ -n "$src" ]] || return 0
    if [[ ! -b "$src" ]] || ! stat -f "$MOUNT_POINT" >/dev/null 2>&1; then
        umount -l "$MOUNT_POINT" 2>/dev/null || true
        logger -t rv-sdcard-hotplug "Detached stale SD mount ($src -> $MOUNT_POINT)"
    fi
}

do_remove() {
    local devname="${1:-}"
    local src
    src="$(current_mount_source)"
    [[ -n "$src" ]] || return 0
    if [[ -n "$devname" && "$src" == "/dev/$devname" ]] || [[ ! -b "$src" ]] || ! stat -f "$MOUNT_POINT" >/dev/null 2>&1; then
        umount -l "$MOUNT_POINT" 2>/dev/null || true
        logger -t rv-sdcard-hotplug "Unmounted removed SD card ($src -> $MOUNT_POINT)"
    fi
}

do_add() {
    local devname="${1:-}"
    [[ -n "$devname" ]] || exit 0
    local dev="/dev/$devname"
    [[ -b "$dev" ]] || exit 0

    local fstype
    fstype="$(/usr/sbin/blkid -o value -s TYPE "$dev" 2>/dev/null || true)"
    [[ -n "$fstype" ]] || exit 0

    local src
    src="$(current_mount_source)"
    if [[ -n "$src" ]]; then
        if [[ "$src" == "$dev" ]] && mount_healthy; then
            exit 0
        fi
        if [[ ! -b "$src" ]] || ! mount_healthy; then
            umount -l "$MOUNT_POINT" 2>/dev/null || true
        else
            # Another healthy block device is already mounted at /mnt/sdcard.
            exit 0
        fi
    fi

    mkdir -p "$MOUNT_POINT"
    case "$fstype" in
        exfat|vfat|msdos)
            mount -t "$fstype" -o rw,noatime,uid=1001,gid=1001,umask=000 "$dev" "$MOUNT_POINT"
            ;;
        ext4|ext3|ext2)
            mount -t "$fstype" -o rw,noatime "$dev" "$MOUNT_POINT"
            ;;
        *)
            mount -o rw,noatime "$dev" "$MOUNT_POINT"
            ;;
    esac
    mkdir -p "$MOUNT_POINT/rv_collect" 2>/dev/null || true
    logger -t rv-sdcard-hotplug "Mounted SD card $dev ($fstype) at $MOUNT_POINT"
}

case "${1:-}" in
    add)
        do_add "${2:-}"
        ;;
    remove)
        do_remove "${2:-}"
        ;;
    cleanup)
        do_cleanup
        ;;
    *)
        echo "Usage: $0 {add <dev>|remove [dev]|cleanup}" >&2
        exit 2
        ;;
esac
