"""配置改了之后，让机器跟上：这是「值进 config、动作留 install」这条边界的另一半。

`atm config` 的编辑器和命令行改完保存后都调 `apply_changes(old, new)`。它只做和改动相关的那部分：
- `tmux.*` 变了 → tmuxopts：重写 ~/.tmux.conf 最前面的选项块 + 对活着的 server `set -g`
- `keys.*` 变了 → install：键位块已装的话重写 + 重绑，旧键解绑；没装就提示先 `atm install`
- `memory.slice*` 变了 → guard：单元文件是 atm 写的就按新数重写 + daemon-reload
- `restore.on-boot` 变了 → persist：持久化块里加上 / 去掉 resurrect 的 post-restore-all 钩子

返回一组人话，调用方决定打到 stdout 还是编辑器状态行。任何一步失败都不抛 —— 配置文件已经保存成功了，
失败的只是「让 tmux / systemd 跟上」这一步，把原因说出来就行。
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod
from . import dispatch
from .i18n import _

_TMUX_FIELDS = (
    "tmux_mouse",
    "tmux_focus_events",
    "tmux_extended_keys",
    "tmux_extended_keys_format",
    "tmux_history_limit",
    "tmux_base_index",
    "tmux_renumber_windows",
    "tmux_pane_titles",
)
_KEY_FIELDS = (
    "keys_pick",
    "keys_sidebar",
    "keys_health",
    "keys_popup_width",
    "keys_popup_height",
)
_SLICE_FIELDS = (
    "memory_slice",
    "memory_slice_high",
    "memory_slice_max",
    "memory_swap_max",
    "memory_user",
)
_RESTORE_FIELDS = ("restore_on_boot",)


def _changed(old: config_mod.Config, new: config_mod.Config, names: tuple[str, ...]) -> bool:
    return any(getattr(old, n) != getattr(new, n) for n in names)


def requires_format_confirmation(
    old: config_mod.Config, new: config_mod.Config, *, format_requested: bool = False
) -> bool:
    return config_mod.explicit_key_format(new.tmux_extended_keys_format) and (
        format_requested or _changed(old, new, _TMUX_FIELDS)
    )


def validate_changes(
    old: config_mod.Config, new: config_mod.Config, *, format_requested: bool = False
) -> None:
    """保存前预检本次实际要重写的 tmux 选项，不阻塞无关字段或撤回格式。"""
    if requires_format_confirmation(old, new, format_requested=format_requested):
        from . import tmuxopts

        tmuxopts.require_format_support(new.tmux_extended_keys_format)


@dataclass(frozen=True, slots=True)
class SyncResult:
    notes: tuple[str, ...]
    format_confirmed: bool | None = None  # None = 本次未请求非空格式生效


def apply_changes(
    old: config_mod.Config, new: config_mod.Config, *, conf_path: Path | None = None
) -> list[str]:
    return list(apply_changes_checked(old, new, conf_path=conf_path).notes)


def apply_changes_checked(
    old: config_mod.Config,
    new: config_mod.Config,
    *,
    conf_path: Path | None = None,
    format_requested: bool = False,
) -> SyncResult:
    # reset 会清空路径，但本次仍要对原安装文件撤回旧配置。
    saved_path = new.keys_conf_path or old.keys_conf_path
    if conf_path is None and saved_path:
        conf_path = Path(saved_path).expanduser()
    notes: list[str] = []
    format_confirmed = None
    if _changed(old, new, _TMUX_FIELDS) or requires_format_confirmation(
        old, new, format_requested=format_requested
    ):
        tmux_result = _sync_tmux_options(new, conf_path)
        notes += tmux_result.notes
        format_confirmed = tmux_result.format_confirmed
        old_pos = config_mod.pane_titles_position(old.tmux_pane_titles)
        new_pos = config_mod.pane_titles_position(new.tmux_pane_titles)
        if old_pos == "off" and new_pos != "off":
            _publish_titles_once(new)
    if _changed(old, new, _KEY_FIELDS):
        notes += _sync_keys(old, new, conf_path)
    if _changed(old, new, _SLICE_FIELDS):
        notes += _sync_slice(new)
    if _changed(old, new, _RESTORE_FIELDS):
        notes += _sync_persist(new, conf_path)
    return SyncResult(tuple(notes), format_confirmed)


def _sync_tmux_options(cfg: config_mod.Config, conf_path: Path | None) -> SyncResult:
    from . import tmuxopts

    try:
        result = tmuxopts.sync(cfg, conf_path=conf_path)
    except (OSError, RuntimeError, config_mod.ConfigError) as exc:
        return SyncResult(
            (
                _("tmux 选项没写进 {path}：{exc}").format(
                    path=conf_path or Path.home() / ".tmux.conf", exc=exc
                ),
            ),
            False if config_mod.explicit_key_format(cfg.tmux_extended_keys_format) else None,
        )
    notes: list[str] = []
    if result.written:
        notes.append(_("tmux 选项已写进 {path}").format(path=result.conf_path))
    if result.disabled:
        notes.append(tmuxopts.disabled_note(result.disabled))
    if result.applied_live:
        notes.append(_("tmux 选项已对运行中的 server 生效"))
    elif result.live_error:
        notes.append(_("tmux 选项对运行中的 server 生效失败：{err}").format(err=result.live_error))
    notes += tmuxopts.report_lines(result)
    for finding in tmuxopts.compatibility_findings(cfg):
        if not finding.blocking:
            notes.append(tmuxopts.format_compatibility_note(finding))
    return SyncResult(
        tuple(n for n in notes if n),
        result.applied_live
        if config_mod.explicit_key_format(cfg.tmux_extended_keys_format)
        else None,
    )


def _publish_titles_once(cfg: config_mod.Config) -> None:
    """开启 `tmux.pane-titles` 时立刻同步一次活格子标题，不必等 watcher 下一轮。"""
    from . import cli, tmux

    if not tmux.has_server():
        return
    with contextlib.suppress(tmux.TmuxError, OSError):
        cli._publish_titles_once(extra_commands=cfg.custom_harness_commands())


def _sync_keys(old: config_mod.Config, new: config_mod.Config, conf_path: Path | None) -> list[str]:
    from . import install

    path = conf_path or Path.home() / ".tmux.conf"
    try:
        if not install._has_marker(install._read(path)):
            return [
                _("键位还没装进 tmux；跑一次 `atm install` 才会绑 prefix + {k}").format(
                    k=new.keys_pick
                )
            ]
        plan = install.build_plan(cfg=new, conf_path=path)
        result = install.apply(plan)
    except (OSError, RuntimeError, ValueError) as exc:
        return [_("键位块没更新：{exc}").format(exc=exc)]
    notes = [_("键位块已重写 → {path}").format(path=result.conf_path)]
    if result.applied_live:
        notes.append(
            _("运行中的 server 已重绑：prefix + {pick} 选择器，prefix + {sidebar} 侧栏").format(
                pick=new.keys_pick, sidebar=new.keys_sidebar
            )
        )
    elif result.live_error:
        notes.append(_("对运行中的 server 重绑失败：{err}").format(err=result.live_error))
    return notes


def _sync_persist(cfg: config_mod.Config, conf_path: Path | None) -> list[str]:
    """`restore.on-boot` 改了：写上/撤掉钩子块，并对活着的 server 立即生效。

    钩子有**自己的一对 marker**，和 tpm 插件块无关 —— 所以这里不再需要判断「块装没装」、
    也不再有「你自己管 tpm 所以装不上」这种情况。之前钩子寄生在插件块里，导致
    `restore.on-boot = true` 在自己管 tpm 的机器上永远不生效（2026-09-12 实测）。
    """
    from . import persist

    try:
        result = persist.apply_boot_hook(cfg, conf_path=conf_path)
    except (OSError, RuntimeError) as exc:
        return [_("开机恢复的钩子没写：{exc}").format(exc=exc)]
    notes: list[str] = []
    if result.written:
        notes.append(
            _("开机恢复的钩子已写进 {path}").format(path=result.conf_path)
            if result.enabled
            else _("开机恢复的钩子已从 {path} 去掉").format(path=result.conf_path)
        )
    if result.applied_live:
        notes.append(
            _("开机恢复已对运行中的 server 生效")
            if result.enabled
            else _("已从运行中的 server 上撤掉开机恢复")
        )
    elif result.live_error:
        notes.append(_("开机恢复对运行中的 server 生效失败：{err}").format(err=result.live_error))
    return notes


def _sync_slice(cfg: config_mod.Config) -> list[str]:
    from . import guard

    try:
        guard.require_user_manager(cfg)
    except guard.UnsupportedManager as exc:
        return [str(exc)]
    if not dispatch.memory_limits_available():
        return [_("这台机器拿不到 cgroup，总量 slice 的数只记在配置里")]
    try:
        path, action = guard.sync(cfg)
    except guard.ReloadFailed as exc:
        return [str(exc)]
    except OSError as exc:
        return [_("总量闸门单元没写：{exc}").format(exc=exc)]
    high, max_ = guard.resolve_totals(cfg)
    swap_max = guard.resolve_slice_swap_max(cfg)
    if action in ("written", "updated"):
        return [
            _(
                "总量闸门 {path} 已{verb}：MemoryHigh={high} / MemoryMax={max_} / "
                "MemorySwapMax={swap_max}"
            ).format(
                path=path,
                verb=_("写入") if action == "written" else _("更新"),
                high=high,
                max_=max_,
                swap_max=swap_max,
            )
        ]
    if action == "kept-user":
        return [
            _("总量闸门 {path} 是你自己写的，没动；配置里的数只对 atm 写的单元生效").format(
                path=path
            )
        ]
    return []
