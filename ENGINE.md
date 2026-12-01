# ioc2kicad —— STM32CubeMX 工程 → KiCad 符号

把 STM32CubeMX 的 `.ioc` 工程转换成**项目专属**的 KiCad 原理图符号：引脚名直接带上你在
CubeMX 里分配的功能和用户标签，电气类型按实际用法设好（ERC 才有意义），并且**完整保留**
KiCad 原有的 alternate functions。

灵感来自 KiCad 论坛
[Schematic symbol from STM32 configuration](https://forum.kicad.info/t/schematic-symbol-from-stm32-configuration/65234)，
但实现路径不同——原帖是"手工导出 CSV + 正则改官方库 + 删掉复用功能"，这里是"直接读 .ioc + 三方按引脚号合并 + 生成独立符号"。

## 快速开始

```powershell
python ioc2kicad.py --ioc "D:\3phase_inverter\Software\Software.ioc" `
                    --out "D:\3phase_inverter\Software\kicad" `
                    --preview --power-as-power-in
```

输出目录里会得到：

| 文件 | 说明 |
|---|---|
| `<工程名>.kicad_sym` | 生成的符号库（**独立符号**，不 `extends` 官方库） |
| `<工程名>_report.md` | 数据来源、引脚对照表、改动摘要、自检结果 |
| `<工程名>_pintable.csv` | 引脚表（可粘进 KiCad 符号编辑器的引脚表格） |
| `<符号名>_unit1.svg` / `_preview.png` | 渲染预览（`--preview` 时生成） |

## 更新模式（常用）

工程里已经有符号库了、`.ioc` 又改过之后，**就地更新**那个库——文件名、库名、符号名全都不变，
所以原理图里已放置的实例的 `lib_id` 保持不变，KiCad 的"从库更新符号"才能对上号。

```powershell
python ioc2kicad.py --update-project "D:\3phase_inverter\Hardware\G474VC_Core"
```

它自己会：读 `sym-lib-table` 找到目标库 → 从库里的 `CubeMX_Source` 属性取 `.ioc`
→ 沿用原来的符号名重新生成 → 打印相对旧库的**变更清单** → 备份旧库 → 写入。

几个要点：

- **幂等**：算出来跟旧库完全一致时**不写文件**，直接告诉"无需更新"。
- **记住上次的选项**：生成选项固化在符号属性 `CubeMX_Options` 里，重跑自动沿用，
  不会把 `--power-as-power-in` 之类的开关悄悄改回默认值。要推翻就用 `--reset-options`。
- **来源必须明确，绝不猜**：只认两种来源 ——（a）你用 `--ioc` 显式指定；
  （b）库里记录的 `CubeMX_Source` 绝对路径仍然存在。
  **不会**"在附近找一个同名或唯一的 `.ioc`"。工程改名/移动后，工具直接报错并打印
  该执行的完整命令，由你指一次新路径；指对了它会记进库里，以后不用再指。
  > 猜来源是最危险的一类静默错误：万一旁边的另一个 CubeMX 工程被当成来源，
  > 就会在你不知情的情况下用错的引脚配置重写符号。
- **器件一致性校验**：库里记录 `CubeMX_Device`（型号/封装）。传入的 `.ioc` 器件对不上时
  直接拒绝更新（`--force` 可跳过），避免拿别的板子的 `.ioc` 覆盖符号。
- **先看后写**：`--dry-run` 只显示变更清单，不动文件。
- **自动备份**：覆盖前生成 `<库名>.kicad_sym.bak-<时间戳>`，`--no-backup` 关闭。

更新完在 KiCad 里点 **工具 → 从库更新符号**，勾选该库即可。位置、连线、网络标签都会保留。

> 本工具**不碰 `.kicad_sch`**。原理图刷新交给 KiCad 自己，避免和正在编辑的文档打架。

## 作为 KiCad 插件使用

已经做成 KiCad IPC 动作插件，装在：

```
C:\Users\<你>\Documents\KiCad\10.0\plugins\ioc2kicad\
```

在 KiCad **PCB 编辑器**工具栏会出现一个芯片图标按钮，点它即用当前工程的 `.ioc`
重新生成符号库（工程路径由 IPC API 自动获取，不用手输）。之后照旧到原理图编辑器点
[工具] → [从库更新符号]。

按钮只能出现在 PCB 编辑器的原因（KiCad 官方限制）：

> KiCad 9 and 10 only support IPC API plugins in the PCB Editor.
> KiCad 11 adds support for plugins in the Schematic Editor.

功能本身不需要原理图 API，所以这个限制不影响它做事，只是"入口"被放在 PCB 编辑器里。
详见插件目录下的 `README.md`。
## 一键批处理

工程目录下放一个 `update_symbol_from_ioc.bat` 即可双击更新（额外参数会透传，
例如 `update_symbol_from_ioc.bat --dry-run`）。

## 三方数据怎么合并

```
<ioc>            每根引脚分配的功能(Signal) / 用户标签(GPIO_Label)
      ┐
CubeMX 器件库    封装引脚号(Position) / 电气类型(Type) / 全部可选功能
      ├──►  按「封装引脚号」join  ──► 改写符号
KiCad 官方库     基线几何 / 引脚号 / alternate functions
      ┘
```

**一切都以封装引脚号对齐**，不依赖任何"第几个引脚"的顺序——CubeMX 的引脚排列和 KiCad
符号的排列完全不一样，这正是原帖作者踩的坑。

## 选项

| 选项 | 作用 |
|---|---|
| `--ioc` | 必填，CubeMX 工程文件 |
| `--out` | 必填，输出目录（不存在会自动建） |
| `--symbol-name` | 指定生成的符号名（默认 `<型号>_<工程名>`） |
| `--name-sep` | 引脚名各段分隔符，默认 `-` |
| `--no-label` | 不把 `GPIO_Label` 拼进引脚名 |
| `--strip-pin-suffix` | 剥掉引脚名里的功能后缀（`PA0-WKUP` → `PA0`），与原帖脚本一致 |
| `--power-as-power-in` | 把 CubeMX 判定为电源的引脚统一成 `power_in` |
| `--no-widen` | 不自动调整符号体尺寸 |
| `--width-scale` | 估算引脚名字宽的系数，默认 `1.10`（字宽估算偏保守时可调大） |
| `--preview` | 生成后用 kicad-cli 渲染 SVG 并截图 PNG |
| `--lib` | 指定 KiCad 符号库（默认按 `Mcu.Family` 自动查找 KiCad 10/9 安装目录） |
| `--cubemx-db` | 指定 CubeMX 的 `db/mcu` 目录 |
| `--rules` | 附加电气类型规则 JSON，形如 `{"rules":[{"pattern":"^TIM\\d+_CH\\d+$","type":"output"}]}` |
| `--update-project DIR` | 就地更新该 KiCad 工程里已有的符号库（见上文「更新模式」） |
| `--lib-name` | update 模式有多个候选库时指定用哪个 |
| `--lib-out FILE` | 直接指定输出库文件路径 |
| `--dry-run` | 只算变更、不写文件 |
| `--no-backup` | update 模式不生成旧库备份 |
| `--reset-options` | 忽略库里记录的 `CubeMX_Options`，改用命令行/默认值 |
| `--force` | update 模式跳过器件一致性校验 |
| `--pick` | 来源 `.ioc` 路径失效时，列出附近候选并交互选择（不会自动选） |
| `--from-scratch` | 官方库里没有该型号时，直接从 CubeMX 数据合成符号（不用官方基线几何） |

## 引脚命名

默认把 **[引脚] [分配功能] [用户标签]** 用 `--name-sep` 连起来（空段自动跳过）：

| CubeMX 分配 | 生成引脚名 |
|---|---|
| PA0 / ADC1_IN1 | `PA0-ADC1_IN1` |
| PB13 / SPI2_SCK | `PB13-SPI2_SCK` |
| PA13 / SYS_JTMS-SWDIO | `PA13-SYS_JTMS-SWDIO` |
| PF0-OSC_IN / RCC_OSC_IN | `PF0-OSC_IN-RCC_OSC_IN`（配 `--strip-pin-suffix` 则为 `PF0-RCC_OSC_IN`） |
| PB0 / GPIO_Output / nSRCLR | `PB0-GPIO_Output-nSRCLR` |

未分配的引脚保持官方原名。

## 官方库里没有该型号怎么办（`--from-scratch`）

KiCad 官方 ST 符号库并不覆盖所有型号。例如 **STM32G071 的 C 封装（LQFP48/UFQFPN48）
在任何版本里都没有**（本地 10.0 与上游 master 均确认缺失），生成时会报
"符号库里找不到符号"。

这时用 `--from-scratch`，完全从 CubeMX 数据合成符号，不再依赖官方基线：

```powershell
python ioc2kicad.py --ioc "<工程>.ioc" --out "<工程>\libs\project" --from-scratch --preview
```

合成规则：

| 要素 | 来源 |
|---|---|
| 引脚号 | CubeMX 器件库 `Position`（同一位置有 pin-remap 变体时取默认布局） |
| 引脚名 | `.ioc` 的 Signal/Label；未分配则用器件库引脚名（已去掉 `[PA9]`、`(PC14)` 这类变体说明） |
| 电气类型 | 信号规则表；`VREF*` 按 `power_in`，电源引脚按 `power_in` |
| 复用功能 | 器件库该引脚的全部 `<Signal>`（比官方"一律 bidirectional"更准） |
| 几何 | 电源在顶、VSS 在底、其余按端口分组、左右两列均衡 |

注意事项：

- 符号会标记 `CubeMX_Base = (synthesised from CubeMX)`，一眼看得出不是官方基线；
- **封装（Footprint）留空**，需要在 KiCad 里选一次；
- 引脚排列和官方风格不同；若将来 KiCad 补上该型号，切成官方基线时引脚会位移。

## 电气类型

先按一张**信号名规则表**判类型，匹配不上再退回 CubeMX 的 `Type` 列：

- `ADC*_IN*` / `COMP*_IN*` / `OPAMP*_VIN*` → `input`
- `DAC*_OUT*` / `COMP*_OUT` / `*_TX` / `*_SCK` / `*_MOSI` / `*_NSS` → `output`
- `*_RX` / `*_MISO` / `SYS_JTCK-SWCLK` / `RCC_OSC_IN` → `input`
- `SYS_JTMS-SWDIO` / `I2C*_SDA` → `bidirectional`
- `GPIO_Output` → `output`，`GPIO_Input` / `GPIO_Analog` / `GPIO_EXTI*` → `input`

规则表在脚本顶部的 `SIGNAL_TYPE_RULES`，也可以用 `--rules` 追加覆盖。

> **为什么值得做这一层**：KiCad 官方 ST 符号里，G474 的 **284 条 alternate 全部是
> `bidirectional`**。也就是说光靠"右键选复用功能"，ERC 永远看不出 TX/RX 接反——
> 必须把电气类型按实际用法写死才有效。

## 关于 alternate functions

**全部保留。** 生成符号时只改 `(name ...)` 和引脚的电气类型，`(alternate ...)` 一条不动
（本例保留了 870 条）。所以在 KiCad 里右键引脚，Pin Function 菜单里所有其它可选功能都还在，
只是**默认值已经被预先填成你在 CubeMX 里选的那个**。

## 自动调整符号体尺寸

引脚名变长会互相压住，脚本会按最长名字计算需要的空间并自动调整，同时平移对应边上的引脚、
同步移动 `Reference`/`Value`/`Footprint` 位置：

- **左右加宽**：侧边引脚名向体内延伸，两侧加起来放不下就外扩；
- **上下拉高**：上下排引脚的名字是**竖着写的**，会伸进符号体，伸太深就和侧边引脚名撞上，
  这时把符号体上下拉高（这一步在 100 脚的 G474 上是必须的，官方符号的原始高度不够）。

## 已知限制

1. **一个工程一个符号**。符号名带工程名（`STM32G474VCTx_Software`），同一颗 MCU 用在两个
   工程里会生成两个符号。这是"`ioc` 是唯一真相来源"的必然代价；不想要的话改用
   `--no-widen` + 只导出 `_pintable.csv` 手工粘贴的路线。
2. **需要 KiCad 的 `(extends)` 处理能力**。KiCad 10 起官方库是"具体型号 `extends` 基线符号"，
   真实引脚在基线符号的 `_1_1` 子符号里。脚本会自己解开这条链；老版本（引脚内联）也能处理。
3. **字宽是估算的**。用 `--width-scale` 调节；`--preview` 出来的图要自己扫一眼。
4. **封装名沿用官方库**。如果官方符号的 `Footprint` 不是你要的封装，在 KiCad 里改一次即可，
   或后续给脚本加 `--footprint` 覆盖。
5. **不支持 `.ioc` 里 `GPIO_Label` 含特殊字符**会被原样写入引脚名，KiCad 能接受，但可能不便阅读。

## 依赖

- Python 3.9+（只用标准库）
- KiCad 10（或 9）——用于读取官方符号库、`--preview` 渲染
- STM32CubeMX 安装目录下的 `db/mcu/*.xml`
- `--preview` 需要 Microsoft Edge 或 Chrome（无头截图）；没有也行，只出 SVG

## 在 KiCad 里使用

1. KiCad → 符号编辑器 → 文件 → 添加库 → 选 `Software.kicad_sym`，建议命名为项目自己的库；
2. 原理图里放该符号；
3. 之后 `.ioc` 改了，重跑本脚本，KiCad 重新加载库即可同步（工程里已放置的实例会自动更新引脚名/类型）。
