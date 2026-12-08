"""`atm config` + `atm claude …` 启动包装 + 总量闸门 slice。

配置文件一律通过 ATM_CONFIG 指到 tmp_path；slice 单元写到 tmp_path；
systemd-run / systemctl 一律不真跑。
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from atm import cli, config, dispatch, guard


@pytest.fixture
def cfg_path(tmp_path: Path, monkeypatch) -> Path:
    p = tmp_path / "atm" / "config.toml"
    monkeypatch.setenv("ATM_CONFIG", str(p))
    return p


@pytest.fixture
def cgroup_ok(monkeypatch):
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: True)


# ---------------------------------------------------------------- 读写


def test_missing_file_is_all_defaults(cfg_path: Path) -> None:
    cfg = config.load()
    assert cfg == config.Config()
    assert cfg.memory_high == dispatch.DEFAULT_MEMORY_HIGH


def test_set_save_load_roundtrip(cfg_path: Path) -> None:
    cfg = config.set_value(config.Config(), "memory.high", "4g")
    cfg = config.set_value(cfg, "memory.max", "8G")
    cfg = config.set_value(cfg, "memory.user", "false")
    config.save(cfg)

    loaded = config.load()
    assert loaded.memory_high == "4G"  # 大小写归一
    assert loaded.memory_max == "8G"
    assert loaded.memory_user is False
    assert loaded.memory_enabled is True  # 没动的保持默认


def test_unset_restores_default(cfg_path: Path) -> None:
    cfg = config.set_value(config.Config(), "memory.high", "4G")
    cfg = config.unset_value(cfg, "memory.high")
    assert cfg.memory_high == dispatch.DEFAULT_MEMORY_HIGH


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("memory.high", "4 gigs"),
        ("memory.max", "-1G"),
        ("memory.enabled", "maybe"),
        ("memory.slice", "no-suffix"),
        ("memory.nope", "1"),
    ],
)
def test_invalid_values_rejected(key: str, bad: str) -> None:
    with pytest.raises(config.ConfigError):
        config.set_value(config.Config(), key, bad)


def test_infinity_allowed() -> None:
    cfg = config.set_value(config.Config(), "memory.max", "infinity")
    assert cfg.memory_max == "infinity"


def test_corrupt_file_raises_not_silently_defaults(cfg_path: Path) -> None:
    """配置坏了要报错。静默回默认会让人以为限制生效了其实没有。"""
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("[memory\nhigh = ", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load()


def test_tmux_keys_roundtrip_and_env(cfg_path: Path, monkeypatch) -> None:
    cfg = config.set_value(config.Config(), "tmux.mouse", "on")
    cfg = config.set_value(cfg, "tmux.focus-events", "true")
    config.save(cfg)
    assert "[tmux]" in cfg_path.read_text(encoding="utf-8")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_mouse and loaded.tmux_focus_events
    assert sources["tmux.mouse"] == "file"
    monkeypatch.setenv("ATM_TMUX_MOUSE", "false")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_mouse is False and sources["tmux.mouse"] == "env ATM_TMUX_MOUSE"
    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "tmux.mouse", "maybe")


def test_extended_keys_default_on_and_can_be_turned_off(cfg_path: Path, monkeypatch) -> None:
    # On by default since 2026-10-18 (Pi / Claude Code need Shift+Enter); the format
    # defaults to "auto": csi-u only where the running tmux supports it.
    assert config.Config().tmux_extended_keys is True
    assert config.Config().tmux_extended_keys_format == "auto"
    cfg = config.set_value(config.Config(), "tmux.extended-keys", "false")
    config.save(cfg)
    loaded, sources = config.load_with_sources()
    assert not loaded.tmux_extended_keys and sources["tmux.extended-keys"] == "file"
    assert "extended_keys = false" in cfg_path.read_text(encoding="utf-8")
    monkeypatch.setenv("ATM_TMUX_EXTENDED_KEYS", "true")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_extended_keys
    assert sources["tmux.extended-keys"] == "env ATM_TMUX_EXTENDED_KEYS"
    assert config.unset_value(cfg, "tmux.extended-keys").tmux_extended_keys  # back to default
    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "tmux.extended-keys", "maybe")


def test_tmux_pane_titles_default_off_roundtrip_and_env(cfg_path: Path, monkeypatch) -> None:
    assert config.Config().tmux_pane_titles == "off"
    cfg = config.set_value(config.Config(), "tmux.pane-titles", "true")
    assert cfg.tmux_pane_titles == "top"
    config.save(cfg)
    assert 'pane_titles = "top"' in cfg_path.read_text(encoding="utf-8")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_pane_titles == "top"
    assert sources["tmux.pane-titles"] == "file"

    cfg_bottom = config.set_value(config.Config(), "tmux.pane-titles", "bottom")
    config.save(cfg_bottom)
    assert 'pane_titles = "bottom"' in cfg_path.read_text(encoding="utf-8")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_pane_titles == "bottom"
    assert sources["tmux.pane-titles"] == "file"

    monkeypatch.setenv("ATM_TMUX_PANE_TITLES", "off")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_pane_titles == "off"
    assert sources["tmux.pane-titles"] == "env ATM_TMUX_PANE_TITLES"

    assert config.unset_value(cfg, "tmux.pane-titles").tmux_pane_titles == "off"
    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "tmux.pane-titles", "maybe")


def test_tmux_pane_titles_legacy_toml_bool_compatibility(cfg_path: Path) -> None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("[tmux]\npane_titles = true\n", encoding="utf-8")
    loaded, sources = config.load_with_sources()
    assert loaded.tmux_pane_titles == "top"
    assert sources["tmux.pane-titles"] == "file"

    cfg_path.write_text("[tmux]\npane_titles = false\n", encoding="utf-8")
    loaded_off, sources_off = config.load_with_sources()
    assert loaded_off.tmux_pane_titles == "off"
    assert sources_off["tmux.pane-titles"] == "default"


def test_unknown_tmux_key_is_error(cfg_path: Path) -> None:
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("[tmux]\nmose = true\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="mose"):
        config.load()


def test_dumps_is_valid_toml_and_flat() -> None:
    import tomllib

    text = config.dumps(config.Config(memory_high="3G", memory_user=False))
    data = tomllib.loads(text)
    assert data["memory"]["high"] == "3G"
    assert data["memory"]["user"] is False
    assert data["memory"]["swap_max"] == dispatch.DEFAULT_MEMORY_SWAP_MAX


# ---------------------------------------------------------------- 闸门 → argv


def test_memory_limit_none_when_disabled(cgroup_ok) -> None:
    assert config.Config(memory_enabled=False).memory_limit() is None


def test_memory_limit_none_when_cgroup_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: False)
    assert config.Config().memory_limit() is None


def test_launch_argv_wraps_with_systemd_run(cgroup_ok) -> None:
    cfg = config.Config(memory_high="4G", memory_max="8G")
    argv = config.launch_argv("/usr/bin/claude", ["--resume", "abc"], cfg)
    assert argv[0] == "systemd-run"
    assert "--user" in argv
    assert "MemoryHigh=4G" in argv
    assert "MemoryMax=8G" in argv
    assert f"--slice={dispatch.DEFAULT_SLICE}" in argv
    # 程序和参数在最后，原样透传
    assert argv[-3:] == ["/usr/bin/claude", "--resume", "abc"]


def test_launch_argv_plain_when_disabled(cgroup_ok) -> None:
    cfg = config.Config(memory_enabled=False)
    assert config.launch_argv("/usr/bin/codex", ["resume", "x"], cfg) == [
        "/usr/bin/codex",
        "resume",
        "x",
    ]


def test_launch_argv_system_scope_drops_user_flag(cgroup_ok) -> None:
    argv = config.launch_argv("/usr/bin/pi", [], config.Config(memory_user=False))
    assert "--user" not in argv
    assert argv[0] == "systemd-run"


# ---------------------------------------------------------------- cli 接线


def test_launch_args_pass_everything_through_untouched() -> None:
    """`atm claude --resume x -p y`：程序名之后的每个字节都是 claude 的，包括长得像 atm 选项的。"""
    ns = cli._launch_args(["claude", "--resume", "abc", "-p", "hello", "--no-mem-limit"])
    assert ns is not None
    assert ns.program == "claude"
    assert ns.args == ["--resume", "abc", "-p", "hello", "--no-mem-limit"]
    assert ns.handler is cli._cmd_launch


def test_launch_args_help_goes_to_program_not_atm() -> None:
    ns = cli._launch_args(["codex", "--help"])
    assert ns is not None and ns.args == ["--help"]


def test_launch_args_ignores_other_commands() -> None:
    assert cli._launch_args(["list", "-n", "3"]) is None
    assert cli._launch_args([]) is None


def test_main_routes_launch_before_argparse(cfg_path: Path, cgroup_ok, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(config, "resolve_program", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli.os, "execvp", lambda file, argv: calls.append(list(argv)))
    cli.main(["pi", "--session", "abc", "--help"])
    assert calls and calls[0][-4:] == ["/bin/pi", "--session", "abc", "--help"]


def test_memory_limit_falls_back_to_config(cfg_path: Path, cgroup_ok) -> None:
    config.save(config.set_value(config.Config(), "memory.high", "6G"))
    ns = argparse.Namespace(no_mem_limit=False, mem_high=None, mem_max=None)
    limit = cli._memory_limit(ns)
    assert limit is not None
    assert limit.high == "6G"
    # max 没设 → 默认 "auto"，但投递时必须已经解析成具体数字（systemd-run 不认 auto）
    assert limit.max.endswith("G") and limit.max != "auto"


def test_memory_limit_cli_flag_beats_config(cfg_path: Path, cgroup_ok) -> None:
    config.save(config.set_value(config.Config(), "memory.high", "6G"))
    ns = argparse.Namespace(no_mem_limit=False, mem_high="1G", mem_max=None)
    assert cli._memory_limit(ns).high == "1G"


def test_memory_limit_respects_disabled_config(cfg_path: Path, cgroup_ok) -> None:
    config.save(config.set_value(config.Config(), "memory.enabled", "false"))
    ns = argparse.Namespace(no_mem_limit=False, mem_high=None, mem_max=None)
    assert cli._memory_limit(ns) is None


def test_launch_execs_wrapped_argv(cfg_path: Path, cgroup_ok, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(config, "resolve_program", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli.os, "execvp", lambda file, argv: calls.append([file, *argv[1:]]))
    ns = argparse.Namespace(program="claude", args=["--resume", "id1"])
    cli._cmd_launch(ns)
    assert calls and calls[0][0] == "systemd-run"
    assert calls[0][-3:] == ["/bin/claude", "--resume", "id1"]


def test_launch_missing_program_is_an_error(cfg_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(config, "resolve_program", lambda name: None)
    ns = argparse.Namespace(program="pi", args=[])
    assert cli._cmd_launch(ns) == cli.EXIT_ERROR
    assert "PATH 里没有 pi" in capsys.readouterr().err


def test_launch_without_systemd_run_falls_back_to_plain(
    cfg_path: Path, cgroup_ok, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        config, "resolve_program", lambda n: None if n == "systemd-run" else f"/bin/{n}"
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(cli.os, "execvp", lambda file, argv: calls.append(list(argv)))
    cli._cmd_launch(argparse.Namespace(program="claude", args=["x"]))
    assert calls == [["/bin/claude", "x"]]
    assert "不套内存闸门" in capsys.readouterr().err


def test_config_command_set_and_show(cfg_path: Path, capsys) -> None:
    assert cli.main(["config", "memory.high", "5G"]) == cli.EXIT_OK
    assert cli.main(["config"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "memory.high" in out and "5G" in out and "← file" in out


def test_config_command_rejects_garbage(cfg_path: Path, capsys) -> None:
    assert cli.main(["config", "memory.high", "lots"]) == cli.EXIT_ERROR
    assert "memory.high" in capsys.readouterr().err
    assert not cfg_path.exists()  # 没写坏东西进去


# ---------------------------------------------------------------- 总量闸门 slice


def test_suggested_totals_scale_with_ram() -> None:
    gib = 1 << 30
    assert guard.suggested_totals(8 * gib) == ("infinity", "5G")
    assert guard.suggested_totals(16 * gib) == ("infinity", "10G")
    assert guard.suggested_totals(48 * gib) == ("infinity", "31G")
    assert guard.suggested_totals(1 * gib) == ("infinity", "2G")


def test_resolve_slice_swap_max() -> None:
    assert guard.resolve_slice_swap_max(config.Config()) == "0"
    assert guard.resolve_slice_swap_max(config.Config(memory_swap_max="0M")) == "0"
    assert guard.resolve_slice_swap_max(config.Config(memory_swap_max="512M")) == "1G"
    assert guard.resolve_slice_swap_max(config.Config(memory_swap_max="2G")) == "2G"
    assert guard.resolve_slice_swap_max(config.Config(memory_swap_max="infinity")) == "infinity"


def test_slice_install_writes_once_and_never_overwrites(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    path, written = guard.install("atm-ai.slice", tmp_path, total_bytes=16 << 30)
    assert written and path.exists()
    st = guard.status("atm-ai.slice", tmp_path)
    assert st.ours and st.high == "infinity" and st.max == "10G" and st.swap_max == "0"

    path.write_text("[Slice]\nMemoryHigh=1G\n", encoding="utf-8")  # 用户手改
    _, written_again = guard.install("atm-ai.slice", tmp_path, total_bytes=16 << 30)
    assert not written_again
    assert guard.status("atm-ai.slice", tmp_path).high == "1G"


def test_slice_sync_upgrades_legacy_finite_high_and_swap(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    legacy = tmp_path / "atm-ai.slice"
    legacy.write_text(
        guard.unit_text(high="24G", max_="31G", swap_max="1G"),
        encoding="utf-8",
    )
    path, action = guard.sync(config.Config(), tmp_path, total_bytes=48 << 30)
    assert path == legacy and action == "updated"
    st = guard.status("atm-ai.slice", tmp_path)
    assert st.high == "infinity" and st.max == "31G" and st.swap_max == "0"


def test_doctor_warns_on_stale_slice_and_finite_high_without_swap(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: True)
    monkeypatch.setattr(dispatch, "total_memory_bytes", lambda *a, **kw: 16 << 30)
    monkeypatch.setattr(dispatch, "swap_total_bytes", lambda *a, **kw: 0)
    monkeypatch.setattr(dispatch, "scope_pressure", lambda *a, **kw: [])
    monkeypatch.setattr(guard, "unit_dir", lambda: tmp_path)
    monkeypatch.setattr(guard, "total_memory_bytes", lambda *a, **kw: 16 << 30)

    # 1. 新默认配置 + 已同步的 slice：不告警
    (tmp_path / "atm-ai.slice").write_text(
        guard.unit_text(high="infinity", max_="10G", swap_max="0"),
        encoding="utf-8",
    )
    cli._report_guard()
    out = capsys.readouterr().out
    assert "MemoryHigh=infinity MemoryMax=6G MemorySwapMax=0" in out
    assert "MemoryHigh=infinity MemoryMax=10G MemorySwapMax=0" in out
    assert "⚠" not in out

    # 2. 旧版 atm 写的有限 MemoryHigh slice：提示同步更新并告警无 swap 风险
    (tmp_path / "atm-ai.slice").write_text(
        guard.unit_text(high="8G", max_="10G", swap_max="1G"),
        encoding="utf-8",
    )
    cli._report_guard()
    out = capsys.readouterr().out
    assert "不一致" in out and "atm install" in out
    assert "代码页" in out


def test_slice_remove_only_touches_ours(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    theirs = tmp_path / "atm-ai.slice"
    theirs.write_text("[Slice]\nMemoryHigh=1G\n", encoding="utf-8")
    assert guard.remove("atm-ai.slice", tmp_path) is False
    assert theirs.exists()

    theirs.unlink()
    guard.install("atm-ai.slice", tmp_path, total_bytes=8 << 30)
    assert guard.remove("atm-ai.slice", tmp_path) is True
    assert not theirs.exists()


def test_slice_status_when_missing(tmp_path: Path) -> None:
    st = guard.status("atm-ai.slice", tmp_path)
    assert not st.exists and not st.ours and st.high is None


def test_keys_health_must_differ_from_other_keys():
    import pytest

    from atm import config

    config.validate(config.Config())
    with pytest.raises(config.ConfigError, match=r"keys\.health"):
        config.validate(config.Config(keys_health="a"))
    with pytest.raises(config.ConfigError, match=r"keys\.health"):
        config.validate(config.Config(keys_health="b"))


# ---------------------------------------------------------------- 自定义 AI harness


def test_harness_commands_roundtrip_dedup_and_env(cfg_path: Path, monkeypatch) -> None:
    assert config.Config().harness_commands == ""
    assert config.Config().custom_harness_commands() == ()

    cfg = config.set_value(
        config.Config(), "harness.commands", " cursor-agent , copilot , cursor-agent , qwen.cli "
    )
    assert cfg.harness_commands == "cursor-agent,copilot,qwen.cli"
    assert cfg.custom_harness_commands() == ("cursor-agent", "copilot", "qwen.cli")
    config.save(cfg)
    assert "[harness]" in cfg_path.read_text(encoding="utf-8")

    loaded, sources = config.load_with_sources()
    assert loaded.harness_commands == "cursor-agent,copilot,qwen.cli"
    assert sources["harness.commands"] == "file"

    monkeypatch.setenv("ATM_HARNESS_COMMANDS", "hermes, copilot")
    loaded, sources = config.load_with_sources()
    assert loaded.custom_harness_commands() == ("hermes", "copilot")
    assert sources["harness.commands"] == "env ATM_HARNESS_COMMANDS"

    cleared = config.set_value(cfg, "harness.commands", "   ")
    assert cleared.harness_commands == ""
    assert cleared.custom_harness_commands() == ()


@pytest.mark.parametrize(
    "bad",
    [
        ",",
        "cursor-agent,",
        ",copilot",
        "cursor-agent,,copilot",
        "bad/cmd",
        "../evil",
        ".hidden",
        "-flag",
        "foo bar",
        "中文",
        "list",
        "pick",
        "resume",
        "restore",
        "sidebar",
        "doctor",
        "health",
        "install",
        "uninstall",
        "config",
        "update",
        "completion",
        "swap",
        "park",
        "prune",
        "panes",
        "index",
        "cursor-agent,doctor",
    ],
)
def test_harness_commands_rejects_invalid_and_reserved_names(bad: str) -> None:
    with pytest.raises(config.ConfigError):
        config.set_value(config.Config(), "harness.commands", bad)


def test_harness_commands_rejects_non_string_toml_and_direct_validate(cfg_path: Path) -> None:
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text("[harness]\ncommands = 123\n", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load()

    with pytest.raises(config.ConfigError):
        config.validate(config.Config(harness_commands="bad/cmd"))


def test_reserved_subcommands_cover_all_non_launch_cli_subcommands() -> None:
    """内置 atm 子命令全部进 RESERVED_SUBCOMMANDS，避免未来加子命令时忘了拦。"""
    from atm import completion

    _, specs = completion.collect(cli._build_parser())
    non_launch = {s.name for s in specs if s.name not in cli.LAUNCH_PROGRAMS}
    assert non_launch <= config.RESERVED_SUBCOMMANDS


def test_main_routes_custom_harness_through_memory_gate(
    cfg_path: Path, cgroup_ok, monkeypatch
) -> None:
    config.save(config.set_value(config.Config(), "harness.commands", "cursor-agent,copilot"))
    calls: list[list[str]] = []
    monkeypatch.setattr(config, "resolve_program", lambda name: f"/bin/{name}")
    monkeypatch.setattr(cli.os, "execvp", lambda file, argv: calls.append(list(argv)))

    cli.main(["-v", "cursor-agent", "--model", "sonnet", "--help"])
    assert calls and calls[0][0] == "systemd-run"
    assert calls[0][-4:] == ["/bin/cursor-agent", "--model", "sonnet", "--help"]


def test_main_custom_harness_reports_broken_config_cleanly(
    cfg_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("ATM_HARNESS_COMMANDS", "bad/cmd")
    assert cli.main(["cursor-agent"]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "atm:" in err and "harness.commands" in err
