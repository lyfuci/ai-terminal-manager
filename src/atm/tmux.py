"""tmux 交互层。

只用**公开的命令行接口**（`tmux list-panes` / `send-keys` / `split-window` …）。
绝不碰 `/tmp/tmux-<UID>/default` 那个 unix socket —— 那是二进制的、未文档化的、
版本间会变的内部协议（见 README-cn.md「已知的坑」第 3 条）。

控制模式 `-CC` 这里也用不上：atm 不托管终端输出，只是往已有 pane 里投一行命令，
所以连状态机都不需要。
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from enum import StrEnum

from .i18n import _
from .tmux_compat import TmuxVersion, parse_tmux_version

# 侧栏 pane 给自己打的标记（tmux 的 pane 级用户选项）。
# 用选项而不是靠 pane_title / 命令名识别：标题会被里面跑的程序改掉，
# 命令名在 `uv run atm` 和 `python -m atm` 两种起法下不一样。
# 实测（tmux 3.6）`#{@atm_sidebar}` 在 list-panes 的格式串里能直接读到。
SIDEBAR_OPTION = "@atm_sidebar"
# 后台同步的 AI 格子实时标题（tmux pane 级用户选项）；非 AI 格子留空，边框仅显示编号。
TITLE_OPTION = "@atm_title"


def pane_border_format(*, health_option: str = "@atm_health") -> str:
    """pane 顶边格式：左侧编号 + AI 会话标题（非 AI 格子不显示标题），右侧健康状态。"""
    return (
        "#{?pane_active,#[reverse],}#{pane_index}#[default]"
        f"#{{?#{{{TITLE_OPTION}}}, #{{=/40/…:{TITLE_OPTION}}},}}"
        f"#[align=right]#{{{health_option}}} "
    )


# 用 \x1f (unit separator) 当分隔符：pane 标题和路径里可能有 | 或 tab，但不会有控制字符。
log = logging.getLogger(__name__)

_SEP = "\x1f"
# tmux 3.4 把 _SEP 转义成这 4 个字面字符打出来；3.6 输出原字节。见 `_split_fields`。
_SEP_ESCAPED = "\\037"
_PANE_FORMAT = _SEP.join(
    [
        "#{pane_id}",
        "#{session_name}",
        "#{window_index}",
        "#{window_name}",
        "#{pane_index}",
        "#{pane_current_command}",
        "#{pane_current_path}",
        "#{pane_active}",
        "#{pane_in_mode}",
        "#{window_active}",
        "#{pane_width}",
        "#{pane_height}",
        "#{pane_title}",
        # ↓ 2026-09-02 侧栏加的三个。放在**末尾**：解析按位置取字段，老字段的下标不变。
        "#{window_id}",
        "#{pane_last}",
        f"#{{{SIDEBAR_OPTION}}}",
        # ↓ 2026-09-18 格子健康要从 pane 的进程找到它的 cgroup。
        "#{pane_pid}",
        # ↓ 2026-11-28 AI 格子实时标题（@atm_title）。
        f"#{{{TITLE_OPTION}}}",
    ]
)
_PANE_FIELDS = 18

# 往这些命令里投 send-keys 是安全的（它们在等一行输入）。
# 别的（vim / claude / codex 本身 / less）说明那个 pane 正忙，投进去会被当成对话内容。
# 我们投递的是 POSIX 语法：`cd '<路径>' && <命令>`，引用由 shlex.quote 生成。
# 只有能正确理解这套语法的 shell 才算**可投递目标**。
POSIX_SHELLS = frozenset(
    {
        "bash",
        "zsh",
        "sh",
        "dash",
        "ksh",
        "ash",
        "mksh",
        "yash",
        "rbash",
        # fish 3.0+ 支持 `&&`，单引号语义也与 POSIX 一致
        "fish",
    }
)

# 这些**是 shell**（所以不算「正在跑别的程序」），但我们生成的 POSIX 引用在它们里面
# 不保证成立：csh/tcsh 的引号与重定向语义不同；nu / elvish / xonsh / rc 是完全另一套语法；
# pwsh 虽然支持 `&&`，但 shlex.quote 的单引号转义规则与 PowerShell 不同。
# 投进去不会报错，会**执行出别的东西** —— 所以默认拒绝，要投得显式 --force。
NON_POSIX_SHELLS = frozenset(
    {"csh", "tcsh", "nu", "elvish", "xonsh", "osh", "rc", "pwsh", "powershell"}
)

SHELL_COMMANDS = POSIX_SHELLS | NON_POSIX_SHELLS


class TmuxError(RuntimeError):
    """tmux 命令失败。带上 stderr，别让用户对着空错误猜。"""


class SplitDirection(StrEnum):
    HORIZONTAL = "horizontal"  # 左右分（tmux 的 -h）
    VERTICAL = "vertical"  # 上下分（tmux 的 -v）


@dataclass(frozen=True, slots=True)
class Pane:
    """一个 tmux pane。`id` 形如 `%3`，是投递时唯一可靠的定位方式。"""

    id: str
    session: str
    window_index: int
    window_name: str
    pane_index: int
    current_command: str
    current_path: str
    active: bool
    in_mode: bool  # 处在 copy-mode / view-mode 等模式里
    window_active: bool
    width: int
    height: int
    title: str
    # 窗口的稳定 id（形如 `@3`）。window_index 会随 move-window / renumber 变，
    # 侧栏判断「这个 pane 在不在我这个窗口里」必须用 id。
    window_id: str = ""
    # tmux 的 pane_last：本窗口里**上一个**活动 pane。
    # 侧栏拿到焦点时，它就是用户刚才在看的那格 —— 也就是要被换出去的「主格」。
    last: bool = False
    # 这是不是侧栏自己（见 SIDEBAR_OPTION）。
    is_sidebar: bool = False
    # pane 里第一个进程（通常是 shell）的 pid；0 = 不知道。格子健康靠它找 cgroup。
    pid: int = 0
    # atm 后台同步的 AI 会话标题（见 TITLE_OPTION）；空串 = 未接管，回退到 pane_title。
    atm_title: str = ""

    @property
    def label(self) -> str:
        return f"{self.session}:{self.window_index}.{self.pane_index}"

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def is_idle_shell(self) -> bool:
        """pane 里跑的是不是一个**能接命令**的 shell。

        `pane_in_mode` 必须一起看：pane 滚进 copy-mode 之后前台进程仍然是 shell，
        `pane_current_command` 照样报 bash —— 但这时 send-keys 会被 copy-mode
        当成导航按键吃掉，命令静默落空而 atm 还报成功。
        """
        return self.current_command in POSIX_SHELLS and not self.in_mode

    @property
    def is_non_posix_shell(self) -> bool:
        """是 shell，但我们生成的 POSIX 命令行在它里面不保证成立。"""
        return self.current_command in NON_POSIX_SHELLS


def is_installed() -> bool:
    return shutil.which("tmux") is not None


def inside_tmux() -> bool:
    return bool(os.environ.get("TMUX"))


def current_pane_id() -> str | None:
    """当前进程所在的 pane，形如 `%3`；拿不到就是 None。

    ⚠️ 在 `display-popup -E` 里跑时这个值是什么**没有实测过**
    （popup 需要一个已 attach 的客户端才会显示，headless 环境里验证不了）。
    所以调用方不要依赖「popup 里一定是 None」这个假设 —— 上层逻辑对两种情况都要成立。
    """
    return os.environ.get("TMUX_PANE") or None


def has_server() -> bool:
    """有没有活着的 tmux server。没有 server 时所有命令都会失败，先问清楚好报错。"""
    if not is_installed():
        return False
    try:
        result = subprocess.run(
            ["tmux", "list-sessions"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def run(args: list[str], *, timeout: float = 10.0) -> str:
    """跑一条 tmux 命令，返回 stdout。失败抛 TmuxError。"""
    if not is_installed():
        raise TmuxError(_("tmux 没装或不在 PATH 里"))
    log.debug("tmux %s", " ".join(args))
    try:
        result = subprocess.run(
            ["tmux", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TmuxError(_("tmux {v0} 超时").format(v0=" ".join(args))) from exc
    except OSError as exc:
        raise TmuxError(_("无法执行 tmux: {exc}").format(exc=exc)) from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise TmuxError(_("tmux {v0} 失败: {detail}").format(v0=" ".join(args), detail=detail))
    return result.stdout


class KeyOptionsCause(StrEnum):
    SERVER_UNAVAILABLE = "server-unavailable"
    VERSION_UNCONFIRMED = "version-unconfirmed"
    FORMAT_UNCONFIRMED = "format-unconfirmed"
    UNSUPPORTED_VERSION = "unsupported-version"
    SET_FAILED = "set-failed"
    READBACK_FAILED = "readback-failed"
    READBACK_MISMATCH = "readback-mismatch"


def key_options_reason(cause: KeyOptionsCause | None, version: str | None = None) -> str | None:
    """只返回固定翻译，不将子进程输出/异常文本带入新诊断面。"""
    if cause is None:
        return None
    if cause is KeyOptionsCause.UNSUPPORTED_VERSION:
        return _("目标 tmux server {version} 不支持 extended-keys-format（需 3.5+）").format(
            version=version
        )
    return {
        KeyOptionsCause.SERVER_UNAVAILABLE: _("目标 tmux server 不可用，扩展键格式支持未知"),
        KeyOptionsCause.VERSION_UNCONFIRMED: _("目标 tmux server 版本未确认"),
        KeyOptionsCause.FORMAT_UNCONFIRMED: _(
            "目标 tmux server 的 extended-keys-format 能力未确认"
        ),
        KeyOptionsCause.SET_FAILED: _("扩展键设置命令失败，运行中的值未确认"),
        KeyOptionsCause.READBACK_FAILED: _("扩展键读回失败，运行中的值未确认"),
        KeyOptionsCause.READBACK_MISMATCH: _("扩展键读回值未知或不匹配，运行中的值未确认"),
    }[cause]


@dataclass(frozen=True, slots=True)
class KeyOptionsStatus:
    """当前目标 server 的白名单读数，不是原始输出或终端硬件能力。"""

    server_version: str | None = None
    extended_keys: str | None = None
    extended_keys_format: str | None = None
    format_support: str = "unknown"
    cause: KeyOptionsCause | None = None

    @property
    def reason(self) -> str | None:
        return key_options_reason(self.cause, self.server_version)

    def to_json(self) -> dict:
        return {
            "serverVersion": self.server_version,
            "extendedKeys": self.extended_keys,
            "extendedKeysFormat": self.extended_keys_format,
            "formatSupport": self.format_support,
            "cause": self.cause.value if self.cause else None,
            "reason": self.reason,
            "terminalKeysVerified": False,
        }


def server_version() -> TmuxVersion | None:
    """仅向运行中的 tmux server 查规范版本号；无 server 返回 None（不调用 tmux -V）。"""
    if not has_server():
        return None
    try:
        value = run(["display-message", "-p", "#{version}"])
    except TmuxError:
        return None
    return parse_tmux_version(value)


def live_pane_border_status() -> str | None:
    """读取运行中 server 的全局 pane-border-status（白名单归一化，仅 off/top/bottom）。"""
    if not has_server():
        return None
    val = show_global("pane-border-status")
    if val is None:
        return None
    normalized = val.strip().lower()
    return normalized if normalized in ("off", "top", "bottom") else None


def key_options_status() -> KeyOptionsStatus:
    """用继承的 TMUX 目标、公有 CLI 读版本和能力；错误内容从不公开。"""
    if not has_server():
        return KeyOptionsStatus(cause=KeyOptionsCause.SERVER_UNAVAILABLE)
    parsed_version: TmuxVersion | None = None
    extended = None
    format_value = None
    try:
        value = run(["display-message", "-p", "#{version}"], timeout=5)
        parsed_version = parse_tmux_version(value)
    except TmuxError:
        pass
    try:
        value = run(["show-options", "-gv", "extended-keys"], timeout=5).strip()
        extended = value if value in ("off", "on", "always") else None
    except TmuxError:
        pass
    try:
        value = run(["show-options", "-gv", "extended-keys-format"], timeout=5).strip()
        format_value = value if value in ("xterm", "csi-u") else None
    except TmuxError:
        pass
    version = parsed_version.text if parsed_version is not None else None
    if parsed_version is not None and parsed_version < TmuxVersion(3, 5):
        support, cause = "unsupported", KeyOptionsCause.UNSUPPORTED_VERSION
    elif parsed_version is not None and format_value is not None:
        support, cause = "supported", None
    else:
        support = "unknown"
        cause = (
            KeyOptionsCause.VERSION_UNCONFIRMED
            if parsed_version is None
            else KeyOptionsCause.FORMAT_UNCONFIRMED
        )
    return KeyOptionsStatus(version, extended, format_value, support, cause)


def list_panes() -> tuple[Pane, ...]:
    """列出所有 session 的所有 pane（`-a`），不只当前 window。"""
    return parse_panes(run(["list-panes", "-a", "-F", _PANE_FORMAT]))


def _split_fields(line: str) -> list[str]:
    """按分隔符拆一行 —— 原始 \x1f 和 tmux 3.4 的字面量 `\\037` 都认。

    tmux 3.4 会把格式串里的控制字符按八进制转义打出来（实测
    `tmux display-message -p "A<0x1f>B"` → `A\\037B`），3.6 则输出原字节。
    CONTRIBUTING 声明支持 3.0+，两种都得吃下去，否则 3.4 上每一行都因为
    「只有 1 个字段」被跳过，`list_panes()` 返回空元组，
    `atm sidebar --toggle` 报「找不到当前 pane %1」退出码 1。

    只认死 `\\037` 这一个序列，不做通用的八进制反转义 —— pane 标题里真出现
    反斜杠数字（`C:\\123`）不能被误伤。
    """
    if _SEP in line:
        return line.split(_SEP)
    return line.split(_SEP_ESCAPED)


def parse_panes(stdout: str) -> tuple[Pane, ...]:
    """纯函数，方便测 —— tmux 的输出格式变了这里能第一时间测出来。"""
    panes: list[Pane] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        fields = _split_fields(line)
        if len(fields) < 13:
            continue  # 格式对不上就跳过这一行，别让整个列表挂掉
        # 后加的字段允许缺席（老格式的输出照样能解析），缺了就取默认值。
        fields += [""] * (_PANE_FIELDS - len(fields))
        try:
            panes.append(
                Pane(
                    id=fields[0],
                    session=fields[1],
                    window_index=int(fields[2]),
                    window_name=fields[3],
                    pane_index=int(fields[4]),
                    current_command=fields[5],
                    current_path=fields[6],
                    active=fields[7] == "1",
                    in_mode=fields[8] == "1",
                    window_active=fields[9] == "1",
                    width=int(fields[10]),
                    height=int(fields[11]),
                    title=fields[12],
                    window_id=fields[13],
                    last=fields[14] == "1",
                    is_sidebar=fields[15] == "1",
                    pid=int(fields[16]) if fields[16].isdigit() else 0,
                    atm_title=fields[17],
                )
            )
        except ValueError:
            continue
    return tuple(panes)


def send_line(pane_id: str, text: str, *, enter: bool = True, clear_first: bool = True) -> None:
    """往 pane 里投一行命令。

    用 `-l`（literal）+ `--`：否则 tmux 会把 `Enter` `C-c` 这类词当**键名**解释，
    命令里带这些词就会被吃掉。回车单独发一次真正的键名。

    `clear_first` 会先发 `C-e C-u` 清掉目标 pane 里**已经打了一半、还没回车**的输入。
    不清的话我们的命令会直接拼在它后面 —— 实测（tmux 3.6）用户打了 `git st` 没回车时，
    投进去会变成 `git stcd /path && claude --resume ...` 然后真的执行。
    `pane_current_command` 看不到 readline 缓冲区，所以忙闲检查挡不住这种情况。

    C-e（行尾）+ C-u（往前删到行首）是 readline 的标准组合，比单发 C-u 稳
    —— 后者只删光标之前的部分，光标在中间时后半截会留下。
    """
    if clear_first:
        run(["send-keys", "-t", pane_id, "C-e", "C-u"])
    run(["send-keys", "-t", pane_id, "-l", "--", text])
    if enter:
        run(["send-keys", "-t", pane_id, "Enter"])


def split_window(
    *,
    target: str | None = None,
    direction: SplitDirection = SplitDirection.HORIZONTAL,
    cwd: str | None = None,
    detached: bool = False,
) -> str:
    """开一个新 pane，返回它的 pane_id。`detached` = 不把焦点切过去（-d）。"""
    args = ["split-window", "-P", "-F", "#{pane_id}"]
    args.append("-h" if direction is SplitDirection.HORIZONTAL else "-v")
    if detached:
        args.append("-d")
    if target:
        args += ["-t", target]
    if cwd:
        args += ["-c", cwd]
    return run(args).strip()


def new_window(*, cwd: str | None = None, name: str | None = None, detached: bool = False) -> str:
    """开一个新 window，返回它的 pane_id。

    ⚠️ `new-window` 默认会把客户端**切到新窗口**。侧栏从历史恢复时是「后台开、再 swap 进主格」，
    必须 `detached=True`（-d），否则用户的视图被带到新窗口里 —— 而 swap 之后那个窗口里
    装的是被换出去的旧主格，看起来像「弹出了一个全新会话」（2026-09-02 实机踩到）。
    """
    args = ["new-window", "-P", "-F", "#{pane_id}"]
    if detached:
        args.append("-d")
    if cwd:
        args += ["-c", cwd]
    if name:
        args += ["-n", name]
    return run(args).strip()


def select_pane(pane_id: str) -> None:
    """把焦点切到指定 pane（连带切到它所在的 window / session）。"""
    run(["select-pane", "-t", pane_id])
    run(["switch-client", "-t", pane_id])


# ---------------------------------------------------------------- 侧栏 / 换位（2026-09-02）
#
# 下面这些只被 sidebar.py 用。每条都在隔离 socket（`-L` + `-f /dev/null`）上实测过，
# 见 research/experiments/2026-09-02-sidebar-swap/。


def swap_pane(src: str, dst: str) -> None:
    """把 src 换到 dst 的位置（dst 去 src 原来的位置）。

    实测（tmux 3.6）**跨 window、跨 session 都行**，两个 pane 的 id 跟着内容走，
    所以换完之后 `select-pane -t src` 选中的就是现在坐在主格位置上的那个。
    不加 -d：让焦点跟着换进来的 pane 走。
    """
    run(["swap-pane", "-s", src, "-t", dst])


def split_sidebar(window: str, *, width: int, command: str) -> str:
    """在 window 最左边开一个**通高**的窄 pane 跑 command，返回 pane_id。

    `-f` 是关键：不带它 split-window 只切当前 pane，主区上下分了两格时侧栏就只有半高。
    `-b` 放左边，`-l` 定宽。
    """
    return run(
        [
            "split-window",
            "-f",
            "-h",
            "-b",
            "-l",
            str(width),
            "-t",
            window,
            "-P",
            "-F",
            "#{pane_id}",
            command,
        ]
    ).strip()


def kill_pane(pane_id: str) -> None:
    run(["kill-pane", "-t", pane_id])


def set_pane_option(pane_id: str, name: str, value: str) -> None:
    """设 pane 级用户选项（`set-option -p`）。"""
    run(["set-option", "-p", "-t", pane_id, name, value])


def set_pane_title(pane_id: str, title: str) -> None:
    run(["select-pane", "-t", pane_id, "-T", title])


def break_pane(src: str, *, window_name: str) -> str:
    """把 src 拆到一个新 window 里（不切过去），返回新 window 的 id。"""
    return run(
        ["break-pane", "-d", "-s", src, "-n", window_name, "-P", "-F", "#{window_id}"]
    ).strip()


def join_pane(src: str, *, window: str) -> None:
    """把 src 并进已有 window（不切过去）。"""
    run(["join-pane", "-d", "-s", src, "-t", window])


def find_window(session: str, name: str) -> str | None:
    """按名字在 session 里找 window，返回 window_id；没有就 None。

    返回 id 而不是名字：`-t session:name` 在同名 window 有多个时行为不定，id 唯一。
    """
    out = run(["list-windows", "-t", session, "-F", "#{window_id}\t#{window_name}"])
    for line in out.splitlines():
        window_id, _, window_name = line.partition("\t")
        if window_name == name:
            return window_id
    return None


def focus_pane(pane_id: str) -> None:
    """只在本 window 内切焦点，不动 client。侧栏换位后用这个，
    `switch-client` 在某些调用路径（run-shell）下会报错。"""
    run(["select-pane", "-t", pane_id])


def display_message(message: str) -> None:
    """在 tmux 状态栏上提示一句。失败无所谓，纯锦上添花。"""
    with contextlib.suppress(TmuxError):
        run(["display-message", message])


def set_pane_user_option(pane_id: str, name: str, value: str) -> bool:
    """设一个 pane 级用户选项（`@xxx`）。pane 已经没了之类的失败返回 False，不抛。"""
    try:
        run(["set-option", "-p", "-t", pane_id, name, value])
    except TmuxError:
        return False
    return True


def show_global(name: str) -> str | None:
    """读一个全局选项的值；没设过（用户选项）/ 读不到返回 None。"""
    try:
        out = run(["show-options", "-gqv", name])
    except TmuxError:
        return None
    value = out.rstrip("\n")
    return value if value else None


def display_message_all(message: str) -> int:
    """在**每个**连着的客户端的状态栏上提示一句，返回发出去几个。

    不在任何 pane 里的进程（`run-shell -b` 起的后台进程）直接 `display-message`，
    tmux 找不到「当前客户端」—— 实测报 `no current client`，提示就丢了。所以逐个 `-c` 指定。
    """
    try:
        clients = [c for c in run(["list-clients", "-F", "#{client_name}"]).splitlines() if c]
    except TmuxError:
        return 0
    sent = 0
    for client in clients:
        with contextlib.suppress(TmuxError):
            run(["display-message", "-c", client, message])
            sent += 1
    return sent
