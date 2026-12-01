# -*- coding: utf-8 -*-
"""KiCad IPC 动作插件：用 CubeMX 的 .ioc 更新工程里的 STM32 符号库。

KiCad 9/10 只支持在 **PCB 编辑器** 里跑 IPC 插件（原理图编辑器要等 KiCad 11），
所以这个按钮出现在 PCB 编辑器工具栏。

## 目标从哪里来（从粗到细三档）

1. **什么都不配**：通过 IPC 问 KiCad 当前工程，再自动找那个由本工具生成的符号库，
   `.ioc` 用它记录的 `CubeMX_Source`。适合一个工程一颗 MCU。
2. **只配 `project`**：不依赖 KiCad 当前打开的是哪个工程。
3. **配 `targets`**：一个工程里**多颗 MCU**。每个 target 显式给出 `.ioc` + 库名，
   逐个更新 —— 多 MCU 场景只能这样，因为"哪颗 MCU 对应哪个库"无从自动推断。

工程目录留空时才走 IPC；配了 `project` 就完全用它。
"""
from __future__ import annotations

import io
import json
import os
import sys
import traceback
from contextlib import redirect_stdout, redirect_stderr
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


def _popup_allowed() -> bool:
    """只在被 KiCad 拉起时弹窗（那时它设了 KICAD_API_SOCKET）。

    CLI / 调试时默认不弹，避免阻塞脚本；用 IOC2KICAD_POPUP=1/0 强制。
    """
    flag = os.environ.get("IOC2KICAD_POPUP")
    if flag is not None:
        return flag.strip() not in ("", "0", "false", "no")
    return bool(os.environ.get("KICAD_API_SOCKET"))


def show_popup(title: str, message: str, error: bool = True) -> bool:
    """尽量弹一个原生对话框；返回是否真的弹出来了。"""
    if os.name == "nt":
        try:
            import ctypes
            MB_ICONERROR, MB_ICONINFO, MB_SYSTEMMODAL = 0x10, 0x40, 0x1000
            flags = (MB_ICONERROR if error else MB_ICONINFO) | MB_SYSTEMMODAL
            ctypes.windll.user32.MessageBoxW(None, message, title, flags)
            return True
        except Exception:
            pass
    try:                      # 非 Windows，或上面失败：用 KiCad 自带的 wx
        import wx
        app = wx.App(False)   # noqa: F841
        wx.MessageBox(message, title,
                      (wx.ICON_ERROR if error else wx.ICON_INFORMATION) | wx.OK)
        return True
    except Exception:
        return False


def _dialog_text(text: str, limit_lines: int = 40) -> str:
    """对话框里只放最后若干行 —— 结论和报错都在末尾。"""
    lines = [l for l in text.rstrip().splitlines()]
    if len(lines) > limit_lines:
        head = "（只显示最后 %d 行，完整内容见日志）\n" % limit_lines
        lines = [head] + lines[-limit_lines:]
    return "\n".join(lines)


PROJECT_CONFIG_NAME = ".ioc2kicad.json"


def _read_config(path: Path, label: str) -> dict | None:
    if not path.is_file():
        return None
    try:
        # utf-8-sig：记事本 / PowerShell 生成的 json 常带 BOM
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("%s 无法解析：%s" % (label, exc))
    if not isinstance(data, dict):
        raise RuntimeError("%s 顶层必须是一个对象" % label)
    return data


def collect_config():
    """读配置，**工程内优先**：

        1. <工程目录> / .ioc2kicad.json    ← 正常应该用这个，跟着工程走
        2. 插件目录 / settings.json        ← 只作全局兜底（机器级默认）
        3. 都没有                            ← 自动模式：IPC 取工程，.ioc 用符号里记录的

    返回 (合并后的配置, 工程目录, 工程目录来源, 配置来源说明)
    """
    global_cfg = _read_config(HERE / "settings.json", "插件 settings.json") or {}

    # 先要知道是哪个工程：全局配置 project -> 环境变量 -> IPC
    proj, proj_note = resolve_default_project(global_cfg)

    local_path = proj / PROJECT_CONFIG_NAME
    local_cfg = _read_config(local_path, "工程配置 " + PROJECT_CONFIG_NAME)

    if local_cfg is not None:
        merged = dict(global_cfg)
        merged.update(local_cfg)
        if local_cfg.get("project"):
            p2 = _as_path(local_cfg["project"]).resolve()
            if p2.is_dir():
                proj, proj_note = p2, "工程配置里的 project"
        return merged, proj, proj_note, "%s（%s）" % (PROJECT_CONFIG_NAME, local_path)

    if global_cfg:
        return global_cfg, proj, proj_note, "插件 settings.json（全局兜底）"

    return {}, proj, proj_note, "无（自动模式）"


