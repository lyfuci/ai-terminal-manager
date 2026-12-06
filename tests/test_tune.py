"""`atm tune`：表达式解析、scope 定位、护栏校验、systemctl 调用与 CLI 集成测试。"""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from atm import cli, config, i18n, tmux, tune

GIB = 1024**3
MIB = 1024**2


def _make_fake_scope(
    tmp_path: Path,
    *,
    unit: str = "run-r123456.scope",
    slice_name: str = "atm-ai.slice",
    pid: int = 200,
    ppid: int = 100,
    memory_current: int = 2 * GIB,
    memory_high: str = str(4 * GIB),
    memory_max: str = str(8 * GIB),
    memory_swap_max: str = str(512 * MIB),
    cpu_max: str = "max 100000",
    cpu_weight: str = "100",
    pids_max: str = "max",
    slice_high: str = str(24 * GIB),
    slice_max: str = str(31 * GIB),
) -> tuple[Path, Path, Path]:
    proc_root = tmp_path / "proc"
    cgroup_root = tmp_path / "cgroup"

    # 父进程（如 pane 里的 bash，在 tmux-spawn scope）+ 子进程（在 atm-ai.slice 下的 scope）
    parent_dir = proc_root / str(ppid)
    parent_dir.mkdir(parents=True, exist_ok=True)
    (parent_dir / "stat").write_text(f"{ppid} (bash) S 1 1 1 0\n", encoding="utf-8")
    (parent_dir / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/app.slice/tmux-spawn-1.scope\n",
        encoding="utf-8",
    )

    rel_parts = (
        "user.slice",
        "user-1000.slice",
        "user@1000.service",
        "atm.slice",
        slice_name,
        unit,
    )
    rel_cgroup = "/" + "/".join(rel_parts)
    child_dir = proc_root / str(pid)
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "stat").write_text(f"{pid} (agy) S {ppid} {ppid} 1 0\n", encoding="utf-8")
    (child_dir / "cgroup").write_text(f"0::{rel_cgroup}\n", encoding="utf-8")

    scope_dir = cgroup_root.joinpath(*rel_parts)
    scope_dir.mkdir(parents=True, exist_ok=True)
    (scope_dir / "memory.current").write_text(f"{memory_current}\n", encoding="utf-8")
    (scope_dir / "memory.high").write_text(f"{memory_high}\n", encoding="utf-8")
    (scope_dir / "memory.max").write_text(f"{memory_max}\n", encoding="utf-8")
    (scope_dir / "memory.swap.max").write_text(f"{memory_swap_max}\n", encoding="utf-8")
    (scope_dir / "cpu.max").write_text(f"{cpu_max}\n", encoding="utf-8")
    (scope_dir / "cpu.weight").write_text(f"{cpu_weight}\n", encoding="utf-8")
    (scope_dir / "pids.max").write_text(f"{pids_max}\n", encoding="utf-8")

    slice_dir = scope_dir.parent
    (slice_dir / "memory.high").write_text(f"{slice_high}\n", encoding="utf-8")
    (slice_dir / "memory.max").write_text(f"{slice_max}\n", encoding="utf-8")

    return proc_root, cgroup_root, scope_dir


# ---------------------------------------------------------------- 表达式解析


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["MemoryHigh+1G"], [("MemoryHigh", "+", "1G")]),
        (["high+2G"], [("MemoryHigh", "+", "2G")]),
        (["high", "+2G"], [("MemoryHigh", "+", "2G")]),
        (["high", "-512M"], [("MemoryHigh", "-", "512M")]),
        (["MemoryHigh=+1G"], [("MemoryHigh", "+", "1G")]),
        (["high=12G", "max=16G"], [("MemoryHigh", "=", "12G"), ("MemoryMax", "=", "16G")]),
        (["high", "12G", "max", "16G"], [("MemoryHigh", "=", "12G"), ("MemoryMax", "=", "16G")]),
        (["mem", "+2G"], [("MemoryHigh", "+", "2G"), ("MemoryMax", "+", "2G")]),
        (["mem+2G"], [("MemoryHigh", "+", "2G"), ("MemoryMax", "+", "2G")]),
        (["mem=12G/16G"], [("MemoryHigh", "=", "12G"), ("MemoryMax", "=", "16G")]),
        (["mem", "12G/infinity"], [("MemoryHigh", "=", "12G"), ("MemoryMax", "=", "infinity")]),
        (["mem", "infinity"], [("MemoryHigh", "=", "infinity"), ("MemoryMax", "=", "infinity")]),
        (["cpu-weight-10"], [("CPUWeight", "-", "10")]),
        (["cpu-weight", "+20"], [("CPUWeight", "+", "20")]),
        (["swap-max+256M"], [("MemorySwapMax", "+", "256M")]),
        (["cpu", "200%"], [("CPUQuota", "=", "200%")]),
        (["CPUQuota="], [("CPUQuota", "=", "infinity")]),
        (["tasks+128"], [("TasksMax", "+", "128")]),
    ],
)
def test_parse_expressions_supports_compact_spaced_and_compound(
    tokens: list[str], expected: list[tuple[str, str, str]]
) -> None:
    parsed = tune.parse_expressions(tokens)
    assert [(a.prop, a.op, a.raw_value) for a in parsed] == expected


