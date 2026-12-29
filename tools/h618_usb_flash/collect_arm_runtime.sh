#!/bin/sh
set -eu
work=$1
tree="$work/tree"
mkdir -p "$tree/usr/bin" "$tree/usr/lib/aarch64-linux-gnu"
for name in adbd bash python3.10 zstd; do
    cp -L "/usr/bin/$name" "$tree/usr/bin/$name"
done
cp -a /usr/lib/python3.10 "$tree/usr/lib/python3.10"
find "$tree/usr/lib/python3.10" -type d \( -name __pycache__ -o -name site-packages -o -name dist-packages \) -prune -print | while IFS= read -r dir; do
    find "$dir" -depth -delete
done
ldd /usr/bin/bash /usr/bin/python3.10 /usr/bin/zstd /usr/lib/python3.10/lib-dynload/*.so |
    awk '/=> \// {print $3} $1 ~ /^\// && $2 ~ /^\(0x/ {print $1}' | sort -u >"$work/libraries"
while IFS= read -r path; do
    case "$path" in
        */aarch64-linux-gnu/*) dest="$tree/usr/lib/aarch64-linux-gnu/${path##*/}" ;;
        */ld-linux-aarch64.so.1) dest="$tree/usr/lib/ld-linux-aarch64.so.1" ;;
        *) echo "Unsupported runtime library path $path" >&2; exit 1 ;;
    esac
    cp -L "$path" "$dest"
done <"$work/libraries"
test -x "$tree/usr/lib/ld-linux-aarch64.so.1"
tar -czf "$work/arm-runtime.tar.gz" -C "$tree" usr
