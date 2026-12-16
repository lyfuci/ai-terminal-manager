"""`atm sys-tune` 系统层防卡死治理（zram0 + earlyoom + sysctl）与回滚的验收测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from atm import config, harnesses, sys_tune
from atm.sys_tune import HostSnapshot, PsiMetrics, SwapDevice

KIB = 1
MIB = 1024
GIB = 1024 * 1024


def _snapshot(
    *,
    mem_total_gib: int = 48,
    mem_avail_gib: int = 36,
    is_wsl: bool = True,
    swaps: tuple[SwapDevice, ...] = (),
    earlyoom_bin: str | None = "/usr/bin/earlyoom",
    earlyoom_version: str | None = "earlyoom v1.7",
    earlyoom_supports_ignore: bool = False,
    earlyoom_active: bool | None = False,
    pkg_manager: str | None = "apt-get",
    wslconfig_swap: str | None = "0",
) -> HostSnapshot:
    return HostSnapshot(
        is_linux=True,
        is_wsl=is_wsl,
        mem_total_kib=mem_total_gib * GIB,
        mem_available_kib=mem_avail_gib * GIB,
        swaps=swaps,
        zram_available=True,
        systemd_pid1=True,
        earlyoom_bin=earlyoom_bin,
        earlyoom_version=earlyoom_version,
        earlyoom_supports_ignore=earlyoom_supports_ignore,
        earlyoom_active=earlyoom_active,
        earlyoom_args=None,
        pkg_manager=pkg_manager,
        memory_psi=PsiMetrics(0.1, 0.2, 0.3, 0.0, 0.0, 0.0),
        io_psi=PsiMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        root_disk_used_pct=42,
        swappiness=60,
        wslconfig_path=Path("/mnt/c/Users/alice/.wslconfig") if is_wsl else None,
        wslconfig_swap=wslconfig_swap,
        wslconfig_memory=f"{mem_total_gib}GB" if is_wsl else None,
    )


def test_plan_scales_zram_earlyoom_and_min_free_for_12g_and_48g() -> None:
    snap12 = _snapshot(mem_total_gib=12, mem_avail_gib=8, earlyoom_supports_ignore=False)
    plan12 = sys_tune.build_plan(snap12, config.Config())
    assert plan12.zram_gib == 6
    assert plan12.earlyoom_term_kib == int(12 * GIB * 6 // 100)  # ~737 MiB > 700 MiB
    assert plan12.earlyoom_kill_kib == int(12 * GIB * 3 // 100)  # ~368 MiB > 350 MiB
    assert plan12.min_free_kib == 131072
    # earlyoom 1.7 自动回退为 --avoid
    assert plan12.earlyoom_protect_flag == "--avoid"
    assert "--avoid " in plan12.earlyoom_args
    assert "--ignore " not in plan12.earlyoom_args

    snap48 = _snapshot(
        mem_total_gib=48,
        mem_avail_gib=36,
        earlyoom_version="earlyoom v1.8.2",
        earlyoom_supports_ignore=True,
    )
    plan48 = sys_tune.build_plan(snap48, config.Config())
    assert plan48.zram_gib == 16
    assert plan48.earlyoom_term_kib == 2 * GIB  # 封顶 2 GiB
    assert plan48.earlyoom_kill_kib == 1 * GIB  # 封顶 1 GiB
    assert plan48.min_free_kib == 262144
    # earlyoom 1.8+ 使用 --ignore
    assert plan48.earlyoom_protect_flag == "--ignore"
    assert "--ignore " in plan48.earlyoom_args


def test_earlyoom_protect_includes_all_builtin_and_custom_harnesses_and_extra() -> None:
    cfg = config.Config(
        harness_commands="cursor-agent,aider",
        sys_tune_protect="my-proxy,local-llm",
    )
    plan = sys_tune.build_plan(_snapshot(earlyoom_supports_ignore=True), cfg)

    # 所有内置 AI CLI 均被保护
    for prog in harnesses.LAUNCH_PROGRAMS:
        assert prog in plan.protected_patterns
    # 用户自定义 harness + sys-tune.protect 也被保护
    assert "cursor-agent" in plan.protected_patterns
    assert "aider" in plan.protected_patterns
    assert "my-proxy" in plan.protected_patterns
    assert "local-llm" in plan.protected_patterns
    # 绝不硬编码任何与底座/AI 无关的第三方服务名
    for unrelated in ("unrelated-daemon", "custom-proxy", "local-db"):
        assert unrelated not in plan.protected_patterns
    # --prefer 刻意不包含 python3
    assert "python3" not in plan.prefer_patterns
    assert "chrome$" in plan.prefer_patterns
    # systemd EnvironmentFile 要求 EARLYOOM_ARGS 内正则不含引号与内部空格
    assert "'" not in plan.earlyoom_args and '"' not in plan.earlyoom_args


def test_active_zram_skips_restart_to_avoid_cold_page_swapoff_oom() -> None:
    zram_swap = SwapDevice("/dev/zram0", "partition", 16 * GIB, 4 * GIB, 100)
    snap = _snapshot(swaps=(zram_swap,))
    plan = sys_tune.build_plan(snap, config.Config())
    assert plan.restart_zram_service is False
    assert plan.swappiness == 150
    assert plan.earlyoom_swap_arg == "-s 8,4"


def test_unremovable_disk_swap_downgrades_swappiness_and_earlyoom_swap_arg() -> None:
    disk_swap = SwapDevice("/dev/sdb", "partition", 8 * GIB, 4 * GIB, -2)
    # disable_disk_swap=False 时保留磁盘 swap → 必须降级防止 earlyoom 失灵和刷盘
    snap = _snapshot(swaps=(disk_swap,), wslconfig_swap="8GB")
    plan = sys_tune.build_plan(snap, config.Config(), disable_disk_swap=False)
    assert plan.swappiness == 60
    assert plan.earlyoom_swap_arg == "-s 100,100"
    assert any("swap=0" in w for w in plan.warnings)


def test_apply_and_uninstall_lifecycle_in_fake_root_with_backup_restore(tmp_path: Path) -> None:
    root = tmp_path
    etc_default = root / "etc" / "default"
    etc_default.mkdir(parents=True)
    orig_earlyoom = etc_default / "earlyoom"
    orig_earlyoom.write_text('EARLYOOM_ARGS="-r 60"\n', encoding="utf-8")

    # 场景：earlyoom 尚未安装，先装包再重探版本，发现是 1.8 支持 --ignore
    snap = _snapshot(
        mem_total_gib=32,
        mem_avail_gib=24,
        earlyoom_bin=None,
        earlyoom_version=None,
        earlyoom_supports_ignore=False,
        pkg_manager="apt-get",
    )
    plan = sys_tune.build_plan(snap, config.Config())
    assert plan.need_install_earlyoom is True
    assert plan.install_cmd is not None and "apt-get" in plan.install_cmd[0]

    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        ran.append(list(cmd))
        if cmd[:2] == ["earlyoom", "-h"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--ignore REGEX\n--avoid REGEX\n", stderr=""
            )
        if cmd[:2] == ["earlyoom", "-v"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="earlyoom v1.8.2\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    result = sys_tune.apply_plan(plan, root=root, run_cmd=fake_run, check_swaps=lambda: ())
    assert result.ok
    assert result.installed_earlyoom is True
    # 装完后重新探测 earlyoom -h，自动切到了 --ignore
    written_earlyoom = orig_earlyoom.read_text(encoding="utf-8")
    assert sys_tune.MANAGED_MARKER in written_earlyoom
    assert "--ignore " in written_earlyoom
    # 原用户配置已完整备份
    backup_orig = etc_default / "earlyoom.atm-orig"
    assert backup_orig.exists()
    assert backup_orig.read_text(encoding="utf-8") == 'EARLYOOM_ARGS="-r 60"\n'
    # 脚本具有可执行权限且各受管文件均存在
    script_path = root / "usr" / "local" / "sbin" / "atm-zram-swap.sh"
    assert script_path.exists()
    assert (script_path.stat().st_mode & 0o111) != 0
    assert (root / "etc" / "systemd" / "system" / "atm-zram-swap.service").exists()
    assert (root / "etc" / "sysctl.d" / "99-atm-anti-thrash.conf").exists()

    # 卸载回滚：删除受管文件、恢复用户原 /etc/default/earlyoom、不强关 zram
    ran.clear()
    un = sys_tune.uninstall_sys_tune(root=root, run_cmd=fake_run)
    assert un.ok
    assert not script_path.exists()
    assert not (root / "etc" / "systemd" / "system" / "atm-zram-swap.service").exists()
    assert not (root / "etc" / "sysctl.d" / "99-atm-anti-thrash.conf").exists()
    assert orig_earlyoom.read_text(encoding="utf-8") == 'EARLYOOM_ARGS="-r 60"\n'
    assert not backup_orig.exists()
    # 默认卸载不对 atm-zram-swap.service 传 --now（防止活机 swapoff 触发 OOM）
    assert not any("--now" in cmd and "atm-zram-swap.service" in cmd for cmd in ran)


def test_probe_host_parses_proc_files_and_wslconfig(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       49152000 kB\nMemFree:        10000000 kB\nMemAvailable:   36000000 kB\n",
        encoding="utf-8",
    )
    swaps = tmp_path / "swaps"
    swaps.write_text(
        "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
        "/dev/zram0                              partition\t16777212\t1024\t\t100\n",
        encoding="utf-8",
    )
    psi_mem = tmp_path / "psi_mem"
    psi_mem.write_text(
        "some avg10=1.25 avg60=0.50 avg300=0.10 total=100\n"
        "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
        encoding="utf-8",
    )
    version = tmp_path / "version"
    version.write_text("Linux version 6.6.87.2-microsoft-standard-WSL2\n", encoding="utf-8")
    wslcfg = tmp_path / ".wslconfig"
    wslcfg.write_text("[wsl2]\nmemory=48GB\nswap=0\n", encoding="utf-8")

    snap = sys_tune.probe_host(
        meminfo_path=meminfo,
        swaps_path=swaps,
        mem_psi_path=psi_mem,
        io_psi_path=tmp_path / "missing_io_psi",
        version_path=version,
        wslconfig_path=wslcfg,
        swappiness_path=tmp_path / "missing_swappiness",
        earlyoom_default_path=tmp_path / "missing_earlyoom",
        probe_commands=False,
    )
    assert snap.is_wsl is True
    assert snap.pure_zram is True
    assert snap.zram_active is True
    assert snap.disk_swap_active is False
    assert snap.mem_total_kib == 49152000
    assert snap.memory_psi is not None and snap.memory_psi.some_avg10 == 1.25
    assert snap.wslconfig_swap == "0"
    assert snap.wslconfig_memory == "48GB"


def test_zram_aware_swap_max_auto_for_session_and_slice() -> None:
    from atm import dispatch, guard

    gib = 1 << 30
    # 非纯 zram（无 zram 或存在磁盘 swap）：auto 严格等于 0（零磁盘 IO）
    assert dispatch.resolve_session_swap_max("auto", total_bytes=48 * gib, pure_zram=False) == "0"
    assert (
        guard.resolve_slice_swap_max(
            config.Config(memory_swap_max="auto"), total_bytes=48 * gib, pure_zram=False
        )
        == "0"
    )
    # 纯内存 zram0（无磁盘 swap）：按内存放开压缩配额
    assert dispatch.resolve_session_swap_max("auto", total_bytes=12 * gib, pure_zram=True) == "1G"
    assert dispatch.resolve_session_swap_max("auto", total_bytes=48 * gib, pure_zram=True) == "4G"
    assert (
        guard.resolve_slice_swap_max(
            config.Config(memory_swap_max="auto"), total_bytes=12 * gib, pure_zram=True
        )
        == "2G"
    )
    assert (
        guard.resolve_slice_swap_max(
            config.Config(memory_swap_max="auto"), total_bytes=48 * gib, pure_zram=True
        )
        == "8G"
    )


def test_config_roundtrip_and_validation_for_new_keys(tmp_path: Path, monkeypatch) -> None:
    import pytest

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv("ATM_CONFIG", str(cfg_file))

    cfg = config.Config()
    cfg = config.set_value(cfg, "memory.swap-max", "auto")
    cfg = config.set_value(cfg, "toolchain.mode", "conservative")
    cfg = config.set_value(cfg, "sys-tune.protect", "my-proxy, local-llm, my-proxy")
    config.save(cfg, cfg_file)

    reloaded = config.load(cfg_file)
    assert reloaded.memory_swap_max == "auto"
    assert reloaded.toolchain_mode == "conservative"
    assert reloaded.sys_tune_protect == "my-proxy,local-llm"

    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "toolchain.mode", "turbo")
    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "sys-tune.protect", "bad name with space")
    with pytest.raises(config.ConfigError):
        config.set_value(cfg, "sys-tune.protect", 'bad"quote')


def test_cli_sys_tune_dry_run_status_and_sudo_reexec(tmp_path: Path, monkeypatch, capsys) -> None:
    import json

    from atm import cli

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv("ATM_CONFIG", str(cfg_file))
    config.save(config.set_value(config.Config(), "sys-tune.protect", "custom-daemon"), cfg_file)

    snap = _snapshot(mem_total_gib=32, mem_avail_gib=24, earlyoom_supports_ignore=True)
    monkeypatch.setattr(sys_tune, "probe_host", lambda **_kw: snap)

    # 1. --dry-run（无需 root）
    assert cli.main(["sys-tune", "--dry-run"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "zram0" in out and "earlyoom" in out and "/etc/sysctl.d/99-atm-anti-thrash.conf" in out

    # 2. --dry-run --json
    assert cli.main(["sys-tune", "--dry-run", "--json"]) == cli.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["dryRun"] is True
    assert "custom-daemon" in data["earlyoom"]["protected"]

    # 3. --status --json
    assert cli.main(["sys-tune", "--status", "--json"]) == cli.EXIT_OK
    st_data = json.loads(capsys.readouterr().out)
    assert st_data["memTotalKib"] == 32 * GIB

    # 4. --uninstall --dry-run --json
    assert cli.main(["sys-tune", "--uninstall", "--dry-run", "--json"]) == cli.EXIT_OK
    un_data = json.loads(capsys.readouterr().out)
    assert un_data["dryRun"] is True and un_data["uninstall"] is True

    # 5. 非交互环境无 --yes 拒绝修改
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.main(["sys-tune"]) == cli.EXIT_CANCELLED
    capsys.readouterr()

    # 6. 非 root 带 --yes 走 sudo 重入并透传用户 --config-file 与 --as-root
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        cli.shutil, "which", lambda name: "/usr/bin/sudo" if name == "sudo" else None
    )
    sudo_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kw):
        sudo_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli.main(["sys-tune", "--yes", "--protect", "extra-svc"]) == cli.EXIT_OK
    assert len(sudo_calls) == 1
    cmd = sudo_calls[0]
    assert cmd[0] == "/usr/bin/sudo"
    assert "--as-root" in cmd
    assert "--config-file" in cmd and str(cfg_file) in cmd
    assert "--protect" in cmd and "extra-svc" in cmd


def test_doctor_completion_and_layer_boundary(tmp_path: Path, monkeypatch, capsys) -> None:
    import ast
    import json

    from atm import cli, completion
    from atm import index as index_mod
    from atm.model import IndexStats, SessionIndex, Source

    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    stats = IndexStats(total=0, from_cache=0, parsed=0, skipped=0, elapsed_ms=1)
    monkeypatch.setattr(index_mod, "build", lambda use_cache=True: SessionIndex((), stats))
    monkeypatch.setattr(sys_tune, "probe_host", lambda **_kw: _snapshot())

    assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert "system" in data and "toolchain" in data
    assert data["toolchain"]["mode"] == "auto"

    assert cli.main(["doctor"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "系统防卡死" in out and "earlyoom" in out

    # completion 覆盖新子命令与选项
    parser = cli._build_parser()
    for shell in ("bash", "zsh", "fish"):
        script = completion.render(
            shell,
            parser,
            config_keys=tuple(config.KEYS),
            sources=tuple(s.value for s in Source),
        )
        assert "sys-tune" in script
        assert "env" in script
        assert "toolchain.mode" in script
        assert "sys-tune.protect" in script

    assert "env" in config.RESERVED_SUBCOMMANDS
    assert "sys-tune" in config.RESERVED_SUBCOMMANDS

    # sys_tune.py 绝不导入 tmux
    src = Path(__file__).resolve().parents[1] / "src" / "atm" / "sys_tune.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(
                alias.name != "tmux" and not alias.name.endswith(".tmux") for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "tmux"
            assert all(alias.name != "tmux" for alias in node.names)
