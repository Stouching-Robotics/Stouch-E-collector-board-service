#!/bin/bash
# Hotplug mount/unmount helper for Allwinner H618 external SD card (/dev/mmcblk1*).
# Always invoked via systemd units so mount/umount executes in the root mount
# namespace (systemd-udevd uses PrivateMounts=yes).
set -euo pipefail

MOUNT_POINT="/mnt/sdcard"
LOCK_FILE="/run/rv-sdcard-hotplug.lock"

exec 9>"$LOCK_FILE"
flock -w 10 9

is_root_mmc() {
    local root_src
    root_src="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
    [[ "$root_src" == /dev/mmcblk1* ]]
}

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

cleanup_stale_kickpi_mounts() {
    local mdev mmp
    while read -r mdev mmp; do
        [[ -n "${mmp:-}" ]] || continue
        if [[ ! -b "$mdev" ]] || ! stat -f "$mmp" >/dev/null 2>&1; then
            umount -l "$mmp" 2>/dev/null || true
            logger -t rv-sdcard-hotplug "Detached stale KickPi SD mount ($mdev -> $mmp)"
        fi
    done < <(awk '$2 ~ /^\/mnt\/sd\/mmcblk1/ { print $1, $2 }' /proc/mounts 2>/dev/null || true)
}

do_cleanup() {
    is_root_mmc && return 0
    local src
    src="$(current_mount_source)"
    if [[ -n "$src" ]] && { [[ ! -b "$src" ]] || ! stat -f "$MOUNT_POINT" >/dev/null 2>&1; }; then
        umount -l "$MOUNT_POINT" 2>/dev/null || true
        logger -t rv-sdcard-hotplug "Detached stale SD mount ($src -> $MOUNT_POINT)"
    fi
    cleanup_stale_kickpi_mounts
}

do_remove() {
    is_root_mmc && return 0
    local devname="${1:-}"
    local src
    src="$(current_mount_source)"
    if [[ -n "$src" ]]; then
        if [[ -n "$devname" && "$src" == "/dev/$devname" ]] || [[ ! -b "$src" ]] || ! stat -f "$MOUNT_POINT" >/dev/null 2>&1; then
            umount -l "$MOUNT_POINT" 2>/dev/null || true
            logger -t rv-sdcard-hotplug "Unmounted removed SD card ($src -> $MOUNT_POINT)"
        fi
    fi
    cleanup_stale_kickpi_mounts
}

do_add() {
    is_root_mmc && exit 0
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

    cleanup_stale_kickpi_mounts
    mkdir -p "$MOUNT_POINT"

    local existing_mp
    existing_mp="$(awk -v d="$dev" '$1 == d && $2 != "/mnt/sdcard" { print $2; exit }' /proc/mounts 2>/dev/null || true)"
    if [[ -n "$existing_mp" ]] && mountpoint -q "$existing_mp"; then
        mount --bind "$existing_mp" "$MOUNT_POINT"
    else
        case "$fstype" in
            exfat|vfat|msdos)
                mount -t "$fstype" -o rw,noatime,uid=1000,gid=1000,fmask=0000,dmask=0000 "$dev" "$MOUNT_POINT" \
                    || mount -t "$fstype" -o rw,noatime "$dev" "$MOUNT_POINT"
                ;;
            ext4|ext3|ext2)
                mount -t "$fstype" -o rw,noatime "$dev" "$MOUNT_POINT"
                ;;
            *)
                mount -o rw,noatime "$dev" "$MOUNT_POINT"
                ;;
        esac
    fi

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
