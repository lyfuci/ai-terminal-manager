# atm — 用法

[English](usage.md) | **中文** | [日本語](usage-ja.md)

回 [README](../README-cn.md)。完整选项与格式：[reference.md](reference.md)。

---

## 用

装完就是四个键（`prefix` 默认 `Ctrl-b`）：

| 键 | 干什么 |
|---|---|
| `prefix + a` | **浮层**：模糊搜全部历史会话 → 选目标格子 → 会话在那格 `--resume` 起来 |
| `prefix + A` | 同上，但只看当前目录（含子目录）的会话 |
| `prefix + b` | **侧栏**：没开就在最左边开一条通高的；开了就切过去；已经在里面就收起 |
| `prefix + B` | 把当前格子收进后台窗口 `bg` —— 进程继续跑，之后从侧栏里还能选回来 |
| `prefix + m` | **格子状态栏**：每格顶边右侧显示它卡没卡（`✓` / `⚠回收 high 464/s` …），再按一次收起。顶掉的是 tmux 自带的 `m`（标记格子），`M` 不动。换键：`atm config keys.health` |

**浮层里**：打字模糊搜索，`↑↓` / `^N` `^P` 移动，`Tab` 在 全部 / Claude / Codex / Pi / Gemini / opencode / agy / Grok / MCode / Kimi / OMP / Copilot / CodeBuddy / Rovo 之间循环，`^G` 切聚合维度，`^F` 隐藏 / 显示一次性会话，`^D` 删除或归档选中的文件型历史会话（需二次确认；Codex 可选归档保留 CC Switch 统计，共享 SQLite 来源自动拒绝），`⏎` 选中，`Esc` 取消，`F1` / `?`（搜索框为空时）弹出完整键位表。
选中会话后进第二步：列出所有 pane（带忙闲状态）+「新分一个 pane」+「新开 window」+「只打印」。

**侧栏里**：上半段是**正在跑的格子**（选中 → `swap-pane` 换进主格，进程不断），下半段是**历史**
（选中 → 后台新窗口里 resume 再换进来）。由外部 AI 或脚本发起的一次性 / 非交互调用（如 `codex exec` / MCP、`claude -p` / SDK、`agy` 无标题一次性调用、`gemini` subagent/headless、`copilot` 非交互模式、`codebuddy` SDK/队友会话）
不会隐藏，但在侧栏、浮层与 `atm list` 中会统一沉底到末尾，以免挤占常用对话；按 `^F`（或启动加 `--no-oneshot`）可一键隐藏。`⏎` 换进主格，`^T` 挑具体换进哪格，`^X` 把选中的收进 `bg`，`^D` 删除或归档选中的历史会话（需二次确认，不作用于运行中的格子），
`Tab` 切来源，`^F` 隐藏 / 显示一次性会话，`^R` 重建索引，`^C` 退出，`F1` / `?` 看完整键位。

**命令行**同样能用（不在 tmux 里时 `pick` 自动退化成打印命令，`eval "$(atm pick --print)"`）：

```bash
atm list -n 20            # 列最近 20 条；--source <cli> 只看一家；--no-oneshot / --oneshot-only 过滤一次性会话；--json 喂给别的脚本
atm list --source rovo    # 只列独立版 Rovo CLI 在 ~/.rovo/sessions/ 下的会话
atm pick                  # 交互选会话（--no-oneshot 默认隐藏一次性）→ 选目标 pane → 投递
atm resume <id前缀>       # 不进 TUI，按 id 直接投
atm panes                 # 列出所有 tmux pane 及忙闲状态
atm swap %7 --into %3     # 把 %7 换进 %3
atm park                  # 当前格子收进 bg
atm prune -n              # 看看 bg 里有哪些空闲 shell 可以关（去掉 -n 才真关）
atm cleanup               # 预览待清理的一次性会话（不动磁盘）；--archive 归档 Codex 到 archived_sessions/（CC Switch 仍计入用量）；--delete --older-than 7d 删除超期旧文件
atm delete <id...>        # 手动永久删除指定文件型会话（别名 atm rm；支持前缀/多条/--source/--archive/-n/-y/--json；绝不碰共享 SQLite 库）
atm index --rebuild       # 清缓存全量重建
atm restore               # 重启之后：把上次的会话填回恢复出来的空格子
atm update                # 升级 atm 自己（识别 uv tool / pipx / pip）；--check 只看不升。镜像没同步到新版时会改直连 PyPI 再试
```

