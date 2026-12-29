# SD/TF 卡写速与假死检测工具（Windows + Linux 窗口版）

零第三方依赖（仅用 Python 标准库 + `tkinter`），用于检测 SD/TF 卡是否健康、真实持续写速是否达标，以及是否存在周期性假死（如写满缓存后假死 4~6 秒）。

## 运行方式

- **Windows 电脑**：双击 `run_windows.bat`（或在终端运行 `python sd_card_tester.py`）
  - 如需发给无 Python 环境的同事，在 Windows 上双击 `build_windows_exe.bat` 即可一键生成单文件 `dist\SD_Card_Tester.exe`。
- **Linux 电脑**：执行 `./run_linux.sh`（或 `python3 sd_card_tester.py`）
- **无窗口命令行模式**：
  ```bash
  python3 sd_card_tester.py --cli /media/lyldev/1EED-FFE4 --size-mb 200 --export-dir /tmp/sd_report
  ```

## 核心原理与测试项

1. **绕过操作系统缓存直写**：
   - Windows 使用 Win32 `CreateFileW` + `FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH`；
   - Linux 使用 `O_DIRECT` + 页对齐缓冲；
   - 写入不可压缩随机数据，避免被内存缓存或主控压缩掩盖假死。
2. **实时双图可视化**：
   - 上图：实时写入速度曲线（MB/s）与合格线对比；
   - 下图：逐块写入延迟分布（绿色正常、橙色卡顿 ≥200ms、红色假死 ≥1000ms，直接标出假死毫秒数）。
3. **冷读 SHA-256 校验 & 小块刷盘**：检测静默数据损坏、扩容假盘及元数据写入卡顿。
4. **安全清理 & 一键导出报告**：所有测试文件均在 `.sd_card_tester_tmp_<pid>` 临时目录中，结束或中途停止自动删除，不触碰已有文件；支持一键导出 `HTML 曲线报告 + TXT 摘要 + CSV 延迟明细`。
