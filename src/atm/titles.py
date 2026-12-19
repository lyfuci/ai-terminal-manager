"""AI 格子实时标题解析：纯数据 + `/proc` 检查，不碰 tmux。

职责边界：
- 绝不 import `tmux.py`（与 `index.py` / `health.py` 一样无后端依赖），tmux 写入交由 `cli.py`。
- 针对不主动发 OSC 标题的 CLI（如 Antigravity CLI `agy`），读 `/proc/<pid>/fd/*` 里的
  `presence/<conversation_id>.lock` 定位会话，查摘要库或转录拿实时标题（含 `/rename` / `/resume`）。
- 针对命令行带恢复参数的内置 CLI（`codex resume <id>` / `gemini --resume <id>` 等），在 pane 仍显示
  宿主机占位标题或 atm 自管标题时补出 `<TAG> · <标题>`，绝不覆盖 Claude / Pi 自设的原生标题。
"""

from __future__ import annotations

import os
import socket
from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from . import harnesses, health
from .harnesses import EXTRA_RESUME_FLAGS, RESUME_PROGRAMS, SHORT_RESUME_FLAGS, SOURCE_TAG
from .model import UNTITLED, SessionEntry, Source
from .sources import agy
from .text import clean_title, strip_control, truncate_display

_PROC_ROOT = Path("/proc")
_TITLE_MAX_WIDTH = 60

# 侧栏和标题同步识别的内置 AI CLI 命令名（来自统一注册表）。
AI_COMMANDS = harnesses.AI_COMMANDS

_SCRIPT_RUNTIMES = frozenset({"node", "nodejs", "bun", "deno", "python", "python3"})
_EVAL_FLAGS = frozenset({"-c", "-e", "--eval", "-p", "--print", "--"})


