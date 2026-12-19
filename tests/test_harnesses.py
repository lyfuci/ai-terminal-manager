"""内置 AI harness 统一注册表与分层边界守卫测试。"""

from __future__ import annotations

import ast
import subprocess
import sys
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from atm import (
    cli,
    config,
    dispatch,
    harnesses,
    index,
    model,
    restore,
    sidebar,
    sidebar_tui,
    titles,
    tmux,
    tui,
)
from atm.cache import CachedEntry
from atm.model import FileRef, SessionEntry, Source

ROOT = Path(__file__).resolve().parents[1]
SRC_ATM = ROOT / "src" / "atm"


def _make_entry(
    source: Source, *, path: str = "/tmp/x.jsonl", title: str = "演示会话"
) -> SessionEntry:
    return SessionEntry(
        id="id-1234",
        title=title,
        source=source,
        cwd="/tmp",
        git_branch=None,
        updated_at=datetime(2026, 9, 1, tzinfo=UTC),
        path=path,
        size_bytes=128,
    )


# ---------------------------------------------------------------- 注册表完整性与唯一性


def test_every_source_is_registered_in_canonical_order() -> None:
    assert [spec.source for spec in harnesses.HARNESSES] == list(Source)
    assert set(harnesses.HARNESS_BY_SOURCE) == set(Source)
    for source in Source:
        assert harnesses.get_harness(source).source is source


def test_harness_metadata_is_unique_valid_and_non_colliding() -> None:
    specs = harnesses.HARNESSES
    tags = [s.tag for s in specs]
    programs = [s.program for s in specs]
    display_names = [s.display_name for s in specs]
    tab_labels = [s.tab_label for s in specs]
    modules = [s.module_name for s in specs]

    assert all(len(t) == 2 and t.isascii() for t in tags)
    assert len(set(tags)) == len(specs)
    assert len(set(programs)) == len(specs)
    assert len(set(display_names)) == len(specs)
    assert len(set(tab_labels)) == len(specs)
    assert len(set(modules)) == len(specs)

    for spec in specs:
        assert spec.resume_argv and spec.resume_argv[0] == spec.program
        assert spec.program not in config.RESERVED_SUBCOMMANDS

        mod = spec.adapter()
        assert callable(getattr(mod, "discover", None))
        assert callable(getattr(mod, "parse", None))
        assert isinstance(getattr(mod, "DEFAULT_ROOT", None), Path)
        assert isinstance(spec.default_root(), Path)
        if spec.cache_db_name is not None:
            assert spec.cache_db_name == mod.DB_NAME


def test_derived_views_stay_in_lockstep_with_registry() -> None:
    specs = harnesses.HARNESSES
    assert harnesses.SOURCE_TAG == model.SOURCE_TAG
    assert set(model.SOURCE_TAG) == set(Source)

    assert harnesses.RESUME_PROGRAMS == dispatch.RESUME_PROGRAMS
    assert set(dispatch.RESUME_PROGRAMS) == set(Source)

    assert harnesses.LAUNCH_PROGRAMS == cli.LAUNCH_PROGRAMS
    assert set(cli.LAUNCH_PROGRAMS) == {s.program for s in specs}

    assert harnesses.AI_COMMANDS == sidebar.AI_COMMANDS
    assert harnesses.AI_COMMANDS == titles.AI_COMMANDS
    assert set(sidebar.AI_COMMANDS) == {s.program for s in specs}

    assert harnesses.AGENT_DISPLAY_NAMES == tui._AGENT_NAME
    assert set(tui._AGENT_NAME) == set(Source)


def test_doctor_report_covers_all_registered_sources_and_clis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from atm.model import IndexStats, SessionIndex

    monkeypatch.setattr(
        index, "build", lambda use_cache=True: SessionIndex((), IndexStats(0, 0, 0, 0, 1))
    )
    report = cli._doctor_report()
    assert list(report["sources"]) == [s.source.value for s in harnesses.HARNESSES]
    assert list(report["clis"]) == list(harnesses.LAUNCH_PROGRAMS)
    assert "legacyIndex" in report["sources"]["codex"]
    for spec in harnesses.HARNESSES:
        assert report["sources"][spec.source.value]["root"] == str(spec.default_root())


