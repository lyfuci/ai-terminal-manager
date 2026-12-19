# atm — AI Terminal Manager

把 **Claude Code、Codex、Pi、Gemini CLI、opencode、Antigravity CLI (`agy`)、Grok Build、MiniMax Code (`mcode`)、Kimi Code、Oh My Pi (`omp`)、GitHub Copilot CLI、CodeBuddy CLI 与 Rovo CLI 的历史会话**合成一份统一列表，选一条，**投递到你指定的 tmux pane**。

```
prefix + a  →  浮层里搜  →  Enter  →  选目标格子  →  会话在那个格子里恢复
```

## 为什么只做这一件事

`../notes/survey-existing-tools.md` 调研的结论：布局这块**官方 Claude Code Desktop
和 tmux 生态已经吃掉了**，历史浏览也有 clauhist / claude-sessions 在做。
只剩一条没人做全：

> **跨 agent（Claude + Codex + Pi）的统一历史 → 投到我指定的那个 pane。**

atm 就只做这一条。没有 GUI，没有控制模式解析器，没有布局同步 —— 那些都被砍掉了。

## 装

零运行时依赖，只要 Python ≥ 3.11。

```bash
uv sync                      # 开发用（装 pytest / ruff）
uv run atm doctor            # 体检：数据源在不在、tmux 通不通
```

### 日常使用装法（推荐）

```bash
uv tool install --editable .     # atm 进 ~/.local/bin，全局可用
atm doctor
```

`--editable` 表示改了源码立刻生效，不用重装 —— 研究阶段一直在改，这个更省事。
（不想要 editable 就去掉这个 flag。卸载：`uv tool uninstall atm`。）

### 打包成单文件（可选）

零依赖的好处：**stdlib 的 `zipapp` 就够了**，不需要 PyInstaller。

```bash
python3 -m zipapp src -m atm.cli:main -o atm.pyz -p "/usr/bin/env python3"
./atm.pyz list -n 5
```

产出一个 196KB 的 `atm.pyz`，拷到任何有 Python ≥3.11 的机器上就能跑。

> 注意 `.pyz` **不是自带解释器的独立二进制**。真要「目标机器连 Python 都没有」，
> 那才需要 PyInstaller / Nuitka（产物 10MB+，且要在目标平台上构建）。
> 本项目跑在 WSL 里、系统自带 python3.13，所以没必要。

### 启动延迟实测（`atm list -n 1`，热缓存，5 次平均）

浮层要「瞬开」，所以这个数字比打包方式本身更重要：

| 方式 | 延迟 |
|---|---|
| `.venv/bin/atm` 直调 / `uv tool install` 后的 `atm` | **55ms** |
| `atm.pyz`（zipapp） | 76ms |
| `uv run atm` | 92ms |

`uv run` 每次要解析项目环境，多花 ~37ms。`atm.tmux` 会**优先用 PATH 里的 `atm`**，
装过之后浮层自动走最快那条路。

tmux 绑定 —— 一条命令搞定，**不用自己去编辑 `~/.tmux.conf`**：

```bash
atm install            # 打出要写的内容，问过你才动手。不问别的：可调的值都在 atm config 里，这里只是按配置应用
atm install --print    # 只想看会写什么，什么都不改
atm install -y         # 不问直接装
atm install --no-persist   # 只装键位，不装 tmux-resurrect / tmux-continuum
atm uninstall          # 干净移除（键位块 + 持久化块；~/.tmux/plugins 里的插件不动）
```

它做的事：

- 往 `~/.tmux.conf` 里写一个 **marker 包起来的块**（幂等：装几次都只有一块；
  换键位重装会替换掉旧的，不会并存）
- 改之前**自动备份**成 `~/.tmux.conf.bak-atm-<时间戳>`
- **对正在运行的 tmux server 立即生效** —— 不用 reload，装完直接按 `prefix + a`
- `atm uninstall` 只删 marker 之间的内容，**你自己写的配置一个字都不动**

写进去的就是两行普通 tmux 配置，你随时能自己改：

```tmux
# >>> atm (ai-terminal-manager) >>>
bind-key a display-popup -E -w 80% -h 70% 'atm pick'
bind-key A display-popup -E -w 80% -h 70% 'atm pick --here'
# <<< atm <<<
```

键位和尺寸在 `atm config` 的 `keys.*`；`atm install --key s --width 90%` 是快捷写法，会先记进 config 再装。

> 刻意写成 `bind-key` 行而不是 `run-shell /abs/path/atm.tmux`：后者把用户的 tmux 配置
> **钉死在源码目录的绝对路径上**，`src/atm/` 一搬走就悄悄失效。
> `atm.tmux` 仍保留给 tpm 用户（`set -g @plugin '<app 目录>'`）。

立即生效那一步用的是直接下 `bind-key` 命令，**不是 `source-file ~/.tmux.conf`** ——
后者会把整份配置重新执行一遍，用户配置里若有带副作用的行会被重复触发。

> 浮层管「查历史、投一次」。**常驻左侧 pane** 是 2026-09-02 加的第二个维度（下一节），
> 两者并存：`prefix + a` 浮层，`prefix + b` 侧栏。

## 常驻侧栏：切换正在跑的进程（2026-09-02）

`atm pick` 管的是**历史**（磁盘上的对话 → `--resume`）。侧栏管的是**正在跑的格子**：
它们已经在 tmux 里了，只是不在当前窗口。所以核心手势不是 `send-keys` 而是 **`swap-pane`** ——
进程不断，只是换个位置。

```
┌────────┬──────────────────────────┐
│ › _    │                          │
│ ── 运行中 3                       │
│ ✳ atm        ←   （主格）          │      主格 = 侧栏拿到焦点前你在看的那格
│ ✳ sample-project     bg   （在后台窗口）    │      选它 → swap-pane 换进主格，主格去 bg
│ uv  control-c…                    │
│ ── 历史 213                       │
│ 2h CC 帮我把索引层的缓存加上       │      选它 → 新 window 里 resume，再换进主格
└────────┴──────────────────────────┘
```

- `prefix + b`：**一个键三种含义** —— 没开就在当前 window 最左边开一个通高 32 列的侧栏；
  开了就切过去；焦点已经在侧栏上就收起（kill 那个 pane，主区自动占满）。
- 换位时**被换出去的旧格子怎么办**：里面跑着东西（claude / vim…）→ 收进后台，侧栏里还能选回来；
  只是个**空闲 shell** → 直接关掉，不留在后台（否则每换一次 `bg` 里就多一个空 bash，实机踩到）。
  命令行 `atm swap --keep` 强制留、`--discard` 强制关（后者会连跑着的进程一起杀，侧栏里不提供）。
- `prefix + B`：把当前格子收进后台窗口 `bg`（进程继续跑，侧栏里还能选回来）。
- 侧栏里：打字模糊搜索（同时过滤运行中和历史），`⏎` 换进主格，**`^T` 选格**（列出当前窗口的格子，
  编号 = `prefix + q` 屏幕上标的数字，按数字或回车指定换进哪格；历史会话同样适用），
  `^X` 把选中的格子收进 `bg`，`^D` 删除或归档选中的历史会话（需二次确认，不作用于运行中的格子），`Tab` 切来源，`^R` 重建索引，`^C` 退出。
- 列表每秒刷一次 `list-panes`，AI 格子优先显示后台同步的 `@atm_title`，其次用 pane 原生标题（Claude Code 自己会设为 `✳ <任务名>`）。不发 OSC 标题的 CLI（如 `agy` 或部分自定义 harness）若仍留着宿主机名占位，侧栏和边框会自动回退成 `<命令>  <目录名>`；`atm health --watch` 还会持续同步 `agy` 的实时会话名（含裸启动、`/rename` 与 `/resume`）及命令行按 ID 恢复的会话标题。

不进 TUI 的等价命令（脚本 / 键位里用）：

```bash
atm sidebar --toggle --pane '#{pane_id}'   # 键位绑定里就是这一条；run-shell 里 $TMUX_PANE 不可靠，必须传
atm swap %7                                # 在哪格里跑就把 %7 换进哪格；从侧栏里跑则换进主格
atm swap %7 --into %3                      # 指定换进 %3
atm park [%7]                              # 收进 bg（默认当前 pane）
atm prune [-n]                             # 关掉 bg 里空闲的 shell 格子（-n 只看不关）
atm cleanup [--archive|--delete] [-n] [-y] # 预览 / 归档 / 删除文件型一次性会话（默认仅预览；--delete 默认保护最近 7d）
atm delete <id...> [--archive] [-n] [-y]   # 手动删除/归档指定文件型会话（别名 atm rm；支持常规与已命名会话，绝不碰共享 SQLite 库）
```

几条实测过的边界（tmux 3.6，`research/experiments/2026-09-02-sidebar-swap/`，22 项全过）：
`swap-pane` 跨 window / 跨 session 都行；`split-window -f` 才是通高（不带 -f 只切当前 pane 的高度）；
单 pane 窗口 `break-pane` 不报错、只是把窗口改名成 `bg`，所以 `park` 对独占窗口的 pane 直接拒绝。
`new-window` 默认把你的视图切到新窗口 —— 侧栏从历史恢复时必须 `-d` 后台开再 swap，
否则你会被带到新窗口里、看到的是被换出去的旧主格，像「弹出了一个全新会话」（实机踩过，已修）。

