# STOUCH-H618 固件构建与 USB 一键烧录工具

专用于 **STOUCH-H618 自研板（Allwinner H618 / LPDDR3 / 16 GB eMMC / AIC8800 Wi-Fi & BLE）** 的原生全志 IMAGEWTY 固件构建与跨平台（Windows / Ubuntu）烧录工具。

## 核心特性

- **原厂全志多分区 IMAGEWTY 固件**：完整保留原厂 LPDDR3 Boot0、U-Boot、FES1、内核（`5.4.125`）和设备树，预装离线 Collector SDK、板端采集服务、BLE GATT 控制服务、本机内核重编的 `cedar_heap.ko`（CedarVE 硬件转码）及 `exfatprogs`。
- **防误刷旧款 KickPi K2B**：ADB 模式下强制校验 `/proc/device-tree/model`（拦截 `KICKPI K2B`）与 `/proc/device-tree/dram/dram_para[01] == 7`（LPDDR3，拦截 DDR3）。
- **双烧录模式**：
  - `full_erase`（整盘擦除）：空白板首次烧录 / 救砖；
  - `keep_data`（保留用户数据）：保留 `/dev/mmcblk0p5`（`UDISK/userdata`），首次启动脚本仅在分区无文件系统时才格式化。
- **单板唯一 BLE 标识**：首次启动根据每块板的 `sunxi_chipid` 自动生成 `stouch-conllect-<6位码>`。
- **自动开机验收**：烧录重启后自动核验根分区 7 GiB 扩容、四大核心服务 `active`、原厂 `aic8800-ble-uart` 已停用、固件版本、BLE 标识、CedarVE 硬件编解码及 `mkfs.exfat`。

## 图形界面使用

- **Ubuntu**：进入 `Ubuntu/` 目录，运行 `./start.sh`
- **Windows**：进入 `Windows/` 目录，双击 `start.cmd`（自带离线 Python/Tk、ADB、OpenixCLI、zstd；若首次使用 FEL 模式未识别驱动，请用 Zadig 为 `VID_1F3A&PID_EFE8` 安装 WinUSB 驱动，或使用全志原厂 PhoenixSuit 交叉恢复）

## 命令行使用

```bash
# 1. 离线校验固件（SHA-256 + IMAGEWTY + 4 分区校验和 + 5 分区 MBR）
python3 flash_stouch_h618.py check ../firmware/manifest.json

# 2. 只读查看当前连接的板子状态
python3 flash_stouch_h618.py status

# 3. 设备与固件预检（不重启不写盘）
python3 flash_stouch_h618.py flash ../firmware/manifest.json --dry-run

# 4. ADB 校验自研板并免按键进 FEL 烧录（默认 full_erase，升级可加 --mode keep_data）
python3 flash_stouch_h618.py flash ../firmware/manifest.json --mode full_erase

# 5. 空白板首刷 / 救砖（按住 FEL 键短按 RESET 进 FEL 后执行）
python3 flash_stouch_h618.py flash-fel auto ../firmware/manifest.json --mode full_erase
```

## 自动化重打固件镜像（无需 sudo）

```bash
python3 build_stouch_image.py \
  --stock-image /path/to/h618_dragonboard_p1_uart0-ds-hx1x-server-2026-09-07.img \
  --sdk-dir /path/to/collector-sdk \
  --out-dir ./dist/STOUCH-H618-V0.1.1/firmware \
  --openixcli /path/to/openixcli
```
