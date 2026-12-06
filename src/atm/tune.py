"""运行中会话的实时资源热调（`atm tune`）：定位当前会话的 systemd scope 并用 `set-property` 修改。

职责边界：
- 绝不 import `tmux.py`（与 `health.py` / `titles.py` 一致）：跨格子 `--pane %N` 由调用方把 pane PID
  传进来，本模块只读 `/proc` 与 `/sys/fs/cgroup` 并调 `systemctl set-property`。
- 只修改挂在 atm 配置 slice（默认 `atm-ai.slice`）下的 `*.scope` 单元，绝不碰外层系统 / tmux 单元。
- 变更仅对当前运行中的 scope 生效，不修改 `~/.config/atm/config.toml`（持久配置归 `atm config`）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from . import dispatch, health
from .i18n import _

_PROC_ROOT = Path("/proc")
_CGROUP_ROOT = Path("/sys/fs/cgroup")

_UNLIMITED_TOKENS = frozenset({"infinity", "inf", "max", "off", "unlimited"})
_DEFAULT_TOKENS = frozenset({"default", "reset"})
_COMPOUND_MEM_ALIASES = frozenset({"mem", "memory"})

_BYTE_UNITS: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}
_BYTES_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>[kmgt]?i?b?)?$", re.IGNORECASE)
_PERCENT_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)%?$")
_INT_RE = re.compile(r"^(?P<num>\d+)$")


class TuneError(RuntimeError):
    """参数解析、scope 定位、安全校验或 `systemctl set-property` 执行失败。"""


class PropKind(StrEnum):
    BYTES = "bytes"
    PERCENT = "percent"
    INT = "int"


@dataclass(frozen=True, slots=True)
class PropSpec:
    name: str
    kind: PropKind
    cgroup_file: str
    aliases: tuple[str, ...]
    allow_unlimited: bool = True
    allow_zero: bool = False
    min_value: int = 1
    max_value: int | None = None
    # systemd 对 CPUQuota 放开上限必须传空串 `CPUQuota=`，传 `infinity` 会报 invalid（真机实测）。
    unlimited_wire: str = "infinity"
    default_value: int | None = None


PROPS: tuple[PropSpec, ...] = (
    PropSpec(
        name="MemoryHigh",
        kind=PropKind.BYTES,
        cgroup_file="memory.high",
        aliases=("memoryhigh", "memory-high", "memory_high", "high"),
    ),
    PropSpec(
        name="MemoryMax",
        kind=PropKind.BYTES,
        cgroup_file="memory.max",
        aliases=("memorymax", "memory-max", "memory_max", "max"),
    ),
    PropSpec(
        name="MemorySwapMax",
        kind=PropKind.BYTES,
        cgroup_file="memory.swap.max",
        aliases=(
            "memoryswapmax",
            "memory-swap-max",
            "memory_swap_max",
            "swap-max",
            "swap_max",
            "swap",
        ),
        allow_zero=True,
        min_value=0,
    ),
    PropSpec(
        name="CPUQuota",
        kind=PropKind.PERCENT,
        cgroup_file="cpu.max",
        aliases=("cpuquota", "cpu-quota", "cpu_quota", "cpu"),
        unlimited_wire="",
    ),
    PropSpec(
        name="CPUWeight",
        kind=PropKind.INT,
        cgroup_file="cpu.weight",
        aliases=("cpuweight", "cpu_weight", "cpu-weight"),
        allow_unlimited=False,
        min_value=1,
        max_value=10000,
        default_value=100,
    ),
    PropSpec(
        name="TasksMax",
        kind=PropKind.INT,
        cgroup_file="pids.max",
        aliases=("tasksmax", "tasks-max", "tasks_max", "tasks"),
    ),
)

PROP_BY_NAME: Mapping[str, PropSpec] = MappingProxyType({spec.name: spec for spec in PROPS})
_ALIAS_TO_PROP: dict[str, str] = {alias: spec.name for spec in PROPS for alias in spec.aliases}
# 紧凑写法（如 `cpu-weight-10`、`MemoryHigh+1G`）按最长别名优先前缀匹配，避免被 `cpu` 误截。
_SORTED_ALIASES: tuple[str, ...] = tuple(
    sorted((*_ALIAS_TO_PROP, *_COMPOUND_MEM_ALIASES), key=len, reverse=True)
)


@dataclass(frozen=True, slots=True)
class Adjustment:
    """解析出的一条待执行属性调整。"""

    prop: str  # canonical systemd 属性名，如 "MemoryHigh"
    op: str  # "=" | "+" | "-"
    raw_value: str
    # 由 `mem +2G` / `mem -1G` 展开而来：若其中一项本身为 infinity，保持不限而不报错。
    from_compound: bool = False


@dataclass(frozen=True, slots=True)
class ScopeInfo:
    """目标会话 scope 的实时 cgroup 快照。"""

    unit: str
    slice_name: str
    cgroup_dir: Path
    memory_current: int | None
    limits: Mapping[str, int | None]
    slice_high: int | None = None
    slice_max: int | None = None


@dataclass(frozen=True, slots=True)
class PropChange:
    """单条属性变更计划。"""

    prop: str
    old: int | None
    new: int | None
    wire_value: str
    auto: bool = False  # MemoryMax 因 MemoryHigh 超过它而被自动同步抬高


@dataclass(frozen=True, slots=True)
class TunePlan:
    """一次 `atm tune` 的完整变更计划（纯数据，可 dry-run 或真正执行）。"""

    scope: ScopeInfo
    changes: tuple[PropChange, ...]
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------- 表达式解析


def parse_expressions(tokens: Sequence[str]) -> tuple[Adjustment, ...]:
    """解析命令行表达式序列。

    支持：
      - 连写：`MemoryHigh+1G`、`high+2G`、`cpu-weight-10`、`high=12G`、`mem+2G`、`mem=12G/16G`
      - 空格：`high +1G`、`high -512M`、`high 12G`、`mem +2G`、`high infinity`
      - 组合：一次传多条，按顺序生效（如 `high=12G max=16G`）
    """
    out: list[Adjustment] = []
    i = 0
    total = len(tokens)
    while i < total:
        raw = tokens[i].strip()
        if not raw:
            raise TuneError(_("空的属性表达式"))

        if "=" in raw:
            lhs, _sep, rhs = raw.partition("=")
            key = _resolve_alias(lhs.strip())
            if key is None:
                raise TuneError(_unknown_prop_msg(lhs.strip() or raw))
            rhs = rhs.strip()
            if not rhs:
                if key == "CPUQuota":
                    out.append(Adjustment(prop="CPUQuota", op="=", raw_value="infinity"))
                    i += 1
                    continue
                raise TuneError(_("缺少数值：{token}").format(token=raw))
            op, val = _split_op_value(rhs)
            out.extend(_expand_adjustment(key, op, val, raw))
            i += 1
            continue

        exact = _resolve_alias(raw)
        if exact is not None:
            if i + 1 >= total:
                raise TuneError(
                    _("缺少数值：{token} 后需要跟目标值或增减量（如 {token} +1G）").format(
                        token=raw
                    )
                )
            nxt = tokens[i + 1].strip()
            if not nxt:
                raise TuneError(_("缺少数值：{token}").format(token=raw))
            op, val = _split_op_value(nxt)
            out.extend(_expand_adjustment(exact, op, val, f"{raw} {nxt}"))
            i += 2
            continue

        compact = _match_compact_delta(raw)
        if compact is not None:
            key, op, val = compact
            if not val:
                raise TuneError(_("缺少数值：{token}").format(token=raw))
            out.extend(_expand_adjustment(key, op, val, raw))
            i += 1
            continue

        raise TuneError(_unknown_prop_msg(raw))

    return tuple(out)


def _resolve_alias(name: str) -> str | None:
    low = name.lower()
    if low in _COMPOUND_MEM_ALIASES:
        return "mem"
    return _ALIAS_TO_PROP.get(low)


def _match_compact_delta(token: str) -> tuple[str, str, str] | None:
    low = token.lower()
    for alias in _SORTED_ALIASES:
        if low.startswith(alias) and len(token) > len(alias) and token[len(alias)] in ("+", "-"):
            key = "mem" if alias in _COMPOUND_MEM_ALIASES else _ALIAS_TO_PROP[alias]
            return key, token[len(alias)], token[len(alias) + 1 :].strip()
    return None


def _split_op_value(raw: str) -> tuple[str, str]:
    if raw[0] in ("+", "-"):
        return raw[0], raw[1:].strip()
    return "=", raw


def _expand_adjustment(key: str, op: str, val: str, raw: str) -> list[Adjustment]:
    if not val:
        raise TuneError(_("缺少数值：{token}").format(token=raw))
    if key != "mem":
        return [Adjustment(prop=key, op=op, raw_value=val)]
    if op in ("+", "-"):
        return [
            Adjustment(prop="MemoryHigh", op=op, raw_value=val, from_compound=True),
            Adjustment(prop="MemoryMax", op=op, raw_value=val, from_compound=True),
        ]
    low = val.lower()
    if low in _UNLIMITED_TOKENS:
        return [
            Adjustment(prop="MemoryHigh", op="=", raw_value="infinity"),
            Adjustment(prop="MemoryMax", op="=", raw_value="infinity"),
        ]
    if "/" in val:
        high_val, _sep, max_val = val.partition("/")
        high_val, max_val = high_val.strip(), max_val.strip()
        if not high_val or not max_val or "/" in max_val:
            raise TuneError(
                _("mem 格式不对：{raw}（请写成 mem=12G/16G 或 mem +2G）").format(raw=raw)
            )
        return [
            Adjustment(prop="MemoryHigh", op="=", raw_value=high_val),
            Adjustment(prop="MemoryMax", op="=", raw_value=max_val),
        ]
    raise TuneError(
        _("mem 设绝对值请写成 mem=12G/16G（软/硬上限），或分别用 high / max；相对增减用 mem +2G")
    )


def _unknown_prop_msg(token: str) -> str:
    return _(
        "不认识的属性或写法：{token}（支持 high / max / mem / swap / cpu / cpu-weight / tasks）"
    ).format(token=token)


# ---------------------------------------------------------------- 数值解析与格式化


def parse_bytes(raw: str) -> int:
    """把 `2G` / `512M` / `1.5GiB` / 裸字节数 转成精确字节整数。"""
    match = _BYTES_RE.match(raw.strip())
    if match is None:
        raise TuneError(_("内存大小格式不对：{raw}（如 1G、512M、2.5G）").format(raw=raw))
    unit = (match.group("unit") or "").lower()
    factor = _BYTE_UNITS.get(unit)
    if factor is None:
        raise TuneError(_("内存大小格式不对：{raw}（如 1G、512M、2.5G）").format(raw=raw))
    num = float(match.group("num"))
    return round(num * factor)


def parse_percent(raw: str) -> int:
    """把 `200%` / `50` 解析为正整数百分比。"""
    match = _PERCENT_RE.match(raw.strip())
    if match is None:
        raise TuneError(_("CPU 配额格式不对：{raw}（如 200%、50% 或 infinity）").format(raw=raw))
    return round(float(match.group("num")))


def parse_int(raw: str) -> int:
    match = _INT_RE.match(raw.strip())
    if match is None:
        raise TuneError(_("需要正整数：{raw}").format(raw=raw))
    return int(match.group("num"))


def format_bytes(value: int | None) -> str:
    if value is None:
        return "infinity"
    if value == 0:
        return "0"
    for suffix, unit in (("T", 1024**4), ("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if value >= unit:
            if value % unit == 0:
                return f"{value // unit}{suffix}"
            return f"{value / unit:.1f}{suffix}"
    return f"{value}B"


def format_bytes_wire(value: int | None) -> str:
    """给 `systemctl set-property` 传的无损字节字面值。"""
    if value is None:
        return "infinity"
    if value == 0:
        return "0"
    for suffix, unit in (("T", 1024**4), ("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if value % unit == 0:
            return f"{value // unit}{suffix}"
    return str(value)


def format_value(prop: str, value: int | None) -> str:
    spec = PROP_BY_NAME[prop]
    if value is None:
        return "infinity"
    if spec.kind is PropKind.BYTES:
        return format_bytes(value)
    if spec.kind is PropKind.PERCENT:
        return f"{value}%"
    return str(value)


def wire_value(prop: str, value: int | None) -> str:
    spec = PROP_BY_NAME[prop]
    if value is None:
        return spec.unlimited_wire
    if spec.kind is PropKind.BYTES:
        return format_bytes_wire(value)
    if spec.kind is PropKind.PERCENT:
        return f"{value}%"
    return str(value)


# ---------------------------------------------------------------- scope 定位与读取


def _scope_from_cgroup_path(
    cgroup_rel: str, slice_name: str, cgroup_root: Path
) -> tuple[str, Path] | None:
    """若 `cgroup_rel` 位于 `slice_name` 下某个 `.scope` 内，返回 `(unit, scope_dir)`。"""
    parts = [p for p in cgroup_rel.split("/") if p]
    slice_parts = dispatch.slice_path_parts(slice_name)
    if not slice_parts or len(parts) <= len(slice_parts):
        return None
    n = len(slice_parts)
    for idx in range(len(parts) - n):
        if tuple(parts[idx : idx + n]) != slice_parts:
            continue
        unit = parts[idx + n]
        if not unit.endswith(".scope"):
            return None
        scope_dir = cgroup_root.joinpath(*parts[: idx + n + 1])
        if scope_dir.is_dir():
            return unit, scope_dir
    return None


def read_scope_info(unit: str, slice_name: str, scope_dir: Path) -> ScopeInfo:
    """从 cgroup v2 目录读取 scope 实时内存与各项限额。"""
    limits: dict[str, int | None] = {}
    for spec in PROPS:
        val = _read_cgroup_prop(scope_dir / spec.cgroup_file, spec.kind)
        if val is None and not spec.allow_unlimited and spec.default_value is not None:
            val = spec.default_value
        limits[spec.name] = val
    parent = scope_dir.parent
    return ScopeInfo(
        unit=unit,
        slice_name=slice_name,
        cgroup_dir=scope_dir,
        memory_current=_read_cgroup_int(scope_dir / "memory.current"),
        limits=MappingProxyType(limits),
        slice_high=_read_cgroup_int(parent / "memory.high"),
        slice_max=_read_cgroup_int(parent / "memory.max"),
    )


def resolve_scope(
    *,
    slice_name: str = dispatch.DEFAULT_SLICE,
    pid: int | None = None,
    pane_pid: int | None = None,
    pane_label: str | None = None,
    proc_root: Path | None = None,
    cgroup_root: Path | None = None,
) -> ScopeInfo:
    """定位目标会话的 atm scope。

    - 未传 `pane_pid`：先查当前进程（`/proc/<pid>/cgroup`），命中直接返回。
    - 传了 `pane_pid`（`--pane %N` 或 `$TMUX_PANE` 兜底）：扫描该 pane 进程树下挂在 `slice_name`
      里的 `*.scope`。
    """
    base_proc = _PROC_ROOT if proc_root is None else proc_root
    base_cgroup = _CGROUP_ROOT if cgroup_root is None else cgroup_root
    self_pid = os.getpid() if pid is None else pid
    self_match: tuple[str, Path] | None = None
    if pane_pid is None:
        cg = health.cgroup_of(self_pid, proc_root=base_proc)
        if cg:
            self_match = _scope_from_cgroup_path(cg, slice_name, base_cgroup)
            if self_match is not None:
                return read_scope_info(self_match[0], slice_name, self_match[1])
        raise TuneError(
            _(
                "当前会话不在 {slice_name} 的 atm 内存闸门内（直接裸启动的 CLI 不受单会话限额约束）"
            ).format(slice_name=slice_name)
        )

    table = health.process_table(base_proc)
    found: dict[str, Path] = {}
    for candidate_pid in health.descendants(table, pane_pid):
        cg = health.cgroup_of(candidate_pid, proc_root=base_proc)
        if not cg:
            continue
        hit = _scope_from_cgroup_path(cg, slice_name, base_cgroup)
        if hit is not None:
            found.setdefault(hit[0], hit[1])
            if candidate_pid == self_pid:
                self_match = hit

    if not found:
        if pane_label:
            raise TuneError(
                _(
                    "pane {pane} 里没有运行在 {slice_name} 下的 atm 会话"
                    "（原生启动的 CLI 不受单会话限额约束）"
                ).format(pane=pane_label, slice_name=slice_name)
            )
        raise TuneError(
            _(
                "当前会话不在 {slice_name} 的 atm 内存闸门内（直接裸启动的 CLI 不受单会话限额约束）"
            ).format(slice_name=slice_name)
        )

    if len(found) == 1:
        unit, scope_dir = next(iter(found.items()))
        return read_scope_info(unit, slice_name, scope_dir)

    if self_match is not None and self_match[0] in found:
        return read_scope_info(self_match[0], slice_name, self_match[1])

    units = ", ".join(sorted(found))
    raise TuneError(
        _("该格子下同时有多个 atm scope（{units}），请进入目标会话内再执行").format(units=units)
    )


def _read_cgroup_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return None if raw == "max" else int(raw) if raw.isdigit() else None


def _read_cgroup_prop(path: Path, kind: PropKind) -> int | None:
    if kind is not PropKind.PERCENT:
        return _read_cgroup_int(path)
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    parts = raw.split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    if not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    quota, period = int(parts[0]), int(parts[1])
    if period <= 0:
        return None
    return max(1, round(quota * 100 / period))


# ---------------------------------------------------------------- 变更规划与执行


def plan_tune(
    scope: ScopeInfo,
    adjustments: Sequence[Adjustment],
    *,
    auto_max: bool = True,
    force: bool = False,
) -> TunePlan:
    """纯函数：按当前 scope 状态和用户表达式生成变更计划与护栏校验。"""
    if not adjustments:
        return TunePlan(scope=scope, changes=())

    working: dict[str, int | None] = dict(scope.limits)
    explicit_props: set[str] = set()
    touched_order: list[str] = []

    i = 0
    while i < len(adjustments):
        adj = adjustments[i]
        # `mem +2G` / `mem -1G` 会连续生成两条 from_compound 调整：一起看两者是否全为 infinity。
        if (
            adj.from_compound
            and adj.prop == "MemoryHigh"
            and i + 1 < len(adjustments)
            and adjustments[i + 1].from_compound
            and adjustments[i + 1].prop == "MemoryMax"
            and adjustments[i + 1].op == adj.op
        ):
            high_cur = working.get("MemoryHigh")
            max_cur = working.get("MemoryMax")
            if high_cur is None and max_cur is None:
                raise TuneError(
                    _(
                        "当前 MemoryHigh 和 MemoryMax 均未设上限（infinity），无法做相对增减；"
                        "请直接指定绝对值（如 mem=12G/16G）"
                    )
                )
            for item in (adj, adjustments[i + 1]):
                if working.get(item.prop) is None:
                    continue
                working[item.prop] = _apply_one(item, working.get(item.prop))
                explicit_props.add(item.prop)
                if item.prop not in touched_order:
                    touched_order.append(item.prop)
            i += 2
            continue

        working[adj.prop] = _apply_one(adj, working.get(adj.prop))
        explicit_props.add(adj.prop)
        if adj.prop not in touched_order:
            touched_order.append(adj.prop)
        i += 1

    warnings: list[str] = []
    auto_lifted_max = False
    new_high = working.get("MemoryHigh")
    new_max = working.get("MemoryMax")

    if "MemoryHigh" in explicit_props and "MemoryMax" not in explicit_props:
        if new_high is not None and new_max is not None and new_high > new_max:
            if auto_max:
                working["MemoryMax"] = new_high
                new_max = new_high
                auto_lifted_max = True
                if "MemoryMax" not in touched_order:
                    touched_order.append("MemoryMax")
            else:
                warnings.append(
                    _(
                        "MemoryHigh（{high}）高于当前 MemoryMax（{max}），"
                        "实际会在 {max} 直接触发 OOM"
                    ).format(high=format_bytes(new_high), max=format_bytes(new_max))
                )
        elif new_high is None and new_max is not None:
            warnings.append(
                _(
                    "MemoryHigh 已放开，但 MemoryMax 仍为 {max}；"
                    "如需一并放开请用 `atm tune mem infinity`"
                ).format(max=format_bytes(new_max))
            )
    elif (
        "MemoryHigh" in explicit_props
        and "MemoryMax" in explicit_props
        and new_high is not None
        and new_max is not None
        and new_high > new_max
    ):
        warnings.append(
            _("MemoryHigh（{high}）高于 MemoryMax（{max}），软上限不会先于硬上限触发").format(
                high=format_bytes(new_high), max=format_bytes(new_max)
            )
        )

    # OOM 护栏：禁止把 MemoryMax 调到当前已用内存以下（除非显式 --force）。
    if (
        "MemoryMax" in touched_order
        and new_max is not None
        and scope.memory_current is not None
        and new_max < scope.memory_current
        and not force
    ):
        raise TuneError(
            _(
                "拒绝将 MemoryMax 设为 {new}（低于当前已用内存 {cur}，会立即触发 OOM 杀掉会话）；"
                "若确需强制执行请加 --force"
            ).format(new=format_bytes(new_max), cur=format_bytes(scope.memory_current))
        )

    # 外层 slice 总量提醒
    exceeds_slice_high = (
        "MemoryHigh" in touched_order
        and new_high is not None
        and scope.slice_high is not None
        and new_high > scope.slice_high
    )
    exceeds_slice_max = (
        "MemoryMax" in touched_order
        and new_max is not None
        and scope.slice_max is not None
        and new_max > scope.slice_max
    )
    if exceeds_slice_high or exceeds_slice_max:
        warnings.append(
            _(
                "外层 {slice_name} 当前上限为 High={sh} / Max={sm}，实际仍受总量约束"
                "（可用 `atm config memory.slice-high / memory.slice-max` 调整）"
            ).format(
                slice_name=scope.slice_name,
                sh=format_bytes(scope.slice_high),
                sm=format_bytes(scope.slice_max),
            )
        )

    changes = tuple(
        PropChange(
            prop=prop,
            old=scope.limits.get(prop),
            new=working.get(prop),
            wire_value=wire_value(prop, working.get(prop)),
            auto=(prop == "MemoryMax" and auto_lifted_max),
        )
        for prop in touched_order
    )
    return TunePlan(scope=scope, changes=changes, warnings=tuple(warnings))


def _apply_one(adj: Adjustment, current: int | None) -> int | None:
    spec = PROP_BY_NAME[adj.prop]
    low = adj.raw_value.lower()

    if adj.op == "=":
        if low in _UNLIMITED_TOKENS:
            if not spec.allow_unlimited:
                if spec.default_value is not None:
                    raise TuneError(
                        _("{prop} 不支持 {raw}；范围 {lo}..{hi}（默认 {default}）").format(
                            prop=spec.name,
                            raw=adj.raw_value,
                            lo=spec.min_value,
                            hi=spec.max_value,
                            default=spec.default_value,
                        )
                    )
                raise TuneError(_("{prop} 不支持设为不限").format(prop=spec.name))
            return None
        if low in _DEFAULT_TOKENS and spec.default_value is not None:
            return spec.default_value
        target = _parse_typed(spec, adj.raw_value)
        _validate_bounds(spec, target)
        return target

    if current is None:
        raise TuneError(
            _(
                "当前 {prop} 未设上限（infinity），无法做相对增减；"
                "请直接指定绝对值（如 {alias}=...）"
            ).format(prop=spec.name, alias=spec.aliases[-1])
        )
    delta = _parse_typed(spec, adj.raw_value)
    if delta <= 0:
        raise TuneError(_("相对增减量必须大于 0：{raw}").format(raw=adj.raw_value))
    target = current + delta if adj.op == "+" else current - delta
    _validate_bounds(spec, target)
    return target


def _parse_typed(spec: PropSpec, raw: str) -> int:
    if spec.kind is PropKind.BYTES:
        return parse_bytes(raw)
    if spec.kind is PropKind.PERCENT:
        return parse_percent(raw)
    return parse_int(raw)


def _validate_bounds(spec: PropSpec, value: int) -> None:
    if value < spec.min_value:
        if spec.allow_zero:
            raise TuneError(_("{prop} 不能小于 0").format(prop=spec.name))
        shown = (
            f"-{format_value(spec.name, -value)}" if value < 0 else format_value(spec.name, value)
        )
        raise TuneError(_("{prop} 必须大于 0（计算结果：{val}）").format(prop=spec.name, val=shown))
    if spec.max_value is not None and value > spec.max_value:
        raise TuneError(
            _("{prop} 不能超过 {hi}（计算结果：{val}）").format(
                prop=spec.name, hi=spec.max_value, val=value
            )
        )


def systemctl_command(plan: TunePlan, *, user: bool = True) -> list[str]:
    assignments = [f"{change.prop}={change.wire_value}" for change in plan.changes]
    return [
        "systemctl",
        *(["--user"] if user else []),
        "set-property",
        plan.scope.unit,
        *assignments,
    ]


def apply(
    plan: TunePlan,
    *,
    user: bool = True,
    _settle_attempts: int = 10,
    _settle_delay: float = 0.02,
) -> ScopeInfo:
    """调用 `systemctl set-property` 落盘到运行中的 scope，并回读实时 cgroup 值确认。"""
    if not plan.changes:
        return plan.scope
    if shutil.which("systemctl") is None:
        raise TuneError(_("找不到 systemctl，无法热调会话资源上限"))
    cmd = systemctl_command(plan, user=user)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TuneError(_("执行 systemctl 失败：{exc}").format(exc=exc)) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise TuneError(_("systemctl set-property 失败：{detail}").format(detail=detail))
    # 像 `CPUQuota=` 放开上限时，systemd 会异步卸载 cpu 控制器（约 10~30ms 后移除 cpu.max）；
    # 命中即刻返回（零等待），未落稳时短等重试再回读。
    after = read_scope_info(plan.scope.unit, plan.scope.slice_name, plan.scope.cgroup_dir)
    for _attempt in range(_settle_attempts):
        if all(after.limits.get(c.prop) == c.new for c in plan.changes):
            return after
        if _settle_delay > 0:
            time.sleep(_settle_delay)
        after = read_scope_info(plan.scope.unit, plan.scope.slice_name, plan.scope.cgroup_dir)
    return after


# ---------------------------------------------------------------- 展示与 JSON


def describe_scope(scope: ScopeInfo) -> str:
    cur = format_bytes(scope.memory_current) if scope.memory_current is not None else "?"
    lines = [
        _("会话 scope：{unit}（{slice_name}）").format(
            unit=scope.unit, slice_name=scope.slice_name
        ),
        _("当前已用内存：{cur}").format(cur=cur),
    ]
    for spec in PROPS:
        val = format_value(spec.name, scope.limits.get(spec.name))
        lines.append(f"  {spec.name:<15} {val}  ({spec.aliases[-1]})")
    if scope.slice_high is not None or scope.slice_max is not None:
        lines.append(
            _("外层总量 {slice_name}：High={sh} / Max={sm}").format(
                slice_name=scope.slice_name,
                sh=format_bytes(scope.slice_high),
                sm=format_bytes(scope.slice_max),
            )
        )
    return "\n".join(lines)


def describe_plan(
    plan: TunePlan,
    *,
    after: ScopeInfo | None = None,
    dry_run: bool = False,
    user: bool = True,
) -> str:
    prefix = _("[试运行] ") if dry_run else ""
    lines = [
        f"{prefix}{plan.scope.unit} ({plan.scope.slice_name})",
    ]
    for change in plan.changes:
        old_str = format_value(change.prop, change.old)
        effective = after.limits.get(change.prop) if after is not None else change.new
        new_str = format_value(change.prop, effective)
        note = _("（随软上限同步抬高）") if change.auto else ""
        lines.append(f"  {change.prop:<15} {old_str} → {new_str}{note}")
    cur = (after or plan.scope).memory_current
    if cur is not None:
        lines.append(_("  当前已用内存：{cur}").format(cur=format_bytes(cur)))
    if dry_run:
        lines.append("  $ " + " ".join(systemctl_command(plan, user=user)))
    for warning in plan.warnings:
        lines.append(_("提示：{warning}").format(warning=warning))
    return "\n".join(lines)


def scope_to_json(scope: ScopeInfo) -> dict[str, object]:
    return {
        "unit": scope.unit,
        "slice": scope.slice_name,
        "cgroupDir": str(scope.cgroup_dir),
        "memoryCurrentBytes": scope.memory_current,
        "limits": {
            spec.name: {
                "value": scope.limits.get(spec.name),
                "display": format_value(spec.name, scope.limits.get(spec.name)),
            }
            for spec in PROPS
        },
        "sliceLimits": {
            "MemoryHigh": scope.slice_high,
            "MemoryMax": scope.slice_max,
        },
    }


def plan_to_json(
    plan: TunePlan,
    *,
    after: ScopeInfo | None = None,
    dry_run: bool = False,
    user: bool = True,
) -> dict[str, object]:
    return {
        "unit": plan.scope.unit,
        "slice": plan.scope.slice_name,
        "dryRun": dry_run,
        "command": systemctl_command(plan, user=user),
        "changes": [
            {
                "property": c.prop,
                "old": c.old,
                "new": after.limits.get(c.prop) if after is not None else c.new,
                "wire": c.wire_value,
                "auto": c.auto,
            }
            for c in plan.changes
        ],
        "warnings": list(plan.warnings),
        "scope": scope_to_json(after or plan.scope),
    }
