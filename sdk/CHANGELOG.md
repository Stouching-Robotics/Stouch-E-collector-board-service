# Stouch Collector SDK 更新日志

## [v0.3.10] - 2026-12-21

### Added & Improved
- **硬件触发 DECXIN 腕相机通用节拍过滤与有限补帧（v5）**：
  - 针对 1280×960、30 Hz 硬件触发 DECXIN 腕部相机，在原有多帧过滤、双 `ERR+EOF` 去重与诊断开关基础上，新增受控单次最多 3 帧补帧：连续 ≥4 个稳定周期后，若出现 1～3 帧短缺口且 `PTS`/`SCR` 双硬件时钟一致、无 `BAD_SOI` 坏头及 USB 传输错误，则直接从 24 帧共享队列前槽复制上一张有效 JPEG 并在前后真实帧之间等分时间戳（补帧不参与下凸包时钟拟合，不污染时钟漂移模型）；
  - 内置严格频次熔断：单次最多补 3 帧（连缺 ≥4 帧直接报错停录），每路两次补帧至少间隔 10 秒，滚动 1 小时最多 5 次 / 15 帧，单次录制最多 20 次 / 60 帧，任一上限生效即停止补帧并暴露真实缺口；
  - `device_reports.<设备名>.frame_guard` 新增 `filled_frames`、`filled_events`、`fill_rejected`、`max_fill_consec` 与最近 32 条判定明细，并兼容读取旧版 4 字头 `libuvc.so`；同步导出通用帧率接口 `rv_guard_attach_hz` 并更新 `vendor/libuvc/` 源码及 `x86_64` / `aarch64` 原生库。
- **多版本 Ubuntu 原生库 ABI 兼容与启动自检**：
  - 使用 Ubuntu 20.04（focal）sysroot 重编 `x86_64` 原生库 `libuvc.so`、`collector-serial-reader` 及 `aarch64` 原生工具（GLIBC 上限降至 `2.17`），全面兼容 Ubuntu 20.04 / 22.04 / 24.04；
  - 新增全量 ELF ABI 校验工具 `tools/check_elf.py` 与原生构建脚本 `vendor/build_native.sh`；原生串口读进程强制 `SRDR_OK` 握手启动校验，启动异常立即暴露而非静默卡死。
- **存储落盘与媒体管道可靠性加固**：
  - 新增 `collector/core/pipe_io.py` 与 `collector/storage/durability.py`，统一加强 ffmpeg 与后台写入子进程的管道错误透传、关键数据文件 `fsync` 落盘，以及 UVC 与全志 CedarC 缓冲区边界校验。

### Fixed
- **软件同步无标定时 Ego 默认接收延迟改为 `112.0 ms`**：
  - `SyncService.configure()` 新增 `DEFAULT_SOURCE_RECEIVE_DELAY_MS = 112.0`，未加载标定文件开启软件同步时默认补偿约 112 ms 的双目编码与 USB 传输延迟（显式传入 `0.0 ms` 仍生效），解决开启软件同步后双目与 RGB 落盘错位约 112 ms 的问题。
- **修复参考目录 `sync_rows.json` 在公共窗口裁剪后的帧号偏移**：
  - `ReferenceSink.publish()` 生成 `sync_rows.json` 时，按各流 `RecordingWindow` 实际裁剪的 `excluded_before` 与公共窗口范围重映射 `camera_index` 与 `samples[stream].index`（并标注 `index_space: "reference"`），消除开录预热帧被裁掉后 `sync_rows.json` 仍指向裁剪前原始下标的问题。
- **修复录制控制器输出目录归属**：
  - `collector/apps/controller.py` 统一使用用户选定的录制目标目录返回结果与执行路径检查。
- **修复 `libuvc` `DW_TO_INT` 有符号左移未定义行为**：改为无符号 32 位移位并通过 ASan / UBSan 校验；补充 `tests/wrist_fill.c`、`tests/test_native_compat.py`、`tests/test_capture_io.py`、`tests/test_controller.py` 与软件同步默认延迟回归测试。
