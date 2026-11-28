"""集中式 tmux 版本解析、兼容规则、`#4715` 诊断与隔离实机 tmux 测试。"""

from __future__ import annotations

import ast
import itertools
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from atm import cli, config, i18n, index, tmux, tmux_compat, tmuxopts
from atm.model import IndexStats, SessionIndex
from atm.tmux_compat import FEATURE_RULES, KNOWN_ISSUES, TmuxVersion, parse_tmux_version

# ---------------------------------------------------------------- 架构与零依赖边界


def test_tmux_compat_does_not_import_tmux_or_subprocess() -> None:
    """架构边界：tmux_compat.py 仅依赖 stdlib + i18n，不得引入 tmux 或 subprocess。"""
    src = Path(tmux_compat.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported.add(mod)
            imported.update(alias.name for alias in node.names)
    assert "tmux" not in imported
    assert "subprocess" not in imported
    assert not any(name == "atm.tmux" or name.endswith(".tmux") for name in imported)


def test_index_does_not_import_tmux() -> None:
    src = Path(index.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            imported.add(mod)
            imported.update(alias.name for alias in node.names)
    assert "tmux" not in imported
    assert not any(name == "atm.tmux" or name.endswith(".tmux") for name in imported)


# ---------------------------------------------------------------- 版本解析与排序矩阵


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3.0", TmuxVersion(3, 0, "")),
        ("3.2", TmuxVersion(3, 2, "")),
        ("3.4", TmuxVersion(3, 4, "")),
        ("3.5", TmuxVersion(3, 5, "")),
        ("3.5a", TmuxVersion(3, 5, "a")),
        ("3.6", TmuxVersion(3, 6, "")),
        ("3.6a", TmuxVersion(3, 6, "a")),
        ("3.6b", TmuxVersion(3, 6, "b")),
        ("3.7", TmuxVersion(3, 7, "")),
        (" 3.6a\n", TmuxVersion(3, 6, "a")),
    ],
)
def test_parse_tmux_version_canonical_releases(raw: str, expected: TmuxVersion) -> None:
    parsed = parse_tmux_version(raw)
    assert parsed == expected
    assert str(parsed) == raw.strip()


def test_tmux_version_ordering_with_patch_letters() -> None:
    versions = [
        parse_tmux_version("3.0"),
        parse_tmux_version("3.2"),
        parse_tmux_version("3.4"),
        parse_tmux_version("3.5"),
        parse_tmux_version("3.5a"),
        parse_tmux_version("3.6"),
        parse_tmux_version("3.6a"),
        parse_tmux_version("3.6b"),
        parse_tmux_version("3.6z"),
        parse_tmux_version("3.7"),
    ]
    assert all(v is not None for v in versions)
    for earlier, later in itertools.pairwise(versions):
        assert earlier < later  # type: ignore[operator]
    assert TmuxVersion(3, 5) < TmuxVersion(3, 5, "a") < TmuxVersion(3, 6) < TmuxVersion(3, 6, "a")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "next-3.6",
        "next-3.9",
        "master",
        "3.6-rc1",
        "3.0-rc",
        "openbsd-7.5",
        "03.5",
        "3.05",
        "1000.5",
        "3.1000",
        "3.6.1",
        "3.6aa",
        "٣.٥",
        "3.5-secret",
        "tmux 3.6",
        "unknown",
        None,
    ],
)
def test_parse_tmux_version_rejects_dev_and_non_canonical(raw: object) -> None:
    assert parse_tmux_version(raw) is None


def test_server_version_requires_running_server_and_never_falls_back_to_client_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(tmux, "has_server", lambda: False)
    monkeypatch.setattr(tmux, "run", lambda args, **kw: calls.append(list(args)) or "3.6\n")
    assert tmux.server_version() is None
    assert calls == []

    monkeypatch.setattr(tmux, "has_server", lambda: True)
    assert tmux.server_version() == TmuxVersion(3, 6)
    assert calls == [["display-message", "-p", "#{version}"]]
    assert ["-V"] not in calls


# ---------------------------------------------------------------- 集中式特性门槛与 #4715


def test_centralized_feature_rules_and_known_issues_thresholds() -> None:
    assert FEATURE_RULES["display-popup"].min_version == TmuxVersion(3, 2)
    assert FEATURE_RULES["extended-keys"].min_version == TmuxVersion(3, 2)
    assert FEATURE_RULES["extended-keys-format"].min_version == TmuxVersion(3, 5)
    assert FEATURE_RULES["extended-keys-format"].blocking is True
    assert KNOWN_ISSUES["tmux/tmux#4715"].min_version == TmuxVersion(3, 6)
    assert KNOWN_ISSUES["tmux/tmux#4715"].max_exclusive == TmuxVersion(3, 7)