## 格子健康：哪格在卡（2026-09-18）

起因：用户反馈「有些窗口会因为执行一些命令而卡死」，希望有提醒或统计。卡死的样子是进程活着、不出字、
Ctrl-C 没反应，atm 原来什么都不说（`doctor` 只报 slice 的累计 high 事件，不知道是哪格、什么时候）。

**每格一个 cgroup**：tmux 在 systemd 下给每个 pane 建一个 `app.slice/tmux-spawn-<uuid>.scope`；atm 投递的会话
被 `systemd-run` 挪进 `atm.slice/atm-ai.slice/run-*.scope`。从 `#{pane_pid}` 出发把整棵进程树走一遍，收集它们的
cgroup，就得到「这一格」的全部 cgroup。实测 3 格一次采样约 2ms。

判定（`src/atm/health.py`，阈值都是常量）：

| 标记 | 条件 | 说明 |
|---|---|---|
| `⚠卡D` | 同一进程**连续两次**采样都在 D 状态 | 一瞬间的 D（读盘）很正常，不报；报的时候带 `wchan` |
| `⚠回收` | 这一格的 cgroup 或任一祖先，`memory.events.local` 的 high 每秒涨 ≥ 20 | 见下面的实测 |
| `⚠超限` | 某一层 `memory.current > memory.high` | 实际很少触发：回收会把 current 压回 high 附近 |
| `⚠内存` | memory PSI some avg10 ≥ 10% | |
| `⚠IO` | io PSI some ≥ 40% 或 full ≥ 20% | 编译 / git 就能冲到二三十，所以线放宽 |
| `⚠CPU` | cpu PSI some ≥ 60% | |

**为什么不能只看 PSI**（`research/experiments/2026-09-18-pane-health/`）：同一段反复摸 200M 内存的 python，
不限制时 560 轮/秒，放进 `MemoryHigh=64M` 的 scope 里 0.88 轮/秒（慢约 640 倍）。这时 memory PSI some 只有
1.2%、io 8.7%，但 5 秒里 stime 涨了 135 tick（100/s）——CPU 全耗在内核回收上，是在「干活」不是在「等」，
PSI 不算。能看出来的是 `memory.events.local` 的 high：464 次/秒。

**必须读 `.local`**：`memory.events` 是层级累计的，子 scope 撞自己的限制也记到每一层祖先头上。实测同一时刻
父层 `app.slice` 的 `memory.events` high 也是 464/s，`.local` 是 0。第一版读的是 `memory.events`，结果同一个
`user@` 下所有格子都被标成「回收」。老内核（< 5.7）没有 `.local` 时只对格子自己那层退回 `memory.events`。

**提醒与统计**：每 3 秒采一次，某格进入问题状态时提醒一次（不重复），并往
`$XDG_STATE_HOME/atm/health.jsonl` 写 `started` / `ended`（带时长、原因、读数），超过 1MB 轮转一代。
用 `health.lock` 的 `flock` 选出唯一的记录员（盯梢进程或某个侧栏），别的只画标记。

**后台盯梢进程（0.11.1）**：0.11.0 只在侧栏里采样，而用户并不常开侧栏——真机上卡了也没提示，统计文件
一次都没写过。现在 `atm install` 在键位块末尾加 `run-shell -b '<atm> health --watch'`，tmux server 起来就拉起它，
`install` 对正在跑的 server 也立刻 `run-shell -b` 一次。几个实测过的点（隔离 socket，`-f /dev/null`）：

- 不在任何 pane 里的进程直接 `display-message` 会报 `no current client`，提示丢了——所以先 `list-clients`
  再逐个 `display-message -c`。
- 重复 source 配置 / 重复 install 会起多份：`watch.lock` 拿不到的直接退出，实测连起两次只剩一个 python 进程。
- `run-shell -b` 起的进程不随 server 退出：`list-panes` 连续失败 3 次就自己退，实测 kill-server 后 10 秒内没了。
- 静默运行：`run-shell -b` 的进程一输出，tmux 就会把输出弹到当前格子上。
- `atm update` 换掉代码后，盯梢进程发现 `health.py` 的 mtime 变了就 `execv` 成新版本（锁 fd 默认不继承，
  exec 后自动释放、新进程重新拿）。
- 盯梢进程每轮把各格的状态写进 pane 选项 `@atm_health`（带 tmux 样式，只写变了的），同时通过 `titles.py`（纯 `/proc` + 会话数据，不依赖 tmux）解析各 AI 格子的实时标题写入 `@atm_title`：对 `agy` 扫 `/proc/<pid>/fd/*` 定位打开的 `presence/<conversation_id>.lock` 并权威同步 `pane_title`（可覆盖前一个 CLI 残留的旧标题，跟踪 `/rename` / `/resume`）；对命令行带恢复 ID 的其他内置 CLI 仅在 pane 仍为空/宿主机占位/自管标题时补标题，绝不覆盖 Claude / Pi 的原生标题；切回普通 shell 时清空 `@atm_title`。

**格子状态栏（0.12.0，`prefix + m`）与常驻标题栏（`tmux.pane-titles`）**：两者共用同一份 `pane-border-format`：
`#{?pane_active,#[reverse],}#{pane_index}#[default]#{?#{@atm_title}, #{=/40/…:@atm_title},}#[align=right]#{@atm_health} `。
未运行 AI 会话的普通格子 `@atm_title` 为空，顶边只显示编号而不展示宿主机名或残留窗格名；运行中的 AI 格子（`agy` 实时会话名、按 ID 恢复的 CLI、以及 Claude / Pi 的原生 OSC 标题）都会同步到 `@atm_title`。
`atm config tmux.pane-titles top`（或 `bottom` / `off`，旧布尔 `true` 等同 `top`、`false` 等同 `off`）会把对应方向的 `pane-border-status` 与带引号的 `pane-border-format` 写进 `~/.tmux.conf` 的 `tmux.*` 块、对运行中的 server 立即生效，并立刻做一次标题发布不等 watcher 下一轮；`atm health --toggle-border`（`prefix + m`）保持原值保存/还原行为（原值先存进 `@atm_border_prev_status` / `@atm_border_prev_format`，再按一次原样还回去）。
选项值里的 `#[fg=red,bold]` 在边框格式里照样生效（隔离 socket 实测，终端输出里是 `ESC[31mESC[1m⚠回收`）。
没读到 cgroup 的格子不显示任何东西——不知道就不说健康。tmux 做不了半透明，所以不做浮层：浮层（popup）
打开时会抢走输入，而边框行不挡任何东西、跟着格子走。默认键 `m` 顶掉的是 tmux 自带的 `select-pane -m`
（标记格子）；只绑小写，`M`（清除标记）不动——为此换键时的解绑改成只解块里原样写着的键，原来会连大写一起解。

- `atm update` 不重写 `~/.tmux.conf`，从 0.11.0 升上来的块里还没有这一行：`update` 和 `doctor` 发现
  「块里没有 / 进程没在跑（`watch.lock` 没人拿）」时提示跑 `atm install -y`。
`atm health` 按格子名（不是 pane id——重启就变）汇总最近 N 天：次数、合计、最长、最近一次。
一次性体检（`atm health` / `doctor`）采两次样、隔 1 秒，才分得出 D 是不是持续的、算得出回收速率。

## 用

```bash
atm pick                     # 主命令：交互选会话 → 选目标 pane → 投递
atm pick --here              # 只看当前目录（含子目录）的会话
atm pick --split             # 跳过选目标，直接分一个新 pane 投进去
atm pick --print             # 只打印命令，不投递

atm install                  # 装 tmux 键位绑定（幂等、自动备份、立即生效）
atm sidebar --toggle         # 开/切/收常驻侧栏（键位 prefix + b）
atm swap %7 [--into %3]      # 把 %7 换进当前格子（或指定的格子）
atm park                     # 把当前格子收进后台窗口 bg
atm uninstall                # 干净移除

atm list -n 20               # 列最近 20 条
atm list --source codex      # 只看 Codex（还有 claude / pi / gemini / opencode / agy / grok / mcode / kimi / omp / copilot / codebuddy / rovo）
atm list --json              # 结构化输出，喂给别的脚本

atm resume <id前缀>          # 不进 TUI，按 id 直接投
atm panes                    # 列出所有 tmux pane 及其忙闲状态
atm index --rebuild          # 清缓存全量重建
atm restore                  # 重启之后：把上次的会话填回恢复出来的空格子
atm doctor                   # 体检
```

选择器里：`↑↓` / `Ctrl-N` `Ctrl-P` 移动，直接打字模糊搜索，
`Tab` 在 全部 / Claude / Codex / Pi / Gemini / opencode / agy / Grok / MCode / Kimi / OMP / Copilot / CodeBuddy / Rovo 之间循环，`Enter` 选中，`Esc` 取消。
`F1` / `?`（搜索框为空时）弹出完整键位表 —— 选会话、选目标、侧栏、`atm config` 四个界面都有，任意键关闭。

**不在 tmux 里也能用** —— 这时 `pick` 自动退化成打印命令：

```bash
eval "$(atm pick --print)"
```



## 重启恢复（`atm restore`）

resurrect 把布局搭回来，格子里是空 shell；这个命令把上次的会话填回去。
数据来源就是 resurrect 已经在写的存档（默认每 10 分钟一次），不另建一份状态。

