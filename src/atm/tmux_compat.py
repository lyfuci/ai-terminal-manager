"""tmux 版本解析、特性门槛与已知上游缺陷的集中式兼容注册表。

纯模块：仅依赖 Python 标准库与 `atm.i18n`，不调用子进程、不 import `tmux.py`。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .i18n import _

# ASCII、无前导零、有界的 tmux 发布版本号；非规范/开发版（next-*、*-rc* 等）保守返回 None。
_CANONICAL_VERSION_RE = re.compile(r"([1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})([a-z])?", re.ASCII)


@dataclass(frozen=True, slots=True, order=True)
class TmuxVersion:
    """可精确比较的 tmux 发布版本号（`"" < "a" < "b" < ... < "z"`）。"""

    major: int
    minor: int
    patch: str = ""

    def __post_init__(self) -> None:
        if self.major < 1 or self.minor < 0:
            raise ValueError("invalid tmux version numbers")
        if self.patch and (len(self.patch) != 1 or not ("a" <= self.patch <= "z")):
            raise ValueError("invalid tmux patch suffix")

    @property
    def text(self) -> str:
        return f"{self.major}.{self.minor}{self.patch}"

    def __str__(self) -> str:
        return self.text


def parse_tmux_version(raw: object) -> TmuxVersion | None:
    """将 tmux server 版本串解析为 `TmuxVersion`；非规范/开发版/空串返回 `None`。"""
    if not isinstance(raw, str):
        return None
    match = _CANONICAL_VERSION_RE.fullmatch(raw.strip())
    if match is None:
        return None
    major_s, minor_s, patch = match.groups()
    return TmuxVersion(int(major_s), int(minor_s), patch or "")


@dataclass(frozen=True, slots=True)
class FeatureRule:
    """一项 tmux 特性的最低版本要求。"""

    feature: str
    min_version: TmuxVersion
    blocking: bool = False


FEATURE_RULES: dict[str, FeatureRule] = {
    "display-popup": FeatureRule(
        feature="display-popup",
        min_version=TmuxVersion(3, 2),
        blocking=False,
    ),
    "extended-keys": FeatureRule(
        feature="extended-keys",
        min_version=TmuxVersion(3, 2),
        blocking=False,
    ),
    "extended-keys-format": FeatureRule(
        feature="extended-keys-format",
        min_version=TmuxVersion(3, 5),
        blocking=True,
    ),
}


@dataclass(frozen=True, slots=True)
class KnownIssue:
    """已知上游 tmux 缺陷声明（仅基于已核实的版本区间，不虚构未确认的修复版本）。"""

    id: str
    related_issues: tuple[str, ...]
    min_version: TmuxVersion
    max_exclusive: TmuxVersion
    feature: str
    blocking: bool = False

    def affects_version(self, version: TmuxVersion | None) -> bool:
        if version is None:
            return False
        return self.min_version <= version < self.max_exclusive


# 上游核实：
# - tmux/tmux#4715：3.6 起开启 pane-border-status top + mouse on 时水平边框无法用鼠标拖拽。
# - tmux/tmux#4720 列于 3.6a CHANGES，但 follow-up tmux/tmux#4823 与实测 Ubuntu 3.6a-2ubuntu0.1
#   均证实 3.6a 开启 pane-border-status top 仍 100% 触发该问题（且 3.6a 二进制也会报 `3.6`）。
# - 因此整个 3.6 系列（3.6 <= v < 3.7，含 3.6 / 3.6a / 3.6b）均视为受影响，不声明 3.6a 已修复。
KNOWN_ISSUES: dict[str, KnownIssue] = {
    "tmux/tmux#4715": KnownIssue(
        id="tmux/tmux#4715",
        related_issues=("tmux/tmux#4720", "tmux/tmux#4823"),
        min_version=TmuxVersion(3, 6),
        max_exclusive=TmuxVersion(3, 7),
        feature="pane-border-status",
        blocking=False,
    ),
}


@dataclass(frozen=True, slots=True)
class CompatibilityFinding:
    """单条兼容性诊断结果（只含固定翻译与已校验版本号，不含原始子进程文本）。"""

    code: str
    severity: str  # "warning" | "error"
    issue: str | None
    feature: str | None
    blocking: bool
    summary: str
    advice: str

    def to_json(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity,
            "issue": self.issue,
            "feature": self.feature,
            "blocking": self.blocking,
            "summary": self.summary,
            "advice": self.advice,
        }


def evaluate(
    *,
    server_version: TmuxVersion | None,
    pane_border_status: str | None = None,
    popup_used: bool = False,
    extended_keys_enabled: bool = False,
    extended_keys_format: str = "",
) -> tuple[CompatibilityFinding, ...]:
    """根据运行中 tmux server 版本与当前生效/拟生效配置产出兼容性发现。"""
    if server_version is None:
        return ()

    findings: list[CompatibilityFinding] = []

    popup_rule = FEATURE_RULES["display-popup"]
    if popup_used and server_version < popup_rule.min_version:
        msg = _("运行中的 tmux server {version} 低于 3.2，不支持 display-popup（浮层选择器会失败）")
        findings.append(
            CompatibilityFinding(
                code="unsupported-display-popup",
                severity="warning",
                issue=None,
                feature=popup_rule.feature,
                blocking=popup_rule.blocking,
                summary=msg.format(version=server_version.text),
                advice=_("升级 tmux 到 3.2+，或直接用 `atm pick`"),
            )
        )

    ext_rule = FEATURE_RULES["extended-keys"]
    if extended_keys_enabled and server_version < ext_rule.min_version:
        msg = _(
            "运行中的 tmux server {version} 低于 3.2，"
            "不支持 extended-keys（Shift+Enter 等扩展键无效）"
        )
        findings.append(
            CompatibilityFinding(
                code="unsupported-extended-keys",
                severity="warning",
                issue=None,
                feature=ext_rule.feature,
                blocking=ext_rule.blocking,
                summary=msg.format(version=server_version.text),
                advice=_("升级 tmux 到 3.2+，或执行 `atm config tmux.extended-keys false`"),
            )
        )

    fmt_rule = FEATURE_RULES["extended-keys-format"]
    if extended_keys_format not in ("", "auto") and server_version < fmt_rule.min_version:
        msg = _("目标 tmux server {version} 不支持 extended-keys-format（需 3.5+）")
        advice = _(
            "改用 `atm config tmux.extended-keys-format auto`（或空串），或升级 tmux 到 3.5+"
        )
        findings.append(
            CompatibilityFinding(
                code="unsupported-extended-keys-format",
                severity="error",
                issue=None,
                feature=fmt_rule.feature,
                blocking=fmt_rule.blocking,
                summary=msg.format(version=server_version.text),
                advice=advice,
            )
        )

    issue_4715 = KNOWN_ISSUES["tmux/tmux#4715"]
    if issue_4715.affects_version(server_version) and pane_border_status == "top":
        msg = _(
            "tmux {version} 开启 pane-border-status=top 会触发上游缺陷"
            "（tmux/tmux#4715，另见 #4823）：水平窗格边框无法用鼠标拖拽调大小"
            "（3.6a 中的 #4720 未完全修复 top 模式）"
        )
        advice = _(
            "将 tmux.pane-titles 改为 bottom（或 off），或升级到确认包含完整修复的 tmux 版本"
        )
        findings.append(
            CompatibilityFinding(
                code="tmux-4715-pane-border-top",
                severity="warning",
                issue=issue_4715.id,
                feature=issue_4715.feature,
                blocking=issue_4715.blocking,
                summary=msg.format(version=server_version.text),
                advice=advice,
            )
        )

    return tuple(findings)