@pytest.mark.parametrize("version_str", ["3.6", "3.6a", "3.6b"])
@pytest.mark.parametrize("lang", ["zh", "en", "ja"])
def test_4715_triggers_on_3_6_series_with_top_and_never_claims_3_6a_fixed(
    monkeypatch: pytest.MonkeyPatch, version_str: str, lang: str
) -> None:
    monkeypatch.setenv("ATM_LANG", lang)
    i18n.reset_lang()
    try:
        findings = tmux_compat.evaluate(
            server_version=parse_tmux_version(version_str),
            pane_border_status="top",
        )
        assert len(findings) == 1
        f = findings[0]
        assert f.issue == "tmux/tmux#4715"
        assert f.feature == "pane-border-status"
        assert f.blocking is False
        assert f.severity == "warning"
        assert "tmux/tmux#4715" in f.summary
        assert "bottom" in f.advice
        # 绝不能宣称 3.6a 已修复 #4715
        for forbidden in ("3.6a fixed", "fixed in 3.6a", "3.6a 已修复", "3.6aで修正済み"):
            assert forbidden not in f.summary.lower()
            assert forbidden not in f.advice.lower()
        assert "3.6a" in f.summary
        assert any(marker in f.summary for marker in ("未完全修复", "did not resolve", "未修正"))
    finally:
        i18n.reset_lang()


@pytest.mark.parametrize("version_str", ["3.6", "3.6a", "3.6b"])
@pytest.mark.parametrize("position", ["bottom", "off", None])
def test_4715_does_not_trigger_on_bottom_or_off(version_str: str, position: str | None) -> None:
    findings = tmux_compat.evaluate(
        server_version=parse_tmux_version(version_str),
        pane_border_status=position,
    )
    assert findings == ()


@pytest.mark.parametrize("version_str", ["3.4", "3.5", "3.5a", "3.7", None, "next-3.6"])
def test_4715_does_not_trigger_outside_3_6_series_or_unknown(version_str: str | None) -> None:
    findings = tmux_compat.evaluate(
        server_version=parse_tmux_version(version_str) if version_str is not None else None,
        pane_border_status="top",
    )
    assert findings == ()


def test_feature_thresholds_popup_extended_keys_and_format() -> None:
    v30 = parse_tmux_version("3.0")
    findings_30 = tmux_compat.evaluate(
        server_version=v30,
        popup_used=True,
        extended_keys_enabled=True,
        extended_keys_format="csi-u",
    )
    codes = {f.code for f in findings_30}
    assert codes == {
        "unsupported-display-popup",
        "unsupported-extended-keys",
        "unsupported-extended-keys-format",
    }
    by_code = {f.code: f for f in findings_30}
    assert not by_code["unsupported-display-popup"].blocking
    assert not by_code["unsupported-extended-keys"].blocking
    assert by_code["unsupported-extended-keys-format"].blocking is True
    assert by_code["unsupported-extended-keys-format"].severity == "error"

    # 3.2 满足 display-popup 与 extended-keys，但仍不满足显式 extended-keys-format；auto 不报错
    v32 = parse_tmux_version("3.2")
    assert (
        tmux_compat.evaluate(
            server_version=v32,
            popup_used=True,
            extended_keys_enabled=True,
            extended_keys_format="auto",
        )
        == ()
    )
    # 3.4 上 auto 不报错，显式 csi-u 阻塞
    v34 = parse_tmux_version("3.4")
    assert (
        tmux_compat.evaluate(
            server_version=v34,
            popup_used=True,
            extended_keys_enabled=True,
            extended_keys_format="auto",
        )
        == ()
    )
    f34 = tmux_compat.evaluate(server_version=v34, extended_keys_format="xterm")
    assert len(f34) == 1 and f34[0].blocking is True

    # 3.5 / 3.5a 满足全部特性门槛
    for v_str in ("3.5", "3.5a"):
        assert (
            tmux_compat.evaluate(
                server_version=parse_tmux_version(v_str),
                popup_used=True,
                extended_keys_enabled=True,
                extended_keys_format="csi-u",
            )
            == ()
        )


# ---------------------------------------------------------------- CLI / Install / Doctor 集成