> 投递默认套一层 cgroup 内存闸门，数值按机器算（`memory.high` / `memory.max` 默认 `auto`：
> Max = 物理内存 35%、下限 4G，High = Max 的 80%）。
> 起因是实测撞上 WSL 内存上限时**整个 tmux server 连同所有会话一起死掉**过一次。
> 阈值怎么定的、怎么关，见 `docs/reference.md`「内存闸门」。

**完整选项、实测性能、三个 JSONL 的格式细节：[`docs/reference.md`](reference.md)。**
开发和贡献：[CONTRIBUTING.md](../CONTRIBUTING.md)。

---

## 重启之后：`atm restore`

tmux-resurrect 能把**骨架**搭回来 —— window、分格、每格的工作目录 —— 但格子里是空 shell。
atm 刻意**不**把 AI CLI 加进 `@resurrect-processes`，因为那会在开机时把它们**全部同时**拉起：
本机实测四个会话合计吃掉 87% 内存，冻死过两次。

`atm restore` 就是把这些格子一条一条填回去：

```bash
atm restore                  # 当前所在的 tmux 会话；先给计划，确认后再填
atm restore -t work          # 换一个会话；`-t work:1` 只填那个 window
atm restore --all            # 存档里所有会话
atm restore --print          # 只看计划
atm restore -y               # 不问直接填
atm restore --save-file PATH # 从指定存档恢复，而不是 last
```

计划会把每一条的去向都说清楚，包括**不动**的那些：

```
将恢复 2 条会话：
  main:1.1  claude    把索引层的缓存加上
  main:1.4  codex     整理发版脚本

以下 2 条不动：
  main:1.2  * github  —— 跳过：这个格子里已经在跑东西了
  main:2.1  旧的活    —— 跳过：布局里没有这一格了
```

**能填回哪些格子。** 存档里命令行指明了会话的都行：atm 自己投递的 `claude --resume <id>`，
或者你手敲的 `claude -r github` —— 短参数加上 `/rename` / `claude -n` 起的会话名。名字在索引里查，
只查同一个 CLI、同一个目录（和 `claude -r` 自己的查找范围一样），而且会话名得是命令行上的最后一个词 ——
后面还跟着别的词时（存档里引号已经丢了，分不清名字到哪为止）会标成「认不准」跳过。
同名的会话不止一条时 atm 不替你挑：计划里会列出候选，用 `atm resume <id>` 指定。
直接敲 `claude` 开的格子没有可以恢复的线索，会保持空着 —— 最近的存档里有这种 AI 格子时 `atm doctor` 会报出来。

**如果 `last` 已经被覆盖了。** tmux 回来之后的下一次自动存档会替换 `last`，要是那时格子还是空 shell，
这份存档里就没有会话了。`atm restore` 会发现这一点，指出最近一份还有会话的历史存档：
`atm restore --save-file <那份>`。

**在跑东西的格子绝不会被覆盖** —— 这是整个命令围着转的那条不变量。
投递是**串行**的（三个 CLI 同时各读一份 20MB+ 的转录是实实在在的尖峰），走 atm 正常的投递路径，
所以每一条都套着 cgroup 内存闸门。

### 让它开机自动跑

默认关。打开之后 `atm install` 会把这条命令挂到 resurrect 的 post-restore 钩子上：

```bash
atm config restore.on-boot true
atm install                  # 写钩子；下次起 tmux server 生效
```

钩子写在**自己的一对 marker** 里，放文件最前面，和持久化块无关：

```tmux
# >>> atm restore (atm config restore.on-boot) >>>
set -g @resurrect-hook-post-restore-all '/path/to/atm restore --boot'
# <<< atm restore <<<
```

「无关」正是重点。持久化块在你自己管 tpm 时**整块不写**（atm 不动你写的东西），而钩子原来寄生在里面，
于是那些机器上 `restore.on-boot = true` 永远不生效。现在不管 tpm 归谁管，这个设置都真的生效。
改配置还会同时对运行中的 server 生效，不用等下次起 server。`atm doctor` 仍会去验证钩子确实设上了。

开机那一次在动手之前先查三件事，任何一条不过就让路：

