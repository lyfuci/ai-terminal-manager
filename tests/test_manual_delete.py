"""手动删除/归档会话（cleanup 手动计划 + `atm delete`/`rm` + `pick`/`sidebar` TUI `^D`）。"""

from __future__ import annotations

import curses
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atm import cache as cache_mod
from atm import cleanup, cli, completion, config, sidebar_tui, tmux
from atm import index as index_mod
from atm.cleanup import CleanupAction, CleanupError
from atm.fuzzy import ScoredEntry
from atm.model import IndexStats, SessionEntry, SessionIndex, Source
from atm.sidebar_tui import RunningRow, _Sidebar
from atm.tui import GroupMode, _SessionPicker

from .conftest import write_jsonl


class _FakeWin:
    def __init__(self, height: int = 24, width: int = 80) -> None:
        self._size = (height, width)
        self.written: list[tuple[int, int, str]] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self._size

    def erase(self) -> None:
        self.written.clear()

    def refresh(self) -> None:
        pass

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        self.written.append((y, x, text))

    def nodelay(self, flag: bool) -> None:
        pass

    def getch(self) -> int:
        return -1


def _win_text(win: _FakeWin) -> str:
    return "\n".join(text for _y, _x, text in win.written)


def _entry(
    *,
    entry_id: str,
    source: Source,
    path: Path | str,
    title: str = "常规开发会话",
    cwd: str = "/work/demo",
    one_shot: bool = False,
    name: str | None = None,
    age_days: float = 2.0,
    size_bytes: int = 4096,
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
        raw_name=name,
        one_shot=one_shot,
    )


