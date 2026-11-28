"""Oh My Pi (`omp`) 会话源：`~/.omp/agent/sessions/<project>/*.jsonl`。

⚠️ **本适配器依据 can1357/oh-my-pi 上游文档与 CC Switch 逆向整理的 omp 会话格式编写，
尚未在安装有 `omp` 的真机上验证**（本机未安装 Oh My Pi）。

格式沿用 Pi schema v3（直接复用 `pi.py` 的消息与目录解码工具），关键差异：
- 数据目录默认为 `~/.omp/agent/sessions`；支持 `PI_CODING_AGENT_SESSION_DIR`（平铺目录，
  相对路径依赖项目 cwd 因而拒绝全局扫描、绝不回退默认目录）、`OMP_PROFILE` / `PI_PROFILE`、
  `PI_CONFIG_DIR`、`PI_CODING_AGENT_DIR` 与已存在的 `$XDG_DATA_HOME/omp`。
- 文件首行可能带定宽标题槽 `{"type":"title","v":1,"title":"..."}`，会话头 `type:"session"`
  也可能带旧版 `title` 字段，后续还可出现 `type:"session_info"` 改名记录。
- 扫描只看项目目录下一层（`*/*.jsonl`），排除同名前缀产物目录里的子代理会话文件。
- 恢复命令：`omp --resume <id>`（短写法 `-r`，别名 `--session`）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

from ..jsonl import DEFAULT_HEAD_BYTES, iter_head_records, loads_or_none
from ..model import UNTITLED, FileRef, SessionEntry, Source
from ..text import clean_title, is_junk_prompt
from . import pi

_BUILTIN_DEFAULT_ROOT = Path.home() / ".omp" / "agent" / "sessions"
DEFAULT_ROOT = _BUILTIN_DEFAULT_ROOT

_MAX_RECORDS = 400
_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_RESERVED_DEVICES = frozenset({"CON", "PRN", "AUX", "NUL"})


def _normalize_profile(raw: str | None) -> str | None:
    if not raw:
        return None
    name = raw.strip()
    if not name or name == "default" or name.endswith("."):
        return None
    if not _PROFILE_RE.fullmatch(name):
        return None
    head = name.split(".", 1)[0].upper()
    if head in _RESERVED_DEVICES or (
        len(head) == 4 and head[:3] in ("COM", "LPT") and head[3].isdigit()
    ):
        return None
    return name


def default_root() -> Path:
    """按 omp 环境变量优先级解析默认会话目录，未设覆写时返回 `DEFAULT_ROOT`。"""
    session_dir = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "").strip()
    if session_dir:
        return Path(session_dir).expanduser()

    profile = _normalize_profile(os.environ.get("OMP_PROFILE") or os.environ.get("PI_PROFILE"))
    config_dir_env = os.environ.get("PI_CONFIG_DIR", "").strip()
    agent_dir_env = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    has_explicit_env = bool(profile or config_dir_env or agent_dir_env)

    # 测试通过 monkeypatch 替换 DEFAULT_ROOT 且未设环境变量时，直接尊重 DEFAULT_ROOT
    if not has_explicit_env and DEFAULT_ROOT != _BUILTIN_DEFAULT_ROOT:
        return DEFAULT_ROOT

    home = Path.home()
    rel_cfg = config_dir_env.lstrip("/\\") if config_dir_env else ".omp"
    cfg_root = home / (rel_cfg or ".omp")

    if profile is not None:
        default_agent = cfg_root / "profiles" / profile / "agent"
        agent = default_agent
    else:
        default_agent = cfg_root / "agent"
        inherited_profile = _normalize_profile(os.environ.get("PI_PROFILE"))
        candidate = Path(agent_dir_env).expanduser() if agent_dir_env else None
        if (
            candidate is not None
            and inherited_profile is not None
            and candidate == cfg_root / "profiles" / inherited_profile / "agent"
        ):
            candidate = None
        agent = candidate if candidate is not None and candidate.is_absolute() else default_agent

    if agent == default_agent:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        if xdg:
            xdg_root = Path(xdg).expanduser() / "omp"
            if profile is not None:
                xdg_root = xdg_root / "profiles" / profile
            if xdg_root.is_dir():
                return xdg_root / "sessions"

    if not has_explicit_env:
        return DEFAULT_ROOT
    return agent / "sessions"


def discover(root: Path | None = None) -> Iterator[FileRef]:
    """列出所有顶层会话文件。目录不存在或相对自定义路径安静返回空。"""
    if root is None:
        raw_session_dir = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "").strip()
        if raw_session_dir:
            flat_base = Path(raw_session_dir).expanduser()
            # 相对路径依赖启动时的项目 cwd，全局无法枚举，绝不回退默认目录
            if not flat_base.is_absolute() or not flat_base.is_dir():
                return
            for path in flat_base.glob("*.jsonl"):
                if not path.is_file():
                    continue
                ref = FileRef.from_path(path)
                if ref is not None and ref.size_bytes > 0:
                    yield ref
            return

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
    session_id = ""
    cwd = ""
    title = ""
    header_title = ""
    name = ""
    raw_name = ""
    saw_any = False

    head_covers_all = ref.size_bytes <= DEFAULT_HEAD_BYTES

    for index, record in enumerate(iter_head_records(ref.path)):
        if not head_covers_all and index >= _MAX_RECORDS:
            break
        saw_any = True
        record_type = record.get("type")

        if record_type == "title":
            candidate = record.get("title")
            if isinstance(candidate, str) and candidate.strip():
                name = clean_title(candidate, limit=40)
                raw_name = candidate

        elif record_type == "session":
            session_id = pi._first_str(record.get("id")) or session_id
            cwd = pi._first_str(record.get("cwd")) or cwd
            legacy_title = pi._first_str(record.get("title"))
            if legacy_title:
                header_title = legacy_title
                if not name:
                    name = clean_title(legacy_title, limit=40)
                    raw_name = legacy_title

        elif record_type == "session_info":
            candidate = record.get("name")
            if isinstance(candidate, str) and candidate.strip():
                name = clean_title(candidate, limit=40)
                raw_name = candidate

        elif not title and record_type == "message":
            text = pi._user_text(record)
            if text and not is_junk_prompt(text):
                title = clean_title(text)

        if not head_covers_all and title and cwd and session_id:
            break

    if not saw_any:
        return None

    if not head_covers_all:
        tail_name, tail_raw_name = pi._scan_tail_name(ref.path)
        if tail_name:
            name, raw_name = tail_name, tail_raw_name

    path = Path(ref.path)
    if not session_id:
        session_id = pi._id_from_filename(path.stem)
    if not session_id:
        return None
    if not cwd:
        cwd = pi.decode_project_dir(path.parent.name)

    if not title and header_title and not is_junk_prompt(header_title):
        title = clean_title(header_title)

    return SessionEntry(
        id=session_id,
        title=title or UNTITLED,
        source=Source.OMP,
        cwd=cwd or str(Path.home()),
        git_branch=None,
        updated_at=ref.updated_at,
        path=ref.path,
        size_bytes=ref.size_bytes,
        name=name or None,
        raw_name=raw_name or None,
    )


def latest_raw_name(path: str) -> str | None:
    """整份文件里最后一次生效的会话名原文（覆盖 `title` 槽、`session.title` 与 `session_info`）。"""
    name: str | None = None
    saw_title_slot = False
    try:
        with open(path, "rb") as fh:  # noqa: PTH123 — 逐行流式读，同 pi.py / claude.py
            for line in fh:
                if (
                    b'"session_info"' not in line
                    and b'"title"' not in line
                    and b'"session"' not in line
                    and b"\\u" not in line
                ):
                    continue
                record = loads_or_none(line)
                if not isinstance(record, dict):
                    continue
                record_type = record.get("type")
                if record_type == "title":
                    candidate = record.get("title")
                    if isinstance(candidate, str) and candidate.strip():
                        name = candidate
                        saw_title_slot = True
                elif record_type == "session" and not saw_title_slot and name is None:
                    candidate = record.get("title")
                    if isinstance(candidate, str) and candidate.strip():
                        name = candidate
                elif record_type == "session_info":
                    candidate = record.get("name")
                    if isinstance(candidate, str) and candidate.strip():
                        name = candidate
    except OSError:
        return None
    return name
