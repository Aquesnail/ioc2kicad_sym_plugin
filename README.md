# ioc2kicad_sym_plugin

**在 KiCad 里一键把 STM32CubeMX 的引脚配置同步到原理图符号。**
A KiCad plugin that regenerates an STM32 schematic symbol from a CubeMX `.ioc` file,
so pin names and electrical types stay in sync with the CubeMX configuration.

---

## 它解决什么问题

用 CubeMX 配好 STM32 之后，KiCad 里那颗官方 MCU 符号的引脚名还是 `PA0`、`PB13`……
你在 `.ioc` 里选的 `ADC1_IN1`、`SPI2_SCK`、`SYS_JTMS-SWDIO` 全得手工一格格敲进去，
还得对着引脚号数，错一个就要查半天。大封装（100 脚、256 球）尤其痛苦。

这个插件把这一步自动化：

- 读工程的 `.ioc`，按**封装引脚号**对齐 CubeMX 器件库和 KiCad 官方符号；
- 重新生成工程内的符号库：引脚名带上你分配的功能、电气类型按实际用法设置；
- **完整保留** KiCad 原有的 alternate functions（右键仍能选其它功能）；
- 符号名 / 文件名不变，所以原理图里已放置符号的 `lib_id` 不受影响。

## 安装

### 方式一：KiCad 插件与内容管理器（PCM，推荐）

1. KiCad 主界面 → **插件与内容管理器**（Plugin and Content Manager）；
2. 打开 **管理仓库 / Manage repositories** → **添加**，粘贴这个地址：

   ```
   https://raw.githubusercontent.com/Aquesnail/ioc2kicad_sym_plugin/main/pcm/repository.json
   ```

3. 回到列表，在「插件」页找到 **CubeMX Symbol Updater** → **安装**。

PCM 会自动解压到 `Documents\KiCad\<版本>\3rdparty\plugins\` 并处理依赖。

> 仓库索引在 [`pcm/repository.json`](pcm/repository.json)，
> 由 [`tools/build_pcm.py`](tools/build_pcm.py) 生成，别手改。

### 方式二：直接克隆（适合想改代码的人）

```powershell
git clone https://github.com/Aquesnail/ioc2kicad_sym_plugin.git `
    "$env:USERPROFILE\Documents\KiCad\10.0\plugins\ioc2kicad"