def _fake_server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str = "3.6",
    border_status: str = "",
    ext_keys: str = "on",
    ext_format: str = "csi-u",
) -> dict[str, str]:
    state = {
        "version": version,
        "pane-border-status": border_status,
        "extended-keys": ext_keys,
        "extended-keys-format": ext_format,
    }
    monkeypatch.setattr(tmux, "is_installed", lambda: True)
    monkeypatch.setattr(tmux, "has_server", lambda: True)

    def run(args: list[str], **kw: object) -> str:
        if args == ["display-message", "-p", "#{version}"]:
            return state["version"] + "\n"
        if args[:2] in (["show-options", "-gv"], ["show-option", "-gv"]):
            val = state.get(args[2], "")
            return val + "\n"
        if args[:2] in (["show-options", "-gqv"], ["show-option", "-gqv"]):
            val = state.get(args[2], "")
            return (val + "\n") if val else ""
        if args[:2] == ["set-option", "-g"]:
            state[args[2]] = args[3]
            return ""
        if args[0] == "list-panes":
            return ""
        if args[0] in ("bind-key", "run-shell") or args[:2] == ["set-option", "-gu"]:
            return ""
        raise AssertionError(f"unexpected tmux args: {args}")

    monkeypatch.setattr(tmux, "run", run)
    return state


