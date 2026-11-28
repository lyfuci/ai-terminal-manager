"""Grok Build 会话源：`~/.grok/{sessions,archived_sessions}/**/summary.json`。

⚠️ **本适配器依据 CC Switch 逆向整理的 Grok Build 会话结构与上游 CLI 文档编写，
尚未在安装有 `grok` 的真机上验证**（本机未安装 Grok Build）。

已知磁盘布局与字段：
- 会话分布在 `~/.grok/sessions/` 与 `~/.grok/archived_sessions/` 下，
  典型路径 `<encoded-project>/<session_id>/summary.json`，同目录可能附带 `chat_history.jsonl`。
- `summary.json` 结构：`{"info": {"id": "...", "cwd": "..."}, "generated_title": "...",
  "session_summary": "...", "created_at": ..., "updated_at": ..., "last_active_at": ...}`。
- 恢复命令：`grok --resume <id>`。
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

DEFAULT_ROOT = Path.home() / ".grok"

_SESSION_SUBDIRS = ("sessions", "archived_sessions")
_SUMMARY_FILENAME = "summary.json"
_CHAT_FILENAME = "chat_history.jsonl"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """扫描 `sessions/` 与 `archived_sessions/` 下的 `summary.json`。目录不存在安静返回空。"""
    base = root or DEFAULT_ROOT
    if not base.is_dir():
        return
    for subdir_name in _SESSION_SUBDIRS:
        subdir = base / subdir_name
        if not subdir.is_dir():
            continue
        for dirpath, _dirnames, filenames in os.walk(subdir, followlinks=False):
            if _SUMMARY_FILENAME not in filenames:
                continue
            summary_path = Path(dirpath) / _SUMMARY_FILENAME
            ref = _build_ref(summary_path)
            if ref is not None:
                yield ref


def _build_ref(summary_path: Path) -> FileRef | None:
    try:
        st = os.stat(summary_path)  # noqa: PTH116 — 热路径扫描，避免重复构建 Path
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    mtime_ns = st.st_mtime_ns
    size_bytes = st.st_size
    chat_path = summary_path.with_name(_CHAT_FILENAME)
    try:
        chat_st = os.stat(chat_path)  # noqa: PTH116
    except OSError:
        chat_st = None
    if chat_st is not None:
        mtime_ns = max(mtime_ns, chat_st.st_mtime_ns)
        if chat_st.st_size > 0:
            size_bytes = chat_st.st_size
    return FileRef(path=str(summary_path), mtime_ns=mtime_ns, size_bytes=size_bytes)


def parse(ref: FileRef) -> SessionEntry | None:
    """解析单条 Grok Build `summary.json`；字段缺失或格式坏掉返回 None。"""
    raw = read_head_bytes(ref.path, max_bytes=DEFAULT_HEAD_BYTES)
    if not raw:
        return None
    data = loads_or_none(raw)
    if not isinstance(data, dict):
        return None

    info = data.get("info")
    if not isinstance(info, dict):
        return None
    session_id = _as_str(info.get("id"))
    if not session_id or not _ID_RE.fullmatch(session_id):
        return None

    cwd = _as_str(info.get("cwd"))
    if not cwd:
        return None

    raw_title = _pick_title(data.get("generated_title"), data.get("session_summary"))
    title = clean_title(raw_title) if raw_title else UNTITLED

    updated_at = (
        _parse_timestamp(data.get("last_active_at"))
        or _parse_timestamp(data.get("updated_at"))
        or _parse_timestamp(data.get("created_at"))
        or ref.updated_at
    )

    return SessionEntry(
        id=session_id,
        title=title or UNTITLED,
        source=Source.GROK,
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
        if value <= 0 or value != value:  # 排除非正数和 NaN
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


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
