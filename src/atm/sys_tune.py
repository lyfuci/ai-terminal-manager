"""系统层防卡死治理（`atm sys-tune`）：自适应 zram0 + earlyoom + sysctl + WSL 巡检。

核心设计原则：
1. **显式触发、可预览、可回滚**：不塞进默认免 sudo 的 `atm install`；普通用户可先用
   `atm sys-tune --dry-run` 审核将写入的全部文件与参数，再用 `atm sys-tune`（自动提权）落地，
   随时用 `atm sys-tune --uninstall` 干净回滚并恢复原始 `/etc/default/earlyoom`。
2. **跨机 / 跨版本自适应**：
   - `zram0` 容量按 `MemTotal` 缩放（<=16G 取 50% 限 [4G, 6G]；>16G 取 33% 限 [8G, 16G]），
     启动脚本探测最优压缩算法（`zstd > lz4 > lzo-rle > lzo`），并在余量安全时关闭遗留磁盘 swap；
   - **活机重跑安全**：若 `/dev/zram0` 已激活，绝不 `restart` / `swapoff` 倒灌数 GiB 冷页；
   - `earlyoom` 按 `MemTotal` 计算绝对 KiB 阈值 `-M`（6% / 3%，
     限 `[700MiB, 2GiB]` / `[350MiB, 1GiB]`），
     自动探测 `earlyoom -h`（v1.8+ 用 `--ignore`，v1.7 自动回退 `--avoid` 防崩溃），
     保护名单自动合并核心底座 + `harnesses.py` 全部内置 AI CLI +
     `harness.commands` + `sys-tune.protect`。
3. **分层约束**：只依赖 Python 标准库与 `.harnesses`，**绝不** import `tmux.py`。
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import harnesses
from .i18n import _

MANAGED_MARKER = "# Managed by atm sys-tune"
_GIB_BYTES = 1 << 30
_MIB_KIB = 1024
_GIB_KIB = 1024 * 1024

# 系统底座进程（按 /proc/<pid>/comm 做 POSIX ERE 匹配，绝不含空格或引号）
CORE_PROTECT_PATTERNS: tuple[str, ...] = (
    "init(-.*)?",
    "systemd(-.*)?",
    "sshd",
    "tmux(:.*)?",
    "bash",
    "zsh",
    "fish",
    "dockerd",
    "containerd",
    "containerd-shim",
)

# 优先点杀的失控构建 / 测试 / 浏览器子进程：
# 故意不含 python3（保护常驻守护），仅对 chrome$/ld$/lld$ 锚定末尾防误伤 chrome-devtools/ldconfig。
DEFAULT_PREFER_PATTERNS: tuple[str, ...] = (
    "java",
    "node",
    "vite",
    "vitest",
    "esbuild",
    "mvn",
    "javac",
    "MainThread",
    "tsc",
    "webpack",
    "rollup",
    "jest",
    "gradle",
    "cc1plus",
    "rustc",
    "cargo",
    "ninja",
    "chromium",
    "chrome$",
    "ld$",
    "lld$",
)

# 受管文件路径（相对于文件系统根 `/`）
REL_ZRAM_ENV = Path("etc/default/atm-zram-swap")
REL_ZRAM_SCRIPT = Path("usr/local/sbin/atm-zram-swap.sh")
REL_ZRAM_SERVICE = Path("etc/systemd/system/atm-zram-swap.service")
REL_SYSCTL_CONF = Path("etc/sysctl.d/99-atm-anti-thrash.conf")
REL_EARLYOOM_ENV = Path("etc/default/earlyoom")
REL_EARLYOOM_ORIG = Path("etc/default/earlyoom.atm-orig")
REL_LEGACY_WSL_ZRAM_SERVICE = Path("etc/systemd/system/wsl-zram-swap.service")

# earlyoom 保护项只允许安全 POSIX ERE 字符，禁止空白和引号以免破坏 systemd EnvironmentFile
_SAFE_PROTECT_TOKEN_RE = re.compile(r"^[A-Za-z0-9._+:?^*$|()\[\]-]+$", re.ASCII)


@dataclass(frozen=True, slots=True)
class SwapDevice:
    path: str
    kind: str
    size_kib: int
    used_kib: int
    priority: int

    @property
    def is_zram(self) -> bool:
        return self.path.startswith("/dev/zram")

    def to_json(self) -> dict:
        return {
            "path": self.path,
            "kind": self.kind,
            "sizeKib": self.size_kib,
            "usedKib": self.used_kib,
            "priority": self.priority,
            "isZram": self.is_zram,
        }


@dataclass(frozen=True, slots=True)
class PsiMetrics:
    some_avg10: float
    some_avg60: float
    some_avg300: float
    full_avg10: float | None = None
    full_avg60: float | None = None
    full_avg300: float | None = None

    def to_json(self) -> dict:
        return {
            "someAvg10": round(self.some_avg10, 2),
            "someAvg60": round(self.some_avg60, 2),
            "someAvg300": round(self.some_avg300, 2),
            "fullAvg10": round(self.full_avg10, 2) if self.full_avg10 is not None else None,
        }


@dataclass(frozen=True, slots=True)
class HostSnapshot:
    is_linux: bool
    is_wsl: bool
    mem_total_kib: int
    mem_available_kib: int
    swaps: tuple[SwapDevice, ...]
    zram_available: bool
    systemd_pid1: bool
    earlyoom_bin: str | None
    earlyoom_version: str | None
    earlyoom_supports_ignore: bool
    earlyoom_active: bool | None
    earlyoom_args: str | None
    pkg_manager: str | None
    memory_psi: PsiMetrics | None
    io_psi: PsiMetrics | None
    root_disk_used_pct: int | None
    swappiness: int | None
    wslconfig_path: Path | None
    wslconfig_swap: str | None
    wslconfig_memory: str | None

    @property
    def zram_active(self) -> bool:
        return any(s.is_zram for s in self.swaps)

    @property
    def disk_swap_active(self) -> bool:
        return any(not s.is_zram for s in self.swaps)

    @property
    def pure_zram(self) -> bool:
        return self.zram_active and not self.disk_swap_active

    @property
    def mem_total_gib(self) -> int:
        return max(1, (self.mem_total_kib + _GIB_KIB // 2) // _GIB_KIB)

    def to_json(self) -> dict:
        return {
            "isLinux": self.is_linux,
            "isWsl": self.is_wsl,
            "memTotalKib": self.mem_total_kib,
            "memAvailableKib": self.mem_available_kib,
            "swaps": [s.to_json() for s in self.swaps],
            "zramActive": self.zram_active,
            "diskSwapActive": self.disk_swap_active,
            "pureZram": self.pure_zram,
            "systemdPid1": self.systemd_pid1,
            "earlyoom": {
                "installed": self.earlyoom_bin is not None,
                "version": self.earlyoom_version,
                "supportsIgnore": self.earlyoom_supports_ignore,
                "active": self.earlyoom_active,
                "args": self.earlyoom_args,
            },
            "pkgManager": self.pkg_manager,
            "memoryPsi": self.memory_psi.to_json() if self.memory_psi else None,
            "ioPsi": self.io_psi.to_json() if self.io_psi else None,
            "rootDiskUsedPct": self.root_disk_used_pct,
            "swappiness": self.swappiness,
            "wslconfig": {
                "path": str(self.wslconfig_path) if self.wslconfig_path else None,
                "swap": self.wslconfig_swap,
                "memory": self.wslconfig_memory,
            }
            if self.is_wsl
            else None,
        }


@dataclass(frozen=True, slots=True)
class ManagedFile:
    rel_path: Path
    content: str
    mode: int = 0o644

    @property
    def abs_path(self) -> Path:
        return Path("/") / self.rel_path


@dataclass(frozen=True, slots=True)
class SysTunePlan:
    snapshot: HostSnapshot
    mem_total_gib: int
    enable_zram: bool
    enable_earlyoom: bool
    enable_sysctl: bool
    zram_gib: int
    zram_bytes: int
    zram_alg: str
    disable_disk_swap: bool
    earlyoom_term_kib: int
    earlyoom_kill_kib: int
    earlyoom_swap_arg: str
    earlyoom_protect_flag: str
    earlyoom_flag_pending_install: bool
    protected_patterns: tuple[str, ...]
    prefer_patterns: tuple[str, ...]
    earlyoom_args: str
    swappiness: int
    min_free_kib: int
    need_install_earlyoom: bool
    install_cmd: tuple[str, ...] | None
    restart_zram_service: bool
    files: tuple[ManagedFile, ...]
    warnings: tuple[str, ...]

    def to_json(self) -> dict:
        return {
            "memTotalGib": self.mem_total_gib,
            "enableZram": self.enable_zram,
            "enableEarlyoom": self.enable_earlyoom,
            "enableSysctl": self.enable_sysctl,
            "zramGib": self.zram_gib,
            "zramBytes": self.zram_bytes,
            "zramAlg": self.zram_alg,
            "disableDiskSwap": self.disable_disk_swap,
            "earlyoom": {
                "termKib": self.earlyoom_term_kib,
                "killKib": self.earlyoom_kill_kib,
                "swapArg": self.earlyoom_swap_arg,
                "protectFlag": self.earlyoom_protect_flag,
                "flagPendingInstall": self.earlyoom_flag_pending_install,
                "protected": list(self.protected_patterns),
                "prefer": list(self.prefer_patterns),
                "args": self.earlyoom_args,
                "needInstall": self.need_install_earlyoom,
                "installCmd": list(self.install_cmd) if self.install_cmd else None,
            },
            "sysctl": {
                "swappiness": self.swappiness,
                "minFreeKib": self.min_free_kib,
            },
            "restartZramService": self.restart_zram_service,
            "files": [str(f.abs_path) for f in self.files],
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class ApplyResult:
    ok: bool
    installed_earlyoom: bool
    written_files: tuple[Path, ...]
    notes: tuple[str, ...]
    errors: tuple[str, ...]

    def to_json(self) -> dict:
        return {
            "ok": self.ok,
            "installedEarlyoom": self.installed_earlyoom,
            "writtenFiles": [str(p) for p in self.written_files],
            "notes": list(self.notes),
            "errors": list(self.errors),
        }


@dataclass(frozen=True, slots=True)
class UninstallResult:
    ok: bool
    removed_files: tuple[Path, ...]
    restored_files: tuple[Path, ...]
    skipped_files: tuple[Path, ...]
    notes: tuple[str, ...]
    errors: tuple[str, ...]

    def to_json(self) -> dict:
        return {
            "ok": self.ok,
            "removedFiles": [str(p) for p in self.removed_files],
            "restoredFiles": [str(p) for p in self.restored_files],
            "skippedFiles": [str(p) for p in self.skipped_files],
            "notes": list(self.notes),
            "errors": list(self.errors),
        }


def parse_protect_patterns(raw: str) -> tuple[str, ...]:
    """校验并去重逗号分隔的 extra earlyoom 保护进程名/正则片段。"""
    stripped = raw.strip()
    if not stripped:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for part in stripped.split(","):
        token = part.strip()
        if not token:
            raise ValueError(_("保护名单里不能有空项，收到 {value!r}").format(value=raw))
        if not _SAFE_PROTECT_TOKEN_RE.fullmatch(token):
            raise ValueError(
                _("保护项 {token!r} 含非法字符（禁止空白或引号，仅允许 ASCII 正则字符）").format(
                    token=token
                )
            )
        if token not in seen:
            seen.add(token)
            out.append(token)
    return tuple(out)


def parse_swaps_text(text: str) -> tuple[SwapDevice, ...]:
    devices: list[SwapDevice] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            devices.append(
                SwapDevice(
                    path=parts[0],
                    kind=parts[1],
                    size_kib=int(parts[2]),
                    used_kib=int(parts[3]),
                    priority=int(parts[4]),
                )
            )
        except ValueError:
            continue
    return tuple(devices)


def read_swaps(path: Path | None = None) -> tuple[SwapDevice, ...]:
    target = path or Path("/proc/swaps")
    try:
        return parse_swaps_text(target.read_text(encoding="utf-8"))
    except OSError:
        return ()


def is_pure_zram_active(path: Path | None = None) -> bool:
    """只读判断：当前系统是否处于纯内存 zram0 且无任何磁盘 swap 状态。"""
    swaps = read_swaps(path)
    return any(s.is_zram for s in swaps) and not any(not s.is_zram for s in swaps)


def parse_psi_text(text: str) -> PsiMetrics | None:
    some: dict[str, float] = {}
    full: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        target = some if parts[0] == "some" else full if parts[0] == "full" else None
        if target is None:
            continue
        for tok in parts[1:]:
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            if k in ("avg10", "avg60", "avg300"):
                with contextlib.suppress(ValueError):
                    target[k] = float(v)
    if "avg10" not in some:
        return None
    return PsiMetrics(
        some_avg10=some.get("avg10", 0.0),
        some_avg60=some.get("avg60", 0.0),
        some_avg300=some.get("avg300", 0.0),
        full_avg10=full.get("avg10"),
        full_avg60=full.get("avg60"),
        full_avg300=full.get("avg300"),
    )


def _read_psi(path: Path) -> PsiMetrics | None:
    try:
        return parse_psi_text(path.read_text(encoding="utf-8"))
    except OSError:
        return None


def _parse_wslconfig(path: Path) -> tuple[str | None, str | None]:
    """只读提取 `.wslconfig` 里的 `swap` 和 `memory`（忽略注释行）。"""
    swap_val: str | None = None
    mem_val: str | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None, None
    in_wsl2 = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_wsl2 = line[1:-1].strip().lower() == "wsl2"
            continue
        if not in_wsl2 or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        low = key.lower()
        if low == "swap":
            swap_val = value
        elif low == "memory":
            mem_val = value
    return swap_val, mem_val


def _find_wslconfig() -> Path | None:
    """在 WSL2 下尽量只读定位宿主机的 `.wslconfig`；找不到则返回 None。"""
    users_dir = Path("/mnt/c/Users")
    if not users_dir.is_dir():
        return None
    ignore = {"Public", "Default", "Default User", "All Users", "desktop.ini"}
    candidates: list[Path] = []
    try:
        for entry in sorted(users_dir.iterdir()):
            if entry.name in ignore or not entry.is_dir():
                continue
            cfg = entry / ".wslconfig"
            if cfg.is_file():
                candidates.append(cfg)
    except OSError:
        return None
    if len(candidates) == 1:
        return candidates[0]
    me = os.environ.get("USER", "").lower()
    for c in candidates:
        if c.parent.name.lower() == me:
            return c
    return candidates[0] if candidates else None


def _probe_earlyoom_binary(
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[str | None, str | None, bool]:
    runner = run_cmd or _default_run
    exe = shutil.which("earlyoom")
    if not exe:
        return None, None, False
    ver: str | None = None
    supports_ignore = False
    try:
        res_v = runner(["earlyoom", "-v"], capture_output=True, text=True, timeout=5, check=False)
        combined = (res_v.stdout or "") + "\n" + (res_v.stderr or "")
        for line in combined.splitlines():
            if line.strip():
                ver = line.strip()
                break
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        res_h = runner(["earlyoom", "-h"], capture_output=True, text=True, timeout=5, check=False)
        help_text = (res_h.stdout or "") + "\n" + (res_h.stderr or "")
        supports_ignore = "--ignore" in help_text
    except (OSError, subprocess.TimeoutExpired):
        pass
    return exe, ver, supports_ignore


def _default_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, **kwargs)


def _detect_pkg_manager() -> str | None:
    for mgr in ("apt-get", "dnf", "pacman"):
        if shutil.which(mgr):
            return mgr
    return None


def _read_earlyoom_args(path: Path) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("EARLYOOM_ARGS="):
                return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def probe_host(
    *,
    meminfo_path: Path | None = None,
    swaps_path: Path | None = None,
    mem_psi_path: Path | None = None,
    io_psi_path: Path | None = None,
    version_path: Path | None = None,
    swappiness_path: Path | None = None,
    wslconfig_path: Path | None = None,
    earlyoom_default_path: Path | None = None,
    probe_commands: bool = True,
) -> HostSnapshot:
    """采集系统层只读快照（供 `atm doctor` 与 `atm sys-tune` 共用）。"""
    is_linux = sys.platform.startswith("linux")
    mem_total_kib = 0
    mem_avail_kib = 0
    try:
        for line in (
            (meminfo_path or Path("/proc/meminfo")).read_text(encoding="utf-8").splitlines()
        ):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                if parts[0] == "MemTotal:":
                    mem_total_kib = int(parts[1])
                elif parts[0] == "MemAvailable:":
                    mem_avail_kib = int(parts[1])
    except OSError:
        pass
    if mem_total_kib <= 0:
        mem_total_kib = 8 * _GIB_KIB
    if mem_avail_kib <= 0:
        mem_avail_kib = mem_total_kib // 2

    swaps = read_swaps(swaps_path)
    is_wsl = False
    try:
        ver_text = (version_path or Path("/proc/version")).read_text(
            encoding="utf-8", errors="replace"
        )
        is_wsl = "microsoft" in ver_text.lower()
    except OSError:
        pass

    mem_psi = _read_psi(mem_psi_path or Path("/proc/pressure/memory"))
    io_psi = _read_psi(io_psi_path or Path("/proc/pressure/io"))

    swappiness: int | None = None
    try:
        raw_sw = (
            (swappiness_path or Path("/proc/sys/vm/swappiness")).read_text(encoding="utf-8").strip()
        )
        if raw_sw.isdigit():
            swappiness = int(raw_sw)
    except OSError:
        pass

    root_pct: int | None = None
    try:
        usage = shutil.disk_usage("/")
        if usage.total > 0:
            root_pct = round(usage.used * 100 / usage.total)
    except OSError:
        pass

    wslcfg = (
        wslconfig_path if wslconfig_path is not None else (_find_wslconfig() if is_wsl else None)
    )
    wsl_swap, wsl_mem = _parse_wslconfig(wslcfg) if wslcfg and wslcfg.is_file() else (None, None)

    earlyoom_args = _read_earlyoom_args(earlyoom_default_path or Path("/etc/default/earlyoom"))
    systemd_pid1 = Path("/run/systemd/system").is_dir()
    zram_available = (
        Path("/dev/zram0").exists()
        or Path("/sys/class/zram-control").exists()
        or shutil.which("modprobe") is not None
    )

    earlyoom_bin: str | None = None
    earlyoom_version: str | None = None
    earlyoom_supports_ignore = False
    earlyoom_active: bool | None = None
    pkg_manager: str | None = None
    if probe_commands:
        earlyoom_bin, earlyoom_version, earlyoom_supports_ignore = _probe_earlyoom_binary()
        pkg_manager = _detect_pkg_manager()
        if systemd_pid1 and shutil.which("systemctl"):
            try:
                res = _default_run(
                    ["systemctl", "is-active", "earlyoom.service"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                earlyoom_active = res.returncode == 0 and res.stdout.strip() == "active"
            except (OSError, subprocess.TimeoutExpired):
                earlyoom_active = None

    return HostSnapshot(
        is_linux=is_linux,
        is_wsl=is_wsl,
        mem_total_kib=mem_total_kib,
        mem_available_kib=mem_avail_kib,
        swaps=swaps,
        zram_available=zram_available,
        systemd_pid1=systemd_pid1,
        earlyoom_bin=earlyoom_bin,
        earlyoom_version=earlyoom_version,
        earlyoom_supports_ignore=earlyoom_supports_ignore,
        earlyoom_active=earlyoom_active,
        earlyoom_args=earlyoom_args,
        pkg_manager=pkg_manager,
        memory_psi=mem_psi,
        io_psi=io_psi,
        root_disk_used_pct=root_pct,
        swappiness=swappiness,
        wslconfig_path=wslcfg,
        wslconfig_swap=wsl_swap,
        wslconfig_memory=wsl_mem,
    )


def suggested_zram_gib(mem_total_gib: int) -> int:
    """按物理内存自适应计算 zram0 逻辑容量（GiB）。"""
    if mem_total_gib <= 16:
        return max(4, min(6, (mem_total_gib + 1) // 2))
    return max(8, min(16, (mem_total_gib + 1) // 3))


def suggested_earlyoom_kib(mem_total_kib: int) -> tuple[int, int]:
    """返回 `(term_kib, kill_kib)`：6%/3% 并钳位到 `[700MiB, 2GiB]` / `[350MiB, 1GiB]`。"""
    term = max(700 * _MIB_KIB, min(2 * _GIB_KIB, mem_total_kib * 6 // 100))
    kill = max(350 * _MIB_KIB, min(1 * _GIB_KIB, mem_total_kib * 3 // 100))
    return term, kill


def _install_cmd_for(pkg_manager: str | None) -> tuple[str, ...] | None:
    if pkg_manager == "apt-get":
        return (
            "apt-get",
            "-o",
            "DPkg::Lock::Timeout=60",
            "install",
            "-y",
            "earlyoom",
        )
    if pkg_manager == "dnf":
        return ("dnf", "install", "-y", "earlyoom")
    if pkg_manager == "pacman":
        return ("pacman", "-S", "--noconfirm", "--needed", "earlyoom")
    return None


def _compose_protected_patterns(cfg, extra_protect: Sequence[str] = ()) -> tuple[str, ...]:
    """合并核心底座 + 内置 AI CLI + 自定义 harness + config/CLI 额外保护项。"""
    ordered: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)

    for p in CORE_PROTECT_PATTERNS:
        add(p)
    for prog in harnesses.LAUNCH_PROGRAMS:
        add(prog)
    for custom in cfg.custom_harness_commands():
        add(custom)
    for cfg_extra in parse_protect_patterns(cfg.sys_tune_protect):
        add(cfg_extra)
    for cli_extra in extra_protect:
        for tok in parse_protect_patterns(cli_extra):
            add(tok)
    return tuple(ordered)


def build_earlyoom_args(
    *,
    term_kib: int,
    kill_kib: int,
    swap_arg: str,
    protect_flag: str,
    protected: Sequence[str],
    prefer: Sequence[str],
) -> str:
    protect_re = "^(" + "|".join(protected) + ")$"
    prefer_re = "^(" + "|".join(prefer) + ")"
    return (
        f"-r 3600 -M {term_kib},{kill_kib} {swap_arg} "
        f"{protect_flag} {protect_re} --prefer {prefer_re}"
    )


def _render_zram_env(
    *, mem_total_gib: int, zram_bytes: int, zram_alg: str, disable_disk_swap: bool
) -> str:
    return (
        "\n".join(
            (
                f"{MANAGED_MARKER} (auto-sized for {mem_total_gib} GiB RAM)",
                f"ZRAM_SIZE_BYTES={zram_bytes}",
                f"ZRAM_ALG={zram_alg}",
                "ZRAM_PRIO=100",
                f"DISABLE_DISK_SWAP={'1' if disable_disk_swap else '0'}",
            )
        )
        + "\n"
    )


def _render_zram_script() -> str:
    return f"""#!/usr/bin/env bash
{MANAGED_MARKER}
set -euo pipefail

