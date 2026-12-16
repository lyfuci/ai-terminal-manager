"""工具链动态自适应优化（src/atm/toolchain.py）的验收测试。"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from atm import toolchain
from atm.toolchain import SystemLoad, ToolchainMode

GIB = 1 << 30


def _env_dict(plan: toolchain.ToolchainPlan) -> dict[str, str]:
    return dict(plan.env)


def test_48g_idle_workstation_matches_generous_profile() -> None:
    load = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=38 * GIB,
        cpu_count=16,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )
    plan = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env={})
    env = _env_dict(plan)

    assert env["NODE_OPTIONS"] == "--max-old-space-size=6144"
    assert env["CARGO_BUILD_JOBS"] == "8"
    assert env["RAYON_NUM_THREADS"] == "8"
    assert env["GOMAXPROCS"] == "8"
    assert env["CMAKE_BUILD_PARALLEL_LEVEL"] == "8"
    assert env["UV_CONCURRENT_BUILDS"] == "4"
    assert env["UV_CONCURRENT_INSTALLS"] == "8"
    assert env["MAVEN_OPTS"] == "-Xmx2048m"
    assert env["GRADLE_OPTS"] == "-Xmx2048m -Dorg.gradle.workers.max=8"
    # 刻意不全局锁死 BLAS/OpenMP，防止拖慢 PyTorch / OpenCV
    assert "OMP_NUM_THREADS" not in env
    assert "OPENBLAS_NUM_THREADS" not in env


def test_12g_idle_laptop_matches_compact_profile() -> None:
    load = SystemLoad(
        total_bytes=12 * GIB,
        available_bytes=8 * GIB,
        cpu_count=8,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=4 * GIB,
        pure_zram=False,
    )
    plan = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env={})
    env = _env_dict(plan)

    assert env["NODE_OPTIONS"] == "--max-old-space-size=2048"
    assert env["CARGO_BUILD_JOBS"] == "2"
    assert env["RAYON_NUM_THREADS"] == "2"
    assert env["UV_CONCURRENT_BUILDS"] == "2"
    assert env["UV_CONCURRENT_INSTALLS"] == "4"
    assert env["MAVEN_OPTS"] == "-Xmx768m"
    assert "-Xmx768m" in env["GRADLE_OPTS"]
    assert "-Dorg.gradle.workers.max=2" in env["GRADLE_OPTS"]


def test_live_load_tightens_same_machine_when_busy_or_under_psi() -> None:
    idle = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=38 * GIB,
        cpu_count=16,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )
    busy = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=10 * GIB,
        cpu_count=16,
        active_sessions=4,
        slice_used_bytes=20 * GIB,
        memory_psi_avg10=2.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )
    stressed = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=10 * GIB,
        cpu_count=16,
        active_sessions=4,
        slice_used_bytes=20 * GIB,
        memory_psi_avg10=25.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )

    p_idle = toolchain.compute_plan(idle, mode=ToolchainMode.AUTO, base_env={})
    p_busy = toolchain.compute_plan(busy, mode=ToolchainMode.AUTO, base_env={})
    p_stress = toolchain.compute_plan(stressed, mode=ToolchainMode.AUTO, base_env={})

    assert p_busy.effective_budget_mib < p_idle.effective_budget_mib
    assert p_busy.parallel_jobs < p_idle.parallel_jobs
    assert p_stress.effective_budget_mib < p_busy.effective_budget_mib
    assert p_stress.parallel_jobs <= p_busy.parallel_jobs
    assert int(_env_dict(p_busy)["CARGO_BUILD_JOBS"]) < int(_env_dict(p_idle)["CARGO_BUILD_JOBS"])


def test_conservative_mode_and_off_mode() -> None:
    load = SystemLoad(
        total_bytes=32 * GIB,
        available_bytes=24 * GIB,
        cpu_count=16,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=11 * GIB,
        pure_zram=False,
    )
    auto_plan = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env={})
    cons_plan = toolchain.compute_plan(load, mode=ToolchainMode.CONSERVATIVE, base_env={})
    off_plan = toolchain.compute_plan(load, mode=ToolchainMode.OFF, base_env={})

    assert cons_plan.effective_budget_mib < auto_plan.effective_budget_mib
    assert cons_plan.parallel_jobs < auto_plan.parallel_jobs
    assert off_plan.env == ()
    assert off_plan.skipped == ()


def test_preserves_user_overrides_and_merges_flags_nondestructively() -> None:
    load = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=38 * GIB,
        cpu_count=16,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )
    base_env = {
        "NODE_OPTIONS": "--enable-source-maps",
        "CARGO_BUILD_JOBS": "3",
        "MAVEN_OPTS": "-Dfile.encoding=UTF-8",
        "GRADLE_OPTS": "-Xmx4g",
    }
    plan = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env=base_env)
    env = _env_dict(plan)
    skipped = dict(plan.skipped)

    # 追加但不抹掉用户已有参数
    assert env["NODE_OPTIONS"] == "--enable-source-maps --max-old-space-size=6144"
    assert env["MAVEN_OPTS"] == "-Dfile.encoding=UTF-8 -Xmx2048m"
    # GRADLE_OPTS 已有 -Xmx，只补 workers.max，绝不覆盖用户的 -Xmx4g
    assert env["GRADLE_OPTS"] == "-Xmx4g -Dorg.gradle.workers.max=8"
    # 用户显式设过的标量变量完全跳过
    assert "CARGO_BUILD_JOBS" not in env
    assert "CARGO_BUILD_JOBS" in skipped

    # 若用户 NODE_OPTIONS 和 MAVEN_OPTS 都显式设了堆上限，也应完整跳过
    base_env2 = {
        "NODE_OPTIONS": "--max-old-space-size=8192 --trace-warnings",
        "MAVEN_OPTS": "-Xmx3g",
        "GRADLE_OPTS": "-Xmx3g -Dorg.gradle.workers.max=2",
    }
    plan2 = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env=base_env2)
    env2 = _env_dict(plan2)
    skipped2 = dict(plan2.skipped)
    assert "NODE_OPTIONS" not in env2 and "NODE_OPTIONS" in skipped2
    assert "MAVEN_OPTS" not in env2 and "MAVEN_OPTS" in skipped2
    assert "GRADLE_OPTS" not in env2 and "GRADLE_OPTS" in skipped2


def test_render_shell_for_posix_and_fish() -> None:
    load = SystemLoad(
        total_bytes=16 * GIB,
        available_bytes=12 * GIB,
        cpu_count=8,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=6 * GIB,
        pure_zram=False,
    )
    plan = toolchain.compute_plan(load, mode=ToolchainMode.AUTO, base_env={})

    bash_out = toolchain.render_shell(plan, shell="bash")
    for line in bash_out.splitlines():
        assert line.startswith("export ")
        tokens = shlex.split(line)
        assert tokens[0] == "export" and "=" in tokens[1]

    fish_out = toolchain.render_shell(plan, shell="fish")
    for line in fish_out.splitlines():
        assert line.startswith("set -gx ")
        tokens = shlex.split(line)
        assert tokens[:2] == ["set", "-gx"] and len(tokens) == 4

    with pytest.raises(ValueError):
        toolchain.render_shell(plan, shell="csh")


def test_cli_env_bash_fish_explain_json_and_modes(tmp_path: Path, monkeypatch, capsys) -> None:
    import json

    from atm import cli, config

    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    for key in config.KEYS:
        monkeypatch.delenv(config.env_var_for(key), raising=False)
    for var in (
        "NODE_OPTIONS",
        "CARGO_BUILD_JOBS",
        "RAYON_NUM_THREADS",
        "UV_CONCURRENT_BUILDS",
        "UV_CONCURRENT_INSTALLS",
        "GOMAXPROCS",
        "CMAKE_BUILD_PARALLEL_LEVEL",
        "MAVEN_OPTS",
        "GRADLE_OPTS",
    ):
        monkeypatch.delenv(var, raising=False)

    fake_load = SystemLoad(
        total_bytes=48 * GIB,
        available_bytes=38 * GIB,
        cpu_count=16,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=17 * GIB,
        pure_zram=True,
    )
    monkeypatch.setattr(toolchain, "probe_load", lambda **_kw: fake_load)

    assert cli.main(["env"]) == cli.EXIT_OK
    out_bash = capsys.readouterr().out
    assert "export NODE_OPTIONS=--max-old-space-size=6144" in out_bash
    assert "export CARGO_BUILD_JOBS=8" in out_bash
    assert "export GRADLE_OPTS='-Xmx2048m -Dorg.gradle.workers.max=8'" in out_bash

    assert cli.main(["env", "--shell", "fish"]) == cli.EXIT_OK
    out_fish = capsys.readouterr().out
    assert "set -gx NODE_OPTIONS --max-old-space-size=6144" in out_fish
    assert "set -gx GRADLE_OPTS '-Xmx2048m -Dorg.gradle.workers.max=8'" in out_fish

    assert cli.main(["env", "--explain"]) == cli.EXIT_OK
    out_explain = capsys.readouterr().out
    assert "6144" in out_explain and "OMP_NUM_THREADS" in out_explain

    assert cli.main(["env", "--mode", "conservative", "--json"]) == cli.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "conservative"
    assert data["parallelJobs"] == 4

    assert cli.main(["env", "--mode", "off"]) == cli.EXIT_OK
    assert capsys.readouterr().out == ""


def test_cmd_launch_injects_toolchain_env_and_restores_on_mock_exec(
    tmp_path: Path, monkeypatch
) -> None:
    import argparse
    import os

    from atm import cli, config, dispatch

    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("CARGO_BUILD_JOBS", raising=False)
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: False)
    monkeypatch.setattr(config, "resolve_program", lambda name: f"/bin/{name}")
    fake_load = SystemLoad(
        total_bytes=16 * GIB,
        available_bytes=12 * GIB,
        cpu_count=8,
        active_sessions=0,
        slice_used_bytes=0,
        memory_psi_avg10=0.0,
        session_max_bytes=6 * GIB,
        pure_zram=False,
    )
    monkeypatch.setattr(toolchain, "probe_load", lambda **_kw: fake_load)

    seen_env: dict[str, str | None] = {}

    def fake_execvp(_file: str, _argv: list[str]) -> None:
        seen_env["CARGO_BUILD_JOBS"] = os.environ.get("CARGO_BUILD_JOBS")
        seen_env["NODE_OPTIONS"] = os.environ.get("NODE_OPTIONS")

    monkeypatch.setattr(cli.os, "execvp", fake_execvp)
    cli._cmd_launch(argparse.Namespace(program="claude", args=["--version"]))
    assert seen_env["CARGO_BUILD_JOBS"] is not None
    assert (
        seen_env["NODE_OPTIONS"] is not None and "--max-old-space-size=" in seen_env["NODE_OPTIONS"]
    )
    # 测试中 mock execvp 返回后环境必须恢复，不污染后续测试
    assert os.environ.get("CARGO_BUILD_JOBS") is None
    assert os.environ.get("NODE_OPTIONS") is None

    # toolchain.mode=off 时绝不注入
    config.save(config.set_value(config.Config(), "toolchain.mode", "off"))
    seen_env.clear()
    cli._cmd_launch(argparse.Namespace(program="claude", args=["--version"]))
    assert seen_env["CARGO_BUILD_JOBS"] is None
    assert seen_env["NODE_OPTIONS"] is None


def test_resume_command_shell_line_quotes_env_and_restore_calls_env_factory() -> None:
    from datetime import UTC, datetime

    from atm import dispatch, restore
    from atm.model import SessionEntry, Source

    entry = SessionEntry(
        id="sess-1",
        title="t",
        source=Source.CLAUDE,
        cwd="/tmp",
        git_branch="main",
        updated_at=datetime(2026, 12, 16, tzinfo=UTC),
        path="/tmp/s.jsonl",
        size_bytes=10,
    )
    env = (("CARGO_BUILD_JOBS", "4"), ("GRADLE_OPTS", "-Xmx1024m -Dorg.gradle.workers.max=4"))
    plain = dispatch.resume_command(entry, memory=None, env=env).shell_line()
    assert (
        " env CARGO_BUILD_JOBS=4 'GRADLE_OPTS=-Xmx1024m -Dorg.gradle.workers.max=4' claude "
        in plain
    )

    gated = dispatch.resume_command(
        entry, memory=dispatch.MemoryLimit(high="infinity", max="6G", swap_max="0"), env=env
    ).shell_line()
    assert "systemd-run" in gated
    assert gated.index("systemd-run") < gated.index(" env ") < gated.index(" claude ")

    # restore.execute 对每个待恢复项动态调用 env_factory
    seen_envs: list[tuple[tuple[str, str], ...]] = []
    calls = 0

    def factory() -> tuple[tuple[str, str], ...]:
        nonlocal calls
        calls += 1
        return (("CARGO_BUILD_JOBS", str(5 - calls)),)

    orig_dispatch = restore.dispatch

    def fake_dispatch(_entry, _target, *, focus=False, memory=None, env=()):
        seen_envs.append(env)

    restore.dispatch = fake_dispatch  # type: ignore[assignment]
    try:
        saved = restore.SavedPane(
            target="main:1.1",
            session="main",
            window="1",
            pane="1",
            title="t",
            cwd="/tmp",
            source=Source.CLAUDE,
            session_id="sess-1",
        )
        items = (
            restore.Item(saved=saved, pane_id="%1", entry=entry, state="ready"),
            restore.Item(saved=saved, pane_id="%2", entry=entry, state="ready"),
        )
        restore.execute(items, env_factory=factory)
    finally:
        restore.dispatch = orig_dispatch  # type: ignore[assignment]

    assert seen_envs == [(("CARGO_BUILD_JOBS", "4"),), (("CARGO_BUILD_JOBS", "3"),)]


def test_toolchain_module_does_not_import_tmux() -> None:
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "atm" / "toolchain.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(
                alias.name != "tmux" and not alias.name.endswith(".tmux") for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tmux"
            assert all(alias.name != "tmux" for alias in node.names)
