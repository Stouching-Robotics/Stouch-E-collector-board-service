"""Read-only RV1126B first-boot checks. No commands are taken from the image."""
from __future__ import annotations

import json
import re
import shlex

# One short ADB shell request per poll. Read only the tail of the installer log
# and the relevant status fields. The target image includes Debian Python 3.
PROBE = 'python3 -B -c ' + shlex.quote(r'''
import json, subprocess
from pathlib import Path
data = Path("/userdata/ego-autoinstall")
def read(name):
    try:
        return json.loads((data / name).read_text())
    except FileNotFoundError:
        return {}
def cmd(*args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
done = read("completed.json")
result = dict(boot=boot, done=done, failed=read("failed.json"),
              unit=cmd("systemctl", "is-active", "ego-firstboot-install.service"))
if done:
    result["manifest"] = read("package/RELEASE.json")
    journal = cmd("journalctl", "-b", "-u", "ego-firstboot-install.service", "-o", "cat", "--no-pager", "-n", "20")
    result["skipped"] = "ego installer: already completed; skipping" in journal.splitlines()
    status = read("/run/rv_capture_hub/status.json")
    collector = status.get("collector") or {}
    result.update(status_boot=status.get("boot_id"), collector_boot=collector.get("boot_id"),
                  service=collector.get("service_version"), sdk=collector.get("sdk_version"),
                  state=collector.get("state") or status.get("state"),
                  active=cmd("systemctl", "is-active", "rv_board_recorder.service",
                             "rv1126-bt-gatt.service", "bluetooth.service").splitlines())
    result["powered"] = cmd("busctl", "get-property", "org.bluez", "/org/bluez/hci0",
                            "org.bluez.Adapter1", "Powered")
    result["advertising"] = cmd("busctl", "get-property", "org.bluez", "/org/bluez/hci0",
                                "org.bluez.LEAdvertisingManager1", "ActiveInstances")
else:
    result["expanded"] = (data / "unpacked.tmp").is_dir()
    result["package"] = (data / "package/RELEASE.json").is_file()
    try:
        with (data / "install.log").open("rb") as log:
            log.seek(max(0, log.seek(0, 2)-4096))
            result["tail"] = log.read().decode(errors="replace")
    except FileNotFoundError:
        pass
print(json.dumps(result, ensure_ascii=True))
''')


def parse_probe(reply):
    if reply.returncode:
        raise OSError('ADB 暂时无法读取板端状态')
    try:
        status = json.loads(reply.stdout)
    except ValueError:
        raise OSError('未读到完整安装状态，请检查 ADB 权限和系统启动情况') from None
    if not isinstance(status, dict) or not status.get('boot'):
        raise OSError('未读到本次启动标识')
    return status


def check_image(image):
    if not (image.version and image.release and re.fullmatch('[0-9a-f]{64}', image.payload_sha)):
        raise ValueError('无法核对目标版本或安装包，请保留配套的 build-report.json 或选择完整发布 ZIP')


def installation(status):
    log = status.get('tail', '')
    if '[SELF-CHECK]' in log:
        return 87, '自动安装 · 板端自检'
    if 'Installing Board Service' in log:
        return 85, '自动安装 · 配置采集服务'
    if 'Installing Collector SDK' in log:
        return 83, '自动安装 · 部署 SDK'
    if status.get('package'):
        return 81, '自动安装 · 安装依赖和采集程序'
    if status.get('expanded'):
        return 79, '自动安装 · 解压并校验文件'
    if 'SPACE prepared' in log:
        return 77, '自动安装 · 校验离线安装包'
    if log or status.get('unit') == 'activating':
        return 75, '自动安装 · 准备系统和磁盘空间'
    return 73, '首次开机 · 等待自动安装服务'


class Acceptance:
    """Only a matching installation followed by a proven reboot can pass."""
    def __init__(self, image):
        check_image(image)
        self.image = image
        self.completed_boot = None
        self.rebooted = False
        self.versions = ''

    def advance(self, status):
        failed = status.get('failed')
        if failed:
            raise ValueError('自动安装失败，' + str(failed.get('error') or '请查看板端 install.log')[:300])
        done = status.get('done')
        if not done:
            if status.get('unit') == 'failed':
                raise ValueError('自动安装服务失败，请查看板端 ego-firstboot-install.service 和 install.log')
            return installation(status)

        image = self.image
        if done.get('complete') is not True or done.get('payload_sha256') != image.payload_sha:
            raise ValueError('安装完成标记与所选镜像的安装包 SHA-256 不匹配')
        release = done.get('release', '')
        if (not re.fullmatch(re.escape(image.release) + r'-\d{8}-\d{6}', release)
                or image.install_id and release != image.install_id):
            raise ValueError('板端安装批次与所选镜像不匹配，读到 ' + release)
        manifest = status.get('manifest') or {}
        sdk = image.sdk_ref or manifest.get('sdk_ref')  # Older reports omit sdk_ref.
        if not sdk or manifest.get('version') != image.version or manifest.get('sdk_ref') != sdk:
            raise ValueError('板端安装清单中的采集服务或 SDK 版本与镜像不符')

        # On a slow host the whole first boot may be missed. The current boot's
        # installer explicitly records when it skipped a prior successful install.
        # A USB disconnect (or the pre-flash reboot to Loader) proves nothing.
        boot = status['boot']
        if self.completed_boot is None:
            self.completed_boot = boot
        if boot == self.completed_boot and not status.get('skipped') and not self.rebooted:
            return 90, '自动安装通过 · 等待板子自动重启'
        self.rebooted = True
        if status.get('status_boot') != boot or status.get('collector_boot') not in (None, boot):
            return 94, '重启已确认 · 等待本次启动的采集服务'
        service, running_sdk = status.get('service'), status.get('sdk')
        if not service or not running_sdk:
            return 95, '重启已确认 · 等待采集服务上报版本'
        if (service, running_sdk) != (image.version, sdk):
            raise ValueError(f'运行版本不符，期望采集服务 {image.version}、SDK {sdk}，实际 {service}、SDK {running_sdk}')
        self.versions = f'采集服务 {service}  ·  SDK {sdk}'
        active = status.get('active', [])
        for i, name in enumerate(('采集服务', '蓝牙 GATT', '蓝牙服务')):
            if i >= len(active) or active[i] != 'active':
                return 97, '版本通过 · 等待' + name + '启动'
        if status.get('state') not in ('IDLE', 'RECORDING'):
            return 97, '版本通过 · 等待采集服务就绪'
        if status.get('powered') != 'b true' or not re.fullmatch(r'y [1-9]\d*', status.get('advertising', '')):
            return 99, '版本通过 · 等待蓝牙广播就绪'
        return 100, '验收通过 · ' + self.versions
