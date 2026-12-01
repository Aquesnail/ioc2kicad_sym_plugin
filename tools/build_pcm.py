#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_pcm.py —— 生成 KiCad PCM（插件与内容管理器）仓库所需的文件

输出到 pcm/ 目录：
    ioc2kicad-<version>.zip   插件包
    packages.json             包索引（PCM schema: PackageArray）
    repository.json           仓库入口（PCM schema: Repository）

**PCM 包（zip）的内部结构**（这一点错了就会"装上了但什么都没解压出来"）：

    metadata.json          包元数据（Package 对象）
    plugins/...            插件本体，被解压到 3rdparty/plugins/<identifier>/
    resources/...          可选资源（图标等），被解压到 3rdparty/resources/<identifier>/

用法：
    python tools/build_pcm.py --version 1.0.1 --tag v1.0.1

--tag 用于生成 zip 的**固定下载地址**（GitHub tag 内容不再变），
这样 packages.json 里的 sha256 才长期有效。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PCM_DIR = REPO_ROOT / "pcm"

# 放进包里 plugins/ 下的文件（相对仓库根目录）。
# settings.json 是本机配置，绝不能进包。
PLUGIN_FILES = [
    "plugin.json",
    "requirements.txt",
    "settings.example.json",
    ".ioc2kicad.example.json",
    "ioc2kicad_action.py",
    "ioc2kicad.py",
    "README.md",
    "ENGINE.md",
    "LICENSE",
    "icons/icon_24.png",
    "icons/icon_48.png",
]

# 放进包里 resources/ 下的文件（KiCad 在 PCM 列表里显示的包图标）
RESOURCE_FILES = {
    "icons/icon_48.png": "icon.png",
}

PACKAGE_ID = "com.projects.ioc2kicad"
REPO_SLUG = "Aquesnail/ioc2kicad_sym_plugin"

PKG_NAME = "CubeMX Symbol Updater"
PKG_DESC = "Regenerate a KiCad symbol library from an STM32CubeMX .ioc file."
PKG_DESC_FULL = (
    "Keeps an STM32 schematic symbol in sync with the CubeMX pin configuration. "
    "Pin names carry the function you assigned in CubeMX (e.g. PB13-SPI2_SCK), "
    "electrical types are set from the actual usage so ERC is meaningful, and all "
    "KiCad alternate functions are preserved. Run the action from the PCB editor; "
    "then use Tools > Update Symbols from Library in the schematic editor.")
AUTHOR = {"name": "Aquesnail", "contact": {"web": "https://github.com/Aquesnail"}}
LICENSE = "MIT"
RESOURCES = {
    "homepage": "https://github.com/%s" % REPO_SLUG,
    "repository": "https://github.com/%s" % REPO_SLUG,
}
TAGS = ["cubemx", "stm32", "symbol", "mcu"]

# PCM 更新时会先删掉整个插件目录再解压，用户自己的 settings.json 会被一起删掉。
# keep_on_update 里的正则命中的文件会被保留（PCM schema 支持）。
KEEP_ON_UPDATE = ["settings\\.json"]


def _check_payload(version: str) -> None:
    missing = [f for f in PLUGIN_FILES if not (REPO_ROOT / f).is_file()]
    missing += [f for f in RESOURCE_FILES if not (REPO_ROOT / f).is_file()]
    if missing:
        raise SystemExit("缺少要打包的文件: %s" % ", ".join(missing))


