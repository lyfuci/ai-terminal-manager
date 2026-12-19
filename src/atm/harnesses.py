"""内置 AI CLI（harness）的统一注册表。

过去每加一个内置数据源都要同步修改 `model.py`、`sources/__init__.py`、`index.py`、
`dispatch.py`、`restore.py`、`sidebar.py`、`cli.py`、`tui.py`、`sidebar_tui.py`、
`i18n_catalog.py` 与测试隔离夹具；这里把所有内置来源的元数据与懒加载适配器集中到一处，
下游模块只消费这里的派生视图，不再各自写死来源分支。

分层约束：本模块只依赖 Python 标准库与 `.model.Source` —— **绝不** import
`tmux`、`curses`、`config`、`dispatch`、`restore`、`sidebar`，也不在模块加载期急切导入
`sources.*`（适配器通过 `HarnessSpec.adapter()` 按需延迟导入）。
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from .model import Source


@dataclass(frozen=True, slots=True)
class HarnessSpec:
    """单个内置 AI CLI 的声明式规格。"""

    source: Source
    tag: str
    display_name: str
    tab_label: str
    program: str
    resume_argv: tuple[str, ...]
    module_name: str
    short_resume_flag: str | None = None
    extra_resume_flags: tuple[str, ...] = ()
    set_initial_pane_title: bool = False
    supports_rename_rescan: bool = False
    root_env: str | None = None
    extra_root_envs: tuple[str, ...] = ()
    cache_path_markers: tuple[str, ...] = ()
    cache_db_name: str | None = None
    cache_match_priority: int = 0

    def adapter(self) -> ModuleType:
        """按需加载对应的 `atm.sources.<name>` 适配器模块。"""
        return importlib.import_module(self.module_name)

    def default_root(self) -> Path:
        """动态解析默认数据目录，不缓存导入期的 `DEFAULT_ROOT` 快照。"""
        mod = self.adapter()
        fn = getattr(mod, "default_root", None)
        if callable(fn):
            return fn()
        if self.root_env:
            override = os.environ.get(self.root_env, "").strip()
            if override:
                return Path(override).expanduser()
        return mod.DEFAULT_ROOT

    def matches_cache_path(self, path: str) -> bool:
        """判断一条负结果缓存路径（entry=None）是否归属当前来源。"""
        if self.cache_db_name and (
            f"/{self.cache_db_name}#" in path or path.startswith(f"{self.cache_db_name}#")
        ):
            return True
        return any(marker in path for marker in self.cache_path_markers)


HARNESSES: tuple[HarnessSpec, ...] = (
    HarnessSpec(
        source=Source.CLAUDE,
        tag="CC",
        display_name="Claude Code",
        tab_label="Claude",
        program="claude",
        # 实测 `claude --help`：`-r, --resume [value]  Resume a conversation by session ID`
        resume_argv=("claude", "--resume"),
        module_name="atm.sources.claude",
        short_resume_flag="-r",
        supports_rename_rescan=True,
        cache_path_markers=("/.claude/",),
    ),
    HarnessSpec(
        source=Source.CODEX,
        tag="CX",
        display_name="Codex",
        tab_label="Codex",
        program="codex",
        # 实测 `codex resume --help`：`Usage: codex resume [OPTIONS] [SESSION_ID] [PROMPT]`
        resume_argv=("codex", "resume"),
        module_name="atm.sources.codex",
        cache_path_markers=("/.codex/",),
    ),
    HarnessSpec(
        source=Source.PI,
        tag="PI",
        display_name="Pi",
        tab_label="Pi",
        program="pi",
        # 上游文档 sessions.md：
        # `--session <path|id>  Use a specific session file or partial session ID`
        resume_argv=("pi", "--session"),
        module_name="atm.sources.pi",
        supports_rename_rescan=True,
        cache_path_markers=("/.pi/",),
    ),
    HarnessSpec(
        source=Source.GEMINI,
        tag="GM",
        display_name="Gemini CLI",
        tab_label="Gemini",
        program="gemini",
        # 实测 `gemini --help`：`-r, --resume  Resume a previous session.`
        resume_argv=("gemini", "--resume"),
        module_name="atm.sources.gemini",
        short_resume_flag="-r",
        cache_path_markers=("/.gemini/",),
    ),
    HarnessSpec(
        source=Source.OPENCODE,
        tag="OC",
        display_name="opencode",
        tab_label="opencode",
        program="opencode",
        # 实测 `opencode --help`：`-s, --session  session id to continue`
        resume_argv=("opencode", "--session"),
        module_name="atm.sources.opencode",
        short_resume_flag="-s",
        root_env="OPENCODE_DATA_DIR",
        cache_path_markers=("/opencode/",),
        cache_db_name="opencode.db",
    ),
    HarnessSpec(
        source=Source.AGY,
        tag="AG",
        display_name="Antigravity",
        tab_label="agy",
        program="agy",
        # 实测 `agy --help`：`--conversation <id>`（同 `--resume` / `-r`）按 ID 恢复对话；
        # `-c` / `--continue` 只恢复最近一条，不接 ID
        resume_argv=("agy", "--conversation"),
        module_name="atm.sources.agy",
        short_resume_flag="-r",
        extra_resume_flags=("--resume",),
        set_initial_pane_title=True,
        root_env="ATM_AGY_DIR",
        # ⚠️ agy 默认在 ~/.gemini/antigravity-cli/...，必须在 /.gemini/ 之前先判，
        # 否则 --source gemini 会把 agy 的负结果缓存误判成 GEMINI 抹掉。
        cache_path_markers=("/.gemini/antigravity-cli/", "/antigravity-cli/"),
        cache_db_name="conversation_summaries.db",
        cache_match_priority=10,
    ),
    HarnessSpec(
        source=Source.GROK,
        tag="GB",
        display_name="Grok Build",
        tab_label="Grok",
        program="grok",
        # 按上游 CLI 文档与 CC Switch 逆向 schema：`grok --resume <id>`
        resume_argv=("grok", "--resume"),
        module_name="atm.sources.grok",
        cache_path_markers=("/.grok/",),
    ),
    HarnessSpec(
        source=Source.MCODE,
        tag="MC",
        display_name="MiniMax Code",
        tab_label="MCode",
        program="mcode",
        # 按 CC Switch 逆向 schema：`mcode --session <id>`
        resume_argv=("mcode", "--session"),
        module_name="atm.sources.mcode",
        root_env="MINIMAX_DATA_DIR",
        extra_root_envs=("MAVIS_DATA_DIR",),
        cache_path_markers=("/.minimax/",),
        cache_db_name="runtime-state.sqlite",
    ),
    HarnessSpec(
        source=Source.KIMI,
        tag="KM",
        display_name="Kimi Code",
        tab_label="Kimi",
        program="kimi",
        # 按 CC Switch 逆向 schema：`kimi --session <id>`
        resume_argv=("kimi", "--session"),
        module_name="atm.sources.kimi",
        root_env="KIMI_CODE_HOME",
        cache_path_markers=("/.kimi-code/",),
    ),
    HarnessSpec(
        source=Source.OMP,
        tag="OM",
        display_name="Oh My Pi",
        tab_label="OMP",
        program="omp",
        # 按 can1357/oh-my-pi 上游文档与 CC Switch 逆向 schema：
        # `omp --resume <id|path>`（短写法 `-r`，别名 `--session`）
        resume_argv=("omp", "--resume"),
        module_name="atm.sources.omp",
        short_resume_flag="-r",
        extra_resume_flags=("--session",),
        supports_rename_rescan=True,
        extra_root_envs=(
            "PI_CODING_AGENT_SESSION_DIR",
            "OMP_PROFILE",
            "PI_PROFILE",
            "PI_CONFIG_DIR",
            "PI_CODING_AGENT_DIR",
        ),
        cache_path_markers=("/.omp/", "/omp/sessions/", "/omp/profiles/"),
    ),
    HarnessSpec(
        source=Source.COPILOT,
        tag="CP",
        display_name="Copilot CLI",
        tab_label="Copilot",
        program="copilot",
        # 按 GitHub Copilot CLI 上游文档与 CC Switch 逆向 schema：
        # `copilot --resume <id>`（亦兼容 `--resume=<id>`）
        resume_argv=("copilot", "--resume"),
        module_name="atm.sources.copilot",
        root_env="COPILOT_HOME",
        cache_path_markers=("/.copilot/", "/session-state/"),
    ),
    HarnessSpec(
        source=Source.CODEBUDDY,
        tag="CB",
        display_name="CodeBuddy",
        tab_label="CodeBuddy",
        program="codebuddy",
        # 按 CodeBuddy CLI 上游文档与 CC Switch 逆向 schema：`codebuddy --resume <id>`
        resume_argv=("codebuddy", "--resume"),
        module_name="atm.sources.codebuddy",
        root_env="CODEBUDDY_CONFIG_DIR",
        cache_path_markers=("/.codebuddy/",),
    ),
    HarnessSpec(
        source=Source.ROVO,
        tag="RV",
        display_name="Rovo CLI",
        tab_label="Rovo",
        program="rovo",
        resume_argv=("rovo", "run", "--restore"),
        module_name="atm.sources.rovo",
        extra_resume_flags=("--resume",),
        cache_path_markers=("/.rovo/sessions/",),
    ),
)

HARNESS_BY_SOURCE: dict[Source, HarnessSpec] = {spec.source: spec for spec in HARNESSES}
SOURCE_TAG: dict[Source, str] = {spec.source: spec.tag for spec in HARNESSES}
AGENT_DISPLAY_NAMES: dict[Source, str] = {spec.source: spec.display_name for spec in HARNESSES}
RESUME_PROGRAMS: dict[Source, tuple[str, ...]] = {
    spec.source: spec.resume_argv for spec in HARNESSES
}
LAUNCH_PROGRAMS: tuple[str, ...] = tuple(spec.program for spec in HARNESSES)
AI_COMMANDS: frozenset[str] = frozenset(spec.program for spec in HARNESSES)
SHORT_RESUME_FLAGS: dict[Source, str] = {
    spec.source: spec.short_resume_flag for spec in HARNESSES if spec.short_resume_flag is not None
}
EXTRA_RESUME_FLAGS: dict[Source, tuple[str, ...]] = {
    spec.source: spec.extra_resume_flags for spec in HARNESSES if spec.extra_resume_flags
}
CACHE_MATCH_ORDER: tuple[HarnessSpec, ...] = tuple(
    sorted(HARNESSES, key=lambda spec: -spec.cache_match_priority)
)


def get_harness(source: Source) -> HarnessSpec:
    """按 Source 返回注册规格。"""
    return HARNESS_BY_SOURCE[source]


def source_from_cache_path(path: str) -> Source | None:
    """按优先级从缓存键路径反推来源（用于 entry=None 的负结果缓存）。"""
    for spec in CACHE_MATCH_ORDER:
        if spec.matches_cache_path(path):
            return spec.source
    return None


def tab_cycle_label() -> str:
    """生成帮助浮层里 `Tab` 切来源的文案片段。"""
    return " → ".join(spec.tab_label for spec in HARNESSES)


def builtin_commands_label() -> str:
    """生成侧栏帮助里内置 AI 进程命令列表的文案片段。"""
    return " / ".join(spec.program for spec in HARNESSES)


def display_names_label() -> str:
    """生成 CLI 帮助描述里内置 AI CLI 展示名称列表。"""
    return " / ".join(spec.display_name for spec in HARNESSES)
