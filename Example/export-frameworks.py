#!/usr/bin/env python3
"""将 Demo 已安装的 SDK 框架导出为可通过 :path 集成的本地交付包。"""
import argparse
import copy
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

PODS = {'standard': 'TigerTradingSDK', 'us': 'TigerTradingSDKUS'}
CORE = 'TigerTradingSDKCore'


def installed_versions(example):
    """只读解析锁文件，使用 Ruby 标准库读取 YAML，不执行 Pod 安装或网络请求。"""
    lock = example / 'Podfile.lock'
    if not lock.is_file():
        raise ValueError('缺少 Podfile.lock，请先在外网的 Example 目录执行 pod install。')
    ruby = "require 'yaml'; require 'json'; puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), aliases: true))"
    result = subprocess.run(['ruby', '-e', ruby, str(lock)], capture_output=True, text=True)
    if result.returncode:
        raise ValueError('无法解析 Podfile.lock，请确认 Ruby 可用且锁文件完整。')
    versions = {}
    data = json.loads(result.stdout)
    for row in data['PODS']:
        for entry in (row.keys() if isinstance(row, dict) else [row]):
            match = re.fullmatch(r'([^ /]+)(?:/[^ ]+)? \(([^)]+)\)', entry)
            if match:
                name, version = match.groups()
                if name in versions and versions[name] != version:
                    raise ValueError('锁文件包含同一 Pod 的不同版本：' + name)
                versions[name] = version
    return versions, data.get('SPEC CHECKSUMS', {})


def read_spec(example, name, version, checksum=None, repos=None):
    """优先读取安装规格；远端 Pod 从本机 Specs 读取，并按锁文件 SHA1 确认来源。"""
    path = example / 'Pods/Local Podspecs' / (name + '.podspec.json')
    candidates = [path] if path.is_file() else []
    if not candidates or (checksum and hashlib.sha1(path.read_bytes()).hexdigest() != checksum):
        # 直接查本地文件，不调用可能加载 CDN 源的 pod spec which，也不更新 Specs。
        if not checksum:
            raise ValueError('锁文件缺少规格 checksum：' + name)
        repos = Path(repos or os.environ.get('CP_REPOS_DIR',
            Path(os.environ.get('CP_HOME_DIR', str(Path.home() / '.cocoapods'))) / 'repos')).expanduser()
        candidates = []
        if repos.is_dir():
            for repo in sorted(repos.iterdir()):
                for pattern in (f'{name}/{version}/{name}.podspec*',
                                f'Specs/{name}/{version}/{name}.podspec*',
                                f'Specs/*/*/*/{name}/{version}/{name}.podspec*'):
                    candidates.extend(repo.glob(pattern))
        candidates = [p for p in candidates if p.is_file()
                      and hashlib.sha1(p.read_bytes()).hexdigest() == checksum]
    if not candidates:
        raise ValueError('本机缺少与锁文件一致的规格：' + name + '；请在外网先安装依赖或用 --repos 指定本地 Specs。')
    path = candidates[0]
    if path.suffix == '.json':
        spec = json.loads(path.read_text())
    else:
        completed = subprocess.run(['pod', 'ipc', 'spec', str(path), '--no-ansi'],
                                   capture_output=True, text=True)
        if completed.returncode:
            raise ValueError('无法解析本地规格：' + name)
        spec = json.loads(completed.stdout)
    if spec.get('name') != name or str(spec.get('version')) != version:
        raise ValueError('已安装规格与 Podfile.lock 版本不一致：' + name)
    return spec


def framework_paths(example, name, spec):
    """按规格声明匹配 SDK 框架；不扫描整个 Pods，避免带入另一变体或第三方库。"""
    root = (example / 'Pods' / name).resolve()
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
                        raise ValueError('Core 依赖版本与实际安装版本不一致。')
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
    versions, checksums = installed_versions(example)
    version = versions.get(variant_name)
    if not version or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('未安装所选变体的三位版本：' + variant_name)
    if versions.get(CORE) != version:
        raise ValueError('Core 与所选变体版本不一致，请重新安装依赖。')
    core = read_spec(example, CORE, version, checksums.get(CORE), getattr(args, 'repos', None))
    variant = read_spec(example, variant_name, version, checksums.get(variant_name), getattr(args, 'repos', None))
    specs = local_spec(core, variant, version)
    frameworks = {}
    for name, spec in ((CORE, core), (variant_name, variant)):
        for filename, path in framework_paths(example, name, spec).items():
            if filename in frameworks:
                raise ValueError('Core 与变体包含同名框架：' + filename)
            frameworks[filename] = path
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
        stage = Path(temporary) / package_name
        (stage / 'Frameworks').mkdir(parents=True)
        for filename, path in sorted(frameworks.items()):
            # copytree 保留各切片及资源；内部链接解引用，仅允许指向同一 XCFramework 内。
            for child in path.rglob('*'):
                if child.is_symlink() and not child.resolve().is_relative_to(path.resolve()):
                    raise ValueError('框架内部链接指向交付范围以外：' + filename)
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
    parser.add_argument('--example', default=str(Path(__file__).resolve().parent), help='已执行 pod install 的 Example 目录')
    parser.add_argument('--repos', help='可选：本机 CocoaPods Specs 仓库目录，默认使用 ~/.cocoapods/repos')
    args = parser.parse_args()
    try:
        print(json.dumps(export(args), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(1, '导出失败：' + str(error) + '\n')


if __name__ == '__main__':
    main()
