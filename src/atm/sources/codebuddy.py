"""CodeBuddy CLI (`codebuddy`) 会话源：`~/.codebuddy/projects/<project>/<sessionId>.jsonl`。

⚠️ **本适配器依据 CC Switch 逆向整理的 CodeBuddy CLI 会话结构与上游 CLI 文档编写，
尚未在安装有 `codebuddy` 的真机上验证**（本机未安装 CodeBuddy CLI）。

已知磁盘布局与字段：
- 数据目录默认为 `~/.codebuddy/projects`，设置 `CODEBUDDY_CONFIG_DIR` 时读 `<dir>/projects`。
- 只扫一层 `<project>/<sessionId>.jsonl`，跳过同名子目录下的 `tool-results/` 等衍生文件。
- 每条记录带 `sessionId`、`cwd`、`timestamp`（毫秒）与 `type`：
  - `type == "ai-title"` 的 `aiTitle` 为自动标题（优先取尾部最新一条）；
  - 首条非 `providerData.isMeta` 的 `type == "message"` + `role == "user"` 为标题主力；
  - 无用户消息的队友会话回退首条 `role == "assistant"` 文本；完全没有对话内容的空文件跳过。
- 恢复命令：`codebuddy --resume <id>`。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from ..jsonl import DEFAULT_HEAD_BYTES, iter_head_records, iter_tail_records
from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt

DEFAULT_ROOT = Path.home() / ".codebuddy" / "projects"
ENV_CONFIG_DIR = "CODEBUDDY_CONFIG_DIR"

_MAX_RECORDS = 400
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def default_root() -> Path:
    """`CODEBUDDY_CONFIG_DIR` 优先（追加 `/projects`）；未设时回退到 `DEFAULT_ROOT`。"""
    override = os.environ.get(ENV_CONFIG_DIR, "").strip()
    if override:
        return Path(override).expanduser() / "projects"
    return DEFAULT_ROOT


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """只扫 `<root>/*/*.jsonl` 一层，排除同名子目录下的 `tool-results/` 等衍生文件。"""
    base = root or default_root()
    if not base.is_dir():
        return
    for path in base.glob("*/*.jsonl"):
        if not path.is_file():
            continue
        ref = FileRef.from_path(path)
        if ref is not None and ref.size_bytes > 0:
            yield ref


def parse(ref: FileRef) -> SessionEntry | None:
    """解析单条 CodeBuddy 会话文件；无对话内容或字段缺失返回 None。"""
    session_id = ""
    cwd = ""
    ai_title = ""
    user_prompt = ""
    assistant_prompt = ""
    created_at: datetime | None = None
    last_ts: datetime | None = None
    saw_any = False
    saw_user_message = False
    saw_oneshot_ep = False
    saw_interactive_ep = False

    head_covers_all = ref.size_bytes <= DEFAULT_HEAD_BYTES

    for index, record in enumerate(iter_head_records(ref.path)):
        if not head_covers_all and index >= _MAX_RECORDS:
            break
        saw_any = True

        ep_kind = _classify_entrypoint(record.get("entrypoint"))
        if ep_kind == "oneshot":
            saw_oneshot_ep = True
        elif ep_kind == "interactive":
            saw_interactive_ep = True

        if not session_id:
            candidate = _as_str(record.get("sessionId"))
            if candidate:
                session_id = candidate
        if not cwd:
            candidate = _as_str(record.get("cwd"))
            if candidate:
                cwd = candidate

        ts = _parse_timestamp(record.get("timestamp"))
        if ts is not None:
            if created_at is None:
                created_at = ts
            last_ts = ts

        kind = record.get("type")
        if kind == "ai-title":
            candidate = _as_str(record.get("aiTitle"))
            if candidate:
                ai_title = candidate
        elif kind == "message":
            role = record.get("role")
            if role == "user" and not _is_meta(record):
                saw_user_message = True
                if not user_prompt:
                    text = _content_text(record.get("content"))
                    if text and not is_junk_prompt(text):
                        user_prompt = text
            elif role == "assistant" and not assistant_prompt:
                text = _content_text(record.get("content"))
                if text and not is_junk_prompt(text):
                    assistant_prompt = text

        if not head_covers_all and session_id and cwd and user_prompt and ai_title:
            break

    if not saw_any:
        return None

    if not head_covers_all:
        tail_title, tail_ts, tail_interactive = _scan_tail(ref.path)
        if tail_title:
            ai_title = tail_title
        if tail_ts is not None:
            last_ts = tail_ts
        if tail_interactive:
            saw_interactive_ep = True

    path = Path(ref.path)
    if not session_id:
        session_id = path.stem
    if not session_id or not _ID_RE.fullmatch(session_id):
        return None
    if not cwd:
        return None

    raw_title = ai_title or user_prompt or assistant_prompt
    if not raw_title:
        return None

    title = clean_title(raw_title) or UNTITLED
    updated_at = last_ts or created_at or ref.updated_at
    one_shot = (saw_oneshot_ep and not saw_interactive_ep) or (
        not saw_user_message and bool(assistant_prompt)
    )

    return SessionEntry(
        id=session_id,
        title=title,
        source=Source.CODEBUDDY,
        cwd=cwd,
        git_branch=None,
        updated_at=updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=None,
        one_shot=one_shot,
    )


def _classify_entrypoint(value: object) -> str:
    if not isinstance(value, str):
        return ""
    norm = value.strip().lower()
    if not norm:
        return ""
    if norm == "sdk" or norm.startswith("sdk-"):
        return "oneshot"
    return "interactive"


def _scan_tail(path: str) -> tuple[str, datetime | None, bool]:
    ai_title = ""
    last_ts: datetime | None = None
    saw_interactive = False
    for record in iter_tail_records(path):
        if _classify_entrypoint(record.get("entrypoint")) == "interactive":
            saw_interactive = True
        ts = _parse_timestamp(record.get("timestamp"))
        if ts is not None:
            last_ts = ts
        if record.get("type") == "ai-title":
            candidate = _as_str(record.get("aiTitle"))
            if candidate:
                ai_title = candidate
    return ai_title, last_ts, saw_interactive


def _is_meta(record: dict) -> bool:
    provider_data = record.get("providerData")
    return isinstance(provider_data, dict) and provider_data.get("isMeta") is True


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, Iterable) or isinstance(content, (bytes, dict)):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    return "\n".join(parts)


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


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
