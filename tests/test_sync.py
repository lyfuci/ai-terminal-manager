"""config 改了 → sync.apply_changes 让 tmux / systemd 跟上。只测分派和文案。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from atm import config, dispatch, guard, install, sync, tmux, tmuxopts


def off(**overrides):
    """Every atm tmux option off — the baseline these tests were written against.

    Extended keys default on since 2026-10-18; tests about other options pin them off.
    """
    return config.Config(
        **{"tmux_extended_keys": False, "tmux_extended_keys_format": "", **overrides}
    )


@pytest.fixture
def conf(tmp_path: Path, monkeypatch) -> Path:
    p = tmp_path / "tmux.conf"
    p.write_text("set -g status off\n", encoding="utf-8")
    monkeypatch.setattr(tmux, "has_server", lambda: False)
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: False)
    return p


def test_no_change_no_action(conf: Path) -> None:
    cfg = off()
    assert sync.apply_changes(cfg, cfg, conf_path=conf) == []
    assert conf.read_text(encoding="utf-8") == "set -g status off\n"


def test_tmux_change_writes_block(conf: Path) -> None:
    old = off()
    new = replace(old, tmux_mouse=True)
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert any("tmux 选项已写进" in n for n in notes)
    assert tmuxopts.MARKER_BEGIN in conf.read_text(encoding="utf-8")


def test_extended_keys_change_syncs_tmux_option(conf: Path) -> None:
    old = off()
    new = replace(old, tmux_extended_keys=True)
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert any("tmux 选项已写进" in note for note in notes)
    text = conf.read_text(encoding="utf-8")
    assert "set -g extended-keys on" in text
    assert "extended-keys-format" not in text


def test_pane_titles_enabled_triggers_immediate_publish_when_live(
    conf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from atm import cli

    calls: list[list[str]] = []
    published: list[tuple[str, ...]] = []
    monkeypatch.setattr(tmux, "has_server", lambda: True)
    monkeypatch.setattr(tmux, "run", lambda args, **kw: calls.append(list(args)) or "")
    monkeypatch.setattr(
        cli,
        "_publish_titles_once",
        lambda *, extra_commands=None: published.append(tuple(extra_commands or ())) or {},
    )

    old = off(harness_commands="cursor-agent")
    new = replace(old, tmux_pane_titles=True)
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert any("tmux 选项已写进" in note for note in notes)
    assert any(c[:3] == ["set-option", "-g", "pane-border-status"] for c in calls)
    assert any(c[:3] == ["set-option", "-g", "pane-border-format"] for c in calls)
    assert published == [("cursor-agent",)]

    # 关掉时不触发 publish
    published.clear()
    sync.apply_changes(new, old, conf_path=conf)
    assert published == []

    # 从 "off" 切换到 "bottom" 时触发 publish 并写 pane-border-status bottom
    calls.clear()
    published.clear()
    old_str = off(harness_commands="cursor-agent", tmux_pane_titles="off")
    new_bottom = replace(old_str, tmux_pane_titles="bottom")
    sync.apply_changes(old_str, new_bottom, conf_path=conf)
    assert ["set-option", "-g", "pane-border-status", "bottom"] in calls
    assert published == [("cursor-agent",)]

    # 切回 "off" 时不触发 publish（修复原 bool("off") == True 误触发）
    published.clear()
    sync.apply_changes(new_bottom, old_str, conf_path=conf)
    assert published == []


def test_key_change_without_install_only_hints(conf: Path) -> None:
    old = off()
    new = replace(old, keys_pick="s")
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert len(notes) == 1 and "atm install" in notes[0]
    assert "bind-key" not in conf.read_text(encoding="utf-8")


def test_key_change_after_install_rebinds_and_unbinds_old(conf: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(tmux, "has_server", lambda: True)
    monkeypatch.setattr(tmux, "run", lambda args, **kw: calls.append(list(args)) or "")
    old = off()
    install.apply(install.build_plan(cfg=old, conf_path=conf))
    calls.clear()
    new = replace(old, keys_pick="s")
    notes = sync.apply_changes(old, new, conf_path=conf)
    text = conf.read_text(encoding="utf-8")
    assert "bind-key s " in text and "bind-key a " not in text
    assert ["unbind-key", "a"] in calls and ["unbind-key", "A"] in calls
    assert not any(c == ["unbind-key", "b"] for c in calls)  # 侧栏键没变，不解
    assert any(c[:2] == ["bind-key", "s"] for c in calls)
    assert any("重绑" in n for n in notes)


def test_slice_change_without_cgroup_just_notes(conf: Path) -> None:
    old = off()
    new = replace(old, memory_slice_high="10G")
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert len(notes) == 1 and "cgroup" in notes[0]


def test_slice_change_updates_our_unit_but_not_users(
    conf: Path, tmp_path: Path, monkeypatch
) -> None:
    units = tmp_path / "units"
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: True)
    monkeypatch.setattr(guard, "unit_dir", lambda: units)
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    old = off()
    new = replace(old, memory_slice_high="10G", memory_slice_max="12G")
    notes = sync.apply_changes(old, new, conf_path=conf)
    assert any("写入" in n and "MemoryHigh=10G" in n for n in notes)
    assert guard.status("atm-ai.slice", units).high == "10G"

    newer = replace(new, memory_slice_max="14G")
    notes = sync.apply_changes(new, newer, conf_path=conf)
    assert any("更新" in n and "MemoryMax=14G" in n for n in notes)

    (units / "atm-ai.slice").write_text("[Slice]\nMemoryHigh=1G\n", encoding="utf-8")  # 用户手改
    notes = sync.apply_changes(newer, replace(newer, memory_slice_high="2G"), conf_path=conf)
    assert any("你自己写的" in n for n in notes)
    assert guard.status("atm-ai.slice", units).high == "1G"


def test_swap_max_change_syncs_slice_unit(conf: Path, tmp_path: Path, monkeypatch) -> None:
    units = tmp_path / "units"
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: True)
    monkeypatch.setattr(guard, "unit_dir", lambda: units)
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    old = off(memory_slice_max="10G")
    guard.sync(old, units)
    assert guard.status("atm-ai.slice", units).swap_max == "0"

    enabled = replace(old, memory_swap_max="512M")
    notes = sync.apply_changes(old, enabled, conf_path=conf)
    assert any("MemorySwapMax=1G" in n for n in notes)
    assert guard.status("atm-ai.slice", units).swap_max == "1G"

    disabled = replace(enabled, memory_swap_max="0")
    notes = sync.apply_changes(enabled, disabled, conf_path=conf)
    assert any("MemorySwapMax=0" in n for n in notes)
    assert guard.status("atm-ai.slice", units).swap_max == "0"