def test_root_env_without_adapter_default_root_consistent_across_index_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只配 `HarnessSpec.root_env`、适配器不重复实现 `default_root()` 时，
    `index.build()` 与 `cli._doctor_report()` 必须解析到同一目录，且显式 `SourceRoots` 仍优先。
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))

    default_dir = tmp_path / "default-root"
    env_dir = tmp_path / "env-root"
    explicit_dir = tmp_path / "explicit-root"
    for directory, session_id in (
        (default_dir, "from-default"),
        (env_dir, "from-env"),
        (explicit_dir, "from-explicit"),
    ):
        directory.mkdir(parents=True)
        (directory / f"{session_id}.jsonl").write_text('{"ok": true}\n', encoding="utf-8")

    seen_discover_roots: list[Path | None] = []
    seen_prepare_roots: list[Path | None] = []

    fake_mod_name = "atm.sources._fake_root_env"
    fake_mod = ModuleType(fake_mod_name)
    fake_mod.DEFAULT_ROOT = default_dir  # type: ignore[attr-defined]

    def discover(root: Path | None = None):
        seen_discover_roots.append(root)
        base = root or default_dir
        if not base.is_dir():
            return
        for path in sorted(base.glob("*.jsonl")):
            ref = FileRef.from_path(path)
            if ref is not None:
                yield ref

    def parse(ref: FileRef) -> SessionEntry:
        return replace(
            _make_entry(Source.PI, path=ref.path, title=Path(ref.path).stem),
            id=Path(ref.path).stem,
        )

    fake_mod.discover = discover  # type: ignore[attr-defined]
    fake_mod.parse = parse  # type: ignore[attr-defined]
    assert not hasattr(fake_mod, "default_root")

    base_spec = harnesses.get_harness(Source.PI)
    fake_spec = replace(
        base_spec,
        module_name=fake_mod_name,
        root_env="ATM_FAKE_ROOT_ENV_DIR",
    )
    monkeypatch.setitem(sys.modules, fake_mod_name, fake_mod)
    monkeypatch.setattr(
        harnesses,
        "HARNESSES",
        tuple(fake_spec if s.source is Source.PI else s for s in harnesses.HARNESSES),
    )

    monkeypatch.setenv("ATM_FAKE_ROOT_ENV_DIR", str(env_dir))
    built_env = index.build(cache_path=tmp_path / "cache-env.json")
    assert [e.id for e in built_env.entries] == ["from-env"]
    assert seen_discover_roots[-1] == env_dir

    report_env = cli._doctor_report()
    assert report_env["sources"]["pi"]["root"] == str(env_dir)
    assert report_env["sources"]["pi"]["exists"] is True
    assert report_env["sources"]["pi"]["files"] == 1
    assert report_env["index"]["perSource"]["pi"] == 1

    # 空白或未设置环境变量时，两边同时回退到 adapter.DEFAULT_ROOT
    monkeypatch.setenv("ATM_FAKE_ROOT_ENV_DIR", "   ")
    built_default = index.build(cache_path=tmp_path / "cache-default.json")
    assert [e.id for e in built_default.entries] == ["from-default"]
    assert seen_discover_roots[-1] == default_dir

    report_default = cli._doctor_report()
    assert report_default["sources"]["pi"]["root"] == str(default_dir)
    assert report_default["sources"]["pi"]["files"] == 1
    assert report_default["index"]["perSource"]["pi"] == 1

    # 带 prepare_ingest 钩子时同样收到解析后的 root_env，且显式 SourceRoots 优先级更高
    def prepare_ingest(root: Path | None = None, roots: object | None = None):
        seen_prepare_roots.append(root)
        return discover(root), parse

    fake_mod.prepare_ingest = prepare_ingest  # type: ignore[attr-defined]
    monkeypatch.setenv("ATM_FAKE_ROOT_ENV_DIR", str(env_dir))
    built_prepare = index.build(cache_path=tmp_path / "cache-prepare.json")
    assert [e.id for e in built_prepare.entries] == ["from-env"]
    assert seen_prepare_roots == [env_dir]

    built_explicit = index.build(
        roots=index.SourceRoots(pi_root=explicit_dir),
        cache_path=tmp_path / "cache-explicit.json",
    )
    assert [e.id for e in built_explicit.entries] == ["from-explicit"]
    assert seen_prepare_roots[-1] == explicit_dir