@pytest.mark.parametrize(
    "bad_tokens",
    [
        [""],
        ["high"],
        ["high="],
        ["high+"],
        ["unknown+1G"],
        ["mem=12G"],
        ["mem=1G/2G/3G"],
        ["mem=/16G"],
    ],
)
def test_parse_expressions_rejects_invalid_syntax(bad_tokens: list[str]) -> None:
    with pytest.raises(tune.TuneError):
        tune.parse_expressions(bad_tokens)


def test_wire_value_uses_empty_string_for_unlimited_cpu_quota() -> None:
    """真机实测：systemd 对 CPUQuota 放开必须传空串 `CPUQuota=`，传 `infinity` 会报 invalid。"""
    assert tune.wire_value("CPUQuota", None) == ""
    assert tune.wire_value("CPUQuota", 200) == "200%"
    assert tune.wire_value("MemoryHigh", None) == "infinity"
    assert tune.wire_value("MemoryHigh", 6 * GIB) == "6G"
    assert tune.wire_value("MemoryHigh", int(1.5 * GIB)) == "1536M"
    assert tune.wire_value("MemorySwapMax", 0) == "0"
    assert tune.wire_value("TasksMax", None) == "infinity"
    # 页对齐的实时内存（如 22968K）优先按最大可读单位显示，不显示成几万 K
    assert tune.format_bytes(22968 * 1024) == "22.4M"
    assert tune.format_bytes(int(1.5 * GIB)) == "1.5G"
    assert tune.format_bytes(4 * GIB) == "4G"


# ---------------------------------------------------------------- scope 定位与读取


def test_resolve_scope_finds_self_and_pane_descendant(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(
        tmp_path, cpu_max="200000 100000", cpu_weight="50", pids_max="512"
    )
    via_self = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)
    assert via_self.unit == "run-r123456.scope"
    assert via_self.memory_current == 2 * GIB
    assert via_self.limits["MemoryHigh"] == 4 * GIB
    assert via_self.limits["MemoryMax"] == 8 * GIB
    assert via_self.limits["MemorySwapMax"] == 512 * MIB
    assert via_self.limits["CPUQuota"] == 200
    assert via_self.limits["CPUWeight"] == 50
    assert via_self.limits["TasksMax"] == 512
    assert via_self.slice_high == 24 * GIB
    assert via_self.slice_max == 31 * GIB

    # 从 pane 根 PID（在 tmux-spawn scope）也能沿着后代进程树找到 atm scope
    via_pane = tune.resolve_scope(
        pane_pid=100, pane_label="%8", proc_root=proc_root, cgroup_root=cgroup_root
    )
    assert via_pane.unit == "run-r123456.scope"


def test_resolve_scope_rejects_non_atm_scope(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path)
    # PID 100 在 tmux-spawn-1.scope，不在 atm-ai.slice 下
    with pytest.raises(tune.TuneError, match=r"atm-ai\.slice"):
        tune.resolve_scope(pid=100, proc_root=proc_root, cgroup_root=cgroup_root)


