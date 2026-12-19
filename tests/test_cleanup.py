"""`atm cleanup` 与 `src/atm/cleanup.py` 单元测试（全部使用 tmp_path 夹具）。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atm import cache as cache_mod
from atm import cleanup, cli, config
from atm.cleanup import CleanupAction, CleanupError
from atm.model import SessionEntry, Source

from .conftest import write_jsonl


def _make_entry(
    *,
    entry_id: str,
    source: Source,
    path: Path | str,
    title: str = "一次性任务",
    cwd: str = "/work/demo",
    one_shot: bool = True,
    name: str | None = None,
    age_days: float = 10.0,
    size_bytes: int = 2048,
) -> SessionEntry:
    return SessionEntry(
        id=entry_id,
        title=title,
        source=source,
        cwd=cwd,
        git_branch=None,
        updated_at=datetime.now(tz=UTC) - timedelta(days=age_days),
        path=str(path),
        size_bytes=size_bytes,
        name=name,
        one_shot=one_shot,
    )


def _create_codex_state_db(
    db_path: Path,
    rows: list[tuple[str, int, str]],
    *,
    columns: str = (
        "id TEXT PRIMARY KEY, archived INTEGER DEFAULT 0, archived_at INTEGER, rollout_path TEXT"
    ),
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(f"CREATE TABLE threads ({columns})")
        for sid, archived, rollout_path in rows:
            if "rollout_path" in columns:
                conn.execute(
                    "INSERT INTO threads (id, archived, rollout_path) VALUES (?, ?, ?)",
                    (sid, archived, rollout_path),
                )
            else:
                conn.execute("INSERT INTO threads (id, archived) VALUES (?, ?)", (sid, archived))
        conn.commit()


# ---------------------------------------------------------------- 时长解析


@pytest.mark.parametrize(
    ("raw", "expected_seconds"),
    [
        ("0", 0),
        ("0d", 0),
        ("30s", 30),
        ("15m", 900),
        ("24h", 86400),
        ("7d", 7 * 86400),
        ("1.5d", int(1.5 * 86400)),
        ("2w", 14 * 86400),
        (" 12H ", 12 * 3600),
    ],
)
def test_parse_duration_accepts_human_units(raw: str, expected_seconds: int) -> None:
    assert int(cleanup.parse_duration(raw).total_seconds()) == expected_seconds


@pytest.mark.parametrize("bad", ["", " ", "-1d", "7", "7x", "abc", "d"])
def test_parse_duration_rejects_invalid_specs(bad: str) -> None:
    with pytest.raises(CleanupError):
        cleanup.parse_duration(bad)


# ---------------------------------------------------------------- 安全边界与计划生成


def test_plan_never_touches_normal_or_named_sessions(tmp_path: Path) -> None:
    codex_dir = tmp_path / ".codex"
    normal_file = write_jsonl(
        codex_dir / "sessions/2026/12/01/rollout-normal.jsonl",
        [{"type": "session_meta", "payload": {"id": "n1"}}],
    )
    named_file = write_jsonl(
        codex_dir / "sessions/2026/12/01/rollout-named.jsonl",
        [{"type": "session_meta", "payload": {"id": "n2"}}],
    )
    oneshot_file = write_jsonl(
        codex_dir / "sessions/2026/12/01/rollout-exec.jsonl",
        [{"type": "session_meta", "payload": {"id": "o1"}}],
    )
    entries = [
        _make_entry(entry_id="n1", source=Source.CODEX, path=normal_file, one_shot=False),
        _make_entry(
            entry_id="n2", source=Source.CODEX, path=named_file, one_shot=True, name="重要审计"
        ),
        _make_entry(entry_id="o1", source=Source.CODEX, path=oneshot_file, one_shot=True),
    ]

    for action in (CleanupAction.PREVIEW, CleanupAction.ARCHIVE, CleanupAction.DELETE):
        plan = cleanup.plan_cleanup(entries, action=action)
        assert [i.entry.id for i in plan.items] == ["o1"]
        assert plan.skipped == ()


def test_plan_skips_shared_db_symlinks_and_non_codex_archive(tmp_path: Path) -> None:
    real_file = write_jsonl(tmp_path / "claude/proj/s1.jsonl", [{"type": "user"}])
    sym_file = tmp_path / "claude/proj/sym.jsonl"
    sym_file.symlink_to(real_file)

    entries = [
        _make_entry(
            entry_id="agy-1",
            source=Source.AGY,
            path=f"{tmp_path}/agy/conversation_summaries.db#agy-1",
        ),
        _make_entry(entry_id="cc-1", source=Source.CLAUDE, path=real_file),
        _make_entry(entry_id="cc-sym", source=Source.CLAUDE, path=sym_file),
    ]

    archive_plan = cleanup.plan_cleanup(entries, action=CleanupAction.ARCHIVE)
    assert archive_plan.items == ()
    assert len(archive_plan.skipped) == 3

    delete_plan = cleanup.plan_cleanup(
        entries, action=CleanupAction.DELETE, older_than=timedelta(days=7)
    )
    assert [i.entry.id for i in delete_plan.items] == ["cc-1"]
    skipped_ids = {i.entry.id: i.skip_reason for i in delete_plan.skipped}
    assert set(skipped_ids) == {"agy-1", "cc-sym"}
    assert "SQLite" in (skipped_ids["agy-1"] or "")


def test_delete_warns_when_older_than_is_under_ten_minutes(tmp_path: Path) -> None:
    f = write_jsonl(tmp_path / ".codex/sessions/2026/12/09/rollout-x.jsonl", [{"a": 1}])
    entry = _make_entry(entry_id="x1", source=Source.CODEX, path=f, age_days=0.0)

    warn_plan = cleanup.plan_cleanup([entry], action=CleanupAction.DELETE, older_than=timedelta(0))
    assert any("CC Switch" in w for w in warn_plan.warnings)

    safe_plan = cleanup.plan_cleanup(
        [entry], action=CleanupAction.DELETE, older_than=timedelta(days=7)
    )
    assert safe_plan.warnings == ()

    arch_plan = cleanup.plan_cleanup([entry], action=CleanupAction.ARCHIVE)
    assert arch_plan.warnings == ()


# ------------------------------------------------------------ Codex 归档 + state_5.sqlite + 缓存


def test_archive_moves_codex_rollout_syncs_state_db_and_invalidates_cache(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    sid = "11111111-2222-3333-4444-555555555555"
    rel_src = f"sessions/2026/12/09/rollout-2026-12-09T01-00-00-{sid}.jsonl"
    src = write_jsonl(codex_home / rel_src, [{"type": "session_meta", "payload": {"id": sid}}])

    # 主 state_5.sqlite 用相对路径写法；额外 sqlite_home DB 用绝对路径写法
    db_main = codex_home / "state_5.sqlite"
    _create_codex_state_db(db_main, [(sid, 0, rel_src)])

    extra_sqlite_home = tmp_path / "codex-sqlite"
    (codex_home / "config.toml").write_text(
        f"sqlite_home = '{extra_sqlite_home}'\n", encoding="utf-8"
    )
    db_extra = extra_sqlite_home / "state_5.sqlite"
    _create_codex_state_db(db_extra, [(sid, 0, str(src))])

    entry = _make_entry(entry_id=sid, source=Source.CODEX, path=src)
    cache_path = tmp_path / "cache.json"
    cache_mod.save(
        cache_mod.IndexCache(
            entries={str(src): cache_mod.CachedEntry(fingerprint="1:1", entry=entry)}
        ),
        cache_path,
    )

    plan = cleanup.plan_cleanup([entry], action=CleanupAction.ARCHIVE)
    assert len(plan.items) == 1
    outcome = cleanup.execute_cleanup(plan, cache_path=cache_path)

    dest = codex_home / "archived_sessions" / src.name
    assert len(outcome.succeeded) == 1
    assert not src.exists()
    assert dest.is_file()
    assert outcome.succeeded[0].state_db_updated is True
    assert outcome.cache_updated is True
    assert str(src) not in cache_mod.load(cache_path).entries

    with sqlite3.connect(str(db_main)) as conn:
        row = conn.execute(
            "SELECT archived, archived_at, rollout_path FROM threads WHERE id = ?", (sid,)
        ).fetchone()
    assert row[0] == 1
    assert isinstance(row[1], int) and row[1] > 0
    assert row[2] == f"archived_sessions/{src.name}"

    with sqlite3.connect(str(db_extra)) as conn:
        row2 = conn.execute(
            "SELECT archived, rollout_path FROM threads WHERE id = ?", (sid,)
        ).fetchone()
    assert row2 == (1, str(dest))


def test_archive_does_not_overwrite_existing_dest_and_does_not_create_missing_db(
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / ".codex"
    sid1 = "aaaaaaaa-0000-0000-0000-000000000001"
    sid2 = "aaaaaaaa-0000-0000-0000-000000000002"
    src1 = write_jsonl(codex_home / f"sessions/2026/12/09/rollout-{sid1}.jsonl", [{"a": 1}])
    src2 = write_jsonl(codex_home / f"sessions/2026/12/09/rollout-{sid2}.jsonl", [{"a": 2}])
    # 制造同名冲突
    existing_dest = write_jsonl(
        codex_home / f"archived_sessions/rollout-{sid2}.jsonl", [{"old": 1}]
    )

    e1 = _make_entry(entry_id=sid1, source=Source.CODEX, path=src1)
    e2 = _make_entry(entry_id=sid2, source=Source.CODEX, path=src2)

    plan = cleanup.plan_cleanup([e1, e2], action=CleanupAction.ARCHIVE)
    assert [i.entry.id for i in plan.items] == [sid1]
    assert [i.entry.id for i in plan.skipped] == [sid2]

    outcome = cleanup.execute_cleanup(plan)
    assert len(outcome.succeeded) == 1
    assert not (codex_home / "state_5.sqlite").exists()  # 绝不新建空库
    assert src2.is_file()  # 冲突项未动
    assert json.loads(existing_dest.read_text(encoding="utf-8")) == {"old": 1}


def test_archive_degrades_gracefully_when_state_db_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / ".codex"
    sid = "bbbbbbbb-0000-0000-0000-000000000001"
    src = write_jsonl(codex_home / f"sessions/2026/12/09/rollout-{sid}.jsonl", [{"a": 1}])
    db_path = codex_home / "state_5.sqlite"
    _create_codex_state_db(
        db_path, [(sid, 0, str(src))], columns="id TEXT PRIMARY KEY, archived INT"
    )

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cleanup.sqlite3, "connect", boom)

    entry = _make_entry(entry_id=sid, source=Source.CODEX, path=src)
    plan = cleanup.plan_cleanup([entry], action=CleanupAction.ARCHIVE)
    outcome = cleanup.execute_cleanup(plan)

    assert len(outcome.succeeded) == 1
    assert (codex_home / "archived_sessions" / src.name).is_file()
    assert outcome.warnings and "database is locked" in outcome.warnings[0]


# ---------------------------------------------------------------- 多客户端文件删除


def test_delete_handles_codex_claude_sidecar_and_copilot_dir(tmp_path: Path) -> None:
    # Codex + state_5.sqlite 行清理
    codex_home = tmp_path / ".codex"
    cx_id = "cccccccc-0000-0000-0000-000000000001"
    cx_file = write_jsonl(codex_home / f"sessions/2026/12/01/rollout-{cx_id}.jsonl", [{"a": 1}])
    db_path = codex_home / "state_5.sqlite"
    _create_codex_state_db(db_path, [(cx_id, 0, str(cx_file))])

    # Claude + 同名 sidecar 目录
    cc_id = "dddddddd-0000-0000-0000-000000000001"
    cc_file = write_jsonl(tmp_path / f"claude/-work/{cc_id}.jsonl", [{"type": "user"}])
    cc_sidecar = tmp_path / f"claude/-work/{cc_id}"
    (cc_sidecar / "subagents").mkdir(parents=True)
    (cc_sidecar / "subagents/a.jsonl").write_text("{}\n", encoding="utf-8")

    # Copilot 独立会话目录
    cp_id = "eeeeeeee-0000-0000-0000-000000000001"
    cp_dir = tmp_path / f"copilot/session-state/{cp_id}"
    cp_events = write_jsonl(cp_dir / "events.jsonl", [{"type": "session.start"}])
    (cp_dir / "workspace.yaml").write_text(f"id: {cp_id}\n", encoding="utf-8")

    entries = [
        _make_entry(entry_id=cx_id, source=Source.CODEX, path=cx_file, age_days=14),
        _make_entry(entry_id=cc_id, source=Source.CLAUDE, path=cc_file, age_days=14),
        _make_entry(entry_id=cp_id, source=Source.COPILOT, path=cp_events, age_days=14),
    ]
    plan = cleanup.plan_cleanup(entries, action=CleanupAction.DELETE, older_than=timedelta(days=7))
    assert len(plan.items) == 3

    outcome = cleanup.execute_cleanup(plan)
    assert len(outcome.succeeded) == 3
    assert not cx_file.exists()
    assert not cc_file.exists() and not cc_sidecar.exists()
    assert not cp_dir.exists()

    with sqlite3.connect(str(db_path)) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (cx_id,)).fetchone()[0] == 0
        )


# ---------------------------------------------------------------- CLI 集成


def test_cli_cleanup_preview_archive_delete_and_confirmation(
    codex_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "cleanup" in config.RESERVED_SUBCOMMANDS

    old_sid = "12345678-0000-0000-0000-000000000001"
    fresh_sid = "12345678-0000-0000-0000-000000000002"
    old_file = write_jsonl(
        codex_root / f"2026/11/01/rollout-2026-11-01T00-00-00-{old_sid}.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"id": old_sid, "cwd": "/work/demo", "source": "exec"},
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "旧一次性审查"}},
        ],
    )
    fresh_file = write_jsonl(
        codex_root / f"2026/12/09/rollout-2026-12-09T00-00-00-{fresh_sid}.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"id": fresh_sid, "cwd": "/work/demo", "source": "exec"},
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "刚跑完的一次性"}},
        ],
    )
    # 设置 mtime：old_file 30 天前，fresh_file 当前
    old_ts = (datetime.now(tz=UTC) - timedelta(days=30)).timestamp()
    os.utime(old_file, (old_ts, old_ts))

    from atm.sources import codex as codex_src

    monkeypatch.setattr(codex_src, "DEFAULT_ROOT", codex_root)

    # 1. 默认预览（--json）：两条都在，不动盘
    assert cli.main(["cleanup", "--source", "codex", "--no-cache", "--json"]) == cli.EXIT_OK
    preview = json.loads(capsys.readouterr().out)
    assert preview["dryRun"] is True
    assert preview["count"] == 2
    assert old_file.is_file() and fresh_file.is_file()

    # 2. 非交互 --archive --json 没带 --yes：拒绝修改且 stdout 保持空
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert (
        cli.main(["cleanup", "--source", "codex", "--archive", "--no-cache", "--json"])
        == cli.EXIT_CANCELLED
    )
    assert capsys.readouterr().out == ""
    assert old_file.is_file()

    # 3. --delete 默认保护 7 天：仅命中 old_file，不删 fresh_file
    assert (
        cli.main(["cleanup", "--source", "codex", "--delete", "--dry-run", "--no-cache", "--json"])
        == cli.EXIT_OK
    )
    del_preview = json.loads(capsys.readouterr().out)
    assert [i["id"] for i in del_preview["items"]] == [old_sid]

    # 4. --archive -y --json：两条都安全归档到 archived_sessions/
    assert (
        cli.main(["cleanup", "--source", "codex", "--archive", "-y", "--no-cache", "--json"])
        == cli.EXIT_OK
    )
    res = json.loads(capsys.readouterr().out)
    assert res["succeededCount"] == 2
    archived_dir = codex_root.parent / "archived_sessions"
    assert (archived_dir / old_file.name).is_file()
    assert (archived_dir / fresh_file.name).is_file()
    assert not old_file.exists() and not fresh_file.exists()


def test_rovo_sessions_stay_read_only(tmp_path: Path) -> None:
    context = tmp_path / "session_context.json"
    context.write_bytes(b"{}")
    entry = _make_entry(entry_id="rovo-1", source=Source.ROVO, path=context, one_shot=False)
    for action in (CleanupAction.DELETE, CleanupAction.ARCHIVE):
        plan = cleanup.plan_manual_delete([entry], action=action)
        assert not plan.items
        assert plan.skipped[0].entry is entry