def resolve_converter(settings: dict) -> Path:
    """优先用 settings.json 指定的（开发用），否则用插件目录里自带的 ioc2kicad.py。"""
    configured = settings.get("converter")
    if configured:
        p = Path(os.path.expandvars(str(configured))).expanduser()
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
    """通过 IPC 问 KiCad 当前工程的目录（只在没配 project 时用）。"""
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
            "请在 **PCB 编辑器** 里点这个按钮，或在 settings.json 里配置 \"project\"。"
            % exc)

    p = Path(raw)
    # project.path 可能是 .kicad_pro 文件，也可能直接是工程目录
    return p if p.is_dir() else p.parent


def _as_path(value) -> Path:
    return Path(os.path.expandvars(str(value))).expanduser()


def resolve_default_project(settings: dict) -> tuple[Path, str]:
    """返回 (工程目录, 来源说明)。"""
    configured = settings.get("project")
    if configured:
        proj = _as_path(configured).resolve()
        if not proj.is_dir():
            raise RuntimeError("settings.json 里配的 \"project\" 不存在：\n    %s" % proj)
        return proj, "settings.json"

    override = os.environ.get("IOC2KICAD_PROJECT")
    if override:
        return _as_path(override).resolve(), "环境变量 IOC2KICAD_PROJECT（调试用）"

    return project_dir_from_kicad().resolve(), "KiCad 当前工程"


def build_targets(settings: dict, proj: Path, proj_note: str) -> list[dict]:
    """把配置翻译成若干次引擎调用。

    每个 target: {"name": 显示名, "argv": [引擎参数...]}
    """
    global_args = [str(a) for a in (settings.get("extra_args") or [])]
    print("工程目录: %s（来自 %s）" % (proj, proj_note))

    raw_targets = settings.get("targets") or []
    if not raw_targets:
        # 一个工程一颗 MCU：库交给引擎自动识别；
        # 顶层 "ioc" 可覆盖符号里记录的来源（换绑就改这一行，不用命令行）
        argv = ["--update-project", str(proj)]
        default_ioc = settings.get("ioc")
        if default_ioc:
            ioc = _as_path(default_ioc)
            if not ioc.is_file():
                raise RuntimeError(
                    "settings.json 里配置的 ioc 不存在：\n    %s" % ioc)
            argv += ["--ioc", str(ioc)]
            print("使用配置指定的 .ioc: %s" % ioc)
        return [{"name": "(自动识别)", "argv": argv + global_args}]

    if not isinstance(raw_targets, list):
        raise RuntimeError("settings.json 的 \"targets\" 必须是数组")

    out: list[dict] = []
    skipped: list[str] = []
    for idx, t in enumerate(raw_targets, 1):
        if not isinstance(t, dict):
            raise RuntimeError("targets 第 %d 项不是对象" % idx)
        label = t.get("name") or t.get("lib") or t.get("ioc") or ("target-%d" % idx)
        if t.get("enabled") is False:
            skipped.append(str(label))
            continue

        t_proj = proj
        if t.get("project"):
            t_proj = _as_path(t["project"]).resolve()
            if not t_proj.is_dir():
                raise RuntimeError("targets 第 %d 项的 project 不存在：%s" % (idx, t_proj))

        argv = ["--update-project", str(t_proj)]
        if t.get("ioc"):
            ioc = _as_path(t["ioc"])
            if not ioc.is_file():
                raise RuntimeError("targets 第 %d 项的 ioc 不存在：%s" % (idx, ioc))
            argv += ["--ioc", str(ioc)]
        if t.get("lib"):
            argv += ["--lib-name", str(t["lib"])]
        if t.get("symbol_name"):
            argv += ["--symbol-name", str(t["symbol_name"])]
        argv += global_args
        argv += [str(a) for a in (t.get("extra_args") or [])]

        out.append({"name": str(label), "argv": argv})

    if skipped:
        print("已跳过（enabled=false）: %s" % ", ".join(skipped))
    if not out:
        raise RuntimeError("settings.json 里所有 target 都被禁用了，没有可执行的任务")
    return out


