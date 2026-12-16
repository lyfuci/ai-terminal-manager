"""atm 命令行入口。

设计原则：**每个子命令在不在 tmux 里都能用**。
不在 tmux 里时 `pick` 退化成打印命令（可以 `eval "$(atm pick --print)"`），
而不是直接报错 —— 研究阶段大量时间是在裸终端里。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import cache as cache_mod
from . import dispatch as dispatch_mod
from . import harnesses as harnesses_mod
from . import index as index_mod
from . import tmux, tmux_compat
from .dispatch import DispatchError, DispatchTarget, TargetKind
from .i18n import _
from .model import SOURCE_TAG, SessionEntry, SessionIndex, Source
from .text import humanize_age, pad_display, strip_control, truncate_display
from .tmux import Pane, SplitDirection

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CANCELLED = 130


LAUNCH_PROGRAMS = harnesses_mod.LAUNCH_PROGRAMS


_VERBOSE_FLAGS = {"-v": 1, "-vv": 2, "--verbose": 1}
_TUNE_DELTA_RE = re.compile(r"^-\d")
_TUNE_VALUE_FLAGS = frozenset({"--pane"})
_TUNE_BOOL_FLAGS = frozenset(
    {"-n", "--dry-run", "--no-auto-max", "--force", "--json", "-h", "--help"}
)


def _normalize_tune_argv(raw: list[str]) -> list[str]:
    """让 `atm tune high -1G` / `atm tune mem -512M --pane %8` 不被 argparse 误当未知短选项。

    仅在 `tune` 子命令后出现形如 `-1G` / `-50%` 的负增量、且未手写 `--` 时，
    把选项提到 `--` 之前、表达式移到 `--` 之后；未知 `--xxx` 仍留前面交给 argparse 报错。
    """
    idx = 0
    while idx < len(raw) and raw[idx] in _VERBOSE_FLAGS:
        idx += 1
    if idx >= len(raw) or raw[idx] != "tune":
        return raw
    tail = raw[idx + 1 :]
    if "--" in tail or not any(_TUNE_DELTA_RE.match(tok) for tok in tail):
        return raw

    flags: list[str] = []
    pos: list[str] = []
    j = 0
    while j < len(tail):
        tok = tail[j]
        if tok in _TUNE_VALUE_FLAGS:
            flags.append(tok)
            if j + 1 < len(tail):
                flags.append(tail[j + 1])
                j += 2
            else:
                j += 1
            continue
        if any(tok.startswith(f"{flag}=") for flag in _TUNE_VALUE_FLAGS) or tok in _TUNE_BOOL_FLAGS:
            flags.append(tok)
            j += 1
            continue
        if tok.startswith("-") and not _TUNE_DELTA_RE.match(tok):
            flags.append(tok)
            j += 1
            continue
        pos.append(tok)
        j += 1

    if not pos:
        return raw
    return [*raw[: idx + 1], *flags, "--", *pos]


def _launch_args(
    argv: Sequence[str], *, extra_programs: Collection[str] | None = None
) -> argparse.Namespace | None:
    """`atm claude …` / `atm <harness> …` 不走 argparse。

    REMAINDER 有个老毛病：第一个位置参数之前的 `--xxx` 仍会被当成 atm 自己的选项解析，
    `atm claude --resume x` 会报 unrecognized arguments。这里在 parse 之前把它截下来，
    程序名后面的每一个字节都原样归目标程序。前面允许带 atm 自己的 -v。
    """
    verbose = 0
    i = 0
    while i < len(argv) and argv[i] in _VERBOSE_FLAGS:
        verbose += _VERBOSE_FLAGS[argv[i]]
        i += 1
    rest = argv[i:]
    if not rest:
        return None
    program = rest[0]
    if program in LAUNCH_PROGRAMS:
        return argparse.Namespace(
            handler=_cmd_launch, program=program, args=list(rest[1:]), verbose=verbose
        )
    if program.startswith("-"):
        return None
    config = _config_mod()
    if program in config.RESERVED_SUBCOMMANDS:
        return None
    if extra_programs is None:
        try:
            configured = config.load().custom_harness_commands()
        except config.ConfigError as exc:
            return argparse.Namespace(handler=_cmd_config_error, error=exc, verbose=verbose)
    else:
        configured = tuple(extra_programs)
    if program in configured:
        return argparse.Namespace(
            handler=_cmd_launch, program=program, args=list(rest[1:]), verbose=verbose
        )
    return None


def _cmd_config_error(args: argparse.Namespace) -> int:
    raise args.error


def _harness_commands() -> tuple[str, ...]:
    """读配置里的自定义 harness 命令；配置损坏时返回空元组，不阻断 help / doctor / watch。"""
    config = _config_mod()
    try:
        return config.load().custom_harness_commands()
    except config.ConfigError:
        return ()


def _setup_logging(verbose: int) -> None:
    """-v → INFO，-vv → DEBUG，ATM_DEBUG=1 → DEBUG。全部走 stderr，不污染 --json 的 stdout。"""
    if os.environ.get("ATM_DEBUG"):
        verbose = max(verbose, 2)
    level = logging.WARNING if verbose == 0 else logging.INFO if verbose == 1 else logging.DEBUG
    logging.basicConfig(
        level=level, stream=sys.stderr, format="atm: %(levelname)s %(name)s: %(message)s"
    )


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = _launch_args(raw)
    if args is None:
        parser = _build_parser()
        args = parser.parse_args(_normalize_tune_argv(raw))
    _setup_logging(getattr(args, "verbose", 0))
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        return EXIT_CANCELLED
    except BrokenPipeError:
        # `atm list | head`：下游先关了管道，不是错。
        # 把 stdout 换成 devnull，免得解释器退出时再报一次。
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EXIT_OK
    except (DispatchError, ValueError, RuntimeError, OSError) as exc:
        # 预期内的失败（参数不合法 / 配置读不了 / tmux 没起 / 文件写不进去）只给一行人话。
        # RuntimeError 覆盖 ConfUnreadable / BackupFailed / TmuxError。要堆栈：ATM_DEBUG=1。
        if os.environ.get("ATM_DEBUG"):
            raise
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR


# ---------------------------------------------------------------- parser


def _tui():
    """延迟 import：curses 只有真正进 TUI 才需要。"""
    from . import tui

    return tui


def _install_mod():
    """延迟 import：只有 install/uninstall 两个子命令用得到。"""
    from . import install

    return install


def _persist_mod():
    from . import persist

    return persist


def _config_mod():
    from . import config

    return config


def _tune_mod():
    from . import tune

    return tune


def _guard_mod():
    from . import guard

    return guard


def _update_mod():
    from . import update

    return update


def _sidebar_mod():
    from . import sidebar

    return sidebar


def _tmuxopts_mod():
    from . import tmuxopts

    return tmuxopts


def _sync_mod():
    from . import sync

    return sync


def _restore_mod():
    from . import restore

    return restore


def _cleanup_mod():
    from . import cleanup

    return cleanup


def _toolchain_mod():
    from . import toolchain

    return toolchain


def _sys_tune_mod():
    from . import sys_tune

    return sys_tune


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atm",
        description=(
            _("AI Terminal Manager — {agents} 的统一会话历史，投到指定 tmux pane").format(
                agents=harnesses_mod.display_names_label()
            )
        ),
    )
    from . import __version__

    parser.add_argument("--version", action="version", version=f"atm {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help=_("多打点过程信息到 stderr（-v 概要，-vv 逐文件/逐条 tmux 命令；ATM_DEBUG=1 同 -vv）"),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_filters(p: argparse.ArgumentParser) -> None:
        p.add_argument("--source", choices=[s.value for s in Source], help=_("只看某个 CLI 的会话"))
        p.add_argument("--cwd", help=_("只看这个目录（含子目录）下的会话"))
        p.add_argument("--here", action="store_true", help=_("等价于 --cwd $PWD"))
        p.add_argument("--no-cache", action="store_true", help=_("强制重新解析，不读缓存"))
        p.add_argument(
            "--all",
            action="store_true",
            help=_("连机器生成的一次性调用也列出来（默认隐藏，如 `Below is a conversation log…`）"),
        )
        oneshot = p.add_mutually_exclusive_group()
        oneshot.add_argument(
            "--no-oneshot",
            action="store_true",
            help=_("隐藏一次性 / 非交互会话（如 codex exec、claude -p）"),
        )
        oneshot.add_argument(
            "--oneshot-only",
            action="store_true",
            help=_("只看一次性 / 非交互会话"),
        )

    p_list = sub.add_parser("list", help=_("列出会话"))
    add_filters(p_list)
    p_list.add_argument("-n", "--limit", type=int, default=30, help=_("最多列几条（默认 30）"))
    p_list.add_argument("--json", action="store_true", help=_("输出 JSON"))
    p_list.set_defaults(handler=_cmd_list)

    p_pick = sub.add_parser("pick", help=_("交互选一条会话并投递（主命令）"))
    add_filters(p_pick)
    p_pick.add_argument("-q", "--query", default="", help=_("预填搜索词"))
    p_pick.add_argument(
        "--group",
        choices=[m.name.lower() for m in _tui().GroupMode],
        default="cwd",
        help=_("列表怎么聚合：cwd(目录，默认) / agent / none(平铺)。TUI 里 Ctrl-G 可循环切换"),
    )
    p_pick.add_argument("--pane", help=_("直接投到这个 pane（跳过选目标那一步）"))
    p_pick.add_argument("--split", action="store_true", help=_("投到新分出来的 pane"))
    p_pick.add_argument("--window", action="store_true", help=_("投到新 window"))
    p_pick.add_argument("--vertical", action="store_true", help=_("--split 时上下分而不是左右分"))
    p_pick.add_argument("--print", action="store_true", help=_("只打印命令，不投递"))
    p_pick.add_argument("--force", action="store_true", help=_("目标 pane 正忙也照投"))
    p_pick.add_argument(
        "--no-mem-limit",
        action="store_true",
        help=_("不给会话套 cgroup 内存闸门（默认套）"),
    )
    p_pick.add_argument("--mem-high", help=_("软上限，超了节流+回收不杀（默认取 atm config）"))
    p_pick.add_argument("--mem-max", help=_("硬上限，回收压不住才杀（默认取 atm config）"))
    p_pick.set_defaults(handler=_cmd_pick)

    p_resume = sub.add_parser("resume", help=_("按 id 直接投递（不进 TUI）"))
    p_resume.add_argument("session_id", help=_("会话 id（可以只写前缀）"))
    target = p_resume.add_mutually_exclusive_group()
    target.add_argument("--pane", help=_("投到这个 pane"))
    target.add_argument("--split", action="store_true", help=_("从当前 pane 分一格出来投"))
    target.add_argument("--window", action="store_true", help=_("新开 window 投"))
    target.add_argument("--print", action="store_true", help=_("只打印命令，不投"))
    p_resume.add_argument(
        "--vertical", action="store_true", help=_("配合 --split：上下分而不是左右分")
    )
    p_resume.add_argument("--force", action="store_true")
    p_resume.add_argument("--no-cache", action="store_true")
    p_resume.add_argument(
        "--no-mem-limit",
        action="store_true",
        help=_("不给会话套 cgroup 内存闸门（默认套）"),
    )
    p_resume.add_argument("--mem-high", help=_("软上限，超了节流+回收不杀（默认取 atm config）"))
    p_resume.add_argument("--mem-max", help=_("硬上限，回收压不住才杀（默认取 atm config）"))
    p_resume.set_defaults(handler=_cmd_resume, source=None, cwd=None, here=False)

    p_restore = sub.add_parser(
        "restore", help=_("把上次的会话填回已恢复出来的空格子（重启之后用）")
    )
    p_restore.add_argument(
        "-t",
        "--target",
        help=_("只恢复这个 tmux 目标：`main` 整个会话，`main:1` 只那个窗口。默认当前会话"),
    )
    p_restore.add_argument(
        "--all", dest="all_sessions", action="store_true", help=_("存档里所有会话都恢复")
    )
    p_restore.add_argument("--print", action="store_true", help=_("只看计划，不动手"))
    p_restore.add_argument("-y", "--yes", action="store_true", help=_("不问直接恢复"))
    p_restore.add_argument(
        "--no-mem-limit", action="store_true", help=_("不给会话套 cgroup 内存闸门（默认套）")
    )
    p_restore.add_argument(
        "--save-file",
        metavar="PATH",
        help=_("从这份 resurrect 存档恢复，而不是 last（重启后的自动存档可能已经覆盖了 last）"),
    )
    p_restore.add_argument(
        "--boot",
        action="store_true",
        help=_("开机模式：resurrect 的钩子调的，先过闸门再全量恢复，过程写进日志"),
    )
    p_restore.set_defaults(handler=_cmd_restore)

    p_index = sub.add_parser("index", help=_("构建/查看索引"))
    p_index.add_argument("--rebuild", action="store_true", help=_("清缓存后全量重建"))
    p_index.add_argument("--json", action="store_true")
    p_index.set_defaults(handler=_cmd_index)

    p_panes = sub.add_parser("panes", help=_("列出 tmux pane"))
    p_panes.add_argument("--json", action="store_true")
    p_panes.set_defaults(handler=_cmd_panes)

    # ---- 常驻侧栏（2026-09-02）：运行中的格子 + 历史，选中就换进主格
    p_sidebar = sub.add_parser("sidebar", help=_("常驻侧栏：列出运行中的格子和历史，选中换进主格"))
    p_sidebar.add_argument(
        "--toggle",
        action="store_true",
        help=_("开/切/收侧栏：没开就在当前 window 最左边开一个；开了就切过去；焦点在侧栏上就收起"),
    )
    p_sidebar.add_argument(
        "--pane", help=_("--toggle 时「当前 pane」是哪个（键位绑定里传 #{pane_id}）")
    )
    p_sidebar.add_argument(
        "--width", type=int, default=_sidebar_mod().SIDEBAR_WIDTH, help=_("侧栏宽度（列）")
    )
    p_sidebar.add_argument(
        "--no-oneshot",
        action="store_true",
        help=_("启动时隐藏底部的「一次性」历史分组（^F 可切换）"),
    )
    p_sidebar.add_argument(
        "--no-mem-limit", action="store_true", help=_("从侧栏恢复历史时不套内存闸门")
    )
    p_sidebar.add_argument("--mem-high", help=_("默认取 atm config"))
    p_sidebar.add_argument("--mem-max", help=_("默认取 atm config"))
    p_sidebar.set_defaults(handler=_cmd_sidebar)

    p_swap = sub.add_parser("swap", help=_("把某个 pane 换进当前 window 的主格（不进 TUI）"))
    p_swap.add_argument("pane_id", help=_("要换进来的 pane，形如 %%7"))
    p_swap.add_argument("--pane", help=_("「当前 pane」是哪个（默认 $TMUX_PANE）"))
    p_swap.add_argument(
        "--into",
        help=_("换进哪一格。默认：从普通格子里跑就是那格自己；从侧栏里跑就是主格（pane_last）"),
    )
    keep = p_swap.add_mutually_exclusive_group()
    keep.add_argument(
        "--discard",
        action="store_true",
        help=_("换完把旧格子关掉（默认只有空闲 shell 才自动关；这个会连跑着的进程一起杀）"),
    )
    keep.add_argument(
        "--keep", action="store_true", help=_("旧格子一律留在后台，空闲 shell 也不关")
    )
    p_swap.set_defaults(handler=_cmd_swap)

    p_park = sub.add_parser("park", help=_("把 pane 收进后台窗口 bg（进程继续跑）"))
    p_park.add_argument("pane_id", nargs="?", help=_("默认收当前 pane（$TMUX_PANE）"))
    p_park.set_defaults(handler=_cmd_park)

    p_prune = sub.add_parser(
        "prune", help=_("关掉后台窗口 bg 里空闲的 shell 格子（跑着东西的不动）")
    )
    p_prune.add_argument("-n", "--dry-run", action="store_true", help=_("只列出来，不关"))
    p_prune.set_defaults(handler=_cmd_prune)

    p_cleanup = sub.add_parser(
        "cleanup",
        help=_(
            "安全归档或清理一次性（one-shot）会话（默认仅预览；Codex 归档不影响 CC Switch 统计）"
        ),
        description=_(
            "atm cleanup                              预览待清理的一次性会话（不动磁盘）\n"
            "atm cleanup --archive                    归档 Codex 一次性会话到 archived_sessions/\n"
            "atm cleanup --delete --older-than 7d     删除超过 7 天的文件型一次性会话\n"
            "atm cleanup --source codex --archive -y  跳过确认直接归档"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_cleanup.add_argument(
        "--source", choices=[s.value for s in Source], help=_("只处理某个 CLI 的会话")
    )
    p_cleanup.add_argument("--cwd", help=_("只看这个目录（含子目录）下的会话"))
    p_cleanup.add_argument("--here", action="store_true", help=_("等价于 --cwd $PWD"))
    p_cleanup.add_argument("--no-cache", action="store_true", help=_("强制重新解析，不读缓存"))
    p_cleanup.add_argument(
        "--all",
        action="store_true",
        help=_("把默认隐藏的机器噪音会话也纳入清理候选"),
    )
    cleanup_action = p_cleanup.add_mutually_exclusive_group()
    cleanup_action.add_argument(
        "--archive",
        action="store_true",
        help=_("归档 Codex 一次性会话到 archived_sessions/（CC Switch 仍计入用量）"),
    )
    cleanup_action.add_argument(
        "--delete",
        action="store_true",
        help=_("删除文件型一次性会话（默认保护最近 7 天，绝不碰共享 SQLite 库）"),
    )
    p_cleanup.add_argument(
        "--older-than",
        metavar="DURATION",
        help=_(
            "只处理早于该时长的会话（如 7d / 24h / 30m / 0；--delete 默认 7d，--archive 默认不限）"
        ),
    )
    p_cleanup.add_argument(
        "-n", "--dry-run", action="store_true", help=_("只预览，不移动也不删除任何文件")
    )
    p_cleanup.add_argument("-y", "--yes", action="store_true", help=_("跳过交互确认直接执行"))
    p_cleanup.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_cleanup.set_defaults(handler=_cmd_cleanup)

    p_delete = sub.add_parser(
        "delete",
        aliases=["rm"],
        help=_("手动删除或归档指定会话（按 id，支持常规与已命名会话，绝不碰共享 SQLite 库）"),
        description=_(
            "atm delete <id...>                       永久删除指定的文件型会话（带交互确认）\n"
            "atm rm <id...> --dry-run                 只预览，不修改任何文件\n"
            "atm delete <id...> --archive             归档 Codex 会话到 archived_sessions/\n"
            "atm rm <id...> --source codex -y         按来源消歧并跳过确认执行"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_delete.add_argument(
        "session_ids",
        nargs="+",
        metavar="SESSION_ID",
        help=_("要删除或归档的会话 id（支持前缀，可传多个）"),
    )
    p_delete.add_argument(
        "--source",
        choices=[s.value for s in Source],
        help=_("限定来源（不同 CLI 有同前缀 id 时用于消歧）"),
    )
    p_delete.add_argument(
        "--archive",
        action="store_true",
        help=_("将 Codex 会话移入 archived_sessions/ 而非永久删除（CC Switch 仍计入用量）"),
    )
    p_delete.add_argument("--no-cache", action="store_true", help=_("强制重新解析，不读缓存"))
    p_delete.add_argument(
        "-n", "--dry-run", action="store_true", help=_("只预览，不移动也不删除任何文件")
    )
    p_delete.add_argument("-y", "--yes", action="store_true", help=_("跳过交互确认直接执行"))
    p_delete.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_delete.set_defaults(handler=_cmd_delete)

    p_health = sub.add_parser(
        "health", help=_("格子健康：哪格正在被拖慢 / 卡住，以及最近卡过几次、多久")
    )
    p_health.add_argument("--all", action="store_true", help=_("正常的格子也列出来"))
    p_health.add_argument("--days", type=float, default=7.0, help=_("统计最近几天的记录（默认 7）"))
    p_health.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_health.add_argument(
        "--watch",
        action="store_true",
        help=_(
            "常驻后台盯着：有格子卡住就在 tmux 状态栏提醒、记进统计（atm install 让 tmux 起它）"
        ),
    )
    p_health.add_argument(
        "--toggle-border",
        action="store_true",
        help=_("开 / 关格子状态栏：每格顶边右侧显示卡没卡（键位 keys.health，默认 prefix + m）"),
    )
    p_health.set_defaults(handler=_cmd_health)

    p_tune = sub.add_parser(
        "tune",
        help=_(
            "热调运行中会话的 cgroup 资源上限（如 atm tune mem +2G / MemoryHigh+1G），"
            "不改 config.toml"
        ),
        description=_(
            "atm tune                     查看当前会话 scope 与各项限额\n"
            "atm tune mem +2G             同时给 MemoryHigh / MemoryMax 各加 2G\n"
            "atm tune high+1G             连写或空格都支持（MemoryHigh+1G / high +1G）\n"
            "atm tune high=12G max=16G    直接设绝对值（infinity 放开上限）\n"
            "atm tune --pane %%8 mem +4G   调整指定 tmux 格子里的会话"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_tune.add_argument(
        "expressions",
        nargs="*",
        help=_("属性调整表达式（如 mem +2G、MemoryHigh+1G、high=12G、cpu=200%%）"),
    )
    p_tune.add_argument("--pane", help=_("调整指定 tmux pane 里的会话（默认当前会话）"))
    p_tune.add_argument(
        "-n", "--dry-run", action="store_true", help=_("只预览变更和 systemctl 命令，不实际执行")
    )
    p_tune.add_argument(
        "--no-auto-max",
        action="store_true",
        help=_("调高 MemoryHigh 超过 MemoryMax 时只提醒，不自动同步抬高 MemoryMax"),
    )
    p_tune.add_argument(
        "--force",
        action="store_true",
        help=_("允许将 MemoryMax 设到低于当前已用内存（可能立刻触发 OOM）"),
    )
    p_tune.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_tune.set_defaults(handler=_cmd_tune)

    p_env = sub.add_parser(
        "env",
        help=_('按硬件规格与当前实时负载输出编译工具链环境变量：eval "$(atm env)"'),
    )
    p_env.add_argument(
        "--shell",
        choices=("bash", "zsh", "fish"),
        default="bash",
        help=_("目标 shell 语法（默认 bash）"),
    )
    p_env.add_argument(
        "--mode",
        choices=("auto", "conservative", "off"),
        help=_("临时覆盖 toolchain.mode（默认沿用 atm config）"),
    )
    p_env.add_argument(
        "--explain",
        action="store_true",
        help=_("以可读方式解释当前负载、有效预算与每个变量的取值理由"),
    )
    p_env.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_env.set_defaults(handler=_cmd_env)

    p_sys_tune = sub.add_parser(
        "sys-tune",
        help=_("一键配置系统层防卡死治理（自适应 zram0 + earlyoom + sysctl，支持预览与回滚）"),
    )
    p_sys_tune.add_argument(
        "-n",
        "--dry-run",
        "--print",
        dest="dry_run",
        action="store_true",
        help=_("只预览规划参数和将写入的文件，不动系统（无需 sudo）"),
    )
    p_sys_tune.add_argument(
        "--status", action="store_true", help=_("只读查看当前 zram / earlyoom / sysctl / PSI 状态")
    )
    p_sys_tune.add_argument(
        "--uninstall", action="store_true", help=_("回滚全部 atm sys-tune 托管的系统配置并还原备份")
    )
    p_sys_tune.add_argument(
        "--stop-zram",
        action="store_true",
        help=_("配合 --uninstall：立即 swapoff 当前 zram0（默认保留到下次重启防冷页倒灌）"),
    )
    p_sys_tune.add_argument("-y", "--yes", action="store_true", help=_("跳过交互确认直接执行"))
    p_sys_tune.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_sys_tune.add_argument(
        "--zram-gib", type=int, help=_("显式指定 zram0 逻辑容量（GiB，默认按 MemTotal 自动缩放）")
    )
    p_sys_tune.add_argument(
        "--zram-alg",
        default="auto",
        help=_("指定 zram 压缩算法（默认 auto：zstd > lz4 > lzo-rle）"),
    )
    p_sys_tune.add_argument(
        "--keep-disk-swap",
        action="store_true",
        help=_("保留现有磁盘 swap 不自动关闭（并自动降级 swappiness 与 earlyoom 参数）"),
    )
    p_sys_tune.add_argument(
        "--protect",
        action="append",
        default=[],
        help=_("额外加入 earlyoom 保护名单的进程名/正则（逗号分隔，可重复指定）"),
    )
    p_sys_tune.add_argument("--no-zram", action="store_true", help=_("跳过 zram0 压缩内存配置"))
    p_sys_tune.add_argument(
        "--no-earlyoom", action="store_true", help=_("跳过 earlyoom 安装与配置")
    )
    p_sys_tune.add_argument("--no-sysctl", action="store_true", help=_("跳过 sysctl 内存调优"))
    p_sys_tune.add_argument("--config-file", type=Path, help=argparse.SUPPRESS)
    p_sys_tune.add_argument("--as-root", action="store_true", help=argparse.SUPPRESS)
    p_sys_tune.set_defaults(handler=_cmd_sys_tune)

    p_doctor = sub.add_parser("doctor", help=_("体检：数据源在不在、tmux 通不通"))
    p_doctor.add_argument("--json", action="store_true", help=_("机器可读输出"))
    p_doctor.set_defaults(handler=_cmd_doctor)

    p_install = sub.add_parser(
        "install",
        help=_("装 tmux 键位绑定，并按 atm config 落地持久化插件 / 总量 slice / tmux 选项"),
    )
    p_install.add_argument("-y", "--yes", action="store_true", help=_("不问直接装"))
    # 这四个不给就用 atm config 里的 keys.*；给了会先记进 config 再装（config 是唯一事实）
    p_install.add_argument("--key", help=_("选择器键（= atm config keys.pick，默认 a）"))
    p_install.add_argument("--sidebar-key", help=_("侧栏开关键（= keys.sidebar，默认 b）"))
    p_install.add_argument("--width", help=_("浮层宽度（= keys.popup-width，默认 80%%）"))
    p_install.add_argument("--height", help=_("浮层高度（= keys.popup-height，默认 70%%）"))
    p_install.add_argument("--print", action="store_true", help=_("只看会写什么，不动文件"))
    p_install.add_argument("--conf", type=Path, help=_("tmux 配置文件路径（默认 ~/.tmux.conf）"))
    p_install.add_argument(
        "--no-persist",
        action="store_true",
        help=_("不装 tmux-resurrect / tmux-continuum（默认一起装，重启后能恢复窗口布局）"),
    )
    p_install.add_argument(
        "--no-slice",
        action="store_true",
        help=_("不写总量闸门的 systemd slice（默认写 ~/.config/systemd/user/atm-ai.slice）"),
    )
    p_install.set_defaults(handler=_cmd_install)

    p_update = sub.add_parser(
        "update", help=_("升级 atm 自己（按安装方式选 uv tool / pipx / pip）")
    )
    p_update.add_argument("--check", action="store_true", help=_("只看有没有新版本，不升级"))
    p_update.add_argument("--json", action="store_true", help=_("配合 --check：机器可读输出"))
    p_update.add_argument("-y", "--yes", action="store_true", help=_("不问直接升"))
    p_update.set_defaults(handler=_cmd_update)

    p_completion = sub.add_parser(
        "completion",
        help=_('打印 shell 补全脚本：eval "$(atm completion bash)"'),
    )
    p_completion.add_argument("shell", choices=("bash", "zsh", "fish"))
    p_completion.set_defaults(handler=_cmd_completion)

    p_config = sub.add_parser(
        "config",
        help=_("查看 / 修改用户配置（内存闸门参数）。不带参数在终端里进交互式编辑器"),
        description=(
            _(
                "atm config                       查看\n"
                "atm config memory.high 4G        设置\n"
                "atm config --unset memory.high   恢复默认\n"
                "atm config --reset               全部恢复默认"
            )
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_config.add_argument("key", nargs="?", help=_("配置项，如 memory.high"))
    p_config.add_argument("value", nargs="?", help=_("新值"))
    p_config.add_argument("--unset", metavar="KEY", help=_("把某项恢复默认"))
    p_config.add_argument("--reset", action="store_true", help=_("全部恢复默认（删掉配置文件）"))
    p_config.add_argument("--path", action="store_true", help=_("只打印配置文件路径"))
    p_config.add_argument("--json", action="store_true", help=_("机器可读：每项的值和来源"))
    p_config.add_argument(
        "--show", action="store_true", help=_("只打印当前配置（不进交互式编辑器）")
    )
    p_config.set_defaults(handler=_cmd_config)

    # `atm claude …` / `atm codex …` / `atm pi …` 及 harness.commands：带闸门启动。
    # 参数原样透传，所以这里不接管 -h —— `atm claude --help` 看到的是 claude 自己的帮助。
    launch_programs = list(LAUNCH_PROGRAMS)
    for program in _harness_commands():
        if program not in launch_programs:
            launch_programs.append(program)
    for program in launch_programs:
        # 只为了出现在 `atm --help` 里；真正的分发在 main() 的 _launch_args 里。
        p_launch = sub.add_parser(
            program,
            add_help=False,
            help=(
                _(
                    "按 atm config 的内存闸门启动 "
                    "{program}（参数原样透传；直接敲 {program} 则不受限）"
                ).format(program=program)
            ),
        )
        p_launch.add_argument("args", nargs=argparse.REMAINDER)
        p_launch.set_defaults(handler=_cmd_launch, program=program)

    p_uninstall = sub.add_parser("uninstall", help=_("从 ~/.tmux.conf 里移除 atm 的绑定"))
    p_uninstall.add_argument("-y", "--yes", action="store_true")
    p_uninstall.add_argument("--conf", type=Path, help=_("tmux 配置文件路径（默认 ~/.tmux.conf）"))
    p_uninstall.set_defaults(handler=_cmd_uninstall)

    return parser


# ---------------------------------------------------------------- commands


def _cmd_list(args: argparse.Namespace) -> int:
    entries = _load_entries(args)
    limited = entries[: args.limit] if args.limit and args.limit > 0 else entries
    if args.json:
        # 空也要是合法 JSON（`[]`），否则 `atm list --json | jq` 在没有会话的机器上直接炸。
        print(json.dumps([e.to_json() for e in limited], ensure_ascii=False, indent=2))
        return EXIT_OK
    if not entries:
        print(_("没有找到会话。跑 `atm doctor` 看看数据源在不在。"), file=sys.stderr)
        return EXIT_OK

    now = datetime.now(tz=UTC)
    for entry in limited:
        age = humanize_age((now - entry.updated_at).total_seconds())
        tag = SOURCE_TAG.get(entry.source, "??")
        branch = f" ({entry.git_branch})" if entry.git_branch else ""
        named = f"⟨{entry.name}⟩ " if entry.name else ""
        oneshot = _("[一次性] ") if index_mod.is_demoted(entry) else ""
        print(
            f"{pad_display(age, 4)} {tag} "
            f"{pad_display(strip_control(entry.project_name + branch), 26)} "
            f"{truncate_display(strip_control(oneshot + named + entry.title), 80)}"
        )
        print(f"     {entry.id}")
    if len(limited) < len(entries):
        print(
            _("... 还有 {v0} 条（-n 调整）").format(v0=len(entries) - len(limited)), file=sys.stderr
        )
    return EXIT_OK


def _cmd_pick(args: argparse.Namespace) -> int:
    # `--no-oneshot` 在 pick 里保留底层候选、只把初始开关置为隐藏，让用户按 ^F 还能随时切回来。
    load_args = (
        argparse.Namespace(**{**vars(args), "no_oneshot": False})
        if getattr(args, "no_oneshot", False)
        else args
    )
    entries = _load_entries(load_args)
    if not entries:
        print(_("没有找到会话。跑 `atm doctor` 看看数据源在不在。"), file=sys.stderr)
        return EXIT_ERROR

    if not sys.stdin.isatty():
        print(_("atm pick 需要一个交互终端；非交互场景用 `atm list --json`。"), file=sys.stderr)
        return EXIT_ERROR

    def choose():
        return _tui().pick_session(
            entries,
            initial_query=args.query,
            mode=_tui().GroupMode[args.group.upper()],
            missing_cwds=dispatch_mod.missing_cwds(entries),
            hide_oneshot=getattr(args, "no_oneshot", False),
        )

    entry = _on_tty(choose)
    if entry is None:
        return EXIT_CANCELLED

    target = _resolve_target(args, entry)
    if target is None:
        return EXIT_CANCELLED
    return _do_dispatch(entry, target, force=args.force, memory=_memory_limit(args))


def _cmd_resume(args: argparse.Namespace) -> int:
    entries = _load_entries(args)
    matches = [e for e in entries if e.id == args.session_id]
    if not matches:
        matches = [e for e in entries if e.id.startswith(args.session_id)]

    if not matches:
        print(
            _("atm: 找不到会话 {args_session_id}").format(args_session_id=args.session_id),
            file=sys.stderr,
        )
        return EXIT_ERROR
    if len(matches) > 1:
        print(
            _("atm: {args_session_id} 匹配到 {v0} 条，请给更长的前缀：").format(
                args_session_id=args.session_id, v0=len(matches)
            ),
            file=sys.stderr,
        )
        for entry in matches[:10]:
            print(f"  {entry.id}  {truncate_display(entry.title, 60)}", file=sys.stderr)
        return EXIT_ERROR

    entry = matches[0]
    target = _resolve_target(args, entry, interactive=False)
    if target is None:
        return EXIT_CANCELLED
    return _do_dispatch(entry, target, force=args.force, memory=_memory_limit(args))


def _cmd_restore(args: argparse.Namespace) -> int:
    """把 resurrect 存档里记着的会话，填回现在空着的格子里。"""
    restore = _restore_mod()
    if args.boot and args.save_file:
        # 开机模式读的是 resurrect 刚用过的 last；接受了路径却去恢复另一份，比直接拒绝更糟
        print(_("--boot 和 --save-file 不能一起用：开机模式只读 resurrect 刚恢复用的那份 last。"))
        return EXIT_ERROR
    if args.boot:
        return _cmd_restore_boot(restore)
    if not tmux.has_server():
        print(_("没有正在跑的 tmux server，没有格子可以填。"))
        return EXIT_ERROR

    path = Path(args.save_file).expanduser() if args.save_file else restore.save_path()
    try:
        # 存档可能在 server 退出途中写坏：坏字节替换掉，认不出的行 parse_save 自己会跳过
        text = path.read_text(encoding="utf-8", errors="replace")
        when = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError as exc:
        print(_("读不到 resurrect 存档 {path}：{exc}").format(path=path, exc=exc))
        return EXIT_ERROR

    saved = restore.parse_save(text)
    if not saved:
        print(_("{path} 里没有可恢复的会话记录。").format(path=path))
        older = None if args.save_file else restore.newest_restorable_save(path.parent, skip=path)
        if older is not None:
            # 重启后格子还空着时，下一次自动存档就把 last 换成了空的；重启前那份还在目录里。
            print(
                _(
                    "更早的存档里有会话：{older}（{when:%Y-%m-%d %H:%M}）。"
                    "从它恢复：atm restore --save-file {older}"
                ).format(older=older, when=datetime.fromtimestamp(older.stat().st_mtime))
            )
        return EXIT_OK
    print(_("存档：{path}（{when:%Y-%m-%d %H:%M}）").format(path=path.resolve(), when=when))

    target = None
    if not args.all_sessions:
        target = args.target or restore.current_session()
        if target is None:
            print(_("不在 tmux 里，认不出该恢复哪个会话。用 -t <会话名> 或 --all。"))
            return EXIT_ERROR

    entries = index_mod.build().entries  # 不按 id 建字典：跨来源同 id 会互相覆盖，藏住同名冲突
    items = restore.build_plan(saved, tmux.list_panes(), entries, target=target)
    print(restore.describe(items))

    ready = [i for i in items if i.ready]
    if args.print or not ready:
        return EXIT_OK
    if not args.yes and not _confirm(_("\n继续吗？")):
        print(_("已取消。"))
        return EXIT_CANCELLED

    cfg_restore = _config_mod().load()
    memory = None if args.no_mem_limit else cfg_restore.memory_limit()
    print()
    for note in restore.execute(
        tuple(ready),
        memory=memory,
        env_factory=lambda: _toolchain_env(cfg_restore, memory=memory),
    ):
        print(note)
    return EXIT_OK


def _cmd_restore_boot(restore) -> int:
    """`atm restore --boot`：resurrect 恢复完布局之后自动跑的那一次。

    没有终端、没有人看着，所以三件事和交互模式不一样：先过闸门（restore.py 里那两层），
    不问直接做，全过程追加进 `~/.local/state/atm/restore.log`。
    退出码永远是 0 —— 这是钩子里的后台动作，让 resurrect 看见失败没有任何好处。
    """
    cfg = _config_mod().load()
    gate = restore.boot_gate(cfg)
    if not gate.ok:
        restore.append_log([gate.reason])
        return EXIT_OK

    path = restore.save_path()
    try:
        saved = restore.parse_save(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        restore.append_log([_("读不到 resurrect 存档 {path}：{exc}").format(path=path, exc=exc)])
        return EXIT_OK

    entries = index_mod.build().entries  # 不按 id 建字典：跨来源同 id 会互相覆盖，藏住同名冲突
    items = restore.build_plan(saved, tmux.list_panes(), entries, target=None)
    ready = tuple(i for i in items if i.ready)
    # 计划原样进日志：没人看着，跳过的每一条（尤其同名认不准的候选）只能事后在这里查
    plan = restore.describe(items).splitlines()
    if not ready:
        restore.append_log([_("开机恢复：没有能直接恢复的会话。"), *plan])
        return EXIT_OK

    attempt = restore.Attempt(
        boot_id=restore.boot_id(),
        at=datetime.now().isoformat(timespec="seconds"),
        planned=len(ready),
        done=0,
    )
    restore.write_attempt(attempt)
    boot_mem = cfg.memory_limit()
    lines = [_("开机恢复：{n} 条。").format(n=len(ready)), *plan]
    lines += restore.execute(
        ready,
        memory=boot_mem,
        floor=_config_mod().size_to_bytes(cfg.restore_min_available),
        on_done=lambda done: restore.write_attempt(replace(attempt, done=done)),
        env_factory=lambda: _toolchain_env(cfg, memory=boot_mem),
    )
    # 中途因为内存下限停手时，done 会小于 planned；补一笔收尾，
    # 免得下一次开机把「我主动停的」当成「被杀了」。
    restore.write_attempt(replace(attempt, done=attempt.planned))
    restore.append_log(lines)
    return EXIT_OK


def _cmd_index(args: argparse.Namespace) -> int:
    if args.rebuild:
        cache_mod.clear()
    result = index_mod.build(use_cache=not args.rebuild)
    if args.json:
        stats = result.stats
        print(
            json.dumps(
                {
                    "total": stats.total,
                    "fromCache": stats.from_cache,
                    "parsed": stats.parsed,
                    "skipped": stats.skipped,
                    "elapsedMs": stats.elapsed_ms,
                    "cacheWritten": stats.cache_written,
                    "cachePath": str(cache_mod.default_cache_path()),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(result.stats.describe())
        print(f"cache: {cache_mod.default_cache_path()}")
        _print_source_breakdown(result)
    return EXIT_OK


def _on_tty(fn):
    """stdout 被 `$(…)` 或管道接走时，把 TUI 画到 /dev/tty，完事再把 stdout 换回来。

    这就是文档里 `eval "$(atm pick --print)"` 能成立的原因：curses 只认 fd 1，
    所以临时把 fd 1 指到控制终端，选完再还给调用方去接那行命令。
    """
    if sys.stdout.isatty():
        return fn()
    try:
        tty_fd = os.open("/dev/tty", os.O_RDWR)
    except OSError as exc:
        raise RuntimeError(
            _(
                "atm pick 需要一个终端来画选择器（/dev/tty "
                "打不开）；非交互场景用 `atm list --json`。"
            )
        ) from exc
    saved = os.dup(1)
    sys.stdout.flush()
    try:
        os.dup2(tty_fd, 1)
        return fn()
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)
        os.close(tty_fd)


def _cmd_panes(args: argparse.Namespace) -> int:
    if not tmux.has_server():
        print(_("没有正在运行的 tmux server。"), file=sys.stderr)
        return EXIT_ERROR
    panes = tmux.list_panes()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "id": p.id,
                        "label": p.label,
                        "command": p.current_command,
                        "path": p.current_path,
                        "active": p.active,
                        "idleShell": p.is_idle_shell,
                    }
                    for p in panes
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return EXIT_OK

    for pane in panes:
        marker = "*" if pane.active else " "
        state = "idle" if pane.is_idle_shell else f"busy:{pane.current_command}"
        print(
            f"{marker} {pad_display(pane.id, 5)} {pad_display(strip_control(pane.label), 18)} "
            f"{pad_display(strip_control(state), 16)} {strip_control(pane.current_path)}"
        )
    return EXIT_OK


def _cmd_sidebar(args: argparse.Namespace) -> int:
    sb = _sidebar_mod()
    if args.toggle:
        current = args.pane or tmux.current_pane_id()
        if not current:
            print(
                _("atm sidebar --toggle 需要知道当前 pane：在 tmux 里跑，或加 --pane"),
                file=sys.stderr,
            )
            return EXIT_ERROR
        if not tmux.has_server():
            print(_("没有正在运行的 tmux server。"), file=sys.stderr)
            return EXIT_ERROR
        try:
            plan = sb.plan_toggle(tmux.list_panes(), current_pane=current)
            command = f"{_install_mod().resolve_atm_command()} sidebar"
            if getattr(args, "no_oneshot", False):
                command += " --no-oneshot"
            sb.execute_toggle(plan, command=command, width=args.width)
        except (sb.SidebarError, tmux.TmuxError) as exc:
            print(f"atm: {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(plan.describe(), file=sys.stderr)
        return EXIT_OK

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(_("atm sidebar 是常驻 TUI，需要交互终端；要开侧栏用 --toggle。"), file=sys.stderr)
        return EXIT_ERROR
    from . import sidebar_tui

    try:
        return sidebar_tui.run_sidebar(
            memory=_memory_limit(args),
            extra_commands=_harness_commands(),
            hide_oneshot=getattr(args, "no_oneshot", False),
        )
    except sb.SidebarError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR


def _cmd_swap(args: argparse.Namespace) -> int:
    sb = _sidebar_mod()
    current = args.pane or tmux.current_pane_id()
    if not current:
        print(_("atm swap 需要知道当前 pane：在 tmux 里跑，或加 --pane"), file=sys.stderr)
        return EXIT_ERROR
    try:
        panes = tmux.list_panes()
        me = sb.pane_by_id(panes, current)
        if me is None:
            raise sb.SidebarError(_("找不到当前 pane {current}").format(current=current))
        # 从普通格子里跑：换进这格自己。只有从侧栏里跑才需要去猜主格。
        slot = args.into or (None if me.is_sidebar else me.id)
        discard = True if args.discard else (False if args.keep else None)
        plan = sb.plan_swap(
            panes, window_id=me.window_id, target_id=args.pane_id, slot_id=slot, discard=discard
        )
        sb.execute_swap(plan)
    except (sb.SidebarError, tmux.TmuxError) as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(plan.describe(), file=sys.stderr)
    return EXIT_OK


def _cmd_park(args: argparse.Namespace) -> int:
    sb = _sidebar_mod()
    target = args.pane_id or tmux.current_pane_id()
    if not target:
        print(_("atm park 需要一个 pane id：在 tmux 里跑，或显式传"), file=sys.stderr)
        return EXIT_ERROR
    try:
        panes = tmux.list_panes()
        pane = sb.pane_by_id(panes, target)
        if pane is None:
            raise sb.SidebarError(_("找不到 pane {target}").format(target=target))
        bg = tmux.find_window(pane.session, sb.PARK_WINDOW)
        plan = sb.plan_park(panes, pane_id=target, bg_window=bg)
        sb.execute_park(plan)
    except (sb.SidebarError, tmux.TmuxError) as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(plan.describe(), file=sys.stderr)
    return EXIT_OK


def _cmd_prune(args: argparse.Namespace) -> int:
    sb = _sidebar_mod()
    if not tmux.has_server():
        print(_("没有正在运行的 tmux server。"), file=sys.stderr)
        return EXIT_ERROR
    try:
        targets = sb.prunable(tmux.list_panes())
    except tmux.TmuxError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not targets:
        print(
            _("{sb_PARK_WINDOW} 里没有空闲的 shell 格子。").format(sb_PARK_WINDOW=sb.PARK_WINDOW),
            file=sys.stderr,
        )
        return EXIT_OK
    for pane in targets:
        print(
            f"{'将关掉' if args.dry_run else '关掉'} {pane.id} {pane.label} "
            f"{pane.current_command} {pane.current_path}"
        )
    if args.dry_run:
        return EXIT_OK
    killed = sb.execute_prune(targets)
    print(
        _("已关掉 {v0} 个（{sb_PARK_WINDOW} 空了的话窗口也一起消失）").format(
            v0=len(killed), sb_PARK_WINDOW=sb.PARK_WINDOW
        ),
        file=sys.stderr,
    )
    return EXIT_OK


def _cmd_cleanup(args: argparse.Namespace) -> int:
    cleanup = _cleanup_mod()
    action = (
        cleanup.CleanupAction.ARCHIVE
        if args.archive
        else (cleanup.CleanupAction.DELETE if args.delete else cleanup.CleanupAction.PREVIEW)
    )
    if args.older_than is not None:
        older_than = cleanup.parse_duration(args.older_than)
    elif action is cleanup.CleanupAction.DELETE:
        older_than = cleanup.parse_duration(cleanup.DEFAULT_DELETE_OLDER_THAN)
    else:
        older_than = None

    source = Source(args.source) if getattr(args, "source", None) else None
    cwd = getattr(args, "cwd", None)
    if getattr(args, "here", False):
        cwd = str(Path.cwd())

    result = index_mod.build(
        use_cache=not getattr(args, "no_cache", False),
        sources={source} if source else None,
    )
    filtered = index_mod.filter_with_stats(
        result.entries,
        source=source,
        cwd_prefix=cwd,
        include_noise=getattr(args, "all", False),
        only_oneshot=True,
    )
    plan = cleanup.plan_cleanup(filtered.entries, action=action, older_than=older_than)
    is_dry_run = bool(args.dry_run or action is cleanup.CleanupAction.PREVIEW)

    if is_dry_run:
        if args.json:
            print(
                json.dumps(cleanup.plan_to_json(plan, dry_run=True), ensure_ascii=False, indent=2)
            )
        else:
            _print_cleanup_plan(plan, dry_run=True)
        return EXIT_OK

    if not plan.items:
        if args.json:
            print(
                json.dumps(cleanup.plan_to_json(plan, dry_run=False), ensure_ascii=False, indent=2)
            )
        else:
            _print_cleanup_plan(plan, dry_run=False)
        return EXIT_OK

    if not args.yes:
        if args.json and not sys.stdin.isatty():
            print(
                _("非交互环境使用 --json 执行修改操作需要加 --yes（预览请加 --dry-run）。"),
                file=sys.stderr,
            )
            return EXIT_CANCELLED
        if not args.json:
            _print_cleanup_plan(plan, dry_run=False)
        prompt = (
            _("确认归档这 {n} 条一次性会话到 archived_sessions/？").format(n=len(plan.items))
            if action is cleanup.CleanupAction.ARCHIVE
            else _("确认永久删除这 {n} 条一次性会话（共 {size}）？").format(
                n=len(plan.items), size=cleanup.format_bytes(plan.total_bytes)
            )
        )
        if not _confirm(prompt):
            return EXIT_CANCELLED

    outcome = cleanup.execute_cleanup(plan)
    if args.json:
        print(json.dumps(cleanup.outcome_to_json(outcome), ensure_ascii=False, indent=2))
    else:
        _print_cleanup_outcome(outcome)
    return EXIT_ERROR if outcome.failed else EXIT_OK


def _print_cleanup_plan(plan, *, dry_run: bool) -> None:
    cleanup = _cleanup_mod()
    now = datetime.now(tz=UTC)
    for warn in plan.warnings:
        print(f"⚠ {warn}", file=sys.stderr)

    if not plan.items and not plan.skipped:
        print(_("没有符合条件的一次性会话。"), file=sys.stderr)
        return

    if plan.items:
        verb = (
            _("可处理")
            if plan.action is cleanup.CleanupAction.PREVIEW
            else (_("将归档") if plan.action is cleanup.CleanupAction.ARCHIVE else _("将删除"))
        )
        print(
            _("{verb} {n} 条一次性会话（共 {size}）：").format(
                verb=verb, n=len(plan.items), size=cleanup.format_bytes(plan.total_bytes)
            )
        )
        for item in plan.items:
            entry = item.entry
            age = humanize_age((now - entry.updated_at).total_seconds())
            tag = SOURCE_TAG.get(entry.source, "??")
            size = cleanup.format_bytes(entry.size_bytes)
            print(
                f"  {pad_display(age, 4)} {tag} {pad_display(size, 7)} "
                f"{pad_display(strip_control(entry.project_name), 22)} "
                f"{truncate_display(strip_control(entry.title), 60)}"
            )
    else:
        print(_("没有可执行的一次性会话。"), file=sys.stderr)

    if plan.skipped:
        print(_("跳过 {n} 条：").format(n=len(plan.skipped)), file=sys.stderr)
        for item in plan.skipped:
            entry = item.entry
            tag = SOURCE_TAG.get(entry.source, "??")
            print(
                f"  {tag} {truncate_display(strip_control(entry.title), 40)} — {item.skip_reason}",
                file=sys.stderr,
            )

    if dry_run and plan.items:
        if plan.action is cleanup.CleanupAction.PREVIEW:
            if plan.archivable_count:
                print(
                    _(
                        "提示：Codex 推荐 `atm cleanup --archive`"
                        "（移入 archived_sessions/，CC Switch 不漏统计）；"
                        "永久删除旧文件用 `atm cleanup --delete --older-than 7d`。"
                    ),
                    file=sys.stderr,
                )
            else:
                print(
                    _(
                        "提示：永久删除旧文件用 `atm cleanup --delete --older-than 7d`"
                        "（加 --yes 跳过确认）。"
                    ),
                    file=sys.stderr,
                )
        else:
            print(_("（--dry-run 预览模式，未修改任何文件）"), file=sys.stderr)


def _print_cleanup_outcome(outcome) -> None:
    cleanup = _cleanup_mod()
    for warn in outcome.warnings:
        print(f"⚠ {warn}", file=sys.stderr)

    if outcome.action is cleanup.CleanupAction.ARCHIVE:
        print(
            _(
                "已归档 {n} 条一次性会话到 archived_sessions/（共 {size}，CC Switch 仍计入用量）"
            ).format(n=len(outcome.succeeded), size=cleanup.format_bytes(outcome.freed_bytes))
        )
    else:
        print(
            _("已删除 {n} 条一次性会话（释放 {size}）").format(
                n=len(outcome.succeeded), size=cleanup.format_bytes(outcome.freed_bytes)
            )
        )

    if outcome.skipped:
        print(
            _("跳过 {n} 条（加 --dry-run 查看原因）").format(n=len(outcome.skipped)),
            file=sys.stderr,
        )
    for item, err in outcome.failed:
        print(
            _("失败：{path}（{err}）").format(path=item.entry.path, err=err),
            file=sys.stderr,
        )


def _resolve_session_ids(
    entries: Sequence[SessionEntry], raw_ids: Sequence[str]
) -> tuple[SessionEntry, ...] | None:
    """按精确 id 或唯一前缀把多个 id 全部解析成 SessionEntry；任一缺失或歧义即中止。"""
    resolved: list[SessionEntry] = []
    for raw_id in raw_ids:
        matches = [e for e in entries if e.id == raw_id]
        if not matches:
            matches = [e for e in entries if e.id.startswith(raw_id)]
        if not matches:
            print(_("atm: 找不到会话 {session_id}").format(session_id=raw_id), file=sys.stderr)
            return None
        if len(matches) > 1:
            print(
                _("atm: {session_id} 匹配到 {n} 条，请给更长的前缀或加 --source：").format(
                    session_id=raw_id, n=len(matches)
                ),
                file=sys.stderr,
            )
            for entry in matches[:10]:
                tag = SOURCE_TAG.get(entry.source, "??")
                print(
                    f"  {tag} {entry.id}  {truncate_display(strip_control(entry.title), 60)}",
                    file=sys.stderr,
                )
            return None
        resolved.append(matches[0])
    return tuple(resolved)


def _cmd_delete(args: argparse.Namespace) -> int:
    cleanup = _cleanup_mod()
    action = cleanup.CleanupAction.ARCHIVE if args.archive else cleanup.CleanupAction.DELETE
    source = Source(args.source) if getattr(args, "source", None) else None

    result = index_mod.build(
        use_cache=not getattr(args, "no_cache", False),
        sources={source} if source else None,
    )
    pool = (
        tuple(e for e in result.entries if e.source is source)
        if source is not None
        else result.entries
    )
    targets = _resolve_session_ids(pool, args.session_ids)
    if targets is None:
        return EXIT_ERROR

    plan = cleanup.plan_manual_delete(targets, action=action)
    if args.dry_run:
        if args.json:
            print(
                json.dumps(cleanup.plan_to_json(plan, dry_run=True), ensure_ascii=False, indent=2)
            )
        else:
            _print_manual_delete_plan(plan, dry_run=True)
        return EXIT_OK

    if not plan.items:
        if args.json:
            print(
                json.dumps(cleanup.plan_to_json(plan, dry_run=False), ensure_ascii=False, indent=2)
            )
        else:
            _print_manual_delete_plan(plan, dry_run=False)
        return EXIT_ERROR if plan.skipped else EXIT_OK

    if not args.yes:
        if args.json and not sys.stdin.isatty():
            print(
                _("非交互环境使用 --json 执行修改操作需要加 --yes（预览请加 --dry-run）。"),
                file=sys.stderr,
            )
            return EXIT_CANCELLED
        if not args.json:
            _print_manual_delete_plan(plan, dry_run=False)
        prompt = (
            _("确认归档这 {n} 条会话到 archived_sessions/？").format(n=len(plan.items))
            if action is cleanup.CleanupAction.ARCHIVE
            else _("确认永久删除这 {n} 条会话（共 {size}）？").format(
                n=len(plan.items), size=cleanup.format_bytes(plan.total_bytes)
            )
        )
        if not _confirm(prompt):
            return EXIT_CANCELLED

    outcome = cleanup.execute_cleanup(plan)
    if args.json:
        print(json.dumps(cleanup.outcome_to_json(outcome), ensure_ascii=False, indent=2))
    else:
        _print_manual_delete_outcome(outcome)
    return EXIT_ERROR if outcome.failed else EXIT_OK


def _print_manual_delete_plan(plan, *, dry_run: bool) -> None:
    cleanup = _cleanup_mod()
    now = datetime.now(tz=UTC)
    for warn in plan.warnings:
        print(f"⚠ {warn}", file=sys.stderr)

    if plan.items:
        verb = _("将归档") if plan.action is cleanup.CleanupAction.ARCHIVE else _("将永久删除")
        print(
            _("{verb} {n} 条会话（共 {size}）：").format(
                verb=verb, n=len(plan.items), size=cleanup.format_bytes(plan.total_bytes)
            )
        )
        for item in plan.items:
            entry = item.entry
            age = humanize_age((now - entry.updated_at).total_seconds())
            tag = SOURCE_TAG.get(entry.source, "??")
            size = cleanup.format_bytes(entry.size_bytes)
            named = f"⟨{entry.name}⟩ " if entry.name else ""
            print(
                f"  {pad_display(age, 4)} {tag} {pad_display(size, 7)} "
                f"{pad_display(strip_control(entry.project_name), 22)} "
                f"{truncate_display(strip_control(named + entry.title), 60)}"
            )
            print(f"     {entry.id}")
    elif not plan.skipped:
        print(_("没有可处理的会话。"), file=sys.stderr)

    if plan.skipped:
        print(_("跳过 {n} 条：").format(n=len(plan.skipped)), file=sys.stderr)
        for item in plan.skipped:
            entry = item.entry
            tag = SOURCE_TAG.get(entry.source, "??")
            print(
                f"  {tag} {entry.id}  {truncate_display(strip_control(entry.title), 40)}"
                f" — {item.skip_reason}",
                file=sys.stderr,
            )

    if dry_run and plan.items:
        print(_("（--dry-run 预览模式，未修改任何文件）"), file=sys.stderr)


def _print_manual_delete_outcome(outcome) -> None:
    cleanup = _cleanup_mod()
    for warn in outcome.warnings:
        print(f"⚠ {warn}", file=sys.stderr)

    if outcome.action is cleanup.CleanupAction.ARCHIVE:
        print(
            _("已归档 {n} 条会话到 archived_sessions/（共 {size}，CC Switch 仍计入用量）").format(
                n=len(outcome.succeeded), size=cleanup.format_bytes(outcome.freed_bytes)
            )
        )
    else:
        print(
            _("已删除 {n} 条会话（释放 {size}）").format(
                n=len(outcome.succeeded), size=cleanup.format_bytes(outcome.freed_bytes)
            )
        )

    if outcome.skipped:
        print(
            _("跳过 {n} 条（加 --dry-run 查看原因）").format(n=len(outcome.skipped)),
            file=sys.stderr,
        )
    for item, err in outcome.failed:
        print(
            _("失败：{path}（{err}）").format(path=item.entry.path, err=err),
            file=sys.stderr,
        )


def _resolve_tune_scope(pane_id: str | None, slice_name: str):
    tune = _tune_mod()
    if pane_id:
        panes = tmux.list_panes()
        hit = next((p for p in panes if p.id == pane_id), None)
        if hit is None:
            raise tune.TuneError(_("找不到 pane {pane_id}").format(pane_id=pane_id))
        return tune.resolve_scope(slice_name=slice_name, pane_pid=hit.pid, pane_label=hit.id)
    try:
        return tune.resolve_scope(slice_name=slice_name)
    except tune.TuneError as first_err:
        current_pane = tmux.current_pane_id()
        if not current_pane or not tmux.has_server():
            raise
        panes = tmux.list_panes()
        hit = next((p for p in panes if p.id == current_pane), None)
        if hit is None:
            raise first_err from None
        return tune.resolve_scope(slice_name=slice_name, pane_pid=hit.pid, pane_label=hit.id)


def _cmd_tune(args: argparse.Namespace) -> int:
    tune = _tune_mod()
    cfg = _config_mod().load()
    scope = _resolve_tune_scope(args.pane, cfg.memory_slice)
    if not args.expressions:
        if args.json:
            print(json.dumps(tune.scope_to_json(scope), ensure_ascii=False, indent=2))
        else:
            print(tune.describe_scope(scope))
        return EXIT_OK

    adjustments = tune.parse_expressions(args.expressions)
    plan = tune.plan_tune(
        scope,
        adjustments,
        auto_max=not args.no_auto_max,
        force=args.force,
    )
    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    tune.plan_to_json(plan, dry_run=True, user=cfg.memory_user),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(tune.describe_plan(plan, dry_run=True, user=cfg.memory_user))
        return EXIT_OK

    after = tune.apply(plan, user=cfg.memory_user)
    if args.json:
        print(
            json.dumps(
                tune.plan_to_json(plan, after=after, user=cfg.memory_user),
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(tune.describe_plan(plan, after=after, user=cfg.memory_user))
    return EXIT_OK


def _doctor_report() -> dict:
    """体检数据，供文本和 --json 两种输出。字段名与语言无关。"""
    import shutil

    config = _config_mod()
    guard = _guard_mod()

    sources: dict[str, dict] = {}
    for spec in harnesses_mod.HARNESSES:
        mod = spec.adapter()
        root = spec.default_root()
        info: dict[str, object] = {
            "root": str(root),
            "exists": root.is_dir(),
            "files": len(list(mod.discover(root))),
        }
        extra_fn = getattr(mod, "doctor_extra", None)
        if callable(extra_fn):
            info.update(extra_fn(root))
        sources[spec.source.value] = info

    clis = {program: shutil.which(program) for program in LAUNCH_PROGRAMS}

    server_running = tmux.is_installed() and tmux.has_server()
    key_status = tmux.key_options_status()
    tmux_info: dict[str, object] = {
        "installed": tmux.is_installed(),
        "serverRunning": server_running,
        "insideTmux": tmux.inside_tmux(),
        "keyOptions": key_status.to_json(),
    }

    st = _persist_mod().status()
    persist = {
        "blockInstalled": st.block_installed,
        "pluginsPresent": list(st.plugins_present),
        "pluginsMissing": list(st.plugins_missing),
        "autosaveHooked": st.autosave_hooked,
        "lastSave": str(st.last_save) if st.last_save else None,
    }

    memory: dict = {"cgroupAvailable": dispatch_mod.memory_limits_available()}
    harnesses: dict[str, str | None] = {}
    config_error = None
    cfg_loaded = None
    try:
        cfg = config.load()
        cfg_loaded = cfg
        harnesses = {program: shutil.which(program) for program in cfg.custom_harness_commands()}
        memory.update(
            {
                "enabled": cfg.memory_enabled,
                "high": cfg.memory_high,
                "max": cfg.memory_max,
                "slice": cfg.memory_slice,
            }
        )
        sl = guard.status(cfg.memory_slice)
        memory["sliceUnit"] = {
            "path": str(sl.path),
            "exists": sl.exists,
            "ours": sl.ours,
            "high": sl.high,
            "max": sl.max,
        }
    except config.ConfigError as exc:
        config_error = str(exc)

    parsed_version = None
    if server_running:
        parsed_version = (
            tmux_compat.parse_tmux_version(key_status.server_version) or tmux.server_version()
        )
    live_border = tmux.live_pane_border_status() if server_running else None
    cfg_border = (
        config.pane_titles_position(cfg_loaded.tmux_pane_titles) if cfg_loaded is not None else None
    )
    if live_border in ("top", "bottom"):
        effective_border = live_border
    elif cfg_border in ("top", "bottom"):
        effective_border = cfg_border
    else:
        effective_border = live_border or cfg_border
    ext_enabled = (
        cfg_loaded.tmux_extended_keys
        if cfg_loaded is not None
        else (key_status.extended_keys in ("on", "always"))
    )
    ext_format = (
        cfg_loaded.tmux_extended_keys_format
        if cfg_loaded is not None
        else (key_status.extended_keys_format or "")
    )
    compat_findings = tmux_compat.evaluate(
        server_version=parsed_version,
        pane_border_status=effective_border,
        popup_used=True,
        extended_keys_enabled=ext_enabled,
        extended_keys_format=ext_format,
    )
    tmux_info["version"] = parsed_version.text if parsed_version is not None else None
    tmux_info["compatibility"] = {
        "ok": not any(f.blocking for f in compat_findings),
        "findings": [f.to_json() for f in compat_findings],
    }

    result = index_mod.build()
    stats = result.stats
    per_source = {}
    for source in Source:
        n = sum(1 for e in result.entries if e.source is source)
        per_source[source.value] = n

    sys_snap = _sys_tune_mod().probe_host()
    tc_cfg = cfg_loaded if cfg_loaded is not None else config.Config()
    tc_plan = _toolchain_mod().plan_for_config(tc_cfg)

    return {
        "version": __import__("atm").__version__,
        "sources": sources,
        "clis": clis,
        "harnesses": harnesses,
        "tmux": tmux_info,
        "persistence": persist,
        "memory": memory,
        "system": sys_snap.to_json(),
        "toolchain": tc_plan.to_json(),
        "configError": config_error,
        "indexDescribe": stats.describe(),
        "index": {
            "total": stats.total,
            "fromCache": stats.from_cache,
            "parsed": stats.parsed,
            "skipped": stats.skipped,
            "elapsedMs": stats.elapsed_ms,
            "perSource": per_source,
        },
        "ok": config_error is None,
    }


def _report_key_options(info: dict) -> None:
    labels = {"supported": _("支持"), "unsupported": _("不支持"), "unknown": _("未知")}
    unknown = _("未知")
    print(
        _(
            "  目标 server 版本: {version}；extended-keys: {keys}；格式: {format}（{support}）"
        ).format(
            version=info["serverVersion"] or unknown,
            keys=info["extendedKeys"] or unknown,
            format=info["extendedKeysFormat"] or unknown,
            support=labels[info["formatSupport"]],
        )
    )
    if info["reason"]:
        print(f"    {info['reason']}")
    print(_("  外层终端/客户端的组合键能力未验证；设置成功不等于真实 Shift+Enter 可用"))


def _report_tmux_compatibility(findings: Sequence[dict]) -> None:
    for finding in findings:
        prefix = "❌" if finding["blocking"] else "⚠"
        issue = f"[{finding['issue']}] " if finding["issue"] else ""
        print(f"  {prefix} {issue}{finding['summary']}")
        if finding["advice"]:
            print(_("    建议: {advice}").format(advice=finding["advice"]))


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = _doctor_report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return EXIT_OK if report["ok"] else EXIT_ERROR

    print(_("== 数据源 =="))
    for name, info in report["sources"].items():
        status = _("存在") if info["exists"] else _("不存在")
        print(
            _("  {v0} {v1}: {status}，{v2} 个会话文件").format(
                v0=name.capitalize(), v1=info["root"], status=status, v2=info["files"]
            )
        )
    legacy = report["sources"].get("codex", {}).get("legacyIndex")
    if legacy is not None:
        print(
            _("  Codex 老索引 {v0}: {v1}（{v2} 条标题）").format(
                v0=legacy["path"], v1=_("有") if legacy["exists"] else _("无"), v2=legacy["titles"]
            )
        )

    print("\n== CLI ==")
    for program, found in report["clis"].items():
        print(f"  {program}: {found or _('不在 PATH 里 —— 投递出去会失败')}")
    if report["harnesses"]:
        print(_("\n== 自定义 harness（harness.commands）=="))
        for program, found in report["harnesses"].items():
            print(f"  {program}: {found or _('不在 PATH 里 —— atm <命令> 启动会失败')}")

    print("\n== tmux ==")
    t = report["tmux"]
    if not t["installed"]:
        print(_("  tmux: 没装 —— 只能用 --print 模式"))
    else:
        print(
            _("  tmux: 已装，server {v0}").format(
                v0=_("在跑") if t["serverRunning"] else _("没起来")
            )
        )
        print(_("  当前在 tmux 里: {v0}").format(v0=_("是") if t["insideTmux"] else _("否")))
    _report_key_options(t["keyOptions"])
    _report_tmux_compatibility(t["compatibility"]["findings"])

    print(_("\n== 持久化（resurrect + continuum）=="))
    _report_persist(_persist_mod().status())

    print(_("\n== 内存闸门 =="))
    guard_ok = _report_guard()

    print(_("\n== 系统防卡死（zram / earlyoom / 工具链）=="))
    _report_system_and_toolchain(report["system"], report["toolchain"])

    print(_("\n== 格子健康 =="))
    _report_health(days=1.0, top=3)

    print(_("\n== 索引 =="))
    idx = report["index"]
    print(f"  {report['indexDescribe']}")
    for source, n in idx["perSource"].items():
        print(f"    {SOURCE_TAG.get(Source(source), '??')} {source}: {n}")
    # 没装某家 CLI 不算故障；配置文件读不了才算 —— 那意味着用户以为的限制根本没生效。
    return EXIT_OK if guard_ok else EXIT_ERROR


def _health_panes() -> tuple[Pane, ...]:
    """要体检的格子：和侧栏「运行中」那一栏是同一批。没有 tmux server 就是空。"""
    from . import sidebar

    if not tmux.has_server():
        return ()
    try:
        return sidebar.running_panes(tmux.list_panes(), extra_commands=_harness_commands())
    except tmux.TmuxError:
        return ()


def _health_label(pane: Pane) -> str:
    title = pane.atm_title.strip() or pane.title
    what = title if title and title != pane.current_command else ""
    return f"{pane.label} {pane.current_command} {what}".rstrip()


def _cmd_health(args: argparse.Namespace) -> int:
    from . import health

    if args.watch:
        return _health_watch()
    if args.toggle_border:
        return _toggle_border()
    panes = _health_panes()
    now = health.snapshot([(p.id, p.pid) for p in panes])
    since = datetime.now(tz=UTC).timestamp() - args.days * 86400
    stats = health.summarize(health.read_log(health.log_path()), since=since)
    if args.json:
        print(
            json.dumps(
                {
                    "panes": [
                        {"label": p.label, "command": p.current_command, **now[p.id].to_json()}
                        for p in panes
                        if p.id in now
                    ],
                    "history": [
                        {
                            "label": s.label,
                            "count": s.count,
                            "seconds": round(s.seconds, 1),
                            "longest": round(s.longest, 1),
                            "last": s.last,
                            "problems": list(s.problems),
                        }
                        for s in stats
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return EXIT_OK

    print(_("== 现在 =="))
    _print_health_now(panes, now, show_all=args.all)
    print(_("\n== 最近 {days:g} 天 ==").format(days=args.days))
    _print_health_stats(stats)
    return EXIT_OK


# 后台盯梢的节奏和侧栏一样：PSI 是 10 秒平均，D 状态要连着两次 —— 3 秒一采足够。
_WATCH_SECONDS = 3.0
# list-panes 连着失败这么多次就认为 tmux server 没了，自己退出（run-shell -b 起的进程
# 不会随 server 一起死）。
_WATCH_GIVE_UP = 3


def _health_watch() -> int:
    """`atm health --watch`：不依赖侧栏的卡顿提醒 + 统计。

    由 tmux 配置里的 `run-shell -b` 在 server 启动时拉起（atm install 写的那一行），
    `atm install` 也会对正在跑的 server 立刻起一个。两把锁：
    - `watch.lock`：同一时刻只留一个盯梢进程 ——
      重新 source 配置、重复 install 起的多余进程直接退出；
    - `health.lock`：和侧栏共用的「记录员」锁，谁拿到谁写日志、弹提醒，同一次卡顿只报一次。
    atm 升级后（本模块文件被换掉）自己 re-exec 成新版本，不用重启 tmux。
    静默运行：run-shell -b 的进程一输出东西，tmux 就会把它弹到当前格子上。
    """
    import time

    from . import health, sidebar

    log = health.log_path()
    if health.try_lock(log.with_name("watch.lock")) is None:
        return EXIT_OK  # 已经有一个在盯了
    code = Path(health.__file__)
    stamp = _mtime(code)
    tracker = health.Tracker()
    recorder: int | None = None
    failures = 0
    shown: dict[str, str] = {}  # 已经写进各格 @atm_health 的内容；没变就不再调 tmux
    shown_titles: dict[str, str] = {}  # 已经写进各格 @atm_title 的内容；没变就不再调 tmux
    while True:
        if _mtime(code) != stamp:
            # 升级做到一半（解释器暂时不在）就下一轮再试，别让盯梢进程崩掉
            with contextlib.suppress(OSError):
                _reexec_watch()
        extra_commands = _harness_commands()
        try:
            panes = sidebar.running_panes(tmux.list_panes(), extra_commands=extra_commands)
            failures = 0
        except tmux.TmuxError:
            failures += 1
            if failures >= _WATCH_GIVE_UP:
                return EXIT_OK
            time.sleep(_WATCH_SECONDS)
            continue
        if recorder is None:
            recorder = health.try_lock(log.with_name("health.lock"))
            if recorder is not None:
                tracker.log = log
        result = health.sample([(p.id, p.pid) for p in panes], previous=tracker.last)
        labels = {p.id: sidebar.pane_label(p, extra_commands=extra_commands) for p in panes}
        changes = tracker.update(result, labels, now=time.time())
        if recorder is not None:
            for text in health.alerts(changes):
                tmux.display_message_all(text)
        shown = _publish_border(panes, result, shown)
        shown_titles = _publish_titles(panes, shown_titles, extra_commands=extra_commands)
        time.sleep(_WATCH_SECONDS)


def _publish_border(panes, result, shown: dict[str, str]) -> dict[str, str]:
    """把每格的状态写进它的 pane 选项 `@atm_health`，格子状态栏的格式串直接引用它。

    只写变了的：状态稳定时一轮一次 tmux 调用都不多。没数据的格子写空串（不显示），
    而不是写「✓」—— 不知道就别说健康。
    """
    from . import health

    current: dict[str, str] = {}
    for pane in panes:
        text = health.border_text(result.get(pane.id))
        unchanged = shown.get(pane.id) == text
        if unchanged or tmux.set_pane_user_option(pane.id, health.BORDER_OPTION, text):
            current[pane.id] = text
    return current


def _publish_titles(
    panes: Sequence[Pane],
    shown_titles: dict[str, str],
    *,
    extra_commands: Collection[str] = (),
) -> dict[str, str]:
    """把各 AI 格子的实时标题同步进 `@atm_title`，权威来源变化时一并更新 `pane_title`。

    惰性加载数据源、只对内容发生变化的格子调 tmux；非 AI 格子或恢复使用原生标题时清空残留。
    """
    from . import titles
    from .sources import agy

    agy_sessions: dict[str, dict] | None = None
    index_entries: tuple[SessionEntry, ...] | None = None
    current: dict[str, str] = {}

    def load_index() -> tuple[SessionEntry, ...]:
        nonlocal index_entries
        if index_entries is None:
            try:
                index_entries = index_mod.build().entries
            except Exception:
                index_entries = ()
        return index_entries

    for pane in panes:
        resolved: titles.ResolvedTitle | None = None
        if titles.is_ai_command(pane.current_command, extra_commands=extra_commands):
            pids = titles.descendant_pids(pane.pid) if pane.pid > 0 else ()
            if pane.current_command == "agy":
                if agy_sessions is None:
                    agy_sessions = agy.load_sessions()
                resolved = titles.resolve_pane_title(
                    pane,
                    agy_sessions=agy_sessions,
                    index_entries=index_entries or (),
                    extra_commands=extra_commands,
                    pids=pids,
                )
                if (
                    (resolved is None or not resolved.authoritative)
                    and pids
                    and titles.cmdline_session_ref(pids) is not None
                ):
                    resolved = titles.resolve_pane_title(
                        pane,
                        agy_sessions=agy_sessions,
                        index_entries=load_index(),
                        extra_commands=extra_commands,
                        pids=pids,
                    )
            else:
                needs_lookup = (
                    bool(pids)
                    and (
                        titles.is_placeholder_title(pane.title)
                        or titles.is_atm_tagged_title(pane.title)
                    )
                    and titles.cmdline_session_ref(pids) is not None
                )
                resolved = titles.resolve_pane_title(
                    pane,
                    agy_sessions={},
                    index_entries=load_index() if needs_lookup else (),
                    extra_commands=extra_commands,
                    pids=pids,
                )

        text = resolved.text if resolved is not None else ""
        previous = shown_titles.get(pane.id, pane.atm_title)
        unchanged = previous == text
        if unchanged or tmux.set_pane_user_option(pane.id, tmux.TITLE_OPTION, text):
            current[pane.id] = text
        elif pane.id in shown_titles:
            current[pane.id] = shown_titles[pane.id]
        if resolved is not None and resolved.authoritative and pane.title != resolved.text:
            with contextlib.suppress(tmux.TmuxError):
                tmux.set_pane_title(pane.id, resolved.text)

    return current


def _publish_titles_once(*, extra_commands: Collection[str] | None = None) -> dict[str, str]:
    """对运行中的 tmux server 做一次性 AI 格子标题同步。"""
    from . import sidebar

    extras = _harness_commands() if extra_commands is None else tuple(extra_commands)
    panes = sidebar.running_panes(tmux.list_panes(), extra_commands=extras)
    return _publish_titles(panes, {}, extra_commands=extras)


# 格子状态栏：开的时候改这两个全局选项，原值存在下面两个 @ 选项里，关的时候原样还回去。
_BORDER_ON = "@atm_border"
_BORDER_SAVED = (
    ("pane-border-status", "@atm_border_prev_status"),
    ("pane-border-format", "@atm_border_prev_format"),
)


def _border_format() -> str:
    """左边编号 + AI 会话标题（仅 AI 格子显示 @atm_title，当前格反色），右边健康状态。"""
    from . import health

    return tmux.pane_border_format(health_option=health.BORDER_OPTION)


def _toggle_border() -> int:
    """`prefix + m`：开 / 关格子状态栏。由 run-shell -b 调，所以只用状态栏说话、不往 stdout 写。

    开：记下 pane-border-status / pane-border-format 的原值，换成 atm 的；
    关：原样还回去。用户自己的边框设置不会丢。
    """
    if not tmux.has_server():
        print(_("没有正在运行的 tmux server。"), file=sys.stderr)
        return EXIT_ERROR
    try:
        if tmux.show_global(_BORDER_ON) == "1":
            for option, saved in _BORDER_SAVED:
                previous = tmux.show_global(saved)
                if previous is None:
                    tmux.run(["set-option", "-gu", option])
                else:
                    tmux.run(["set-option", "-g", option, previous])
                tmux.run(["set-option", "-gu", saved])
            tmux.run(["set-option", "-gu", _BORDER_ON])
            tmux.display_message_all(_("atm: 格子状态栏已关"))
            return EXIT_OK
        for option, saved in _BORDER_SAVED:
            previous = tmux.show_global(option)
            if previous is not None:
                tmux.run(["set-option", "-g", saved, previous])
        tmux.run(["set-option", "-g", "pane-border-status", "top"])
        tmux.run(["set-option", "-g", "pane-border-format", _border_format()])
        tmux.run(["set-option", "-g", _BORDER_ON, "1"])
    except tmux.TmuxError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    hint = _watch_hint()
    tmux.display_message_all(
        hint.strip() if hint else _("atm: 格子状态栏已开（每格右上角：✓ 正常 / ⚠ 卡住的原因）")
    )
    return EXIT_OK


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _reexec_watch() -> None:
    """换成新装的 atm 接着盯。

    锁的 fd 不会被继承（Python 默认 non-inheritable），exec 后自动释放。
    """
    os.execv(sys.executable, [sys.executable, "-m", "atm", "health", "--watch"])


def _print_health_now(panes: Sequence[Pane], now: dict, *, show_all: bool) -> None:
    from . import health

    if not panes:
        print(_("  没有正在跑的格子（或 tmux server 没起来）"))
        return
    if not any(h.cgroups for h in now.values()):
        print(_("  读不到格子的 cgroup（需要 cgroup v2 + systemd 管 tmux），没法判断"))
        return
    bad = 0
    for pane in panes:
        h = now.get(pane.id)
        if h is None:
            continue
        problems = health.problem_order(h.problems)
        if problems:
            bad += 1
        elif not show_all:
            continue
        mark = "⚠" if problems else " "
        why = "；".join(health.describe(c) for c in problems)
        print(f"  {mark} {truncate_display(_health_label(pane), 40)}")
        print(f"      {h.summary()}" + (f"  —— {why}" if why else ""))
        for proc in h.stuck:
            where = f" @ {proc.wchan}" if proc.wchan else ""
            print(
                _("      卡住的进程: {pid} {comm}{where}").format(
                    pid=proc.pid, comm=proc.comm, where=where
                )
            )
    if bad == 0:
        print(_("  全部 {n} 格正常").format(n=len(now)))


def _print_health_stats(stats: Sequence) -> None:
    from . import health

    if not stats:
        print(
            _("  没有记录。统计由后台盯梢进程（或侧栏）记：{path}").format(path=health.log_path())
        )
        return
    now = datetime.now(tz=UTC).timestamp()
    for s in stats:
        what = "/".join(health.short_label(c) for c in s.problems)
        print(
            _(
                "  {label}  {count} 次，合计 {total}，最长 {longest}，最近 {ago} 前  [{what}]"
            ).format(
                label=truncate_display(s.label, 30),
                count=s.count,
                total=_seconds(s.seconds),
                longest=_seconds(s.longest),
                ago=humanize_age(now - s.last),
                what=what,
            )
        )


def _seconds(value: float) -> str:
    if value < 60:
        return f"{value:.0f}s"
    if value < 3600:
        return f"{value / 60:.1f}m"
    return f"{value / 3600:.1f}h"


def _report_health(*, days: float, top: int) -> None:
    """doctor 里的一段：此刻有没有格子在卡，最近一天哪几格卡得最多。"""
    from . import health

    panes = _health_panes()
    _print_health_now(panes, health.snapshot([(p.id, p.pid) for p in panes]), show_all=False)
    hint = _watch_hint()
    if hint:
        print(hint)
    since = datetime.now(tz=UTC).timestamp() - days * 86400
    stats = health.summarize(health.read_log(health.log_path()), since=since)
    if stats:
        print(_("  最近 {days:g} 天卡得最多的:").format(days=days))
        _print_health_stats(stats[:top])
        print(_("  → 完整统计：atm health"))


def _cmd_install(args: argparse.Namespace) -> int:
    """写键位块 + 按 atm config 把持久化插件 / 总量 slice / tmux 选项落地。

    不问问题：所有可调的值都在 `atm config` 里，这里只是「按配置应用」。
    --key 等参数是快捷写法，会先记进 config 再应用，保证 config 始终是唯一事实。
    """
    persist = _persist_mod()
    config = _config_mod()
    if not tmux.is_installed():
        print(_("tmux 没装。先装：{v0}").format(v0=persist.tmux_install_hint()))
        print(_("（配置照样可以先写好，装完 tmux 直接生效。）\n"))

    cfg = config.load()
    file_cfg = config.load_file()
    overrides = {
        "keys.pick": args.key,
        "keys.sidebar": args.sidebar_key,
        "keys.popup-width": args.width,
        "keys.popup-height": args.height,
    }
    overrides = {k: v for k, v in overrides.items() if v}
    if args.conf is not None:
        overrides["keys.conf-path"] = str(args.conf.expanduser().resolve())
    for key, value in overrides.items():
        file_cfg = config.set_value(file_cfg, key, value)
        cfg = config.set_value(cfg, key, value)  # 不合法直接 ConfigError → main 给一行人话
    config.validate(cfg)

    conf_path = Path(cfg.keys_conf_path) if cfg.keys_conf_path else None
    plan = _install_mod().build_plan(cfg=cfg, conf_path=conf_path)
    persist_plan = None if args.no_persist else persist.build_plan(conf_path=conf_path, cfg=cfg)

    print(plan.describe())
    # resolve_atm_command 永远返回绝对路径，所以不能拿 != "atm" 判断「没装成命令」——
    # 那样 PATH 里明明有 atm 也会误报。只有退回到 `python -m atm` 才值得提醒。
    if "-m atm" in plan.atm_command:
        print(
            _(
                "\n注意：PATH 里没找到 `atm`，绑定会用 `{plan_atm_command}`。\n    "
                " 装成 PATH 命令会更快（仓库根目录 `uv tool install --editable .`）。"
            ).format(plan_atm_command=plan.atm_command)
        )
    if persist_plan is not None:
        print()
        print(persist_plan.describe())
    if not args.no_slice:
        print()
        print(_guard_mod().describe_plan(cfg))
    opts_plan = _tmuxopts_mod().build_plan(cfg, conf_path=conf_path)
    if opts_plan.enabled or opts_plan.already_installed:
        print()
        print(opts_plan.describe())

    if cfg.restore_on_boot:
        print()
        print(
            _("将写入 {path} 最前面（开机恢复的钩子块）：").format(path=conf_path or "~/.tmux.conf")
        )
        print()
        for line in persist.boot_hook_block().splitlines():
            print(f"  {line}")

    if args.print:
        compat_findings = _tmuxopts_mod().compatibility_findings(cfg, include_popup=True)
        if compat_findings:
            print()
            _print_install_compat_warnings(compat_findings)
        return EXIT_OK

    if not args.yes:
        print(_("\n这会修改你的全局 tmux 配置（改前会自动备份）。"))
        if not _confirm(_("继续吗？")):
            print(_("已取消，没有改动任何文件。"))
            return EXIT_CANCELLED

    # 确认期间 server 可能已更换；任何安装文件写入前重新预检。
    _tmuxopts_mod().require_format_support(cfg.tmux_extended_keys_format)
    if overrides:
        path = config.save(file_cfg)
        print(_("\n键位已记到 {path}（keys.*），以后在 `atm config` 里改").format(path=path))

    result = _install_mod().apply(plan)

    print(_("\n已写入 {result_conf_path}").format(result_conf_path=result.conf_path))
    if result.backup_path:
        print(_("备份    {result_backup_path}").format(result_backup_path=result.backup_path))
    if result.applied_live:
        print(
            _(
                "已对正在运行的 tmux server 立即生效 —— 不用 reload，直接按 prefix + {args_key} 试"
            ).format(args_key=cfg.keys_pick)
        )
    elif result.live_error:
        print(
            _("对运行中的 server 生效失败：{result_live_error}").format(
                result_live_error=result.live_error
            )
        )
        print(_("（配置已写好，下次起 tmux 或 `prefix + :source-file ~/.tmux.conf` 后生效）"))
    else:
        print(_("当前没有运行中的 tmux server；下次 `tmux new` 时自动生效。"))

    if persist_plan is not None:
        _apply_persist(persist_plan)
    if not args.no_slice:
        _apply_slice(cfg)
    format_confirmed = True
    if opts_plan.enabled or opts_plan.already_installed:
        try:
            opts_result = _tmuxopts_mod().apply(opts_plan)
        except config.ConfigError as exc:
            # 其他安装文件可能已经保存，不声称整个 install 原子回滚。
            print(_("tmux 选项没写进 {path}：{exc}").format(path=plan.conf_path, exc=exc))
            return EXIT_ERROR
        _report_tmuxopts(opts_result)
        # 只有真的写了格式（显式值，或 auto 在 3.5+ 上落成 csi-u）才需要现场确认。
        writes_format = any(a[2] == "extended-keys-format" for a in opts_plan.commands)
        format_confirmed = not writes_format or opts_result.applied_live
    _apply_boot_hook(cfg, conf_path)
    compat_findings = [
        f for f in _tmuxopts_mod().compatibility_findings(cfg, include_popup=True) if not f.blocking
    ]
    if compat_findings:
        print()
        _print_install_compat_warnings(compat_findings)
    if sys.platform.startswith("linux"):
        st_sys = _sys_tune_mod()
        if not st_sys.is_pure_zram_active() or shutil.which("earlyoom") is None:
            print(
                _(
                    "\n提示：运行 `atm sys-tune --dry-run` 可预览并一键配置 "
                    "zram0 + earlyoom + sysctl 防卡死治理。"
                )
            )
    return EXIT_OK if format_confirmed else EXIT_ERROR


def _print_install_compat_warnings(findings: Sequence) -> None:
    print(_("tmux 兼容性提示："))
    for finding in findings:
        prefix = "❌" if finding.blocking else "⚠"
        issue = f"[{finding.issue}] " if finding.issue else ""
        print(f"  {prefix} {issue}{finding.summary}")
        if finding.advice:
            print(_("    建议: {advice}").format(advice=finding.advice))


def _apply_boot_hook(cfg, conf_path: Path | None) -> None:
    """钩子块和 tpm 无关，所以这里无条件按配置落地（`--no-persist` 也不影响）。"""
    persist = _persist_mod()
    try:
        result = persist.apply_boot_hook(cfg, conf_path=conf_path)
    except (OSError, RuntimeError) as exc:
        print(_("\n开机恢复的钩子没写：{exc}").format(exc=exc))
        return
    if not cfg.restore_on_boot:
        print(
            _(
                "\n开机恢复: 关。打开后 resurrect 搭完布局，atm 会把会话串行填回空格子"
                "（套内存闸门、在用的格子跳过）：atm config restore.on-boot true"
            )
        )
        return
    print(_("\n开机恢复: 开"))
    if result.written:
        print(_("已写钩子块 → {path}").format(path=result.conf_path))
        if result.backup_path:
            print(_("备份    {backup}").format(backup=result.backup_path))
    if result.applied_live:
        print(_("已对运行中的 server 生效"))
    elif result.live_error:
        print(_("对运行中的 server 生效失败：{err}").format(err=result.live_error))


def _report_tmuxopts(result) -> None:
    if result.written:
        print(_("\n已写 tmux 选项块 → {path}").format(path=result.conf_path))
        if result.backup_path:
            print(_("备份    {backup}").format(backup=result.backup_path))
    tmuxopts = _tmuxopts_mod()
    if result.disabled:
        print(tmuxopts.disabled_note(result.disabled))
    if result.applied_live:
        print(_("tmux 选项已对运行中的 server 立即生效"))
    elif result.live_error:
        print(_("tmux 选项对运行中的 server 生效失败：{err}").format(err=result.live_error))
    for line in tmuxopts.report_lines(result):
        print(line)


def _apply_slice(cfg) -> None:
    guard = _guard_mod()
    try:
        guard.require_user_manager(cfg)
    except guard.UnsupportedManager as exc:
        print(str(exc))
        return
    if not dispatch_mod.memory_limits_available():
        print(_("\n这台机器拿不到 cgroup，跳过总量闸门 slice。"))
        return
    try:
        path, action = guard.sync(cfg)
    except guard.ReloadFailed as exc:
        print(str(exc))
        return
    high, max_ = guard.resolve_totals(cfg)
    swap_max = guard.resolve_slice_swap_max(cfg)
    if action == "written":
        print(
            _(
                "\n已写总量闸门 {path}"
                "（MemoryHigh={high} / MemoryMax={max_} / MemorySwapMax={swap_max}）"
            ).format(path=path, high=high, max_=max_, swap_max=swap_max)
        )
        print(
            _("所有 atm 启动 / 投递的会话共同受这个总量约束；数在 `atm config` 的 memory.slice-*。")
        )
    elif action == "updated":
        print(
            _(
                "\n总量闸门 {path} 已按配置更新"
                "（MemoryHigh={high} / MemoryMax={max_} / MemorySwapMax={swap_max}）"
            ).format(path=path, high=high, max_=max_, swap_max=swap_max)
        )
    elif action == "kept-user":
        print(_("\n总量闸门 {path} 是你自己写的，不动。").format(path=path))
    else:
        print(_("\n总量闸门 {path} 已是配置里的数，不动。").format(path=path))


def _apply_persist(plan) -> None:
    result = _persist_mod().apply(plan)
    print()
    if result.cloned:
        print(_("已克隆插件：{v0}").format(v0=", ".join(result.cloned)))
    for name, err in result.clone_errors.items():
        print(_("克隆 {name} 失败：{err}").format(name=name, err=err))
    if result.clone_errors:
        print(_("（配置已写好；网络好了在 tmux 里按 prefix + I 让 tpm 补装）"))
    if not result.block_written:
        return
    print(_("已写入持久化块 → {result_conf_path}").format(result_conf_path=result.conf_path))
    if result.backup_path:
        print(_("备份    {result_backup_path}").format(result_backup_path=result.backup_path))
    if tmux.has_server():
        print(_("持久化在下次起 tmux server 时生效；想现在就要：`tmux source-file ~/.tmux.conf`"))
        print(_("（刻意不自动 source —— 那会重跑你整份配置里带副作用的行）"))
    print(_("手动存/恢复：prefix + Ctrl-s / prefix + Ctrl-r；"))
    print(_("自动存档每 10 分钟，只在有客户端 attach 时触发"))


def _cmd_update(args: argparse.Namespace) -> int:
    """升级 atm 自己。先说清楚「你是怎么装的、我准备跑什么」，再动手。"""
    import subprocess

    update = _update_mod()
    info = update.detect()
    current = update.current_version()
    latest = update.latest_version()
    command = update.upgrade_command(info)

    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "current": current,
                    "latest": latest,
                    "updateAvailable": bool(
                        latest and update.version_tuple(latest) > update.version_tuple(current)
                    ),
                    "installer": info.installer.value,
                    "origin": info.origin.value,
                    "detail": info.detail,
                    "command": command,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return EXIT_OK

    print(_("当前 {current}（{v0}）").format(current=current, v0=info.describe()))
    if latest is None:
        print(_("PyPI 最新：查不到（离线或镜像滞后），不影响升级"))
    elif update.version_tuple(latest) > update.version_tuple(current):
        print(_("PyPI 最新：{latest}  ← 有新版本").format(latest=latest))
    else:
        print(_("PyPI 最新：{latest}  已是最新").format(latest=latest))
        if info.origin is update.Origin.GIT:
            print(_("（git 装的会跟 main 最新 commit，可能比 PyPI 发行版还新）"))

    if command is None:
        print()
        print(update.manual_hint(info))
        return EXIT_OK if info.origin is update.Origin.EDITABLE else EXIT_ERROR
    if args.check:
        print(_("\n升级命令：{v0}").format(v0=" ".join(command)))
        return EXIT_OK

    print(_("\n将执行：{v0}").format(v0=" ".join(command)))
    if not args.yes and not _confirm(_("继续吗？")):
        print(_("已取消。"))
        return EXIT_CANCELLED
    # 必须在替换磁盘上的安装包之前计算完提示：升级后当前进程内存里仍是旧模块，
    # 若升级后再做延迟 import（如 health / install / config），会混载新旧版本模块导致崩溃。
    hint = _watch_hint()
    try:
        result = subprocess.run(command, check=False)
    except FileNotFoundError:
        print(_("atm: 找不到 {v0}，请手动升级").format(v0=command[0]), file=sys.stderr)
        return EXIT_ERROR
    if result.returncode != 0:
        print(
            _("atm: 升级命令退出码 {result_returncode}").format(
                result_returncode=result.returncode
            ),
            file=sys.stderr,
        )
        return EXIT_ERROR
    # 新版本在新进程里才看得到；这里的 __version__ 还是老的
    shown = _installed_version_line()
    installed = update.installed_version_from(shown)
    fallback = update.direct_index_command(info)
    if (
        latest
        and installed
        and update.version_tuple(installed) < update.version_tuple(latest)
        and fallback is not None
    ):
        # 升级命令跑完版本没动、而 PyPI 明明有新版：镜像还没同步。直连 PyPI 再来一次。
        print(
            _("升级命令跑完还是 {installed}，但 PyPI 已有 {latest}：").format(
                installed=installed, latest=latest
            )
        )
        print(_("你的包管理器走的索引镜像还没同步到新版本。直连 PyPI 再试："))
        print("  " + " ".join(fallback))
        if not args.yes and not _confirm(_("继续吗？")):
            print(_("已取消。镜像通常几分钟到一小时内追上，届时再 `atm update` 即可。"))
            return EXIT_CANCELLED
        result = subprocess.run(fallback, check=False)
        if result.returncode != 0:
            print(
                _("atm: 直连 PyPI 的升级命令退出码 {code}").format(code=result.returncode),
                file=sys.stderr,
            )
            return EXIT_ERROR
        shown = _installed_version_line()
    print(_("完成：{v0}").format(v0=shown or _("（跑 atm --version 看版本）")))
    if hint:
        print(hint)
    return EXIT_OK


def _watch_hint() -> str | None:
    """卡顿提醒的后台进程没在跑时，告诉用户怎么让它跑起来；在跑 / 用户没装键位块时返回 None。

    `atm update` 只换代码，不重写 ~/.tmux.conf 里的块 —— 从旧版升上来的机器，块里还没有
    `run-shell -b … health --watch` 那一行，要跑一次 `atm install` 才有。
    """
    from . import health
    from . import install as install_mod

    try:
        cfg = _config_mod().load()
        path = Path(cfg.keys_conf_path) if cfg.keys_conf_path else Path.home() / ".tmux.conf"
        text = install_mod._read(path)
    except (OSError, RuntimeError, ValueError):
        return None  # 配置坏了 / 读不了：doctor 别处会报，这里不添乱
    if not install_mod._has_marker(text):
        return None  # 用户没让 atm 管 tmux 配置，不催
    if "health --watch" not in text:
        return _(
            "  卡顿提醒还没装进 tmux：跑一次 `atm install -y`（重写 atm 的键位块并立刻起后台进程）"
        )
    fd = health.try_lock(health.log_path().with_name("watch.lock"))
    if fd is None:
        return None  # 有人拿着锁 = 正在跑
    os.close(fd)
    if not tmux.has_server():
        return None  # 没有 server，下次起 tmux 时会自己拉起
    return _("  卡顿提醒的后台进程没在跑：`atm install -y` 会立刻起一个")


def _installed_version_line() -> str:
    import subprocess

    shown = subprocess.run(["atm", "--version"], capture_output=True, text=True, check=False)
    return (shown.stdout or "").strip()


def _cmd_completion(args: argparse.Namespace) -> int:
    from . import completion

    config = _config_mod()
    print(
        completion.render(
            args.shell,
            _build_parser(),
            config_keys=tuple(config.KEYS),
            sources=tuple(s.value for s in Source),
        ),
        end="",
    )
    return EXIT_OK


def _apply_config_changes(old, new, *, format_requested: bool = False) -> int:
    sync = _sync_mod()
    if sync.requires_format_confirmation(old, new, format_requested=format_requested):
        result = sync.apply_changes_checked(old, new, format_requested=format_requested)
        for note in result.notes:
            print(note)
        return EXIT_OK if result.format_confirmed else EXIT_ERROR
    for note in sync.apply_changes(old, new):
        print(note)
    return EXIT_OK


def _cmd_config(args: argparse.Namespace) -> int:
    config = _config_mod()
    if args.path:
        print(config.config_path())
        return EXIT_OK
    if args.reset:
        old_cfg = config.load_file()
        path = config.config_path()
        if path.exists():
            path.unlink()
            print(_("已删 {path}，全部恢复默认").format(path=path))
        else:
            print(_("本来就是默认，没有配置文件"))
        for note in _sync_mod().apply_changes(old_cfg, config.Config()):
            print(note)
        return EXIT_OK
    try:
        cfg, sources = config.load_with_sources()
        if args.json and not (args.key or args.unset):
            print(json.dumps(config.to_json(cfg, sources), ensure_ascii=False, indent=2))
            return EXIT_OK
        if args.unset:
            old_cfg = config.load_file()
            cfg = config.unset_value(old_cfg, args.unset)
            _sync_mod().validate_changes(old_cfg, cfg)
            path = config.save(cfg)
            print(_("{args_unset} 已恢复默认 → {path}").format(args_unset=args.unset, path=path))
            return _apply_config_changes(old_cfg, cfg)
        if args.key and args.value is None:
            raise config.ConfigError(
                _("要给 {args_key} 一个值，比如 `atm config {args_key} 4G`").format(
                    args_key=args.key
                )
            )
        if args.key:
            old_cfg = config.load_file()
            cfg = config.set_value(old_cfg, args.key, args.value)
            # 显式 setter 是一次新请求，即使上次失败后 TOML 已保存相同值。
            format_requested = args.key == "tmux.extended-keys-format"
            _sync_mod().validate_changes(old_cfg, cfg, format_requested=format_requested)
            path = config.save(cfg)
            print(f"{args.key} = {args.value} → {path}")
            rc = _apply_config_changes(old_cfg, cfg, format_requested=format_requested)
            if (
                old_cfg == cfg
                and args.key.startswith("tmux.")
                and not _sync_mod().requires_format_confirmation(
                    old_cfg, cfg, format_requested=format_requested
                )
            ):
                for finding in _tmuxopts_mod().compatibility_findings(cfg):
                    if not finding.blocking:
                        print(_tmuxopts_mod().format_compatibility_note(finding))
            return rc
    except config.ConfigError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not args.show and sys.stdin.isatty() and sys.stdout.isatty():
        from . import config_tui

        return config_tui.run_config_editor()
    print(config.describe(cfg, sources))
    return EXIT_OK


def _cmd_launch(args: argparse.Namespace) -> int:
    """`atm claude …`：套上闸门后 exec 过去。进程被替换，退出码和 tty 都是 claude 自己的。"""
    config = _config_mod()
    program = args.program
    found = config.resolve_program(program)
    if found is None:
        print(_("atm: PATH 里没有 {program}").format(program=program), file=sys.stderr)
        return EXIT_ERROR
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    limit = cfg.memory_limit()
    argv = config.launch_argv(found, list(args.args), cfg)
    if argv[0] != found and config.resolve_program(argv[0]) is None:
        # systemd-run 不在 PATH 上（非 systemd 环境）：退回裸跑，但要说一声，别让人以为限了。
        print(_("atm: 找不到 {v0}，本次不套内存闸门").format(v0=argv[0]), file=sys.stderr)
        argv = [found, *args.args]
    env_pairs = _toolchain_env(cfg, memory=limit)
    prev_env = {k: os.environ.get(k) for k, _ in env_pairs}
    try:
        for k, v in env_pairs:
            os.environ[k] = v
        os.execvp(argv[0], argv)
    finally:
        # 真实 execvp 成功后不会回到这里；测试中 monkeypatch execvp 时还原环境防止串扰。
        for k, old in prev_env.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
    return EXIT_ERROR  # execvp 成功不会回来


def _cmd_uninstall(args: argparse.Namespace) -> int:
    cfg = _config_mod().load_file()
    conf_path = args.conf or (
        Path(cfg.keys_conf_path) if cfg.keys_conf_path else Path.home() / ".tmux.conf"
    )
    if not args.yes:
        print(
            _("将从 {conf_path} 移除 atm 的绑定块（marker 之外的内容一律不动）。").format(
                conf_path=conf_path
            )
        )
        if not _confirm(_("继续吗？")):
            print(_("已取消。"))
            return EXIT_CANCELLED

    removed, backup = _install_mod().remove(conf_path)
    removed_persist, backup_persist = _persist_mod().remove(conf_path)
    removed_hook, backup_hook = _persist_mod().remove_boot_hook(conf_path)
    removed_opts, backup_opts = _tmuxopts_mod().remove(conf_path)
    slice_name = cfg.memory_slice
    guard = _guard_mod()
    reload_note: str | None = None
    try:
        removed_slice = guard.remove(slice_name)
    except guard.ReloadFailed as exc:
        # 单元文件已经删了，只是 daemon-reload 没成功。这不该让整条 uninstall 失败、
        # 也不该把上面「删了哪些块」的汇总吞掉 —— 照常汇总，末尾附一句实情。
        removed_slice, reload_note = True, str(exc)
    if not (removed or removed_persist or removed_opts or removed_slice or removed_hook):
        print(_("没找到 atm 写的任何东西（键位块 / 持久化块 / tmux 选项块 / slice），无需移除。"))
        return EXIT_OK
    if removed:
        print(_("已从 {conf_path} 移除键位块").format(conf_path=conf_path))
        if backup:
            print(_("备份 {backup}").format(backup=backup))
        print(_("已解绑的键位在下次启动 tmux 时消失（当前 server 可手动 `unbind-key`）。"))
    if removed_persist:
        print(
            _(
                "已从 {conf_path} 移除持久化块（~/.tmux/plugins 里已克隆的插件没动，不要了自己 rm）"
            ).format(conf_path=conf_path)
        )
        if backup_persist:
            print(_("备份 {backup_persist}").format(backup_persist=backup_persist))
    if removed_hook:
        print(_("已从 {conf_path} 移除开机恢复的钩子块").format(conf_path=conf_path))
        if backup_hook:
            print(_("备份 {backup}").format(backup=backup_hook))
    if removed_opts:
        print(
            _(
                "已从 {conf_path} 移除 tmux 选项块"
                "（运行中的 server 上 mouse / focus-events 保持现状）"
            ).format(conf_path=conf_path)
        )
        if backup_opts:
            print(_("备份 {backup_opts}").format(backup_opts=backup_opts))
    if removed_slice:
        print(_("已删总量闸门 {slice_name}（只删 atm 自己写的那份）").format(slice_name=slice_name))
    if reload_note:
        print(reload_note)
    return EXIT_OK


def _confirm(prompt: str) -> bool:
    """非交互环境（管道 / CI）一律当「否」—— 不能默默改用户的全局配置。"""
    if not sys.stdin.isatty():
        print(_("{prompt} 非交互环境，默认取消。要无人值守请加 --yes。").format(prompt=prompt))
        return False
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


# ---------------------------------------------------------------- helpers


def _report_guard() -> bool:
    """返回 False 表示配置本身有错（doctor 该非零退出）；机器不支持 cgroup 不算错。"""
    config = _config_mod()
    guard = _guard_mod()
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"  ❌ {exc}")
        return False
    if not dispatch_mod.memory_limits_available():
        print(
            _(
                "  cgroup: 不可用（无 systemd user manager 或 memory 控制器未 delegate）"
                "—— 一切限制被忽略"
            )
        )
        return True
    if not cfg.memory_enabled:
        print(_("  已关闭（memory.enabled=false）"))
        return True
    high, max_ = dispatch_mod.resolve_session_limits(cfg.memory_high, cfg.memory_max)
    swap_resolved = dispatch_mod.resolve_session_swap_max(cfg.memory_swap_max)
    swap_label = (
        f"{swap_resolved} (auto)"
        if cfg.memory_swap_max.strip().lower() == "auto"
        else swap_resolved
    )
    auto = _("auto，按物理内存算；") if "auto" in (cfg.memory_high, cfg.memory_max) else ""
    print(
        _(
            "  单会话: MemoryHigh={high} MemoryMax={max_} MemorySwapMax={swap_max}"
            "（{auto}atm claude / 投递时套）"
        ).format(high=high, max_=max_, swap_max=swap_label, auto=auto)
    )
    st = guard.status(cfg.memory_slice)
    exp_high, exp_max = guard.resolve_totals(cfg)
    exp_swap = guard.resolve_slice_swap_max(cfg)
    if st.exists:
        who = _("atm 写的") if st.ours else _("用户自己的")
        swap_part = f" MemorySwapMax={st.swap_max}" if st.swap_max is not None else ""
        print(
            _(
                "  总量 {st_name}: MemoryHigh={st_high} MemoryMax={st_max}{swap_part}（{who}）"
            ).format(
                st_name=st.name,
                st_high=st.high,
                st_max=st.max,
                swap_part=swap_part,
                who=who,
            )
        )
        if st.ours and (st.high, st.max, st.swap_max) != (exp_high, exp_max, exp_swap):
            print(
                _(
                    "  ⚠ 总量单元与当前配置/默认策略不一致（期望 MemoryHigh={high}"
                    " MemoryMax={max_} MemorySwapMax={swap_max}）—— 跑 atm install 同步更新"
                ).format(high=exp_high, max_=exp_max, swap_max=exp_swap)
            )
    else:
        print(
            _(
                "  总量 {st_name}: ❌ 单元不存在 —— systemd "
                "会建一个无限制的同名 slice，总量闸门形同虚设。跑 atm install 补上"
            ).format(st_name=st.name)
        )
    no_swap = dispatch_mod.swap_total_bytes() == 0 or dispatch_mod.is_zero_size(swap_resolved)
    finite_high = high.lower() != "infinity" or (
        st.exists and st.high is not None and st.high.lower() != "infinity"
    )
    if no_swap and finite_high:
        print(
            _(
                "  ⚠ 当前无 swap 但设置了有限 MemoryHigh："
                "匿名堆超限时可能反复驱逐代码页导致磁盘 IO 100%，建议改为 auto / infinity"
            )
        )
    print(_("  直接敲 claude / codex 不受以上任何限制；要限就用 atm claude / atm codex"))
    _report_pressure(cfg.memory_slice)
    return True


def _report_pressure(slice_name: str) -> None:
    """有没有会话**正在**被节流。

    这是 2026-09-10 那次「一个 pane 卡死」补的洞：原来 doctor 只报「闸门是多少」，
    不报「有没有生效」。而 MemoryHigh 生效的样子就是进程活着、不报错、慢到像卡死 ——
    不主动说出来，用户根本无从下手。
    """
    scopes = dispatch_mod.scope_pressure(slice_name)
    if not scopes:
        return
    print(_("  在跑的会话: {n} 个（{slice_name} 里）").format(n=len(scopes), slice_name=slice_name))

    # 先报总量那一层。小内存机器上先撞上限的往往是它，而不是某一个会话 ——
    # 只报单个 scope 会得出「没有会话撞过软上限」，而实际上每一个都在被回收拖慢。
    total = dispatch_mod.slice_pressure(slice_name)
    if total is not None and total.throttled:
        state = (
            _("⚠ 合计仍在总量软上限之上，slice 里每个会话都在被回收拖慢")
            if total.over_high
            else _("曾撞到过")
        )
        print(
            _("  节流(总量): 合计 {cur}M / 软上限 {high}M，high 事件 {n} 次 —— {state}").format(
                cur=total.current >> 20,
                high=(total.high or 0) >> 20,
                n=total.high_events,
                state=state,
            )
        )
        if total.over_high:
            print(
                _(
                    "  → 总量这一层调大等于放弃「防机器整体死掉」。先考虑少开几个会话；"
                    "确实要放宽用 atm config memory.slice-high"
                )
            )

    hot = [s for s in scopes if s.throttled]
    if not hot:
        if total is None or not total.throttled:
            print(_("  节流: 没有会话撞过软上限"))
        return
    for s in sorted(hot, key=lambda s: s.high_events, reverse=True):
        state = _("⚠ 此刻仍在软上限之上，正被同步回收拖慢") if s.over_high else _("曾撞到过")
        print(
            _("  节流: {name} 用了 {cur}M / 软上限 {high}M，high 事件 {n} 次 —— {state}").format(
                name=s.name,
                cur=s.current >> 20,
                high=(s.high or 0) >> 20,
                n=s.high_events,
                state=state,
            )
        )
    if any(s.over_high for s in hot):
        print(
            _(
                "  → 立刻解开：systemctl --user set-property <上面那个 scope> "
                "MemoryHigh=infinity MemoryMax=infinity"
            )
        )
        print(_("  → 以后不再撞：atm config memory.high auto（或写死一个更大的数）"))


def _report_persist(st) -> None:
    print(
        _("  配置块: {v0}").format(
            v0=_("已装") if st.block_installed else _("未装（atm install 会一起装）")
        )
    )
    if st.plugins_missing:
        missing = ", ".join(st.plugins_missing)
        print(
            _("  插件缺: {missing}（在 tmux 里按 prefix + I，或重跑 atm install）").format(
                missing=missing
            )
        )
    else:
        print(_("  插件: {v0} 都在").format(v0=", ".join(st.plugins_present)))
    if st.autosave_hooked is None:
        print(_("  自动存档钩子: server 没起来，查不了"))
    elif st.autosave_hooked:
        print(_("  自动存档钩子: 在 status-right 里，正常"))
    else:
        print(
            _(
                "  自动存档钩子: ❌ 不在 status-right 里 —— "
                "continuum 加载时机器上还有别的 tmux server 就会静默跳过。"
                " 关掉多余的 server（含 -L 隔离 socket）后重起主 server"
            )
        )
    if st.last_save:
        import datetime as _dt

        when = _dt.datetime.fromtimestamp(st.last_save.resolve().stat().st_mtime)
        print(_("  最近存档: {when:%Y-%m-%d %H:%M}").format(when=when))
        _report_save_contents(st.last_save)
    else:
        print(_("  最近存档: 还没有"))
    _report_boot_restore()


def _report_save_contents(path: Path) -> None:
    """存档里有 AI CLI 在跑、`atm restore` 却一条都认不出 —— 那恢复就是个空操作，必须报出来。

    2026-09-15 真机：格子里全是 `claude -r github` 这类短参数 + 会话名，atm 只认 `--resume <id>`，
    每份存档都解析出 0 条，而 doctor 只报了「最近存档: 12:04」，看上去一切正常。
    """
    restore = _restore_mod()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    running = restore.count_ai_panes(text)
    if not running:
        return
    usable = len(restore.parse_save(text))
    # 只说「命令行里有没有会话引用」：带了引用也不保证索引里能唯一对上，那要到 restore 的计划里看
    if usable >= running:
        print(_("  存档里的 AI 会话: {n} 个格子，命令行里都带着会话 id / 会话名").format(n=running))
        return
    print(
        _(
            "  存档里的 AI 会话: ❌ {n} 个格子只有 {usable} 个的命令行里带会话 id / 会话名 —— "
            "其余没带恢复参数（比如直接敲 claude），"
            "或者存档里的命令行已经损坏，atm restore 恢复不了"
        ).format(n=running, usable=usable)
    )


def _report_boot_restore() -> None:
    """开机恢复没有终端，做没做、为什么没做只能在这里看。关着就一句带过。"""
    restore = _restore_mod()
    config = _config_mod()
    try:
        cfg = config.load()
    except config.ConfigError:
        return  # 配置本身有错的话 _report_guard 已经报过了，这里不重复
    if not cfg.restore_on_boot:
        print(_("  开机恢复: 关（atm config restore.on-boot true 打开）"))
        return
    gate = restore.boot_gate(cfg)
    print(
        _("  开机恢复: 开，下限 {floor}；{state}").format(
            floor=cfg.restore_min_available,
            state=_("闸门通过") if gate.ok else gate.reason,
        )
    )
    _report_boot_hook(cfg)
    log = restore.log_path()
    if log.exists():
        print(_("  开机恢复日志: {path}").format(path=log))


def _report_boot_hook(cfg) -> None:
    """配置说开着,钩子却不在 —— 必须报出来。

    2026-09-12 真机上就是这样:`restore.on-boot = true` 在配置里,钩子既不在 ~/.tmux.conf
    也不在活着的 server 上(用户自己管 tpm,atm 跳过整个块)。而 doctor 当时只报「开」,
    用户以为它在工作。和 PR #32 同一类:不要声称没验证过的事。
    """
    if not tmux.is_installed() or not tmux.has_server():
        return  # server 没起来查不了，不猜
    try:
        live = tmux.run(["show-options", "-gqv", "@resurrect-hook-post-restore-all"]).strip()
    except tmux.TmuxError:
        return
    if "restore --boot" in live:
        print(_("  开机恢复的钩子: 已在运行中的 server 上"))
        return
    print(_("  开机恢复的钩子: ❌ 不在运行中的 server 上 —— 跑一次 `atm install` 补上"))


def _report_root(name: str, root: Path, count: int) -> None:
    status = _("存在") if root.is_dir() else _("不存在")
    print(
        _("  {name} {root}: {status}，{count} 个会话文件").format(
            name=name, root=root, status=status, count=count
        )
    )


def _print_source_breakdown(result: SessionIndex) -> None:
    for source in Source:
        count = sum(1 for e in result.entries if e.source is source)
        print(f"  {source.value}: {count}")


def _load_entries(args: argparse.Namespace) -> tuple[SessionEntry, ...]:
    source = Source(args.source) if getattr(args, "source", None) else None
    cwd = getattr(args, "cwd", None)
    if getattr(args, "here", False):
        cwd = str(Path.cwd())

    result = index_mod.build(
        use_cache=not getattr(args, "no_cache", False),
        sources={source} if source else None,
    )
    filtered = index_mod.filter_with_stats(
        result.entries,
        source=source,
        cwd_prefix=cwd,
        include_noise=getattr(args, "all", False),
        include_oneshot=not getattr(args, "no_oneshot", False),
        only_oneshot=getattr(args, "oneshot_only", False),
    )
    if filtered.hidden_noise:
        print(
            _("（已隐藏 {filtered_hidden_noise} 条机器生成的一次性调用，--all 可显示）").format(
                filtered_hidden_noise=filtered.hidden_noise
            ),
            file=sys.stderr,
        )
    return filtered.entries


def _resolve_target(
    args: argparse.Namespace, entry: SessionEntry, *, interactive: bool = True
) -> DispatchTarget | None:
    """把命令行参数（或交互选择）翻译成投递目标。"""
    direction = (
        SplitDirection.VERTICAL if getattr(args, "vertical", False) else SplitDirection.HORIZONTAL
    )

    if getattr(args, "print", False):
        return DispatchTarget.print_only()
    if getattr(args, "pane", None):
        return DispatchTarget.existing(args.pane)
    if getattr(args, "window", False):
        return DispatchTarget.window()
    if getattr(args, "split", False):
        return DispatchTarget.split(tmux.current_pane_id(), direction)

    if not tmux.has_server():
        # 不在 tmux 里就退化成打印，别硬报错。
        return DispatchTarget.print_only()

    if not interactive:
        return DispatchTarget.split(tmux.current_pane_id(), direction)

    return _pick_target(entry, direction)


def _pick_target(entry: SessionEntry, direction: SplitDirection) -> DispatchTarget | None:
    """第二步：选投到哪个 pane。"""
    try:
        panes = tmux.list_panes()
    except tmux.TmuxError:
        panes = ()

    current = tmux.current_pane_id()
    options: list[_tui().PickerOption] = []
    for pane in panes:
        # 当前 pane 也留在列表里、只是标出来，不排除掉：
        # 从 display-popup 里跑时 TMUX_PANE 指向哪个 pane 没有实测结论，
        # 排除它可能恰好把用户最想投的那个格子给藏了。
        marker = _(" ←当前") if pane.id == current else ""
        options.append(
            _tui().PickerOption(
                key=pane.id,
                label=f"{pad_display(pane.id, 5)} {pad_display(pane.label + marker, 22)}",
                detail=_pane_detail(pane),
            )
        )

    options.append(
        _tui().PickerOption(
            key="__split_h__", label=_("新分一格：左右分 ┃"), detail="split-window -h"
        )
    )
    options.append(
        _tui().PickerOption(
            key="__split_v__", label=_("新分一格：上下分 ━"), detail="split-window -v"
        )
    )
    options.append(
        _tui().PickerOption(key="__window__", label=_("新开一个 window"), detail="new-window")
    )
    options.append(_tui().PickerOption(key="__print__", label=_("只打印命令"), detail=_("不投递")))

    size_note = dispatch_mod.size_label(entry)
    suffix = f"  [{size_note} ⚠]" if size_note else ""
    title = _("把「{v0}」{suffix} 投到哪里？").format(
        v0=truncate_display(entry.title, 44), suffix=suffix
    )
    choice = _tui().pick_option(options, title=title)
    if choice is None:
        return None
    if choice.key == "__split_h__":
        return DispatchTarget.split(current, SplitDirection.HORIZONTAL)
    if choice.key == "__split_v__":
        return DispatchTarget.split(current, SplitDirection.VERTICAL)
    if choice.key == "__window__":
        return DispatchTarget.window()
    if choice.key == "__print__":
        return DispatchTarget.print_only()
    return DispatchTarget.existing(choice.key)


def _pane_detail(pane: Pane) -> str:
    state = "idle" if pane.is_idle_shell else f"busy:{pane.current_command}"
    return f"[{state}] {truncate_display(pane.current_path, 40)}"


def _memory_limit(args: argparse.Namespace) -> dispatch_mod.MemoryLimit | None:
    """决定这次投递要不要套内存闸门。

    默认套。拿不到 cgroup 支持时**静默降级为不套** —— 没闸门也比投不出去强。
    """
    if getattr(args, "no_mem_limit", False):
        return None
    cfg = _config_mod().load()
    base = cfg.memory_limit()  # 已经考虑了 memory.enabled 和机器支持
    if base is None:
        return None
    config = _config_mod()
    high = getattr(args, "mem_high", None)
    max_ = getattr(args, "mem_max", None)
    # 命令行给的值走和 atm config 同一套校验：`--mem-high lots` 不该等到 systemd-run 才报错
    # 命令行也接受 auto，和 atm config 同一套写法；auto 交给 resolve_session_limits
    high, max_ = dispatch_mod.resolve_session_limits(high or base.high, max_ or base.max)
    high = config.validate_size("--mem-high", high)
    max_ = config.validate_size("--mem-max", max_)
    return dispatch_mod.MemoryLimit(
        high=high, max=max_, swap_max=base.swap_max, slice_name=base.slice_name, user=base.user
    )


def _toolchain_env(
    cfg=None, *, memory: dispatch_mod.MemoryLimit | None = None
) -> tuple[tuple[str, str], ...]:
    """按配置与当下实时系统负载计算要注入的工具链环境变量（出错绝不阻塞启动）。"""
    config = _config_mod()
    if cfg is None:
        try:
            cfg = config.load()
        except config.ConfigError:
            return ()
    try:
        return _toolchain_mod().plan_for_config(cfg, memory=memory).env
    except (ValueError, OSError):
        return ()


def _cmd_env(args: argparse.Namespace) -> int:
    config = _config_mod()
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR
    tc = _toolchain_mod()
    plan = tc.plan_for_config(cfg, mode_override=args.mode)
    if args.json:
        print(json.dumps(plan.to_json(), ensure_ascii=False, indent=2))
        return EXIT_OK
    if args.explain:
        print(tc.format_explain(plan))
        return EXIT_OK
    rendered = tc.render_shell(plan, shell=args.shell)
    if rendered:
        print(rendered)
    return EXIT_OK


def _reexec_sys_tune_as_root(args: argparse.Namespace, cfg_path: Path) -> int:
    import subprocess

    sudo_bin = shutil.which("sudo")
    if sudo_bin is None:
        print(_("atm: 需要 root 权限执行系统配置，但找不到 sudo，请以 root 重跑"), file=sys.stderr)
        return EXIT_ERROR
    cmd = [
        sudo_bin,
        sys.executable,
        "-m",
        "atm",
        "sys-tune",
        "--yes",
        "--as-root",
        "--config-file",
        str(cfg_path),
    ]
    if args.uninstall:
        cmd.append("--uninstall")
        if args.stop_zram:
            cmd.append("--stop-zram")
    else:
        if args.zram_gib is not None:
            cmd.extend(["--zram-gib", str(args.zram_gib)])
        if args.zram_alg and args.zram_alg != "auto":
            cmd.extend(["--zram-alg", args.zram_alg])
        if args.keep_disk_swap:
            cmd.append("--keep-disk-swap")
        for p in args.protect or ():
            cmd.extend(["--protect", p])
        if args.no_zram:
            cmd.append("--no-zram")
        if args.no_earlyoom:
            cmd.append("--no-earlyoom")
        if args.no_sysctl:
            cmd.append("--no-sysctl")
    if args.json:
        cmd.append("--json")
    res = subprocess.run(cmd, check=False)
    return res.returncode


def _report_system_and_toolchain(sys_info: dict, tc_info: dict) -> None:
    swaps = sys_info.get("swaps") or []
    zram_devs = [s for s in swaps if s.get("isZram")]
    disk_devs = [s for s in swaps if not s.get("isZram")]
    if zram_devs and not disk_devs:
        z_gib = sum(s["sizeKib"] for s in zram_devs) / (1024 * 1024)
        print(_("  zram / swap: zram0 {gib:.1f} GiB（纯内存压缩，无磁盘 swap）").format(gib=z_gib))
    elif disk_devs:
        names = ", ".join(s["path"] for s in disk_devs)
        print(
            _(
                "  zram / swap: ⚠ 检测到磁盘 swap（{names}）"
                "—— 建议设为纯内存 zram0（`atm sys-tune`）"
            ).format(names=names)
        )
    else:
        print(_("  zram / swap: 未启用 zram0（运行 `atm sys-tune --dry-run` 查看防卡死治理方案）"))

    eo = sys_info.get("earlyoom") or {}
    if eo.get("installed"):
        state = _("运行中") if eo.get("active") else _("未运行")
        ver = eo.get("version") or "earlyoom"
        flag = "--ignore" if eo.get("supportsIgnore") else "--avoid"
        print(
            _("  earlyoom: {state}（{ver}，支持 {flag}）").format(state=state, ver=ver, flag=flag)
        )
    else:
        print(_("  earlyoom: 未安装（运行 `atm sys-tune` 可自动安装并配置 AI 会话保护）"))

    m_psi = sys_info.get("memoryPsi")
    i_psi = sys_info.get("ioPsi")
    if m_psi or i_psi:
        m10 = m_psi["someAvg10"] if m_psi else 0.0
        i10 = i_psi["someAvg10"] if i_psi else 0.0
        warn = _("  ⚠ 压力偏高") if (m10 >= 10.0 or i10 >= 10.0) else ""
        print(
            _("  全局 PSI (avg10): memory={m10:.1f}%  io={i10:.1f}%{warn}").format(
                m10=m10, i10=i10, warn=warn
            )
        )

    root_pct = sys_info.get("rootDiskUsedPct")
    if root_pct is not None and root_pct >= 85:
        print(_("  ⚠ 根分区已用 {pct}%，注意清理镜像/模型缓存").format(pct=root_pct))

    wslcfg = sys_info.get("wslconfig")
    if wslcfg and wslcfg.get("swap") not in (None, "0"):
        print(
            _(
                "  ⚠ Windows .wslconfig 当前 swap={val}，建议改为 swap=0 后择机 wsl --shutdown"
            ).format(val=wslcfg["swap"])
        )

    mode = tc_info.get("mode", "auto")
    if mode == "off":
        print(_("  编译工具链优化: 关（toolchain.mode=off）"))
    else:
        env_map = tc_info.get("env") or {}
        jobs = tc_info.get("parallelJobs", 0)
        budget = tc_info.get("effectiveBudgetMib", 0)
        node_v = env_map.get("NODE_OPTIONS", "")
        mvn_v = env_map.get("MAVEN_OPTS", "")
        print(
            _(
                "  编译工具链优化（{mode}）: 实时预算 {budget} MiB / 并行 {jobs} 作业（{summary}）"
            ).format(
                mode=mode,
                budget=budget,
                jobs=jobs,
                summary=" ".join(p for p in (node_v, mvn_v) if p) or _("沿用环境覆盖"),
            )
        )
        print(_('  → 完整参数与理由：`atm env --explain`；普通终端复用：`eval "$(atm env)"`'))


def _cmd_sys_tune(args: argparse.Namespace) -> int:
    config = _config_mod()
    st = _sys_tune_mod()
    cfg_path = args.config_file or config.config_path()
    try:
        cfg = config.load(cfg_path)
    except config.ConfigError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.status:
        snap = st.probe_host()
        if args.json:
            print(json.dumps(snap.to_json(), ensure_ascii=False, indent=2))
            return EXIT_OK
        print(_("== 系统防卡死状态 =="))
        tc_plan = _toolchain_mod().plan_for_config(cfg)
        _report_system_and_toolchain(snap.to_json(), tc_plan.to_json())
        return EXIT_OK

    if args.uninstall:
        managed = [
            Path("/") / rel
            for rel in (
                st.REL_ZRAM_SERVICE,
                st.REL_ZRAM_SCRIPT,
                st.REL_ZRAM_ENV,
                st.REL_SYSCTL_CONF,
                st.REL_EARLYOOM_ENV,
            )
            if (Path("/") / rel).exists() and st.is_managed_file(Path("/") / rel)
        ]
        orig_earlyoom = Path("/") / st.REL_EARLYOOM_ORIG
        if args.dry_run:
            if args.json:
                print(
                    json.dumps(
                        {
                            "dryRun": True,
                            "uninstall": True,
                            "wouldRemove": [str(p) for p in managed],
                            "wouldRestore": [str(Path("/") / st.REL_EARLYOOM_ENV)]
                            if orig_earlyoom.exists()
                            else [],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return EXIT_OK
            if not managed and not orig_earlyoom.exists():
                print(_("未发现任何 atm sys-tune 托管的系统文件，无需回滚。"))
                return EXIT_OK
            print(_("将回滚以下 atm sys-tune 托管文件:"))
            for p in managed:
                print(f"  - {p}")
            if orig_earlyoom.exists():
                print(
                    _("将恢复原配置: {src} → {dst}").format(
                        src=orig_earlyoom, dst=Path("/") / st.REL_EARLYOOM_ENV
                    )
                )
            return EXIT_OK

        if not args.yes:
            if not managed and not orig_earlyoom.exists():
                print(_("未发现任何 atm sys-tune 托管的系统文件，无需回滚。"))
                return EXIT_OK
            print(_("将卸载 atm sys-tune 写入的系统防卡死配置（用户手写文件不动）。"))
            if not _confirm(_("继续吗？")):
                print(_("已取消。"))
                return EXIT_CANCELLED

        if os.geteuid() != 0 and not args.as_root:
            return _reexec_sys_tune_as_root(args, cfg_path)

        un = st.uninstall_sys_tune(stop_zram=args.stop_zram)
        if args.json:
            print(json.dumps(un.to_json(), ensure_ascii=False, indent=2))
            return EXIT_OK if un.ok else EXIT_ERROR
        for note in un.notes:
            print(note)
        for p in un.removed_files:
            print(_("已移除 {p}").format(p=p))
        for p in un.restored_files:
            print(_("已恢复 {p}").format(p=p))
        if not un.removed_files and not un.restored_files:
            print(_("未发现任何 atm sys-tune 托管的系统文件，无需回滚。"))
        return EXIT_OK if un.ok else EXIT_ERROR

    snap = st.probe_host()
    try:
        plan = st.build_plan(
            snap,
            cfg,
            enable_zram=not args.no_zram,
            enable_earlyoom=not args.no_earlyoom,
            enable_sysctl=not args.no_sysctl,
            zram_gib=args.zram_gib,
            zram_alg=args.zram_alg,
            disable_disk_swap=not args.keep_disk_swap,
            extra_protect=args.protect or (),
        )
    except ValueError as exc:
        print(f"atm: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.dry_run:
        if args.json:
            print(json.dumps({"dryRun": True, **plan.to_json()}, ensure_ascii=False, indent=2))
            return EXIT_OK
        print(st.format_plan(plan))
        return EXIT_OK

    if not args.as_root:
        print(st.format_plan(plan))
        if not args.yes and not _confirm(_("\n以上操作需要 root 权限（sudo），继续吗？")):
            print(_("已取消，未改动任何系统文件。"))
            return EXIT_CANCELLED

    if os.geteuid() != 0 and not args.as_root:
        return _reexec_sys_tune_as_root(args, cfg_path)

    res = st.apply_plan(plan)
    if args.json:
        print(json.dumps(res.to_json(), ensure_ascii=False, indent=2))
        return EXIT_OK if res.ok else EXIT_ERROR
    for note in res.notes:
        print(note)
    for err in res.errors:
        print(f"atm: {err}", file=sys.stderr)
    if res.ok and cfg.memory_swap_max.strip() == "0" and st.is_pure_zram_active():
        print(
            _(
                "\n提示：已启用纯内存 zram0，可按需运行 `atm config memory.swap-max auto` "
                "允许闲置旧会话冷页进纯内存压缩（零磁盘 IO）。"
            )
        )
    return EXIT_OK if res.ok else EXIT_ERROR


def _do_dispatch(
    entry: SessionEntry,
    target: DispatchTarget,
    *,
    force: bool,
    memory: dispatch_mod.MemoryLimit | None = None,
) -> int:
    notice = dispatch_mod.size_notice(entry)
    if notice:
        print(notice, file=sys.stderr)
    result = dispatch_mod.dispatch(
        entry, target, force=force, memory=memory, env=_toolchain_env(memory=memory)
    )
    if target.kind is TargetKind.PRINT:
        print(result.command.shell_line())
    else:
        print(result.describe(), file=sys.stderr)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
