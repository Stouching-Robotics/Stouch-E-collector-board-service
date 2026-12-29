"""Linux command-line entry using the same preflight checks and acceptance as Tk."""
import argparse
import sys
import subprocess

import rv1126b_flash as flash


def main():
    parser = argparse.ArgumentParser(description='RV1126B 整包烧录和自动验收')
    parser.add_argument('image', help='update.img 或发布 ZIP')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--reboot-loader', action='store_true', help='允许从空闲 ADB 重启到 Loader')
    group.add_argument('--inspect', action='store_true', help='只读验收已安装的系统')
    args = parser.parse_args()

    def notify(msg, pct):
        print((f'[{pct:3}%] ' if pct is not None else '') + msg, flush=True)

    def confirm(dev, image, digest):
        if dev.mode == 'ADB' and not args.reboot_loader:
            raise ValueError('ADB 模式需显式指定 --reboot-loader，尚未写盘')
        print(f'{dev.label}，目标版本 {image.version}，将清空 eMMC。', flush=True)
        return True

    try:
        image = flash.describe(args.image)
        if args.inspect:
            flash.inspect_installed(image, None, notify, lambda: False)
        else:
            flash.execute(image, True, notify, lambda: False, confirm)
    except flash.Cancelled:
        print('已取消，未写盘', file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