def _create_codex_state_db(db_path: Path, rows: list[tuple[str, int, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, archived INTEGER DEFAULT 0, "
            "archived_at INTEGER, rollout_path TEXT"
            ")"
        )
        for sid, archived, rollout_path in rows:
            conn.execute(
                "INSERT INTO threads (id, archived, rollout_path) VALUES (?, ?, ?)",
                (sid, archived, rollout_path),
            )
        conn.commit()


# ---------------------------------------------------------------- 领域层：手动删除/归档计划


def test_plan_manual_delete_allows_normal_and_named_sessions(tmp_path: Path) -> None:
    codex_dir = tmp_path / ".codex"
    normal = write_jsonl(
        codex_dir / "sessions/2026/12/10/rollout-normal.jsonl",
        [{"type": "session_meta", "payload": {"id": "c-normal"}}],
    )
    claude_file = write_jsonl(
        tmp_path / ".claude/projects/demo/named-1.jsonl",
        [{"type": "user", "message": {"content": "hello"}}],
    )
    e_normal = _entry(entry_id="c-normal", source=Source.CODEX, path=normal, one_shot=False)
    e_named = _entry(
        entry_id="named-1",
        source=Source.CLAUDE,
        path=claude_file,
        one_shot=False,
        name="重要架构讨论",
    )

    # 手动计划允许常规与手动命名会话，同时去重
    plan = cleanup.plan_manual_delete([e_normal, e_named, e_normal], action=CleanupAction.DELETE)
    assert [item.entry.id for item in plan.items] == ["c-normal", "named-1"]
    assert plan.skipped == ()
    assert plan.warnings == ()

    # 自动 cleanup 仍然绝对不碰常规与已命名会话（旧不变量不被破坏）
    auto_plan = cleanup.plan_cleanup([e_normal, e_named], action=CleanupAction.DELETE)
    assert auto_plan.items == ()


def test_plan_manual_delete_rejects_preview_action(tmp_path: Path) -> None:
    f = write_jsonl(tmp_path / "p.jsonl", [{"type": "session", "id": "p1"}])
    e = _entry(entry_id="p1", source=Source.PI, path=f)
    with pytest.raises(CleanupError):
        cleanup.plan_manual_delete([e], action=CleanupAction.PREVIEW)


def test_plan_manual_delete_warns_only_for_recent_delete(tmp_path: Path) -> None:
    f = write_jsonl(tmp_path / ".codex/sessions/2026/12/12/rollout-new.jsonl", [{"id": "new1"}])
    recent = _entry(entry_id="new1", source=Source.CODEX, path=f, age_days=0.001)

    del_plan = cleanup.plan_manual_delete([recent], action=CleanupAction.DELETE)
    assert any("10 分钟" in w for w in del_plan.warnings)

    arc_plan = cleanup.plan_manual_delete([recent], action=CleanupAction.ARCHIVE)
    assert arc_plan.warnings == ()


def test_manual_delete_supports_grok_and_kimi_directories(tmp_path: Path) -> None:
    # Grok: ~/.grok/sessions/<proj>/<id>/summary.json (+ chat_history.jsonl)
    grok_dir = tmp_path / ".grok/sessions/proj-a/grok-1"
    grok_dir.mkdir(parents=True)
    grok_summary = grok_dir / "summary.json"
    grok_summary.write_text('{"info":{"id":"grok-1","cwd":"/work"}}', encoding="utf-8")
    (grok_dir / "chat_history.jsonl").write_text("{}\n", encoding="utf-8")
    grok_sibling = tmp_path / ".grok/sessions/proj-a/grok-keep"
    grok_sibling.mkdir(parents=True)
    (grok_sibling / "summary.json").write_text("{}", encoding="utf-8")

    # Kimi: ~/.kimi-code/sessions/<ws>/<id>/agents/main/wire.jsonl
    kimi_dir = tmp_path / ".kimi-code/sessions/ws-1/kimi-1"
    kimi_wire = kimi_dir / "agents/main/wire.jsonl"
    kimi_wire.parent.mkdir(parents=True)
    kimi_wire.write_text("{}\n", encoding="utf-8")
    (kimi_dir / "state.json").write_text("{}", encoding="utf-8")
    kimi_sibling = tmp_path / ".kimi-code/sessions/ws-1/kimi-keep"
    (kimi_sibling / "agents/main").mkdir(parents=True)
    (kimi_sibling / "agents/main/wire.jsonl").write_text("{}\n", encoding="utf-8")

    entries = [
        _entry(entry_id="grok-1", source=Source.GROK, path=grok_summary),
        _entry(entry_id="kimi-1", source=Source.KIMI, path=kimi_wire),
    ]
    plan = cleanup.plan_manual_delete(entries, action=CleanupAction.DELETE)
    assert [i.entry.id for i in plan.items] == ["grok-1", "kimi-1"]
    outcome = cleanup.execute_cleanup(plan, cache_path=tmp_path / "cache.json")
    assert len(outcome.succeeded) == 2
    assert not grok_dir.exists() and grok_sibling.exists()
    assert not kimi_dir.exists() and kimi_sibling.exists()


def test_manual_delete_refuses_shared_sqlite_and_symlinks(tmp_path: Path) -> None:
    db = tmp_path / "conversation_summaries.db"
    db.write_bytes(b"sqlite")
    real_file = write_jsonl(tmp_path / "real.jsonl", [{"a": 1}])
    sym = tmp_path / "link.jsonl"
    sym.symlink_to(real_file)

    entries = [
        _entry(entry_id="agy-1", source=Source.AGY, path=f"{db}#agy-1"),
        _entry(entry_id="oc-1", source=Source.OPENCODE, path=f"{db}#oc-1"),
        _entry(entry_id="mc-1", source=Source.MCODE, path=f"{db}#mc-1"),
        _entry(entry_id="sym-1", source=Source.PI, path=sym),
    ]
    plan = cleanup.plan_manual_delete(entries, action=CleanupAction.DELETE)
    assert plan.items == ()
    assert len(plan.skipped) == 4
    assert all(item.skip_reason for item in plan.skipped)
    assert db.exists() and real_file.exists() and sym.is_symlink()


def test_can_archive_only_true_for_actionable_codex_rollout(tmp_path: Path) -> None:
    codex_file = write_jsonl(
        tmp_path / ".codex/sessions/2026/12/10/rollout-a.jsonl", [{"id": "c1"}]
    )
    claude_file = write_jsonl(tmp_path / ".claude/projects/p/cl1.jsonl", [{"id": "cl1"}])
    e_codex = _entry(entry_id="c1", source=Source.CODEX, path=codex_file)
    e_claude = _entry(entry_id="cl1", source=Source.CLAUDE, path=claude_file)
    e_agy = _entry(entry_id="a1", source=Source.AGY, path="/tmp/db#a1")

    assert cleanup.can_archive(e_codex) is True
    assert cleanup.can_archive(e_claude) is False
    assert cleanup.can_archive(e_agy) is False

    # 目标 archived_sessions/ 已有同名文件时返回 False
    conflict = tmp_path / ".codex/archived_sessions/rollout-a.jsonl"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("existing", encoding="utf-8")
    assert cleanup.can_archive(e_codex) is False


def test_manual_archive_and_delete_sync_codex_db_and_cache(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    f1 = write_jsonl(codex_home / "sessions/2026/12/10/rollout-1.jsonl", [{"id": "cx-1"}])
    f2 = write_jsonl(codex_home / "sessions/2026/12/10/rollout-2.jsonl", [{"id": "cx-2"}])
    db = codex_home / "state_5.sqlite"
    _create_codex_state_db(db, [("cx-1", 0, str(f1)), ("cx-2", 0, str(f2))])

    e1 = _entry(entry_id="cx-1", source=Source.CODEX, path=f1)
    e2 = _entry(entry_id="cx-2", source=Source.CODEX, path=f2)
    cache_path = tmp_path / "cache.json"
    cache_mod.save(
        cache_mod.IndexCache(
            entries={
                e1.path: cache_mod.CachedEntry("1:1", e1),
                e2.path: cache_mod.CachedEntry("1:1", e2),
            }
        ),
        cache_path,
    )

    # 归档 cx-1
    arc_outcome = cleanup.execute_cleanup(
        cleanup.plan_manual_delete([e1], action=CleanupAction.ARCHIVE),
        cache_path=cache_path,
    )
    assert len(arc_outcome.succeeded) == 1
    assert not f1.exists()
    assert (codex_home / "archived_sessions/rollout-1.jsonl").is_file()
    assert arc_outcome.cache_updated is True
    assert e1.path not in cache_mod.load(cache_path).entries

    # 永久删除 cx-2
    del_outcome = cleanup.execute_cleanup(
        cleanup.plan_manual_delete([e2], action=CleanupAction.DELETE),
        cache_path=cache_path,
    )
    assert len(del_outcome.succeeded) == 1
    assert not f2.exists()
    assert e2.path not in cache_mod.load(cache_path).entries

    with sqlite3.connect(str(db)) as conn:
        row1 = conn.execute(
            "SELECT archived, rollout_path FROM threads WHERE id = 'cx-1'"
        ).fetchone()
        row2 = conn.execute("SELECT id FROM threads WHERE id = 'cx-2'").fetchone()
    assert row1 == (1, str(codex_home / "archived_sessions/rollout-1.jsonl"))
    assert row2 is None


# ---------------------------------------------------------------- CLI：`atm delete` / `atm rm`


def _stub_index(
    monkeypatch: pytest.MonkeyPatch, entries: tuple[SessionEntry, ...], cache_path: Path
) -> None:
    stats = IndexStats(
        total=len(entries), from_cache=0, parsed=len(entries), skipped=0, elapsed_ms=1
    )
    monkeypatch.setattr(index_mod, "build", lambda **kw: SessionIndex(entries=entries, stats=stats))
    monkeypatch.setattr(cache_mod, "default_cache_path", lambda: cache_path)


def test_delete_and_rm_reserved_and_completed() -> None:
    assert "delete" in config.RESERVED_SUBCOMMANDS
    assert "rm" in config.RESERVED_SUBCOMMANDS
    _, specs = completion.collect(cli._build_parser())
    names = {s.name for s in specs}
    assert {"delete", "rm"} <= names
    fish = completion.render(
        "fish", cli._build_parser(), config_keys=(), sources=("codex", "claude")
    )
    assert "delete" in fish and "rm" in fish


def test_cli_delete_dry_run_and_rm_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claude_file = write_jsonl(tmp_path / ".claude/projects/p/abc12345.jsonl", [{"a": 1}])
    sidecar = tmp_path / ".claude/projects/p/abc12345"
    sidecar.mkdir()
    (sidecar / "sub.jsonl").write_text("{}\n", encoding="utf-8")
    entry = _entry(
        entry_id="abc12345",
        source=Source.CLAUDE,
        path=claude_file,
        name="架构复盘",
    )
    _stub_index(monkeypatch, (entry,), tmp_path / "cache.json")

    # --dry-run 不动磁盘
    assert cli.main(["delete", "abc12", "--dry-run"]) == cli.EXIT_OK
    assert claude_file.exists() and sidecar.exists()
    out = capsys.readouterr().out
    assert "架构复盘" in out

    # rm 别名 + -y 真实删除（含 sidecar）
    assert cli.main(["rm", "abc12", "-y", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["dryRun"] is False
    assert payload["succeededCount"] == 1
    assert not claude_file.exists() and not sidecar.exists()


def test_cli_delete_archive_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    codex_file = write_jsonl(
        tmp_path / ".codex/sessions/2026/12/10/rollout-cx99.jsonl", [{"id": "cx99-full"}]
    )
    entry = _entry(entry_id="cx99-full", source=Source.CODEX, path=codex_file)
    _stub_index(monkeypatch, (entry,), tmp_path / "cache.json")

    assert cli.main(["delete", "cx99", "--archive", "-y"]) == cli.EXIT_OK
    assert not codex_file.exists()
    assert (tmp_path / ".codex/archived_sessions/rollout-cx99.jsonl").is_file()
    assert "archived_sessions" in capsys.readouterr().out


def test_cli_delete_atomic_validation_aborts_on_missing_or_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    f1 = write_jsonl(tmp_path / "s1.jsonl", [{"id": "dup-111"}])
    f2 = write_jsonl(tmp_path / "s2.jsonl", [{"id": "dup-222"}])
    e1 = _entry(entry_id="dup-111", source=Source.PI, path=f1)
    e2 = _entry(entry_id="dup-222", source=Source.CLAUDE, path=f2)
    _stub_index(monkeypatch, (e1, e2), tmp_path / "cache.json")

    # 1) 其中一个 id 不存在 → 整批中止，有效文件也不被删
    assert cli.main(["delete", "dup-111", "nope", "-y"]) == cli.EXIT_ERROR
    assert f1.exists() and f2.exists()
    assert "nope" in capsys.readouterr().err

    # 2) 前缀歧义 → 中止并提示候选
    assert cli.main(["delete", "dup-", "-y"]) == cli.EXIT_ERROR
    assert f1.exists() and f2.exists()
    err = capsys.readouterr().err
    assert "dup-111" in err and "dup-222" in err

    # 3) 用 --source 消歧 → 只删 pi 的那一条
    assert cli.main(["delete", "dup-", "--source", "pi", "-y"]) == cli.EXIT_OK
    assert not f1.exists() and f2.exists()


def test_cli_delete_confirmation_and_shared_sqlite_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    f = write_jsonl(tmp_path / "s1.jsonl", [{"id": "ok-1"}])
    db = tmp_path / "opencode.db"
    db.write_bytes(b"sqlite")
    e_ok = _entry(entry_id="ok-1", source=Source.PI, path=f)
    e_db = _entry(entry_id="oc-1", source=Source.OPENCODE, path=f"{db}#oc-1")
    _stub_index(monkeypatch, (e_ok, e_db), tmp_path / "cache.json")

    # 交互拒绝 → EXIT_CANCELLED 且文件保留
    monkeypatch.setattr(cli, "_confirm", lambda prompt: False)
    assert cli.main(["delete", "ok-1"]) == cli.EXIT_CANCELLED
    assert f.exists()

    # 共享 SQLite 源：--dry-run 返回 EXIT_OK，真正执行返回 EXIT_ERROR 且不动库
    assert cli.main(["delete", "oc-1", "--dry-run"]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["delete", "oc-1", "-y"]) == cli.EXIT_ERROR
    assert db.exists()
    assert "SQLite" in capsys.readouterr().err


# --------------------------------------------------------------- TUI：`atm pick` (`_SessionPicker`)


def test_picker_ctrl_d_confirm_cancel_and_delete_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f1 = write_jsonl(tmp_path / ".claude/projects/p/s1.jsonl", [{"id": "s1"}])
    f2 = write_jsonl(tmp_path / ".claude/projects/p/s2.jsonl", [{"id": "s2"}])
    e1 = _entry(entry_id="s1", source=Source.CLAUDE, path=f1, title="第一条", age_days=1)
    e2 = _entry(entry_id="s2", source=Source.CLAUDE, path=f2, title="第二条", age_days=2)
    monkeypatch.setattr(cache_mod, "default_cache_path", lambda: tmp_path / "cache.json")

    picker = _SessionPicker((e1, e2), "", GroupMode.NONE)
    picker._recompute()
    win = _FakeWin(24, 100)

    # Ctrl-D 进入确认态
    assert picker._handle_key("\x04", win) is None
    assert picker._confirm_delete is not None
    assert picker._confirm_delete.can_archive is False
    picker._draw(win)
    rendered = _win_text(win)
    assert "y" in rendered and "第一条" in rendered

    # RESIZE 不应打断确认态
    assert picker._handle_key(curses.KEY_RESIZE, win) is None
    assert picker._confirm_delete is not None

    # 任意非 y 键取消，且不漏进搜索框
    assert picker._handle_key("x", win) is None
    assert picker._confirm_delete is None
    assert picker._query == ""
    assert f1.exists()

    # 再按 Ctrl-D + y 真正删除，光标顺滑落在下一条
    picker._handle_key("\x04", win)
    assert picker._handle_key("y", win) is None
    assert not f1.exists()
    assert f2.exists()
    assert [e.id for e in picker._all] == ["s2"]
    assert picker._selected() is not None and picker._selected().id == "s2"

    # 删掉最后一条后列表为空但不崩，Enter 返回 None
    picker._handle_key("\x04", win)
    picker._handle_key("y", win)
    assert not f2.exists()
    assert picker._all == ()
    assert picker._selected() is None
    picker._draw(win)
    assert picker._handle_key("\n", win) is None


def test_picker_ctrl_d_codex_archive_vs_delete_and_sqlite_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / ".codex"
    f1 = write_jsonl(codex_home / "sessions/2026/12/10/rollout-1.jsonl", [{"id": "cx1"}])
    f2 = write_jsonl(codex_home / "sessions/2026/12/10/rollout-2.jsonl", [{"id": "cx2"}])
    e1 = _entry(entry_id="cx1", source=Source.CODEX, path=f1, title="codex-one", age_days=1)
    e2 = _entry(entry_id="cx2", source=Source.CODEX, path=f2, title="codex-two", age_days=2)
    e3 = _entry(
        entry_id="agy1", source=Source.AGY, path="/tmp/db#agy1", title="agy-one", age_days=3
    )
    monkeypatch.setattr(cache_mod, "default_cache_path", lambda: tmp_path / "cache.json")

    picker = _SessionPicker((e1, e2, e3), "", GroupMode.NONE)
    picker._recompute()
    win = _FakeWin(24, 100)

    # Codex 确认态：按 y 不会误删，按 a 归档
    picker._handle_key("\x04", win)
    assert picker._confirm_delete is not None and picker._confirm_delete.can_archive is True
    picker._handle_key("y", win)
    assert f1.exists() and picker._confirm_delete is None

    picker._handle_key("\x04", win)
    picker._handle_key("a", win)
    assert not f1.exists()
    assert (codex_home / "archived_sessions/rollout-1.jsonl").is_file()

    # 下一条 Codex 按 d 永久删除
    picker._handle_key("\x04", win)
    picker._handle_key("d", win)
    assert not f2.exists()
    assert not (codex_home / "archived_sessions/rollout-2.jsonl").exists()

    # 剩下 agy：按 Ctrl-D 不进确认态，给出不支持提示
    picker._handle_key("\x04", win)
    assert picker._confirm_delete is None
    assert "SQLite" in picker._status
    assert any(k == "^D" for k, _ in picker._help_entries())


# ---------------------------------------------------------------- TUI：`atm sidebar` (`_Sidebar`)


def _pane_line(id: str, window_id: str = "@0", command: str = "bash", **kw: object) -> str:
    sep = "\x1f"
    fields = {
        "id": id, "session": "main", "wi": "0", "wn": "w", "pi": "0", "cmd": command,
        "path": "/p", "active": "0", "in_mode": "0", "wactive": "1", "w": "80", "h": "24",
        "title": "", "window_id": window_id, "last": "0", "sidebar": "",
    }  # fmt: skip
    fields.update({k: str(v) for k, v in kw.items()})
    return sep.join(fields.values())


def test_sidebar_ctrl_d_ignores_running_pane_and_deletes_history_in_32_cols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = "\n".join(
        [
            _pane_line("%sb", sidebar="1", active="1", pi="0"),
            _pane_line("%run", last="1", pi="1", command="claude", title="✳ live"),
        ]
    )
    tmux_calls: list[list[str]] = []

    def fake_tmux(args: list[str], **kw: object) -> str:
        tmux_calls.append(args)
        return layout if args[0] == "list-panes" else ""

    f_cl = write_jsonl(tmp_path / ".claude/projects/p/h1.jsonl", [{"id": "h1"}])
    f_cx = write_jsonl(tmp_path / ".codex/sessions/2026/12/10/rollout-h2.jsonl", [{"id": "h2"}])
    e_cl = _entry(entry_id="h1", source=Source.CLAUDE, path=f_cl, title="历史对话一", age_days=1)
    e_cx = _entry(entry_id="h2", source=Source.CODEX, path=f_cx, title="历史对话二", age_days=2)
    e_ag = _entry(entry_id="h3", source=Source.AGY, path="/tmp/db#h3", title="agy对话", age_days=3)

    monkeypatch.setattr(tmux, "run", fake_tmux)
    monkeypatch.setattr(tmux, "is_installed", lambda: True)
    monkeypatch.setattr(sidebar_tui, "_INDEX_REFRESH_SECONDS", 10**9)
    monkeypatch.setattr(cache_mod, "default_cache_path", lambda: tmp_path / "cache.json")
    monkeypatch.setattr(
        index_mod,
        "build",
        lambda **kw: SessionIndex(
            entries=(e_cl, e_cx, e_ag),
            stats=IndexStats(total=3, from_cache=0, parsed=3, skipped=0, elapsed_ms=1),
        ),
    )

    s = _Sidebar("%sb", None)
    s._refresh_panes(force=True)
    s._refresh_index(force=True)
    s._recompute()
    narrow = _FakeWin(20, 32)

    # 1) 选中运行中的格子按 Ctrl-D：绝不 kill-pane，也不进确认态，只提示用 ^X
    s._cursor = next(i for i, r in enumerate(s._rows) if isinstance(r, RunningRow))
    s._handle_key("\x04", narrow)
    assert s._confirm_delete is None
    assert "^X" in s._status
    assert not any(c[0] == "kill-pane" for c in tmux_calls)

    # 2) 选中历史 Claude 会话按 Ctrl-D：窄屏渲染确认提示，按 y 删除并立刻移出侧栏
    s._cursor = next(
        i for i, r in enumerate(s._rows) if isinstance(r, ScoredEntry) and r.entry.id == "h1"
    )
    s._handle_key("\x04", narrow)
    assert s._confirm_delete is not None and s._confirm_delete.can_archive is False
    s._draw(narrow)
    assert "Esc" in _win_text(narrow)
    s._handle_key("y", narrow)
    assert not f_cl.exists()
    assert [e.id for e in s._entries] == ["h2", "h3"]

    # 3) 选中 Codex 历史会话：按 Ctrl-D + a 归档
    s._cursor = next(
        i for i, r in enumerate(s._rows) if isinstance(r, ScoredEntry) and r.entry.id == "h2"
    )
    s._handle_key("\x04", narrow)
    assert s._confirm_delete is not None and s._confirm_delete.can_archive is True
    s._draw(narrow)
    assert "a" in _win_text(narrow) and "d" in _win_text(narrow)
    s._handle_key("a", narrow)
    assert not f_cx.exists()
    assert (tmp_path / ".codex/archived_sessions/rollout-h2.jsonl").is_file()
    assert [e.id for e in s._entries] == ["h3"]

    # 4) 选中 agy 共享 SQLite 会话：拒绝并提示
    s._cursor = next(
        i for i, r in enumerate(s._rows) if isinstance(r, ScoredEntry) and r.entry.id == "h3"
    )
    s._handle_key("\x04", narrow)
    assert s._confirm_delete is None
    assert "SQLite" in s._status
    assert any(k == "^D" for k, _ in s._help_entries())