# ---------------------------------------------------------------- 缓存路径归属


@pytest.mark.parametrize(
    ("source", "cache_key"),
    [
        (Source.CLAUDE, "/home/user/.claude/projects/-proj/abc.jsonl"),
        (Source.CODEX, "/home/user/.codex/sessions/2026/08/12/rollout-1.jsonl"),
        (Source.PI, "/home/user/.pi/agent/sessions/--home-user--/2026_abc.jsonl"),
        (Source.GEMINI, "/home/user/.gemini/tmp/demo/chats/session-1.jsonl"),
        (Source.OPENCODE, "/home/user/.local/share/opencode/opencode.db#ses_1"),
        (Source.OPENCODE, "opencode.db#ses_1"),
        (Source.AGY, "/home/user/.gemini/antigravity-cli/conversation_summaries.db#agy_1"),
        (Source.AGY, "/tmp/antigravity-cli/conversation_summaries.db#agy_1"),
        (Source.AGY, "/home/user/.gemini/custom-agy/conversation_summaries.db#agy_2"),
        (Source.AGY, "conversation_summaries.db#agy_3"),
        (Source.GROK, "/home/user/.grok/sessions/proj/sess-1/summary.json"),
        (Source.MCODE, "/home/user/.minimax/v2/sqlite/runtime-state.sqlite#mvs_1"),
        (Source.MCODE, "runtime-state.sqlite#mvs_2"),
        (Source.KIMI, "/home/user/.kimi-code/sessions/ws/s1/agents/main/wire.jsonl"),
        (Source.OMP, "/home/user/.omp/agent/sessions/proj/s1.jsonl"),
        (Source.OMP, "/home/user/.local/share/omp/sessions/proj/s2.jsonl"),
        (Source.COPILOT, "/home/user/.copilot/session-state/cp-1/events.jsonl"),
        (Source.COPILOT, "/custom/session-state/cp-2/events.jsonl"),
        (Source.CODEBUDDY, "/home/user/.codebuddy/projects/proj/cb-1.jsonl"),
        (Source.ROVO, "/home/user/.rovo/sessions/uuid/session_context.json"),
    ],
)
def test_cached_source_attribution_for_every_source_and_agy_precedence(
    source: Source, cache_key: str
) -> None:
    neg = CachedEntry(fingerprint="1:1", entry=None)
    assert index._cached_source(cache_key, neg) is source

    pos = CachedEntry(fingerprint="1:1", entry=_make_entry(source, path="/arbitrary/path"))
    assert index._cached_source("/arbitrary/path", pos) is source


def test_cached_source_returns_none_for_unknown_negative_entry() -> None:
    assert index._cached_source("/tmp/unknown/file.jsonl", CachedEntry("1:1", None)) is None


# ---------------------------------------------------------------- 下游接线（dispatch / restore）


def test_dispatch_initial_pane_title_follows_harness_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    titles: list[tuple[str, str]] = []
    monkeypatch.setattr(tmux, "has_server", lambda: True)
    monkeypatch.setattr(
        tmux,
        "list_panes",
        lambda: (
            tmux.Pane(
                id="%1",
                session="main",
                window_index=0,
                window_name="w",
                pane_index=0,
                current_command="bash",
                current_path="/tmp",
                active=True,
                in_mode=False,
                window_active=True,
                width=80,
                height=24,
                title="",
            ),
        ),
    )
    monkeypatch.setattr(tmux, "send_line", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "select_pane", lambda pane: None)
    monkeypatch.setattr(tmux, "set_pane_title", lambda p, t: titles.append((p, t)))

    for spec in harnesses.HARNESSES:
        titles.clear()
        dispatch.dispatch(
            _make_entry(spec.source, title="修 bug"), dispatch.DispatchTarget.existing("%1")
        )
        if spec.set_initial_pane_title:
            assert titles == [("%1", f"{spec.tag} · 修 bug")]
        else:
            assert titles == []