[ -f /etc/default/atm-zram-swap ] && . /etc/default/atm-zram-swap

DEV=/dev/zram0
SYS=/sys/block/zram0
SIZE_BYTES="${{ZRAM_SIZE_BYTES:-6442450944}}"
ALG="${{ZRAM_ALG:-auto}}"
PRIO="${{ZRAM_PRIO:-100}}"
DISABLE_DISK_SWAP="${{DISABLE_DISK_SWAP:-1}}"

pick_alg() {{
  local avail
  avail="$(cat "${{SYS}}/comp_algorithm" 2>/dev/null || true)"
  if [ "$ALG" != "auto" ]; then
    echo "$ALG"
    return
  fi
  for cand in zstd lz4 lzo-rle lzo; do
    if echo "$avail" | grep -Eq "(^|[[:space:]])\\[?${{cand}}\\]?([[:space:]]|$)"; then
      echo "$cand"
      return
    fi
  done
  echo "lzo-rle"
}}

maybe_disable_disk_swap() {{
  [ "$DISABLE_DISK_SWAP" = "1" ] || return 0
  while read -r name _type _size used _prio; do
    [ "$name" = "Filename" ] && continue
    case "$name" in
      /dev/zram*) continue ;;
    esac
    mem_avail="$(awk '/^MemAvailable:/ {{print $2}}' /proc/meminfo)"
    if [ "$mem_avail" -gt $(( used + 1048576 )) ]; then
      echo "atm-zram-swap: swapoff ${{name}} (used=${{used}}KiB avail=${{mem_avail}}KiB)"
      swapoff "$name" || true
    else
      echo "atm-zram-swap: keep ${{name}} (low avail=${{mem_avail}}KiB; set swap=0)" >&2
    fi
  done < /proc/swaps
}}