```bash
atm restore                  # 当前 tmux 会话；先给计划再问
atm restore -t work          # `-t` 收 tmux 的目标写法：`work` 整个会话，`work:1` 只那个 window
atm restore --all            # 存档里所有会话
atm restore --print          # 只看计划
atm restore -y               # 不问直接做
atm restore --no-mem-limit   # 不套 cgroup 闸门（一般别用）
atm restore --save-file PATH # 从指定存档恢复（last 已被重启后的自动存档覆盖时用）
atm restore --boot           # 开机钩子调的那次，见下
```

每一条会落到四种状态之一，`--print` 里都会写明：

| 状态 | 含义 | 会不会投 |
|---|---|---|
| `ready` | 格子在、是空 shell、会话记录还在 | 会 |
| `occupied` | 格子里在跑东西 | **不会**，这是这条命令唯一的硬不变量 |
| `no-pane` | 布局里已经没有这一格 | 不会 |
| `no-session` | 按 id 和会话名都查不到（文件被删了，或 `-r` 后面只是个搜索词） | 不会 |
| `ambiguous` | 同名会话不止一条，列出候选让人用 `atm resume <id>` 挑 | 不会 |
| `unclear` | 恢复参数后面还跟着别的词，存档丢了引号，分不清会话名到哪为止 | 不会 |

投递是串行的，走 `dispatch.py` 的正常路径，所以每条都套 cgroup 闸门、都做 cwd 存在性检查和体积警告，
并且 `focus=False` —— 恢复完光标还留在你原来那格。

### 存档格式（逆向观察）

resurrect 的存档是制表符分隔的行，`pane` 行长这样（本机 3.4 实测语料）：

```
pane  main  1  1  :*  1  ✳ github  :/home/sean  1  claude  :/home/…/claude --resume <uuid>
 0     1    2  3   4  5      6           7      8     9                  10
```

atm 只用其中 5 列：会话名（1）、window（2）、pane（5）、标题（6）、cwd（7）、完整命令行（10）。
会话从第 10 列反查 `harnesses.RESUME_PROGRAMS`（经 `dispatch.RESUME_PROGRAMS` 暴露）得到 —— 各家的恢复参数不一样
（`--resume` / `resume` / `--session` / `--conversation`），反查而不是写死，加新来源时这里不用改。

第 10 列是**用户实际敲的**命令行，所以两件事都得认：

- **短写法与别名**：claude / gemini 的 `-r`、opencode 的 `-s`、agy 的 `-r` 与 `--resume`（集中登记在 `harnesses.SHORT_RESUME_FLAGS` / `EXTRA_RESUME_FLAGS`，均来自各家 `--help` 实测；`agy -c` / `--continue` 不接会话 ID，刻意忽略）。
- **会话名**：参数后面不一定是 id，常常是 `/rename` 或 `claude -n` 起的名字。规划时先按 id 查索引（来源必须一致），
  查不到再按会话名查：只在**同一来源、同一个 cwd** 里找（`claude -r <名字>` 自己就只找当前项目目录）。
  **只有参数后面就这一个词**时才拿它当名字，而且比的是会话文件里**最后一次**改名的**原文**（不经清洗截断）。
  存档里的命令行丢了参数边界（引号没了、连续空格被合并）：`claude -r my project` 可能是名字 `my` 加 prompt，
  也可能是名字 `my project`；`claude -r github --verbose` 里的 `--verbose` 也可能是名字的一部分。
  分不清就报 `unclear`，不配。索引里的 `name` 是清洗过的（截到 40 列、去掉 `#` 前缀等），只用来显示。
  **不用索引里的名字认身份**：索引只读会话文件的头尾，中间的改名看不见，名字可能过期 —— 过期的旧名会把
  已经改走名字的会话认成它，也会漏掉改成这个名字的会话、让同名冲突看上去唯一。所以同一来源、同一 cwd 的会话
  都整份重扫，拿各自最后一次改名去比（`restore.latest_raw_name`，同一次规划里每个文件最多扫一遍）。
  逐行预过滤只跳过「既没有原样的 `"custom-title"` 也没有 `\u` 转义」的行：JSON 里这几个字母只可能这两种写法，
  所以不会漏掉真正的改名记录。
  认出一条就会直接投递（开机模式没人确认），所以宁可认不出，不能认错。
  名字也查不到（比如 `claude -r` 后面只是个搜索词）报 `no-session`；**同名不止一条报 `ambiguous`**，
  把候选 id 列出来让人用 `atm resume <id>` 挑。不按更新时间替用户选：那比的是**现在**的时间，
  存档之后才动过的另一个同名会话会被错选。
- 遇到 `--` 停止扫描（之后是位置参数）；`--resume=<值>` 也认。

这两条是 2026-09-15 补的：真机上的 claude 格子是 `claude -r <名字>`（外加一个没带恢复参数的 `claude agents`），
而 atm 此前只认 `--resume <id>`，
每份存档都解析出 0 条 —— 用户第三次重启后恢复不出来。`atm doctor` 现在会对比「存档里跑 AI CLI 的格子数」
和「认得出的条数」，对不上就报 ❌，不再只报一个存档时间让人以为一切正常。

**标题为空的行是另一种结构。** 空标题那列没了，程序名后面多出一列 pid，总列数还是 11：
`… 5:pane  6::cwd  7:active  8:程序  9:pid  10::命令行`。没有标题的空 shell 格子平时就是这样；
server 退出途中写的存档里连 claude 格子也是这种结构（推测是进程正在退、标题已被清空，未单独验证）。
解析按整组结构认这两种（再加上第 10 列必须以 `:` 开头），别的结构跳过；
`count_ai_panes` 同时看命令行列和程序列，命令行丢了的格子也算进 doctor 的计数。

**`last` 会被覆盖。** 重启后格子还空着时，下一次自动存档就把 `last` 换成了一份没有 AI 会话的存档。
`atm restore` 读到 0 条时会去目录里找最新一份解析得出会话的历史存档，提示用
`atm restore --save-file <那份>` 恢复 —— 只提示不自动换，哪份对应想要的那一刻只有用户知道。
开机恢复读的也是 `last`：钩子在 resurrect 刚恢复完就跑，正常情况下读到的就是它刚用过的那份
（没有额外固定文件；两者之间恰好插进一次自动存档的话会读到新的那份）。`--boot` 不接受 `--save-file`。
开机模式把整份计划写进 `restore.log`，同名认不准的候选也在里面。

按仓库硬规则第 4 条，解析全程「认不出就跳过这一行」：列数变了、字段错位了，最坏只是少恢复几条。

### 开机自动恢复（`restore.on-boot`，默认关）

打开后 `atm install` 往持久化块里写一行：

```
set -g @resurrect-hook-post-restore-all '<atm 的绝对路径> restore --boot'
```

挂在 resurrect 的 post-restore-all 钩子上，而**不是** `@resurrect-processes`：后者是 2026-08-12
冻死机器的那条路（四个会话同时拉起，吃掉 87% 内存）。走 atm 自己的路径才有串行、cgroup 闸门、
「格子里在跑东西就跳过」。

**钩子有自己的一对 marker，放文件最前面，和持久化块无关：**

```tmux
# >>> atm restore (atm config restore.on-boot) >>>
set -g @resurrect-hook-post-restore-all '<atm 的绝对路径> restore --boot'
# <<< atm restore <<<
```

这个独立性是 2026-09-12 换过来的，起因是一次真机故障。原来钩子写在**持久化块**里，而那个块在
`persist.py` 检测到块外有 `@plugin` / `plugins/tpm/tpm` 时**整块不写**（不动用户自己的内容）——
于是钩子跟着一起不写，配置里 `restore.on-boot = true` 在那些机器上永远不生效。

第一版（v0.10.2）的修法是「把这件事报出来」：给出要手工粘的那一行。但那只是让坏状态**可见**，
坏状态本身还在 —— 一个 `restore.*` 的配置项，生死被「tpm 归谁管」决定。v0.10.3 改成让它不可能出现。

能独立出来的依据：resurrect 读这个选项的时机是**恢复真正发生时**（`helpers.sh` 的 `execute_hook`
里才 `get_tmux_option`），不是配置加载时。所以它和 `run '…/tpm'` 没有先后要求；块放最前面，
顺带把「万一有要求」也满足了。

口径和 `tmuxopts.py` 那块一致：

| 动作 | 行为 |
|---|---|
| `restore.on-boot true` | 写块（最前面）+ 对活着的 server `set -g` 立即生效 |
| `restore.on-boot false` | 整块删掉 + 对活着的 server `set -gu` 撤掉 |
| 重复应用 | 内容没变就不写不备份 |
| `atm uninstall` | 只删这一块；不对活着的 server 撤销（用户可能自己也设了同名选项） |

`atm doctor` 仍然去运行中的 server 上查 `@resurrect-hook-post-restore-all` 在不在 —— 从「唯一的提示」
降级成一道校验，能抓到手工改坏或被别的配置盖掉的情况。

`atm install` 结尾会报开机恢复的当前状态。它是 `atm config` 里的**值**，install 不替用户决定开关
（`AGENTS.md`：install = ACTIONS only），但装完不提一句就等于没人知道有这个开关。

`--boot` 那次在动手前过一道闸门，任何一条不过就只写日志、不恢复：

