"""`atm cleanup` 与手动删除/归档（`atm delete` / `rm`、TUI `^D`）。

设计原则（与 AGENTS.md 硬规则第 1 条的显式例外边界）：
- 索引 / 列表 / 选择器浏览 / 侧栏刷新 / 体检 / 恢复全程保持只读，永不自动修改 CLI 会话目录。
- 仅在用户显式触发以下两个入口时才动文件：
  1. `atm cleanup --archive` / `--delete`：批量处理一次性（one-shot）会话；不带动作或带
     `--dry-run` 一律只预览，**绝不触碰**常规交互或手动命名会话（`entry.name`）。
  2. `atm delete`（别名 `rm`）与 `pick`/`sidebar` 内的 `^D`：由用户显式选中目标并二次确认后，
     归档（Codex）或删除指定的文件型会话（允许常规与已命名会话）。
- 共享 SQLite 库来源（`opencode` / `agy` / `mcode`）一律跳过并拒绝按路径删除。
- Codex 优先推荐归档：把 rollout 移到 `<codex_home>/archived_sessions/` 并尽力
  同步已存在的 `state_5.sqlite`（`archived=1` / `rollout_path`），CC Switch 照常扫描
  `archived_sessions/` 统计 token 用量，零漏统计，且 `atm` 与 `codex resume` 立刻清爽。
- 本模块不 import `tmux` / `curses`，纯标准库，测试全部走 `tmp_path`。
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import sqlite3
import time
import tomllib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from . import cache as cache_mod
from . import index as index_mod
from .i18n import _
from .model import SessionEntry, Source

DEFAULT_DELETE_OLDER_THAN = "7d"
RECENT_DELETE_WARN_SECONDS = 600
_SQLITE_TIMEOUT_SECONDS = 2.0
_CODEX_STATE_DB = "state_5.sqlite"
_CODEX_SQLITE_HOME_ENV = "CODEX_SQLITE_HOME"

_DURATION_RE = re.compile(r"^\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[smhdw]?)\s*$", re.IGNORECASE)
_UNIT_SECONDS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 7 * 86400.0,
}

# 共享单个 SQLite 库的来源：单条会话不是独立文件，绝不可按路径删除。
_SHARED_DB_SOURCES: frozenset[Source] = frozenset({Source.OPENCODE, Source.AGY, Source.MCODE})

# 单文件会话源（删除即 unlink 本身）。
_SINGLE_FILE_DELETE_SOURCES: frozenset[Source] = frozenset(
    {Source.CODEX, Source.GEMINI, Source.PI, Source.OMP}
)

# 单文件 + 可选同名 sidecar 目录的来源（如 `<sessionId>.jsonl` + `<sessionId>/`）。
_SIDECAR_FILE_DELETE_SOURCES: frozenset[Source] = frozenset({Source.CLAUDE, Source.CODEBUDDY})


class CleanupError(RuntimeError):
    """参数不合法或清理前置条件不满足。"""


class CleanupAction(StrEnum):
    PREVIEW = "preview"
    ARCHIVE = "archive"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class CleanupItem:
    entry: SessionEntry
    action: CleanupAction
    target_path: Path | None = None
    dest_path: Path | None = None
    sidecar_path: Path | None = None
    codex_home: Path | None = None
    skip_reason: str | None = None
    state_db_updated: bool = False
    warning: str | None = None

    @property
    def actionable(self) -> bool:
        return self.skip_reason is None and self.target_path is not None


@dataclass(frozen=True, slots=True)
class CleanupPlan:
    action: CleanupAction
    items: tuple[CleanupItem, ...]
    skipped: tuple[CleanupItem, ...]
    older_than: timedelta | None = None
    warnings: tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum(item.entry.size_bytes for item in self.items)

    @property
    def archivable_count(self) -> int:
        return sum(1 for item in self.items if item.entry.source is Source.CODEX)


@dataclass(frozen=True, slots=True)
class CleanupOutcome:
    action: CleanupAction
    succeeded: tuple[CleanupItem, ...]
    failed: tuple[tuple[CleanupItem, str], ...]
    skipped: tuple[CleanupItem, ...]
    warnings: tuple[str, ...] = ()
    cache_updated: bool = False

    @property
    def freed_bytes(self) -> int:
        return sum(item.entry.size_bytes for item in self.succeeded)


def parse_duration(spec: str) -> timedelta:
    """解析人类可读时长（如 `7d`、`24h`、`30m`、`1.5d`、`0`）。"""
    match = _DURATION_RE.match(spec)
    if match is None:
        raise CleanupError(_("无效的时间范围 {spec!r}（示例：7d、24h、30m、0）").format(spec=spec))
    value = float(match.group("num"))
    unit = match.group("unit").lower()
    if value < 0 or value != value:
        raise CleanupError(_("无效的时间范围 {spec!r}（示例：7d、24h、30m、0）").format(spec=spec))
    if not unit:
        if value != 0:
            raise CleanupError(
                _("时间范围 {spec!r} 缺少单位（示例：7d、24h、30m，或 0）").format(spec=spec)
            )
        return timedelta(0)
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


def format_bytes(size_bytes: int) -> str:
    """把字节数格式化成人类可读短串。"""
    if size_bytes < 1024:
        return f"{size_bytes}B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f}KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f}MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f}GB"


def plan_cleanup(
    entries: Iterable[SessionEntry],
    *,
    action: CleanupAction,
    older_than: timedelta | None = None,
    now: datetime | None = None,
) -> CleanupPlan:
    """从会话列表里筛出可清理的一次性会话并生成执行计划（纯只读，不碰磁盘写入）。"""
    ref_now = now or datetime.now(tz=UTC)
    min_age = older_than if older_than is not None and older_than.total_seconds() > 0 else None

    actionable: list[CleanupItem] = []
    skipped: list[CleanupItem] = []
    warnings: list[str] = []

    if action is CleanupAction.DELETE and (
        older_than is None or older_than.total_seconds() < RECENT_DELETE_WARN_SECONDS
    ):
        warnings.append(
            _("提示：删除 10 分钟内的会话可能早于 CC Switch 同步用量；Codex 建议改用 --archive")
        )

    for entry in entries:
        # 纵深防御：无论调用方传了什么，绝不把常规交互或手动命名的会话放进清理计划。
        if entry.name or not index_mod.is_demoted(entry):
            continue
        if min_age is not None and (ref_now - entry.updated_at) < min_age:
            continue

        item = _classify_entry(entry, action=action)
        if item.actionable:
            actionable.append(item)
        else:
            skipped.append(item)

    return CleanupPlan(
        action=action,
        items=tuple(actionable),
        skipped=tuple(skipped),
        older_than=older_than,
        warnings=tuple(warnings),
    )


def can_archive(entry: SessionEntry) -> bool:
    """判断单条会话是否支持原生归档（当前仅 Codex sessions/ 下未冲突的 rollout）。"""
    return _classify_archive(entry).actionable


def classify_manual(entry: SessionEntry, *, action: CleanupAction) -> CleanupItem:
    """按手动删除/归档规则分类单条用户显式选中的会话（不限制是否 one-shot / 已命名）。"""
    return _classify_entry(entry, action=action)


def plan_manual_delete(
    entries: Iterable[SessionEntry],
    *,
    action: CleanupAction = CleanupAction.DELETE,
    now: datetime | None = None,
) -> CleanupPlan:
    """为用户显式选中的会话生成手动删除或归档计划（纯只读，去重，允许常规与已命名会话）。"""
    if action is CleanupAction.PREVIEW:
        raise CleanupError(_("手动操作计划只接受 DELETE 或 ARCHIVE"))

    ref_now = now or datetime.now(tz=UTC)
    actionable: list[CleanupItem] = []
    skipped: list[CleanupItem] = []
    warnings: list[str] = []
    seen: set[tuple[Source, str, str]] = set()

    for entry in entries:
        key = (entry.source, entry.id, entry.path)
        if key in seen:
            continue
        seen.add(key)

        item = classify_manual(entry, action=action)
        if item.actionable:
            actionable.append(item)
        else:
            skipped.append(item)

    if action is CleanupAction.DELETE and any(
        (ref_now - item.entry.updated_at).total_seconds() < RECENT_DELETE_WARN_SECONDS
        for item in actionable
    ):
        warnings.append(
            _("提示：删除 10 分钟内的会话可能早于 CC Switch 同步用量；Codex 建议改用 --archive")
        )

    return CleanupPlan(
        action=action,
        items=tuple(actionable),
        skipped=tuple(skipped),
        older_than=None,
        warnings=tuple(warnings),
    )


def execute_cleanup(
    plan: CleanupPlan,
    *,
    cache_path: Path | None = None,
) -> CleanupOutcome:
    """按计划执行归档或删除，并同步从 atm 索引缓存移除已处理路径。"""
    if plan.action is CleanupAction.PREVIEW or not plan.items:
        return CleanupOutcome(
            action=plan.action,
            succeeded=(),
            failed=(),
            skipped=plan.skipped,
            warnings=plan.warnings,
            cache_updated=False,
        )

    succeeded: list[CleanupItem] = []
    failed: list[tuple[CleanupItem, str]] = []
    warnings: list[str] = list(plan.warnings)
    removed_cache_paths: set[str] = set()

    for item in plan.items:
        try:
            if plan.action is CleanupAction.ARCHIVE:
                done = _archive_item(item)
            elif plan.action is CleanupAction.DELETE:
                done = _delete_item(item)
            else:  # pragma: no cover — exhaustive enum guard
                continue
        except OSError as exc:
            failed.append((item, str(exc)))
            continue

        succeeded.append(done)
        removed_cache_paths.add(item.entry.path)
        if done.warning:
            warnings.append(done.warning)

    cache_updated = False
    if removed_cache_paths:
        cache_updated = _drop_from_cache(removed_cache_paths, cache_path=cache_path)

    return CleanupOutcome(
        action=plan.action,
        succeeded=tuple(succeeded),
        failed=tuple(failed),
        skipped=plan.skipped,
        warnings=tuple(dict.fromkeys(warnings)),
        cache_updated=cache_updated,
    )


def _classify_entry(entry: SessionEntry, *, action: CleanupAction) -> CleanupItem:
    if action is CleanupAction.ARCHIVE:
        return _classify_archive(entry)
    if action is CleanupAction.DELETE:
        return _classify_delete(entry)
    # PREVIEW：优先展示 Codex 归档目标，其余展示可删除目标，不可操作项归入 skipped
    if entry.source is Source.CODEX:
        item = _classify_archive(entry)
        return replace(item, action=CleanupAction.PREVIEW)
    item = _classify_delete(entry)
    return replace(item, action=CleanupAction.PREVIEW)


def _classify_archive(entry: SessionEntry) -> CleanupItem:
    if entry.source is not Source.CODEX:
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            skip_reason=_("--archive 仅支持 Codex（其余来源无原生归档目录）"),
        )
    if "#" in entry.path:
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            skip_reason=_("会话路径不是独立文件，已跳过"),
        )
    src = Path(entry.path)
    if src.is_symlink():
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            skip_reason=_("符号链接文件，已跳过"),
        )
    if not src.is_file():
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            skip_reason=_("会话文件已不存在"),
        )
    resolved = _codex_archive_location(src)
    if resolved is None:
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            skip_reason=_("路径不在 Codex sessions/ 目录下，已跳过"),
        )
    codex_home, dest = resolved
    if dest.exists():
        return CleanupItem(
            entry=entry,
            action=CleanupAction.ARCHIVE,
            target_path=src,
            dest_path=dest,
            codex_home=codex_home,
            skip_reason=_("archived_sessions/ 已存在同名文件，已跳过防覆盖"),
        )
    return CleanupItem(
        entry=entry,
        action=CleanupAction.ARCHIVE,
        target_path=src,
        dest_path=dest,
        codex_home=codex_home,
    )


def _classify_delete(entry: SessionEntry) -> CleanupItem:
    if entry.source in _SHARED_DB_SOURCES or "#" in entry.path:
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            skip_reason=_("共享 SQLite 库来源，暂不支持按文件删除"),
        )

    src = Path(entry.path)
    if src.is_symlink():
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            skip_reason=_("符号链接文件，已跳过"),
        )

    if entry.source is Source.COPILOT:
        session_dir = src.parent
        if src.name != "events.jsonl" or session_dir.name != entry.id or session_dir.is_symlink():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话目录结构不匹配预期，已跳过"),
            )
        if not src.is_file():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话文件已不存在"),
            )
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            target_path=session_dir,
        )

    if entry.source is Source.GROK:
        session_dir = src.parent
        under_grok_sessions = any(
            parent.name in ("sessions", "archived_sessions") for parent in session_dir.parents
        )
        if (
            src.name != "summary.json"
            or session_dir.name != entry.id
            or session_dir.is_symlink()
            or not under_grok_sessions
        ):
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话目录结构不匹配预期，已跳过"),
            )
        if not src.is_file():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话文件已不存在"),
            )
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            target_path=session_dir,
        )

    if entry.source is Source.KIMI:
        if len(src.parts) < 5 or src.parts[-3:] != ("agents", "main", "wire.jsonl"):
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话目录结构不匹配预期，已跳过"),
            )
        session_dir = src.parents[2]
        if (
            session_dir.name != entry.id
            or session_dir.parent.parent.name != "sessions"
            or session_dir.is_symlink()
            or src.parent.is_symlink()
            or src.parents[1].is_symlink()
        ):
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话目录结构不匹配预期，已跳过"),
            )
        if not src.is_file():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话文件已不存在"),
            )
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            target_path=session_dir,
        )

    if entry.source in _SINGLE_FILE_DELETE_SOURCES:
        if not src.is_file():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话文件已不存在"),
            )
        codex_home: Path | None = None
        if entry.source is Source.CODEX:
            loc = _codex_archive_location(src)
            codex_home = loc[0] if loc is not None else None
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            target_path=src,
            codex_home=codex_home,
        )

    if entry.source in _SIDECAR_FILE_DELETE_SOURCES:
        if not src.is_file():
            return CleanupItem(
                entry=entry,
                action=CleanupAction.DELETE,
                skip_reason=_("会话文件已不存在"),
            )
        sidecar = src.with_suffix("")
        valid_sidecar = sidecar if sidecar.is_dir() and not sidecar.is_symlink() else None
        return CleanupItem(
            entry=entry,
            action=CleanupAction.DELETE,
            target_path=src,
            sidecar_path=valid_sidecar,
        )

    return CleanupItem(
        entry=entry,
        action=CleanupAction.DELETE,
        skip_reason=_("暂不支持自动删除该来源的目录结构"),
    )


def _codex_archive_location(src: Path) -> tuple[Path, Path] | None:
    """从 `.../sessions/YYYY/MM/DD/rollout-*.jsonl` 推导出 `(codex_home, archived_dest)`。"""
    if src.suffix != ".jsonl":
        return None
    for ancestor in src.parents:
        if ancestor.name == "sessions":
            codex_home = ancestor.parent
            return codex_home, codex_home / "archived_sessions" / src.name
    return None


def _move_without_overwrite(src: Path, dest: Path) -> None:
    """不覆盖目标文件的安全移动：同文件系统用硬链+删源防竞态，跨盘回退 shutil.move。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))
    try:
        os.link(src, dest)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            raise
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise
        shutil.move(str(src), str(dest))
    else:
        src.unlink()