| 查什么 | 为什么 |
|---|---|
| cgroup 内存闸门在不在 | 没有闸门，批量恢复就没有兜底 |
| 上一次开机恢复有没有跑完 | 没跑完说明被杀了 —— 这条专门用来打断「恢复 → 冻死 → 重启 → 再恢复」的循环 |
| `MemAvailable` 高于 `restore.min-available`（默认 `4G`） | 每投一条之前都重查一遍，所以开机恢复会退化成「填到内存吃紧为止」，而不是硬填完 |

开机时没有终端，所以做了什么写进 `~/.local/state/atm/restore.log`，`atm doctor` 里也有一行当前状态。
上一次被打断的话，提示会直接告诉你怎么重新打开：手动跑一次 `atm restore` 确认没问题，
然后删掉 `~/.local/state/atm/boot-restore.json`。

> atm 不去 journal 里查 OOM 记录。不在 `adm` / `systemd-journal` 组时，`journalctl` **只看得到你自己的日志**，
> 内核的 OOM 行根本看不见 —— 一个只会回答「一切正常」的检查比没有检查更糟。

---

## 日常 CLI 基础

```bash
atm -v list                    # stderr 打过程信息；-vv 到逐文件 / 逐条 tmux 命令（ATM_DEBUG=1 等于 -vv）
atm doctor --json              # 机器可读的体检报告；只有配置文件坏了才 exit 1
atm config --json              # 每一项的值和来源：default / file / env
atm update --check --json
eval "$(atm completion bash)"  # 从真实的参数定义生成补全（zsh、fish 同理）
NO_COLOR=1 atm pick            # 遵守 https://no-color.org
ATM_LANG=en atm --help         # 界面语言：跟系统 LC_ALL / LC_MESSAGES / LANG（zh / ja，其余英文）；ATM_LANG 可强制
```

配置优先级：**命令行参数 > 环境变量 > 文件 > 默认**。每个键都有环境变量：
`memory.high` → `ATM_MEMORY_HIGH`，`memory.swap-max` → `ATM_MEMORY_SWAP_MAX`，以此类推。
拼错的键、坏掉的文件都是错误，不会静默忽略——否则你会以为限制生效了其实没有。

`atm install` 只问最后一句「继续吗」：所有可调的值都在 `atm config` 里，install 只是按配置应用（键位、总量 slice、tmux 选项）。
`--key s` 这类参数是快捷写法，会先记进 config 再装。
`atm install --conf PATH` / `atm uninstall --conf PATH` 可以指向 `~/.tmux.conf` 以外的配置。
`eval "$(atm pick --print)"` 在 stdout 被接走时也能用：选择器画在 `/dev/tty` 上。

## 配置变更

配置编辑只保存文件值和你明确修改的项；环境变量覆盖保持临时生效，编辑器修改后仍保留 `← env` 标记。`atm config --reset` 删除 TOML，并按默认值同步 tmux 块和总量限制；这次重置仍使用原安装路径。环境变量在运行时仍有优先权。

`atm install --conf PATH` 把绝对路径记到 `keys.conf-path`（TOML 的 `[keys]` 下写作 `conf_path`；空串表示 `~/.tmux.conf`）。后续配置编辑、安装和卸载沿用它，显式 `--conf` 可覆盖。重置也会清掉路径记录，之后安装或卸载需再次传 `--conf PATH`。直接改路径设置只选择后续编辑的目标，不搬迁现有块。

`atm install --key s` 和 `atm config keys.pick s` 都先写入并绑定新键，成功后才解绑原安装块里的废弃键；写入或重绑失败时保留旧绑定。标记不完整或嵌套时拒绝修改文件。

开启 tmux 选项仍立即生效。关闭选项只撤掉文件中 atm 的设置，运行中的值保持不变；变更对新 tmux server 生效，届时按你自己的配置加载。总量 slice 只支持 `memory.user=true`：系统模式（`memory.user=false`）会明确拒绝安装，请自行配置系统单元。`daemon-reload` 失败会报告「文件已写入，重载失败」及具体原因，不会报成成功。

## 内存闸门：`atm claude` 和 `claude` 的区别