case "${{1:-start}}" in
  start)
    if ! grep -q "^${{DEV}}[[:space:]]" /proc/swaps; then
      if [ ! -b "$DEV" ]; then
        modprobe zram num_devices=1
        if [ ! -b "$DEV" ] && [ -w /sys/class/zram-control/hot_add ]; then
          cat /sys/class/zram-control/hot_add >/dev/null
        fi
        udevadm settle --timeout=5 2>/dev/null || true
      fi
      cur_size="$(cat "${{SYS}}/disksize" 2>/dev/null || echo 0)"
      if [ "${{cur_size:-0}}" != "0" ]; then
        udevadm settle --timeout=5 2>/dev/null || true
        echo 1 > "${{SYS}}/reset"
      fi
      chosen_alg="$(pick_alg)"
      if ! grep -q "\\[${{chosen_alg}}\\]" "${{SYS}}/comp_algorithm"; then
        echo "$chosen_alg" > "${{SYS}}/comp_algorithm"
      fi
      echo "$SIZE_BYTES" > "${{SYS}}/disksize"
      mkswap -q "$DEV"
      swapon -p "$PRIO" "$DEV"
    fi
    maybe_disable_disk_swap
    ;;
  stop)
    if grep -q "^${{DEV}}[[:space:]]" /proc/swaps; then
      swapoff "$DEV"
    fi
    if [ -w "${{SYS}}/reset" ]; then
      udevadm settle --timeout=5 2>/dev/null || true
      echo 1 > "${{SYS}}/reset" 2>/dev/null || true
    fi
    ;;
  *)
    echo "Usage: $0 {{start|stop}}" >&2
    exit 2
    ;;
