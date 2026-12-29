# Stouch Collector Board Service · 自研 STOUCH-H618

**STOUCH-H618-V0.1.1** · Allwinner H618 · LPDDR3 2 GB · 16 GB eMMC · AIC8800 · Collector SDK v0.3.14

板端服务负责设备状态监测、多传感器录制、存储管理和蓝牙控制。可通过 Android 客户端选择设备、预览画面、启动或停止录制。

## 选择板型

先核对板卡型号和内存类型，再进入对应的版本页。每个板型使用独立分支和发行包。

| 采集板 | 硬件识别 | 源码 | 镜像和工具 | SDK |
| --- | --- | --- | --- | --- |
| **Luckfox Aura RV1126B** | RV1126B · eMMC · Debian 13 | [main](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/tree/main) | [v0.3.13](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/tag/v0.3.13) | v0.3.10 |
| **自研 STOUCH-H618** | Allwinner H618 · LPDDR3 2 GB · 16 GB eMMC · AIC8800 | [STOUCH-H618](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/tree/STOUCH-H618) | [STOUCH-H618-V0.1.1](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/tag/STOUCH-H618-V0.1.1) | v0.3.14 |
| **KickPi K2B** | Allwinner H618 · DDR3 · eMMC | [H618](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/tree/H618) | [H618-v0.2.8](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/tag/H618-v0.2.8) | v0.3.10 |

## 下载与烧录

> [!WARNING]
> **本页仅适用于 自研 STOUCH-H618。** 自研 STOUCH-H618 使用 LPDDR3，KickPi K2B 使用 DDR3。两种 H618 板的镜像、引导文件和烧录工具不能混用。写入整盘镜像会覆盖板上已有数据，请先备份。

下载本板型的系统镜像，再按电脑系统选择一份烧录工具。工具中不含系统镜像。

| 文件 | 大小 | 选择方式 |
| --- | ---: | --- |
| [系统镜像 ZIP](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/STOUCH-H618-V0.1.1/STOUCH-H618_Collector_SDK_Image_STOUCH-H618-V0.1.1.zip) | 316.3 MiB | 自研 STOUCH-H618 专用 |
| [Windows x64 烧录工具](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/STOUCH-H618-V0.1.1/STOUCH-H618_Flasher_Windows_x64_STOUCH-H618-V0.1.1.zip) | 26.4 MiB | 解压后运行 `start.cmd` |
| [Ubuntu x86_64 烧录工具](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/STOUCH-H618-V0.1.1/STOUCH-H618_Flasher_Ubuntu_x86_64_STOUCH-H618-V0.1.1.tar.gz) | 31.7 MiB | 解压后运行 `./start.sh` |

1. 下载 [SHA256SUMS](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/STOUCH-H618-V0.1.1/SHA256SUMS) 并核对两个文件。Linux 可在下载目录运行 `sha256sum -c --ignore-missing SHA256SUMS`，Windows 可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 逐个核对。
2. 解压烧录工具，用支持数据传输的 USB 线连接目标板，确认板型后再继续。将固件 ZIP 完整解压，保留 `manifest.json`、`.img.zst` 和 `SHA256SUMS`，按包内《烧录操作手册》选择固件并完成写入。等待首次启动后的自动验收。
3. 全程保持供电和 USB 连接。等待工具报告成功，再打开 [Android 控制端](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app) 扫描设备。核对板端版本、传感器状态和存储空间，完成一段短录制。

[查看本板型烧录指南](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/blob/STOUCH-H618-V0.1.1/tools/stouch_h618_flash/README.md)

## 源码与组件

```bash
git clone --branch STOUCH-H618 --single-branch --recurse-submodules https://github.com/Stouching-Robotics/Stouch-E-collector-board-service.git
cd Stouch-E-collector-board-service
```

`sdk/` 为 Git 子模块，固定到 [Collector SDK v0.3.14](https://github.com/Stouching-Robotics/Stouch-E-collector-sdk/tree/v0.3.14)。账号须有两个私有仓库的读取权限。已克隆仓库时，请运行 `git submodule update --init --recursive`。GitHub 自动生成的源码 ZIP 不包含子模块文件。

| 路径 | 用途 |
| --- | --- |
| [board_recorder.py](board_recorder.py) · [board_hardware.py](board_hardware.py) | 录制服务与板级硬件适配 |
| [sdk/](https://github.com/Stouching-Robotics/Stouch-E-collector-sdk/tree/v0.3.14) · [sdk_version.json](sdk_version.json) | 采集 SDK 与版本锁 |
| [assets/systemd/](assets/systemd/) | 录制、蓝牙和存储服务配置 |
| [build_board_installer.py](build_board_installer.py) | 板端安装包构建 |
| [build_stouch_release.py](build_stouch_release.py) | 自研板离线烧录工具打包 |
| [tools/](tools/) · [tests/](tests/) | 烧录工具、诊断工具与自动化测试 |

[本版更新](CHANGELOG.md) · [桌面采集客户端](https://github.com/Stouching-Robotics/Stouch-E-collector-pc-ui) · [Android 蓝牙控制端](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app)