| 检查 | 拒绝的理由 |
|---|---|
| `restore.on-boot` 是否为 true | 没开 |
| `dispatch.memory_limits_available()` | 拿不到 cgroup，批量恢复没有兜底 |
| 上次的 `~/.local/state/atm/boot-restore.json` 是否 `done >= planned` | 上次没跑完 = 被杀了。这条专门打断「恢复 → 冻死 → 重启 → 再恢复」的循环 |
| `MemAvailable >= restore.min-available`（默认 `4G`） | 内存已经紧张 |

状态文件在投递前写入 `planned`，每投完一条（**包括失败的**）更新一次 `done` ——
它记的是「走到哪了」，不是「成功了几条」；否则一条坏会话会让下次开机永远拒绝。
`restore.min-available` 在每条投递之前都重查一次，所以开机恢复会自然退化成
「填到内存吃紧为止」而不是硬填完；中途停手时会把 `done` 补齐到 `planned`，
免得「我主动停的」被下次当成「被杀了」。

开机时没有终端，所以全过程追加进 `~/.local/state/atm/restore.log`（`XDG_STATE_HOME` 生效），
`atm doctor` 里也有一行当前状态。`--boot` 的退出码**永远是 0**：它是 tmux 钩子里的后台动作，
让 resurrect 看见非零没有任何好处。

**为什么不查 journal 里的 OOM 记录。** 普通用户不在 `adm` / `systemd-journal` 组时，
`journalctl` 只看得到自己的日志，内核的 `oom-kill` 是系统消息，查出来永远是「没有」——
一个只会返回「一切正常」的检查比没有检查更糟。同理 `systemctl --user show tmux.service -p Result`
只在同一次开机内有意义：user manager 每次登录重建，跨重启读到的是新一轮的结果。


## 升级

```bash
atm update            # 识别安装方式后跑对应命令：uv tool upgrade / pipx upgrade / pip install -U
atm update --check    # 只比对版本，不动；--json 机器可读
atm --version
```

识别依据是 `sys.executable` 的路径（`…/uv/tools/…`、`…/pipx/venvs/…`）和 PEP 610 的 `direct_url.json`
（git 装的跟 main 最新 commit，PyPI 装的跟最新发行版；editable 装的只提示 `git pull`，不代劳）。
**不要**对 uv tool 装的 atm 用 `pip install -U`：那会装进另一个解释器，PATH 上的 `atm` 还是旧的；
而且 PyPI 上的 `atm` 是别人的包，本项目叫 `ai-terminal-manager`。

**镜像滞后**：`atm update` 问的是 PyPI 本尊，但 `uv tool upgrade` 走的是你配的索引镜像（阿里云 / 清华等），
镜像同步有几分钟到一小时延迟。实测发版后立刻 `atm update` 会出现「PyPI 已有 0.6.0、升级命令却 Nothing to upgrade」。
于是升级命令跑完 atm 会再查一次版本：没升上去而 PyPI 确有新版，就提示并（确认后）改用
`uv tool install --reinstall --default-index https://pypi.org/simple ai-terminal-manager` 直连 PyPI 再装一次。
git 装的不经过索引，没有这个问题。

## 界面语言

CLI 的输出、`--help`、TUI 提示、报错都有中 / 英 / 日三语。选择顺序：`ATM_LANG`（`zh` / `en` / `ja`）> `LC_ALL` > `LC_MESSAGES` > `LANG` > `locale.getlocale()`；`C` / `POSIX` 或认不出的语言 → 英文。
`atm config` 编辑器右侧面板最后一行会告诉你当前界面语言和它来自哪个变量（`ATM_LANG` / `LC_ALL` / `LC_MESSAGES` / `LANG` / `locale` / `default`）。
`--json` 的字段名与语言无关；`-v` 日志不翻译。源码里的消息是中文原文，翻译表在 `src/atm/i18n_catalog.py`，测试保证每条消息都有两种翻译且占位符一致——漏翻的会原样显示中文，不会崩。

## 日志与诊断

```bash
atm -v list        # INFO：概要（比如「机器拿不到 cgroup，本次不套闸门」）
atm -vv list       # DEBUG：逐文件解析失败原因、每条 tmux 命令
ATM_DEBUG=1 atm …  # 等于 -vv，且预期错误也给完整堆栈
atm doctor --json  # 结构化体检；只有配置文件坏了才 exit 1
```

默认输出保持安静：一条脏会话文件不会刷屏。日志全走 stderr，不污染 `--json` 的 stdout。
日志里没有会话正文、标题或完整命令行；atm 不上传任何东西。

## 补全

```bash
eval "$(atm completion bash)"      # ~/.bashrc
eval "$(atm completion zsh)"       # ~/.zshrc（需要 compinit）
atm completion fish > ~/.config/fish/completions/atm.fish
```

补全脚本从 argparse 的定义生成（子命令、每个子命令的选项、`memory.*` 配置键、`--source` 的取值），不会和 `--help` 漂移。

## 内存闸门（默认开）

两层，都是 cgroup：

| 层 | 管什么 | 谁设 |
|---|---|---|
| **单会话** scope | 一个会话（含它拉起的 MCP server / bash 工具等子进程）最多用多少 | `atm config memory.high / memory.max`，默认 auto（按物理内存算）|
| **总量** slice | 所有 atm 启动或投递的会话合计最多用多少 | `atm install` 写 `~/.config/systemd/user/atm-ai.slice`，按物理内存 50% / 65% |

### 三条进闸门的路，一条不进

```bash
atm claude --resume <id>     # 带闸门启动 claude；参数原样透传，包括 --help
atm codex resume <id>        # 同理
atm pi --session <id>
claude                       # 不带 atm 前缀 = 原生，不套任何限制
```

`prefix + a` 投递和侧栏恢复历史走的是同一套参数。**前缀即选择**：atm 不劫持 `claude` 命令本身，
你随时可以裸跑。

### 配置

```bash
atm config                        # 终端里：交互式编辑器（↑↓ 选、Enter 改/切换、r 恢复默认、s 保存、? 帮助；≥90 列时右侧面板说明选中项：格式 / 默认 / 环境变量 / 来源 / 界面语言，窄了退回底部一行）；管道里 / --show：打印当前值和来源
atm config memory.high 4G         # 软上限：超了节流 + 回收，不杀（auto = Max 的 80%）
atm config memory.max 8G          # 硬上限：回收压不住才杀 —— 杀的是整个 scope，会话和它的子命令一起没（auto = 物理内存 35%）
atm config memory.enabled false   # 全关（atm claude 就等于 claude）
atm config --unset memory.high    # 恢复单项默认
atm config --reset                # 全部默认
```

**边界：值进 config，动作留 install。** 保存后，sync.py 按变更更新 tmux / systemd：

| 段 | 键 | 保存后发生什么 |
|---|---|---|
| `[memory]` | `slice-high` / `slice-max` / `swap-max`（默认 `auto` = 软限 `infinity` / 硬限物理内存 65%，`swap-max` 默认 `0`） | atm 写的 `atm-ai.slice` 按新数重写 + `daemon-reload`；你自己写的单元不动 |
| `[keys]` | `conf-path`（空串 = ~/.tmux.conf）/ `pick`（默认 a）/ `sidebar`（默认 b）/ `popup-width`（80%）/ `popup-height`（70%） | 键位块已装的话重写 + 对运行中的 server 重绑，成功后才解绑旧键；没装就提示先 `atm install` |
| `[tmux]` | `mouse` / `focus-events` / `history-limit`（0 = 不写）/ `base-index`（0 或 1）/ `renumber-windows` / `pane-titles`（`off` / `top` / `bottom`，默认 `off`，兼容旧布尔 `true`/`false`：设对应方向的 `pane-border-status` 与仅在 AI 格子 `@atm_title` 非空时显示标题的 `pane-border-format`，普通格子只留编号，并在开启时立即同步一次活格子标题）/ `extended-keys`（默认开，需终端支持）/ `extended-keys-format`（默认 `auto`：3.5+ 且探测成功用 `csi-u`，否则不写；空串不接管；显式 `xterm` / `csi-u` 须运行中的 server 版本 3.5+ 且能力探测成功） | 写进 `~/.tmux.conf` **最前面**的独立 marker 块（你后面写的任何一行都能盖掉它）+ 开启的选项对运行中的 server `set -g`；关闭只撤文件设置，运行中的值不动，变更对新 server 生效。全关时整块删掉 |
| `[harness]` | `commands`（默认空串，逗号分隔的可执行文件名，如 `cursor-agent,aider`；环境变量 `ATM_HARNESS_COMMANDS`） | 允许 `atm <命令> [参数...]` 进同一套 cgroup 内存闸门、在侧栏与 `atm health` 中识别为 AI 进程、并在 `atm doctor` 与 shell 补全里体现；保存前严格校验 ASCII 命令名、去重保序，并拒绝 `atm` 内置子命令名 |
| `[toolchain]` | `mode`（`auto` / `conservative` / `off`，默认 `auto`；环境变量 `ATM_TOOLCHAIN_MODE`） | 启动 `atm <cli>`、投递与 `atm restore` 时按硬件规格 + 实时 `MemAvailable` / `atm-ai.slice` 活跃会话数 / 单会话 `MemoryMax` / 全局 memory PSI 动态注入 `NODE_OPTIONS`、`CARGO_BUILD_JOBS`、`RAYON_NUM_THREADS`、`UV_CONCURRENT_*`、`GOMAXPROCS`、`CMAKE_BUILD_PARALLEL_LEVEL`、`MAVEN_OPTS`、`GRADLE_OPTS`（追加不覆盖已有显式设置；刻意不锁死 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS`）；普通终端可用 `eval "$(atm env)"` 或 `atm env --explain` |
| `[sys-tune]` | `protect`（默认空串，逗号分隔进程名/POSIX ERE 片段，无空格/引号；环境变量 `ATM_SYS_TUNE_PROTECT`） | `atm sys-tune` 生成 `earlyoom` 保护名单时追加的额外进程（默认已自动保护系统底座 + 全部内置/自定义 AI CLI）；`atm sys-tune` 支持 `--dry-run` / `--status` / `--uninstall`（只删带 `# Managed by atm sys-tune` 标记的文件并还原原 `/etc/default/earlyoom`） |

