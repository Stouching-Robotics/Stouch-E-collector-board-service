# K2B USB 烧录工具（H618 / DDR3 / eMMC）

一根 Type-C 数据线 + 采集镜像 + 本工具，即可把 KICKPI K2B 刷成 / 升级为采集系统。
不依赖 PhoenixSuit / KickPiSuit，也不再需要约 1.3 GB 的原厂 Android 包。

## 两种烧录方式（自动选择）

| 板上当前系统 | 方式 | 是否需按键 |
|---|---|---|
| 已装采集系统（Ubuntu，带内存救援） | USB 内存救援：板子重启进 RAM 救援，经 ADB 接收压缩镜像、写盘并回读 SHA-256 | 否 |
| 旧版 Ubuntu（无内存救援） | ADB 执行 `reboot efex` 免按键进 FEL → OpenixCLI raw `logic-offset` 整盘写入 | 不稳定时按住 FEL 再短按 RESET |
| 原厂 Android | `adb reboot efex` 进入 FEL → OpenixCLI raw `logic-offset` 整盘写入 | 不稳定时按住 FEL 再短按 RESET |
| 已在 FEL / 无法开机 | 选择「按键进入 FEL」，OpenixCLI raw 写入 | 是 |

FEL 识别规则：只接受 **稳定 ≥2 秒** 的 Boot ROM 接口（`1f3a:efe8`，bcdDevice `02b3`），
开机时一闪而过的 U-Boot `ffff` 接口不再被误判为烧录模式；多板、端口变化、芯片 SID 变化都会停止。

## Windows 目标核对与 R2 镜像

- Windows 手动 FEL 时只连接一块板，断开其他 ADB 设备，全程保持原 USB 口。Windows PowerShell 需要提供 Get-PnpDevice 和 Get-PnpDeviceProperty。工具通过设备管理器中的位置路径识别 USB 控制器、集线器及端口，并核对 Ubuntu 设备实例中的 ADB 序列号。Android 自动首刷还会比较重启前后的物理端口。
- 多板、位置路径不可用或确认后换口时会停止。刷完后若只出现其他端口的板子，会等待原板并在超时后提示“未确认”。先检查目标板是否已经启动及驱动状态，勿直接重复烧录。手动 FEL 使用端口关联，操作期间请勿在同一端口替换设备。
- 采集镜像使用 H618-v0.2.8 与 SDK v0.3.10，并沿用 R2 网络配置。普通网络和 DNS 由 NetworkManager、systemd-resolved 提供，空配置的 hostapd 与独立 dnsmasq 默认停用。新清单标记 k2b-client-v1，刷后会核对这四个服务及热点的自启状态。旧镜像沿用旧验收项。
- 构建时只处理暂存的 ext4 普通文件，保留热点软件。发现已配置的热点或 DHCP 规则时请先核对定制镜像。已经刷好的设备不会因为换用新版工具而自动改变服务配置。

## 使用

保留 k2b-flasher 和 release 为同级目录，工具会自动读取清单和压缩镜像。离线检查或 FEL 首刷需预留 4 GiB 临时空间。Linux 请安装 Python 3、Tk、adb、zstd 和 libusb。

Linux 运行 `./start.sh`，Windows 双击 `start.cmd`（自带 Python/ADB/OpenixCLI/zstd，无需安装）。

命令行：

    python3 flash_h618_usb.py check  <发布目录或 h618-single-flash.json>        # 离线校验，不碰设备
    python3 flash_h618_usb.py --serial h618-xxxxxx status                      # 只读查看
    python3 flash_h618_usb.py --serial h618-xxxxxx flash <发布目录> --dry-run   # 设备预检，不重启不写盘
    python3 flash_h618_usb.py --serial h618-xxxxxx flash <发布目录>             # 自动选择方式并烧录
    python3 flash_h618_usb.py flash-fel auto <发布目录>                          # 按键进 FEL 首刷

写盘前会显示目标板、镜像和方式并要求确认；`--yes` 必须同时指定序列号或物理端口。
完成后自动开机验收：根分区 `/dev/mmcblk0p1` 已扩容、采集/蓝牙/ADB 服务 active、
服务与 SDK 版本、清单中的 SDK 修复文件哈希、eMMC 中 Ubuntu Boot1 哈希。

## 引导包

`k2b-ddr3.boot`（2.09 MB）由原厂 Android IMAGEWTY 精简而来，仅含 OpenixCLI 0.2.4 初始化 DRAM、
启动 FES 和安装引导所需的 8 个组件（board/config/sunxi/boot0_sdcard/u-boot/fes1/boot_package/sunxi_mbr），
内容与实刷成功所用完整包逐字节一致，Boot1 替换为本 Ubuntu 镜像的 Boot1。
可用 `--android-boot-firmware <原厂完整包>` 回退到完整包路径。

> 精简引导包尚未实机首刷验证；Ubuntu 内存救援路径已实刷通过。

## 文件

| 文件 | 作用 |
|---|---|
| `flash_h618_usb.py` | 命令行入口与烧录流程 |
| `k2b_gui.py` | Tk 图形界面（与命令行共用全部检查） |
| `k2b_usb.py` | ADB / FEL 枚举与目标绑定 |
| `k2b_network.py` | 构建时配置采集系统的网络服务自启 |
| `k2b_image.py` | 镜像清单、zstd、校验 |
| `k2b_boot.py` | 引导包校验 / 由原厂包生成 |
| `h618-usb-flash.py`、`h618-ram-rescue-init` | 板端内存救援程序（打进镜像） |
| `build_single_image.py`、`collect_arm_runtime.sh` | 构建单分区镜像 |
| `test_k2b_offline.py` | 离线单测：`python3 -B -m unittest test_k2b_offline` |
| `bin/linux`、`bin/windows` | 第三方可执行文件（版本见 `SHA256SUMS`，许可证随附） |
