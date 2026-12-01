#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ioc2kicad.py —— 把 STM32CubeMX 工程 (.ioc) 转换成项目专属的 KiCad 原理图符号

三方数据按 **封装引脚号(Position)** 合并，不依赖任何 "第几个引脚" 的顺序：
    1. <project>.ioc                    CubeMX 工程：每根引脚分配的功能(Signal) / 用户标签(GPIO_Label)
    2. <CubeMX>/db/mcu/<Mcu.Name>.xml   器件库：引脚号(Position) / 电气类型(Type) / 全部可选功能
    3. KiCad MCU_ST_<family>.kicad_sym  官方符号：基线几何、引脚号、alternate functions

生成结果是一个 **独立（不 (extends)）** 的符号，官方库升级不会影响它。

用法：
    python ioc2kicad.py --ioc D:\\3phase_inverter\\Software\\Software.ioc \\
                        --out D:\\3phase_inverter\\Software\\kicad

主要选项：
    --name-sep   "-"      引脚名各段之间的分隔符
    --no-label            不把 GPIO_Label 拼进引脚名
    --width-scale 1.10    估算引脚名字宽时每个字符的宽度系数（以 1.27mm 字号为基准）
    --no-widen            不自动加宽符号体
    --power-as-power-in   把 CubeMX 判定为 Power 的引脚统一成 power_in
                          （官方 ST 库里 VSS 被写成 passive，与其 VDD 不一致）
    --lib                 指定 KiCad 符号库文件（默认按 Mcu.Family 自动查找）
    --cubemx-db           指定 CubeMX db/mcu 目录
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------- #
#  s-expression：最小解析器 / 输出器
# --------------------------------------------------------------------------- #

_PIN_NAME_BRACKET = re.compile(r"\s*\[[^\]]*\]")
_PIN_NAME_PAREN = re.compile(r"\s*\([^)]*\)")
_PIN_NAME_DASH = re.compile(r"\s*-\s*")
_PIN_NAME_SPACE = re.compile(r"\s{2,}")


def norm_pin_name(name: str) -> str:
    """把 CubeMX 器件库里的引脚名清成适合画在符号上的形式。

    CubeMX 会写成 `PA11 [PA9]`、`PC14-OSC32_IN (PC14)`、`PF2 - NRST` 这类
    带 pin-remap 变体说明的名字；括号里是"另一种布局下叫什么"。
    """
    s = _PIN_NAME_BRACKET.sub("", name or "")
    s = _PIN_NAME_PAREN.sub("", s)
    s = _PIN_NAME_DASH.sub("-", s)
    s = _PIN_NAME_SPACE.sub(" ", s)
    return s.strip().strip("-") or (name or "").strip()


class Sym(str):
    """未加引号的原子"""
    __slots__ = ()


class QStr(str):
    """带引号的字符串"""
    __slots__ = ()


class SList(list):
    """括号列表"""
    __slots__ = ()


_TOKEN_RE = re.compile(r'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))', re.S)


def parse_sexpr(text: str) -> SList:
    """把 s-expression 文本解析成 SList / Sym / QStr 树。"""
    stack: list[SList] = []
    root: SList | None = None
    pos = 0
    n = len(text)
    while pos < n:
        m = _TOKEN_RE.match(text, pos)
        if not m:
            if text[pos:].strip() == "":
                break
            raise ValueError("无法解析的位置 %d: %r" % (pos, text[pos:pos + 40]))
        pos = m.end()
        if m.group(1):                                   # (
            node = SList()
            if stack:
                stack[-1].append(node)
            else:
                root = node
            stack.append(node)
        elif m.group(2):                                 # )
            if not stack:
                raise ValueError("括号不匹配于 %d" % pos)
            stack.pop()
        elif m.group(3) is not None:                     # "string"
            raw = m.group(3)
            raw = raw.replace('\\"', '"').replace("\\\\", "\\")
            node = QStr(raw)
            if not stack:
                raise ValueError("字符串不在列表内")
            stack[-1].append(node)
        else:                                            # atom
            if not stack:
                raise ValueError("原子不在列表内")
            stack[-1].append(Sym(m.group(4)))
    if root is None:
        raise ValueError("空输入")
    return root


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def render_sexpr(node, indent: int = 0) -> str:
    """按 KiCad 的排版习惯输出。"""
    pad = "\t" * indent
    if isinstance(node, QStr):
        return pad + '"' + _esc(node) + '"'
    if isinstance(node, Sym):
        return pad + str(node)

    head = pad + "("
    i = 0
    while i < len(node) and not isinstance(node[i], SList):
        head += ('"' + _esc(node[i]) + '"') if isinstance(node[i], QStr) else str(node[i])
        if i + 1 < len(node) and not isinstance(node[i + 1], SList):
            head += " "
        i += 1
    if i >= len(node):
        return head + ")"

    out = [head]
    for child in node[i:]:
        out.append(render_sexpr(child, indent + 1))
    out.append(pad + ")")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
#  小工具
# --------------------------------------------------------------------------- #

def head(node) -> str:
    """列表的第一个原子"""
    return str(node[0]) if node else ""


def children(node, tag: str) -> list:
    return [c for c in node if isinstance(c, SList) and head(c) == tag]


def child(node, tag: str):
    cs = children(node, tag)
    return cs[0] if cs else None


def find_deep(node, tag: str):
    """深度优先找第一个 tag 列表"""
    if isinstance(node, SList):
        if head(node) == tag:
            return node
        for c in node:
            r = find_deep(c, tag)
            if r is not None:
                return r
    return None


def extract_balanced(text: str, start: int) -> str:
    """从 start 处的 '(' 起，取出配平的括号块（正确跳过字符串）。"""
    depth = 0
    i = start
    in_str = False
    n = len(text)
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        i += 1
    raise ValueError("括号未配平")


def find_symbol_block(text: str, symbol_name: str) -> str | None:
    """在 .kicad_sym 文本里定位某个顶层符号并取出其块。"""
    pat = re.compile(r'\n\s*\(symbol\s+"' + re.escape(symbol_name) + r'"')
    m = pat.search(text)
    if not m:
        return None
    start = text.index("(", m.start())
    return extract_balanced(text, start)


# --------------------------------------------------------------------------- #
#  CubeMX .ioc
# --------------------------------------------------------------------------- #

_UNICODE_ESC_RE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _ioc_unescape(s: str) -> str:
    """还原 .ioc 里的转义。

    CubeMX 会把非 ASCII 的工程名写成 `Tof\\u9A71\\u52A8...`，冒号写成 `\\:`。
    注意只处理这两种，**不要**动普通反斜杠（Windows 路径原样保留）。
    """
    if "\\" not in s:
        return s
    s = _UNICODE_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
    s = s.replace("\\:", ":")
    return s


_SYMBOL_BAD_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s: str, fallback: str = "symbol") -> str:
    """符号名 / 文件名安全化：KiCad 不允许这些字符，也避免被当成路径。"""
    out = _SYMBOL_BAD_RE.sub("_", (s or "").strip()).strip("._ ")
    return out or fallback