@pytest.mark.parametrize("version", ["3.6", "3.6a"])
def test_cli_config_pane_titles_top_warns_non_blocking_and_bottom_is_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    version: str,
) -> None:
    conf = tmp_path / "tmux.conf"
    conf.write_text("# user\n", encoding="utf-8")
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    config.save(config.Config(keys_conf_path=str(conf)))
    state = _fake_server(monkeypatch, version=version)

    assert cli.main(["config", "tmux.pane-titles", "top"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "tmux/tmux#4715" in out
    assert "bottom" in out
    assert state["pane-border-status"] == "top"

    # 重复设同一个值时仍提示警告且不失败
    assert cli.main(["config", "tmux.pane-titles", "top"]) == cli.EXIT_OK
    out_repeat = capsys.readouterr().out
    assert out_repeat.count("[tmux/tmux#4715]") == 1

    # 改为 bottom 时不触发 #4715 警告，且实时写入 bottom
    assert cli.main(["config", "tmux.pane-titles", "bottom"]) == cli.EXIT_OK
    out_bottom = capsys.readouterr().out
    assert "tmux/tmux#4715" not in out_bottom
    assert state["pane-border-status"] == "bottom"
    assert "set -g pane-border-status bottom" in conf.read_text(encoding="utf-8")


def test_cli_config_resetting_unchanged_explicit_extended_keys_format_warns_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = tmp_path / "tmux.conf"
    conf.write_text("# user\n", encoding="utf-8")
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    config.save(
        config.Config(
            keys_conf_path=str(conf),
            tmux_pane_titles="top",
            tmux_extended_keys_format="csi-u",
        )
    )
    _fake_server(monkeypatch, version="3.6", ext_keys="on", ext_format="csi-u")

    assert cli.main(["config", "tmux.extended-keys-format", "csi-u"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.count("[tmux/tmux#4715]") == 1

    # 非显式格式（如 auto）重复设同值时仍由兜底分支输出一次兼容警告
    config.save(
        config.Config(
            keys_conf_path=str(conf),
            tmux_pane_titles="top",
            tmux_extended_keys_format="auto",
        )
    )
    assert cli.main(["config", "tmux.extended-keys-format", "auto"]) == cli.EXIT_OK
    out_auto = capsys.readouterr().out
    assert out_auto.count("[tmux/tmux#4715]") == 1


def test_install_surfaces_compat_warnings_and_stays_non_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from atm import dispatch, guard
    from atm import install as install_mod

    conf = tmp_path / "tmux.conf"
    conf.write_text("set -g status off\n", encoding="utf-8")
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(guard, "unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(guard, "_daemon_reload", lambda: None)
    monkeypatch.setattr(dispatch, "memory_limits_available", lambda: False)
    monkeypatch.setattr(install_mod, "resolve_atm_command", lambda: "/fixture/atm")
    config.save(config.Config(tmux_pane_titles="top"))
    _fake_server(monkeypatch, version="3.6a")

    # --print 预览阶段也提示
    assert cli.main(["install", "--print", "--no-persist", "--conf", str(conf)]) == cli.EXIT_OK
    assert "tmux/tmux#4715" in capsys.readouterr().out

    # 正式 install 返回 EXIT_OK 并显示提示与建议
    rc = cli.main(["install", "-y", "--no-persist", "--no-slice", "--conf", str(conf)])
    assert rc == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "tmux/tmux#4715" in out and "bottom" in out

    # 低于 3.2 的 server 提示 display-popup 与 extended-keys 警告，但仍非阻塞 EXIT_OK
    config.save(config.Config(tmux_pane_titles="off"))
    _fake_server(monkeypatch, version="3.1", ext_keys="off", ext_format="")
    rc_31 = cli.main(["install", "-y", "--no-persist", "--no-slice", "--conf", str(conf)])
    assert rc_31 == cli.EXIT_OK
    out_31 = capsys.readouterr().out
    assert "display-popup" in out_31 and "extended-keys" in out_31


def test_doctor_reports_4715_in_json_and_text_with_ok_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(
        index, "build", lambda use_cache=True: SessionIndex((), IndexStats(0, 0, 0, 0, 1))
    )
    config.save(config.Config(tmux_pane_titles="off"))
    _fake_server(monkeypatch, version="3.6a", border_status="top")

    assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["tmux"]["version"] == "3.6a"
    assert "keyOptions" in data["tmux"]
    findings = data["tmux"]["compatibility"]["findings"]
    assert len(findings) == 1
    assert findings[0]["issue"] == "tmux/tmux#4715"
    assert "bottom" in findings[0]["advice"]
    assert findings[0]["blocking"] is False

    assert cli.main(["doctor"]) == cli.EXIT_OK
    text_out = capsys.readouterr().out
    assert "== tmux ==" in text_out
    assert "tmux/tmux#4715" in text_out
    assert "bottom" in text_out

    # bottom 不触发 #4715
    _fake_server(monkeypatch, version="3.6a", border_status="bottom")
    assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
    data_bottom = json.loads(capsys.readouterr().out)
    assert data_bottom["tmux"]["compatibility"]["findings"] == []


def test_doctor_non_canonical_version_never_leaks_raw_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sentinel = "next-3.6-PRIVATE_LEAK_TOKEN"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(
        index, "build", lambda use_cache=True: SessionIndex((), IndexStats(0, 0, 0, 0, 1))
    )
    _fake_server(monkeypatch, version=sentinel, border_status="top")

    assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
    raw_out = capsys.readouterr().out
    assert sentinel not in raw_out
    data = json.loads(raw_out)
    assert data["tmux"]["version"] is None
    assert data["tmux"]["compatibility"]["findings"] == []


# ---------------------------------------------------------------- 隔离实机 tmux 集成测试


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux binary not installed")
def test_isolated_real_tmux_server_version_and_pane_border_positions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """使用独立 TMUX_TMPDIR (0700) + `tmux -L <unique> -f /dev/null` 实测并 kill-server。"""
    tmux_tmp = tmp_path / "tmux-tmp"
    tmux_tmp.mkdir(mode=0o700)
    tmux_tmp.chmod(0o700)
    sock = f"atm_compat_test_{os.getpid()}"
    base_env = {**os.environ, "TMUX_TMPDIR": str(tmux_tmp)}
    base_env.pop("TMUX", None)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("ATM_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmp))
    monkeypatch.setattr(
        index, "build", lambda use_cache=True: SessionIndex((), IndexStats(0, 0, 0, 0, 1))
    )

    try:
        subprocess.run(
            ["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "compat"],
            env=base_env,
            check=True,
        )
        tmux_env_val = subprocess.check_output(
            ["tmux", "-L", sock, "display-message", "-p", "#{socket_path},#{pid},0"],
            env=base_env,
            text=True,
        ).strip()
        monkeypatch.setenv("TMUX", tmux_env_val)

        assert tmux.has_server() is True
        ver = tmux.server_version()
        assert ver is not None

        conf = tmp_path / "tmux.conf"
        conf.write_text("# isolated\n", encoding="utf-8")

        for pos in ("top", "bottom"):
            cfg = config.Config(
                tmux_extended_keys=False,
                tmux_extended_keys_format="",
                tmux_pane_titles=pos,
            )
            res = tmuxopts.apply(tmuxopts.build_plan(cfg, conf_path=conf))
            assert res.applied_live is True
            assert tmux.live_pane_border_status() == pos

        assert cli.main(["doctor", "--json"]) == cli.EXIT_OK
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is True
        assert report["tmux"]["serverRunning"] is True
        assert report["tmux"]["version"] == ver.text
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], env=base_env, check=False)
