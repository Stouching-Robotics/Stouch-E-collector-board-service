# Stouch Collector Board Service · Luckfox Aura RV1126B

**v0.3.13** · RV1126B · eMMC · Debian 13 · Collector SDK v0.3.10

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
> **本页仅适用于 Luckfox Aura RV1126B。** 自研 STOUCH-H618 使用 LPDDR3，KickPi K2B 使用 DDR3。两种 H618 板的镜像、引导文件和烧录工具不能混用。写入整盘镜像会覆盖板上已有数据，请先备份。

下载本板型的系统镜像，再按电脑系统选择一份烧录工具。工具中不含系统镜像。

| 文件 | 大小 | 选择方式 |
| --- | ---: | --- |
| [系统镜像 ZIP](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/v0.3.13/RV1126B_Collector_SDK_Image_v0.3.13.zip) | 830.0 MiB | Luckfox Aura RV1126B 专用 |
| [Windows x64 烧录工具](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/v0.3.13/RV1126B_Flasher_Windows_x64_v0.3.13.zip) | 28.5 MiB | 解压后运行 `start.cmd` |
| [Ubuntu x86_64 烧录工具](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/v0.3.13/RV1126B_Flasher_Ubuntu_x86_64_v0.3.13.tar.gz) | 31.7 MiB | 解压后运行 `./start.sh` |

1. 下载 [SHA256SUMS](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/releases/download/v0.3.13/SHA256SUMS) 并核对两个文件。Linux 可在下载目录运行 `sha256sum -c --ignore-missing SHA256SUMS`，Windows 可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 逐个核对。
2. 解压烧录工具，用支持数据传输的 USB 线连接目标板，确认板型后再继续。选择镜像 ZIP 或解压后的 `update.img`。点击「刷新设备」核对目标板，等待写入、自动安装、重启及验收全部完成。
3. 全程保持供电和 USB 连接。等待工具报告成功，再打开 [Android 控制端](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app) 扫描设备。核对板端版本、传感器状态和存储空间，完成一段短录制。

[查看本板型烧录指南](https://github.com/Stouching-Robotics/Stouch-E-collector-board-service/blob/v0.3.13/tools/README.md)

## 源码与组件

```bash
git clone --branch main --single-branch https://github.com/Stouching-Robotics/Stouch-E-collector-board-service.git
cd Stouch-E-collector-board-service
```

源码已包含板端所需的 Collector SDK v0.3.10，与本版系统镜像的依赖版本一致。

| 路径 | 用途 |
| --- | --- |
| [board_recorder.py](board_recorder.py) · [board_hardware.py](board_hardware.py) | 录制服务与板级硬件适配 |
| [sdk/](sdk/) · [sdk_version.json](sdk_version.json) | 采集 SDK 与版本锁 |
| [assets/systemd/](assets/systemd/) | 录制、蓝牙和存储服务配置 |
| [build_board_installer.py](build_board_installer.py) | 板端安装包构建 |
| [build_board_image.py](build_board_image.py) | RV1126B 系统镜像构建 |
| [tools/](tools/) · [tests/](tests/) | 烧录工具、诊断工具与自动化测试 |

[本版更新](CHANGELOG.md) · [桌面采集客户端](https://github.com/Stouching-Robotics/Stouch-E-collector-pc-ui) · [Android 蓝牙控制端](https://github.com/Stouching-Robotics/Stouch-E-collector-android-app)
