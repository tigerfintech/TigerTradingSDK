#!/usr/bin/env python3
"""直接下载 Demo 对应版本的 Core 和所选变体，生成本地 SDK 交付 ZIP。"""
import argparse
import copy
import glob
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PODS = {'standard': 'TigerTradingSDK', 'us': 'TigerTradingSDKUS'}
CORE = 'TigerTradingSDKCore'
SPECS_URL = 'https://raw.githubusercontent.com/tigerfintech/Specs/main/Specs'


def download(url, destination, checksum=None):
    """流式下载本次文件；SDK ZIP 必须匹配规格中的 SHA256，失败不输出交付包。"""
    digest = hashlib.sha256()
    size = 0
    request = urllib.request.Request(url, headers={'User-Agent': 'TigerTradingSDK-Demo'})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open('wb') as output:
        for block in iter(lambda: response.read(1024 * 1024), b''):
            size += len(block)
            if checksum is None and size > 1024 * 1024:
                raise ValueError('Podspec 大小异常，停止下载。')
            digest.update(block)
            output.write(block)
    if checksum and digest.hexdigest() != checksum:
        raise ValueError('下载 ZIP 的 SHA256 与 Podspec 不一致：' + destination.name)


def parse_spec(path):
    """仅解析下载到本次临时目录的规格，不执行安装或维护共享 Specs/缓存。"""
    completed = subprocess.run(['pod', 'ipc', 'spec', str(path), '--no-ansi'],
                               capture_output=True, text=True)
    if completed.returncode:
        raise ValueError('无法解析 Podspec，请确认本机 CocoaPods 可用：' + path.name)
    return json.loads(completed.stdout)


def read_spec(work, name, version):
    """从公开 Specs 获取指定 Pod、指定版本的规格，核对身份后使用其下载信息。"""
    path = work / (name + '.podspec')
    download(f'{SPECS_URL}/{name}/{version}/{name}.podspec', path)
    spec = parse_spec(path)
    if spec.get('name') != name or str(spec.get('version')) != version:
        raise ValueError('远端 Podspec 名称或版本不一致：' + name)
    return spec


def framework_paths(root, spec):
    """按规格声明匹配下载包内的框架，不带入另一变体或第三方库。"""
    root = root.resolve()
    name = spec['name']
    if not root.is_dir():
        raise ValueError('缺少 SDK 下载目录：' + name)
    declarations = []
    for scope in (spec, spec.get('ios', {})):
        patterns = scope.get('vendored_frameworks', [])
        declarations.extend([patterns] if isinstance(patterns, str) else patterns)
    if not declarations:
        raise ValueError('规格未声明 SDK 框架：' + name)
    found = {}
    for pattern in declarations:
        if Path(pattern).is_absolute() or '..' in Path(pattern).parts:
            raise ValueError('框架声明超出 SDK 目录：' + name)
        matches = glob.glob(str(root / pattern), recursive=True)
        if not matches:
            raise ValueError('缺少规格声明的框架：' + name + '/' + pattern)
        for item in matches:
            path = Path(item)
            if (not path.resolve().is_relative_to(root) or path.is_symlink()
                    or not path.is_dir() or path.suffix != '.xcframework'):
                raise ValueError('框架路径不符合 XCFramework 交付格式：' + path.name)
            if not (path / 'Info.plist').is_file():
                raise ValueError('XCFramework 缺少 Info.plist：' + path.name)
            found[path.name] = path
    return found


