"""编译工具链运行时自适应优化（按硬件规格 + 当下实时负载动态计算环境变量）。

过去把 `NODE_OPTIONS` / `CARGO_BUILD_JOBS` / `MAVEN_OPTS` 写死在 `~/.bashrc` 里只能一刀切：
48G 工作站空闲时开 8 并发很顺畅，但同一台机器已经开了 4 个重会话或跑着本地推理（`MemAvailable`
只剩 10G）时，新开的 AI 会话照旧按 48G 满血起编译，立刻把整机内存拖穿。

本模块在 `atm <cli>` 启动、tmux 投递（`pick` / `resume` / `restore` / 侧栏恢复）以及
`eval "$(atm env)"` 时读取本机硬件与当下实时状态（`MemAvailable`、`atm-ai.slice` 活跃会话数、
会话 `MemoryMax`、全局 memory PSI、是否启用纯内存 `zram0`），计算出安全的并发与堆上限：

- 仅在用户未显式设置对应参数时补全；`NODE_OPTIONS` / `MAVEN_OPTS` / `GRADLE_OPTS` 追加合并，
  保留用户已有标志。
- 刻意不全局锁死 `OMP_NUM_THREADS` / `OPENBLAS_NUM_THREADS`，避免误伤 PyTorch / OpenCV /
  本地推理与媒体栈。
- 分层约束：本模块只依赖 Python 标准库与 `.dispatch` / `.sys_tune` 只读探测，**绝不** import
  `tmux.py`。
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import dispatch
from .i18n import _

_GIB = 1 << 30
_MIB = 1 << 20
_DEFAULT_FALLBACK_TOTAL_BYTES = 8 * _GIB

# 识别用户已在复合标志环境变量中显式指定过的堆 / 并发上限，绝不覆盖。
_NODE_MAX_OLD_SPACE_RE = re.compile(r"(?:^|\s)--max-old-space-size(?:=|\s|$)")
_JVM_XMX_RE = re.compile(r"(?:^|\s)-Xmx\S+")
_GRADLE_WORKERS_RE = re.compile(r"(?:^|\s)-Dorg\.gradle\.workers\.max=")


class ToolchainMode(StrEnum):
    AUTO = "auto"
    CONSERVATIVE = "conservative"
    OFF = "off"


@dataclass(frozen=True, slots=True)
class SystemLoad:
    """一次运行时负载快照。全部字段均可在测试中构造，零隐藏全局状态。"""

    total_bytes: int
    available_bytes: int
    cpu_count: int
    active_sessions: int
    slice_used_bytes: int
    memory_psi_avg10: float
    session_max_bytes: int | None
    pure_zram: bool


@dataclass(frozen=True, slots=True)
class ToolchainPlan:
    """计算完成的工具链环境变量方案（可注入进程、可拼 shell 命令行、可转 JSON/人类说明）。"""

    mode: ToolchainMode
    load: SystemLoad
    effective_budget_mib: int
    parallel_jobs: int
    env: tuple[tuple[str, str], ...]
    skipped: tuple[tuple[str, str], ...]
    reasons: tuple[str, ...]

    def to_json(self) -> dict:
        return {
            "mode": self.mode.value,
            "load": {
                "totalBytes": self.load.total_bytes,
                "availableBytes": self.load.available_bytes,
                "cpuCount": self.load.cpu_count,
                "activeSessions": self.load.active_sessions,
                "sliceUsedBytes": self.load.slice_used_bytes,
                "memoryPsiAvg10": round(self.load.memory_psi_avg10, 2),
                "sessionMaxBytes": self.load.session_max_bytes,
                "pureZram": self.load.pure_zram,
            },
            "effectiveBudgetMib": self.effective_budget_mib,
            "parallelJobs": self.parallel_jobs,
            "env": dict(self.env),
            "skipped": dict(self.skipped),
            "reasons": list(self.reasons),
        }


def _round_step(value: float, step: int) -> int:
    return max(step, round(value / step) * step)


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def read_memory_psi_avg10(path: Path | None = None) -> float:
    """读取 `/proc/pressure/memory` 的 `some avg10`，不可读时返回 0.0。"""
    target = path or Path("/proc/pressure/memory")
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return 0.0
    for line in text.splitlines():
        if not line.startswith("some "):
            continue
        for token in line.split():
            if token.startswith("avg10="):
                try:
                    return float(token.split("=", 1)[1])
                except ValueError:
                    return 0.0
    return 0.0


def _read_meminfo_bytes(path: Path | None = None) -> tuple[int, int]:
    """返回 `(MemTotal, MemAvailable)`（字节）。读不到时给出保守回退。"""
    target = path or Path("/proc/meminfo")
    total_kib: int | None = None
    avail_kib: int | None = None
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total_kib = int(parts[1])
            elif line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    avail_kib = int(parts[1])
    except OSError:
        pass
    total = total_kib * 1024 if total_kib else _DEFAULT_FALLBACK_TOTAL_BYTES
    avail = avail_kib * 1024 if avail_kib is not None else total // 2
    return total, avail


def _is_pure_zram(swaps_path: Path | None = None) -> bool:
    """判断系统是否启用了纯内存 zram 且无任何磁盘 swap。"""
    target = swaps_path or Path("/proc/swaps")
    has_zram = False
    has_disk = False
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines[1:]:
        parts = line.split()
        if not parts:
            continue
        if parts[0].startswith("/dev/zram"):
            has_zram = True
        else:
            has_disk = True
    return has_zram and not has_disk


def probe_load(
    *,
    slice_name: str = dispatch.DEFAULT_SLICE,
    session_max_bytes: int | None = None,
    meminfo_path: Path | None = None,
    psi_path: Path | None = None,
    swaps_path: Path | None = None,
    cgroup_root: Path | None = None,
) -> SystemLoad:
    """采集当前系统的硬件与实时运行负载快照。读不到的系统文件全部安全降级。"""
    total, avail = _read_meminfo_bytes(meminfo_path)
    cpus = max(1, os.cpu_count() or 4)
    scopes = dispatch.scope_pressure(slice_name, root=cgroup_root)
    active = len(scopes)
    slice_used = sum(s.current for s in scopes)
    psi = read_memory_psi_avg10(psi_path)
    pure_zram = _is_pure_zram(swaps_path)
    return SystemLoad(
        total_bytes=total,
        available_bytes=avail,
        cpu_count=cpus,
        active_sessions=active,
        slice_used_bytes=slice_used,
        memory_psi_avg10=psi,
        session_max_bytes=session_max_bytes,
        pure_zram=pure_zram,
    )


def compute_plan(
    load: SystemLoad,
    *,
    mode: ToolchainMode = ToolchainMode.AUTO,
    base_env: Mapping[str, str] | None = None,
) -> ToolchainPlan:
    """纯函数：根据负载快照、策略模式与调用方已有环境变量，计算工具链参数方案。"""
    existing = os.environ if base_env is None else base_env
    if mode is ToolchainMode.OFF:
        return ToolchainPlan(
            mode=mode,
            load=load,
            effective_budget_mib=0,
            parallel_jobs=0,
            env=(),
            skipped=(),
            reasons=(_("toolchain.mode=off：已关闭工具链环境变量自适应注入"),),
        )

    avail_mib = max(512, load.available_bytes // _MIB)
    reasons: list[str] = []

    # 1) 实时可用内存份额：纯 zram 略宽松（冷页可在 RAM 内压缩），存在内存 PSI 压力时主动收紧
    base_ratio = 0.75 if load.pure_zram else 0.70
    if load.memory_psi_avg10 >= 10.0:
        base_ratio *= 0.65
        reasons.append(
            _("当前全局 memory PSI avg10={psi:.1f}% ≥ 10%，主动收缩单会话编译内存预算").format(
                psi=load.memory_psi_avg10
            )
        )
    elif load.pure_zram:
        reasons.append(_("已启用纯内存 zram0（无磁盘 swap），按宽松安全系数计算"))

    concurrency_divisor = 1.0 + 0.35 * max(0, load.active_sessions)
    live_share_mib = int((avail_mib * base_ratio) / concurrency_divisor)
    if load.active_sessions > 0:
        reasons.append(
            _("当前 {n} 个活跃 AI 会话在跑，按并发会话数摊薄实时可用内存与 CPU 份额").format(
                n=load.active_sessions
            )
        )

    # 2) 不超过单会话 MemoryMax 的 70%，防止单个构建进程直接撞爆所属 cgroup scope
    budget_mib = live_share_mib
    if load.session_max_bytes is not None and load.session_max_bytes > 0:
        session_cap_mib = int((load.session_max_bytes // _MIB) * 0.70)
        if session_cap_mib < budget_mib:
            budget_mib = session_cap_mib
            reasons.append(
                _("受单会话 MemoryMax（{max_gib:.1f} GiB）约束，预算封顶至 {cap} MiB").format(
                    max_gib=load.session_max_bytes / _GIB,
                    cap=session_cap_mib,
                )
            )

    budget_mib = max(1024, budget_mib)

    # 3) 实时并行作业数：取硬件上限、内存支撑度（每编译 worker 约 1 GiB）与活跃会话 CPU 份额的最小值
    cpus = max(1, load.cpu_count)
    hw_jobs = _clamp(cpus // 2, 1, 8)
    mem_jobs = max(1, budget_mib // 1024)
    cpu_share = max(1, int(cpus / max(2.0, 1.5 + 0.75 * max(0, load.active_sessions))))
    parallel_jobs = max(1, min(hw_jobs, mem_jobs, cpu_share))

    if mode is ToolchainMode.CONSERVATIVE:
        budget_mib = max(1024, int(budget_mib * 0.50))
        parallel_jobs = max(1, parallel_jobs // 2)
        reasons.append(_("conservative 模式：在实时预算基础上进一步保守收紧"))

    node_mb = _clamp(_round_step(budget_mib * 0.70, 256), 1024, 6144)
    jvm_mb = _clamp(_round_step(budget_mib * 0.25, 128), 512, 2048)
    gomaxprocs = _clamp(max(parallel_jobs, min(2, cpus)), 1, min(cpus, 8))
    uv_builds = _clamp(parallel_jobs if parallel_jobs <= 2 else (parallel_jobs + 1) // 2, 1, 4)
    uv_installs = _clamp(uv_builds * 2, 2, 8)

    env_out: list[tuple[str, str]] = []
    skipped_out: list[tuple[str, str]] = []

    # NODE_OPTIONS：追加合并，不覆盖显式 --max-old-space-size
    raw_node = existing.get("NODE_OPTIONS", "").strip()
    if raw_node and _NODE_MAX_OLD_SPACE_RE.search(raw_node):
        skipped_out.append(("NODE_OPTIONS", _("已显式设置 --max-old-space-size")))
    else:
        flag = f"--max-old-space-size={node_mb}"
        env_out.append(("NODE_OPTIONS", f"{raw_node} {flag}".strip()))

    # 标量并发变量：用户显式设置了就完全保留
    scalar_targets = (
        ("CARGO_BUILD_JOBS", str(parallel_jobs)),
        ("RAYON_NUM_THREADS", str(parallel_jobs)),
        ("UV_CONCURRENT_BUILDS", str(uv_builds)),
        ("UV_CONCURRENT_INSTALLS", str(uv_installs)),
        ("GOMAXPROCS", str(gomaxprocs)),
        ("CMAKE_BUILD_PARALLEL_LEVEL", str(parallel_jobs)),
    )
    for key, val in scalar_targets:
        if existing.get(key, "").strip():
            skipped_out.append((key, _("沿用环境已有值 {val}").format(val=existing[key].strip())))
        else:
            env_out.append((key, val))

    # MAVEN_OPTS：追加 -Xmx，不覆盖已有 -Xmx
    raw_mvn = existing.get("MAVEN_OPTS", "").strip()
    if raw_mvn and _JVM_XMX_RE.search(raw_mvn):
        skipped_out.append(("MAVEN_OPTS", _("已显式设置 -Xmx")))
    else:
        env_out.append(("MAVEN_OPTS", f"{raw_mvn} -Xmx{jvm_mb}m".strip()))

    # GRADLE_OPTS：分别检查 -Xmx 与 workers.max，缺哪个补哪个
    raw_gradle = existing.get("GRADLE_OPTS", "").strip()
    gradle_add: list[str] = []
    if not (raw_gradle and _JVM_XMX_RE.search(raw_gradle)):
        gradle_add.append(f"-Xmx{jvm_mb}m")
    if not (raw_gradle and _GRADLE_WORKERS_RE.search(raw_gradle)):
        gradle_add.append(f"-Dorg.gradle.workers.max={parallel_jobs}")
    if gradle_add:
        env_out.append(("GRADLE_OPTS", " ".join([*(raw_gradle.split()), *gradle_add])))
    else:
        skipped_out.append(("GRADLE_OPTS", _("已显式设置 -Xmx 与 workers.max")))

    return ToolchainPlan(
        mode=mode,
        load=load,
        effective_budget_mib=budget_mib,
        parallel_jobs=parallel_jobs,
        env=tuple(env_out),
        skipped=tuple(skipped_out),
        reasons=tuple(reasons),
    )


def plan_for_config(
    cfg,
    *,
    mode_override: str | None = None,
    memory: dispatch.MemoryLimit | None = None,
    base_env: Mapping[str, str] | None = None,
) -> ToolchainPlan:
    """按 atm Config + 实时系统状态生成工具链优化方案。"""
    from . import config as config_mod

    raw_mode = (mode_override or cfg.toolchain_mode).strip().lower()
    mode = ToolchainMode(raw_mode)

    session_max_bytes: int | None = None
    if memory is not None:
        session_max_bytes = config_mod.size_to_bytes(memory.max)
    elif cfg.memory_enabled:
        _, resolved_max = dispatch.resolve_session_limits(cfg.memory_high, cfg.memory_max)
        session_max_bytes = config_mod.size_to_bytes(resolved_max)

    load = probe_load(slice_name=cfg.memory_slice, session_max_bytes=session_max_bytes)
    return compute_plan(load, mode=mode, base_env=base_env)


def render_shell(plan: ToolchainPlan, *, shell: str = "bash") -> str:
    """生成可直接 `eval` / `source` 的 shell 环境变量语句。"""
    if shell in ("bash", "zsh", "sh"):
        return "\n".join(f"export {k}={shlex.quote(v)}" for k, v in plan.env)
    if shell == "fish":
        return "\n".join(f"set -gx {k} {shlex.quote(v)}" for k, v in plan.env)
    raise ValueError(_("不支持的 shell {shell!r}，可选 bash / zsh / fish").format(shell=shell))


def format_explain(plan: ToolchainPlan) -> str:
    """`atm env --explain` 的人类可读说明。"""
    ld = plan.load
    lines = [
        _("模式: {mode}").format(mode=plan.mode.value),
        _(
            "实时负载: 总内存 {total:.1f} GiB / 可用 {avail:.1f} GiB / {cpus} 核 / "
            "活跃 AI 会话 {active} 个 / memory PSI avg10={psi:.1f}%"
        ).format(
            total=ld.total_bytes / _GIB,
            avail=ld.available_bytes / _GIB,
            cpus=ld.cpu_count,
            active=ld.active_sessions,
            psi=ld.memory_psi_avg10,
        ),
    ]
    if plan.mode is not ToolchainMode.OFF:
        lines.append(
            _("有效预算: 单会话编译预算 {budget} MiB / 并行作业上限 {jobs}").format(
                budget=plan.effective_budget_mib,
                jobs=plan.parallel_jobs,
            )
        )
    for reason in plan.reasons:
        lines.append(f"  · {reason}")
    if plan.env:
        lines.append(_("\n将注入的环境变量:"))
        for k, v in plan.env:
            lines.append(f"  {k}={v}")
    if plan.skipped:
        lines.append(_("\n保留已有设置（未覆盖）:"))
        for k, why in plan.skipped:
            lines.append(f"  {k}  ({why})")
    if plan.mode is not ToolchainMode.OFF:
        lines.append(
            _(
                "\n提示: 刻意不设置 OMP_NUM_THREADS / OPENBLAS_NUM_THREADS，"
                "避免拖慢 PyTorch / OpenCV 等数值栈。"
            )
        )
    return "\n".join(lines)
