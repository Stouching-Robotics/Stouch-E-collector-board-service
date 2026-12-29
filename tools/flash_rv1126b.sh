#!/usr/bin/env bash
set -euo pipefail

TOOLS_DIR="$(cd "$(dirname "$0")" && pwd)"
UPGRADE_TOOL="${TOOLS_DIR}/linux/upgrade_tool_v2.17/upgrade_tool"

usage() {
    cat <<'EOF'
RV1126B Linux 一键烧录脚本（内置 Rockchip upgrade_tool v2.17）

用法:
  ./flash_rv1126b.sh <update.img | RV1126B_Collector_SDK_Image_*.zip> [--reboot-loader | --inspect]
  ./flash_rv1126b.sh --list

参数说明:
  <镜像路径>       直接传入 update.img，或直接传入 Release 下载的 .zip 压缩包（自动解压并校验 SHA-256）
  --reboot-loader  烧录前先通过 ADB 将已开机的开发板重启进入 Loader 烧录模式
  --inspect        只读验收已安装的系统，不重启、不写盘
  --list           仅检测当前 USB 连接的 Rockchip Loader / Maskrom 设备
  -h, --help       显示本帮助

示例:
  ./tools/flash_rv1126b.sh ./dist_image/RV1126B_Collector_SDK_Image_v0.3.12-R3.zip
  ./tools/flash_rv1126b.sh ./update.img --reboot-loader
EOF
}

[ -x "$UPGRADE_TOOL" ] || { echo "[ERROR] 缺少内置烧录工具: $UPGRADE_TOOL" >&2; exit 1; }
if [ $# -eq 0 ]; then exec bash "$TOOLS_DIR/start.sh"; fi

RUN_TOOL() {
    if [ "$(id -u)" -eq 0 ]; then
        "$UPGRADE_TOOL" "$@"
    else
        sudo "$UPGRADE_TOOL" "$@"
    fi
}

if [ "$1" = "-h" ] || [ "$1" = "--help" ]; then
    usage
    exit 0
fi

if [ "$1" = "--list" ]; then
    RUN_TOOL ld
    exit 0
fi

exec /usr/bin/python3 -B "$TOOLS_DIR/rv1126b_cli.py" "$@"
