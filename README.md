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

## 配置（可选）

需要改行为时，在本目录放一个 `settings.json`（可参考 `settings.example.json`）。

**三档粒度，从粗到细：**

| 配置 | 工程目录从哪来 | 适用场景 |
|---|---|---|
| 什么都不配 | IPC 问 KiCad 当前工程 | 一个工程一颗 MCU（最常见） |
| 只配 `project` | settings.json | 不依赖当前打开的是哪个工程 |
| 配 `targets` | settings.json 或每个 target 自己的 `project` | **一个工程多颗 MCU** |

```json
{
  "converter": "",
  "project": "",
  "targets": [],
  "extra_args": []
}
```

| 字段 | 说明 |
|---|---|
| `converter` | 留空 = 用本目录自带的 `ioc2kicad.py`。指向别处可换成你自己的引擎副本（开发用） |
| `project` | KiCad 工程目录（含 `.kicad_pro` 的那一层）。**留空则走 IPC 自动取当前工程** |
| `ioc` | **换绑用**：覆盖符号里记录的来源 `.ioc`。留空 = 用库里的 `CubeMX_Source` |
| `targets` | 要同步的符号列表，见下。留空 = 自动识别唯一那个由本工具生成的库 |
| `extra_args` | 每个目标都会附加的引擎参数，例如 `["--dry-run"]`、`["--strip-pin-suffix"]` |

### 一个工程多颗 MCU

这是 `targets` 存在的理由。多 MCU 时**「哪颗 MCU 对应哪个库」无从自动推断**——
工程里会有多个由本工具生成的符号库，引擎只能报错要求指定。用 `targets` 把它写明：

```json
{
  "project": "D:\\my_project\\Hardware\\MainBoard",
  "targets": [
    { "name": "主控 G474",  "lib": "main_mcu" },
    { "name": "从机 G431",  "lib": "slave_mcu",
      "ioc": "D:\\my_project\\Slave\\Slave.ioc" },
    { "name": "辅助颗",     "lib": "aux_mcu", "enabled": false }
  ]
}
```

每个 target 的字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `lib` | 多 MCU 时必填 | `sym-lib-table` 里的**库名**，据此定位到库文件 |
| `ioc` | 否 | 省略则用库里记录的 `CubeMX_Source`（推荐，少写一项） |
| `name` | 否 | 显示名，只影响输出 |
| `symbol_name` | 否 | 覆盖符号名（一般不用） |
| `project` | 否 | 该目标单独的工程目录（跨工程时用） |
| `extra_args` | 否 | 该目标独有参数，叠加在全局 `extra_args` 之后 |
| `enabled` | 否 | `false` 则跳过该目标 |

行为：

- **逐个执行**，一个目标失败不影响其它目标继续；
- 最后打印汇总，每个目标标 ✓/✗；**只要有失败的，插件退出码就是 1**；
- 失败的报错原文会完整显示（例如库名写错时会列出当前工程里所有可用的库名）。

> `settings.json` 可能含本机专用路径，所以它在 `.gitignore` 里，不会被提交。
> 配置里的路径支持 `%ENVVAR%` 展开和 `~`。

### 更换符号绑定的 `.ioc`

符号把自己是从哪份 `.ioc` 生成的记在属性 `CubeMX_Source` 里（绝对路径）。搬家/改名后要换绑，
三种方式任选：

| 方式 | 做法 | 适用 |
|---|---|---|
| **插件（最省事）** | 在插件目录的 `settings.json` 里写一行 `"ioc": "新路径"`，然后点一次插件按钮 | 平时都用按钮的人 |
| **命令行** | `python ioc2kicad.py --update-project "<工程>" --ioc "<新路径>"` | 一次性操作 |
| **交互选择** | 上面那条加 `--pick`：路径失效时会列出附近找到的 `.ioc`，输入序号即可 | 不想翻路径 |

换绑成功后新路径会**写回**符号属性，之后就不用再指定了。

> 路径失效时工具会**列出**附近找到的 `.ioc`（以及可直接复制的命令），但**绝不自动选**——
> 猜错来源会用另一个 CubeMX 工程静默重写符号。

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