```bash
atm config                     # 交互式编辑器：↑↓ 选键，Enter 改/切换，s 保存，? 帮助；右侧面板按界面语言说明选中项（格式 / 默认 / 环境变量 / 来源）（atm config --show 只打印）
atm config memory.high 4G      # 软上限：可选节流；默认 auto = infinity（防匿名堆触发代码页磁盘颠簸）
atm config memory.swap-max 0   # swap 上限：默认 0 禁 swap；设 auto 时仅在纯内存 zram0 且无磁盘 swap 下放开压缩配额
atm config toolchain.mode auto # 编译工具链自适应环境变量：auto（按硬件 + 实时 MemAvailable/活跃会话/PSI 动态算）/ conservative / off
atm config sys-tune.protect "" # `atm sys-tune` 生成 earlyoom 保护名单时额外追加的进程名/正则（逗号分隔，无空格）
atm config keys.pick s         # 选择器键（大写 = 只看当前目录）；还有 keys.sidebar、keys.health、keys.popup-width/-height。保存即对运行中的 server 重绑
atm config tmux.mouse true     # tmux 常用选项：mouse / focus-events / history-limit / base-index / renumber-windows / pane-titles → 写进 ~/.tmux.conf 的独立块，立即生效。你自己的行要是也设了同一个选项，atm 会连行号一起报出来，而不是默默被盖掉
atm config tmux.pane-titles top      # 每格边框常驻显示 AI 会话标题：off | top | bottom（兼容旧 true/false；tmux 3.6 建议用 bottom 避开 tmux/tmux#4715 横线拖不动）
atm config tmux.extended-keys false  # 组合键默认开（Shift+Enter 等）；这条是关掉
atm config memory.slice-high 20G  # 总量 slice 的数（默认 auto = 软限 infinity / 硬限物理内存 65%，swap=0）；atm 写的单元会重写 + daemon-reload
atm config memory.max 8G       # 硬上限：杀整个会话 scope（含子进程）。默认 auto = 物理内存 35%，下限 4G
atm claude --resume <id>       # 在这个 cgroup 里启动 claude；参数原样透传
claude                         # 不带前缀 = 原生，不套任何限制
```

`tmux.extended-keys` 默认开。`tmux.extended-keys-format` 默认 `auto`：在**运行中且验证支持的
tmux 3.5+ server** 上写 `csi-u`（Pi 推荐的格式），否则不写格式行。可选 `auto`、`""`（不接管）、
`xterm`、`csi-u`：

```bash
atm config tmux.extended-keys-format csi-u    # 显式指定；server 确认支持才写
atm config tmux.extended-keys-format ""       # 撤回接管，不重置运行中的值
atm config --unset tmux.extended-keys-format  # 回到 auto
```

atm 通过公开 CLI（`#{version}` 和 `show-options`）探测**当前目标 server**，不把 PATH 客户端的
`tmux -V` 当作 server 真相。显式的 `xterm`/`csi-u` 在支持未知/不支持（含没有运行中的 server）时，
会在保存 TOML 或修改 tmux 块前拒绝。tmux 3.2–3.4 只用 `extended-keys on`；
3.4 不支持格式选项，Pi 支持它的旧 xterm `modifyOtherKeys` 路径。atm 不强制 `always`，不加通配终端能力。

关闭、unset 或卸载只删 atm 管的行，不改运行中的值和用户块外的内容。可见冲突按行号报告，
条件块标为不确定。组合键设置会读回确认：格式已保存但 live set 失败/读回未确认时分开报告，
命令非零退出，保留文件与备份，不自动回滚/重试；文件与运行中的 server 不是一个原子事务。
`atm doctor` / `--json` 报实际 server 版本、键值及格式支持/不支持/未知。
atm 不会为消除警告重启 server；这些检查**不证明真实组合键可用**，终端、IDE 或 SSH 仍可能丢失信息。
请手动验证；Pi 的 `Ctrl+J` 换行、Windows/WSL 默认 `Ctrl+Q` follow-up 仍可作为回退。

显式设置非空格式或在编辑器确认该项，即使文本和已保存值相同也算新请求：重查能力，
live 成功必须读回确认。无关修改、未编辑该项直接保存不重新激活旧格式意图。
组合键诊断只用固定翻译原因；不展示任意子进程输出，未知版本/键值记为未知。