def test_restore_short_and_extra_flags_match_registry() -> None:
    for spec in harnesses.HARNESSES:
        prefix = " ".join(spec.resume_argv[:-1])
        flags = [spec.resume_argv[-1]]
        if spec.short_resume_flag:
            flags.append(spec.short_resume_flag)
        flags.extend(spec.extra_resume_flags)
        for flag in flags:
            line = "\t".join(
                [
                    "pane",
                    "main",
                    "1",
                    "1",
                    ":*",
                    "1",
                    "✳ title",
                    ":/tmp",
                    "1",
                    spec.program,
                    f":{prefix} {flag} sess-42",
                ]
            )
            (saved,) = restore.parse_save(line)
            assert saved.source is spec.source
            assert saved.session_id == "sess-42"


def test_rovo_resume_round_trip_requires_run_subcommand() -> None:
    cmd = dispatch.resume_command(_make_entry(Source.ROVO))
    assert cmd.shell_line() == "cd /tmp && rovo run --restore id-1234"
    expected = (Source.ROVO, "id-1234", "id-1234")
    assert titles.parse_resume_argv([cmd.program, *cmd.argv]) == expected
    assert titles.parse_resume_argv(["/opt/bin/rovo", "run", "--resume=id-1234"]) == expected
    assert titles.parse_resume_argv(["rovo", "run", "--restore"]) is None
    assert titles.parse_resume_argv(["rovo", "run", "--", "--restore", "x"]) is None
    assert titles.parse_resume_argv(["rovo", "config", "--restore", "x"]) is None
    assert titles.parse_resume_argv(["rovo", "run", "prompt"]) is None


def test_restore_latest_raw_name_follows_supports_rename_rescan(tmp_path: Path) -> None:
    claude_file = tmp_path / "claude.jsonl"
    claude_file.write_text('{"type":"custom-title","customTitle":"my-cc"}\n', encoding="utf-8")
    pi_file = tmp_path / "pi.jsonl"
    pi_file.write_text('{"type":"session_info","name":"my-pi"}\n', encoding="utf-8")
    omp_file = tmp_path / "omp.jsonl"
    omp_file.write_text('{"type":"title","v":1,"title":"my-omp"}\n', encoding="utf-8")
    other_file = tmp_path / "other.jsonl"
    other_file.write_text('{"type":"custom-title","customTitle":"ignored"}\n', encoding="utf-8")

    for spec in harnesses.HARNESSES:
        if spec.source is Source.CLAUDE:
            got = restore.latest_raw_name(_make_entry(Source.CLAUDE, path=str(claude_file)))
            assert got == "my-cc"
        elif spec.source is Source.PI:
            assert restore.latest_raw_name(_make_entry(Source.PI, path=str(pi_file))) == "my-pi"
        elif spec.source is Source.OMP:
            assert restore.latest_raw_name(_make_entry(Source.OMP, path=str(omp_file))) == "my-omp"
        else:
            assert not spec.supports_rename_rescan
            assert restore.latest_raw_name(_make_entry(spec.source, path=str(other_file))) is None