def main() -> int:
    buf = io.StringIO()
    log("=== action start ===")
    results: list[tuple[str, int]] = []
    failures: list[tuple[str, str]] = []   # (目标名, 失败原因) —— 弹窗里要置顶显示
    try:
        # stderr 也要收：argparse 的用法/错误信息和引擎的 SystemExit 说明都走 stderr
        with redirect_stdout(buf), redirect_stderr(buf):
            settings, proj, proj_note, cfg_src = collect_config()
            popup_mode = str(settings.get("popup", "errors")).strip().lower()
            print("配置来源: %s" % cfg_src)
            tool = resolve_converter(settings)
            print("引擎脚本: %s" % tool)
            targets = build_targets(settings, proj, proj_note)
            print("共 %d 个更新目标\n" % len(targets))

            sys.path.insert(0, str(tool.parent))
            import ioc2kicad as engine

            for n, t in enumerate(targets, 1):
                print("=" * 68)
                print("目标 %d/%d: %s" % (n, len(targets), t["name"]))
                print("参数: %s" % " ".join(t["argv"]))
                print("=" * 68)
                try:
                    rc = engine.main(t["argv"])
                except SystemExit as exc:      # 引擎用 SystemExit 报参数/环境错误
                    if isinstance(exc.code, int) or exc.code is None:
                        rc = exc.code or 0
                        if rc:
                            failures.append((t["name"], "退出码 %d" % rc))
                    else:
                        # SystemExit("多行说明") —— 这才是真正的失败原因，必须显示出来
                        print(exc.code)
                        failures.append((t["name"], str(exc.code)))
                        rc = 1
                except Exception as exc:
                    traceback.print_exc(file=buf)
                    failures.append((t["name"], "%s: %s" % (type(exc).__name__, exc)))
                    rc = 1
                results.append((t["name"], rc))
                print()

            print("-" * 68)
            print("汇总:")
            for name, rc in results:
                print("  %s %-42s %s" % ("✓" if rc == 0 else "✗", name,
                                        "成功" if rc == 0 else "失败（rc=%d）" % rc))
            if all(rc == 0 for _, rc in results):
                print("\n下一步：切到原理图编辑器 → [工具] → [从库更新符号] → 勾选对应库")
    except Exception:
        traceback.print_exc(file=buf)
        results = results or [("(初始化)", 1)]

    text = buf.getvalue()
    log(text)
    # KiCad 10.0.1+ 会把插件进程的 stdout 显示成警告消息，但那只是一闪而过的状态条，
    # 失败时容易完全看不到 —— 所以在 KiCad 里运行时再弹一个对话框。
    print(text)
    print("日志: %s" % LOG_FILE)

    failed = not results or any(rc != 0 for _, rc in results)
    try:
        mode = popup_mode
    except NameError:
        mode = "errors"
    want = (mode == "always") or (failed and mode != "never")
    if want and _popup_allowed():
        title = ("CubeMX Symbol Updater — 失败" if failed
                 else "CubeMX Symbol Updater — 完成")
        # 结论放最前面：原文里前半段是配置/参数之类的铺垫，问题往往在中间
        head = []
        if failures:
            head.append("失败原因：")
            for name, why in failures:
                first = (why or "").strip().splitlines()
                head.append("  ✗ %s：%s" % (name, first[0] if first else "未知错误"))
            head.append("")
        body = ("\n".join(head) + "—— 详细输出（末尾）——\n"
                + _dialog_text(text) + "\n\n日志: %s" % LOG_FILE)
        log("弹窗: %s" % title)
        if not show_popup(title, body, error=failed):
            log("弹窗失败（无可用 GUI），已退回仅打印")

    return 0 if results and all(rc == 0 for _, rc in results) else 1


if __name__ == "__main__":
    sys.exit(main())