`atm codex …` / `atm pi …` / `atm gemini …` / `atm opencode …` / `atm agy …` / `atm grok …` / `atm mcode …` / `atm kimi …` / `atm omp …` / `atm copilot …` / `atm codebuddy …` / `atm rovo run …` 同理。`prefix + a` 投递和侧栏恢复用的是同一套设置。
想让其它 AI CLI（如 `cursor-agent`、`aider`、`qwen`、`hermes`）也通过同一套内存闸门启动、并在侧栏里按 AI 进程置顶加粗显示，写进 `harness.commands`（环境变量 `ATM_HARNESS_COMMANDS`；禁止占用 `atm` 内置子命令名）：

```bash
atm config harness.commands cursor-agent,aider
atm cursor-agent --help        # 进 cgroup 闸门启动；参数原样透传
```

`atm doctor` 也会检查已配置的自定义 harness 是否在 `PATH` 里。若 Antigravity CLI 的数据不在默认的 `~/.gemini/antigravity-cli`，可用 `ATM_AGY_DIR` 指定包含 `conversation_summaries.db` 的目录。
`atm install` 还会写一个总量 `atm-ai.slice`（物理内存的 50% / 65%），N 个会话加起来也压不垮机器；
`atm doctor` 两层都报。默认值怎么来的见 [reference.md](reference.md#内存闸门默认开)。

**会话内临时热调（无需重启、不改 `config.toml`）**：正在跑的会话如果临时吃内存，可直接在会话里（或从别的窗口加 `--pane %N`）调 `atm tune`：

```bash
atm tune                     # 查看当前会话 scope 实时内存与各项限额
atm tune mem +2G             # 同时给 MemoryHigh / MemoryMax 各加 2G
atm tune high+1G             # 连写或空格都支持（MemoryHigh+1G / high +1G / high -512M）
atm tune high=12G max=16G    # 直接设绝对值（infinity 放开；另支持 swap / cpu / cpu-weight / tasks）
atm tune --pane %8 mem +4G   # 跨格子调整指定 pane；-n / --dry-run 只预览
```

若只抬高 `high` 导致超过当前 `max`，会默认同步把 `max` 抬齐避免提前 OOM（`--no-auto-max` 关闭）；拒绝把 `max` 降到当前已用内存以下（除非 `--force`）。

## 系统防卡死治理（`atm sys-tune`）与编译工具链自适应（`atm env`）

在 Linux / WSL2 下同时开多个 AI 会话跑编译和测试（`cargo` / `tsc` / `vite` / `mvn` / `gradle` / `uv`），容易把内存打穿或拖满磁盘 swap。两条互补命令分别兜住两层：

```bash
# 1. 按硬件规格 + 当前实时负载自适应计算编译工具链参数（atm 启动/投递/恢复时自动注入；
#    普通终端也可用 eval 一行复用，不改 ~/.bashrc）
atm env --explain              # 查看实时 MemAvailable、活跃 AI 会话数、PSI 与各变量取值理由
eval "$(atm env)"              # 导出 NODE_OPTIONS、CARGO_BUILD_JOBS、RAYON_NUM_THREADS、UV_*、GOMAXPROCS、CMAKE_*、MAVEN_OPTS、GRADLE_OPTS
atm env --shell fish | source  # fish 语法；--mode conservative / off 可单次覆盖

# 2. 显式一键落地系统层防卡死（自适应 zram0 + 跨版本 earlyoom + sysctl）
atm sys-tune --dry-run         # 免 sudo 只读预览将写入的受管文件与参数
atm sys-tune                   # 确认后经 sudo 落地（幂等可重跑；活跃 zram0 不触发 swapoff 防冷页倒灌）
atm sys-tune --status          # 只读查看 zram / earlyoom / PSI / WSL .wslconfig 状态
atm sys-tune --uninstall       # 一键回滚全部 atm 托管文件并恢复原始 /etc/default/earlyoom
```

- **追加不覆盖**：`NODE_OPTIONS` / `MAVEN_OPTS` / `GRADLE_OPTS` 只补缺失参数并保留已有标志；凡用户显式设过的环境变量一律以用户为准。刻意不设置 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS`，避免拖慢 PyTorch / OpenCV。
- **`earlyoom` 跨版本保护**：自动探测 `earlyoom -h`（v1.8+ 用 `--ignore`，Ubuntu 24.04 自带 v1.7 自动回退 `--avoid`），默认保护系统底座与全部内置/自定义（`harness.commands`）AI CLI，可通过 `atm config sys-tune.protect <名称>` 或 `--protect` 追加额外保护进程。
- **zram 感知 `memory.swap-max`**：启用纯内存 `zram0` 且无磁盘 swap 后，可按需设 `atm config memory.swap-max auto` 允许闲置旧会话冷页在内存内压缩（零磁盘 IO；只要存在磁盘 swap 或无 zram 仍严格退回 `0`）。

## 格子卡住了：`atm health`

跑某些命令时一个格子会像卡死一样——进程活着、不出字、Ctrl-C 也没反应。现在 atm 会告诉你是哪格、卡在什么上，
用的是内核本来就按格子记着的数（每个 tmux 格子是一个独立的 systemd scope）：

- **侧栏**：卡住的格子前面标红色 `⚠`——`⚠回收`（反复撞内存软上限，CPU 全耗在回收上）、`⚠卡D`
  （进程连续两次采样都在不可中断睡眠）、`⚠超限`（超过软上限）、`⚠内存` / `⚠IO` / `⚠CPU`（PSI 等待时间）。
  选中它，底栏给出原因。
- **不开侧栏也有提醒**：`atm install` 在它的 tmux 块里加一行 `run-shell -b '… atm health --watch'`，
  tmux server 一起来就在后台起一个盯梢进程（对正在跑的 server 也立刻起）。某格**刚开始**卡时，每个连着的
  客户端状态栏都提醒一次。它自己保证只留一份，server 没了几秒内自己退，`atm update` 之后自己换成新版本。
  从 0.11.0 升上来要跑一次 `atm install -y`——没跑的话 `atm update` 和 `atm doctor` 会提醒。
- **统计**：每一段卡顿（开始、结束、时长、原因）记进 `~/.local/state/atm/health.jsonl`。盯梢进程和侧栏
  共用一把「记录员」锁，同一次卡顿只记一次、只提醒一次。

```bash
atm health            # 此刻卡着的格子 + 最近 7 天各格合计
atm health --all      # 正常的格子也列出读数
atm health --days 1   # 换统计窗口；--json 给脚本用
```

`atm doctor` 里也有同样一段。为什么要看回收速率而不只看 PSI：实测一个被 `MemoryHigh` 压着的进程慢了约
640 倍，memory PSI 却只有 1–2%——它在忙着回收，不是在等。细节见 [reference.md](reference.md#格子健康哪格在卡2026-09-18)。

## 它怎么工作（三分钟版）

**「记住状态」其实是三层**，atm 只碰其中两层，第三层交给 tmux：

| 层 | 含义 | 谁负责 |
|---|---|---|
| **L1 视觉** | 布局分割、每格 cwd、滚动缓冲区 | tmux-resurrect（atm install 顺手装好） |
| **L2 进程** | 关掉 UI 后 `claude` 进程还在跑 | tmux server 本身；atm 的侧栏用 `swap-pane` 在这一层换位 |
| **L3 会话** | AI 对话上下文 | CLI 自带 `--resume`；atm 的索引 + 浮层负责把它找出来、投到正确的格子 |

> **L3 顶替不了 L2**：`--resume` 恢复的是对话历史，不是跑到一半的进程。这是侧栏存在的理由。

**数据从哪来**：只读三家 CLI 自己写的会话文件，只读文件头部（标题 / cwd / branch 实测都在头部），
按 `(mtime_ns, size)` 缓存——213 个会话 1.73 GB 的语料冷启动 198ms、热启动 5ms。
格式是逆向观察出来的、不是公开契约，所以解析全程防御式：一条脏行不会让整个列表挂掉。

**核心手势就一行**：

```
tmux send-keys -t %<pane-id> -l -- "cd <cwd> && claude --resume <sessionId>"
```

（`-l --` 是必须的：否则命令里的 `Enter` / `C-c` 这类词会被 tmux 当**键名**解释。）

---

## 项目状态

🟢 **路线 C 已拍板并落地**（2026-08-12）：范围收敛到「跨 agent 统一历史 → 投到指定 tmux pane」，
之后加了常驻侧栏（09-02）、Pi 支持和持久化安装（09-05）。
Python 3.11+ 零运行时依赖，240+ 测试，MIT。

> 架构分岔口 A（tmux 后端 + GUI）/ B（自写 daemon）**没有被否掉，只是没做**——
> 决策变量（需不需要跨端 SSH 接管）仍未回答。真要做时，`src/atm/index.py` 那层可以整块复用。详见[研究记录](../research/README-cn.md)。