def test_resolve_scope_rejects_ambiguous_multi_scope_pane(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path, unit="run-a.scope", pid=200, ppid=100)
    _make_fake_scope(tmp_path, unit="run-b.scope", pid=201, ppid=100)
    with pytest.raises(tune.TuneError, match=r"run-a\.scope"):
        tune.resolve_scope(
            pid=999, pane_pid=100, pane_label="%8", proc_root=proc_root, cgroup_root=cgroup_root
        )
    # 若当前进程自己就在其中一个 scope 里，优先选自己所在的
    picked = tune.resolve_scope(
        pid=201, pane_pid=100, pane_label="%8", proc_root=proc_root, cgroup_root=cgroup_root
    )
    assert picked.unit == "run-b.scope"


# ---------------------------------------------------------------- 规划与护栏


def test_plan_tune_auto_lifts_memory_max_when_high_exceeds_max(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path)
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)

    plan = tune.plan_tune(scope, tune.parse_expressions(["high+6G"]))
    assert [(c.prop, c.old, c.new, c.auto) for c in plan.changes] == [
        ("MemoryHigh", 4 * GIB, 10 * GIB, False),
        ("MemoryMax", 8 * GIB, 10 * GIB, True),
    ]
    assert plan.warnings == ()

    # --no-auto-max：不自动抬高 MemoryMax，但明确告警
    plan_no_auto = tune.plan_tune(scope, tune.parse_expressions(["high+6G"]), auto_max=False)
    assert [c.prop for c in plan_no_auto.changes] == ["MemoryHigh"]
    assert any("OOM" in w for w in plan_no_auto.warnings)


def test_plan_tune_oom_guard_blocks_max_below_current_unless_forced(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path, memory_current=3 * GIB)
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)

    with pytest.raises(tune.TuneError, match="OOM"):
        tune.plan_tune(scope, tune.parse_expressions(["max=2G"]))

    forced = tune.plan_tune(scope, tune.parse_expressions(["max=2G"]), force=True)
    assert [(c.prop, c.new) for c in forced.changes] == [("MemoryMax", 2 * GIB)]


def test_plan_tune_compound_mem_handles_partial_and_full_infinity(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(
        tmp_path, memory_high=str(4 * GIB), memory_max="max"
    )
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)
    plan = tune.plan_tune(scope, tune.parse_expressions(["mem", "+2G"]))
    assert [(c.prop, c.new) for c in plan.changes] == [("MemoryHigh", 6 * GIB)]

    proc2, cg2, _ = _make_fake_scope(tmp_path / "both_inf", memory_high="max", memory_max="max")
    scope_inf = tune.resolve_scope(pid=200, proc_root=proc2, cgroup_root=cg2)
    with pytest.raises(tune.TuneError, match="infinity"):
        tune.plan_tune(scope_inf, tune.parse_expressions(["mem", "+2G"]))


def test_plan_tune_warns_when_exceeding_outer_slice_or_leaving_max_capped(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(
        tmp_path, slice_high=str(24 * GIB), slice_max=str(31 * GIB)
    )
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)

    big = tune.plan_tune(scope, tune.parse_expressions(["mem=28G/32G"]))
    assert any("atm-ai.slice" in w for w in big.warnings)

    uncap_high = tune.plan_tune(scope, tune.parse_expressions(["high", "infinity"]))
    assert any("MemoryMax" in w for w in uncap_high.warnings)


def test_plan_tune_validates_bounds_and_cpu_weight_default(tmp_path: Path) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path, cpu_weight="40")
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)

    # 减到负数要报错并展示计算出的负值
    with pytest.raises(tune.TuneError, match="-6G"):
        tune.plan_tune(scope, tune.parse_expressions(["high", "-10G"]))

    # swap 允许设为 0
    zero_swap = tune.plan_tune(scope, tune.parse_expressions(["swap=0"]))
    assert zero_swap.changes[0].new == 0

    # CPUWeight 不支持 infinity，支持 default -> 100
    with pytest.raises(tune.TuneError, match=r"1\.\.10000"):
        tune.plan_tune(scope, tune.parse_expressions(["cpu-weight", "infinity"]))
    reset_w = tune.plan_tune(scope, tune.parse_expressions(["cpu-weight", "default"]))
    assert reset_w.changes[0].new == 100


# ---------------------------------------------------------------- apply 与 CLI 端到端


