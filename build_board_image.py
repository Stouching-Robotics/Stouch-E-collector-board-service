#!/usr/bin/env python3
"""Build a directly flashable RV1126B auto-install firmware image (update.img).

Takes a stock Luckfox Aura RV1126B Debian 13 update.img, embeds the latest
Collector SDK + Board Service offline installer into userdata.img, installs the
first-boot systemd auto-installer (with rootfs resize guard, 100ms LED blink,
SHA-256 verification, and automatic reboot) into rootfs.img, repacks & verifies
RKFW MD5 + RKAF CRC32 + every partition SHA-256, and optionally creates a
release ZIP.

Usage:
    # Using a local stock update.img
    python3 build_board_image.py --base-image /path/to/update.img --version v0.3.13 --zip

    # Auto-downloading the official Luckfox Aura Debian 13 eMMC base image
    python3 build_board_image.py --download-base --version v0.3.13 --zip
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

SCRIPT_DIR = Path(__file__).resolve().parent
PACKER_DIR = SCRIPT_DIR / 'image_packer'
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(PACKER_DIR))

import build_board_installer  # noqa: E402
from formats import (  # noqa: E402
    afp_members,
    extract_member,
    member_digest,
    sha,
    verify_outer,
    write_afp_from_header,
    write_outer,
)

OFFICIAL_GDRIVE_FILE_ID = '13LYgA0hKE8_HXRkncPiTOWvqrN-uAdgH'
OFFICIAL_ZIP_MEMBER = 'Luckfox_Aura_Debian13_eMMC_261021/update.img'
OFFICIAL_BASE_SHA256 = 'd0829bf987f680a793af860820d76253345d276a8b48bc8477e178faa0dc593e'


def write_release_readme(dst: Path, *, release_name: str, version: str) -> None:
    guide = (SCRIPT_DIR / 'tools' / 'README.md').read_text(encoding='utf-8')
    text = (f'# {release_name}\n\n采集服务版本 **{version}**。请使用本目录的 '
            '`start.cmd`（Windows）或 `start.sh`（Linux）。\n\n' + guide)
    dst.write_text(text, encoding='utf-8')


def package_image(target: Path, release: str, files: tuple[Path, ...],
                  windows_python: Path | None = None) -> None:
    """Bundle the very same front end on both platforms, without user logs."""
    tools = SCRIPT_DIR / 'tools'
    if windows_python:
        for part in ('python.exe', 'DLLs/_tkinter.pyd', 'tcl/tcl8.6/init.tcl', 'tcl/tk8.6/tk.tcl'):
            if not (windows_python / part).is_file():
                raise ValueError(f'Incomplete Windows Python runtime: {part}')
    def add_tree(archive, folder, prefix):
        for path in sorted(folder.rglob('*')):
            rel = path.relative_to(folder)
            if (not path.is_file() or path.is_symlink() or path.suffix.lower() in ('.pyc', '.pdb')
                    or set(rel.parts) & {'__pycache__', '.pytest_cache', 'Log', 'Output', 'runtime'}):
                continue
            archive.write(path, f'{release}/{prefix}/{rel.as_posix()}')

    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for item in files:
            archive.write(item, f'{release}/{item.name}')
        for launcher in ('start.sh', 'start.cmd'):
            archive.write(tools / launcher, f'{release}/{launcher}')
        add_tree(archive, tools, 'tools')
        if windows_python:
            add_tree(archive, windows_python, 'tools/runtime/python')


def _run(argv: list[str], log_path: Path | None = None) -> str:
    res = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if log_path is not None:
        log_path.write_bytes(res.stdout)
    text = res.stdout.decode('utf-8', errors='replace')
    if res.returncode != 0:
        raise RuntimeError(f'Command failed ({res.returncode}): {" ".join(argv)}\n{text}')
    return text


class RkCrcHelper:
    def __init__(self, work: Path):
        cc = shutil.which('cc') or shutil.which('gcc')
        if not cc:
            raise RuntimeError('C compiler (gcc/cc) is required to build rk_crc')
        self.work = work
        self.binary = work / 'rk_crc'
        self.seq = 0
        _run([cc, '-O3', '-o', str(self.binary), str(PACKER_DIR / 'rk_crc.c')], work / 'crc-compile.log')

    def __call__(self, image: Path, *, append: bool = False) -> str:
        self.seq += 1
        out = _run([str(self.binary), 'append' if append else 'verify', str(image)], self.work / f'crc-{self.seq}.log')
        if 'RK_CRC_OK=' not in out:
            raise RuntimeError('RKAF CRC check did not report RK_CRC_OK')
        return out.strip()


def _download_official_base(dest_img: Path, work: Path) -> Path:
    zip_path = work / 'Luckfox_Aura_Debian13_eMMC_261021.zip'
    url = f'https://drive.usercontent.google.com/download?id={OFFICIAL_GDRIVE_FILE_ID}&export=download&confirm=t'
    print(f'[BASE] Downloading official Luckfox Aura Debian 13 eMMC base image -> {zip_path}', flush=True)
    _run(['curl', '-fL', '--retry', '3', '-o', str(zip_path), url])
    print(f'[BASE] Extracting {OFFICIAL_ZIP_MEMBER} -> {dest_img}', flush=True)
    with zipfile.ZipFile(zip_path, 'r') as zf:
        with zf.open(OFFICIAL_ZIP_MEMBER) as src, dest_img.open('wb') as dst:
            shutil.copyfileobj(src, dst, 4 * 1024 * 1024)
    zip_path.unlink(missing_ok=True)
    actual = sha(dest_img)
    if actual != OFFICIAL_BASE_SHA256:
        raise RuntimeError(f'Official base update.img SHA-256 mismatch: got {actual}, expected {OFFICIAL_BASE_SHA256}')
    print(f'[BASE] Verified official base update.img SHA-256: {actual}', flush=True)
    return dest_img


def _edit_ext4_local(img_path: Path, kind: str, files: list[dict], symlinks: list[tuple[str, str]], work: Path) -> dict:
    for tool in ('debugfs', 'e2fsck', 'resize2fs'):
        if not shutil.which(tool):
            raise RuntimeError(f'Missing required e2fsprogs tool: {tool}')
    result_path = work / f'{kind}-edit-result.json'
    spec_path = work / f'{kind}-edit.json'
    spec = {
        'image': str(img_path),
        'kind': kind,
        'files': files,
        'symlinks': list(symlinks),
        'result': str(result_path),
    }
    spec_path.write_text(json.dumps(spec, indent=2), encoding='utf-8')
    _run([sys.executable, str(PACKER_DIR / 'edit_ext4.py'), str(spec_path)])
    result = json.loads(result_path.read_text(encoding='utf-8'))
    if sha(img_path) != result['image_sha256']:
        raise RuntimeError(f'{kind}.img checksum mismatch after ext4 edit')
    return result


def build_image(
    *,
    base_image: Path | None,
    download_base: bool,
    out_dir: Path,
    work_dir: Path | None,
    version: str,
    release_name: str,
    sdk_dir: Path | None,
    fetch_sdk: bool,
    make_zip: bool,
    keep_work: bool,
    consume_base: bool = False,
    windows_python: Path | None = None,
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d-%H%M%S')
    work_owned = work_dir is None
    work = Path(tempfile.mkdtemp(prefix='rv1126b_img_')) if work_dir is None else work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    parts_dir = work / 'parts'
    parts_dir.mkdir(parents=True, exist_ok=True)

    report: dict = {
        'release': release_name,
        'version': version,
        'built_at': datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds'),
        'complete': False,
    }

    try:
        # Step 1: Build the latest unified offline installer payload (.tar.gz)
        print('[1/7] Building unified offline installer payload (.tar.gz)...', flush=True)
        payload_out = work / 'installer_stage'
        inst_artifacts = build_board_installer.build(
            payload_out,
            f'RV1126B_Collector_SDK_AutoInstall_{version}',
            sdk_dir=sdk_dir,
            fetch_sdk=fetch_sdk,
        )
        payload_tar = inst_artifacts['tar_gz']
        with tarfile.open(payload_tar, 'r:gz') as payload:
            metadata = json.load(payload.extractfile('RELEASE.json'))
        if metadata['version'] != version or not metadata['sdk_ref']:
            raise ValueError('Installer versions do not match the requested image')
        report['sdk_ref'] = metadata['sdk_ref']
        payload_sha = sha(payload_tar)
        payload_bytes = payload_tar.stat().st_size
        # Remove unused installer copies inside staging to save scratch space
        for k in ('run', 'run_sha', 'deploy', 'readme'):
            if k in inst_artifacts:
                inst_artifacts[k].unlink(missing_ok=True)
        report['installer'] = {
            'name': payload_tar.name,
            'sha256': payload_sha,
            'bytes': payload_bytes,
        }
        print(f'      payload={payload_tar.name} ({payload_bytes / 1024 / 1024:.2f} MiB, sha256={payload_sha[:16]}...)', flush=True)

        # Step 2: Resolve & verify base stock update.img
        if download_base:
            base_img = _download_official_base(work / 'base_update.img', work)
            delete_base_after_extract = True
        else:
            if base_image is None or not base_image.is_file():
                raise FileNotFoundError(f'Base stock update.img not found: {base_image}')
            base_img = base_image.resolve()
            delete_base_after_extract = consume_base

        print(f'[2/7] Verifying stock RKFW/RKAF base image ({base_img.name})...', flush=True)
        base_sha = sha(base_img)
        prefix, afp_size = verify_outer(base_img)
        base_offset = len(prefix)
        header, members = afp_members(base_img, base_offset=base_offset, afp_size=afp_size)
        report['base_image'] = {
            'name': base_img.name,
            'sha256': base_sha,
            'bytes': base_img.stat().st_size,
        }

        inputs: dict[str, Path] = {}
        factory_part_hashes: dict[str, str] = {}
        for m in members:
            out_part = parts_dir / m['path']
            extract_member(base_img, m, out_part, base_offset=base_offset)
            expected_digest = member_digest(base_img, m, base_offset=base_offset)
            actual_digest = sha(out_part)
            if actual_digest != expected_digest:
                raise RuntimeError(f'Extracted partition mismatch: {m["path"]}')
            inputs[m['path']] = out_part
            factory_part_hashes[m['path']] = actual_digest
        report['factory_partitions_sha256'] = factory_part_hashes

        if delete_base_after_extract:
            base_img.unlink(missing_ok=True)

        # Step 3: Embed installer.tar.gz into userdata.img
        print('[3/7] Embedding offline installer into userdata.img...', flush=True)
        report['userdata'] = _edit_ext4_local(
            inputs['userdata.img'],
            'userdata',
            [{'source': str(payload_tar), 'destination': '/ego-autoinstall/installer.tar.gz', 'mode': '0100600'}],
            [],
            work,
        )
        # Free staged payload once verified inside userdata.img
        shutil.rmtree(payload_out, ignore_errors=True)

        # Step 4: Inject firstboot auto-installer service/timer + 100ms LED into rootfs.img
        print('[4/7] Injecting first-boot auto-installer & 100ms LED into rootfs.img...', flush=True)
        firstboot_dir = PACKER_DIR / 'firstboot'
        runner_src = (firstboot_dir / 'ego-firstboot-install.py').read_text(encoding='utf-8')
        release_tag = f'{release_name}-{stamp}'
        report['install_id'] = release_tag
        runner_rendered = runner_src.replace('@PAYLOAD_SHA256@', payload_sha).replace('@RELEASE@', release_tag)
        if '@PAYLOAD_SHA256@' in runner_rendered or '@RELEASE@' in runner_rendered:
            raise RuntimeError('Unrendered placeholder in ego-firstboot-install.py')
        ast.parse(runner_rendered)
        rendered_path = work / 'ego-firstboot-install.py'
        rendered_path.write_text(runner_rendered, encoding='utf-8', newline='\n')

        rootfs_files = [
            {'source': str(rendered_path), 'destination': '/usr/local/sbin/ego-firstboot-install.py', 'mode': '0100755'},
            {'source': str(firstboot_dir / 'ego_install_led.py'), 'destination': '/usr/local/sbin/ego_install_led.py', 'mode': '0100644'},
            {'source': str(firstboot_dir / 'ego-firstboot-install.service'), 'destination': '/etc/systemd/system/ego-firstboot-install.service', 'mode': '0100644'},
            {'source': str(firstboot_dir / 'ego-firstboot-install.timer'), 'destination': '/etc/systemd/system/ego-firstboot-install.timer', 'mode': '0100644'},
        ]
        rootfs_symlinks = [
            ('/etc/systemd/system/timers.target.wants/ego-firstboot-install.timer', '../ego-firstboot-install.timer'),
        ]
        report['rootfs'] = _edit_ext4_local(inputs['rootfs.img'], 'rootfs', rootfs_files, rootfs_symlinks, work)

        # Step 5: Repack RKAF firmware.img with CRC32
        print('[5/7] Repacking RKAF firmware.img with original flash layout...', flush=True)
        crc = RkCrcHelper(work)
        afp_path = work / 'firmware.img'
        part_records = write_afp_from_header(header, members, inputs, afp_path, lambda p: crc(p, append=True))
        report['partitions'] = part_records

        # Step 6: Verify RKAF CRC32 & every partition inside firmware.img, then free raw parts before writing update.img
        print('[6/7] Verifying RKAF CRC32 and repacked partitions, then writing final RKFW update.img...', flush=True)
        crc(afp_path, append=False)
        new_header, new_members = afp_members(afp_path)
        expected_part_sha = {item['path']: item['sha256'] for item in part_records}
        for old, new in zip(members, new_members):
            pos = old['pos']
            if header[pos:pos + 96] != new_header[pos:pos + 96] or header[pos + 100:pos + 104] != new_header[pos + 100:pos + 104]:
                raise RuntimeError('Flash partition metadata changed unexpectedly')
            if member_digest(afp_path, new) != expected_part_sha[new['path']]:
                raise RuntimeError(f'Repacked partition SHA-256 mismatch: {new["path"]}')

        # Free extracted partition files so write_outer has generous room
        shutil.rmtree(parts_dir, ignore_errors=True)

        update_img = out_dir / 'update.img'
        write_outer(prefix, afp_path, update_img)
        verify_outer(update_img)
        afp_path.unlink(missing_ok=True)

        update_sha = sha(update_img)
        update_bytes = update_img.stat().st_size
        report.update(
            complete=True,
            image_sha256=update_sha,
            image_bytes=update_bytes,
        )

        # Step 7: Save report, README.md (flashing guide), SHA256SUMS, and optional release ZIP
        print('[7/7] Saving build-report.json, README.md, SHA256SUMS, and release archive...', flush=True)
        report_path = out_dir / 'build-report.json'
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        readme_path = out_dir / 'README.md'
        write_release_readme(readme_path, release_name=release_name, version=version)
        update_sha_path = out_dir / 'update.img.sha256'
        update_sha_path.write_text(f'{update_sha}  update.img\n', encoding='utf-8')
        sums_path = out_dir / 'SHA256SUMS'
        sums_lines = [
            f'{update_sha}  update.img',
            f'{sha(readme_path)}  README.md',
            f'{sha(report_path)}  build-report.json',
        ]
        sums_path.write_text('\n'.join(sums_lines) + '\n', encoding='utf-8')

        artifacts: dict[str, Path] = {
            'update_img': update_img,
            'update_sha': update_sha_path,
            'readme': readme_path,
            'report': report_path,
            'sums': sums_path,
        }

        if make_zip:
            zip_out = out_dir / f'{release_name}.zip'
            print(f'      Compressing release ZIP -> {zip_out.name}...', flush=True)
            package_image(zip_out, release_name, (readme_path, update_img, sums_path, report_path),
                          windows_python)
            with zipfile.ZipFile(zip_out, 'r') as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise RuntimeError(f'Release ZIP integrity check failed at: {bad}')
            zip_sha = out_dir / f'{release_name}.zip.sha256'
            zip_sha.write_text(f'{sha(zip_out)}  {zip_out.name}\n', encoding='utf-8')
            artifacts['zip'] = zip_out
            artifacts['zip_sha'] = zip_sha

        return artifacts
    finally:
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)
        elif work_owned:
            print(f'[INFO] Kept scratch work directory: {work}', flush=True)


def _extract_changelog_section(changelog_path: Path, tag_name: str) -> str:
    if not changelog_path.is_file():
        return ''
    text = changelog_path.read_text(encoding='utf-8')
    target = tag_name.strip()
    alt = target.lstrip('v')
    lines = text.splitlines()
    collecting = False
    buf: list[str] = []
    for line in lines:
        if line.startswith('## '):
            if collecting:
                break
            if f'[{target}]' in line or f'[{alt}]' in line:
                collecting = True
            continue
        if collecting:
            buf.append(line)
    return '\n'.join(buf).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description='Build RV1126B flashable auto-install firmware image (update.img)')
    parser.add_argument('--base-image', type=Path, default=None, help='Path to stock RV1126B Debian 13 update.img')
    parser.add_argument('--download-base', action='store_true', help='Auto-download official Luckfox Aura Debian 13 eMMC update.img')
    parser.add_argument('--consume-base', action='store_true', help='Delete local --base-image after extracting & verifying partitions (saves ~2.1 GiB scratch)')
    parser.add_argument('--out-dir', type=Path, default=SCRIPT_DIR / 'dist_image', help='Output directory for image artifacts')
    parser.add_argument('--work-dir', type=Path, default=None, help='Scratch directory (e.g. /dev/shm/rv1126b_work)')
    parser.add_argument('--version', default=build_board_installer._board_service_version(), help='Release version/tag')
    parser.add_argument('--name', default=None, help='Release base name')
    parser.add_argument('--sdk-dir', type=Path, default=None, help='Override local collector-sdk path')
    parser.add_argument('--fetch-sdk', action='store_true', help='Use the SDK snapshot included with this board')
    parser.add_argument('--zip', dest='make_zip', action='store_true', help='Package update.img + SHA256SUMS + build-report.json into a release .zip')
    parser.add_argument('--windows-python', type=Path, help='Portable Windows Python with Tk for the GUI')
    parser.add_argument('--keep-work', action='store_true', help='Keep scratch working directory after build')
    args = parser.parse_args()

    if not args.download_base and args.base_image is None:
        parser.error('Specify either --base-image <path/to/update.img> or --download-base')

    ver_clean = args.version.strip()
    release_name = args.name or f'RV1126B_Collector_SDK_Image_{ver_clean}'

    artifacts = build_image(
        base_image=args.base_image,
        download_base=args.download_base,
        out_dir=args.out_dir.resolve(),
        work_dir=args.work_dir,
        version=ver_clean,
        release_name=release_name,
        sdk_dir=args.sdk_dir,
        fetch_sdk=args.fetch_sdk,
        make_zip=args.make_zip,
        keep_work=args.keep_work,
        consume_base=args.consume_base,
        windows_python=args.windows_python,
    )
    for k, p in artifacts.items():
        print(f'[BUILT] {k:10s}: {p} ({p.stat().st_size / 1024 / 1024:.2f} MiB)', flush=True)

    return 0


if __name__ == '__main__':
    raise SystemExit(main())