`[tmux]` 除组合键外默认全部「不写」：开了才写 `set -g mouse on`，关了也不写 `off`。组合键 2026-10-18 起默认开（Pi / Claude Code 的 Shift+Enter 需要），所以 `atm install` 会写一个只有 `set -g extended-keys on`（3.5+ 再加 `csi-u` 格式）的块。
`atm uninstall` 一起删键位块、持久化块、tmux 选项块和 atm 写的 slice。

`tmux.extended-keys-format` 独立于布尔开关；默认 `auto`：每次规划时问运行中的 server，
支持（3.5+ 且能读到该选项）就写 `csi-u`，否则不写格式行——没有 server 时也不写，因为
tmux 3.4 的配置文件里出现这一行会启动报错。`auto` 从不阻塞保存，也不要求现场确认。
TOML 键为 `[tmux].extended_keys_format`，环境变量为 `ATM_TMUX_EXTENDED_KEYS_FORMAT`。
空串 = 不接管；显式 `csi-u` / `xterm` 走下面的严格检查。tmux 3.2–3.4 只开 `extended-keys on`；
3.4 的格式查询/设置报 `invalid option`，Pi 支持旧 xterm `modifyOtherKeys`。

显式格式写入前必须通过目标 server 的公开 `display-message -p '#{version}'` 和
`show-options -gv extended-keys-format` 双重验证，不能拿 PATH 客户端 `tmux -V` 替代。
无 server、未知版本、查询失败或不支持时，CLI/编辑器/安装在保存配置或改 tmux 块前拒绝；
`tmuxopts.apply` 在备份/写入前再次探测。撤回格式、reset、卸载和无关字段修改不因旧格式阻塞。
文件写入和 live 设置不是原子事务；探测后 server 仍可能更换/退出。
live set 或读回失败时明确区分已保存的 TOML/tmux 块和未确认的 live 值；
本次请求非空格式生效的命令非零退出，保留文件与备份，不自动回滚或重试。

`atm doctor --json` 的 `tmux.keyOptions` 给出 `serverVersion`、`extendedKeys`、
`extendedKeysFormat`、`formatSupport`（`supported` / `unsupported` / `unknown`）、
`cause`（固定原因枚举）、对应的翻译 `reason` 及 `terminalKeysVerified=false`。
版本只公开 ASCII、无前导零、两段各至多三位及可选小写补丁字母的规范读数；
未识别版本/键值为 null，不将子进程 stderr、fallback stdout 或异常文本带入这些诊断。
显式非空格式 setter / 编辑器确认即使值相同也重新验证并应用读回；
单纯加载、无关修改和未确认该项的编辑器保存不重新激活历史意图。
文本报告也区分三种支持状态。
这不是终端硬件检测：本机真实隔离验证只覆盖 tmux 3.4，3.5+ 能力分支仅由 mock 验证，
不证明 Windows Terminal 的 modified Enter 工作。atm 不改 `terminal-features`/通配能力，
不强制 `always`，也不重启 server 消警告。外层终端、IDE、SSH 要手动验证；
Pi 的 `Ctrl+J` 换行、Windows/WSL 默认 `Ctrl+Q` follow-up 是可用的回退路径。

`tmux_compat.py` 集中维护 tmux 版本解析（完整区分补丁字母如 `3.5a` / `3.6` / `3.6a`，开发版保守记为未知）、特性版本门槛（`display-popup >= 3.2`、`extended-keys >= 3.2`、`extended-keys-format >= 3.5`）与已知上游缺陷（如 `3.6 <= v < 3.7` 开启 `pane-border-status top` 触发 `tmux/tmux#4715` 导致横线鼠标拖不动，另见 `#4823`，而 `bottom` / `off` 正常）。`atm config tmux.*`、`atm install` 与 `atm doctor`（文本及 `--json` 的 `tmux.version` / `tmux.compatibility`）均复用此表给出非阻塞建议性提示（`doctor` 仅命中建议性警告时 `ok` 仍为 `true`、退出码 `0`）。

#### atm 不承诺它写的 tmux 值最终生效

实测（tmux 3.4，本机）有两条路能绕过 atm 写的任何一行，且都和行的位置无关：

- tmux **同时**读 `~/.tmux.conf` 和 `~/.config/tmux/tmux.conf`，**后者在后面**。放两份不同的
  `history-limit`，生效的是 XDG 那份。
- tpm 用 `run-shell -b` 加载插件，那个后台任务在整份配置读完**之后**才跑。实测配置读完时
  `history-limit` 是 1111，2.5 秒后被插件改成了 9999。

所以 atm 不去争「谁最后写」，改为**只说自己验证得到的事**：

- 你在 `atm config` 里开着的选项，如果 `~/.tmux.conf` 里**块外**还有行在设同一个选项，
  保存时会把那些行连**行号**一起列出来，并告诉你「它们在 atm 的块后面，所以它们说了算」。
  要让 atm 的值生效，自己把那些行删掉 —— atm 不会替你改你写的内容。
- 你**关掉**一个选项时，如果文件里还有别的行在设它，会明确说「下次开 tmux 它们还是生效的」，
  而不是让你以为关掉了。这是原来那个会说假话的地方。
- 花括号命令块（`bind-key R { … }`）和 `%if` 里的行只提示、不断言 —— 它们未必在当下生效。
- 报告不是全集：`~/.config/tmux/tmux.conf`、`/etc/tmux.conf` 和 `source-file` 引进来的文件
  atm 都不读，只会告诉你「这些地方我没看」。

配置编辑只保存文件值和你明确修改的项；环境变量覆盖保持临时生效，编辑器修改后仍保留 `← env` 标记。`atm config --reset` 删除 TOML，并按默认值同步 tmux 块和总量限制；这次重置仍使用原安装路径。环境变量在运行时仍有优先权。

`atm install --conf PATH` 把绝对路径记到 `keys.conf-path`（TOML 的 `[keys]` 下写作 `conf_path`；空串表示 `~/.tmux.conf`）。后续配置编辑、安装和卸载沿用它，显式 `--conf` 可覆盖。重置也会清掉路径记录，之后安装或卸载需再次传 `--conf PATH`。直接改路径设置只选择后续编辑的目标，不搬迁现有块。

`atm install --key s` 和 `atm config keys.pick s` 都先写入并绑定新键，成功后才解绑原安装块里的废弃键；写入或重绑失败时保留旧绑定。标记不完整或嵌套时拒绝修改文件。

开启 tmux 选项仍立即生效。关闭选项只撤掉文件中 atm 的设置，运行中的值保持不变；变更对新 tmux server 生效，届时按你自己的配置加载。总量 slice 只支持 `memory.user=true`：系统模式（`memory.user=false`）会明确拒绝安装，请自行配置系统单元。`daemon-reload` 失败会报告「文件已写入，重载失败」及具体原因，不会报成成功。

配置文件 `~/.config/atm/config.toml`（尊重 `$XDG_CONFIG_HOME`）。
**优先级：命令行参数 > 环境变量 > 文件 > 默认**；每个键对应一个环境变量（`memory.high` → `ATM_MEMORY_HIGH`，`memory.swap-max` → `ATM_MEMORY_SWAP_MAX`）。`atm config` 会标出每项的来源，`--json` 给机器读。
未知的键 / 段、`[memory]` 不是表、值格式不对，都是错误而不是静默忽略。
其它可设项：`memory.swap-max`（默认 `0` 禁 swap，防止刷盘拖满 SSD IO）、
`memory.slice`（默认 `atm-ai.slice`）、`memory.user`（systemd-run 是否走 `--user`，一般 true）。

单次覆盖：`atm pick --mem-high 3G --mem-max 6G`、`atm pick --no-mem-limit`。

### 默认值怎么来的（2026-12-07 改为零磁盘颠簸默认策略）

单会话和总量 slice 默认均采用 **`MemoryHigh=infinity` + `MemorySwapMax=0` + 双层 `MemoryMax` 硬限**：

```
单会话：High = infinity（auto），Max = 物理内存 × 35%（下限 4G），SwapMax = 0
总量：  High = infinity（auto），Max = 物理内存 × 65%（下限 2G），SwapMax = 0
```

| 物理内存 | 单会话 High / Max | 总量 slice High / Max |
|---|---|---|
| 8G | `infinity` / `4G`（下限兜住） | `infinity` / `5G` |
| 16G | `infinity` / `6G` | `infinity` / `10G` |
| 48G | `infinity` / `17G` | `infinity` / `31G` |

