"""MiniMax Code (`mcode`) 会话源：`~/.minimax/v2/sqlite/runtime-state.sqlite`（SQLite）。

⚠️ **本适配器依据 CC Switch 逆向整理的 MiniMax Code SQLite 结构与上游 CLI 文档编写，
尚未在安装有 `mcode` 的真机上验证**（本机未安装 MiniMax Code）。

已知结构与约定：
- 数据目录默认为 `~/.minimax`，依次支持环境变量 `MINIMAX_DATA_DIR`、`MAVIS_DATA_DIR` 覆盖。
- 会话主表 `local_runtime_sessions`（位于 `<root>/v2/sqlite/runtime-state.sqlite`），
  只读打开（`mode=ro`）；过滤 `visibility <> 'hidden'`、`archived = 0`、
  `parent_session_id IS NULL` 以及 `session_kind NOT IN ('peek', 'channel', 'cron')`。
- 与 `opencode.py` / `agy.py` 相同，给每条会话生成合成路径 `<db>#<session_id>`，
  按该行 `updated_at_ms` 粒度失效缓存。
- 恢复命令：`mcode --session <id>`。
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt

DB_NAME = "runtime-state.sqlite"
DB_REL_PATH = Path("v2") / "sqlite" / DB_NAME
DEFAULT_ROOT = Path.home() / ".minimax"

_BUSY_TIMEOUT_MS = 500
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def default_root() -> Path:
    """优先读 `MINIMAX_DATA_DIR`，其次 `MAVIS_DATA_DIR`，未设时回退到 `DEFAULT_ROOT`。"""
    for env_name in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
        override = os.environ.get(env_name, "").strip()
        if override:
            return Path(override).expanduser()
    return DEFAULT_ROOT


def _db_path(root: Path | None = None) -> Path:
    return (root or default_root()) / DB_REL_PATH


def load_sessions(root: Path | None = None) -> dict[str, dict]:
    """一次查出全部可见顶层会话：{session_id: 行}。库不在 / 损坏 / 被锁均返回空表。"""
    return _load_sessions_from_db(_db_path(root))


def _load_sessions_from_db(db: Path) -> dict[str, dict]:
    if not db.is_file():
        return {}
    try:
        with contextlib.closing(_connect(db)) as conn:
            rows = conn.execute(
                "SELECT session_id, title, workspace_dir, created_at_ms, updated_at_ms"
                " FROM local_runtime_sessions"
                " WHERE visibility <> 'hidden'"
                "   AND archived = 0"
                "   AND parent_session_id IS NULL"
                "   AND session_kind NOT IN ('peek', 'channel', 'cron')"
            ).fetchall()
            sizes = _load_message_sizes(conn)
    except (sqlite3.Error, OSError):
        return {}

    sessions: dict[str, dict] = {}
    for row in rows:
        session = dict(row)
        session_id = session.get("session_id")
        if not isinstance(session_id, str) or not _ID_RE.fullmatch(session_id):
            continue
        session["size_bytes"] = int(sizes.get(session_id) or 0)
        sessions[session_id] = session
    return sessions


def _load_message_sizes(conn: sqlite3.Connection) -> dict[str, int]:
    """可选聚合消息表字节数；上游缺表或改名时静默返回空，不影响会话列表。"""
    sizes: dict[str, int] = {}
    for sql in (
        "SELECT session_id, SUM(LENGTH(data_json))"
        " FROM local_runtime_message_rows GROUP BY session_id",
        "SELECT session_id, SUM(LENGTH(display_messages_json))"
        " FROM local_runtime_messages GROUP BY session_id",
    ):
        try:
            for sid, total in conn.execute(sql).fetchall():
                if isinstance(sid, str) and isinstance(total, int) and total > 0:
                    sizes[sid] = max(sizes.get(sid, 0), total)
        except sqlite3.Error:
            continue
    return sizes


def discover(
    root: Path | None = None, sessions: dict[str, dict] | None = None
) -> Iterator[FileRef]:
    """每条顶层会话生成一个 `<db>#<session_id>` 合成 FileRef，实现单会话粒度缓存失效。"""
    db = _db_path(root)
    known = sessions if sessions is not None else _load_sessions_from_db(db)
    for session_id, session in known.items():
        updated_ms = _as_int(session.get("updated_at_ms")) or _as_int(session.get("created_at_ms"))
        if updated_ms is None or updated_ms <= 0:
            continue
        yield FileRef(
            path=f"{db}#{session_id}",
            mtime_ns=updated_ms * 1_000_000,
            size_bytes=int(session.get("size_bytes") or 0),
        )


def parse(ref: FileRef, sessions: dict[str, dict] | None = None) -> SessionEntry | None:
    db_path, _, session_id = ref.path.rpartition("#")
    if not db_path or not session_id or not _ID_RE.fullmatch(session_id):
        return None
    known = sessions if sessions is not None else _load_sessions_from_db(Path(db_path))
    session = known.get(session_id)
    if session is None:
        return None

    cwd = _as_str(session.get("workspace_dir"))
    if not cwd:
        return None

    raw_title = _as_str(session.get("title"))
    title = clean_title(raw_title) if raw_title and not is_junk_prompt(raw_title) else UNTITLED

    return SessionEntry(
        id=session_id,
        title=title or UNTITLED,
        source=Source.MCODE,
        cwd=cwd,
        git_branch=None,
        updated_at=ref.updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=None,
    )


def prepare_ingest(
    root: Path | None = None, roots: object | None = None
) -> tuple[Iterator[FileRef], Callable[[FileRef], SessionEntry | None]]:
    sessions = load_sessions(root)
    return discover(root, sessions), lambda ref: parse(ref, sessions)


def _connect(db: Path) -> sqlite3.Connection:
    """只读打开。**绝不**写别人的库 —— 会话数据只读是本项目的硬规则第 1 条。"""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    return conn


def _as_str(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