def test_apply_invokes_systemctl_and_reads_back_updated_cgroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_root, cgroup_root, scope_dir = _make_fake_scope(tmp_path)
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)
    plan = tune.plan_tune(scope, tune.parse_expressions(["mem+2G", "cpu=off"]))

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        (scope_dir / "memory.high").write_text(f"{6 * GIB}\n", encoding="utf-8")
        (scope_dir / "memory.max").write_text(f"{10 * GIB}\n", encoding="utf-8")
        (scope_dir / "cpu.max").write_text("max 100000\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(tune.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(tune.subprocess, "run", fake_run)

    after = tune.apply(plan)
    assert calls == [
        [
            "systemctl",
            "--user",
            "set-property",
            "run-r123456.scope",
            "MemoryHigh=6G",
            "MemoryMax=10G",
            "CPUQuota=",
        ]
    ]
    assert after.limits["MemoryHigh"] == 6 * GIB
    assert after.limits["MemoryMax"] == 10 * GIB
    assert after.limits["CPUQuota"] is None


def test_cli_tune_handles_negative_deltas_dry_run_inspect_and_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path)
    scope = tune.resolve_scope(pid=200, proc_root=proc_root, cgroup_root=cgroup_root)
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "cfg.toml"))
    monkeypatch.setattr(cli, "_resolve_tune_scope", lambda pane_id, slice_name: scope)

    # 1. 无参数：查看模式（文本 + JSON）
    assert cli.main(["tune"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "run-r123456.scope" in out and "MemoryHigh" in out

    assert cli.main(["tune", "--json"]) == cli.EXIT_OK
    info = json.loads(capsys.readouterr().out)
    assert info["unit"] == "run-r123456.scope"
    assert info["limits"]["MemoryHigh"]["value"] == 4 * GIB

    # 2. 负增量 `-1G` 后接 `--pane %8` 也能正确解析，不被 argparse 误判为短选项
    assert cli.main(["tune", "high", "-1G", "--pane", "%8", "--dry-run", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["dryRun"] is True
    assert payload["changes"][0]["property"] == "MemoryHigh"
    assert payload["changes"][0]["new"] == 3 * GIB
    assert payload["command"] == [
        "systemctl",
        "--user",
        "set-property",
        "run-r123456.scope",
        "MemoryHigh=3G",
    ]

    # 3. 未知 `--bogus` 依然交给 argparse 报参数错（不会被负增量保护吞掉）
    with pytest.raises(SystemExit) as exc:
        cli.main(["tune", "--bogus", "high", "-1G"])
    assert exc.value.code == 2


def test_cli_tune_pane_lookup_uses_tmux_panes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proc_root, cgroup_root, _ = _make_fake_scope(tmp_path)
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "cfg.toml"))
    fake_pane = tmux.Pane(
        id="%8",
        session="main",
        window_index=0,
        window_name="w",
        pane_index=1,
        current_command="agy",
        current_path="/p",
        active=True,
        in_mode=False,
        window_active=True,
        width=80,
        height=24,
        title="",
        pid=100,
    )
    monkeypatch.setattr(tmux, "list_panes", lambda: (fake_pane,))
    monkeypatch.setattr(tune, "_PROC_ROOT", proc_root)
    monkeypatch.setattr(tune, "_CGROUP_ROOT", cgroup_root)

    assert cli.main(["tune", "--pane", "%8", "-n", "MemoryHigh+1G"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "4G → 5G" in out

    assert cli.main(["tune", "--pane", "%999"]) == cli.EXIT_ERROR
    assert "%999" in capsys.readouterr().err


@pytest.mark.parametrize("lang", ["zh", "en", "ja"])
def test_cli_tune_help_formats_in_every_language(
    lang: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`%%` 转义不能错，三种语言的 `atm tune --help` 都必须正常渲染。"""
    monkeypatch.setenv("ATM_LANG", lang)
    i18n.reset_lang()
    try:
        with pytest.raises(SystemExit) as exc:
            cli.main(["tune", "--help"])
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "200%" in out and "%8" in out
    finally:
        i18n.reset_lang()


def test_tune_module_does_not_import_tmux() -> None:
    """硬规则：低层模块 `tune.py` 不依赖 `tmux.py`。"""
    source = Path(tune.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module)
            imports.update(alias.name for alias in node.names)
    assert "tmux" not in imports
    assert "tune" in config.RESERVED_SUBCOMMANDS