def _archive_item(item: CleanupItem) -> CleanupItem:
    assert item.target_path is not None and item.dest_path is not None
    src = item.target_path
    dest = item.dest_path
    if src.is_symlink() or not src.is_file():
        raise FileNotFoundError(str(src))
    _move_without_overwrite(src, dest)

    db_updated = False
    warning: str | None = None
    if item.codex_home is not None:
        db_updated, warning = _sync_codex_state_db(
            item.codex_home, item.entry.id, dest, delete=False
        )
    return replace(item, state_db_updated=db_updated, warning=warning)


def _delete_item(item: CleanupItem) -> CleanupItem:
    assert item.target_path is not None
    target = item.target_path
    if target.is_symlink():
        raise OSError(_("拒绝删除符号链接：{path}").format(path=target))

    if item.entry.source is Source.COPILOT:
        sentinel = target / "events.jsonl"
        if not target.is_dir() or sentinel.is_symlink() or not sentinel.is_file():
            raise FileNotFoundError(str(target))
        shutil.rmtree(target)
    elif item.entry.source is Source.GROK:
        sentinel = target / "summary.json"
        if not target.is_dir() or sentinel.is_symlink() or not sentinel.is_file():
            raise FileNotFoundError(str(target))
        shutil.rmtree(target)
    elif item.entry.source is Source.KIMI:
        sentinel = target / "agents" / "main" / "wire.jsonl"
        if not target.is_dir() or sentinel.is_symlink() or not sentinel.is_file():
            raise FileNotFoundError(str(target))
        shutil.rmtree(target)
    else:
        if not target.is_file():
            raise FileNotFoundError(str(target))
        target.unlink()
        if (
            item.sidecar_path is not None
            and item.sidecar_path.is_dir()
            and not item.sidecar_path.is_symlink()
        ):
            shutil.rmtree(item.sidecar_path)

    db_updated = False
    warning: str | None = None
    if item.entry.source is Source.CODEX and item.codex_home is not None:
        db_updated, warning = _sync_codex_state_db(
            item.codex_home, item.entry.id, None, delete=True
        )
    return replace(item, state_db_updated=db_updated, warning=warning)