仍支持手动写死：`atm config memory.high 6G`、`atm config memory.swap-max 512M`。各键独立生效。

#### 为什么不再默认设有限的 `MemoryHigh` 和非零 `MemorySwapMax`

AI CLI（Claude Code / Codex / `agy` 等）的工作集主要是**不可换出的匿名堆**加上数百 MB 的可执行代码页：

- 当系统无 swap（如 WSL `.wslconfig` 设 `swap=0`）或 cgroup `MemorySwapMax=0` 时，匿名堆无法换出。一旦匿名堆跨过有限的 `MemoryHigh`，`MemoryHigh` 永不杀进程、又压不下去，内核只能死循环驱逐程序自身的可执行代码页 → 下一条指令缺页再从磁盘（WSL 的 `ext4.vhdx`）重读 → 再次超限驱逐，导致磁盘读满 100%、系统假死（`[D/RECL/HIGH/MEM/IO]`），反而挡住了 `MemoryMax` 的快速 OOM。
- 即使系统开了 swap 且给 `512M` / `1G` 小配额，一旦写满同样进入代码页颠簸，且 WSL 的 `swap.vhdx` 也在宿主 SSD 上，写 swap 本身就会打满磁盘 IO。
- 改为 `MemoryHigh=infinity` + `MemorySwapMax=0` + 双层 `MemoryMax` 后：日常零节流、零 swap 写盘、零代码页颠簸；遇到临时文件缓存（如大仓库 `git`/`rg`），Linux 在触发 `MemoryMax` OOM 前会先干净回收可丢弃的 page cache；只有真实匿名堆失控时才在 `<1s` 内 OOM 杀掉单个失控会话，保住磁盘、tmux server 与其它会话。

#### 历史教训（2026-09-10）

最早两个数写死成 **High=2G / Max=4G**，依据是 8G 机器上 25 个真实会话的 `memory.peak` 分布
（1G 杀掉 12%、2G 只杀 4%、4G 没有改善，所以「2G 是拐点」）。

**那份分析问的是「设成多少会杀掉多少比例」，答的却是 `MemoryMax` 的问题，却被拿去定了 `MemoryHigh`。**
而 `MemoryHigh` 从来不杀进程 —— 它只节流：超过之后内核在**每次内存分配时同步回收**。
同一批实测里还写着单会话峰值到过 **4.7GB**。把软上限设在实测峰值的不到一半，
结果是任何一个正常干活的长会话都被**永久限流**。

2026-09-10 在一台小内存机器上实测到的现场：

```
scope   current = 2633M      ← 比软上限高出 600M，一直下不来
        memory.high = 2G
        memory.events: high 2276338      ← 227 万次
```

进程活着、不报错、`oom_kill` 是 0，慢到像卡死。48G 内存的机器上不明显（空闲内存多，
回收几乎免费），小内存机器上直接不可用。

#### 现在的分工

| 层 | 职责 | 数值 |
|---|---|---|
| **slice 总量 Max** | 唯一真正「防机器整体死掉」的一层，为系统与 tmux 留出 ~35% 物理内存 | 物理内存 65%（下限 2G） |
| **单会话 Max** | 挑替死鬼：只快速杀掉单个失控会话，不波及整机和其它会话 | 物理内存 35%（下限 4G） |
| **High & SwapMax** | 默认 `infinity` / `0`，彻底消除无谓的代码页颠簸与 swap 刷盘 | 默认 `infinity` / `0`（可按需手调） |

单会话 Max 比 slice 总量 Max 小得多是故意的：它不是总量控制，总量归 slice。

**内存增长跟「开多久」无关，跟「干多少活」有关**——一个挂了 22h35m 的会话只用 346MB，
一个 CPU 时间 49 分钟的会话到了 4.7GB。

### 怎么知道自己正在被限流

`MemoryHigh` 生效的样子就是「进程活着、不报错、慢到像卡死」，所以它必须被主动报出来 ——
`atm doctor` 会列出 slice 底下每个 scope 的用量、软上限和 `high` 事件次数：

```
  在跑的会话: 3 个（atm-ai.slice 里）
  节流: run-p207309-i208192.scope 用了 2633M / 软上限 2048M，high 事件 2276338 次
        —— ⚠ 此刻仍在软上限之上，正被同步回收拖慢
  → 立刻解开：systemctl --user set-property <上面那个 scope> MemoryHigh=infinity MemoryMax=infinity
  → 以后不再撞：atm config memory.high auto（或写死一个更大的数）
```

`high` 事件数只增不减，所以「撞过又回落」和「此刻还在上面」是两种不同的报法，不会混为一谈。

**两层都要看。** 小内存机器上先撞上限的往往是**总量**，不是某一个会话 ——
5 个会话各自都在自己的软上限以下，合计却超了 slice 的软上限，这时每一个都在被回收拖慢。
只报单个 scope 会得出「没有会话撞过软上限」，把人往错的方向带（2026-09-10 实测踩过）：

```
  在跑的会话: 5 个（atm-ai.slice 里）
  节流(总量): 合计 4725M / 软上限 4096M，high 事件 91234 次
              —— ⚠ 合计仍在总量软上限之上，slice 里每个会话都在被回收拖慢
  → 总量这一层调大等于放弃「防机器整体死掉」。先考虑少开几个会话；确实要放宽用 atm config memory.slice-high
```

总量那一层给的建议**不是**「调大就完了」：它是唯一防机器整体死掉的一层，
把它放宽等于把 2026-08-12 那条路重新打开。8G 的机器同时开 5 个 AI 会话本来就装不下。

两个查 cgroup 时踩过的坑，都写在 `dispatch.py` 里：

1. **systemd 用 `-` 表示 slice 层级。** `atm-ai.slice` 在 cgroup 里不是
   `user@UID.service/atm-ai.slice`，而是 `user@UID.service/atm.slice/atm-ai.slice` —— 嵌了一层。
   按扁平路径找，明明有三个活着的 scope 也一个都看不到。
2. **`MemoryHigh=infinity` 之后 `memory.high` 读出来是字符串 `max`**，不是数字。
   当成数字解析会炸，而这是**诊断**代码 —— 用户查问题的最后一根绳子，绝不能自己抛。

### 为什么需要

一个持续干活的 claude 会话内存峰值到过 **4.7GB**，四个长会话合计约 8GB——正好是当时 WSL 的上限。
撞上限的后果不是「那个会话变慢」，而是**整个 tmux server 连同所有会话一起死掉**（2026-08-12 11:59 实际发生过）。
套上 cgroup 后，最坏情况从「全丢」变成「丢一个」。

拿不到 cgroup 支持（无 systemd user manager / memory 控制器未 delegate）时**静默降级为不限**，
`atm config` 和 `atm doctor` 会把这件事说出来。

## 实测数字（不是估的）

压测脚本和原始输出在 `../experiments/2026-08-12-index-bench/`：

| 指标 | 实测值 |
|---|---|
| 语料规模 | 213 个会话，1.73 GB（最大单文件 **680 MB**） |
| 冷启动（全量解析） | **198ms**（中位数，5 轮） |
| 热启动（缓存命中） | **5ms**（中位数，5 轮） |
| 冷启动实际读取 | 47 MB / 1.73 GB = **2.7%** |
| 缓存文件 | 137 KB |

能做到只读 2.7% 是因为**标题、cwd、gitBranch 实测都在文件头部**
（Claude 的 `ai-title` 首次出现行号中位数 11），所以每个文件只读头部 256KB / 512KB，
再按 `(mtime_ns, size)` 缓存解析结果。680MB 的文件也只读它的头 256KB。

## 数据来源（逆向观察，不是公开契约）

> ⚠️ 这些格式都是**观察出来的**，CLI 升级随时可能变。
> 解析层对未知 type / 缺字段 / 脏行全部容忍 —— 单条坏数据不会让侧栏挂掉。

**Claude Code** `~/.claude/projects/<cwd 的 / 换成 ->/<sessionId>.jsonl`

- 标题优先级：`type:"ai-title"` → 首条非 `isMeta` 的 user 消息 → `(untitled)`
- 实测覆盖率：`ai-title` 只有 **2%**（2.1.228 的新功能），首条 user 消息 **94%**
- **没有 `type:"summary"` 记录**（抽样 120 个文件的尾部，一条都没有）
- 只扫 `<project>/<sessionId>.jsonl` **一层**。本机 1459 个 jsonl 里只有 127 个是可 resume 的会话，
  其余 1332 个在 `<sessionId>/{subagents,workflows,tool-results}/` 下，是产物不是会话
- **一次性调用识别**：记录里的 `entrypoint` 仅含 `sdk` / `sdk-*`（如 `claude -p` 的 `sdk-cli`、Agent SDK 的 `sdk-ts`/`sdk-py`）且头尾未见交互入口（`cli`/`claude-desktop`/`claude-vscode`）时标为 `one_shot=True`；手动 `/rename` 过或后续被交互式 `--resume` 接手的会话永不沉底
- 恢复：`claude --resume <sessionId>`

**Codex** `~/.codex/sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl`