esac
"""


def _render_zram_service() -> str:
    return (
        "\n".join(
            (
                MANAGED_MARKER,
                "[Unit]",
                "Description=atm: adaptive in-RAM compressed swap on /dev/zram0 (zero disk IO)",
                "DefaultDependencies=no",
                "After=local-fs.target",
                "Before=swap.target earlyoom.service",
                "",
                "[Service]",
                "Type=oneshot",
                "RemainAfterExit=yes",
                "ExecStart=/usr/local/sbin/atm-zram-swap.sh start",
                "ExecStop=/usr/local/sbin/atm-zram-swap.sh stop",
                "",
                "[Install]",
                "WantedBy=swap.target multi-user.target",
            )
        )
        + "\n"
    )


def _render_sysctl_conf(
    *, mem_total_gib: int, zram_gib: int, swappiness: int, min_free_kib: int
) -> str:
    return (
        "\n".join(
            (
                f"{MANAGED_MARKER} ({mem_total_gib} GiB RAM + {zram_gib} GiB zram0)",
                f"vm.swappiness = {swappiness}",
                "vm.page-cluster = 0",
                "vm.watermark_scale_factor = 125",
                "vm.watermark_boost_factor = 0",
                "vm.vfs_cache_pressure = 50",
                f"vm.min_free_kbytes = {min_free_kib}",
            )
        )
        + "\n"
    )


def _render_earlyoom_env(
    *,
    mem_total_gib: int,
    term_kib: int,
    kill_kib: int,
    protect_flag: str,
    args: str,
) -> str:
    return (
        "\n".join(
            (
                f"{MANAGED_MARKER} ({mem_total_gib} GiB RAM, protect={protect_flag})",
                (
                    f"# MemAvailable < {term_kib // 1024} MiB SIGTERM"
                    f" / < {kill_kib // 1024} MiB SIGKILL"
                ),
                f'EARLYOOM_ARGS="{args}"',
            )
        )
        + "\n"
    )


def build_plan(
    snapshot: HostSnapshot,
    cfg,
    *,
    enable_zram: bool = True,
    enable_earlyoom: bool = True,
    enable_sysctl: bool = True,
    zram_gib: int | None = None,
    zram_alg: str = "auto",
    disable_disk_swap: bool = True,
    extra_protect: Sequence[str] = (),
) -> SysTunePlan:
    """纯函数：根据当前主机快照与配置生成完整的系统治理方案。"""
    mem_gib = snapshot.mem_total_gib
    chosen_zram_gib = zram_gib if zram_gib is not None else suggested_zram_gib(mem_gib)
    if chosen_zram_gib < 1:
        raise ValueError(_("zram 大小至少为 1 GiB，收到 {v}").format(v=chosen_zram_gib))
    zram_bytes = chosen_zram_gib * _GIB_BYTES

    term_kib, kill_kib = suggested_earlyoom_kib(snapshot.mem_total_kib)
    min_free_kib = 131072 if mem_gib <= 24 else 262144

    # 若保留磁盘 swap，则按保守模式配置防止刷盘和 earlyoom 被磁盘 swap 蒙蔽
    disk_swap_expected = snapshot.disk_swap_active and not (enable_zram and disable_disk_swap)
    swappiness = 60 if disk_swap_expected else (150 if enable_zram or snapshot.pure_zram else 60)
    swap_arg = "-s 100,100" if disk_swap_expected else "-s 8,4"

    need_install = enable_earlyoom and snapshot.earlyoom_bin is None
    install_cmd = _install_cmd_for(snapshot.pkg_manager) if need_install else None
    flag_pending = need_install
    protect_flag = "--ignore" if snapshot.earlyoom_supports_ignore else "--avoid"

    protected = _compose_protected_patterns(cfg, extra_protect)
    earlyoom_args = build_earlyoom_args(
        term_kib=term_kib,
        kill_kib=kill_kib,
        swap_arg=swap_arg,
        protect_flag=protect_flag,
        protected=protected,
        prefer=DEFAULT_PREFER_PATTERNS,
    )

    warnings: list[str] = []
    if not snapshot.is_linux:
        warnings.append(_("当前不是 Linux 系统，atm sys-tune 仅适用于 Linux / WSL2。"))
    if not snapshot.systemd_pid1:
        warnings.append(_("当前环境未运行 systemd（PID 1 不是 systemd），服务单元将无法自动拉起。"))
    if enable_earlyoom and snapshot.earlyoom_bin and not snapshot.earlyoom_supports_ignore:
        warnings.append(
            _(
                "检测到本机 {ver} 不支持 --ignore（v1.8+ 新增），"
                "自动使用 --avoid（-300 分）保护底座与 AI 会话。"
            ).format(ver=snapshot.earlyoom_version or "earlyoom")
        )
    if need_install and install_cmd is None:
        warnings.append(
            _("未检测到 apt-get / dnf / pacman，无法自动安装 earlyoom，请手动安装后重跑。")
        )
    if snapshot.is_wsl and snapshot.wslconfig_swap is not None and snapshot.wslconfig_swap != "0":
        warnings.append(
            _(
                "Windows .wslconfig 当前 swap={val}（非 0）；"
                "建议设为 swap=0 后择机执行 wsl --shutdown 彻底禁用磁盘 swap.vhdx。"
            ).format(val=snapshot.wslconfig_swap)
        )
    elif snapshot.is_wsl and snapshot.disk_swap_active:
        warnings.append(
            _(
                "当前 WSL 存在磁盘 swap，"
                "建议在 Windows %USERPROFILE%\\.wslconfig 的 [wsl2] 下设置 swap=0。"
            )
        )

    files: list[ManagedFile] = []
    if enable_zram:
        files.append(
            ManagedFile(
                REL_ZRAM_ENV,
                _render_zram_env(
                    mem_total_gib=mem_gib,
                    zram_bytes=zram_bytes,
                    zram_alg=zram_alg,
                    disable_disk_swap=disable_disk_swap,
                ),
                0o644,
            )
        )
        files.append(ManagedFile(REL_ZRAM_SCRIPT, _render_zram_script(), 0o755))
        files.append(ManagedFile(REL_ZRAM_SERVICE, _render_zram_service(), 0o644))
    if enable_sysctl:
        files.append(
            ManagedFile(
                REL_SYSCTL_CONF,
                _render_sysctl_conf(
                    mem_total_gib=mem_gib,
                    zram_gib=chosen_zram_gib,
                    swappiness=swappiness,
                    min_free_kib=min_free_kib,
                ),
                0o644,
            )
        )
    if enable_earlyoom:
        files.append(
            ManagedFile(
                REL_EARLYOOM_ENV,
                _render_earlyoom_env(
                    mem_total_gib=mem_gib,
                    term_kib=term_kib,
                    kill_kib=kill_kib,
                    protect_flag=protect_flag,
                    args=earlyoom_args,
                ),
                0o644,
            )
        )

    return SysTunePlan(
        snapshot=snapshot,
        mem_total_gib=mem_gib,
        enable_zram=enable_zram,
        enable_earlyoom=enable_earlyoom,
        enable_sysctl=enable_sysctl,
        zram_gib=chosen_zram_gib,
        zram_bytes=zram_bytes,
        zram_alg=zram_alg,
        disable_disk_swap=disable_disk_swap,
        earlyoom_term_kib=term_kib,
        earlyoom_kill_kib=kill_kib,
        earlyoom_swap_arg=swap_arg,
        earlyoom_protect_flag=protect_flag,
        earlyoom_flag_pending_install=flag_pending,
        protected_patterns=protected,
        prefer_patterns=DEFAULT_PREFER_PATTERNS,
        earlyoom_args=earlyoom_args,
        swappiness=swappiness,
        min_free_kib=min_free_kib,
        need_install_earlyoom=need_install,
        install_cmd=install_cmd,
        restart_zram_service=enable_zram and not snapshot.zram_active,
        files=tuple(files),
        warnings=tuple(warnings),
    )


def is_managed_file(path: Path) -> bool:
    """检查文件头前两行是否包含 atm sys-tune 托管标记（不误删用户手写文件）。"""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:3]
    except OSError:
        return False
    return any(MANAGED_MARKER in line for line in lines)


def _write_managed(root: Path, managed: ManagedFile) -> Path:
    dest = root / managed.rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(managed.content, encoding="utf-8")
    dest.chmod(managed.mode)
    return dest


def apply_plan(
    plan: SysTunePlan,
    *,
    root: Path = Path("/"),
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    check_swaps: Callable[[], tuple[SwapDevice, ...]] | None = None,
) -> ApplyResult:
    """以 root 权限落地系统治理方案。测试中可注入 `root` / `run_cmd` / `check_swaps`。"""
    runner = run_cmd or _default_run
    swaps_reader = check_swaps or read_swaps
    written: list[Path] = []
    notes: list[str] = []
    errors: list[str] = []
    installed_earlyoom = False

    # 1) 如缺少 earlyoom 先安装，随后重新探测其 --ignore 支持能力
    protect_flag = plan.earlyoom_protect_flag
    if plan.enable_earlyoom and plan.need_install_earlyoom:
        if plan.install_cmd is None:
            errors.append(
                _("找不到支持的包管理器（apt-get / dnf / pacman），无法自动安装 earlyoom")
            )
        else:
            env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            res = runner(list(plan.install_cmd), check=False, env=env)
            if res.returncode != 0 and plan.snapshot.pkg_manager == "apt-get":
                # 本地索引过期时先 update 再重装一次
                runner(
                    [
                        "apt-get",
                        "-o",
                        "DPkg::Lock::Timeout=60",
                        "-o",
                        "Acquire::http::Timeout=15",
                        "-o",
                        "Acquire::https::Timeout=15",
                        "update",
                        "-qq",
                    ],
                    check=False,
                    env=env,
                )
                res = runner(list(plan.install_cmd), check=False, env=env)
            if res.returncode != 0:
                errors.append(_("安装 earlyoom 失败（退出码 {code}）").format(code=res.returncode))
            else:
                installed_earlyoom = True
                notes.append(_("已安装 earlyoom"))
                try:
                    res_h = runner(
                        ["earlyoom", "-h"], capture_output=True, text=True, timeout=5, check=False
                    )
                    help_text = (res_h.stdout or "") + "\n" + (res_h.stderr or "")
                    protect_flag = "--ignore" if "--ignore" in help_text else "--avoid"
                except (OSError, subprocess.TimeoutExpired):
                    protect_flag = "--avoid"

    # 2) 落地 zram0 单元与脚本（活机已有 zram0 时绝不 restart/swapoff）
    if plan.enable_zram:
        for mf in plan.files:
            if mf.rel_path in (REL_ZRAM_ENV, REL_ZRAM_SCRIPT, REL_ZRAM_SERVICE):
                written.append(_write_managed(root, mf))
        runner(["systemctl", "daemon-reload"], check=False)
        runner(["systemctl", "enable", "atm-zram-swap.service"], check=False)
        if (root / REL_LEGACY_WSL_ZRAM_SERVICE).exists():
            # 禁用旧手工脚本的同名功能服务但不带 --now，防止 swapoff 活机 zram
            runner(["systemctl", "disable", "wsl-zram-swap.service"], check=False)
            notes.append(_("已禁用旧 wsl-zram-swap.service（由 atm-zram-swap.service 接管）"))
        if plan.restart_zram_service:
            res = runner(["systemctl", "restart", "atm-zram-swap.service"], check=False)
            if res.returncode != 0:
                errors.append(
                    _("启动 atm-zram-swap.service 失败（退出码 {code}）").format(
                        code=res.returncode
                    )
                )
            else:
                notes.append(_("已启用纯内存 zram0（{gib} GiB）").format(gib=plan.zram_gib))
        else:
            script = str(root / REL_ZRAM_SCRIPT)
            runner([script, "start"], check=False)
            notes.append(
                _("检测到 /dev/zram0 已激活，跳过 restart/swapoff 避免冷页倒灌；已写入开机单元")
            )

    # 3) zram 执行后再复查一次真实磁盘 swap 状态，动态决定最终 swappiness 与 earlyoom -s
    live_swaps = swaps_reader()
    live_has_disk_swap = any(not s.is_zram for s in live_swaps)
    final_swappiness = 60 if live_has_disk_swap else plan.swappiness
    final_swap_arg = "-s 100,100" if live_has_disk_swap else plan.earlyoom_swap_arg
    if live_has_disk_swap:
        notes.append(_("仍有磁盘 swap 活跃，自动降级为 vm.swappiness=60 与 earlyoom -s 100,100"))

    # 4) 落地 sysctl
    if plan.enable_sysctl:
        sysctl_file = ManagedFile(
            REL_SYSCTL_CONF,
            _render_sysctl_conf(
                mem_total_gib=plan.mem_total_gib,
                zram_gib=plan.zram_gib,
                swappiness=final_swappiness,
                min_free_kib=plan.min_free_kib,
            ),
            0o644,
        )
        dest = _write_managed(root, sysctl_file)
        written.append(dest)
        res = runner(["sysctl", "-p", str(dest)], check=False)
        if res.returncode != 0:
            errors.append(_("加载 sysctl 失败（退出码 {code}）").format(code=res.returncode))
        else:
            notes.append(
                _("已应用 sysctl 调优（swappiness={sw}，min_free_kbytes={mf}）").format(
                    sw=final_swappiness, mf=plan.min_free_kib
                )
            )

    # 5) 备份并落地 /etc/default/earlyoom + 重启服务
    if plan.enable_earlyoom and not any("earlyoom" in e for e in errors):
        earlyoom_dest = root / REL_EARLYOOM_ENV
        earlyoom_orig = root / REL_EARLYOOM_ORIG
        if (
            earlyoom_dest.exists()
            and not is_managed_file(earlyoom_dest)
            and not earlyoom_orig.exists()
        ):
            shutil.copy2(earlyoom_dest, earlyoom_orig)
            notes.append(_("已备份原 earlyoom 配置 → {path}").format(path=earlyoom_orig))
        elif earlyoom_dest.exists():
            ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = earlyoom_dest.with_name(f"earlyoom.bak-{ts}")
            shutil.copy2(earlyoom_dest, bak)
        final_args = build_earlyoom_args(
            term_kib=plan.earlyoom_term_kib,
            kill_kib=plan.earlyoom_kill_kib,
            swap_arg=final_swap_arg,
            protect_flag=protect_flag,
            protected=plan.protected_patterns,
            prefer=plan.prefer_patterns,
        )
        earlyoom_file = ManagedFile(
            REL_EARLYOOM_ENV,
            _render_earlyoom_env(
                mem_total_gib=plan.mem_total_gib,
                term_kib=plan.earlyoom_term_kib,
                kill_kib=plan.earlyoom_kill_kib,
                protect_flag=protect_flag,
                args=final_args,
            ),
            0o644,
        )
        written.append(_write_managed(root, earlyoom_file))
        runner(["systemctl", "enable", "--now", "earlyoom.service"], check=False)
        res = runner(["systemctl", "restart", "earlyoom.service"], check=False)
        if res.returncode != 0:
            errors.append(
                _("启动 earlyoom.service 失败（退出码 {code}）").format(code=res.returncode)
            )
        else:
            notes.append(
                _("已启动 earlyoom（保护参数 {flag}，阈值 {term}/{kill} MiB）").format(
                    flag=protect_flag,
                    term=plan.earlyoom_term_kib // 1024,
                    kill=plan.earlyoom_kill_kib // 1024,
                )
            )

    return ApplyResult(
        ok=not errors,
        installed_earlyoom=installed_earlyoom,
        written_files=tuple(written),
        notes=tuple(notes),
        errors=tuple(errors),
    )


def uninstall_sys_tune(
    *,
    root: Path = Path("/"),
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    stop_zram: bool = False,
) -> UninstallResult:
    """回滚全部由 `atm sys-tune` 写入的系统配置与单元；用户手写文件一律不动。"""
    runner = run_cmd or _default_run
    removed: list[Path] = []
    restored: list[Path] = []
    skipped: list[Path] = []
    notes: list[str] = []
    errors: list[str] = []

    zram_svc = root / REL_ZRAM_SERVICE
    if zram_svc.exists():
        if is_managed_file(zram_svc):
            if stop_zram:
                runner(["systemctl", "disable", "--now", "atm-zram-swap.service"], check=False)
            else:
                runner(["systemctl", "disable", "atm-zram-swap.service"], check=False)
                notes.append(
                    _(
                        "已禁用 atm-zram-swap.service 开机自启"
                        "（未强行 swapoff 活跃 zram0，防冷页倒灌；下次重启后生效）"
                    )
                )
            zram_svc.unlink()
            removed.append(zram_svc)
        else:
            skipped.append(zram_svc)

    for rel in (REL_ZRAM_SCRIPT, REL_ZRAM_ENV, REL_SYSCTL_CONF):
        p = root / rel
        if not p.exists():
            continue
        if is_managed_file(p):
            p.unlink()
            removed.append(p)
        else:
            skipped.append(p)

    earlyoom_dest = root / REL_EARLYOOM_ENV
    earlyoom_orig = root / REL_EARLYOOM_ORIG
    if earlyoom_orig.exists():
        shutil.move(str(earlyoom_orig), str(earlyoom_dest))
        restored.append(earlyoom_dest)
        runner(["systemctl", "restart", "earlyoom.service"], check=False)
        notes.append(_("已恢复原 /etc/default/earlyoom 并重启 earlyoom.service"))
    elif earlyoom_dest.exists():
        if is_managed_file(earlyoom_dest):
            runner(["systemctl", "disable", "--now", "earlyoom.service"], check=False)
            earlyoom_dest.unlink()
            removed.append(earlyoom_dest)
            notes.append(_("已停用并清理 atm 托管的 /etc/default/earlyoom"))
        else:
            skipped.append(earlyoom_dest)

    if removed or restored:
        runner(["systemctl", "daemon-reload"], check=False)
        runner(["sysctl", "--system"], check=False)

    return UninstallResult(
        ok=not errors,
        removed_files=tuple(removed),
        restored_files=tuple(restored),
        skipped_files=tuple(skipped),
        notes=tuple(notes),
        errors=tuple(errors),
    )


def format_plan(plan: SysTunePlan) -> str:
    """`atm sys-tune --dry-run` 与执行前确认展示的人类可读计划。"""
    lines = [
        _("主机规格: {gib} GiB 物理内存{wsl}").format(
            gib=plan.mem_total_gib,
            wsl=_("（WSL2）") if plan.snapshot.is_wsl else "",
        )
    ]
    if plan.enable_zram:
        action = (
            _("将创建并激活 {gib} GiB 纯内存 zram0（算法 {alg}）")
            if plan.restart_zram_service
            else _("检测到 /dev/zram0 已激活，仅更新开机单元（不重启不 swapoff），规划 {gib} GiB")
        )
        lines.append("  [zram]     " + action.format(gib=plan.zram_gib, alg=plan.zram_alg))
    if plan.enable_earlyoom:
        flag_note = (
            _("装包后自动探测 --ignore / --avoid")
            if plan.earlyoom_flag_pending_install
            else plan.earlyoom_protect_flag
        )
        lines.append(
            "  [earlyoom] "
            + _(
                "阈值 SIGTERM < {term} MiB / SIGKILL < {kill} MiB（{swap}），"
                "保护策略 {flag}，共保护 {n} 类进程"
            ).format(
                term=plan.earlyoom_term_kib // 1024,
                kill=plan.earlyoom_kill_kib // 1024,
                swap=plan.earlyoom_swap_arg,
                flag=flag_note,
                n=len(plan.protected_patterns),
            )
        )
        if plan.need_install_earlyoom and plan.install_cmd:
            lines.append(
                "             " + _("将先安装: {cmd}").format(cmd=" ".join(plan.install_cmd))
            )
    if plan.enable_sysctl:
        lines.append(
            f"  [sysctl]   vm.swappiness={plan.swappiness}, page-cluster=0, "
            f"min_free_kbytes={plan.min_free_kib}"
        )
    if plan.files:
        lines.append(_("\n将写入受管文件（均带标记，支持 `atm sys-tune --uninstall` 回滚）:"))
        for f in plan.files:
            lines.append(f"  {f.abs_path}")
    for w in plan.warnings:
        lines.append(f"\n⚠ {w}")
    return "\n".join(lines)
