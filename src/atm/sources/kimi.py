"""Kimi Code 会话源：`~/.kimi-code/sessions/<workspace>/<session_id>/`。

⚠️ **本适配器依据 CC Switch 逆向整理的 Kimi Code 会话结构与上游 CLI 文档编写，
尚未在安装有 `kimi` 的真机上验证**（本机未安装 Kimi Code）。

已知磁盘布局与字段：
- 数据目录默认为 `~/.kimi-code`，可用环境变量 `KIMI_CODE_HOME` 覆盖。
- 每条会话目录位于 `<root>/sessions/<workspace>/<session_id>/`，必须存在
  `agents/main/wire.jsonl` 文件，且元数据位于 `state.json` 或 `session-meta/state.json`。
- 跳过 `archived == true` 或 `custom.session_kind == "child"` 的会话。
- 字段：`title`、`lastPrompt`、`cwd` / `workDir` / `custom.cwd`、`createdAt`、`updatedAt`。
- 恢复命令：`kimi --session <id>`。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from ..jsonl import DEFAULT_HEAD_BYTES, loads_or_none, read_head_bytes
from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt

DEFAULT_ROOT = Path.home() / ".kimi-code"
ENV_ROOT = "KIMI_CODE_HOME"

_WIRE_REL_PARTS = ("agents", "main", "wire.jsonl")
_STATE_CANDIDATES = (Path("state.json"), Path("session-meta") / "state.json")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def default_root() -> Path:
    """`KIMI_CODE_HOME` 优先；未设时回退到 `DEFAULT_ROOT`。"""
    override = os.environ.get(ENV_ROOT, "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_ROOT


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """只扫 `<root>/sessions/<workspace>/<id>/` 两层目录，要求主代理 wire 与状态文件均存在。"""
    base = root or default_root()
    sessions_dir = base / "sessions"
    if not sessions_dir.is_dir():
        return
    try:
        workspaces = list(sessions_dir.iterdir())
    except OSError:
        return
    for workspace in workspaces:
        if not workspace.is_dir():
            continue
        try:
            entries = list(workspace.iterdir())
        except OSError:
            continue
        for session_dir in entries:
            if not session_dir.is_dir():
                continue
            wire = session_dir.joinpath(*_WIRE_REL_PARTS)
            if not wire.is_file():
                continue
            state_path = _find_state_path(session_dir)
            if state_path is None:
                continue
            ref = _build_ref(wire, state_path)
            if ref is not None:
                yield ref


def _find_state_path(session_dir: Path) -> Path | None:
    for rel in _STATE_CANDIDATES:
        candidate = session_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _build_ref(wire: Path, state_path: Path) -> FileRef | None:
    try:
        wire_st = os.stat(wire)  # noqa: PTH116
        state_st = os.stat(state_path)  # noqa: PTH116
    except OSError:
        return None
    return FileRef(
        path=str(wire),
        mtime_ns=max(wire_st.st_mtime_ns, state_st.st_mtime_ns),
        size_bytes=wire_st.st_size,
    )


def parse(ref: FileRef) -> SessionEntry | None:
    """解析单条 Kimi Code 会话；归档、子会话或字段缺失返回 None。"""
    wire = Path(ref.path)
    if len(wire.parts) < 4 or wire.parts[-3:] != _WIRE_REL_PARTS:
        return None
    session_dir = wire.parents[2]
    session_id = session_dir.name
    if not _ID_RE.fullmatch(session_id):
        return None

    state_path = _find_state_path(session_dir)
    if state_path is None:
        return None
    raw = read_head_bytes(state_path, max_bytes=DEFAULT_HEAD_BYTES)
    if not raw:
        return None
    state = loads_or_none(raw)
    if not isinstance(state, dict):
        return None

    if state.get("archived") is True:
        return None
    custom = state.get("custom")
    if isinstance(custom, dict) and custom.get("session_kind") == "child":
        return None

    custom_cwd = custom.get("cwd") if isinstance(custom, dict) else None
    cwd = _first_str(state.get("cwd"), state.get("workDir"), custom_cwd)
    if not cwd:
        return None

    raw_title = _pick_title(state.get("title"), state.get("lastPrompt"))
    title = clean_title(raw_title) if raw_title else UNTITLED

    updated_at = (
        _parse_timestamp(state.get("updatedAt"))
        or _parse_timestamp(state.get("createdAt"))
        or ref.updated_at
    )

    return SessionEntry(
        id=session_id,
        title=title or UNTITLED,
        source=Source.KIMI,
        cwd=cwd,
        git_branch=None,
        updated_at=updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=None,
    )


def _pick_title(*candidates: object) -> str:
    for candidate in candidates:
        text = _as_str(candidate)
        if text and not is_junk_prompt(text):
            return text
    return ""


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value <= 0 or value != value:
            return None
        seconds = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    return None


def _first_str(*candidates: object) -> str:
    for candidate in candidates:
        text = _as_str(candidate)
        if text:
            return text
    return ""


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