```

### 两种方式共同的后继步骤

1. 确认 KiCad 已启用 IPC API：**首选项 → 插件 → 启用 IPC API 服务器**。
2. **重启 KiCad**（插件列表只在启动时加载）。首次启动时 KiCad 会为插件建独立
   Python 环境并按 `requirements.txt` 安装 `kicad-python`，需要联网，可能要等一会儿。

## 使用

1. 打开 PCB 编辑器 → 工具栏会出现一个芯片图标按钮
   （也可以在 **首选项 → 插件** 里找到本插件的动作）；
2. 点它。它会自动识别当前工程，重新生成工程里的符号库，并在消息里列出**变更摘要**；
3. 切到原理图编辑器 → **[工具] → [从库更新符号]** → 勾选对应库 → 更新。
   位置、连线、网络标签都会保留。

第 3 步是 KiCad 自带功能。插件只写符号库文件，**不碰 `.kicad_sch`**——避免和正在
编辑的文档打架。

## 为什么按钮在 PCB 编辑器里？

这是 KiCad 的硬限制，不是偷懒。官方文档原文：

> KiCad 9 and 10 only support IPC API plugins in the PCB Editor.
> KiCad 11 adds support for plugins in the Schematic Editor.

原理图编辑器在 KiCad 9/10 里没有任何插件接口（Python 绑定也只有 `pcbnew`）。
本插件干的活（读 `.ioc` → 写 `.kicad_sym`）不需要原理图 API，所以限制不影响功能，
只是"入口"被放在 PCB 编辑器。

等 KiCad 11 发布后，把 `plugin.json` 里 action 的 `scopes` 加上 `"schematic"`，
按钮就会同时出现在原理图编辑器里。

## 配置（可选，**按工程走**）

正常情况下**什么都不用配**：工程目录由 KiCad 通过 IPC 提供，`.ioc` 由符号自己记着
（属性 `CubeMX_Source`），所以每个工程天然互相独立。

需要额外控制时，把配置放在**工程目录**里：

```
<工程目录>/.ioc2kicad.json        ← 与 .kicad_pro 同级，跟工程一起进版本管理
```

模板见插件目录里的 `.ioc2kicad.example.json`，复制到工程目录改名为 `.ioc2kicad.json` 即可。

查找顺序（工程内优先）：

| 顺序 | 文件 | 作用 |
|---|---|---|
| 1 | `<工程>\.ioc2kicad.json` | **正常应该用这个**，每个工程各一份 |
| 2 | 插件目录 `settings.json` | 全局兜底（机器级默认），一般不需要 |
| 3 | 都没有 | 自动模式 |

字段：

| 字段 | 说明 |
|---|---|
| `ioc` | **换绑用**：覆盖符号里记录的来源 `.ioc`。换绑成功后可以把这行删掉 |
| `targets` | 一个工程多颗 MCU 时用，见下 |
| `project` | 一般留空（配置就在工程里，工程目录自明） |
| `converter` | 留空 = 用插件自带的 `ioc2kicad.py` |
| `extra_args` | 每个目标都附加的引擎参数，例如 `["--dry-run"]` |
| `popup` | 出错时弹窗：`errors`（默认，只失败时弹）/ `always` / `never` |

### 一个工程多颗 MCU

工程里会有多个由本工具生成的符号库，"哪颗 MCU 对应哪个库"无从推断，用 `targets` 写明：

```json
{
  "targets": [
    { "name": "主控 G474", "lib": "main_mcu" },
    { "name": "从机 G431", "lib": "slave_mcu",
      "ioc": "D:\\my_project\\Slave\\Slave.ioc" }
  ]
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `lib` | 多 MCU 时必填 | `sym-lib-table` 里的库名 |
| `ioc` | 否 | 省略则用库里记录的 `CubeMX_Source`（推荐，少写一项） |
| `name` | 否 | 显示名，只影响输出 |
| `enabled` | 否 | `false` 跳过该目标 |

目标逐个执行，一个失败不影响其它；汇总里每个目标标 ✓/✗，有失败则插件退出码为 1。

### 更换符号绑定的 `.ioc`

三种方式：

| 方式 | 做法 |
|---|---|
| **工程配置** | 工程目录 `.ioc2kicad.json` 里写 `"ioc": "新路径"`，点一次插件按钮；成功后删掉这行 |
| **命令行** | `python ioc2kicad.py --update-project "<工程>" --ioc "<新路径>"` |
| **交互选择** | 上面加 `--pick`：路径失效时列出附近找到的 `.ioc`，输入序号 |

换绑成功后新路径会写回符号属性，之后就不用再指定。

> 路径失效时工具会**列出**附近候选并给出可复制命令，但**绝不自动选**——猜错来源会用
> 另一个 CubeMX 工程静默重写符号。

## 前提条件

符号库里要已经存在**由本引擎生成过**的符号（带 `CubeMX_Source` 属性）。第一次生成请用
命令行（见 [ENGINE.md](ENGINE.md)）：

```powershell
python ioc2kicad.py --ioc "<你的工程>.ioc" --out "<工程>\libs\project" --preview
```

之后在工程的 `sym-lib-table` 里登记好，插件就能持续增量更新它了。

## 排错

| 现象 | 处理 |
|---|---|
| 按钮不出现 | 先**等 30~60 秒**：首次加载时 KiCad 会在后台为插件创建 Python 环境并安装 `kicad-python`，**环境装好之前工具栏不会有按钮**。装依赖要联网，慢是正常的。等完还不出现再往下查。 |
| 等很久仍不出现 | ① KiCad 是否已重启；② `%LOCALAPPDATA%\KiCad\10.0\python-environments\com.projects.ioc2kicad\` 是否生成；③ 看里面 `Lib\site-packages` 有没有 `kipy`；④ 首选项 → 插件 里右键 → **Recreate Plugin Environment** |
| 装完却什么都找不到 | 检查 `Documents\KiCad\<版本>\3rdparty\plugins\com_projects_ioc2kicad\` 是否有文件。若为空，说明 PCM 包结构不对（见上方「发布 / 更新流程」的警告）。 |
| "拿不到当前工程" | 请在 **PCB 编辑器** 里点（原理图编辑器没有插件接口） |
| 想改 `.ioc` 路径 / 重新指定 | 用命令行 `--update-project <工程> --ioc <新路径>` 跑一次，插件之后会沿用 |
| 想看完整输出 | 每次运行都会追加日志到 `%TEMP%\ioc2kicad_plugin.log` |
| 失败时没有弹窗 | 在 KiCad 里运行时默认会弹窗（原生 MessageBox，置顶）。若被关掉或没有 GUI，完整输出仍在日志里；可用 `popup` 配置或环境变量 `IOC2KICAD_POPUP=0/1` 控制 |
| 调试 | 设环境变量 `IOC2KICAD_PROJECT=<工程目录>` 可绕过 IPC 直接指定工程 |

> 排查时别去看 `%APPDATA%\kicad\<版本>\pcbnew.json` 里的 `plugins.actions`：那个键是给
> SWIG 老式插件用的，IPC 插件不会登记在那里，恒为 `[]`，看了会误判。

## 引擎说明

`ioc2kicad.py` 是纯标准库脚本，也可以脱离插件单独使用（首次生成、干跑预览、差异对比等）。
详细用法见 [ENGINE.md](ENGINE.md)。

## 已知限制

- **一个工程一个符号**：符号名带工程名，同一颗 MCU 用在两个工程里会生成两个符号。
  这是"`.ioc` 是唯一真相来源"的代价。
- **引脚名变长会加宽符号体并移动侧边引脚**。若原理图已经连了线，更新后需要检查
  这些引脚上的导线是否还连着。
- 来源 `.ioc` 只认库里记录的绝对路径或你显式指定的路径，**不会猜**（猜错来源会静默
  用错的引脚配置重写符号，比直接报错危险得多）。

## 发布 / 更新流程

改了代码要发新版时，改版本号并重建 PCM 文件：

```powershell
python tools/build_pcm.py --version 1.0.1 --tag v1.0.1
git add -A
git commit -m "Release 1.0.1"
git tag v1.0.1
git push && git push --tags
```

`build_pcm.py` 会重新打包 zip、计算 sha256、刷新 `packages.json` 与 `repository.json`。
**tag 必须先推上去**，因为 `download_url` 指向 tag 固定的路径，这样 sha256 才长期有效。

> ⚠️ **PCM 包的内部结构是个坑**：zip 里必须是
> `metadata.json`（根）+ `plugins/…` + `resources/…` 三层。
> KiCad 只把 `plugins/` 下的内容解压到 `3rdparty/plugins/<identifier>/`。
> 如果像普通插件那样把 `plugin.json` 直接放在 zip 根目录，
> PCM 会「记录安装成功但一个文件都没解压出来」——界面显示已安装，插件却不存在。
> 这里由 `build_pcm.py` 保证，不要手改 zip。

## License

[MIT](LICENSE) © 2026 Aquesnail