- 第 1 行 `type:"session_meta"` 带 `session_id` / `cwd` / `git`（`git` 可能是 `null`）以及 `source` / `originator`
- **子代理排除与一次性沉底**：`thread_source == "subagent"` 或 `source` 为 `"subagent"` / `{"subagent": ...}` 以及带 `parent_thread_id` / `forked_from_id` 的子代理直接排除；`source in ("exec", "mcp")` 或 `originator in ("codex_exec", "codex-exec", "codex_mcp_server", "codex-mcp-server")` 的非交互一次性调用标为 `one_shot=True`，在侧栏 / 选择器 / `atm list` 中统一沉底（`--no-oneshot` 或 TUI `^F` 可隐藏，`atm cleanup --archive` 可归档到 `archived_sessions/` 且不丢失 CC Switch 用量统计）
- 标题优先级：老 `session_index.jsonl` 的 `thread_name` → `event_msg`/`user_message`
  → `response_item` role=user → `(untitled)`
- **`~/.codex/session_index.jsonl` 已经不能当会话列表用**（停更于 2026-08-03，只剩 5 条），
  但它那几条 `thread_name` 是人类可读标题，留作标题来源
- `~/.codex/thread_history_1.sqlite` 是**单线程的投影缓存**，不是全局索引，没用它
- 恢复：`codex resume <SESSION_ID>`

**Pi** `~/.pi/agent/sessions/--<cwd 把 '/' 换成 '-'>--/<ts>_<uuid>.jsonl`

> ⚠️ **这一个是按上游文档写的，不是实测**。本机没装 pi，依据是 earendil-works/pi 的
> `packages/coding-agent/docs/session-format.md`（schema `version: 3`）。
> 字段对不上的话 `tests/test_sources.py` 里的 pi 用例会第一个红。

- 第 1 行 `type:"session"` 是 SessionHeader，**只有它带 `cwd`**
- 显示名走独立记录 `type:"session_info"` 的 `name`（`/name` 或 `--name` 产生），可改多次，取最后一条
- 标题取首条 `message` 且 `message.role == "user"` —— pi 的 role 枚举比另外两家宽
  （还有 `toolResult` / `bashExecution` / `compactionSummary` / `branchSummary`），不过滤会让 bash 输出冒充标题
- schema v3 里**没有 git 字段**，所以 pi 的条目不显示分支
- 恢复：`pi --session <id>`

**Gemini CLI** `~/.gemini/tmp/<项目标识>/chats/session-<时间>-<id 前 8 位>.jsonl`

实测语料：gemini-cli 0.58.0，本机 15 个会话文件。

- **两种格式并存**：0.58 之前是单个 JSON 对象（`.json`），之后是追加式 `.jsonl`。上游两种都读，atm 也是
- `.jsonl` 第 1 行是元数据（`sessionId` / `projectHash` / `startTime` / `kind`）；之后**既有**
  `{"$set":{"messages":[…]}}` 批量写入，**也有裸消息记录**直接追加 —— 只认前者会漏掉用户后面所有的话
- 首条 `type:"user"` 是注入的 `<session_context>`（几 KB 的目录树），标题必须跳过它
- `content` 可能是字符串（旧）或 parts 数组 `[{"text":…}]`（新）
- **cwd 不在会话文件里**：目录名是 `~/.gemini/projects.json` 注册表里的可读标识（`/home/sean` → `sean`）。
  按「注册表反查 → `<session_context>` 里的 `Workspace Directories:`」两条路找，都不中就**丢弃该会话** ——
  gemini 的 resume 按项目隔离，cwd 不对根本恢复不了。实测本机 14 条从 Windows 迁来的旧会话正属此类
- `projectHash` 是 cwd 绝对路径的 **sha256**（实测吻合），拿它校验注册表给出的 cwd
- 恢复：`gemini --resume <完整 UUID>` —— `findSession` 是精确比对，不做前缀匹配，
  所以元数据里没有 sessionId 时宁可丢弃，也不从文件名拼一个 8 位 id

**opencode** `~/.local/share/opencode/opencode.db`（SQLite，可用 `OPENCODE_DATA_DIR` 改）

实测语料：opencode 1.18.29，本机真实库。**唯一一个不是「一个会话一个文件」的源。**

- `session` 表直接带 `id` / `directory`（就是 cwd）/ `title` / `time_created` / `time_updated`，
  是六个源里**唯一不用从消息内容里猜标题**的
- `parent_id` 非空 = 子 agent 会话，和 codex 的子会话一样排除
- 标题占位符 `New session - <ISO 时间>` 表示上游还没起名（会话报错/中断），这时才退回去取第一段用户文本
- 时间是**毫秒** epoch；体积由 `part.data` 的长度聚合出来
- 一个库装所有会话，但缓存仍按会话失效：合成路径 `<db>#<session_id>`，指纹用该行的 `time_updated`
- 连接一律 `mode=ro`（硬规则第 1 条：别人的数据只读），库被锁/版本对不上就当这个源不存在
- 恢复：`opencode --session <id>`（TUI）；`opencode run -s <id>` 是非交互那条

**Antigravity CLI (`agy`)** `~/.gemini/antigravity-cli/conversation_summaries.db`（SQLite 主索引 + 按会话拆分的库与转录；可用 `ATM_AGY_DIR` 覆盖根目录）

实测语料：本机真实 `~/.gemini/antigravity-cli/` 目录。来源标记 `AG`。

- 主索引在 `conversation_summaries.db` 的 `conversation_summaries` 表，一律用 `file:<db>?mode=ro` 只读打开，读
  `conversation_id` / `title` / `preview` / `last_modified_time` / `workspace_uris` / `parent_conversation_id` /
  `nesting_depth` / `last_user_input_time`
- **子代理过滤与一次性沉底**：子代理会话同样写进这张表，凡 `parent_conversation_id` 非空或 `nesting_depth > 0` 的行一律排除；若表存在 `last_user_input_step_index` 列且某行 `title` 为空同时 `last_user_input_step_index < 0`（无标题一次性/空调用），标为 `one_shot=True` 在列表中统一沉底
- **cwd 解析**：`workspace_uris` 是 JSON 字符串数组（如 `'["file:///home/user/workdir"]'`，含 `%20` 等百分号编码），
  取首个 `file://` URI 解码成本地路径；拿不到有效 cwd 的行直接丢弃
- **9 位纳秒时间戳与零值陷阱**：`last_modified_time` 形如 `'2026-11-13 04:20:22.902731278+00:00'`（9 位小数纳秒）
  或未初始化零值 `'0001-01-01 00:00:00+00:00'`。用整数运算保留全部 9 位纳秒进 `FileRef.mtime_ns`；若零值/无效则依次回退
  `last_user_input_time`、`conversations/<id>.db` 的 `st_mtime_ns`、`brain/<id>/.system_generated/logs/transcript.jsonl`
  的 `st_mtime_ns`，全无则跳过
- **标题优先级与 `<USER_REQUEST>` 陷阱**：`title` → `preview` → 扫描 `transcript.jsonl` 头部 `type == "USER_INPUT"` 记录
  → `(untitled)`。`transcript.jsonl` 里的用户正文被包在
  `<USER_REQUEST>…</USER_REQUEST>\n<ADDITIONAL_METADATA>…</ADDITIONAL_METADATA>` 里，必须先提取 `<USER_REQUEST>`
  内部正文再走 `is_junk_prompt` / `clean_title`，否则外层 XML 块会被 `strip_wrapper_blocks` 整段剥空
- **缓存粒度与路径碰撞**：合成路径 `<db>#<conversation_id>`，体积优先取 `conversations/<id>.db`（回退 `transcript.jsonl`）。
  由于默认目录位于 `~/.gemini/antigravity-cli/`，且 `ATM_AGY_DIR` 可指向任意目录，`harnesses.source_from_cache_path`（由 `index._cached_source` 调用）必须在匹配 `/.gemini/` 之前先判
  `/.gemini/antigravity-cli/` 与 `/conversation_summaries.db#`，否则 `--source gemini` 会误删 `agy` 缓存
- 恢复：`agy --conversation <id>`（实测 `--resume <id>` 与 `-r <id>` 为同义别名，`atm restore` 均识别；`-c` / `--continue` 只恢复最近一条，不接受会话 ID）。`dispatch` 投递 `agy` 时会补设初始 pane 标题 `AG · <标题>`（失败静默跳过），侧栏也会把默认宿主机名标题回退为 `agy  <目录名>`

**Grok Build (`grok`)** `~/.grok/{sessions,archived_sessions}/**/summary.json`（来源标记 `GB`）

> ⚠️ **依据 CC Switch 逆向整理的 schema 与上游 CLI 文档编写，未经安装有 `grok` 的真机语料验证。**

- 递归扫描 `sessions/` 与 `archived_sessions/` 下的 `summary.json`（同级 `chat_history.jsonl` 参与 mtime 与体积计算）
- 字段：`info.id`、`info.cwd`、`generated_title` → `session_summary`、`last_active_at` → `updated_at` → `created_at`
- 恢复：`grok --resume <id>`

**MiniMax Code (`mcode`)** `~/.minimax/v2/sqlite/runtime-state.sqlite`（SQLite，来源标记 `MC`，依次支持 `MINIMAX_DATA_DIR` / `MAVIS_DATA_DIR`）

> ⚠️ **依据 CC Switch 逆向整理的 SQLite 结构与上游 CLI 文档编写，未经安装有 `mcode` 的真机语料验证。**