@dataclass
class IocProject:
    path: Path
    entries: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "IocProject":
        entries: dict[str, str] = {}
        with path.open("r", encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                entries[k.strip()] = v.strip()
        return cls(path=path, entries=entries)

    def get(self, key: str, default: str = "") -> str:
        return _ioc_unescape(self.entries.get(key, default))

    # ---- 器件信息 ----
    @property
    def mcu_name(self) -> str:
        """CubeMX 器件库里的型号（带括号通配，如 STM32G474V(B-C-E)Tx）"""
        return self.get("Mcu.Name")

    @property
    def user_name(self) -> str:
        """CubeMX 界面上的具体型号（如 STM32G474VCTx）——通常与 KiCad 符号名一致"""
        return self.get("Mcu.UserName") or self.get("ProjectManager.DeviceId")

    @property
    def family(self) -> str:
        return self.get("Mcu.Family")

    @property
    def package(self) -> str:
        return self.get("Mcu.Package")

    @property
    def project_name(self) -> str:
        return self.get("ProjectManager.ProjectName")

    @property
    def cpn(self) -> str:
        return self.get("Mcu.CPN")

    @property
    def cubemx_version(self) -> str:
        return self.get("MxCube.Version")

    @property
    def mxdb_version(self) -> str:
        return self.get("MxDb.Version")

    # ---- 引脚分配 ----
    _PIN_KEY_RE = re.compile(r"^(P[A-Z]\d+(?:-[A-Za-z0-9_]+)?)\.(Signal|GPIO_Label|Mode)$")

    def pin_assignments(self) -> dict[str, dict[str, str]]:
        """{ 引脚名: {"signal":..., "label":..., "mode":...} }"""
        out: dict[str, dict[str, str]] = {}
        for k, v in self.entries.items():
            m = self._PIN_KEY_RE.match(k)
            if not m:
                continue
            pin, attr = m.group(1), m.group(2)
            slot = out.setdefault(pin, {})
            key = {"Signal": "signal", "GPIO_Label": "label", "Mode": "mode"}[attr]
            slot[key] = _ioc_unescape(v)
        # 只保留真正有信号分配的引脚
        return {p: a for p, a in out.items() if a.get("signal")}

    def peripheral_modes(self) -> dict[str, str]:
        """{ 外设实例: 工作模式 }，例如 SPI2 -> SPI_MODE_MASTER

        注意要排除引脚键（PA0.Mode=IN1-Differential 这种），
        引脚名形如 P<端口><序号>，和外设实例名（SPI2/USART1/TIM3）容易混淆。
        """
        out = {}
        for k, v in self.entries.items():
            m = re.match(r"^([A-Z][A-Z0-9]*\d+)\.Mode$", k)
            if not m:
                continue
            name = m.group(1)
            if re.match(r"^P[A-Z]\d+$", name):      # 引脚键，不是外设
                continue
            out[name] = v
        return out

    def pin_modes(self) -> dict[str, str]:
        """{ 引脚名: 工作模式 }，例如 PA0 -> IN1-Differential（差分对信息在这里）"""
        out = {}
        for k, v in self.entries.items():
            m = re.match(r"^(P[A-Z]\d+(?:-[A-Za-z0-9_]+)?)\.Mode$", k)
            if m:
                out[m.group(1)] = v
        return out


# --------------------------------------------------------------------------- #
#  CubeMX 器件数据库 XML
# --------------------------------------------------------------------------- #

NS = "{http://mcd.rou.st.com/modules.php?name=mcu}"


@dataclass
class McuPin:
    name: str           # 器件库里的原始名（用于和 .ioc 键匹配）
    position: int       # 封装引脚号
    cube_type: str      # Power / I/O / Input / Output ...
    signals: list[str]  # 该引脚全部可选功能
    variant: str = ""   # CubeMX 的 pin-remap 变体标记（空 = 默认布局）
    display_name: str = ""   # 归一化后适合显示的名字

    def __post_init__(self):
        if not self.display_name:
            self.display_name = norm_pin_name(self.name)


@dataclass
class McuDb:
    path: Path
    ref_name: str = ""
    package: str = ""
    by_position: dict[int, McuPin] = field(default_factory=dict)
    by_name: dict[str, list[McuPin]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "McuDb":
        tree = ET.parse(str(path))
        root = tree.getroot()
        db = cls(path=path,
                 ref_name=root.get("RefName", "") or "",
                 package=root.get("Package", "") or "")
        for el in root.iter(NS + "Pin"):
            name = (el.get("Name") or "").strip()
            pos_s = (el.get("Position") or "").strip()
            if not name or not pos_s.isdigit():
                continue
            pin = McuPin(
                name=name,
                position=int(pos_s),
                cube_type=(el.get("Type") or "").strip(),
                signals=[(s.get("Name") or "").strip()
                         for s in el.findall(NS + "Signal")
                         if (s.get("Name") or "").strip()],
                variant=(el.get("Variant") or "").strip(),
            )
            prev = db.by_position.get(pin.position)
            # 同一封装位置可能有 pin-remap 变体：默认布局（无 Variant）优先
            if prev is None or (prev.variant and not pin.variant):
                db.by_position[pin.position] = pin
            db.by_name.setdefault(pin.name, []).append(pin)
        return db


def lookup_assignment(assignments: dict, name: str) -> dict:
    """.ioc 里的键可能是原名也可能被归一化过，两种都试。"""
    hit = assignments.get(name)
    if hit:
        return hit
    key = norm_pin_name(name)
    for k, v in assignments.items():
        if norm_pin_name(k) == key:
            return v
    return {}


# --------------------------------------------------------------------------- #
#  电气类型映射
# --------------------------------------------------------------------------- #

CUBE_TYPE_MAP = {
    "Power": "power_in",
    "I/O": "bidirectional",
    "Input": "input",
    "Output": "output",
    "Reset": "input",
    "Boot": "input",
    "MonoIO": "bidirectional",   # CubeMX 的单向 IO（如 USB）
}

# 依据 CubeMX 的 Signal 名字细化电气类型（按顺序匹配，第一条命中即用）。
# 官方 ST 符号里 284 个 alternate 全是 bidirectional，所以这一层是 ERC 真正可用的关键。
SIGNAL_TYPE_RULES = [
    (r"^ADC\d+_IN\d*$",        "input"),
    (r"^ADC\d+_EXTI\d*$",      "input"),
    (r"^OPAMP\d+_VIN",         "input"),
    (r"^OPAMP\d+_VOUT$",       "output"),
    (r"^COMP\d+_IN",           "input"),
    (r"^COMP\d+_OUT$",         "output"),
    (r"^DAC\d+_OUT\d*$",       "output"),
    (r"^(USART|UART|LPUART)\d+_TX$",  "output"),
    (r"^(USART|UART|LPUART)\d+_RX$",  "input"),
    (r"^(SPI|I2S)\d+_MOSI$",   "output"),
    (r"^(SPI|I2S)\d+_MISO$",   "input"),
    (r"^(SPI|I2S)\d+_SCK$",    "output"),
    (r"^(SPI|I2S)\d+_NSS$",    "output"),
    (r"^I2C\d+_SDA$",          "bidirectional"),
    (r"^I2C\d+_SCL$",          "output"),
    (r"^SYS_JTMS-SWDIO$",      "bidirectional"),
    (r"^SYS_SWDIO$",           "bidirectional"),
    (r"^SYS_SWCLK$",           "input"),
    (r"^SYS_SWO$",             "output"),
    (r"^SYS_JTCK-SWCLK$",      "input"),
    (r"^SYS_JTDO-SWO$",        "output"),
    (r"^SYS_JTDI$",            "input"),
    (r"^SYS_NJTRST$",          "input"),
    (r"^SYS_WKUP\d*$",         "input"),
    (r"^RCC_OSC_IN$",          "input"),
    (r"^RCC_OSC_OUT$",         "output"),
    (r"^RCC_OSC32_IN$",        "input"),
    (r"^RCC_OSC32_OUT$",       "output"),
    (r"^GPIO_Output$",         "output"),
    (r"^GPIO_Input$",          "input"),
    (r"^GPIO_Analog$",         "input"),
    (r"^GPIO_EXTI",            "input"),
]


def resolve_electrical_type(cube_type: str, signal: str,
                            extra_rules: list | None = None) -> tuple[str, str]:
    """返回 (kicad_type, 依据说明)"""
    rules = list(extra_rules or []) + SIGNAL_TYPE_RULES
    for pat, ktype in rules:
        if re.search(pat, signal or ""):
            return ktype, "signal:%s" % pat
    return CUBE_TYPE_MAP.get(cube_type, "passive"), "cubeType:%s" % cube_type


# --------------------------------------------------------------------------- #
#  KiCad 符号库
# --------------------------------------------------------------------------- #

@dataclass
class KicadPin:
    number: str
    name: str
    etype: str
    style: str
    node: SList          # 原始的 (pin ...) 列表，便于原地改写
    at: SList            # (at x y angle)
    length: float
    alternates: list[tuple[str, str]] = field(default_factory=list)

    @property
    def x(self) -> float:
        return float(self.at[1])

    @property
    def y(self) -> float:
        return float(self.at[2])

    @property
    def angle(self) -> float:
        return float(self.at[3]) if len(self.at) > 3 else 0.0


@dataclass
class KicadSymbol:
    lib_path: Path
    lib_version: str
    lib_generator: str
    lib_generator_version: str
    name: str                      # 要生成的符号名
    source_name: str               # 基线符号名
    tree: SList                    # 基线符号的 (symbol ...) 树
    units: list[SList] = field(default_factory=list)
    pins: list[KicadPin] = field(default_factory=list)


def locate_kicad_lib(family: str, explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit("指定的符号库不存在: %s" % p)
        return p

    candidates = []
    if os.environ.get("KICAD10_SYMBOL_DIR"):
        candidates.append(Path(os.environ["KICAD10_SYMBOL_DIR"]))
    candidates += [
        Path(r"C:\Program Files\KiCad\10.0\share\kicad\symbols"),
        Path(r"C:\Program Files\KiCad\9.0\share\kicad\symbols"),
        Path("/usr/share/kicad/symbols"),
        Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/symbols"),
    ]
    fname = "MCU_ST_%s.kicad_sym" % family
    for d in candidates:
        p = d / fname
        if p.is_file():
            return p
    raise SystemExit(
        "找不到符号库 %s。请用 --lib 指定，或设置环境变量 KICAD10_SYMBOL_DIR。\n"
        "已尝试: %s" % (fname, ", ".join(str(c) for c in candidates)))


def load_kicad_symbol(lib_path: Path, symbol_name: str, new_name: str) -> KicadSymbol:
    text = lib_path.read_text(encoding="utf-8-sig", errors="strict")

    m = re.search(r"\(version\s+(\d+)\)", text)
    lib_version = m.group(1) if m else "20211014"
    m = re.search(r'\(generator\s+"([^"]*)"\)', text)
    lib_generator = m.group(1) if m else "kicad_symbol_editor"
    m = re.search(r'\(generator_version\s+"([^"]*)"\)', text)
    lib_generator_version = m.group(1) if m else ""

    # 具体型号符号（可能 extends 基线符号）
    block = find_symbol_block(text, symbol_name)
    if block is None:
        raise SystemExit("符号库里找不到符号 '%s'（库: %s）" % (symbol_name, lib_path))
    concrete_tree = parse_sexpr(block)

    ext = child(concrete_tree, "extends")
    if ext is not None:
        source_name = str(ext[1])
        base_block = find_symbol_block(text, source_name)
        if base_block is None:
            raise SystemExit("基线符号 '%s' 不在库中（KiCad 要求 extends 的同库存在）" % source_name)
        base_tree = parse_sexpr(base_block)
    else:
        source_name = symbol_name
        base_tree = concrete_tree

    sym = KicadSymbol(
        lib_path=lib_path, lib_version=lib_version,
        lib_generator=lib_generator, lib_generator_version=lib_generator_version,
        name=new_name, source_name=source_name, tree=base_tree,
    )

    # 收集单位子符号里的引脚
    for unit in children(base_tree, "symbol"):
        sym.units.append(unit)
        for pin_node in children(unit, "pin"):
            at = child(pin_node, "at")
            length = child(pin_node, "length")
            name_node = child(pin_node, "name")
            num_node = child(pin_node, "number")
            if at is None or name_node is None or num_node is None:
                continue
            alts = []
            for a in children(pin_node, "alternate"):
                alts.append((str(a[1]), str(a[2]) if len(a) > 2 else "bidirectional"))
            sym.pins.append(KicadPin(
                number=str(num_node[1]),
                name=str(name_node[1]),
                etype=str(pin_node[1]),
                style=str(pin_node[2]) if len(pin_node) > 2 else "line",
                node=pin_node,
                at=at,
                length=float(length[1]) if length is not None else 2.54,
                alternates=alts,
            ))

    # 子符号重命名为 <新符号名>_<unit>_<demorgan>
    for unit in sym.units:
        unit_name = str(unit[1])
        mm = re.match(re.escape(source_name) + r"_(.+)$", unit_name)
        suffix = mm.group(1) if mm else unit_name
        unit[1] = QStr("%s_%s" % (new_name, suffix))

    sym.tree[1] = QStr(new_name)
    _carry_over_properties(sym.tree, concrete_tree)
    return sym


_PROP_CARRY = ("Footprint", "Datasheet", "Description", "ki_keywords", "ki_fp_filters")


def _carry_over_properties(target_tree: SList, concrete_tree: SList) -> None:
    """把具体型号符号上更精确的属性搬到基线符号树上。"""
    for tag in _PROP_CARRY:
        src = None
        for p in children(concrete_tree, "property"):
            if str(p[1]) == tag:
                src = p
                break
        if src is None:
            continue
        dst = None
        for p in children(target_tree, "property"):
            if str(p[1]) == tag:
                dst = p
                break
        if dst is None:
            continue
        dst[2] = src[2]
    # Value 属性 = 新符号名
    for p in children(target_tree, "property"):
        if str(p[1]) == "Value":
            p[2] = QStr(str(target_tree[1]))


def set_property(tree: SList, name: str, value: str, hidden: bool = True) -> None:
    for p in children(tree, "property"):
        if str(p[1]) == name:
            p[2] = QStr(value)
            return
    # 新建一个
    node = SList([Sym("property"), QStr(name), QStr(value),
                  SList([Sym("at"), Sym("0"), Sym("0"), Sym("0")]),
                  SList([Sym("show_name"), Sym("no")]),
                  SList([Sym("do_not_autoplace"), Sym("no")])])
    if hidden:
        node.append(SList([Sym("hide"), Sym("yes")]))
    node.append(SList([Sym("effects"),
                       SList([Sym("font"), SList([Sym("size"), Sym("1.27"), Sym("1.27")])])]))
    # 插到最后一个 property 之后
    last = -1
    for i, c in enumerate(tree):
        if isinstance(c, SList) and head(c) == "property":
            last = i
    tree.insert(last + 1, node)


# --------------------------------------------------------------------------- #
#  几何：自动加宽符号体
# --------------------------------------------------------------------------- #

def widen_body(sym: KicadSymbol, width_scale: float, gap: float = 2.54,
               grid: float = 1.27) -> dict:
    """按最长引脚名调整符号体尺寸，并同步平移对应边上的引脚。

    * 左右方向：侧边引脚名向符号体内延伸，两侧加起来放不下就左右各加宽。
    * 上下方向：上下排引脚的**名字是竖着写的**，会伸进符号体；
      如果伸得比最靠边的侧边引脚还深，就把符号体上下拉高，
      否则会和侧边引脚名压在一起（实测 100 脚 G474 就出现了这个问题）。

    只在需要时才调整，返回改动摘要。
    """
    rect = None
    for unit in sym.units:
        r = child(unit, "rectangle")
        if r is not None:
            rect = r
            break
    if rect is None:
        return {"widened": False, "reason": "符号里没有 rectangle"}

    start = child(rect, "start")
    end = child(rect, "end")
    x_left, y_bottom = float(start[1]), float(start[2])
    x_right, y_top = float(end[1]), float(end[2])
    char_w = 1.27 * width_scale

    info: dict = {"widened": False, "old_body_x": [x_left, x_right],
                  "old_body_y": [y_bottom, y_top]}

    # ---------------- 左右 ----------------
    left_req = right_req = 0.0
    left_names: list[str] = []
    right_names: list[str] = []

    for p in sym.pins:
        if not p.name:
            continue
        w = len(p.name) * char_w
        # 角度 0 且 x 在左侧 → 引脚朝右，名字在符号体内向右延伸
        if p.angle == 0 and p.x <= x_left:
            left_req = max(left_req, w)
            left_names.append(p.name)
        elif p.angle == 180 and p.x >= x_right:
            right_req = max(right_req, w)
            right_names.append(p.name)

    cur_left = abs(x_left)
    cur_right = abs(x_right)
    extra_left = max(0.0, (left_req + gap / 2) - cur_left)
    extra_right = max(0.0, (right_req + gap / 2) - cur_right)
    extra_left = math.ceil(extra_left / grid) * grid
    extra_right = math.ceil(extra_right / grid) * grid

    if extra_left > 0 or extra_right > 0:
        for p in sym.pins:
            if p.angle == 0 and p.x <= x_left:
                p.at[1] = Sym(_fmt(p.x - extra_left))
            elif p.angle == 180 and p.x >= x_right:
                p.at[1] = Sym(_fmt(p.x + extra_right))
        start[1] = Sym(_fmt(x_left - extra_left))
        end[1] = Sym(_fmt(x_right + extra_right))
        x_left -= extra_left
        x_right += extra_right
        info.update(widened=True, extra_left=extra_left, extra_right=extra_right,
                    left_longest=max(left_names, key=len) if left_names else "",
                    right_longest=max(right_names, key=len) if right_names else "")

    # ---------------- 上下 ----------------
    top_names = [p.name for p in sym.pins if p.angle == 270.0 and p.name]
    bot_names = [p.name for p in sym.pins if p.angle == 90.0 and p.name]
    side_pins = [p for p in sym.pins if p.angle in (0.0, 180.0)]

    extra_top = extra_bot = 0.0
    if side_pins and (top_names or bot_names):
        top_w = max((len(n) * char_w for n in top_names), default=0.0)
        bot_w = max((len(n) * char_w for n in bot_names), default=0.0)
        topmost = max(p.y for p in side_pins)
        bottommost = min(p.y for p in side_pins)
        req_top = topmost + 0.635 + gap + top_w
        req_bot = bottommost - 0.635 - gap - bot_w
        extra_top = math.ceil(max(0.0, req_top - y_top) / grid) * grid
        extra_bot = math.ceil(max(0.0, y_bottom - req_bot) / grid) * grid

    if extra_top > 0 or extra_bot > 0:
        for p in sym.pins:
            if p.angle == 270.0:
                p.at[2] = Sym(_fmt(p.y + extra_top))
            elif p.angle == 90.0:
                p.at[2] = Sym(_fmt(p.y - extra_bot))
        end[2] = Sym(_fmt(y_top + extra_top))
        start[2] = Sym(_fmt(y_bottom - extra_bot))
        # Reference / Value / Footprint 等属性跟着符号体走，别落进体内
        for prop in children(sym.tree, "property"):
            at = child(prop, "at")
            if at is None or len(at) < 3:
                continue
            py = float(at[2])
            if py > y_top:
                at[2] = Sym(_fmt(py + extra_top))
            elif py < y_bottom:
                at[2] = Sym(_fmt(py - extra_bot))
        y_top += extra_top
        y_bottom -= extra_bot
        info.update(widened=True, extra_top=extra_top, extra_bottom=extra_bot)

    info["new_body_x"] = [round(x_left, 3), round(x_right, 3)]
    info["new_body_y"] = [round(y_bottom, 3), round(y_top, 3)]
    return info


def _fmt(v: float) -> str:
    s = "%.4f" % v
    s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


# --------------------------------------------------------------------------- #
#  转换主体
# --------------------------------------------------------------------------- #

@dataclass
class PinRow:
    position: int
    db_name: str
    cube_type: str
    kicad_name: str
    new_name: str
    kicad_etype: str
    new_etype: str
    new_style: str
    signal: str
    label: str
    alt_count: int
    type_reason: str
    changed_name: bool
    changed_type: bool


OPTION_KEYS = ("name_sep", "no_label", "strip_pin_suffix",
               "width_scale", "no_widen", "power_as_power_in")
OPTION_DEFAULTS = {
    "name_sep": "-",
    "no_label": False,
    "strip_pin_suffix": False,
    "width_scale": 1.10,
    "no_widen": False,
    "power_as_power_in": False,
}


def _resolve_options(args) -> dict:
    """算出本次生效的"影响产出"的选项。

    更新模式下沿用它存在符号属性 CubeMX_Options 里的上次设置，
    命令行上**显式给出**的选项优先 —— 这样重跑不会把参数悄悄改回默认值。
    """
    stored: dict = {}
    old = getattr(args, "diff_only_old", None)
    if old and not getattr(args, "reset_options", False):
        raw = old.get("props", {}).get("CubeMX_Options")
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    stored = loaded
            except Exception:
                stored = {}
    opts = dict(OPTION_DEFAULTS)
    opts.update({k: v for k, v in stored.items() if k in OPTION_DEFAULTS})
    for k in OPTION_KEYS:
        v = getattr(args, k, None)
        if v is not None:
            opts[k] = v
    return opts


_FONT = lambda: SList([Sym("effects"),
                         SList([Sym("font"), SList([Sym("size"), Sym("1.27"), Sym("1.27")])])])


def _pin_node(number, name, etype, style, x, y, angle, length, alternates):
    node = SList([
        Sym("pin"), Sym(etype), Sym(style),
        SList([Sym("at"), Sym(_fmt(x)), Sym(_fmt(y)), Sym(str(angle))]),
        SList([Sym("length"), Sym(_fmt(length))]),
        SList([Sym("name"), QStr(name), _FONT()]),
        SList([Sym("number"), QStr(number), _FONT()]),
    ])
    for alt_name, alt_type in alternates:
        node.append(SList([Sym("alternate"), QStr(alt_name), Sym(alt_type), Sym(style)]))
    return node


def _prop_node(name, value, x, y, hide=True):
    node = SList([Sym("property"), QStr(name), QStr(value),
                  SList([Sym("at"), Sym(_fmt(x)), Sym(_fmt(y)), Sym("0")]),
                  SList([Sym("show_name"), Sym("no")]),
                  SList([Sym("do_not_autoplace"), Sym("no")])])
    if hide:
        node.append(SList([Sym("hide"), Sym("yes")]))
    node.append(_FONT())
    return node


def _collect_pins(tree: SList) -> list:
    """从刚构造的符号树里取出引脚对象，供后续加宽/对比/预览复用。"""
    pins = []
    for unit in children(tree, "symbol"):
        for pin_node in children(unit, "pin"):
            at, length = child(pin_node, "at"), child(pin_node, "length")
            nm, num = child(pin_node, "name"), child(pin_node, "number")
            if at is None or nm is None or num is None:
                continue
            pins.append(KicadPin(
                number=str(num[1]), name=str(nm[1]), etype=str(pin_node[1]),
                style=str(pin_node[2]) if len(pin_node) > 2 else "line",
                node=pin_node, at=at,
                length=float(length[1]) if length is not None else 2.54,
                alternates=[(str(a[1]), str(a[2])) for a in children(pin_node, "alternate")],
            ))
    return pins


def build_symbol_from_scratch(db, ioc: "IocProject", opts: dict,
                              symbol_name: str) -> KicadSymbol:
    """不依赖 KiCad 官方符号，直接从 CubeMX 器件库合成一个完整符号。

    官方库里没有这颗型号时（例如 STM32G071C8Ux）用这个模式：
    引脚号/引脚名/电气类型/复用功能全部来自 CubeMX，
    几何布局用"电源在上、VSS 在下、其余按端口分组、左右两列均衡"生成。
    """
    assignments = ioc.pin_assignments()
    extra_rules = []
    rows = []
    for pos in sorted(db.by_position):
        dbpin = db.by_position[pos]
        a = lookup_assignment(assignments, dbpin.name)
        signal = a.get("signal", "")
        label = a.get("label", "")
        pin_label = dbpin.display_name or dbpin.name
        if opts["strip_pin_suffix"] and "-" in pin_label:
            pin_label = pin_label.split("-")[0]
        parts = [pin_label]
        if signal:
            parts.append(signal)
        if label and not opts["no_label"]:
            parts.append(label)
        name = opts["name_sep"].join(parts)
        etype, _ = resolve_electrical_type(dbpin.cube_type, signal, extra_rules)
        is_vref = (dbpin.display_name or dbpin.name).upper().startswith("VREF")
        if is_vref:
            etype = "power_in"
        alts = []
        for sig in dbpin.signals:
            if sig in ("GPIO",) or sig == signal:
                continue
            atype, _ = resolve_electrical_type(dbpin.cube_type, sig, extra_rules)
            if atype == "passive":
                atype = "bidirectional"
            alts.append((sig, atype))
        # 复用功能名不能与引脚名重复
        alts = [(n, ty) for n, ty in alts if n != name]
        rows.append({"pos": pos, "db": dbpin, "name": name, "etype": etype, "alts": alts,
                     "is_power": dbpin.cube_type == "Power" or is_vref,
                     "is_ground": dbpin.name.upper().startswith("VSS")})

    # ---- 分组 ----
    grounds = [r for r in rows if r["is_ground"]]
    powers = [r for r in rows if r["is_power"] and not r["is_ground"]]
    io = [r for r in rows if not r["is_power"] and not r["is_ground"]]

    def port_key(r):
        n = r["db"].display_name or r["db"].name
        return (n[:2] if len(n) >= 2 and n[0] == "P" else "SYS", n)

    groups: dict[str, list] = {}
    for r in sorted(io, key=port_key):
        groups.setdefault(port_key(r)[0], []).append(r)

    left: list = []
    right: list = []
    for key in sorted(groups, key=lambda k: (0 if k == "SYS" else 1, k)):
        (left if len(left) <= len(right) else right).extend(groups[key])

    GRID = 2.54
    pin_len = 2.54
    char_w = 1.27 * float(opts.get("width_scale") or 1.1)

    def snap(v, mode="near"):
        """把坐标对齐到 KiCad 网格（2.54mm），up/down 保证不低于需求。"""
        q = v / GRID
        if mode == "up":
            q = math.ceil(q - 1e-9)
        elif mode == "down":
            q = math.floor(q + 1e-9)
        else:
            q = round(q)
        return round(q * GRID, 4)

    rows = max(len(left), len(right), 1)
    # 顶部对齐、行距 2.54：两侧所有引脚的 y 都是 2.54 的整数倍
    top_y = GRID * ((rows - 1) // 2)
    io_top = top_y
    io_bot = top_y - (rows - 1) * GRID

    top_res = max([len(r["name"]) * char_w for r in powers], default=0.0) + GRID
    bot_res = max([len(r["name"]) * char_w for r in grounds], default=0.0) + GRID
    body_top = snap(io_top + max(top_res, GRID), "up")
    body_bot = snap(io_bot - max(bot_res, GRID), "down")

    left_w = max([len(r["name"]) * char_w for r in left], default=0.0)
    right_w = max([len(r["name"]) * char_w for r in right], default=0.0)
    body_left = snap(-max(15.24, left_w + GRID), "down")
    body_right = snap(max(15.24, right_w + GRID), "up")

    pins_nodes = []

    def add_column(col, side):
        for k, r in enumerate(col):
            x = body_left - pin_len if side == "L" else body_right + pin_len
            angle = 0 if side == "L" else 180
            pins_nodes.append(_pin_node(str(r["pos"]), r["name"], r["etype"], "line",
                                        x, top_y - k * GRID, angle, pin_len, r["alts"]))

    add_column(left, "L")
    add_column(right, "R")

    def add_edge(edge_rows, y, angle):
        n = len(edge_rows)
        if not n:
            return
        step = 2 * GRID if n <= 6 else GRID
        start_x = snap(-((n - 1) * step) / 2.0, "near")
        for k, r in enumerate(edge_rows):
            pins_nodes.append(_pin_node(str(r["pos"]), r["name"], r["etype"], "line",
                                        start_x + k * step, y, angle, pin_len, r["alts"]))

    add_edge(powers, body_top + pin_len, 270)
    add_edge(grounds, body_bot - pin_len, 90)

    # ---- 组装符号树 ----
    unit_0_1 = SList([Sym("symbol"), QStr(symbol_name + "_0_1"),
                      SList([Sym("rectangle"),
                             SList([Sym("start"), Sym(_fmt(body_left)), Sym(_fmt(body_bot))]),
                             SList([Sym("end"), Sym(_fmt(body_right)), Sym(_fmt(body_top))]),
                             SList([Sym("stroke"), SList([Sym("width"), Sym("0.254")]),
                                    SList([Sym("type"), Sym("default")])]),
                             SList([Sym("fill"), SList([Sym("type"), Sym("background")])])])])
    unit_1_1 = SList([Sym("symbol"), QStr(symbol_name + "_1_1")] + pins_nodes)

    ds = "https://www.st.com/resource/en/datasheet/%s.pdf" % (
        re.sub(r"x$", "", ioc.user_name).lower() or ioc.user_name.lower())
    tree = SList([
        Sym("symbol"), QStr(symbol_name),
        SList([Sym("exclude_from_sim"), Sym("no")]),
        SList([Sym("in_bom"), Sym("yes")]),
        SList([Sym("on_board"), Sym("yes")]),
        SList([Sym("in_pos_files"), Sym("yes")]),
        SList([Sym("duplicate_pin_numbers_are_jumpers"), Sym("no")]),
        _prop_node("Reference", "U", body_left, body_top + 2.54, hide=False),
        _prop_node("Value", symbol_name, body_right, body_top + 2.54, hide=False),
        _prop_node("Footprint", "", body_left, body_bot),
        _prop_node("Datasheet", ds, body_left, body_bot),
        _prop_node("Description",
                   "%s (%s), synthesised from CubeMX - no official KiCad symbol"
                   % (ioc.user_name, ioc.package), body_left, body_bot),
        _prop_node("CubeMX_Base", "(synthesised)", body_left, body_bot),
        unit_0_1, unit_1_1,
    ])

    sym = KicadSymbol(
        lib_path=Path("."), lib_version="20251024",
        lib_generator="ioc2kicad", lib_generator_version="",
        name=symbol_name, source_name="(synthesised from CubeMX)", tree=tree,
    )
    sym.units = [unit_0_1, unit_1_1]
    sym.pins = _collect_pins(tree)
    return sym


def convert(args) -> int:
    ioc_path = Path(args.ioc).resolve()
    if not ioc_path.is_file():
        raise SystemExit("找不到 .ioc 文件: %s" % ioc_path)

    # 输出位置：优先用 --lib-out 指定的完整路径（更新模式），否则按 --out 目录 + 工程名
    forced_lib_out = Path(args.lib_out).resolve() if getattr(args, "lib_out", None) else None
    if forced_lib_out is not None:
        out_dir = forced_lib_out.parent
    else:
        if not args.out:
            raise SystemExit("要么给 --out <目录>，要么给 --lib-out <库文件路径>")
        out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    opts = _resolve_options(args)

    # ---- 1. CubeMX 工程 ----
    ioc = IocProject.load(ioc_path)
    if not ioc.mcu_name:
        raise SystemExit(".ioc 里没有 Mcu.Name，无法确定器件")
    if not ioc.family:
        raise SystemExit(
            ".ioc 里没有 Mcu.Family（或第一行被 UTF-8 BOM 污染）。\n"
            "无法据此定位 KiCad 的 MCU_ST_<家族>.kicad_sym。\n"
            "请确认这是 CubeMX 正常生成的 .ioc，或用 --lib 直接指定符号库。")
    print("[1/6] CubeMX 工程 : %s" % ioc_path.name)
    print("      器件        : %s  (UserName=%s)" % (ioc.mcu_name, ioc.user_name))
    print("      封装/家族   : %s / %s" % (ioc.package, ioc.family))
    print("      CubeMX      : %s  (DB %s)" % (ioc.cubemx_version, ioc.mxdb_version))

    # ---- 2. CubeMX 器件库 ----
    db_dir = Path(args.cubemx_db) if args.cubemx_db else Path(
        r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeMX\db\mcu")
    xml_path = db_dir / ("%s.xml" % ioc.mcu_name)
    if not xml_path.is_file():
        raise SystemExit("找不到器件库文件: %s" % xml_path)
    db = McuDb.load(xml_path)
    print("[2/6] 器件库      : %s  (%d 个封装引脚)" % (xml_path.name, len(db.by_position)))

    # ---- 3. 符号来源 ----
    # 工程名可能带中文 / 被 CubeMX 转义，符号名和文件名都要安全化
    proj = safe_name(ioc.project_name or ioc_path.stem, "CubeMX")
    new_symbol_name = (safe_name(args.symbol_name) if args.symbol_name
                       else "%s_%s" % (safe_name(ioc.user_name), proj))
    if args.from_scratch:
        lib_path = Path("(不依赖官方库)")
        sym = build_symbol_from_scratch(db, ioc, _resolve_options(args), new_symbol_name)
        print("[3/6] 符号来源      : from-scratch（从 CubeMX 数据合成，不用官方符号）")
        print("      生成符号    : %s" % sym.name)
        print("      引脚数      : %d" % len(sym.pins))
    else:
        lib_path = locate_kicad_lib(ioc.family, args.lib)
        sym = load_kicad_symbol(lib_path, ioc.user_name, new_symbol_name)
        print("[3/6] KiCad 符号库: %s" % lib_path.name)
        print("      基线符号    : %s  → 生成 %s" % (sym.source_name, sym.name))
        print("      引脚数      : %d" % len(sym.pins))

    # ---- 4. 三方合并 ----
    assignments = ioc.pin_assignments()
    extra_rules = []
    if args.rules and Path(args.rules).is_file():
        raw = json.loads(Path(args.rules).read_text(encoding="utf-8-sig"))
        extra_rules = [(r["pattern"], r["type"]) for r in raw.get("rules", [])]
        print("      附加规则    : %s" % args.rules)

    # 按引脚号索引 KiCad 引脚
    pin_by_number: dict[str, KicadPin] = {}
    for p in sym.pins:
        pin_by_number.setdefault(p.number, p)

    matched_pins: set[str] = set()
    rows: list[PinRow] = []
    warnings: list[str] = []

    mode_hint = ioc.peripheral_modes()

    for number in sorted(pin_by_number, key=lambda s: (len(s), s)):
        kp = pin_by_number[number]
        dbpin = db.by_position.get(int(number))
        if dbpin is None:
            warnings.append("引脚 %s 在 CubeMX 器件库里没有对应 Position" % number)
            continue

        assign = lookup_assignment(assignments, dbpin.name)
        if not assign:
            continue

        matched_pins.add(dbpin.name)
        signal = assign.get("signal", "")
        label = assign.get("label", "")

        # ---- 引脚名 ----
        pin_label = dbpin.display_name or dbpin.name
        if opts["strip_pin_suffix"] and "-" in pin_label:
            # PA0-WKUP → PA0，PD0-OSC_IN → PD0（CubeMX 把复用功能写进了引脚名）
            pin_label = pin_label.split("-")[0]
        parts = [pin_label]
        if signal:
            parts.append(signal)
        if label and not opts["no_label"]:
            parts.append(label)
        new_name = opts["name_sep"].join(parts)

        # ---- 电气类型 ----
        new_etype, reason = resolve_electrical_type(dbpin.cube_type, signal, extra_rules)

        rows.append(PinRow(
            position=int(number),
            db_name=dbpin.name,
            cube_type=dbpin.cube_type,
            kicad_name=kp.name,
            new_name=new_name,
            kicad_etype=kp.etype,
            new_etype=new_etype,
            new_style=kp.style,
            signal=signal,
            label=label,
            alt_count=len(kp.alternates),
            type_reason=reason,
            changed_name=(new_name != kp.name),
            changed_type=(new_etype != kp.etype),
        ))

    # .ioc 里有、但 KiCad 符号里没配到引脚号的
    missing = sorted(set(assignments) - matched_pins)
    for name in missing:
        warnings.append(".ioc 里分配的引脚 '%s' 未能在 KiCad 符号中找到（未写入符号）" % name)

    # ---- 5. 改写符号 ----
    by_number = {r.position: r for r in rows}
    power_fixed: list[str] = []
    for p in sym.pins:
        if not p.number.isdigit():
            continue
        num = int(p.number)
        r = by_number.get(num)
        if r is not None:
            name_node = child(p.node, "name")
            if name_node is not None:
                name_node[1] = QStr(r.new_name)
            p.node[1] = Sym(r.new_etype)
            p.name = r.new_name
            p.etype = r.new_etype
            continue

        # 未分配的引脚：可选地把 CubeMX 判定的电源脚统一成 power_in。
        # 官方 ST 符号里 VDD/VDDA 是 power_in，但 VSS 却是 passive，前后不一致，
        # 会让 ERC 漏掉接地缺失；--power-as-power-in 用来抹平这个差异。
        if opts["power_as_power_in"]:
            dbpin = db.by_position.get(num)
            if (dbpin is not None and dbpin.cube_type == "Power"
                    and p.etype != "power_in"
                    and not re.match(r"^VCAP", p.name)):
                # 注意：VCAP* 是芯片内部稳压器的**输出**电容脚，官方写成 power_out 是对的，
                # 不能一起改成 power_in，否则 ERC 会误报。
                power_fixed.append("%s(%s: %s→power_in)" % (p.number, p.name, p.etype))
                p.node[1] = Sym("power_in")
                p.etype = "power_in"

    # ---- 6. 加宽 + 溯源属性 ----
    widen_info = {"widened": False, "reason": "--no-widen"}
    if not opts["no_widen"]:
        widen_info = widen_body(sym, opts["width_scale"])
    print("[4/6] 几何调整    : %s" % (json.dumps(widen_info, ensure_ascii=False)))

    set_property(sym.tree, "CubeMX_Project", "%s.ioc" % proj)
    set_property(sym.tree, "CubeMX_Version", ioc.cubemx_version or "?")
    set_property(sym.tree, "CubeMX_Source", str(ioc_path))
    # CubeMX_Project 是 .ioc 内部记录的工程名（文件名改过时它不会变），
    # CubeMX_File 才是磁盘上的真实文件名，排查时看这个。
    set_property(sym.tree, "CubeMX_File", ioc_path.name)
    set_property(sym.tree, "CubeMX_Device", "%s / %s" % (ioc.user_name, ioc.package))
    set_property(sym.tree, "CubeMX_Config",
                 "pins=%d assigned, ioc=%s, mxdb=%s"
                 % (len(db.by_position), ioc_path.name, ioc.mxdb_version))
    # 把影响产出的选项固化下来，更新模式下次自动沿用
    set_property(sym.tree, "CubeMX_Options", json.dumps(opts, sort_keys=True))

    # ---- 输出库文件 ----
    lib_out = forced_lib_out if forced_lib_out is not None else out_dir / ("%s.kicad_sym" % proj)
    header = (
        "(kicad_symbol_lib\n"
        "\t(version %s)\n"
        '\t(generator "%s")\n'
        '%s'
    ) % (sym.lib_version, sym.lib_generator,
         ('\t(generator_version "%s")\n' % sym.lib_generator_version)
         if sym.lib_generator_version else "")
    existing = None
    if lib_out.is_file():
        existing = lib_out.read_text(encoding="utf-8-sig", errors="replace")

    # 封装：命令行显式给了就用它；否则沿用库里已有的。
    # 合成符号的 Footprint 是空字符串，如果不沿用，每次更新都会把用户设好的封装清掉。
    if getattr(args, "footprint", None):
        set_property(sym.tree, "Footprint", args.footprint)
    elif existing is not None:
        prev = symbol_fingerprint(existing, sym.name)
        prev_fp = (prev or {}).get("props", {}).get("Footprint", "")
        if prev_fp:
            set_property(sym.tree, "Footprint", prev_fp)

    body = render_sexpr(sym.tree, indent=1)
    text = _compose_library(existing, sym.name, body, header)

    # ---- 与已有库比对：变更摘要 + 幂等（只比我们那个符号）----
    old_fp = getattr(args, "diff_only_old", None)
    if old_fp is None and existing is not None:
        old_fp = symbol_fingerprint(existing, sym.name)
    new_fp = symbol_fingerprint(text, sym.name)
    if old_fp is not None and new_fp is not None:
        d = diff_fingerprints(old_fp, new_fp)
        if d["changed"]:
            print("      ── 相对现有库的变更 ──")
            print_diff(d)
        else:
            print("      与现有符号完全一致（引脚名/类型/复用功能/尺寸均无变化）")
            print("[5/6] 跳过写入    : %s" % lib_out)
            print()
            print("结论: 符号库已是最新，无需更新。")
            return 0

    if args.dry_run:
        print("[5/6] --dry-run：不写文件，仅预览变更")
        return 0

    if getattr(args, "backup", False) and lib_out.is_file():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        bak = lib_out.parent / ("%s.bak-%s" % (lib_out.name, stamp))
        shutil.copy2(lib_out, bak)
        print("      已备份旧库  : %s" % bak.name)

    lib_out.write_text(text, encoding="utf-8")
    print("[5/6] 生成符号库  : %s" % lib_out)

    is_update = bool(getattr(args, "update_project", None))
    if is_update:
        name = getattr(args, "resolved_lib_name", lib_out.stem)
        print()
        print("下一步: 在 KiCad 原理图编辑器里点 [工具] → [从库更新符号]，")
        print("        勾选 %s 库的符号 → 更新。位置/连线/网络标签都会保留。" % name)
        return 0

    # ---- 渲染预览（同时也是符号结构是否合法的硬验证） ----
    preview_info = None
    if args.preview:
        preview_info = render_preview(lib_out, sym.name, out_dir, args.preview_width)
        if preview_info.get("ok"):
            print("      预览        : %s" % (preview_info.get("png") or preview_info.get("svg")))
            if preview_info.get("note"):
                print("      （%s）" % preview_info["note"])
        else:
            print("      预览失败    : %s" % preview_info.get("error"))
            print("      ⚠ kicad-cli 打不开这个符号文件，通常意味着生成的 .kicad_sym 有结构问题")

    # ---- 引脚表 CSV（供 KiCad 符号编辑器粘贴） ----
    csv_out = out_dir / ("%s_pintable.csv" % proj)
    with csv_out.open("w", encoding="utf-8-sig", newline="") as f:
        f.write("number,name,electrical_type\n")
        for p in sym.pins:
            f.write('%s,"%s",%s\n' % (p.number, p.name, p.etype))

    # ---- 报告 ----
    report_out = out_dir / ("%s_report.md" % proj)
    checks = _self_check(sym, db, assignments, rows, warnings, power_fixed)
    report_out.write_text(
        _render_report(ioc, ioc_path, db, xml_path, lib_path, sym,
                       rows, warnings, checks, widen_info, mode_hint,
                       lib_out, csv_out, preview_info, power_fixed),
        encoding="utf-8")

    print("[6/6] 报告        : %s" % report_out.name)
    print()
    print("自检: %d 项通过, %d 项警告, %d 项失败"
          % (checks["pass"], len(checks["warn"]), len(checks["fail"])))
    for w in checks["warn"]:
        print("  [警告] %s" % w)
    for f_ in checks["fail"]:
        print("  [失败] %s" % f_)
    return 0 if not checks["fail"] else 2


# --------------------------------------------------------------------------- #
#  自检 + 报告
# --------------------------------------------------------------------------- #

def _self_check(sym: KicadSymbol, db: McuDb, assignments: dict,
                rows: list[PinRow], warnings: list[str],
                power_fixed: list[str] | None = None) -> dict:
    ok, warn, fail = 0, [], []

    # 1) 引脚总数与器件库一致
    if len(sym.pins) == len(db.by_position):
        ok += 1
    else:
        fail.append("符号引脚数 %d ≠ 器件库引脚数 %d" % (len(sym.pins), len(db.by_position)))

    # 2) 引脚号唯一
    nums = [p.number for p in sym.pins]
    dup = {n for n in nums if nums.count(n) > 1}
    if dup:
        fail.append("引脚号重复: %s" % ", ".join(sorted(dup)))
    else:
        ok += 1

    # 3) 引脚名非空
    empties = [p.number for p in sym.pins if not p.name.strip()]
    if empties:
        fail.append("引脚名为空: %s" % ", ".join(empties))
    else:
        ok += 1

    # 4) 所有 .ioc 已分配引脚都写进了符号
    written = {r.db_name for r in rows}
    missed = sorted(set(assignments) - written)
    if missed:
        fail.append("以下 .ioc 分配未写入符号: %s" % ", ".join(missed))
    else:
        ok += 1

    # 5) 引脚号与 CubeMX 器件库一一对应
    mismatch = []
    for p in sym.pins:
        if not p.number.isdigit():
            continue
        if int(p.number) not in db.by_position:
            mismatch.append(p.number)
    if mismatch:
        fail.append("以下符号引脚号在器件库中不存在: %s" % ", ".join(mismatch))
    else:
        ok += 1

    # 6) 已分配引脚的类型不再是清一色 bidirectional
    assigned_types = {r.new_etype for r in rows}
    if len(assigned_types) >= 1 and all(t == "bidirectional" for t in assigned_types) and rows:
        warn.append("所有已分配引脚的电气类型仍是 bidirectional，请检查规则")
    else:
        ok += 1

    # 7) 上下排引脚名过长（名字竖向书写，太长会压到符号体中部）
    body_h = 0.0
    for unit in sym.units:
        rect = child(unit, "rectangle")
        if rect is not None:
            body_h = abs(float(child(rect, "end")[2]) - float(child(rect, "start")[2]))
            break
    long_vertical = []
    if body_h > 0:
        limit = body_h / 2 - 2.54
        for p in sym.pins:
            if p.angle in (90.0, 270.0) and len(p.name) * 1.27 * 1.10 > limit:
                long_vertical.append("%s(%s)" % (p.number, p.name))
    if long_vertical:
        warn.append("上下排引脚名较长、可能竖向挤压: %s" % ", ".join(long_vertical))

    # 8) 电源引脚的电气类型是否统一（官方库里 VSS 常被写成 passive）
    num_to_pin = {p.number: p for p in sym.pins}
    power_types: dict[str, list[str]] = {}
    for num, dbpin in db.by_position.items():
        if dbpin.cube_type != "Power":
            continue
        kp = num_to_pin.get(str(num))
        if kp is None:
            continue
        if re.match(r"^VCAP", kp.name):
            continue      # 内部稳压器输出脚，power_out 本身就是正确的
        power_types.setdefault(kp.etype, []).append("%s(%s)" % (kp.number, kp.name))
    if len(power_types) > 1:
        detail = "；".join("%s × %d（%s）" % (t, len(v), ", ".join(v))
                          for t, v in sorted(power_types.items()))
        hint = "" if power_fixed else "，可用 --power-as-power-in 统一"
        warn.append("电源引脚电气类型不统一：%s —— ERC 抓不到缺失的电源连线%s"
                    % (detail, hint))
    else:
        ok += 1

    if power_fixed:
        warn.append("已按 --power-as-power-in 统一为 power_in: %s" % ", ".join(power_fixed))

    warn.extend(warnings)
    return {"pass": ok, "warn": warn, "fail": fail}


def find_kicad_cli() -> str | None:
    cands = [
        os.environ.get("KICAD_CLI"),
        r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
        "/usr/bin/kicad-cli",
        "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return c
    from shutil import which
    return which("kicad-cli")


def find_browser() -> str | None:
    cands = [
        os.environ.get("KICAD_PREVIEW_BROWSER"),
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return c
    return None


def render_preview(lib_file: Path, symbol_name: str, out_dir: Path,
                   px_width: int = 1240) -> dict:
    """用 kicad-cli 把符号导出成 SVG，再用无头浏览器截一张 PNG 便于目视校验。

    kicad-cli 能成功导出，本身就说明符号文件结构合法、KiCad 能正常加载。
    """
    import subprocess
    import tempfile

    kicad_cli = find_kicad_cli()
    if not kicad_cli:
        return {"ok": False, "error": "找不到 kicad-cli"}

    r = subprocess.run([kicad_cli, "sym", "export", "svg",
                        "--symbol", symbol_name, "--black-and-white",
                        "-o", str(out_dir), str(lib_file)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        return {"ok": False, "error": "kicad-cli 导出失败（exit %d）: %s"
                % (r.returncode, (r.stderr or r.stdout).strip()[:400])}

    svg = out_dir / ("%s_unit1.svg" % symbol_name)
    if not svg.is_file():
        return {"ok": False, "error": "没有生成 SVG: %s" % svg}

    txt = svg.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', txt) or \
        re.search(r'width="([\d.]+)mm"[^>]*?height="([\d.]+)mm"', txt)
    if not m:
        return {"ok": True, "svg": str(svg), "png": None, "note": "读不出 SVG 尺寸"}
    w_mm, h_mm = float(m.group(1)), float(m.group(2))

    browser = find_browser()
    if not browser:
        return {"ok": True, "svg": str(svg), "png": None,
                "width_mm": w_mm, "height_mm": h_mm, "note": "没找到 Edge/Chrome，只出了 SVG"}

    px_h = int(math.ceil(px_width * h_mm / w_mm)) + 40
    html = Path(tempfile.gettempdir()) / "kicad_symbol_preview.html"
    html.write_text(
        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
        'html,body{margin:0;padding:0;background:#fff}'
        'img{display:block;width:%dpx}</style></head><body>'
        '<img src="%s"></body></html>' % (px_width, svg.resolve().as_uri()),
        encoding="utf-8")

    png = out_dir / ("%s_preview.png" % symbol_name)
    if png.exists():
        png.unlink()
    subprocess.run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    "--force-device-scale-factor=1", "--virtual-time-budget=4000",
                    "--window-size=%d,%d" % (px_width, px_h),
                    "--screenshot=%s" % png, html.resolve().as_uri()],
                   capture_output=True, text=True, encoding="utf-8", errors="replace")
    return {"ok": True, "svg": str(svg),
            "png": str(png) if png.is_file() else None,
            "width_mm": w_mm, "height_mm": h_mm,
            "px": "%d x %d" % (px_width, px_h)}


def _describe_geometry(info: dict) -> str:
    if not info.get("widened"):
        return "无需调整（%s）" % info.get("reason", "引脚名放得下")
    bits = []
    if info.get("extra_left") or info.get("extra_right"):
        bits.append("左右加宽 %s / %s mm（X: %s → %s）"
                    % (info.get("extra_left", 0), info.get("extra_right", 0),
                       info.get("old_body_x"), info.get("new_body_x")))
    if info.get("extra_top") or info.get("extra_bottom"):
        bits.append("上下拉高 %s / %s mm（Y: %s → %s）"
                    % (info.get("extra_top", 0), info.get("extra_bottom", 0),
                       info.get("old_body_y"), info.get("new_body_y")))
    return "；".join(bits) if bits else "无需调整"


def _render_report(ioc: IocProject, ioc_path: Path, db: McuDb, xml_path: Path,
                   lib_path: Path, sym: KicadSymbol, rows: list[PinRow],
                   warnings: list[str], checks: dict, widen_info: dict,
                   mode_hint: dict, lib_out: Path, csv_out: Path,
                   preview_info: dict | None = None,
                   power_fixed: list[str] | None = None) -> str:
    L: list[str] = []
    ap = L.append
    ap("# %s —— CubeMX → KiCad 符号生成报告\n" % (ioc.project_name or ioc_path.stem))
    ap("由 `ioc2kicad.py` 自动生成。\n")

    ap("## 1. 数据来源\n")
    ap("| 项 | 值 |")
    ap("|---|---|")
    ap("| 工程文件 | `%s` |" % ioc_path)
    ap("| 器件 | **%s**（`%s`） |" % (ioc.user_name, ioc.mcu_name))
    ap("| 封装 / 家族 | %s / %s |" % (ioc.package, ioc.family))
    if ioc.cpn:
        ap("| 订货型号 | %s |" % ioc.cpn)
    ap("| CubeMX 版本 | %s（器件库 %s） |" % (ioc.cubemx_version, ioc.mxdb_version))
    ap("| 器件库 XML | `%s` |" % xml_path)
    ap("| KiCad 符号库 | `%s` |" % lib_path)
    ap("| 基线符号 | `%s` |" % sym.source_name)
    ap("| **生成的符号** | **`%s`** |" % sym.name)
    ap("")

    ap("## 2. 生成结果\n")
    ap("| 项 | 值 |")
    ap("|---|---|")
    ap("| 符号库文件 | `%s` |" % lib_out)
    ap("| 引脚表 CSV | `%s` |" % csv_out)
    ap("| 符号引脚总数 | %d（与器件库一致） |" % len(sym.pins))
    ap("| .ioc 中已分配引脚 | %d |" % len(rows))
    ap("| 保留的 alternate functions | %d 条 |"
       % sum(len(p.alternates) for p in sym.pins))
    ap("| 符号体尺寸调整 | %s |" % _describe_geometry(widen_info))
    if preview_info and preview_info.get("ok"):
        ap("| 预览图 | `%s` |" % (preview_info.get("png") or preview_info.get("svg")))
    ap("")

    ap("## 3. 引脚对照表（已分配）\n")
    ap("| 脚号 | CubeMX 引脚 | CubeMX 类型 | 分配功能 | 用户标签 | 生成引脚名 | 电气类型 | 依据 | 复用功能数 |")
    ap("|---:|---|---|---|---|---|---|---|---:|")
    for r in sorted(rows, key=lambda x: x.position):
        ap("| %d | %s | %s | %s | %s | `%s` | **%s** | %s | %d |"
           % (r.position, r.db_name, r.cube_type, r.signal or "—", r.label or "—",
              r.new_name, r.new_etype, r.type_reason, r.alt_count))
    ap("")

    changed_names = [r for r in rows if r.changed_name]
    changed_types = [r for r in rows if r.changed_type]
    ap("## 4. 改动摘要\n")
    ap("- 引脚名被改写：**%d** 根（其余引脚保持官方原名）" % len(changed_names))
    ap("- 电气类型被改写：**%d** 根" % len(changed_types))
    if power_fixed:
        ap("- 电源引脚统一为 `power_in`：**%d** 根（%s）"
           % (len(power_fixed), ", ".join(power_fixed)))
    if changed_types:
        ap("")
        ap("| 脚号 | 原类型 | 新类型 |")
        ap("|---:|---|---|")
        for r in sorted(changed_types, key=lambda x: x.position):
            ap("| %d | %s | %s |" % (r.position, r.kicad_etype, r.new_etype))
    ap("")

    pin_modes = ioc.pin_modes()
    periph_modes = ioc.peripheral_modes()
    if periph_modes or pin_modes:
        ap("## 5. 工作模式\n")
        if periph_modes:
            ap("**外设实例**（判断信号方向的依据）\n")
            for k in sorted(periph_modes):
                ap("- `%s` → `%s`" % (k, periph_modes[k]))
            ap("")
        if pin_modes:
            ap("**引脚工作模式**（差分对信息在这里）\n")
            ap("| 引脚 | 模式 |")
            ap("|---|---|")
            for k in sorted(pin_modes):
                ap("| %s | %s |" % (k, pin_modes[k]))
            ap("")

    ap("## 6. 自检\n")
    ap("通过 **%d** 项，警告 %d 项，失败 %d 项。\n"
       % (checks["pass"], len(checks["warn"]), len(checks["fail"])))
    if checks["fail"]:
        ap("### 失败\n")
        for f_ in checks["fail"]:
            ap("- ❌ %s" % f_)
        ap("")
    if checks["warn"]:
        ap("### 警告\n")
        for w in checks["warn"]:
            ap("- ⚠️ %s" % w)
        ap("")
    if not checks["fail"] and not checks["warn"]:
        ap("全部通过。\n")

    ap("## 7. 复现命令\n")
    ap("```powershell")
    ap('python ioc2kicad.py --ioc "%s" --out "%s" --preview%s'
       % (ioc_path, lib_out.parent, " --power-as-power-in" if power_fixed else ""))
    ap("```\n")
    ap("> `.ioc` 改动后重跑一次即可让符号与 CubeMX 保持同步；")
    ap("> 生成的符号是独立的（不 `extends` 官方库），KiCad 升级不会影响它。")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- #
#  更新已有工程里的符号库（B 路线：只更新库，原理图交给 KiCad 自己刷新）
# --------------------------------------------------------------------------- #

def resolve_kicad_uri(uri: str, project_dir: Path) -> Path | None:
    """把 sym-lib-table 里的 uri 解析成实际路径（只处理 ${KIPRJMOD} 和绝对路径）。"""
    u = uri.strip()
    if "${KIPRJMOD}" in u:
        return Path(u.replace("${KIPRJMOD}", str(project_dir)))
    if re.match(r"^[A-Za-z]:[\\/]", u) or u.startswith("/"):
        return Path(u)
    return None


def read_lib_table(table_path: Path, project_dir: Path) -> list[tuple[str, Path]]:
    """解析 sym-lib-table → [(库名, 库文件路径)]"""
    if not table_path.is_file():
        return []
    tree = parse_sexpr(table_path.read_text(encoding="utf-8-sig"))
    out: list[tuple[str, Path]] = []
    for lib in children(tree, "lib"):
        name_node = child(lib, "name")
        uri_node = child(lib, "uri")
        if name_node is None or uri_node is None:
            continue
        p = resolve_kicad_uri(str(uri_node[1]), project_dir)
        if p is not None:
            out.append((str(name_node[1]), p))
    return out


def symbol_fingerprint(lib_text: str, symbol_name: str | None = None) -> dict | None:
    """把一个符号库文件里的**某一个**符号压成可比对的指纹。

    一个库里可以有多个符号（用户会在同一个库里加自己的器件），所以不能假定
    只有第一个。指定 symbol_name 时按名取；不指定时优先挑带 CubeMX_ 属性的
    那个（也就是本工具生成的），都没有才退回第一个。
    """
    try:
        tree = parse_sexpr(lib_text)
    except Exception:
        return None
    syms = children(tree, "symbol")
    if not syms:
        return None

    s = None
    if symbol_name is not None:
        for c in syms:
            if str(c[1]) == symbol_name:
                s = c
                break
        if s is None:
            return None
    else:
        for c in syms:
            for pr in children(c, "property"):
                if len(pr) > 2 and str(pr[1]).startswith("CubeMX_"):
                    s = c
                    break
            if s is not None:
                break
        if s is None:
            s = syms[0]
    props = {}
    for p in children(s, "property"):
        if len(p) > 2:
            props[str(p[1])] = str(p[2])
    pins: dict[str, dict] = {}
    rect = None
    for unit in children(s, "symbol"):
        if rect is None:
            rect = child(unit, "rectangle")
        for pin in children(unit, "pin"):
            num, nm = child(pin, "number"), child(pin, "name")
            if num is None or nm is None or len(num) < 2 or len(nm) < 2:
                continue
            pins[str(num[1])] = {
                "name": str(nm[1]),
                "type": str(pin[1]) if len(pin) > 1 else "",
                "alts": tuple(sorted(str(a[1]) for a in children(pin, "alternate"))),
            }
    geom = None
    if rect is not None:
        st, en = child(rect, "start"), child(rect, "end")
        if st is not None and en is not None:
            geom = (tuple(str(x) for x in st[1:]), tuple(str(x) for x in en[1:]))
    return {"name": str(s[1]), "props": props, "pins": pins, "geom": geom}


def _compose_library(existing: str | None, symbol_name: str,
                     new_block: str, header: str) -> str:
    """把新符号并进已有库文件：同名符号**原地替换**，其余符号与排版原样保留。

    早期版本直接整文件覆盖，会把用户在同一个库里手工加的器件一起抹掉。
    """
    if not existing:
        return header + new_block + "\n)\n"

    blk = find_symbol_block(existing, symbol_name)
    if blk is not None:
        i = existing.index(blk)
        # 连同这一行原有的缩进一起替换掉：new_block 自带一层 tab 缩进，
        # 若不把前面的空白吃掉，结果会多出一个 tab（排版错乱）。
        j = i
        while j > 0 and existing[j - 1] in " \t":
            j -= 1
        return existing[:j] + new_block + existing[i + len(blk):]

    # 库里没有同名符号：追加到最外层右括号之前
    idx = existing.rstrip().rfind(")")
    if idx < 0:
        return header + new_block + "\n)\n"
    head = existing[:idx]
    if not head.endswith("\n"):
        head += "\n"
    return head + new_block + "\n" + existing[idx:]


def diff_fingerprints(old: dict, new: dict) -> dict:
    def sort_key(n: str):
        return (len(n), n)

    d = {"renamed": [], "retyped": [], "alts": [], "added": [], "removed": [],
         "geometry": None, "symbol_name": None}
    for n in sorted(set(old["pins"]) | set(new["pins"]), key=sort_key):
        o, w = old["pins"].get(n), new["pins"].get(n)
        if o is None:
            d["added"].append(n)
            continue
        if w is None:
            d["removed"].append(n)
            continue
        if o["name"] != w["name"]:
            d["renamed"].append((n, o["name"], w["name"]))
        if o["type"] != w["type"]:
            d["retyped"].append((n, o["type"], w["type"]))
        if o["alts"] != w["alts"]:
            d["alts"].append((n, len(o["alts"]), len(w["alts"])))
    if old["geom"] != new["geom"]:
        d["geometry"] = (old["geom"], new["geom"])
    if old["name"] != new["name"]:
        d["symbol_name"] = (old["name"], new["name"])
    # 溯源属性变化（CubeMX_Source / CubeMX_Options 等）也要算作变更，
    # 否则新属性永远写不进已有库。
    prop_changes = []
    _TRACKED = ("Footprint", "Datasheet", "Description")
    for k in sorted(set(old["props"]) | set(new["props"])):
        if not (k.startswith("CubeMX_") or k in _TRACKED):
            continue
        if old["props"].get(k) != new["props"].get(k):
            prop_changes.append((k, old["props"].get(k), new["props"].get(k)))
    d["props"] = prop_changes
    d["changed"] = any(d[k] for k in ("renamed", "retyped", "alts", "added", "removed")) \
        or d["geometry"] is not None or d["symbol_name"] is not None \
        or bool(prop_changes)
    return d


def print_diff(d: dict, limit: int = 15) -> None:
    def show(title, rows, fmt, count=None):
        n = count if count is not None else len(rows)
        print("      %-14s %d" % (title, n))
        if not rows:
            return
        for r in rows[:limit]:
            print("         - " + fmt(r))
        if len(rows) > limit:
            print("         … 还有 %d 项" % (len(rows) - limit))

    if d["symbol_name"]:
        print("      符号名变更    : %s → %s" % d["symbol_name"])
    if d["geometry"]:
        print("      符号体尺寸    : %s → %s" % (d["geometry"][0], d["geometry"][1]))
    show("引脚名变更", d["renamed"], lambda r: "脚%-4s %s → %s" % r)
    show("电气类型变更", d["retyped"], lambda r: "脚%-4s %s → %s" % r)
    show("复用功能变化", d["alts"], lambda r: "脚%-4s %d 项 → %d 项" % r)
    show("引脚新增", d["added"], lambda r: "脚%s" % r)
    show("引脚删除", d["removed"], lambda r: "脚%s" % r)
    show("溯源属性变更", d.get("props", []),
         lambda r: "%s: %s → %s" % (r[0], r[1], r[2]))


def _find_nearby_iocs(proj: Path, hint: str = "", limit: int = 20) -> list[Path]:
    """在工程附近有限层数内列出候选 .ioc。

    只用于"列给人挑"，绝不自动采用 —— 猜错来源会静默用另一个 CubeMX 工程
    重写符号，比直接报错危险得多。
    """
    seen: list[Path] = []
    bases = [proj, proj.parent, proj.parent.parent]
    if hint:
        try:
            h = Path(hint)
            bases += [h.parent, h.parent.parent]
        except (OSError, ValueError):
            pass
    for base in bases:
        for pat in ("*.ioc", "*/*.ioc", "*/*/*.ioc"):
            try:
                found = sorted(base.glob(pat))
            except (OSError, ValueError):
                continue
            for cand in found:
                try:
                    rp = cand.resolve()
                except OSError:
                    continue
                if rp not in seen:
                    seen.append(rp)
            if len(seen) >= limit:
                return seen[:limit]
    return seen[:limit]


def expand_library_entries(entries):
    """库表条目指向目录时（常见误配）展开成目录里的 .kicad_sym。

    KiCad 的符号库条目必须指向文件；写成目录的话 KiCad 自己也加载不了，
    这里顺带给出明确提示，而不是只报"找不到符号库"。
    返回 [(库名, 路径, 提示或空串), ...]
    """
    out = []
    for name, path in entries:
        if path.is_file():
            out.append((name, path, ""))
        elif path.is_dir():
            found = sorted(q for q in path.glob("*.kicad_sym") if q.is_file())
            if found:
                for q in found:
                    out.append((name, q, "库表条目指向目录，已解析为 %s" % q.name))
            else:
                out.append((name, path, "库表条目指向目录，且目录里没有 .kicad_sym"))
        else:
            out.append((name, path, "库表条目指向的路径不存在"))
    return out


def update_project(args) -> int:
    """在已存在的 KiCad 工程里就地更新符号库（文件名/库名/符号名保持不变）。"""
    proj = Path(args.update_project).resolve()
    if not proj.is_dir():
        raise SystemExit("工程目录不存在: %s" % proj)
    print("== 更新模式 ==")
    print("工程目录: %s" % proj)

    entries = read_lib_table(proj / "sym-lib-table", proj)
    if not entries:
        raise SystemExit("这个工程里没有可用的 sym-lib-table 条目")

    candidates = []
    for name, libfile, note in expand_library_entries(entries):
        if note:
            print("      注意: %s -> %s" % (name, note))
        if not libfile.is_file():
            continue
        fp = symbol_fingerprint(libfile.read_text(encoding="utf-8-sig", errors="replace"))
        if fp is None:
            continue
        is_ours = "CubeMX_Project" in fp["props"]
        candidates.append((name, libfile, fp, is_ours))

    if args.lib_name:
        candidates = [c for c in candidates if c[0] == args.lib_name]
    ours = [c for c in candidates if c[3]]
    if not ours:
        listing = "\n".join(
            "  %-22s %s%s" % (n, f, ("   [%s]" % note) if note else "")
            for n, f, note in expand_library_entries(entries)
        ) or "  （sym-lib-table 为空）"
        if args.lib_name:
            raise SystemExit(
                "库 '%s' 里没有由本工具生成的符号（没有任何 CubeMX_ 属性）。\n"
                "工程现有库:\n%s" % (args.lib_name, listing))
        raise SystemExit(
            "这个工程里没有由本工具生成的符号库：sym-lib-table 里没有任何带 CubeMX_ 属性的符号。\n"
            "现有库:\n%s\n\n"
            "先用命令行生成一次，之后插件就能持续更新它：\n"
            '  python ioc2kicad.py --ioc "<你的 .ioc>" --out "<工程>\\libs\\project" --preview\n'
            "生成后把该库登记到工程的 sym-lib-table（KiCad 符号编辑器里“添加库”即可）。"
            % listing)
    candidates = ours
    if len(candidates) > 1:
        listing = "\n".join("  %s -> %s" % (c[0], c[1]) for c in candidates)
        raise SystemExit("有多个候选库，请用 --lib-name 指定其中一个:\n%s" % listing)

    lib_name, lib_file, old_fp, _ = candidates[0]
    print("目标符号库: %s  (库名 %s)" % (lib_file, lib_name))
    print("现有符号  : %s  (%d 个引脚)" % (old_fp["name"], len(old_fp["pins"])))

    # 合成出来的符号没有官方基线，更新时必须继续用 --from-scratch，
    # 否则会回头去找官方符号而报"符号库里找不到符号"。
    base_marker = old_fp["props"].get("CubeMX_Base", "")
    if base_marker.startswith("(synthesised"):
        if not getattr(args, "from_scratch", False):
            print("      这个符号是从 CubeMX 合成的（无官方基线）→ 本次继续用 --from-scratch")
        args.from_scratch = True

    # 老版本生成的库里没有 CubeMX_Options，无法还原当时的开关 → 明确提示，
    # 否则会像"VSS 的 power_in 被悄悄退回 passive"这种静默回退。
    if "CubeMX_Options" not in old_fp["props"]:
        print()
        print("      ⚠ 这个库是本工具早期版本生成的，没有记录当时的生成选项。")
        print("        本次会用命令行/默认值重算，可能出现选项回退（例如电源脚类型）。")
        print("        第一次更新建议把当初用的开关再显式带一遍，之后会自动记下来。")

    # 工程正在 KiCad 里打开时，库文件可以写，但 KiCad 可能用着旧的缓存
    locks = list(proj.glob("~*.lck"))
    if locks:
        print()
        print("      ⚠ 检测到 KiCad 工程锁文件（工程可能正开着）：")
        for lk in locks:
            print("         %s" % lk.name)
        print("        库文件仍会写入；但请在 KiCad 里【关闭符号编辑器中对本库的编辑】后，")
        print("        再执行 [工具] → [从库更新符号]，否则可能用到内存里的旧版本。")

    # ---- 找 .ioc ----
    # 严格模式：只认"用户显式指定"或"库里记录的绝对路径"，绝不按位置/名字去猜。
    # 猜出来的来源一旦是错的，会静默用另一个 CubeMX 工程重写符号，比直接报错危险得多。
    recorded_src = old_fp["props"].get("CubeMX_Source", "")
    recorded_name = (old_fp["props"].get("CubeMX_File")
                     or old_fp["props"].get("CubeMX_Project", ""))

    def _choose(candidates, why):
        """列出候选供人挑；带 --pick 时交互选择。绝不自动选。"""
        lines = [why, ""]
        for i, c in enumerate(candidates, 1):
            lines.append("  %2d) %s" % (i, c))
        lines.append("")
        lines.append("选定后用这条命令换绑（成功后新路径会写回符号属性，以后不用再指定）：")
        for c in candidates:
            lines.append('  python ioc2kicad.py --update-project "%s" --ioc "%s"' % (proj, c))
        text = "\n".join(lines)
        if not getattr(args, "pick", False):
            raise SystemExit(text)
        print(text)
        while True:
            try:
                raw = input("\n输入序号选择（直接回车取消）: ").strip()
            except EOFError:
                raise SystemExit("没有可交互的输入，已取消")
            if not raw:
                raise SystemExit("已取消")
            if raw.isdigit() and 1 <= int(raw) <= len(candidates):
                return candidates[int(raw) - 1]
            print("请输入 1 ~ %d 之间的序号" % len(candidates))

    if args.ioc:
        ioc_path = Path(args.ioc).resolve()
        if not ioc_path.is_file():
            near = _find_nearby_iocs(proj, args.ioc)
            if not near:
                raise SystemExit("--ioc 指定的文件不存在:\n    %s" % ioc_path)
            ioc_path = _choose(near, "--ioc 指定的文件不存在：\n    %s" % ioc_path)
    elif recorded_src and Path(recorded_src).is_file():
        ioc_path = Path(recorded_src).resolve()
    else:
        if recorded_src:
            why = ("符号库里记录的来源 .ioc 已经不在了:\n    %s\n"
                   "工程可能被改名或移动过。" % recorded_src)
        else:
            why = ("这个符号库没有记录来源 .ioc（本工具早期版本生成的），"
                   "无法判断该用哪个工程。")
            if recorded_name:
                why += "\n（库里记录的工程文件名是 %s，仅供参考）" % recorded_name
        near = _find_nearby_iocs(proj, recorded_src)
        if not near:
            raise SystemExit(
                why + "\n\n附近也没找到 .ioc，请明确指定：\n"
                '    python ioc2kicad.py --update-project "%s" --ioc "<新的 .ioc 路径>"'
                % proj)
        ioc_path = _choose(near, why + "\n\n附近找到这些 .ioc（不会自动选，请你指定）：")

    # 器件校验：防止拿另一个型号的 .ioc 把符号覆盖掉
    recorded_dev = old_fp["props"].get("CubeMX_Device", "")
    if recorded_dev and not getattr(args, "force", False):
        peek = IocProject.load(ioc_path)
        actual_dev = "%s / %s" % (peek.user_name, peek.package)
        if actual_dev != recorded_dev:
            raise SystemExit(
                "指定的 .ioc 与符号库不是同一个器件，已放弃更新:\n"
                "    符号库里是 : %s\n"
                "    这个 .ioc 是: %s\n"
                "如果确实要换器件，请用 --force 复盖此检查。"
                % (recorded_dev, actual_dev))

    print("来源 .ioc  : %s%s"
          % (ioc_path, "（由 --ioc 指定）" if args.ioc else "（库里记录，校验通过）"))

    # ---- 关键：沿用原有符号名，保证原理图里的 lib_id 不变 ----
    args.ioc = str(ioc_path)
    args.lib_out = str(lib_file)
    args.symbol_name = old_fp["name"]
    args.out = str(lib_file.parent)
    args.backup = not args.no_backup
    args.diff_only_old = old_fp          # 交给 convert 做 diff
    args.resolved_lib_name = lib_name
    return convert(args)


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #

def _ensure_utf8_stdio() -> None:
    """Windows 控制台默认 GBK，输出里的 → ⚠ ‾ 等字符会抛 UnicodeEncodeError。

    统一把 stdout/stderr 切到 UTF-8，并对无法编码的字符降级替换 ——
    否则一个装饰符号就能让整次更新半途失败。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv=None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(
        description="把 STM32CubeMX .ioc 工程转成项目专属的 KiCad 符号；"
                    "或就地更新已有工程里的符号库",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ioc", default=None, help="CubeMX 工程文件 (*.ioc)")
    ap.add_argument("--out", default=None, help="输出目录")
    ap.add_argument("--update-project", default=None, metavar="DIR",
                    help="就地更新该 KiCad 工程里已生成的符号库（自动定位 .ioc / 库文件）")
    ap.add_argument("--lib-name", default=None,
                    help="update 模式下指定 sym-lib-table 里的库名（有多个候选时）")
    ap.add_argument("--lib-out", default=None, metavar="FILE",
                    help="直接指定输出的符号库文件路径（覆盖 --out 的目录+文件名规则）")
    ap.add_argument("--no-backup", action="store_true",
                    help="update 模式下不生成旧库备份")
    ap.add_argument("--dry-run", action="store_true", help="只计算并显示变更，不写文件")
    ap.add_argument("--symbol-name", default=None, help="生成的符号名（默认 <UserName>_<工程名>）")
    ap.add_argument("--name-sep", default=None, help="引脚名各段分隔符（默认 -）")
    ap.add_argument("--no-label", action="store_true", default=None,
                    help="不把 GPIO_Label 拼进引脚名")
    ap.add_argument("--strip-pin-suffix", action="store_true", default=None,
                    help="剥掉引脚名里的复用功能后缀（PA0-WKUP → PA0）")
    ap.add_argument("--width-scale", type=float, default=None,
                    help="引脚名字宽系数（相对 1.27mm 字号，默认 1.10）")
    ap.add_argument("--no-widen", action="store_true", default=None,
                    help="不自动加宽符号体")
    ap.add_argument("--power-as-power-in", action="store_true", default=None,
                    help="把 CubeMX 判定为 Power 的引脚统一成 power_in（官方库里 VSS 常是 passive）")
    ap.add_argument("--reset-options", action="store_true",
                    help="忽略库里记录的 CubeMX_Options，全部改用命令行/默认值")
    ap.add_argument("--force", action="store_true",
                    help="update 模式下跳过器件一致性校验")
    ap.add_argument("--footprint", default=None,
                    help="写入符号的封装，如 lcsc_footprints:xxx；不给则沿用库里已有的")
    ap.add_argument("--from-scratch", action="store_true",
                    help="官方库里没有该型号时，直接从 CubeMX 数据合成符号（不用官方基线几何）")
    ap.add_argument("--pick", action="store_true",
                    help="来源 .ioc 路径失效时，列出附近候选并交互选择（不会自动选）")
    ap.add_argument("--preview", action="store_true",
                    help="生成后用 kicad-cli 导出 SVG 并截图 PNG，便于目视校验")
    ap.add_argument("--preview-width", type=int, default=1240, help="预览图宽度（像素）")
    ap.add_argument("--lib", default=None, help="KiCad 符号库文件（默认按家族自动查找）")
    ap.add_argument("--cubemx-db", default=None, help="CubeMX db/mcu 目录")
    ap.add_argument("--rules", default=None, help="附加的电气类型规则 JSON")
    args = ap.parse_args(argv)

    if args.update_project:
        return update_project(args)
    if not args.ioc:
        ap.error("需要 --ioc（或用 --update-project 进入更新模式）")
    return convert(args)


if __name__ == "__main__":
    sys.exit(main())
