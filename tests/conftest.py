"""测试用的假语料。

每个 fixture 的记录形状都照着**实测的真实文件**写（2026-08-12 本机语料），
不是照文档猜的 —— 项目 README 里关于这两个格式的描述有三处已经过时。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def write_jsonl(path: Path, records: list[dict | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for record in records:
        lines.append(record if isinstance(record, str) else json.dumps(record, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def claude_root(tmp_path: Path) -> Path:
    return tmp_path / "claude" / "projects"


@pytest.fixture
def codex_root(tmp_path: Path) -> Path:
    return tmp_path / "codex" / "sessions"


@pytest.fixture
def claude_session(claude_root: Path) -> Path:
    """一个典型的 Claude 会话：首条 user 是 isMeta 的 caveat，真标题在第二条。"""
    return write_jsonl(
        claude_root / "-home-user-IdeaProjects-demo" / "aaaaaaaa-1111-2222-3333-444444444444.jsonl",
        [
            {
                "type": "last-prompt",
                "leafUuid": "x",
                "sessionId": "aaaaaaaa-1111-2222-3333-444444444444",
            },
            {
                "type": "user",
                "isMeta": True,
                "sessionId": "aaaaaaaa-1111-2222-3333-444444444444",
                "message": {
                    "role": "user",
                    "content": "<local-command-caveat>Caveat: ...</local-command-caveat>",
                },
            },
            {
                "type": "user",
                "sessionId": "aaaaaaaa-1111-2222-3333-444444444444",
                "cwd": "/home/user/IdeaProjects/demo",
                "gitBranch": "feature/atm",
                "message": {"role": "user", "content": "帮我把索引层的缓存加上\n第二行会被折叠"},
            },
            {"type": "assistant", "message": {"role": "assistant", "content": "好的"}},
        ],
    )


@pytest.fixture
def pi_root(tmp_path: Path) -> Path:
    return tmp_path / "pi" / "agent" / "sessions"


@pytest.fixture
def opencode_root(tmp_path: Path) -> Path:
    """opencode 的数据目录替身。库文件由 `write_opencode_db` 建。"""
    return tmp_path / "opencode"


@pytest.fixture
def gemini_root(tmp_path: Path) -> Path:
    """`~/.gemini/tmp` 的替身。projects.json 是它的**同级**文件，所以要多一层 gemini/。"""
    return tmp_path / "gemini" / "tmp"


@pytest.fixture
def agy_root(tmp_path: Path) -> Path:
    """`~/.gemini/antigravity-cli` 的替身。库文件由 `write_agy_db` 建。"""
    return tmp_path / "gemini" / "antigravity-cli"


@pytest.fixture
def grok_root(tmp_path: Path) -> Path:
    return tmp_path / "grok"


@pytest.fixture
def mcode_root(tmp_path: Path) -> Path:
    return tmp_path / "minimax"


@pytest.fixture
def kimi_root(tmp_path: Path) -> Path:
    return tmp_path / "kimi-code"


@pytest.fixture
def omp_root(tmp_path: Path) -> Path:
    return tmp_path / "omp" / "agent" / "sessions"


@pytest.fixture
def copilot_root(tmp_path: Path) -> Path:
    return tmp_path / "copilot" / "session-state"


@pytest.fixture
def codebuddy_root(tmp_path: Path) -> Path:
    return tmp_path / "codebuddy" / "projects"


@pytest.fixture
def rovo_root(tmp_path: Path) -> Path:
    return tmp_path / ".rovo" / "sessions"


@pytest.fixture(autouse=True)
def _isolate_source_roots(tmp_path: Path, monkeypatch):
    """把所有数据源的 DEFAULT_ROOT 指到一个不存在的临时目录。

    为什么必须 autouse：`DEFAULT_ROOT` 是 **import 时**用 `Path.home()` 算好的常量，
    测试里再 monkeypatch `Path.home` 已经晚了 —— 那些不显式传 root 的调用
    （`atm doctor` 走的 `mod.discover()`）会去读开发者**真实的** ~/.claude / ~/.gemini。
    仓库硬规则第 1 条是「会话数据只读、测试只用自己的语料」，这里从根上堵死。
    要用真语料形状的测试自己传 root，不受影响。
    """
    from atm import harnesses
    from atm.sources import codex

    isolated = tmp_path / "no-real-sessions"
    for spec in harnesses.HARNESSES:
        if spec.root_env:
            monkeypatch.delenv(spec.root_env, raising=False)
        for env_var in spec.extra_root_envs:
            monkeypatch.delenv(env_var, raising=False)
        monkeypatch.setattr(spec.adapter(), "DEFAULT_ROOT", isolated / spec.source.value)
    monkeypatch.setattr(codex, "LEGACY_INDEX", isolated / "no-legacy.jsonl")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    return isolated


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path: Path, monkeypatch):
    """把 `atm config` 的文件指到临时目录。

    为什么必须 autouse：任何走 `config.load()` 的路径（`atm doctor`、`restore --boot` 的闸门、
    `_memory_limit`）在测试里都会读**开发者真实的** ~/.config/atm/config.toml，于是测试结果
    取决于开发者机器上的设置。2026-09-12 就这么挂过一次：真机上把 `restore.on-boot` 设成 true，
    `test_boot_mode_stands_down_and_says_why` 立刻变红 —— 它断言的是「默认关所以闸门拒绝」，
    而那个默认值被真实配置盖掉了。CI 上没有这个文件，所以一直是绿的，问题只在真机上出现。
    要测具体配置的用例自己 `config.save()` 到这个隔离路径，不受影响。
    """
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "isolated-atm" / "config.toml"))


@pytest.fixture(autouse=True)
def _pin_cli_language(monkeypatch):
    """测试里的断言写的是中文原文；把界面语言钉死在 zh，不受开发者机器 LANG 影响。
    test_i18n.py 自己会覆盖这个设置。"""
    from atm import i18n

    monkeypatch.setenv("ATM_LANG", "zh")
    i18n.reset_lang()
    yield
    i18n.reset_lang()


def write_opencode_db(root: Path, sessions: list[dict], parts: list[dict] | None = None) -> Path:
    """造一个 opencode 形状的 SQLite 库。

    只建 atm 真正读的三张表和它读的列 —— 上游 session 表有 28 列，
    照抄全部只会让「上游加了一列」变成测试要改的事。
    """
    import json as _json
    import sqlite3

    root.mkdir(parents=True, exist_ok=True)
    db = root / "opencode.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT,"
        " time_created INTEGER, time_updated INTEGER, parent_id TEXT);"
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, data TEXT);"
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,"
        " time_created INTEGER, data TEXT);"
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO session (id, directory, title, time_created, time_updated, parent_id)"
            " VALUES (:id, :directory, :title, :time_created, :time_updated, :parent_id)",
            {
                "directory": "/home/user/demo",
                "title": None,
                "time_created": 1788714639122,
                "time_updated": 1788714639780,
                "parent_id": None,
                **s,
            },
        )
    for i, p in enumerate(parts or []):
        message_id = f"msg{i}"
        conn.execute(
            "INSERT INTO message (id, session_id, data) VALUES (?, ?, ?)",
            (message_id, p["session_id"], _json.dumps({"role": p.get("role", "user")})),
        )
        conn.execute(
            "INSERT INTO part (id, message_id, session_id, time_created, data)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                f"prt{i}",
                message_id,
                p["session_id"],
                p.get("time_created", i),
                _json.dumps({"type": p.get("type", "text"), "text": p.get("text", "")}),
            ),
        )
    conn.commit()
    conn.close()
    return db


def write_agy_db(
    root: Path,
    summaries: list[dict],
    transcripts: dict[str, list[dict | str]] | None = None,
) -> Path:
    """造一个 Antigravity CLI (`agy`) 形状的 `conversation_summaries.db` 及可选转录。"""
    import sqlite3

    root.mkdir(parents=True, exist_ok=True)
    db = root / "conversation_summaries.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE conversation_summaries ("
        " conversation_id TEXT PRIMARY KEY,"
        " title TEXT,"
        " preview TEXT,"
        " last_modified_time TEXT,"
        " workspace_uris TEXT,"
        " parent_conversation_id TEXT,"
        " nesting_depth INTEGER,"
        " last_user_input_time TEXT"
        ");"
    )
    for s in summaries:
        conn.execute(
            "INSERT INTO conversation_summaries ("
            " conversation_id, title, preview, last_modified_time,"
            " workspace_uris, parent_conversation_id, nesting_depth, last_user_input_time"
            ") VALUES ("
            " :conversation_id, :title, :preview, :last_modified_time,"
            " :workspace_uris, :parent_conversation_id, :nesting_depth, :last_user_input_time"
            ")",
            {
                "title": None,
                "preview": None,
                "last_modified_time": "2026-11-13 04:20:22.902731278+00:00",
                "workspace_uris": '["file:///home/user/workdir"]',
                "parent_conversation_id": None,
                "nesting_depth": 0,
                "last_user_input_time": "0001-01-01 00:00:00+00:00",
                **s,
            },
        )
    conn.commit()
    conn.close()

    for conv_id, records in (transcripts or {}).items():
        write_jsonl(
            root / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl",
            records,
        )
    return db


def write_mcode_db(
    root: Path,
    sessions: list[dict],
    message_rows: list[dict] | None = None,
) -> Path:
    """造一个 MiniMax Code (`mcode`) 形状的 `v2/sqlite/runtime-state.sqlite`。"""
    import sqlite3

    db = root / "v2" / "sqlite" / "runtime-state.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE local_runtime_sessions ("
        " session_id TEXT PRIMARY KEY,"
        " title TEXT,"
        " workspace_dir TEXT,"
        " created_at_ms INTEGER,"
        " updated_at_ms INTEGER,"
        " visibility TEXT,"
        " parent_session_id TEXT,"
        " session_kind TEXT,"
        " archived INTEGER"
        ");"
        "CREATE TABLE local_runtime_message_rows ("
        " id INTEGER PRIMARY KEY,"
        " session_id TEXT,"
        " role TEXT,"
        " data_json TEXT,"
        " created_at_ms INTEGER"
        ");"
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO local_runtime_sessions ("
            " session_id, title, workspace_dir, created_at_ms, updated_at_ms,"
            " visibility, parent_session_id, session_kind, archived"
            ") VALUES ("
            " :session_id, :title, :workspace_dir, :created_at_ms, :updated_at_ms,"
            " :visibility, :parent_session_id, :session_kind, :archived"
            ")",
            {
                "title": "MiniMax 会话",
                "workspace_dir": "/home/user/mcode-demo",
                "created_at_ms": 1791900000000,
                "updated_at_ms": 1791900005000,
                "visibility": "visible",
                "parent_session_id": None,
                "session_kind": "conversation",
                "archived": 0,
                **s,
            },
        )
    for idx, row in enumerate(message_rows or [], start=1):
        conn.execute(
            "INSERT INTO local_runtime_message_rows"
            " (id, session_id, role, data_json, created_at_ms)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                idx,
                row["session_id"],
                row.get("role", "user"),
                row.get("data_json", '{"msg_content":"hello"}'),
                row.get("created_at_ms", 1791900001000),
            ),
        )
    conn.commit()
    conn.close()
    return db


@pytest.fixture(autouse=True)
def _no_real_pane_health(monkeypatch):
    """doctor 里的「格子健康」会列真 tmux 的 pane、读真 /proc —— 测试里一律当没有格子。

    要测它的用例自己再 monkeypatch 回去。
    """
    from atm import cli

    monkeypatch.setattr(cli, "_health_panes", lambda: ())
    real_hint = cli._watch_hint
    monkeypatch.setattr(cli, "_watch_hint", lambda: None)
    return real_hint
