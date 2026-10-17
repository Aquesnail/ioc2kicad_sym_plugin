#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_pcm.py —— 生成 KiCad PCM（插件与内容管理器）仓库所需的三个东西

输出到 pcm/ 目录：
    ioc2kicad-<version>.zip   插件包（内容在 zip 根目录，KiCad 解压后即为插件目录）
    packages.json             包索引（PCM schema: PackageArray）
    repository.json           仓库入口（PCM schema: Repository）

用法：
    python tools/build_pcm.py --version 1.0.0 --tag v1.0.0

其中 --tag 用于生成 zip 的**固定下载地址**（GitHub tag 一旦推送内容不再变），
这样 packages.json 里的 sha256 才有意义。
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

# 打进 zip 的文件/目录（相对仓库根目录）。settings.json 是本机配置，不能进包。
PAYLOAD = [
    "LICENSE",
    "README.md",
    "ENGINE.md",
    "plugin.json",
    "requirements.txt",
    "settings.example.json",
    "ioc2kicad_action.py",
    "ioc2kicad.py",
    "icons/icon_24.png",
    "icons/icon_48.png",
]

PACKAGE_ID = "com.projects.ioc2kicad"
REPO_SLUG = "Aquesnail/ioc2kicad_sym_plugin"


def build_zip(version: str) -> Path:
    zip_path = PCM_DIR / ("ioc2kicad-%s.zip" % version)
    if zip_path.exists():
        zip_path.unlink()

    missing = [f for f in PAYLOAD if not (REPO_ROOT / f).is_file()]
    if missing:
        raise SystemExit("缺少要打包的文件: %s" % ", ".join(missing))

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in PAYLOAD:
            src = REPO_ROOT / rel
            # zip 内路径用正斜杠，且不带外层目录
            zf.write(src, rel.replace("\\", "/"))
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
                "name": "CubeMX Symbol Updater",
                "description": "Regenerate a KiCad symbol library from an STM32CubeMX .ioc file.",
                "description_full": (
                    "Keeps an STM32 schematic symbol in sync with the CubeMX pin configuration. "
                    "Pin names carry the function you assigned in CubeMX (e.g. PB13-SPI2_SCK), "
                    "electrical types are set from the actual usage so ERC is meaningful, and all "
                    "KiCad alternate functions are preserved. Run the action from the PCB editor; "
                    "then use Tools > Update Symbols from Library in the schematic editor."),
                "identifier": PACKAGE_ID,
                "type": "plugin",
                "author": {"name": "Aquesnail", "contact": {"web": "https://github.com/Aquesnail"}},
                "license": "MIT",
                "resources": {
                    "Homepage": "https://github.com/%s" % REPO_SLUG,
                    "Source": "https://github.com/%s" % REPO_SLUG,
                },
                "tags": ["cubemx", "stm32", "symbol", "mcu"],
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
        "maintainer": {"name": "Aquesnail", "contact": {"web": "https://github.com/Aquesnail"}},
        "packages": {
            # 指向 main 分支：让 packages.json 可以更新（新版本发布时只改它）
            "url": "https://raw.githubusercontent.com/%s/main/pcm/packages.json" % REPO_SLUG,
            "update_timestamp": int(time.time()),
        },
    }
    out.write_text(json.dumps(data, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 KiCad PCM 仓库文件")
    ap.add_argument("--version", required=True, help="包版本号，如 1.0.0")
    ap.add_argument("--tag", required=True, help="用于固定下载地址的 git tag，如 v1.0.0")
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