def extract_package(archive, destination):
    """只解压到本次目录；拒绝越界路径、链接和重复条目，保留框架可执行权限。"""
    with zipfile.ZipFile(archive) as package:
        seen = set()
        for member in package.infolist():
            path = PurePosixPath(member.filename)
            if (not path.parts or '\\' in member.filename or path.is_absolute() or '..' in path.parts
                    or stat.S_ISLNK(member.external_attr >> 16) or str(path) in seen):
                raise ValueError('ZIP 包含不安全路径、链接或重复文件。')
            seen.add(str(path))
            target = destination.joinpath(*path.parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.open(member) as source, target.open('wb') as output:
                    shutil.copyfileobj(source, output)
                mode = (member.external_attr >> 16) & 0o777
                if mode:
                    target.chmod(mode)


def local_spec(core, variant, version):
    """保留变体规格，合并 Core 的包外依赖；框架已合并，因此移除 Core Pod 依赖。"""
    result = copy.deepcopy(variant)
    if core.get('subspecs') or variant.get('subspecs'):
        raise ValueError('SDK 规格包含 subspec，需要先确认导出规则。')
    result['version'] = version
    result['vendored_frameworks'] = 'Frameworks/*.xcframework'
    result['preserve_paths'] = ['LICENSE']
    dependencies = {}
    for spec in (core, variant):
        for scope in (spec, spec.get('ios', {})):
            for name, requirements in scope.get('dependencies', {}).items():
                values = [requirements] if isinstance(requirements, str) else requirements
                if name == CORE:
                    if any(value != '= ' + version and value != version for value in values):
                        raise ValueError('Core 依赖版本与导出版本不一致。')
                    continue
                if name in PODS.values():
                    raise ValueError('SDK 规格包含非预期的变体依赖：' + name)
                dependencies.setdefault(name, [])
                for value in values:
                    if value not in dependencies[name]:
                        dependencies[name].append(value)
    result['dependencies'] = dependencies
    ios = result.get('ios', {})
    ios.pop('dependencies', None)
    ios.pop('vendored_frameworks', None)
    minimums = [str(spec.get('platforms', {}).get('ios', '13.0')) for spec in (core, variant)]
    result.setdefault('platforms', {})['ios'] = max(minimums, key=lambda v: tuple(map(int, v.split('.'))))
    return result


def export(args):
    """在本次临时目录准备框架，只将 ZIP 留在 Demo/exports，不覆盖已有 ZIP。"""
    example = Path(args.example).expanduser().resolve()
    variant_name = PODS[args.flavor]
    version = getattr(args, 'version', None)
    if not version:
        metadata = example.parent / 'release.json'
        if not metadata.is_file():
            raise ValueError('缺少 Demo 的 release.json，请指定 --version x.y.z。')
        version = json.loads(metadata.read_text()).get('sdk_version')
    if not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('导出版本必须使用三位数字。')
    if not shutil.which('pod'):
        raise ValueError('需要本机 CocoaPods 解析规格，但无需执行 pod install。')
    label = 'Standard' if args.flavor == 'standard' else 'US'
    export_dir = example.parent / 'exports'
    if export_dir.is_symlink():
        raise ValueError('exports 不能是指向其他目录的符号链接。')
    package_name = f'TigerTradingSDK-{label}-{version}'
    archive = export_dir / (package_name + '.zip')
    if archive.exists():
        raise ValueError('ZIP 已存在，请先移走已有文件再导出：' + str(archive))
    export_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.sdk-framework-export-', dir=export_dir) as temporary:
        work = Path(temporary)
        core = read_spec(work, CORE, version)
        variant = read_spec(work, variant_name, version)
        specs = local_spec(core, variant, version)
        frameworks = {}
        for group, spec in (('core', core), (args.flavor, variant)):
            source = spec.get('source', {})
            url, checksum = source.get('http', ''), source.get('sha256', '')
            parsed = urllib.parse.urlsplit(url)
            if (parsed.scheme != 'https' or parsed.hostname != 'mobile-ios.tigerfintech.com'
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path != f'/TigerTradingSDK/{version}/{group}-{version}.zip'
                    or not re.fullmatch(r'[0-9a-fA-F]{64}', checksum)):
                raise ValueError('Podspec 中的 SDK 下载地址或 SHA256 不符合发布约定。')
            archive_path = work / (group + '.zip')
            print(f'下载并校验 {group}-{version}.zip', flush=True)
            download(url, archive_path, checksum.lower())
            unpacked = work / group
            extract_package(archive_path, unpacked)
            for filename, path in framework_paths(unpacked, spec).items():
                if filename in frameworks:
                    raise ValueError('Core 与变体包含同名框架：' + filename)
                frameworks[filename] = path
        stage = work / package_name
        (stage / 'Frameworks').mkdir(parents=True)
        for filename, path in sorted(frameworks.items()):
            # 解压阶段已拒绝符号链接；保留框架各切片、资源及可执行权限。
            shutil.copytree(path, stage / 'Frameworks' / filename)
        # JSON 以单引号 heredoc 传给 CocoaPods，保留原规格字段和版本约束，不执行字符串插值。
        body = json.dumps(specs, ensure_ascii=False, indent=2)
        (stage / (variant_name + '.podspec')).write_text("Pod::Spec.from_json(<<~'SDK_SPEC_JSON')\n" + body + '\nSDK_SPEC_JSON\n')
        license_path = example.parent / 'LICENSE'
        if not license_path.is_file():
            raise ValueError('Demo 根目录缺少 LICENSE。')
        shutil.copy2(license_path, stage / 'LICENSE')
        zip_path = shutil.make_archive(str(Path(temporary) / 'package'), 'zip', temporary, package_name)
        # 同一目录所在文件系统内创建最终文件，目标已存在时失败，不覆盖并发导出。
        os.link(zip_path, archive)
    return {'version': version, 'flavor': label, 'framework_count': len(frameworks),
            'zip': str(archive), 'pod': variant_name}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--flavor', choices=PODS, required=True, help='明确导出 Standard 或 US')
    parser.add_argument('--example', default=str(Path(__file__).resolve().parent), help='Demo 的 Example 目录')
    parser.add_argument('--version', help='可选：指定三位版本，默认读取 Demo 的 release.json')
    args = parser.parse_args()
    try:
        print(json.dumps(export(args), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError, urllib.error.URLError, zipfile.BadZipFile) as error:
        parser.exit(1, '导出失败：' + str(error) + '\n')


if __name__ == '__main__':
    main()