class PaneLike(Protocol):
    """与 `tmux.Pane` 同构的只读协议，避免 `titles.py` 依赖 `tmux.py`。"""

    @property
    def id(self) -> str: ...

    @property
    def pid(self) -> int: ...

    @property
    def current_command(self) -> str: ...

    @property
    def current_path(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def atm_title(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ResolvedTitle:
    """解析出的格子标题。

    `authoritative=True` 表示有确凿运行时身份（如 `agy` 的 presence 锁或 `agy --conversation`），
    调用方可同时同步 `pane_title` 以覆盖前一个 CLI 留下的陈旧标题。
    """

    text: str
    authoritative: bool = False


def is_ai_command(command: str, *, extra_commands: Collection[str] = ()) -> bool:
    return command in AI_COMMANDS or command in extra_commands


def is_placeholder_title(title: str, *, hostname: str | None = None) -> bool:
    """tmux 默认把没改过标题的 pane 设为宿主机名；不发 OSC 标题的 CLI（如 agy）需回退。"""
    cleaned = title.strip()
    if not cleaned:
        return True
    host = socket.gethostname() if hostname is None else hostname
    if not host:
        return False
    candidates = {host.lower(), host.split(".", 1)[0].lower()}
    return cleaned.lower() in candidates


def parse_resume_argv(words: Sequence[str]) -> tuple[Source, str, str] | None:
    """命令行参数列 → (来源, 恢复参数后第一个词, 恢复参数后整段)。

    `/path/to/claude --resume <id>` → (Source.CLAUDE, id, id)。
    支持短写法（`-r` / `-s`）、别名（`--resume`）及 `--flag=value`；遇到 `--` 停止扫描。
    """
    if len(words) < 2:
        return None
    program = PurePosixPath(words[0]).name
    for source, argv in RESUME_PROGRAMS.items():
        if argv[0] != program:
            continue
        # 末尾才是恢复参数；中间的子命令（如 rovo run）必须原样匹配。
        start = len(argv) - 1
        if tuple(words[1:start]) != argv[1:-1]:
            continue
        long_flag = argv[-1]
        flags = {long_flag, *EXTRA_RESUME_FLAGS.get(source, ())}
        short_flag = SHORT_RESUME_FLAGS.get(source)
        if short_flag:
            flags.add(short_flag)
        long_flags = tuple(flag for flag in flags if flag.startswith("--"))
        for index, word in enumerate(words[start:], start=start):
            if word == "--":
                break
            rest = list(words[index + 1 :])
            matched_eq = next((flag for flag in long_flags if word.startswith(f"{flag}=")), None)
            if matched_eq is not None:
                value = word[len(matched_eq) + 1 :]
                if value:
                    return source, value, " ".join([value, *rest])
                continue
            # `claude -r --verbose` / `agy -r --verbose`：没带值，后面是别的参数，不是会话
            if word in flags and rest and not rest[0].startswith("-"):
                return source, rest[0], " ".join(rest)
    return None


def descendant_pids(root_pid: int, *, proc_root: Path | None = None) -> tuple[int, ...]:
    """返回 `root_pid` 及其所有后代 PID（BFS 确定性序）；不存在或读不到返回空元组。"""
    if root_pid <= 0:
        return ()
    table = health.process_table(_PROC_ROOT if proc_root is None else proc_root)
    if root_pid not in table:
        return ()
    children: dict[int, list[int]] = {}
    for proc in table.values():
        children.setdefault(proc.ppid, []).append(proc.pid)
    for kids in children.values():
        kids.sort()

    order: list[int] = []
    queue: deque[int] = deque([root_pid])
    seen: set[int] = {root_pid}
    while queue:
        pid = queue.popleft()
        order.append(pid)
        for child in children.get(pid, ()):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return tuple(order)


def agy_presence_conversation_id(
    pids: Iterable[int],
    *,
    proc_root: Path | None = None,
    agy_root: Path | None = None,
) -> str | None:
    """扫描 `/proc/<pid>/fd/*`，查找 `agy` 打开的 `<agy_root>/presence/<conversation_id>.lock`。"""
    base_proc = _PROC_ROOT if proc_root is None else proc_root
    for pid in pids:
        fd_dir = base_proc / str(pid) / "fd"
        try:
            entries = sorted(
                fd_dir.iterdir(),
                key=lambda p: (0, int(p.name)) if p.name.isdigit() else (1, p.name),
            )
        except OSError:
            continue
        for entry in entries:
            try:
                target = str(entry.readlink())
            except OSError:
                continue
            cid = _presence_id_from_link(target, agy_root=agy_root)
            if cid is not None:
                return cid
    return None


def _presence_id_from_link(target: str, *, agy_root: Path | None = None) -> str | None:
    if not target.endswith(".lock"):
        return None
    path = Path(target)
    if path.parent.name != "presence":
        return None
    root_dir = path.parent.parent
    if agy_root is not None:
        matched = _same_path(root_dir, agy_root.expanduser())
    else:
        want = agy.default_root().expanduser()
        matched = _same_path(root_dir, want) or root_dir.name == "antigravity-cli"
    if not matched:
        return None
    cid = path.name.removesuffix(".lock")
    return cid if agy._valid_id(cid) else None


def _same_path(a: Path, b: Path) -> bool:
    if os.path.normpath(str(a)) == os.path.normpath(str(b)):
        return True
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def cmdline_session_ref(
    pids: Iterable[int], *, proc_root: Path | None = None
) -> tuple[Source, str] | None:
    """从 `/proc/<pid>/cmdline` 提取内置 AI CLI 的 `(Source, session_id)` 恢复引用。"""
    base_proc = _PROC_ROOT if proc_root is None else proc_root
    for pid in pids:
        try:
            raw = (base_proc / str(pid) / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        words = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
        ref = _extract_cmdline_ref(words)
        if ref is not None:
            return ref
    return None


def _extract_cmdline_ref(words: Sequence[str]) -> tuple[Source, str] | None:
    found = parse_resume_argv(words)
    if found is not None:
        return found[0], found[1]
    if len(words) < 3:
        return None
    runtime = PurePosixPath(words[0]).name
    if runtime not in _SCRIPT_RUNTIMES:
        return None
    for index in range(1, len(words)):
        token = words[index]
        if token in _EVAL_FLAGS:
            return None
        if token.startswith("-"):
            continue
        found = parse_resume_argv(words[index:])
        return (found[0], found[1]) if found is not None else None
    return None


def is_atm_tagged_title(title: str) -> bool:
    """判断标题是否形如 atm 自生成的 `<TAG> · ...`（区分于 Claude / Pi 原生 OSC 标题）。"""
    return any(title.startswith(f"{tag} · ") for tag in SOURCE_TAG.values())


def _clean_pane_title(raw: str) -> str:
    safe = "\n".join(strip_control(line) for line in raw.splitlines())
    cleaned = strip_control(clean_title(safe, limit=_TITLE_MAX_WIDTH)).strip()
    if not cleaned or cleaned == UNTITLED:
        return ""
    return cleaned


def _clean_native_title(raw: str) -> str:
    """保留 AI CLI 自己通过 OSC 设的原生标题（不剥前导 `#`），只清控制字符与换行。"""
    single = " ".join(strip_control(line).strip() for line in raw.splitlines() if line.strip())
    return truncate_display(single, _TITLE_MAX_WIDTH)


def _fallback_title(pane: PaneLike) -> str:
    base = strip_control(pane.current_path.rstrip("/").rsplit("/", 1)[-1] or pane.current_path)
    cmd = strip_control(pane.current_command).strip()
    base = base.strip()
    text = f"{cmd}  {base}" if base else cmd
    return truncate_display(text, _TITLE_MAX_WIDTH)


def resolve_pane_title(
    pane: PaneLike,
    *,
    agy_sessions: Mapping[str, Mapping[str, object]] | None = None,
    index_entries: Collection[SessionEntry] = (),
    extra_commands: Collection[str] = (),
    hostname: str | None = None,
    proc_root: Path | None = None,
    agy_root: Path | None = None,
    pids: Sequence[int] | None = None,
) -> ResolvedTitle | None:
    """为单个 pane 解析实时标题。非 AI 格子返回 None（边框仅显示编号）。"""
    if not is_ai_command(pane.current_command, extra_commands=extra_commands):
        return None

    resolved_pids = (
        tuple(pids) if pids is not None else descendant_pids(pane.pid, proc_root=proc_root)
    )

    # Case 1: agy 运行期打开 presence/<conversation_id>.lock（裸启动和 /resume 均有）
    if pane.current_command == "agy" and resolved_pids:
        cid = agy_presence_conversation_id(resolved_pids, proc_root=proc_root, agy_root=agy_root)
        if cid is not None:
            root = agy_root or agy.default_root()
            session = (agy_sessions or {}).get(cid)
            raw = agy.session_title(root, cid, session or {})
            cleaned = _clean_pane_title(raw)
            if cleaned:
                return ResolvedTitle(
                    text=f"{SOURCE_TAG[Source.AGY]} · {cleaned}", authoritative=True
                )

    # Case 2: 命令行带 resume-by-id 参数（覆盖所有内置来源）
    if resolved_pids:
        ref = cmdline_session_ref(resolved_pids, proc_root=proc_root)
        if ref is not None:
            source, sid = ref
            entry = next((e for e in index_entries if e.source is source and e.id == sid), None)
            if entry is not None:
                cleaned = _clean_pane_title(entry.name or entry.title)
                if cleaned:
                    tag = SOURCE_TAG.get(source, source.value.upper())
                    if source is Source.AGY:
                        return ResolvedTitle(text=f"{tag} · {cleaned}", authoritative=True)
                    if is_placeholder_title(pane.title, hostname=hostname) or pane.title.startswith(
                        f"{tag} · "
                    ):
                        return ResolvedTitle(text=f"{tag} · {cleaned}", authoritative=False)

    # Case 3: AI 格子已自设原生 OSC 标题（Claude `✳ ...` / Pi `π - ...`），原样映到 @atm_title
    if not is_placeholder_title(pane.title, hostname=hostname):
        native = _clean_native_title(pane.title)
        if native:
            return ResolvedTitle(text=native, authoritative=False)

    # Case 4: 不设 OSC 标题的 AI 格子仍留着宿主机占位标题，回退为 `<cmd>  <dir>`
    fallback = _fallback_title(pane)
    if fallback:
        return ResolvedTitle(text=fallback, authoritative=False)

    return None