def build_zip(version: str) -> Path:
    """生成 PCM 包。结构必须是 metadata.json / plugins/ / resources/ 三层。"""
    _check_payload(version)
    zip_path = PCM_DIR / ("ioc2kicad-%s.zip" % version)
    if zip_path.exists():
        zip_path.unlink()

    metadata = {
        # 参照已上架插件用的 v1；Package 定义在 v1/v2 中一致
        "$schema": "https://go.kicad.org/pcm/schemas/v1",
        "name": PKG_NAME,
        "description": PKG_DESC,
        "description_full": PKG_DESC_FULL,
        "identifier": PACKAGE_ID,
        "type": "plugin",
        "author": AUTHOR,
        "license": LICENSE,
        "resources": RESOURCES,
        "tags": TAGS,
        "keep_on_update": KEEP_ON_UPDATE,
        # 包内元数据的 versions 只描述版本属性，不带下载地址/哈希
        "versions": [
            {
                "version": version,
                "status": "stable",
                "runtime": "ipc",
                "kicad_version": "10.0",
            }
        ],
    }

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("metadata.json",
                    json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
        for rel in PLUGIN_FILES:
            zf.write(REPO_ROOT / rel, ("plugins/" + rel).replace("\\", "/"))
        for src, dst in RESOURCE_FILES.items():
            zf.write(REPO_ROOT / src, ("resources/" + dst).replace("\\", "/"))
    return zip_path


def sha256_and_sizes(path: Path) -> tuple[str, int, int]:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    with zipfile.ZipFile(path) as zf:
        install_size = sum(i.file_size for i in zf.infolist())
    return digest, len(data), install_size


def write_packages(version: str, tag: str, zip_path: Path,
                   digest: str, download_size: int, install_size: int) -> Path:
    out = PCM_DIR / "packages.json"
    download_url = ("https://raw.githubusercontent.com/%s/%s/pcm/%s"
                    % (REPO_SLUG, tag, zip_path.name))
    data = {
        "packages": [
            {
                "name": PKG_NAME,
                "description": PKG_DESC,
                "description_full": PKG_DESC_FULL,
                "identifier": PACKAGE_ID,
                "type": "plugin",
                "author": AUTHOR,
                "license": LICENSE,
                "resources": RESOURCES,
                "tags": TAGS,
                "keep_on_update": KEEP_ON_UPDATE,
                "versions": [
                    {
                        "version": version,
                        "status": "stable",
                        "kicad_version": "10.0",
                        "platforms": ["windows", "macos", "linux"],
                        "runtime": "ipc",
                        "download_url": download_url,
                        "download_sha256": digest,
                        "download_size": download_size,
                        "install_size": install_size,
                        "keep_on_update": KEEP_ON_UPDATE,
                    }
                ],
            }
        ]
    }
    out.write_text(json.dumps(data, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def write_repository() -> Path:
    out = PCM_DIR / "repository.json"
    data = {
        "$schema": "https://go.kicad.org/pcm/schemas/v2",
        "name": "ioc2kicad",
        "maintainer": AUTHOR,
        "packages": {
            # 指向 main：发布新版本时只更新 packages.json，仓库地址保持稳定
            "url": "https://raw.githubusercontent.com/%s/main/pcm/packages.json" % REPO_SLUG,
            "update_timestamp": int(time.time()),
        },
    }
    out.write_text(json.dumps(data, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 KiCad PCM 仓库文件")
    ap.add_argument("--version", required=True, help="包版本号，如 1.0.1")
    ap.add_argument("--tag", required=True, help="用于固定下载地址的 git tag，如 v1.0.1")
    args = ap.parse_args()

    PCM_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = build_zip(args.version)
    digest, download_size, install_size = sha256_and_sizes(zip_path)
    pkgs = write_packages(args.version, args.tag, zip_path, digest,
                          download_size, install_size)
    repo = write_repository()

    print("zip          : %s" % zip_path.relative_to(REPO_ROOT))
    print("  sha256     : %s" % digest)
    print("  download   : %d bytes" % download_size)
    print("  installed  : %d bytes" % install_size)
    print("packages.json: %s" % pkgs.relative_to(REPO_ROOT))
    print("repository  : %s" % repo.relative_to(REPO_ROOT))
    print()
    print("仓库 URL（粘到 KiCad PCM 里）:")
    print("  https://raw.githubusercontent.com/%s/main/pcm/repository.json" % REPO_SLUG)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
