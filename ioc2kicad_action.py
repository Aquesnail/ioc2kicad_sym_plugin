# -*- coding: utf-8 -*-
"""KiCad IPC 动作插件：用 CubeMX 的 .ioc 更新本工程的 STM32 符号库。

KiCad 9/10 只支持在 **PCB 编辑器** 里跑 IPC 插件（原理图编辑器要等 KiCad 11），
所以这个按钮出现在 PCB 编辑器工具栏。它做的事和命令行完全一样：
重新生成工程里的那个 .kicad_sym，符号名保持不变，因此原理图里已放置实例的
lib_id 不受影响 —— 之后在原理图编辑器里点 [工具] → [从库更新符号] 即可。

工程路径通过 KiCad 的 IPC 拿，不必手动选择：
    KiCad() -> get_board() -> board.get_project().path
（需要 首选项 → 插件 → 启用 IPC API 服务器。）
"""
from __future__ import annotations

import io
import json
import os
import sys
import traceback
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_FILE = Path(os.environ.get("TEMP", str(HERE))) / "ioc2kicad_plugin.log"

# KiCad 拉起的插件进程 stdout 是管道，Windows 中文环境下是 GBK；
# 输出里的 → ⚠ 等字符会抛 UnicodeEncodeError，统一改 UTF-8 并降级替换。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg: str) -> None:
    """插件是独立进程，控制台不一定看得见，落一份日志便于排查。"""
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def load_settings() -> dict:
    """settings.json 可选；不存在就用内置引擎。"""
    path = HERE / "settings.json"
    if not path.is_file():
        return {}
    try:
        # utf-8-sig：记事本 / PowerShell 生成的 settings.json 常带 BOM
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("settings.json 无法解析：%s" % exc)
    return data if isinstance(data, dict) else {}


def resolve_converter(settings: dict) -> Path:
    """优先用 settings.json 指定的（开发用），否则用插件目录里自带的 ioc2kicad.py。"""
    configured = settings.get("converter")
    if configured:
        p = Path(configured).expanduser()
        if not p.is_file():
            raise RuntimeError(
                "settings.json 里配置的转换脚本不存在：\n    %s\n"
                "改掉这一项，或删掉 settings.json 用插件自带的 ioc2kicad.py。" % p)
        return p
    bundled = HERE / "ioc2kicad.py"
    if not bundled.is_file():
        raise RuntimeError(
            "插件目录里缺少 ioc2kicad.py（引擎）。\n"
            "请确认安装完整，或在 settings.json 里用 \"converter\" 指定脚本路径。")
    return bundled


def project_dir_from_kicad() -> Path:
    """通过 IPC 问 KiCad 当前工程的目录。"""
    try:
        from kipy import KiCad  # 由 requirements.txt 装进插件自己的 venv
    except ImportError as exc:
        raise RuntimeError(
            "插件环境里没有 kicad-python（%s）。\n"
            "在 KiCad 里：首选项 → 插件 → 找到本插件 → 右键 → Recreate Plugin Environment"
            % exc)

    try:
        kicad = KiCad()
        board = kicad.get_board()
        project = board.get_project()
        raw = str(project.path)
    except Exception as exc:
        raise RuntimeError(
            "拿不到当前工程：%s\n"
            "请在 **PCB 编辑器** 里点这个按钮（KiCad 10 的插件只能挂在 PCB 编辑器上）。"
            % exc)

    p = Path(raw)
    # project.path 可能是 .kicad_pro 文件，也可能直接是工程目录
    return p if p.is_dir() else p.parent


def main() -> int:
    buf = io.StringIO()
    log("=== action start ===")
    try:
        with redirect_stdout(buf):
            settings = load_settings()
            tool = resolve_converter(settings)

            override = os.environ.get("IOC2KICAD_PROJECT")
            if override:
                proj_dir = Path(override).resolve()
                print("工程目录: %s（来自环境变量 IOC2KICAD_PROJECT，调试用）" % proj_dir)
            else:
                proj_dir = project_dir_from_kicad().resolve()
                print("工程目录: %s（来自 KiCad 当前工程）" % proj_dir)

            if not proj_dir.is_dir():
                raise RuntimeError("工程目录不存在: %s" % proj_dir)

            print("引擎脚本: %s" % tool)
            sys.path.insert(0, str(tool.parent))
            import ioc2kicad as engine

            argv = ["--update-project", str(proj_dir)]
            argv += list(settings.get("extra_args") or [])
            print("执行参数: %s\n" % " ".join(argv))
            rc = engine.main(argv)
            print("\n退出码: %d" % rc)
            if rc == 0:
                print("\n下一步：切到原理图编辑器 → [工具] → [从库更新符号] → 勾选目标库")
    except Exception:
        traceback.print_exc(file=buf)
        rc = 1

    text = buf.getvalue()
    log(text)
    # KiCad 10.0.1+ 会把插件进程的 stdout 显示成警告消息
    print(text)
    print("日志: %s" % LOG_FILE)
    return rc


if __name__ == "__main__":
    sys.exit(main())
