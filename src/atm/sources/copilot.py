"""GitHub Copilot CLI (`copilot`) 会话源：`~/.copilot/session-state/<id>/events.jsonl`。

⚠️ **本适配器依据 CC Switch 逆向整理的 Copilot CLI 会话结构与上游 CLI 文档编写，
尚未在安装有 `copilot` 的真机上验证**（本机未安装 GitHub Copilot CLI）。

已知磁盘布局与字段：
- 数据目录默认为 `~/.copilot/session-state`，设 `COPILOT_HOME` 时读
  `<COPILOT_HOME>/session-state`。
- 每条会话占一个目录 `<id>/`，包含 `events.jsonl` 与可选同级元数据 `workspace.yaml`
  （`id` / `cwd` / `name` / `summary` / `created_at` / `updated_at`）。
- 零依赖约束：使用标准库解析扁平 `workspace.yaml` 键值行，不引入 PyYAML。
- 缺少 `workspace.yaml` 时从 `events.jsonl` 头部 `session.start` 与首条主代理 `user.message`
  （跳过带 `parentToolCallId` 的子代理消息）回退，尾部取最新 `timestamp`。
- 恢复命令：`copilot --resume <id>`（`atm restore` 亦兼容 `--resume=<id>`）。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from ..jsonl import iter_head_records, iter_tail_records, read_head_bytes
from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt

DEFAULT_ROOT = Path.home() / ".copilot" / "session-state"
ENV_HOME = "COPILOT_HOME"

_MAX_RECORDS = 128
_MAX_YAML_BYTES = 64 * 1024
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_YAML_NULLS = frozenset({"null", "~"})
_ONE_SHOT_MODES = frozenset(
    {"noninteractive", "non-interactive", "headless", "print", "prompt", "exec"}
)


def default_root() -> Path:
    """`COPILOT_HOME` 优先（追加 `/session-state`）；未设时回退到 `DEFAULT_ROOT`。"""
    override = os.environ.get(ENV_HOME, "").strip()
    if override:
        return Path(override).expanduser() / "session-state"
    return DEFAULT_ROOT


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """扫描 `<root>/<id>/events.jsonl`（一层目录），并合并同级 `workspace.yaml` 的 mtime。"""
    base = root or default_root()
    if not base.is_dir():
        return
    for events_path in base.glob("*/events.jsonl"):
        if not events_path.is_file():
            continue
        ref = _build_ref(events_path)
        if ref is not None:
            yield ref


def _build_ref(events_path: Path) -> FileRef | None:
    try:
        st = os.stat(events_path)  # noqa: PTH116
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    mtime_ns = st.st_mtime_ns
    ws_path = events_path.with_name("workspace.yaml")
    try:
        ws_st = os.stat(ws_path)  # noqa: PTH116
    except OSError:
        ws_st = None
    if ws_st is not None:
        mtime_ns = max(mtime_ns, ws_st.st_mtime_ns)
    return FileRef(path=str(events_path), mtime_ns=mtime_ns, size_bytes=st.st_size)


def parse(ref: FileRef) -> SessionEntry | None:
    """解析单条 Copilot CLI 会话。"""
    events_path = Path(ref.path)
    session_dir = events_path.parent
    workspace = _read_workspace_yaml(session_dir / "workspace.yaml")

    session_id = workspace.get("id", "")
    cwd = workspace.get("cwd", "")
    created_at = _parse_timestamp(workspace.get("created_at"))
    ws_updated_at = _parse_timestamp(workspace.get("updated_at"))
    first_prompt = ""
    saw_event = False
    one_shot = False

    for index, event in enumerate(iter_head_records(ref.path)):
        if index >= _MAX_RECORDS:
            break
        saw_event = True
        kind = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            continue

        if kind == "session.start":
            if not session_id:
                session_id = _as_str(data.get("sessionId"))
            if not cwd:
                context = data.get("context")
                if isinstance(context, dict):
                    cwd = _as_str(context.get("cwd"))
            if created_at is None:
                created_at = _parse_timestamp(data.get("startTime"))
            if data.get("interactive") is False or _as_str(data.get("mode")).lower() in (
                _ONE_SHOT_MODES
            ):
                one_shot = True

        elif kind == "user.message" and not first_prompt and data.get("parentToolCallId") is None:
            content = _as_str(data.get("content"))
            if content and not is_junk_prompt(content):
                first_prompt = content

        if session_id and cwd and first_prompt and created_at is not None:
            break

    if not saw_event and not workspace:
        return None

    if not session_id:
        session_id = session_dir.name
    if not session_id or not _ID_RE.fullmatch(session_id):
        return None
    if not cwd:
        return None

    last_event_at: datetime | None = None
    for event in iter_tail_records(ref.path):
        ts = _parse_timestamp(event.get("timestamp"))
        if ts is not None:
            last_event_at = ts

    ws_name = workspace.get("name", "")
    ws_summary = workspace.get("summary", "")
    name = clean_title(ws_name, limit=40) if ws_name else ""
    raw_name = ws_name if name else ""

    raw_title = _pick_title(ws_summary, first_prompt, ws_name)
    title = clean_title(raw_title) if raw_title else UNTITLED

    updated_at = _latest_dt(last_event_at, ws_updated_at) or created_at or ref.updated_at

    return SessionEntry(
        id=session_id,
        title=title or UNTITLED,
        source=Source.COPILOT,
        cwd=cwd,
        git_branch=None,
        updated_at=updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=name or None,
        raw_name=raw_name or None,
        one_shot=one_shot,
    )


def _read_workspace_yaml(path: Path) -> dict[str, str]:
    """零依赖读取扁平 `workspace.yaml` 顶层标量键值。文件缺失或坏掉返回空字典。"""
    raw = read_head_bytes(path, max_bytes=_MAX_YAML_BYTES)
    if not raw:
        return {}
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        if not raw_line or raw_line[0] in (" ", "\t", "#"):
            continue
        stripped = raw_line.strip()
        if not stripped or stripped in ("---", "..."):
            continue
        if ":" not in raw_line:
            continue
        key_part, value_part = raw_line.split(":", 1)
        key = key_part.strip().strip("'\"")
        if not key:
            continue
        parsed = _parse_yaml_scalar(value_part)
        if parsed:
            result[key] = parsed
    return result


def _parse_yaml_scalar(raw_value: str) -> str:
    value = raw_value.strip()
    if not value or value.startswith("#"):
        return ""
    if value[0] == "'":
        end = _find_single_quoted_end(value)
        if end is None:
            return ""
        return value[1:end].replace("''", "'").strip()
    if value[0] == '"':
        end = _find_double_quoted_end(value)
        if end is None:
            return ""
        quoted = value[: end + 1]
        try:
            decoded = json.loads(quoted)
        except ValueError:
            decoded = value[1:end]
        return decoded.strip() if isinstance(decoded, str) else ""
    # 无引号标量：只把前面带空白的 `#` 当行内注释
    comment_idx = value.find(" #")
    if comment_idx != -1:
        value = value[:comment_idx].rstrip()
    if value.lower() in _YAML_NULLS or value in ("|", ">", "|-", ">-", "|+", ">+"):
        return ""
    return value.strip()


def _find_single_quoted_end(value: str) -> int | None:
    i = 1
    n = len(value)
    while i < n:
        if value[i] == "'":
            if i + 1 < n and value[i + 1] == "'":
                i += 2
                continue
            return i
        i += 1
    return None


def _find_double_quoted_end(value: str) -> int | None:
    escaped = False
    for i in range(1, len(value)):
        ch = value[i]
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            return i
    return None


def _pick_title(*candidates: object) -> str:
    for candidate in candidates:
        text = _as_str(candidate)
        if text and not is_junk_prompt(text):
            return text
    return ""


def _latest_dt(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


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