def test_tui_and_sidebar_cycle_source_and_help_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    picker = tui._SessionPicker((), "", tui.GroupMode.NONE)
    seen_picker: list[Source | None] = [picker._source_filter]
    for _ in range(len(Source) + 1):
        picker._cycle_source()
        seen_picker.append(picker._source_filter)
    assert seen_picker == [None, *Source, None]

    picker_help = dict(picker._help_entries())
    assert harnesses.tab_cycle_label() in picker_help["Tab"]

    monkeypatch.setattr(tmux, "run", lambda args, **kw: "")
    monkeypatch.setattr(tmux, "is_installed", lambda: True)
    monkeypatch.setattr(sidebar_tui, "_INDEX_REFRESH_SECONDS", 10**9)
    monkeypatch.setattr(index, "build", lambda **kw: index.SessionIndex(entries=(), stats=None))
    sb = sidebar_tui._Sidebar("%sb", None)
    seen_sb: list[Source | None] = [sb._source_filter]
    for _ in range(len(Source) + 1):
        sb._cycle_source()
        seen_sb.append(sb._source_filter)
    assert seen_sb == [None, *Source, None]

    sb_help = dict(sb._help_entries())
    assert harnesses.tab_cycle_label() in sb_help["Tab"]
    assert harnesses.builtin_commands_label() in sb_help["粗体"]


# ---------------------------------------------------------------- 测试隔离守卫


def test_conftest_isolates_all_registered_source_roots() -> None:
    real_home = Path.home()
    for spec in harnesses.HARNESSES:
        root = spec.default_root()
        assert not root.is_relative_to(real_home), f"{spec.source} 仍指向真实家目录: {root}"


# ---------------------------------------------------------------- 分层边界与零依赖守卫


def test_core_index_layer_ast_has_no_forbidden_imports() -> None:
    """Hard Rule 5：index 层及其下游绝不 import tmux（也不拉入 curses / config / UI / 投递）。"""
    forbidden = {"tmux", "curses", "config", "dispatch", "restore", "sidebar", "tui", "sidebar_tui"}
    targets = [
        SRC_ATM / "model.py",
        SRC_ATM / "harnesses.py",
        SRC_ATM / "cache.py",
        SRC_ATM / "jsonl.py",
        SRC_ATM / "text.py",
        SRC_ATM / "index.py",
        SRC_ATM / "health.py",
        SRC_ATM / "titles.py",
        *(SRC_ATM / "sources").rglob("*.py"),
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden and not alias.name.startswith("atm.tmux"), (
                        f"{path} 禁止导入 {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.split(".")[0] in forbidden or mod.startswith("atm.tmux"):
                    raise AssertionError(f"{path} 禁止从 {mod} 导入")
                for alias in node.names:
                    if alias.name in forbidden:
                        raise AssertionError(f"{path} 禁止导入 {alias.name}")


@pytest.mark.parametrize(
    ("module_name", "must_not_load"),
    [
        ("atm.model", {"atm.tmux", "curses", "atm.config", "atm.harnesses"}),
        (
            "atm.harnesses",
            {
                "atm.tmux",
                "curses",
                "atm.config",
                "atm.dispatch",
                "atm.restore",
                "atm.sidebar",
                "atm.sources",
                "atm.sources.claude",
            },
        ),
        (
            "atm.sources",
            {"atm.tmux", "curses", "atm.config", "atm.sources.claude", "atm.sources.codex"},
        ),
        (
            "atm.index",
            {"atm.tmux", "curses", "atm.config", "atm.dispatch", "atm.restore", "atm.sidebar"},
        ),
        ("atm.restore", {"atm.sources.claude", "atm.sources.pi"}),
        (
            "atm.health",
            {"atm.tmux", "curses", "atm.config", "atm.restore", "atm.harnesses"},
        ),
        ("atm.titles", {"atm.tmux", "curses", "atm.config"}),
    ],
)
def test_clean_subprocess_import_boundaries_and_lazy_loading(
    module_name: str, must_not_load: set[str]
) -> None:
    code = (
        "import importlib, json, sys\n"
        f"importlib.import_module({module_name!r})\n"
        f"bad = [m for m in {sorted(must_not_load)!r} if m in sys.modules]\n"
        "assert not bad, f'unexpectedly loaded: {bad}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_zero_runtime_dependencies_in_pyproject_and_uv_lock() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dependencies"] == []

    uv_lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    pkg = next(p for p in uv_lock["package"] if p["name"] == "ai-terminal-manager")
    assert pkg.get("dependencies", []) == []