def _codex_state_db_paths(codex_home: Path) -> list[Path]:
    """解析已存在的 Codex `state_5.sqlite` 路径（含 `sqlite_home` 配置与环境变量）。"""
    candidates: list[Path] = [codex_home / _CODEX_STATE_DB]
    sqlite_home = _sqlite_home_from_config(codex_home / "config.toml")
    if sqlite_home is None:
        raw_env = os.environ.get(_CODEX_SQLITE_HOME_ENV, "").strip()
        if raw_env:
            sqlite_home = Path(raw_env).expanduser()
    if sqlite_home is not None:
        extra = sqlite_home / _CODEX_STATE_DB
        if extra not in candidates:
            candidates.append(extra)
    return [path for path in candidates if path.is_file()]


def _sqlite_home_from_config(config_path: Path) -> Path | None:
    if not config_path.is_file():
        return None
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    raw = data.get("sqlite_home")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return None


def _sync_codex_state_db(
    codex_home: Path,
    session_id: str,
    dest_path: Path | None,
    *,
    delete: bool,
) -> tuple[bool, str | None]:
    """尽力同步已存在的 Codex `state_5.sqlite`（绝不新建库，锁冲突降级为告警）。"""
    db_paths = _codex_state_db_paths(codex_home)
    if not db_paths:
        return False, None

    updated_any = False
    warnings: list[str] = []
    now_ts = int(time.time())

    for db_path in db_paths:
        try:
            with contextlib.closing(
                sqlite3.connect(str(db_path), timeout=_SQLITE_TIMEOUT_SECONDS)
            ) as conn:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(threads)").fetchall()
                    if len(row) > 1
                }
                if "id" not in cols:
                    continue
                if delete:
                    cur = conn.execute("DELETE FROM threads WHERE id = ?", (session_id,))
                    if cur.rowcount > 0:
                        updated_any = True
                else:
                    set_clauses: list[str] = []
                    params: list[object] = []
                    if "archived" in cols:
                        set_clauses.append("archived = ?")
                        params.append(1)
                    if "archived_at" in cols:
                        set_clauses.append("archived_at = ?")
                        params.append(now_ts)
                    if "rollout_path" in cols and dest_path is not None:
                        row = conn.execute(
                            "SELECT rollout_path FROM threads WHERE id = ?", (session_id,)
                        ).fetchone()
                        if row is not None:
                            new_path = _format_rollout_path(row[0], codex_home, dest_path)
                            set_clauses.append("rollout_path = ?")
                            params.append(new_path)
                    if not set_clauses:
                        continue
                    params.append(session_id)
                    cur = conn.execute(
                        f"UPDATE threads SET {', '.join(set_clauses)} WHERE id = ?",
                        params,
                    )
                    if cur.rowcount > 0:
                        updated_any = True
                conn.commit()
        except sqlite3.Error as exc:
            warnings.append(
                _("Codex 状态库 {path} 未同步（{err}）；文件操作已完成").format(
                    path=db_path, err=exc
                )
            )

    return updated_any, ("; ".join(warnings) if warnings else None)


