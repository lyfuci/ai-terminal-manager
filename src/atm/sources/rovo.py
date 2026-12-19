"""Atlassian Rovo CLI 会话源：`~/.rovo/sessions/<UUID>/`。

按 Rovo CLI 202612.18.1 实测布局，只读 metadata.json。
session_context.json 仅用于确认会话存在、计算大小及更新时间，不解析正文。
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from stat import S_ISREG

from ..jsonl import loads_or_none, read_head_bytes
from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt, strip_control

DEFAULT_ROOT = Path.home() / ".rovo" / "sessions"
_ID_RE = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """只扫一层。对话更新与手动改名都应使缓存失效。"""
    for context in (root or DEFAULT_ROOT).glob("*/session_context.json"):
        session = context.parent
        if not _ID_RE.fullmatch(session.name) or session.is_symlink():
            continue
        try:
            data = context.lstat()
            meta = (session / "metadata.json").lstat()
        except OSError:
            continue
        if not S_ISREG(data.st_mode) or not S_ISREG(meta.st_mode) or not data.st_size:
            continue
        yield FileRef(
            path=str(context),
            mtime_ns=max(data.st_mtime_ns, meta.st_mtime_ns),
            size_bytes=data.st_size,
        )


def parse(ref: FileRef) -> SessionEntry | None:
    """用目录名恢复会话，区分自动标题与用户命名。"""
    session = Path(ref.path).parent
    if not _ID_RE.fullmatch(session.name):
        return None
    metadata = loads_or_none(read_head_bytes(session / "metadata.json"))
    if not isinstance(metadata, dict):
        return None
    cwd = metadata.get("workspace_path")
    if not isinstance(cwd, str) or not cwd.startswith("/") or strip_control(cwd) != cwd:
        return None
    title = metadata.get("title")
    if not isinstance(title, str) or is_junk_prompt(title):
        title = ""
    manual = metadata.get("is_manual_title") is True and bool(title)
    return SessionEntry(
        id=session.name,
        title=clean_title(title) or UNTITLED,
        source=Source.ROVO,
        cwd=cwd,
        git_branch=None,
        updated_at=ref.updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=clean_title(title, limit=40) if manual else None,
        raw_name=title if manual else None,
    )