- 以 `file:<db>?mode=ro` 只读查询 `local_runtime_sessions`，过滤 `visibility <> 'hidden'`、`archived = 0`、`parent_session_id IS NULL` 以及 `session_kind NOT IN ('peek', 'channel', 'cron')`
- 同样使用 `<db>#<session_id>` 合成 `FileRef` 与 `updated_at_ms` 缓存指纹，体积从消息表聚合（表缺失时静默降级为 0）
- 恢复：`mcode --session <id>`

**Kimi Code (`kimi`)** `~/.kimi-code/sessions/<workspace>/<session_id>/`（来源标记 `KM`，可用 `KIMI_CODE_HOME` 覆盖）

> ⚠️ **依据 CC Switch 逆向整理的会话布局与上游 CLI 文档编写，未经安装有 `kimi` 的真机语料验证。**

- 扫描 `sessions/*/*` 两层目录，要求主代理 `agents/main/wire.jsonl` 与状态文件（`state.json` 或 `session-meta/state.json`）均存在
- 跳过 `archived == true` 或 `custom.session_kind == "child"`；标题取 `title` → `lastPrompt`，cwd 取 `cwd` → `workDir` → `custom.cwd`
- 恢复：`kimi --session <id>`

**Oh My Pi (`omp`)** `~/.omp/agent/sessions/<project>/*.jsonl`（来源标记 `OM`，复用 Pi schema v3）

> ⚠️ **依据 can1357/oh-my-pi 上游文档与 CC Switch 逆向整理的格式编写，未经安装有 `omp` 的真机语料验证。**

- 支持 `PI_CODING_AGENT_SESSION_DIR`（绝对路径平铺扫描，相对路径拒绝全局扫描且绝不回退默认目录）、`OMP_PROFILE` / `PI_PROFILE`、`PI_CONFIG_DIR`、`PI_CODING_AGENT_DIR` 与 `$XDG_DATA_HOME/omp`
- 除 `session_info` 改名外，额外识别首行定宽标题槽 `{"type":"title","title":...}` 与旧版 `session.title`；`latest_raw_name` 整文件扫描同样覆盖这三者
- 只扫一层 `*/*.jsonl`，跳过同名产物目录里的子代理会话
- 恢复：`omp --resume <id>`（短写法 `-r`，别名 `--session`）

**GitHub Copilot CLI (`copilot`)** `~/.copilot/session-state/<id>/events.jsonl`（来源标记 `CP`，设置 `COPILOT_HOME` 时读 `<COPILOT_HOME>/session-state`）

> ⚠️ **依据 CC Switch 逆向整理的会话布局与上游 CLI 文档编写，未经安装有 `copilot` 的真机语料验证。**

- 同级可选 `workspace.yaml` 存 `id` / `cwd` / `name` / `summary` / `created_at` / `updated_at`（纯标准库解析扁平键值行，零外部依赖）
- 缺失时回退 `events.jsonl` 头部 `session.start` 与首条主代理 `user.message`（跳过带 `parentToolCallId` 的子代理消息），尾部取最新 `timestamp`；`session.start` 显式标出 `interactive: false` 或非交互 `mode` 时标为 `one_shot=True`
- 恢复：`copilot --resume <id>`（`atm restore` 与标题同步同时兼容 `--resume=<id>`）

**CodeBuddy CLI (`codebuddy`)** `~/.codebuddy/projects/<project>/<sessionId>.jsonl`（来源标记 `CB`，设置 `CODEBUDDY_CONFIG_DIR` 时读 `<dir>/projects`）

> ⚠️ **依据 CC Switch 逆向整理的会话布局与上游 CLI 文档编写，未经安装有 `codebuddy` 的真机语料验证。**

- 只扫 `<project>/<sessionId>.jsonl` 一层，排除同名子目录下的 `tool-results/` 等衍生文件
- 标题优先尾部/头部最新 `type:"ai-title"`（`aiTitle`），其次首条非 `providerData.isMeta` 的用户 `message`，队友会话无用户消息时回退首条 `assistant` 消息；无对话内容的纯元信息文件跳过；仅含 `sdk`/`sdk-*` 入口或无用户消息的队友会话标为 `one_shot=True`
- 恢复：`codebuddy --resume <id>`

**Atlassian Rovo CLI (`rovo`)** `~/.rovo/sessions/<UUID>/`（来源标记 `RV`）

- 已用独立版 Rovo CLI 202612.18.1 的隔离会话验证。只扫一层 UUID 目录，不扫描旧版 `~/.rovodev/`。
- 从 `metadata.json` 读原工作目录 `workspace_path` 和标题 `title`，仅在 `is_manual_title` 为真时视为手动命名。
- 需要非空的 `session_context.json`，只取文件大小和修改时间，不读正文。两个文件较新的修改时间用于排序和缓存失效。
- 恢复时先切回工作目录，执行 `rovo run --restore <UUID>`。atm 不删除或归档 Rovo 会话。

**索引与浏览全程只读；仅显式清理 / 手动删除入口允许修改文件型会话。**
- `atm cleanup` 仅面向**文件型一次性会话**，默认预览不改盘，需显式 `--archive`（仅 Codex，移至 `archived_sessions/` 并尽力同步已存在的 `state_5.sqlite`）或 `--delete`（默认保护最近 7 天，绝不触碰常规会话或手动命名会话）。
- `atm delete` / `atm rm <id...>` 及 `pick` / `sidebar` 里的 `^D`（带二次确认，侧栏只作用于历史会话、绝不杀运行中 pane）支持手动永久删除或归档（Codex）用户指定的受支持的**文件型会话**（含常规与已命名会话）。
- 以上所有路径均绝不修改 `opencode` / `agy` / `mcode` 的共享 SQLite 库。

## 安全

投递到 pane 的命令会经过两道处理：

1. **`shlex.quote` 转义** —— cwd 或 id 里有空格 / 引号 / 分号也不会被 shell 拆成两条命令
   （`../experiments/2026-08-12-tmux-e2e/` 里有真实 pane 上的注入验证）
2. **忙闲检测** —— 目标 pane 里跑的不是空闲 shell（比如正跑着另一个 `claude`）时拒绝投递，
   否则命令会变成那个程序的输入。要强投用 `--force`

`send-keys` 用 `-l --`（literal），避免命令里的 `Enter` / `C-c` 之类被当**键名**解释。

## 结构

```
src/atm/
├── model.py        # SessionEntry / FileRef / IndexStats —— 全部 frozen，跨边界不传裸 dict
├── harnesses.py    # 内置 AI CLI 统一注册表（HarnessSpec + 派生视图 + 懒加载适配器，不 import tmux）
├── jsonl.py        # 防御式头部读取（字节上限 + 单行上限 + 脏行跳过）
├── text.py         # 标题清洗、注入包装剥离、CJK 显示宽度
├── sources/
│   ├── claude.py   # ~/.claude/projects 适配器
│   ├── codex.py    # ~/.codex/sessions 适配器
│   ├── pi.py       # ~/.pi/agent/sessions 适配器
│   ├── gemini.py   # ~/.gemini/tmp/*/chats 适配器
│   ├── opencode.py # ~/.local/share/opencode/opencode.db 适配器
│   ├── agy.py      # ~/.gemini/antigravity-cli/conversation_summaries.db 适配器
│   ├── grok.py     # ~/.grok/{sessions,archived_sessions}/**/summary.json 适配器
│   ├── mcode.py    # ~/.minimax/v2/sqlite/runtime-state.sqlite 适配器
│   ├── kimi.py     # ~/.kimi-code/sessions/<ws>/<id> 适配器
│   ├── omp.py      # ~/.omp/agent/sessions 适配器（复用 pi.py 解析工具）
│   ├── copilot.py  # ~/.copilot/session-state/<id> 适配器（stdlib 扁平 YAML）
│   ├── codebuddy.py # ~/.codebuddy/projects/<proj>/<id>.jsonl 适配器
│   └── rovo.py     # ~/.rovo/sessions/<UUID>/ 适配器
├── cache.py        # (mtime_ns, size) 指纹缓存，原子写
├── index.py        # 统一索引 —— 不 import tmux，可整块搬走
├── titles.py       # AI 格子实时标题解析（/proc + 会话元数据）—— 不 import tmux
├── fuzzy.py        # 子序列模糊匹配 + 打分
├── tui.py          # curses 选择器（本机没装 fzf，不能把它当硬依赖）
├── tmux.py         # 只用公开 CLI，绝不碰内部 unix socket
├── dispatch.py     # 组装 resume 命令 + 投递
├── tune.py         # 运行中会话 scope 定位 + cgroup 资源实时热调（不 import tmux）
├── restore.py      # 解析 resurrect 存档 → 恢复计划 + 开机恢复的闸门（2026-09-10）
├── sidebar.py      # 运行态：主格 / swap / park / toggle 的纯规划函数（2026-09-02）
├── sidebar_tui.py  # 常驻侧栏的 curses 循环，每秒刷 pane 列表
└── cli.py          # argparse 入口
```

`index.py` 这一层**在任何后端路线下都能复用**（tmux / 自写 daemon / GUI），
所以它刻意不依赖 `tmux.py`。

## 开发

```bash
uv run pytest                # 240+ 个测试
uv run ruff check . && uv run ruff format --check .
```

一次性的验证脚本放 `../experiments/<yyyy-mm-dd-tag>/`，不进这里。
