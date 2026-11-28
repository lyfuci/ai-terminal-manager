"""AI 格子实时标题解析与发布（纯逻辑 + 假 /proc + 假 tmux）。

全部使用 tmp_path 造假 /proc 和 agy 库，绝不触碰真实 ~/.gemini、~/.claude 或默认 tmux server。
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest

from atm import cli, health, titles, tmux
from atm.model import UNTITLED, SessionEntry, Source
from atm.sources import agy

from .conftest import write_agy_db


def _pane(
    pane_id: str = "%1",
    *,
    command: str = "agy",
    path: str = "/home/user/workdir",
    title: str = "my-host",
    atm_title: str = "",
    pid: int = 100,
) -> tmux.Pane:
    return tmux.Pane(
        id=pane_id,
        session="main",
        window_index=0,
        window_name="w",
        pane_index=0,
        current_command=command,
        current_path=path,
        active=True,
        in_mode=False,
        window_active=True,
        width=120,
        height=30,
        title=title,
        window_id="@0",
        pid=pid,
        atm_title=atm_title,
    )


def _entry(
    source: Source,
    session_id: str,
    title: str,
    *,
    name: str | None = None,
    cwd: str = "/home/user/workdir",
) -> SessionEntry:
    return SessionEntry(
        id=session_id,
        title=title,
        source=source,
        cwd=cwd,
        git_branch=None,
        updated_at=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        path=f"/tmp/{session_id}.jsonl",
        size_bytes=128,
        name=name,
    )


class FakeProc:
    """在 tmp_path 里构造最小 /proc 树（stat / cmdline / fd symlink）。"""

    def __init__(self, root: Path) -> None:
        self.root = root / "proc"
        self.root.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        pid: int,
        ppid: int,
        *,
        comm: str = "bash",
        state: str = "S",
        argv: list[str] | None = None,
        fds: dict[int, str] | None = None,
    ) -> Path:
        pdir = self.root / str(pid)
        pdir.mkdir(exist_ok=True)
        (pdir / "stat").write_text(f"{pid} ({comm}) {state} {ppid} 1 1 0 -1\n", encoding="utf-8")
        if argv is not None:
            raw = b"\x00".join(arg.encode("utf-8") for arg in argv) + (b"\x00" if argv else b"")
            (pdir / "cmdline").write_bytes(raw)
        if fds:
            fd_dir = pdir / "fd"
            fd_dir.mkdir(exist_ok=True)
            for num, target in fds.items():
                link = fd_dir / str(num)
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to(target)
        return pdir


# ---------------------------------------------------------------- 模块边界


def test_titles_module_does_not_import_tmux() -> None:
    """架构边界：titles.py 是纯数据 + /proc 模块，不得直接或间接 import tmux。"""
    src = Path(titles.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported.add(mod)
            imported.update(alias.name for alias in node.names)
    assert "tmux" not in imported
    assert not any(name == "atm.tmux" or name.endswith(".tmux") for name in imported)
    assert "sidebar" not in imported
    assert "restore" not in imported


# ---------------------------------------------------------------- /proc 检查


def test_descendant_pids_handles_spaces_and_parens_in_comm(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    proc.add(10, 1, comm="bash")
    proc.add(11, 10, comm="weird ) (name")
    proc.add(12, 11, comm="agy")
    proc.add(20, 1, comm="other")
    # 损坏的 stat 与非数字目录应安静跳过
    (proc.root / "99").mkdir()
    (proc.root / "99" / "stat").write_text("broken stat", encoding="utf-8")
    (proc.root / "self").mkdir()

    assert titles.descendant_pids(10, proc_root=proc.root) == (10, 11, 12)
    assert titles.descendant_pids(999, proc_root=proc.root) == ()
    assert titles.descendant_pids(0, proc_root=proc.root) == ()


def test_agy_presence_conversation_id_matches_lock_fd(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    agy_dir = tmp_path / "gemini" / "antigravity-cli"
    lock = agy_dir / "presence" / "11111111-2222-3333-4444-555555555555.lock"
    proc.add(10, 1, comm="bash", fds={0: "/dev/pts/1"})
    proc.add(
        11,
        10,
        comm="agy",
        fds={
            3: "/tmp/other.lock",
            4: str(agy_dir / "presence" / "bad id.lock"),
            5: str(lock) + " (deleted)",
            6: str(lock),
        },
    )

    assert (
        titles.agy_presence_conversation_id((10, 11), proc_root=proc.root, agy_root=agy_dir)
        == "11111111-2222-3333-4444-555555555555"
    )
    # 指定了不同的 agy_root 时不误命中其他目录
    assert (
        titles.agy_presence_conversation_id(
            (10, 11), proc_root=proc.root, agy_root=tmp_path / "other-agy"
        )
        is None
    )
    # agy_root=None 时仍识别标准 antigravity-cli/presence/<id>.lock
    assert (
        titles.agy_presence_conversation_id((10, 11), proc_root=proc.root)
        == "11111111-2222-3333-4444-555555555555"
    )


def test_cmdline_session_ref_recognizes_builtin_clis_and_node_wrappers(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    proc.add(10, 1, comm="bash", argv=["-bash"])
    proc.add(11, 10, comm="codex", argv=["/usr/local/bin/codex", "resume", "cx-123"])
    assert titles.cmdline_session_ref((10, 11), proc_root=proc.root) == (Source.CODEX, "cx-123")

    proc.add(
        21,
        10,
        comm="node",
        argv=["/usr/bin/node", "--no-warnings", "/usr/local/bin/gemini", "--resume", "gm-456"],
    )
    assert titles.cmdline_session_ref((10, 21), proc_root=proc.root) == (Source.GEMINI, "gm-456")

    proc.add(31, 10, comm="agy", argv=["agy", "-r", "agy-789"])
    assert titles.cmdline_session_ref((10, 31), proc_root=proc.root) == (Source.AGY, "agy-789")

    proc.add(32, 10, comm="grok", argv=["grok", "--resume", "gb-1"])
    assert titles.cmdline_session_ref((10, 32), proc_root=proc.root) == (Source.GROK, "gb-1")

    proc.add(33, 10, comm="mcode", argv=["mcode", "--session", "mc-2"])
    assert titles.cmdline_session_ref((10, 33), proc_root=proc.root) == (Source.MCODE, "mc-2")

    proc.add(34, 10, comm="kimi", argv=["kimi", "--session", "km-3"])
    assert titles.cmdline_session_ref((10, 34), proc_root=proc.root) == (Source.KIMI, "km-3")

    proc.add(35, 10, comm="omp", argv=["omp", "-r", "om-4"])
    assert titles.cmdline_session_ref((10, 35), proc_root=proc.root) == (Source.OMP, "om-4")

    proc.add(36, 10, comm="omp", argv=["omp", "--session", "om-5"])
    assert titles.cmdline_session_ref((10, 36), proc_root=proc.root) == (Source.OMP, "om-5")

    proc.add(37, 10, comm="copilot", argv=["copilot", "--resume=cp-6"])
    assert titles.cmdline_session_ref((10, 37), proc_root=proc.root) == (Source.COPILOT, "cp-6")

    proc.add(38, 10, comm="codebuddy", argv=["codebuddy", "--resume", "cb-7"])
    assert titles.cmdline_session_ref((10, 38), proc_root=proc.root) == (Source.CODEBUDDY, "cb-7")

    # node -e 里包含关键字不应误判
    proc.add(41, 10, comm="node", argv=["node", "-e", "claude --resume fake"])
    assert titles.cmdline_session_ref((10, 41), proc_root=proc.root) is None


# ---------------------------------------------------------------- resolve_pane_title


def test_resolve_agy_presence_overrides_stale_pi_title_authoritatively(tmp_path: Path) -> None:
    """agy 通过 presence 锁拿到的标题是权威值，必须盖掉前一个 CLI（如 Pi）留下的旧标题。"""
    proc = FakeProc(tmp_path)
    agy_dir = tmp_path / "antigravity-cli"
    cid = "conv-live-1"
    write_agy_db(agy_dir, [{"conversation_id": cid, "title": "修复 \x1b[31m边框标题\x07\n换行"}])
    proc.add(100, 1, comm="bash", argv=["bash"])
    proc.add(
        101,
        100,
        comm="agy",
        argv=["agy"],
        fds={7: str(agy_dir / "presence" / f"{cid}.lock")},
    )
    sessions = agy.load_sessions(agy_dir)
    pane = _pane(command="agy", title="π - stale pi title", pid=100)

    resolved = titles.resolve_pane_title(
        pane,
        agy_sessions=sessions,
        index_entries=(),
        hostname="my-host",
        proc_root=proc.root,
        agy_root=agy_dir,
    )
    assert resolved == titles.ResolvedTitle(text="AG · 修复 边框标题 换行", authoritative=True)


def test_resolve_agy_presence_uses_transcript_fallback_and_skips_untitled(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    agy_dir = tmp_path / "antigravity-cli"
    cid = "conv-transcript-1"
    cid2 = "conv-empty-2"
    write_agy_db(
        agy_dir,
        [
            {"conversation_id": cid, "title": None, "preview": None},
            {"conversation_id": cid2, "title": UNTITLED, "preview": ""},
        ],
        transcripts={
            cid: [
                {
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n帮我看下 tmux 边框格式\n</USER_REQUEST>",
                }
            ]
        },
    )
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="agy", fds={3: str(agy_dir / "presence" / f"{cid}.lock")})
    proc.add(200, 1, comm="bash")
    proc.add(201, 200, comm="agy", fds={3: str(agy_dir / "presence" / f"{cid2}.lock")})
    sessions = agy.load_sessions(agy_dir)

    resolved = titles.resolve_pane_title(
        _pane(command="agy", title="my-host", pid=100),
        agy_sessions=sessions,
        index_entries=(),
        hostname="my-host",
        proc_root=proc.root,
        agy_root=agy_dir,
    )
    assert resolved == titles.ResolvedTitle(text="AG · 帮我看下 tmux 边框格式", authoritative=True)

    # 无标题 / (untitled) 时回退到 Case 3（agy  workdir），不写 AG · (untitled)
    fallback = titles.resolve_pane_title(
        _pane(command="agy", path="/work/demo", title="my-host", pid=200),
        agy_sessions=sessions,
        index_entries=(),
        hostname="my-host",
        proc_root=proc.root,
        agy_root=agy_dir,
    )
    assert fallback == titles.ResolvedTitle(text="agy  demo", authoritative=False)


def test_resolve_cmdline_codex_and_gemini_when_placeholder_or_managed(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="codex", argv=["codex", "resume", "cx-1"])
    proc.add(200, 1, comm="bash")
    proc.add(201, 200, comm="node", argv=["node", "/usr/bin/gemini", "--resume", "gm-1"])
    entries = (
        _entry(Source.CODEX, "cx-1", "重构解析器"),
        _entry(Source.GEMINI, "gm-1", "排查 SQL 慢查询"),
    )

    cx = titles.resolve_pane_title(
        _pane(command="codex", title="my-host", pid=100),
        agy_sessions={},
        index_entries=entries,
        hostname="my-host",
        proc_root=proc.root,
    )
    assert cx == titles.ResolvedTitle(text="CX · 重构解析器", authoritative=False)

    # 标题已等于先前的 atm_title 时允许继续更新（例如索引刷新了新标题）
    gm = titles.resolve_pane_title(
        _pane(command="gemini", title="GM · 旧标题", atm_title="GM · 旧标题", pid=200),
        agy_sessions={},
        index_entries=entries,
        hostname="my-host",
        proc_root=proc.root,
    )
    assert gm == titles.ResolvedTitle(text="GM · 排查 SQL 慢查询", authoritative=False)


def test_resolve_preserves_native_claude_and_pi_titles(tmp_path: Path) -> None:
    """Claude / Pi 自设原生标题（✳ ... / π - ...）时同步到 @atm_title 且绝不覆盖 pane_title。"""
    proc = FakeProc(tmp_path)
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="claude", argv=["claude", "--resume", "cc-1"])
    proc.add(200, 1, comm="bash")
    proc.add(201, 200, comm="pi", argv=["pi", "--session", "pi-1"])
    entries = (
        _entry(Source.CLAUDE, "cc-1", "旧首条标题"),
        _entry(Source.PI, "pi-1", "Pi 历史标题"),
    )

    # 首轮与后续轮（atm_title==pane_title）均保留原生标题，不被 CC · / PI · 覆盖
    for atm_title in ("", "✳ 正在修单测"):
        assert titles.resolve_pane_title(
            _pane(command="claude", title="✳ 正在修单测", atm_title=atm_title, pid=100),
            agy_sessions={},
            index_entries=entries,
            hostname="my-host",
            proc_root=proc.root,
        ) == titles.ResolvedTitle(text="✳ 正在修单测", authoritative=False)

    for atm_title in ("", "π - auth refactor"):
        assert titles.resolve_pane_title(
            _pane(command="pi", title="π - auth refactor", atm_title=atm_title, pid=200),
            agy_sessions={},
            index_entries=entries,
            hostname="my-host",
            proc_root=proc.root,
        ) == titles.ResolvedTitle(text="π - auth refactor", authoritative=False)


def test_resolve_non_ai_pane_returns_none_and_custom_harness_falls_back(tmp_path: Path) -> None:
    proc = FakeProc(tmp_path)
    assert (
        titles.resolve_pane_title(
            _pane(command="bash", title="my-host", pid=0),
            agy_sessions={},
            index_entries=(),
            hostname="my-host",
            proc_root=proc.root,
        )
        is None
    )
    assert titles.resolve_pane_title(
        _pane(command="cursor-agent", path="/work/app", title="my-host", pid=0),
        agy_sessions={},
        index_entries=(),
        extra_commands=("cursor-agent",),
        hostname="my-host",
        proc_root=proc.root,
    ) == titles.ResolvedTitle(text="cursor-agent  app", authoritative=False)


# ---------------------------------------------------------------- cli._publish_titles 缓存与清理


def test_publish_titles_caches_updates_syncs_authoritative_and_clears_non_ai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = FakeProc(tmp_path)
    agy_dir = tmp_path / "antigravity-cli"
    cid = "conv-pub-1"
    write_agy_db(agy_dir, [{"conversation_id": cid, "title": "实机标题同步"}])
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="agy", fds={3: str(agy_dir / "presence" / f"{cid}.lock")})

    opt_calls: list[tuple[str, str, str]] = []
    title_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli.tmux,
        "set_pane_user_option",
        lambda p, n, v: opt_calls.append((p, n, v)) or True,
    )
    monkeypatch.setattr(cli.tmux, "set_pane_title", lambda p, t: title_calls.append((p, t)))
    monkeypatch.setattr(agy, "default_root", lambda: agy_dir)
    monkeypatch.setattr(titles, "_PROC_ROOT", proc.root)

    agy_pane = _pane("%1", command="agy", title="π - stale", atm_title="", pid=100)
    bash_pane = _pane("%2", command="bash", title="my-host", atm_title="", pid=0)

    # 第 1 轮：agy 写入 @atm_title + 同步 pane_title；普通 bash 本来为空，不调 tmux
    shown = cli._publish_titles((agy_pane, bash_pane), {})
    assert opt_calls == [("%1", tmux.TITLE_OPTION, "AG · 实机标题同步")]
    assert title_calls == [("%1", "AG · 实机标题同步")]
    assert shown["%1"] == "AG · 实机标题同步"

    # 第 2 轮：状态未变（pane_title 也已同步），零 tmux 调用
    opt_calls.clear()
    title_calls.clear()
    synced_agy = _pane(
        "%1", command="agy", title="AG · 实机标题同步", atm_title="AG · 实机标题同步", pid=100
    )
    shown = cli._publish_titles((synced_agy, bash_pane), shown)
    assert opt_calls == []
    assert title_calls == []

    # 第 3 轮：agy 退出变成 bash，清空之前的 @atm_title
    exited = _pane("%1", command="bash", title="my-host", atm_title="AG · 实机标题同步", pid=0)
    shown = cli._publish_titles((exited, bash_pane), shown)
    assert opt_calls == [("%1", tmux.TITLE_OPTION, "")]
    assert title_calls == []
    assert shown["%1"] == ""

    # 第 4 轮：保持 bash，不再重复清空
    opt_calls.clear()
    shown = cli._publish_titles((exited, bash_pane), shown)
    assert opt_calls == []


def test_publish_titles_clears_stale_atm_title_after_watcher_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """watcher 重启后内存缓存是空的，但 pane 上仍残留旧 @atm_title，切回 bash 时仍需清空。"""
    opt_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        cli.tmux,
        "set_pane_user_option",
        lambda p, n, v: opt_calls.append((p, n, v)) or True,
    )
    stale_bash = _pane("%9", command="bash", title="my-host", atm_title="AG · 旧残留", pid=0)
    shown = cli._publish_titles((stale_bash,), {})
    assert opt_calls == [("%9", tmux.TITLE_OPTION, "")]
    assert shown["%9"] == ""


def test_health_border_format_includes_atm_title_and_health_option() -> None:
    fmt = tmux.pane_border_format()
    assert fmt == (
        "#{?pane_active,#[reverse],}#{pane_index}#[default]"
        "#{?#{@atm_title}, #{=/40/…:@atm_title},}"
        "#[align=right]#{@atm_health} "
    )
    assert cli._border_format() == fmt
    assert health.BORDER_OPTION in fmt
    assert tmux.TITLE_OPTION in fmt
    assert "pane_title" not in fmt


def test_resolve_agy_cmdline_fallback_is_authoritative_without_presence_lock(
    tmp_path: Path,
) -> None:
    """presence 锁不可用时，agy --conversation <id> 仍可通过索引解析并权威覆盖旧标题。"""
    proc = FakeProc(tmp_path)
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="agy", argv=["agy", "--conversation", "agy-cmd-1"])
    entries = (_entry(Source.AGY, "agy-cmd-1", "从命令行恢复的标题"),)

    resolved = titles.resolve_pane_title(
        _pane(command="agy", title="π - stale", pid=100),
        agy_sessions={},
        index_entries=entries,
        hostname="my-host",
        proc_root=proc.root,
    )
    assert resolved == titles.ResolvedTitle(text="AG · 从命令行恢复的标题", authoritative=True)


def test_publish_titles_once_runs_on_live_panes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = FakeProc(tmp_path)
    agy_dir = tmp_path / "antigravity-cli"
    cid = "conv-once-1"
    write_agy_db(agy_dir, [{"conversation_id": cid, "title": "即时发布"}])
    proc.add(100, 1, comm="bash")
    proc.add(101, 100, comm="agy", fds={3: str(agy_dir / "presence" / f"{cid}.lock")})

    opt_calls: list[tuple[str, str, str]] = []
    title_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli.tmux,
        "list_panes",
        lambda: (
            _pane("%1", command="agy", title="my-host", pid=100),
            _pane("%2", command="bash", title="my-host", pid=0),
        ),
    )
    monkeypatch.setattr(
        cli.tmux,
        "set_pane_user_option",
        lambda p, n, v: opt_calls.append((p, n, v)) or True,
    )
    monkeypatch.setattr(cli.tmux, "set_pane_title", lambda p, t: title_calls.append((p, t)))
    monkeypatch.setattr(agy, "default_root", lambda: agy_dir)
    monkeypatch.setattr(titles, "_PROC_ROOT", proc.root)

    shown = cli._publish_titles_once(extra_commands=())
    assert opt_calls == [("%1", tmux.TITLE_OPTION, "AG · 即时发布")]
    assert title_calls == [("%1", "AG · 即时发布")]
    assert shown["%1"] == "AG · 即时发布"