def _format_rollout_path(existing: object, codex_home: Path, dest_path: Path) -> str:
    """保持 `state_5.sqlite` 原有的绝对/相对路径写法。"""
    if isinstance(existing, str) and existing.strip() and not Path(existing).is_absolute():
        with contextlib.suppress(ValueError):
            return dest_path.relative_to(codex_home).as_posix()
    return str(dest_path)


def _drop_from_cache(removed_paths: set[str], *, cache_path: Path | None = None) -> bool:
    """把已归档/删除的文件路径立刻从 atm 缓存里剔除，避免列表残留脏条目。"""
    on_disk = cache_mod.load(cache_path)
    if not on_disk.entries:
        return False
    remaining = {
        path: cached for path, cached in on_disk.entries.items() if path not in removed_paths
    }
    if len(remaining) == len(on_disk.entries):
        return False
    return cache_mod.save(cache_mod.IndexCache(entries=remaining), cache_path)


def item_to_json(item: CleanupItem) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": item.entry.id,
        "source": item.entry.source.value,
        "title": item.entry.title,
        "cwd": item.entry.cwd,
        "updatedAt": item.entry.updated_at.isoformat(),
        "sizeBytes": item.entry.size_bytes,
        "path": item.entry.path,
    }
    if item.dest_path is not None:
        payload["destPath"] = str(item.dest_path)
    if item.sidecar_path is not None:
        payload["sidecarPath"] = str(item.sidecar_path)
    if item.skip_reason is not None:
        payload["skipReason"] = item.skip_reason
    if item.state_db_updated:
        payload["stateDbUpdated"] = True
    if item.warning is not None:
        payload["warning"] = item.warning
    return payload


def plan_to_json(plan: CleanupPlan, *, dry_run: bool = True) -> dict[str, object]:
    return {
        "action": plan.action.value,
        "dryRun": dry_run,
        "olderThanSeconds": (
            int(plan.older_than.total_seconds()) if plan.older_than is not None else None
        ),
        "count": len(plan.items),
        "skippedCount": len(plan.skipped),
        "totalBytes": plan.total_bytes,
        "warnings": list(plan.warnings),
        "items": [item_to_json(item) for item in plan.items],
        "skipped": [item_to_json(item) for item in plan.skipped],
    }


def outcome_to_json(outcome: CleanupOutcome) -> dict[str, object]:
    return {
        "action": outcome.action.value,
        "dryRun": False,
        "succeededCount": len(outcome.succeeded),
        "failedCount": len(outcome.failed),
        "skippedCount": len(outcome.skipped),
        "freedBytes": outcome.freed_bytes,
        "cacheUpdated": outcome.cache_updated,
        "warnings": list(outcome.warnings),
        "succeeded": [item_to_json(item) for item in outcome.succeeded],
        "failed": [{**item_to_json(item), "error": err} for item, err in outcome.failed],
        "skipped": [item_to_json(item) for item in outcome.skipped],
    }


__all__: Sequence[str] = (
    "DEFAULT_DELETE_OLDER_THAN",
    "RECENT_DELETE_WARN_SECONDS",
    "CleanupAction",
    "CleanupError",
    "CleanupItem",
    "CleanupOutcome",
    "CleanupPlan",
    "can_archive",
    "classify_manual",
    "execute_cleanup",
    "format_bytes",
    "item_to_json",
    "outcome_to_json",
    "parse_duration",
    "plan_cleanup",
    "plan_manual_delete",
    "plan_to_json",
)
