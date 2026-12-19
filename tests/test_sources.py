"""各个会话源的解析。

重点覆盖「格式假设会变」这件事：脏行、缺字段、超大行、空文件都不能让扫描挂掉。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from atm.model import UNTITLED, FileRef, Source
from atm.sources import (
    agy,
    claude,
    codebuddy,
    codex,
    copilot,
    gemini,
    grok,
    kimi,
    mcode,
    omp,
    opencode,
    pi,
    rovo,
)

from .conftest import write_agy_db, write_jsonl, write_mcode_db, write_opencode_db

# ---------------------------------------------------------------- claude


def test_claude_parse_extracts_title_cwd_branch(claude_session: Path) -> None:
    ref = FileRef.from_path(claude_session)
    assert ref is not None
    entry = claude.parse(ref)

    assert entry is not None
    assert entry.id == "aaaaaaaa-1111-2222-3333-444444444444"
    assert entry.title == "帮我把索引层的缓存加上 第二行会被折叠"  # 多行折叠成一行
    assert entry.cwd == "/home/user/IdeaProjects/demo"
    assert entry.git_branch == "feature/atm"
    assert entry.source is Source.CLAUDE


def test_claude_ai_title_wins_over_first_user_message(claude_root: Path) -> None:
    """ai-title 是 CLI 自己生成的，质量比截首条消息高，优先级要更高。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "bbbbbbbb-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "随便问一句"}},
            {"type": "ai-title", "aiTitle": "Add cache layer to index", "sessionId": "bbbbbbbb"},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "Add cache layer to index"


def test_claude_skips_junk_prompts(claude_root: Path) -> None:
    """slash command 的包装和 system-reminder 都不该当标题。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "cccccccc-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "user", "message": {"content": "<command-name>/effort</command-name>"}},
            {
                "type": "user",
                "message": {"content": "<system-reminder>ignore me</system-reminder>"},
            },
            {
                "type": "user",
                "cwd": "/home/user/demo",
                "message": {"content": "真正的第一句话"},
            },
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "真正的第一句话"


def test_claude_tolerates_corrupt_lines(claude_root: Path) -> None:
    """一条脏行不能让整个文件解析失败 —— 这是 CLAUDE.md 明确要求的。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "dddddddd-0000-0000-0000-000000000000.jsonl",
        [
            "{not json at all",
            "[1, 2, 3]",  # 合法 JSON 但不是 dict
            '{"type": "user", "cwd": "/home/user/demo", "message": {"content": "活下来了"}}',
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "活下来了"


def test_claude_falls_back_to_untitled_and_decoded_dir(claude_root: Path) -> None:
    """空会话也要出现在列表里 —— 有 6% 的文件就是这样。"""
    path = write_jsonl(
        claude_root / "-home-user-IdeaProjects-demo" / "eeeeeeee-0000-0000-0000-000000000000.jsonl",
        [{"type": "assistant", "message": {"content": "no user message here"}}],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == UNTITLED
    assert entry.cwd == "/home/user/IdeaProjects/demo"  # 从目录名反解
    assert entry.id == "eeeeeeee-0000-0000-0000-000000000000"  # 从文件名兜底


def test_claude_ignores_oversized_lines(claude_root: Path) -> None:
    """attachment 之类的巨行要跳过，否则 648MB 的文件会拖死冷启动。"""
    huge = json.dumps({"type": "user", "message": {"content": "x" * 200_000}}, ensure_ascii=False)
    path = write_jsonl(
        claude_root / "-home-user-demo" / "ffffffff-0000-0000-0000-000000000000.jsonl",
        [huge, {"type": "user", "cwd": "/home/user/demo", "message": {"content": "小行赢"}}],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "小行赢"


def test_claude_discover_finds_sessions(claude_session: Path, claude_root: Path) -> None:
    refs = list(claude.discover(claude_root))
    assert [r.path for r in refs] == [str(claude_session)]


def test_claude_discover_on_missing_root(tmp_path: Path) -> None:
    assert list(claude.discover(tmp_path / "nope")) == []


def test_decode_project_dir_is_lossy_but_documented() -> None:
    assert claude.decode_project_dir("-home-user-demo") == "/home/user/demo"
    assert claude.decode_project_dir("relative") == "relative"


# ---------------------------------------------------------------- codex


def _codex_file(root: Path, session_id: str, *, extra: list[dict] | None = None) -> Path:
    return write_jsonl(
        root / "2026" / "08" / "12" / f"rollout-2026-08-12T01-46-32-{session_id}.jsonl",
        [
            {
                "timestamp": "2026-08-12T05:46:32.499Z",
                "type": "session_meta",
                "payload": {
                    "session_id": session_id,
                    "id": session_id,
                    "cwd": "/home/user/IdeaProjects/sample-project",
                    "cli_version": "0.147.0",
                    "git": {"branch": "main"},
                },
            },
            *(extra or []),
        ],
    )


def test_codex_parse_reads_session_meta_and_first_user_message(codex_root: Path) -> None:
    path = _codex_file(
        codex_root,
        "00000000-0000-7000-8000-000000000002",
        extra=[
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "修复 recordId 入库重复"},
            }
        ],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.source is Source.CODEX
    assert entry.id == "00000000-0000-7000-8000-000000000002"
    assert entry.title == "修复 recordId 入库重复"
    assert entry.cwd == "/home/user/IdeaProjects/sample-project"
    assert entry.git_branch == "main"


def test_codex_handles_null_git(codex_root: Path) -> None:
    """实测：codex_exec 起的会话 session_meta.git 就是 null。"""
    path = write_jsonl(
        codex_root
        / "2026/08/12"
        / "rollout-2026-08-12T01-46-32-abcdabcd-1111-2222-3333-444444444444.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "session_id": "abcdabcd-1111-2222-3333-444444444444",
                    "cwd": "/tmp/x",
                    "git": None,
                },
            }
        ],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.git_branch is None
    assert entry.title == UNTITLED


def test_codex_accepts_response_item_user_messages(codex_root: Path) -> None:
    """不同 codex 版本对 user 消息有两种写法，两种都要能认。"""
    path = _codex_file(
        codex_root,
        "11111111-1111-1111-1111-111111111111",
        extra=[
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "第二种写法"}],
                },
            }
        ],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "第二种写法"


def test_codex_legacy_index_title_wins(codex_root: Path, tmp_path: Path) -> None:
    """老 session_index.jsonl 的 thread_name 是人类可读标题，优先级最高。"""
    session_id = "00000000-0000-7000-8000-000000000001"
    path = _codex_file(
        codex_root,
        session_id,
        extra=[
            {"type": "event_msg", "payload": {"type": "user_message", "message": "很长的原始提问"}}
        ],
    )
    legacy = write_jsonl(
        tmp_path / "session_index.jsonl",
        [
            {
                "id": session_id,
                "thread_name": "修复文件下载校验",
                "updated_at": "2026-08-03T04:25:09Z",
            }
        ],
    )
    titles = codex.load_legacy_titles(legacy)
    entry = codex.parse(FileRef.from_path(path), titles)
    assert entry is not None
    assert entry.title == "修复文件下载校验"


def test_codex_legacy_index_missing_is_fine(tmp_path: Path) -> None:
    """老索引是可选增强，不是依赖。"""
    assert codex.load_legacy_titles(tmp_path / "nope.jsonl") == {}


def test_codex_id_from_filename_when_meta_missing(codex_root: Path) -> None:
    path = write_jsonl(
        codex_root
        / "2026/08/12"
        / "rollout-2026-08-12T01-46-32-99999999-8888-7777-6666-555555555555.jsonl",
        [{"type": "event_msg", "payload": {"type": "user_message", "message": "没有 meta"}}],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.id == "99999999-8888-7777-6666-555555555555"


def test_codex_discover_walks_date_tree(codex_root: Path) -> None:
    _codex_file(codex_root, "22222222-2222-2222-2222-222222222222")
    refs = list(codex.discover(codex_root))
    assert len(refs) == 1


# ------------------------------------------------- 子 agent 排除 + 会话命名（实测回归）


def test_codex_skips_subagent_rollouts(codex_root: Path) -> None:
    """子 agent 的 rollout 里 session_id 记的是**父线程**的 id。

    实测：sample-crawler 下 7 个不同的文件因此塌成同一个 id，列表里出现 7 条一样的条目，
    resume 时还会撞车。子 agent 不能独立 resume，必须排除。
    """
    path = write_jsonl(
        codex_root / "2026/07/23" / "rollout-2026-07-23T22-42-23-aaaa-1-2-3-4.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "aaaaaaaa-0000-0000-0000-000000000001",
                    "session_id": "ffffffff-9999-9999-9999-999999999999",  # 父线程的
                    "parent_thread_id": "ffffffff-9999-9999-9999-999999999999",
                    "forked_from_id": "ffffffff-9999-9999-9999-999999999999",
                    "thread_source": "subagent",
                    "agent_nickname": "Kepler",
                    "cwd": "/home/user/demo",
                },
            }
        ],
    )
    assert codex.parse(FileRef.from_path(path)) is None


def test_codex_parent_thread_uses_its_own_id(codex_root: Path) -> None:
    """父线程 thread_source=user，正常收录，且用自己的 id。"""
    path = write_jsonl(
        codex_root / "2026/07/23" / "rollout-2026-07-23T22-41-20-bbbb-1-2-3-4.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {
                    "id": "bbbbbbbb-0000-0000-0000-000000000002",
                    "session_id": "bbbbbbbb-0000-0000-0000-000000000002",
                    "thread_source": "user",
                    "cwd": "/home/user/demo",
                },
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "父线程的提问"}},
        ],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.id == "bbbbbbbb-0000-0000-0000-000000000002"
    assert entry.title == "父线程的提问"
    assert entry.one_shot is False


@pytest.mark.parametrize(
    ("meta", "expected_one_shot"),
    [
        ({"source": "exec", "originator": "codex_exec"}, True),
        ({"source": "exec"}, True),
        ({"source": "mcp"}, True),
        ({"originator": "codex_exec"}, True),
        ({"originator": "codex_mcp_server"}, True),
        ({"originator": "codex-mcp-server"}, True),
        ({"source": "cli", "originator": "codex_cli_rs"}, False),
        ({"source": "vscode"}, False),
    ],
)
def test_codex_marks_non_interactive_exec_and_mcp_as_one_shot(
    codex_root: Path, meta: dict[str, object], expected_one_shot: bool
) -> None:
    """codex exec / mcp 带原生非交互元数据，标为 one_shot 沉底；交互式 cli/vscode 不受影响。"""
    sid = "cccccccc-1111-2222-3333-444444444444"
    path = write_jsonl(
        codex_root / "2026/12/06" / f"rollout-2026-12-06T01-00-00-{sid}.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"id": sid, "cwd": "/home/user/demo", **meta},
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "审查这次提交"}},
        ],
    )
    entry = codex.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.one_shot is expected_one_shot


@pytest.mark.parametrize(
    "source_val",
    [
        "subagent",
        {
            "subagent": {
                "thread_spawn": {"parent_thread_id": "ffffffff-0000-0000-0000-000000000000"}
            }
        },
    ],
)
def test_codex_skips_new_schema_subagent_source(codex_root: Path, source_val: object) -> None:
    """新版 codex-rs 把子代理写在 session_meta.source 字段里，同样排除。"""
    sid = "dddddddd-1111-2222-3333-444444444444"
    path = write_jsonl(
        codex_root / "2026/12/06" / f"rollout-2026-12-06T01-00-00-{sid}.jsonl",
        [
            {
                "type": "session_meta",
                "payload": {"id": sid, "cwd": "/home/user/demo", "source": source_val},
            }
        ],
    )
    assert codex.parse(FileRef.from_path(path)) is None


def test_claude_reads_custom_title_as_name(claude_root: Path) -> None:
    """`custom-title` 是**用户手取的名字**，要和推断出来的 title 分开存。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "11112222-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "custom-title", "customTitle": "sample-project", "sessionId": "11112222"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "推断出来的标题"}},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.name == "sample-project"
    assert entry.raw_name == "sample-project"
    assert entry.title == "推断出来的标题"  # 名字不覆盖标题，两者并存


def test_claude_keeps_the_raw_name_next_to_the_cleaned_one(claude_root: Path) -> None:
    """name 是清洗过给人看的；atm restore 认身份要比原文（`# github` 不等于 `github`）。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "33334444-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "custom-title", "customTitle": "# github", "sessionId": "33334444"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "随便问点什么"}},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert (entry.name, entry.raw_name) == ("github", "# github")


def test_claude_latest_raw_name_scans_the_whole_file(claude_root: Path) -> None:
    """头尾窗口看不见中间的改名；atm restore 确认身份时整份扫（codex 复核第四轮）。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "55556666-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "custom-title", "customTitle": "github"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "问点什么"}},
            {"type": "custom-title", "customTitle": "wsl"},
            {"type": "user", "message": {"content": 'type 写成 "custom-title" 的普通消息'}},
        ],
    )
    assert claude.latest_raw_name(str(path)) == "wsl"
    assert claude.latest_raw_name(str(path.with_name("missing.jsonl"))) is None


def test_claude_latest_raw_name_sees_an_escaped_type(tmp_path: Path) -> None:
    """`"\\u0063ustom-title"` 是合法 JSON；预过滤漏掉它就会拿过期名字认身份（codex 复核第五轮）。"""
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"type":"custom-title","customTitle":"github"}\n'
        '{"type":"\\u0063ustom-title","customTitle":"wsl"}\n',
        encoding="utf-8",
    )
    assert claude.latest_raw_name(str(path)) == "wsl"


def test_claude_name_is_none_when_unnamed(claude_session: Path) -> None:
    entry = claude.parse(FileRef.from_path(claude_session))
    assert entry is not None
    assert entry.name is None


def test_named_session_is_searchable_by_name(claude_root: Path) -> None:
    from atm.fuzzy import rank

    path = write_jsonl(
        claude_root / "-home-user-demo" / "33334444-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "custom-title", "customTitle": "sample-project"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "完全无关的标题"}},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert rank([entry], "sample-project"), "按名字应该能搜到"


def test_claude_finds_rename_beyond_head_window(claude_root: Path) -> None:
    """`custom-title` 是用户**改名那一刻**写的，可能远在头部窗口之外。

    实测：14 个命名会话里 4 个的改名在头部 256KB 之外，
    其中一条名叫 ⟨wsl⟩ 的用户在列表里怎么都找不到。
    """
    filler = [{"type": "assistant", "message": {"content": "x" * 900}} for _ in range(500)]
    path = write_jsonl(
        claude_root / "-home-user-demo" / "77778888-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "起初没有名字"}},
            *filler,
            {"type": "custom-title", "customTitle": "wsl"},
        ],
    )
    assert path.stat().st_size > 300_000, "填充不够，没超出头部窗口"
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.name == "wsl"


def test_claude_takes_latest_rename_not_first(claude_root: Path) -> None:
    """改过多次名要用**最后一次**。实测有一条头部读到旧名、最终是新名。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "99990000-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "custom-title", "customTitle": "旧名字"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "正文"}},
            {"type": "custom-title", "customTitle": "新名字"},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.name == "新名字"


def test_claude_takes_latest_ai_title(claude_root: Path) -> None:
    """ai-title 也会反复重写，后写的更贴合会话最终内容。"""
    path = write_jsonl(
        claude_root / "-home-user-demo" / "aaaa1111-0000-0000-0000-000000000000.jsonl",
        [
            {"type": "ai-title", "aiTitle": "早期猜的标题"},
            {"type": "user", "cwd": "/home/user/demo", "message": {"content": "正文"}},
            {"type": "ai-title", "aiTitle": "最终的标题"},
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.title == "最终的标题"


# ---------------------------------------------------------------- pi
#
# ⚠️ 和上面两组不同：pi 的记录形状**照上游文档写的，不是实测语料**
# （见 sources/pi.py 的模块 docstring）。真机跑起来后如果字段对不上，
# 这一组会第一个红 —— 那正是它存在的意义。


def _pi_file(root: Path, session_id: str, *, extra: list[dict | str] | None = None) -> Path:
    return write_jsonl(
        root / "--home-user-IdeaProjects-demo--" / f"2026-09-05T01_20_00_{session_id}.jsonl",
        [
            {
                "type": "session",
                "version": 3,
                "id": session_id,
                "timestamp": "2026-09-05T01:20:00.000Z",
                "cwd": "/home/user/IdeaProjects/demo",
            },
            *(extra or []),
        ],
    )


def _pi_user(text: str, entry_id: str = "a1b2c3d4") -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "parentId": None,
        "timestamp": "2026-09-05T01:20:01.000Z",
        "message": {"role": "user", "content": text},
    }


def test_pi_parse_reads_header_and_first_user_message(pi_root: Path) -> None:
    path = _pi_file(pi_root, "abc12345", extra=[_pi_user("把索引层的缓存加上")])

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.source is Source.PI
    assert entry.id == "abc12345"
    assert entry.title == "把索引层的缓存加上"
    assert entry.cwd == "/home/user/IdeaProjects/demo"
    assert entry.git_branch is None  # schema v3 没有 git 字段


def test_pi_ignores_non_user_roles_as_title(pi_root: Path) -> None:
    """role 枚举比另外两家宽 —— toolResult / bashExecution / compactionSummary
    都不能冒充标题，否则列表里会出现一堆 bash 输出。"""
    noise = [
        {"type": "message", "message": {"role": "toolResult", "content": "exit 0"}},
        {"type": "message", "message": {"role": "bashExecution", "content": "ls -la"}},
        {"type": "message", "message": {"role": "compactionSummary", "content": "用户讨论了 X"}},
        {
            "type": "message",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "好的"}]},
        },
    ]
    path = _pi_file(pi_root, "abc12345", extra=[*noise, _pi_user("真正的第一句")])

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.title == "真正的第一句"


def test_pi_session_info_becomes_name(pi_root: Path) -> None:
    path = _pi_file(
        pi_root,
        "abc12345",
        extra=[
            _pi_user("随便问点什么"),
            {"type": "session_info", "id": "k1l2m3n4", "name": "Refactor auth module"},
        ],
    )

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.name == "Refactor auth module"
    assert entry.raw_name == "Refactor auth module"


def test_pi_takes_latest_rename(pi_root: Path) -> None:
    path = _pi_file(
        pi_root,
        "abc12345",
        extra=[
            _pi_user("随便问点什么"),
            {"type": "session_info", "name": "旧名字"},
            {"type": "session_info", "name": "新名字"},
        ],
    )

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.name == "新名字"
    assert entry.raw_name == "新名字"  # 原文和清洗后的名字必须来自同一次改名


def test_pi_latest_raw_name_scans_the_whole_file(pi_root: Path) -> None:
    path = _pi_file(
        pi_root,
        "abc12345",
        extra=[
            {"type": "session_info", "name": "github"},
            _pi_user("随便问点什么"),
            {"type": "session_info", "name": "wsl"},
        ],
    )
    assert pi.latest_raw_name(str(path)) == "wsl"


def test_pi_latest_raw_name_sees_an_escaped_type(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"type":"session_info","name":"github"}\n{"type":"\\u0073ession_info","name":"wsl"}\n',
        encoding="utf-8",
    )
    assert pi.latest_raw_name(str(path)) == "wsl"


def test_latest_raw_name_survives_a_pathologically_nested_line(tmp_path: Path) -> None:
    """嵌套上万层的一行 JSON 会让 json.loads 抛 RecursionError。

    整次恢复不能被一行这样的记录带走（2026-09-15 codex 复核第六轮）。
    """
    nested = '{"a":' * 20000 + '"\\u0061"' + "}" * 20000
    path = tmp_path / "s.jsonl"
    path.write_text(
        '{"type":"custom-title","customTitle":"github"}\n' + nested + "\n", encoding="utf-8"
    )
    assert claude.latest_raw_name(str(path)) == "github"
    assert pi.latest_raw_name(str(path)) is None


def test_pi_tolerates_corrupt_lines(pi_root: Path) -> None:
    path = _pi_file(pi_root, "abc12345", extra=["{ 不是 json", _pi_user("脏行后面的正常消息")])

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.title == "脏行后面的正常消息"


def test_pi_falls_back_to_filename_id_and_decoded_dir(pi_root: Path) -> None:
    """header 整行坏掉时也不能让这条会话从列表里消失。"""
    path = write_jsonl(
        pi_root / "--home-user-IdeaProjects-demo--" / "2026-09-05T01_20_00_deadbeef.jsonl",
        [_pi_user("没有 header 的会话")],
    )

    entry = pi.parse(FileRef.from_path(path))

    assert entry is not None
    assert entry.id == "deadbeef"
    assert entry.cwd == "/home/user/IdeaProjects/demo"
    assert entry.title == "没有 header 的会话"


def test_pi_untitled_when_no_user_message(pi_root: Path) -> None:
    entry = pi.parse(FileRef.from_path(_pi_file(pi_root, "abc12345")))
    assert entry is not None
    assert entry.title == UNTITLED


def test_pi_discover_finds_sessions(pi_root: Path) -> None:
    _pi_file(pi_root, "abc12345")
    assert len(list(pi.discover(pi_root))) == 1


def test_pi_discover_on_missing_root(tmp_path: Path) -> None:
    assert list(pi.discover(tmp_path / "nope")) == []


def test_pi_decode_project_dir_strips_the_double_dashes() -> None:
    assert pi.decode_project_dir("--home-user-myapp--") == "/home/user/myapp"
    # 形状对不上就原样返回，别拼出一个假路径
    assert pi.decode_project_dir("weird") == "weird"


def test_pi_id_from_filename_rejects_garbage() -> None:
    assert pi.parse.__module__.endswith("pi")  # 防止 import 写错指到别的模块
    assert pi._id_from_filename("2026-09-05T01_20_00_abc123") == "abc123"
    assert pi._id_from_filename("") == ""


# ---------------------------------------------------------------- Gemini CLI
#
# 语料形状逆向自本机真实会话（gemini-cli 0.58.0）：追加式 jsonl，第 1 行元数据，
# 之后既有 `$set` 批量写入也有裸消息记录；首条 user 是注入的 <session_context>。
# 这里全部用合成语料，不读真实的 ~/.gemini。

_GEMINI_CWD = "/home/user/IdeaProjects/demo"
_GEMINI_HASH = hashlib.sha256(_GEMINI_CWD.encode()).hexdigest()
_GEMINI_UUID = "5953006d-7511-4da5-97d7-9e15e9789c36"


def _gemini_registry(root: Path, mapping: dict[str, str]) -> None:
    root.parent.mkdir(parents=True, exist_ok=True)
    (root.parent / "projects.json").write_text(json.dumps({"projects": mapping}), encoding="utf-8")


def _gemini_context(cwd: str = _GEMINI_CWD) -> dict:
    text = (
        "<session_context>\nThis is the Gemini CLI.\n"
        f"- **Workspace Directories:**\n  - {cwd}\n"
        "- **Directory Structure:**\n</session_context>"
    )
    return {"id": "m0", "timestamp": "2026-09-06T16:23:36.651Z", "type": "user",
            "content": [{"text": text}]}  # fmt: skip


def _gemini_user(text: str) -> dict:
    return {"id": "m1", "timestamp": "2026-09-06T16:24:00.000Z", "type": "user",
            "content": [{"text": text}]}  # fmt: skip


def _gemini_file(
    root: Path,
    *,
    project: str = "demo",
    session_id: str = _GEMINI_UUID,
    project_hash: str = _GEMINI_HASH,
    records: list[dict | str] | None = None,
) -> Path:
    meta = {
        "sessionId": session_id,
        "projectHash": project_hash,
        "startTime": "2026-09-06T16:23:36.651Z",
        "lastUpdated": "2026-09-06T16:24:00.000Z",
        "kind": "main",
    }
    return write_jsonl(
        root / project / "chats" / f"session-2026-09-06T16-23-{session_id[:8]}.jsonl",
        [meta, *(records or [])],
    )


def test_gemini_reads_both_batched_and_bare_message_records(gemini_root: Path) -> None:
    """真实文件里用户后来的话是**裸记录**，只认 $set 会把它们全漏掉。"""
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    path = _gemini_file(
        gemini_root,
        records=[
            {"$set": {"messages": [_gemini_context()], "lastUpdated": "x"}},
            _gemini_user("把索引层的缓存加上"),
        ],
    )

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None
    assert entry.source is Source.GEMINI
    assert entry.id == _GEMINI_UUID  # 完整 UUID，resume 要用
    assert entry.title == "把索引层的缓存加上"  # 不是注入的 session_context
    assert entry.cwd == _GEMINI_CWD
    assert entry.git_branch is None


def test_gemini_falls_back_to_session_context_for_cwd(gemini_root: Path) -> None:
    """注册表里没有这个目录标识时，从 <session_context> 里捞 cwd。"""
    path = _gemini_file(
        gemini_root,
        project="unknown-identifier",
        records=[{"$set": {"messages": [_gemini_context(), _gemini_user("你好")]}}],
    )

    entry = gemini.parse(FileRef.from_path(path), {})

    assert entry is not None and entry.cwd == _GEMINI_CWD and entry.title == "你好"


def test_gemini_skips_sessions_with_unresolvable_cwd(gemini_root: Path) -> None:
    """从 Windows 迁来的旧会话就是这种：目录名是哈希、文件里也没有上下文。

    列出来只会让用户白按一次（gemini 的 resume 按项目隔离），所以直接丢弃。
    """
    path = _gemini_file(
        gemini_root, project="a" * 64, records=[{"$set": {"messages": [_gemini_user("孤儿会话")]}}]
    )

    assert gemini.parse(FileRef.from_path(path), {}) is None


def test_gemini_rejects_registry_cwd_that_contradicts_project_hash(gemini_root: Path) -> None:
    """注册表可变，projectHash 是写会话时算的。对不上就不信注册表。"""
    _gemini_registry(gemini_root, {"/somewhere/else": "demo"})
    path = _gemini_file(
        gemini_root, records=[{"$set": {"messages": [_gemini_context(), _gemini_user("你好")]}}]
    )

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None and entry.cwd == _GEMINI_CWD  # 退回上下文里的那个


def test_gemini_rejects_id_that_cannot_resume(gemini_root: Path) -> None:
    """findSession 是完整 UUID 精确比对；拼一个 8 位的 id 出来一定 resume 不了。"""
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    path = _gemini_file(
        gemini_root, session_id="5953006d", records=[{"$set": {"messages": [_gemini_user("hi")]}}]
    )

    assert gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root)) is None


def test_gemini_untitled_when_only_injected_context(gemini_root: Path) -> None:
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    path = _gemini_file(gemini_root, records=[{"$set": {"messages": [_gemini_context()]}}])

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None and entry.title == UNTITLED


def test_gemini_ignores_non_user_message_types(gemini_root: Path) -> None:
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    noise = [
        {"id": "n1", "type": "gemini", "content": [{"text": "模型的回答"}]},
        {"id": "n2", "type": "info", "content": "系统提示"},
        {"id": "n3", "type": "error", "content": "出错了"},
    ]
    path = _gemini_file(gemini_root, records=[*noise, _gemini_user("真正的第一句")])

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None and entry.title == "真正的第一句"


def test_gemini_reads_legacy_single_object_json(gemini_root: Path) -> None:
    """0.58 之前写的是整个一个 JSON 对象，content 是裸字符串。"""
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    path = gemini_root / "demo" / "chats" / "session-2026-01-06T14-50-5953006d.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "sessionId": _GEMINI_UUID,
                "projectHash": _GEMINI_HASH,
                "startTime": "2026-01-06T14:50:00.000Z",
                "lastUpdated": "2026-01-06T15:00:00.000Z",
                "messages": [{"id": "m1", "type": "user", "content": "旧格式的第一句"}],
            }
        ),
        encoding="utf-8",
    )

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None and entry.title == "旧格式的第一句" and entry.cwd == _GEMINI_CWD


def test_gemini_tolerates_corrupt_lines(gemini_root: Path) -> None:
    _gemini_registry(gemini_root, {_GEMINI_CWD: "demo"})
    path = _gemini_file(
        gemini_root,
        records=["{ 不是 json", {"$set": "也不是字典"}, _gemini_user("脏行后面的正常消息")],
    )

    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))

    assert entry is not None and entry.title == "脏行后面的正常消息"


def test_gemini_discover_only_scans_the_chats_directory(gemini_root: Path) -> None:
    """tmp/<项目>/ 下面还有 logs/ 和 tool-outputs/，不能捞进来。"""
    _gemini_file(gemini_root)
    for noise in ("logs/session-fake.jsonl", "tool-outputs/session-fake.jsonl", "logs.json"):
        p = gemini_root / "demo" / noise
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}", encoding="utf-8")

    found = [Path(ref.path).name for ref in gemini.discover(gemini_root)]

    assert found == [f"session-2026-09-06T16-23-{_GEMINI_UUID[:8]}.jsonl"]


def test_gemini_missing_root_and_registry_are_quiet(tmp_path: Path) -> None:
    assert list(gemini.discover(tmp_path / "nope")) == []
    assert gemini.load_registry(tmp_path / "nope") == {}


def test_source_roots_has_a_field_for_every_source(tmp_path: Path) -> None:
    """SourceRoots 必须按 Source 统一寻址，并兼容旧的 *_root 具名参数。"""
    from atm.index import SourceRoots

    empty = SourceRoots()
    for source in Source:
        assert empty.for_source(source) is None

    mapping = {source: tmp_path / source.value for source in Source}
    roots = SourceRoots(roots=mapping)
    for source in Source:
        assert roots.for_source(source) == mapping[source]

    legacy = SourceRoots(
        claude_root=tmp_path / "c",
        codex_root=tmp_path / "x",
        codex_legacy_index=tmp_path / "legacy.jsonl",
        pi_root=tmp_path / "p",
        gemini_root=tmp_path / "g",
        opencode_root=tmp_path / "o",
        agy_root=tmp_path / "a",
    )
    assert legacy.claude_root == tmp_path / "c"
    assert legacy.codex_root == tmp_path / "x"
    assert legacy.codex_legacy_index == tmp_path / "legacy.jsonl"
    assert legacy.pi_root == tmp_path / "p"
    assert legacy.gemini_root == tmp_path / "g"
    assert legacy.opencode_root == tmp_path / "o"
    assert legacy.agy_root == tmp_path / "a"


# ---------------------------------------------------------------- opencode
#
# 形状逆向自本机真实库（opencode 1.18.29）：所有会话在一个 SQLite 库里，
# session 表直接带 id / directory(cwd) / title，不用从消息里猜标题。

_OC_ID = "ses_f884ca0eeffeIrW7qezlXTfA2D"


def test_opencode_reads_the_session_table_directly(opencode_root: Path) -> None:
    write_opencode_db(opencode_root, [{"id": _OC_ID, "title": "把索引层的缓存加上"}])

    sessions = opencode.load_sessions(opencode_root)
    refs = list(opencode.discover(opencode_root, sessions))
    assert len(refs) == 1
    entry = opencode.parse(refs[0], sessions)

    assert entry is not None
    assert entry.source is Source.OPENCODE
    assert entry.id == _OC_ID
    assert entry.title == "把索引层的缓存加上"  # 上游给的标题，不用猜
    assert entry.cwd == "/home/user/demo"
    assert entry.git_branch is None
    assert entry.updated_at.timestamp() == 1788714639780 / 1000  # 库里是毫秒


def test_opencode_falls_back_to_first_user_text_when_title_is_placeholder(
    opencode_root: Path,
) -> None:
    """会话报错/中断时 title 停在 `New session - <iso>`，那不是标题。"""
    write_opencode_db(
        opencode_root,
        [{"id": _OC_ID, "title": "New session - 2026-09-06T17:10:39.122Z"}],
        [
            {"session_id": _OC_ID, "role": "user", "text": "真正的第一句"},
            {"session_id": _OC_ID, "role": "assistant", "text": "模型的回答"},
        ],
    )

    sessions = opencode.load_sessions(opencode_root)
    entry = opencode.parse(next(opencode.discover(opencode_root, sessions)), sessions)

    assert entry is not None and entry.title == "真正的第一句"


def test_opencode_untitled_when_nothing_usable(opencode_root: Path) -> None:
    write_opencode_db(opencode_root, [{"id": _OC_ID, "title": None}])

    sessions = opencode.load_sessions(opencode_root)
    entry = opencode.parse(next(opencode.discover(opencode_root, sessions)), sessions)

    assert entry is not None and entry.title == UNTITLED


def test_opencode_excludes_sub_agent_sessions(opencode_root: Path) -> None:
    """parent_id 非空 = 子 agent 开的，不是用户的对话。"""
    write_opencode_db(
        opencode_root,
        [
            {"id": _OC_ID, "title": "用户的会话"},
            {"id": "ses_child", "title": "子 agent", "parent_id": _OC_ID},
        ],
    )

    assert list(opencode.load_sessions(opencode_root)) == [_OC_ID]


def test_opencode_skips_sessions_without_cwd(opencode_root: Path) -> None:
    write_opencode_db(opencode_root, [{"id": _OC_ID, "directory": "", "title": "无目录"}])

    sessions = opencode.load_sessions(opencode_root)
    assert opencode.parse(next(opencode.discover(opencode_root, sessions)), sessions) is None


def test_opencode_ref_path_is_per_session_so_the_cache_is_fine_grained(
    opencode_root: Path,
) -> None:
    """一个库装所有会话，但缓存要按会话失效 —— 路径带 id、指纹用该行的 time_updated。"""
    write_opencode_db(
        opencode_root,
        [
            {"id": "ses_a", "time_updated": 1000},
            {"id": "ses_b", "time_updated": 2000},
        ],
    )

    refs = {Path(r.path).name.split("#")[1]: r for r in opencode.discover(opencode_root)}

    assert set(refs) == {"ses_a", "ses_b"}
    assert refs["ses_a"].fingerprint != refs["ses_b"].fingerprint
    assert all(str(opencode_root / "opencode.db") in r.path for r in refs.values())


def test_opencode_size_comes_from_the_parts(opencode_root: Path) -> None:
    write_opencode_db(
        opencode_root,
        [{"id": _OC_ID, "title": "t"}],
        [{"session_id": _OC_ID, "text": "x" * 100}],
    )

    ref = next(opencode.discover(opencode_root))

    assert ref.size_bytes > 100  # part.data 是 JSON，比正文长一点


def test_opencode_missing_or_broken_db_is_quiet(opencode_root: Path, tmp_path: Path) -> None:
    assert opencode.load_sessions(tmp_path / "nope") == {}
    opencode_root.mkdir(parents=True, exist_ok=True)
    (opencode_root / "opencode.db").write_text("这不是 sqlite", encoding="utf-8")
    assert opencode.load_sessions(opencode_root) == {}
    assert list(opencode.discover(opencode_root)) == []


def test_opencode_never_writes_to_the_database(opencode_root: Path) -> None:
    """硬规则第 1 条：别人的会话数据只读。连接是 mode=ro，写入必须失败。"""
    import sqlite3

    db = write_opencode_db(opencode_root, [{"id": _OC_ID, "title": "t"}])
    before = db.read_bytes()

    conn = opencode._connect(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM session")
    conn.close()

    list(opencode.discover(opencode_root))
    assert db.read_bytes() == before


# ---------------------------------------------------------------- Antigravity CLI (agy)
#
# 形状逆向自真机实测（~/.gemini/antigravity-cli/conversation_summaries.db）：
# SQLite 主索引 + brain/<id>/.system_generated/logs/transcript.jsonl + conversations/<id>.db。

_AGY_ID = "d3b07384-d113-4ec6-9f22-112233445566"


def test_agy_reads_conversation_summaries_directly(agy_root: Path) -> None:
    from datetime import UTC, datetime

    write_agy_db(
        agy_root,
        [
            {
                "conversation_id": _AGY_ID,
                "title": "把 agy 会话源接进来",
                "workspace_uris": '["file:///home/user/my%20project"]',
                "last_modified_time": "2026-11-13 04:20:22.902731278+00:00",
            }
        ],
    )

    sessions = agy.load_sessions(agy_root)
    refs = list(agy.discover(agy_root, sessions))
    assert len(refs) == 1
    assert refs[0].mtime_ns % 1_000_000_000 == 902_731_278

    entry = agy.parse(refs[0], sessions)
    assert entry is not None
    assert entry.source is Source.AGY
    assert entry.id == _AGY_ID
    assert entry.title == "把 agy 会话源接进来"
    assert entry.cwd == "/home/user/my project"
    assert entry.git_branch is None
    assert entry.name is None
    assert entry.updated_at == datetime(2026, 11, 13, 4, 20, 22, 902731, tzinfo=UTC)


def test_agy_falls_back_to_preview_and_transcript_unwrapping_user_request(agy_root: Path) -> None:
    """title 为空时先退回 preview；两者皆空时扫 transcript.jsonl 并剥开 <USER_REQUEST> 外壳。"""
    id_preview = "11111111-2222-3333-4444-555555555555"
    id_transcript = "66666666-7777-8888-9999-000000000000"
    write_agy_db(
        agy_root,
        [
            {"conversation_id": id_preview, "title": "   ", "preview": "预览里的标题"},
            {"conversation_id": id_transcript, "title": None, "preview": ""},
        ],
        transcripts={
            id_transcript: [
                "{not valid json",
                {"type": "PLANNER_RESPONSE", "content": "模型的回复不该当标题"},
                {
                    "type": "USER_INPUT",
                    "content": (
                        "<USER_REQUEST>\n<command-name>/compact</command-name>\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-13\n"
                        "</ADDITIONAL_METADATA>"
                    ),
                },
                {
                    "type": "USER_INPUT",
                    "content": (
                        "<USER_REQUEST>\n修复索引缓存碰撞\n第二行折叠\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-11-13\n"
                        "</ADDITIONAL_METADATA>"
                    ),
                },
            ]
        },
    )

    sessions = agy.load_sessions(agy_root)
    entries = {
        e.id: e
        for ref in agy.discover(agy_root, sessions)
        if (e := agy.parse(ref, sessions)) is not None
    }

    assert entries[id_preview].title == "预览里的标题"
    assert entries[id_transcript].title == "修复索引缓存碰撞 第二行折叠"


def test_agy_untitled_when_nothing_usable(agy_root: Path) -> None:
    write_agy_db(
        agy_root,
        [{"conversation_id": _AGY_ID, "title": None, "preview": None}],
        transcripts={_AGY_ID: [{"type": "PLANNER_RESPONSE", "content": "只有模型回复"}]},
    )

    sessions = agy.load_sessions(agy_root)
    entry = agy.parse(next(agy.discover(agy_root, sessions)), sessions)

    assert entry is not None and entry.title == UNTITLED
    # 老 schema 缺少 last_user_input_step_index 列时保守返回 False，绝不误判
    assert entry.one_shot is False


def test_agy_marks_untitled_headless_sessions_as_one_shot(agy_root: Path) -> None:
    """title 为空且 last_user_input_step_index < 0 的顶层会话标为 one_shot；有标题或 >=0 均不标。"""
    import sqlite3

    db = write_agy_db(
        agy_root,
        [
            {"conversation_id": "named_interactive", "title": "wsl", "preview": "wsl"},
            {"conversation_id": "named_no_step", "title": "pinned", "preview": "pinned"},
            {"conversation_id": "new_interactive", "title": "", "preview": "刚问了一句"},
            {"conversation_id": "oneshot_headless", "title": "", "preview": "调用 read_file 读取…"},
            {"conversation_id": "oneshot_blank_title", "title": "   ", "preview": "空测试"},
        ],
    )
    conn = sqlite3.connect(db)
    conn.execute(
        "ALTER TABLE conversation_summaries"
        " ADD COLUMN last_user_input_step_index INTEGER DEFAULT -1"
    )
    conn.execute(
        "UPDATE conversation_summaries SET last_user_input_step_index = 2007"
        " WHERE conversation_id = 'named_interactive'"
    )
    conn.execute(
        "UPDATE conversation_summaries SET last_user_input_step_index = -1"
        " WHERE conversation_id = 'named_no_step'"
    )
    conn.execute(
        "UPDATE conversation_summaries SET last_user_input_step_index = 0"
        " WHERE conversation_id = 'new_interactive'"
    )
    conn.execute(
        "UPDATE conversation_summaries SET last_user_input_step_index = -1"
        " WHERE conversation_id IN ('oneshot_headless', 'oneshot_blank_title')"
    )
    conn.commit()
    conn.close()

    sessions = agy.load_sessions(agy_root)
    entries = {
        e.id: e
        for ref in agy.discover(agy_root, sessions)
        if (e := agy.parse(ref, sessions)) is not None
    }
    assert entries["named_interactive"].one_shot is False
    assert entries["named_no_step"].one_shot is False
    assert entries["new_interactive"].one_shot is False
    assert entries["oneshot_headless"].one_shot is True
    assert entries["oneshot_blank_title"].one_shot is True


def test_agy_excludes_subagent_and_invalid_id_sessions(agy_root: Path) -> None:
    """parent_conversation_id 非空或 nesting_depth > 0 都是子代理；非法 ID 也丢弃。"""
    write_agy_db(
        agy_root,
        [
            {"conversation_id": _AGY_ID, "title": "顶层会话"},
            {
                "conversation_id": "child-by-parent",
                "title": "子代理 A",
                "parent_conversation_id": _AGY_ID,
                "nesting_depth": 0,
            },
            {
                "conversation_id": "child-by-depth",
                "title": "子代理 B",
                "parent_conversation_id": "",
                "nesting_depth": 1,
            },
            {"conversation_id": "", "title": "空 ID"},
            {"conversation_id": "bad id", "title": "含空白"},
            {"conversation_id": "bad\x07id", "title": "含控制字符"},
        ],
    )

    assert list(agy.load_sessions(agy_root)) == [_AGY_ID]


def test_agy_zero_timestamp_falls_back_or_skips(agy_root: Path) -> None:
    """零值 '0001-01-01 00:00:00+00:00' 依次回退 last_user_input_time / 文件 mtime，全无则跳过。"""
    import os

    write_agy_db(
        agy_root,
        [
            {
                "conversation_id": "ses_input_time",
                "last_modified_time": "0001-01-01 00:00:00+00:00",
                "last_user_input_time": "2026-11-13T05:00:00.123456789Z",
            },
            {
                "conversation_id": "ses_conv_db",
                "last_modified_time": "0001-01-01 00:00:00+00:00",
                "last_user_input_time": "0001-01-01 00:00:00+00:00",
            },
            {
                "conversation_id": "ses_transcript",
                "last_modified_time": "0001-01-01 00:00:00+00:00",
                "last_user_input_time": "0001-01-01 00:00:00+00:00",
            },
            {
                "conversation_id": "ses_nowhere",
                "last_modified_time": "0001-01-01 00:00:00+00:00",
                "last_user_input_time": "0001-01-01 00:00:00+00:00",
            },
        ],
        transcripts={"ses_transcript": [{"type": "USER_INPUT", "content": "hi"}]},
    )
    conv_db = agy_root / "conversations" / "ses_conv_db.db"
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    conv_db.write_bytes(b"sqlite-bytes")
    os.utime(conv_db, ns=(1_760_000_000_111_222_333, 1_760_000_000_111_222_333))

    transcript = (
        agy_root / "brain" / "ses_transcript" / ".system_generated" / "logs" / "transcript.jsonl"
    )
    os.utime(transcript, ns=(1_750_000_000_444_555_666, 1_750_000_000_444_555_666))

    refs = {r.path.rpartition("#")[2]: r for r in agy.discover(agy_root)}

    assert set(refs) == {"ses_input_time", "ses_conv_db", "ses_transcript"}
    assert refs["ses_input_time"].mtime_ns % 1_000_000_000 == 123_456_789
    assert refs["ses_conv_db"].mtime_ns == 1_760_000_000_111_222_333
    assert refs["ses_transcript"].mtime_ns == 1_750_000_000_444_555_666


def test_agy_skips_sessions_without_valid_cwd(agy_root: Path) -> None:
    write_agy_db(
        agy_root,
        [
            {"conversation_id": "empty_arr", "workspace_uris": "[]"},
            {"conversation_id": "null_uris", "workspace_uris": None},
            {"conversation_id": "non_file", "workspace_uris": '["https://example.com/repo"]'},
            {"conversation_id": "bad_json", "workspace_uris": "{not-json"},
        ],
    )

    sessions = agy.load_sessions(agy_root)
    refs = list(agy.discover(agy_root, sessions))
    assert len(refs) == 4
    assert all(agy.parse(ref, sessions) is None for ref in refs)


def test_agy_ref_path_and_size_bytes_granularity(agy_root: Path) -> None:
    """合成路径 `<db>#<id>` 提供单会话粒度指纹；体积优先取 conversations/<id>.db。"""
    write_agy_db(
        agy_root,
        [
            {
                "conversation_id": "ses_a",
                "last_modified_time": "2026-11-13 04:20:22.100000000+00:00",
            },
            {
                "conversation_id": "ses_b",
                "last_modified_time": "2026-11-13 04:20:22.200000000+00:00",
            },
            {
                "conversation_id": "ses_c",
                "last_modified_time": "2026-11-13 04:20:22.300000000+00:00",
            },
        ],
        transcripts={
            "ses_a": [{"type": "USER_INPUT", "content": "short"}],
            "ses_b": [{"type": "USER_INPUT", "content": "x" * 200}],
        },
    )
    conv_db = agy_root / "conversations" / "ses_a.db"
    conv_db.parent.mkdir(parents=True, exist_ok=True)
    conv_db.write_bytes(b"0" * 4096)

    refs = {r.path.rpartition("#")[2]: r for r in agy.discover(agy_root)}

    assert set(refs) == {"ses_a", "ses_b", "ses_c"}
    assert refs["ses_a"].path == f"{agy_root / 'conversation_summaries.db'}#ses_a"
    assert refs["ses_a"].fingerprint != refs["ses_b"].fingerprint
    assert refs["ses_a"].size_bytes == 4096
    assert refs["ses_b"].size_bytes > 200
    assert refs["ses_c"].size_bytes == 0


def test_agy_missing_or_broken_db_is_quiet(agy_root: Path, tmp_path: Path) -> None:
    assert agy.load_sessions(tmp_path / "nope") == {}
    assert list(agy.discover(tmp_path / "nope")) == []

    agy_root.mkdir(parents=True, exist_ok=True)
    (agy_root / "conversation_summaries.db").write_text("这不是 sqlite", encoding="utf-8")
    assert agy.load_sessions(agy_root) == {}
    assert list(agy.discover(agy_root)) == []


def test_agy_never_writes_to_the_database(agy_root: Path) -> None:
    """硬规则第 1 条：连接必须用 mode=ro 打开，写入抛 OperationalError。"""
    import sqlite3

    db = write_agy_db(agy_root, [{"conversation_id": _AGY_ID, "title": "只读检查"}])
    before = db.read_bytes()

    conn = agy._connect(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM conversation_summaries")
    conn.close()

    list(agy.discover(agy_root))
    assert db.read_bytes() == before


def test_agy_default_root_honors_atm_agy_dir_env(tmp_path: Path, monkeypatch) -> None:
    """`ATM_AGY_DIR` 覆盖 agy 根目录，支持动态生效和 `~` 展开。"""
    monkeypatch.delenv("ATM_AGY_DIR", raising=False)
    assert agy.default_root() == agy.DEFAULT_ROOT

    custom = tmp_path / "custom-agy-root"
    write_agy_db(custom, [{"conversation_id": _AGY_ID, "title": "自定义目录里的会话"}])
    monkeypatch.setenv("ATM_AGY_DIR", str(custom))

    assert agy.default_root() == custom
    sessions = agy.load_sessions()
    refs = list(agy.discover(sessions=sessions))
    assert len(refs) == 1
    entry = agy.parse(refs[0], sessions)
    assert entry is not None and entry.title == "自定义目录里的会话"

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ATM_AGY_DIR", "~/custom-agy-root")
    assert agy.default_root() == custom


def test_opencode_default_root_honors_opencode_data_dir_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`OPENCODE_DATA_DIR` 动态覆盖 opencode 根目录，未设时回退 `DEFAULT_ROOT`。"""
    monkeypatch.delenv("OPENCODE_DATA_DIR", raising=False)
    assert opencode.default_root() == opencode.DEFAULT_ROOT

    custom = tmp_path / "custom-opencode-root"
    write_opencode_db(custom, [{"id": _OC_ID, "title": "自定义 opencode 目录"}])
    monkeypatch.setenv("OPENCODE_DATA_DIR", f"{custom},{tmp_path / 'ignored'}")

    assert opencode.default_root() == custom
    sessions = opencode.load_sessions()
    refs = list(opencode.discover(sessions=sessions))
    assert len(refs) == 1
    entry = opencode.parse(refs[0], sessions)
    assert entry is not None and entry.title == "自定义 opencode 目录"


# ---------------------------------------------------------------- Grok Build


def test_grok_discover_and_parse_sessions_and_archive(grok_root: Path) -> None:
    s1 = grok_root / "sessions" / "encoded-proj" / "019f6af2-18b0-7673-958e-d25be650e172"
    s1.mkdir(parents=True)
    (s1 / "summary.json").write_text(
        json.dumps(
            {
                "info": {
                    "id": "019f6af2-18b0-7673-958e-d25be650e172",
                    "cwd": "/home/user/grok-app",
                },
                "generated_title": "修复 Grok 编译脚本",
                "session_summary": "fallback summary",
                "created_at": "2026-07-16T12:00:00Z",
                "last_active_at": "2026-07-16T12:05:00Z",
            }
        ),
        encoding="utf-8",
    )
    (s1 / "chat_history.jsonl").write_text('{"type":"user","content":"hi"}\n', encoding="utf-8")

    s2 = grok_root / "archived_sessions" / "proj2" / "sess-archived-2"
    s2.mkdir(parents=True)
    (s2 / "summary.json").write_text(
        json.dumps(
            {
                "info": {"id": "sess-archived-2", "cwd": "/home/user/old"},
                "session_summary": "归档摘要标题",
                "updated_at": 1784203500000,
            }
        ),
        encoding="utf-8",
    )
    # 不在 sessions / archived_sessions 下的 summary.json 必须忽略
    stray = grok_root / "other" / "x"
    stray.mkdir(parents=True)
    (stray / "summary.json").write_text(
        json.dumps({"info": {"id": "stray-1", "cwd": "/tmp"}}), encoding="utf-8"
    )

    refs = list(grok.discover(grok_root))
    assert len(refs) == 2
    entries = {e.id: e for ref in refs if (e := grok.parse(ref)) is not None}
    assert set(entries) == {"019f6af2-18b0-7673-958e-d25be650e172", "sess-archived-2"}
    e1 = entries["019f6af2-18b0-7673-958e-d25be650e172"]
    assert e1.source is Source.GROK
    assert e1.title == "修复 Grok 编译脚本"
    assert e1.cwd == "/home/user/grok-app"
    assert e1.updated_at.year == 2026 and e1.updated_at.minute == 5
    assert entries["sess-archived-2"].title == "归档摘要标题"


def test_grok_rejects_malformed_or_invalid_id_or_missing_cwd(grok_root: Path) -> None:
    bad_json = grok_root / "sessions" / "p" / "bad" / "summary.json"
    bad_json.parent.mkdir(parents=True)
    bad_json.write_text("{broken", encoding="utf-8")
    assert grok.parse(FileRef.from_path(bad_json)) is None

    bad_id = grok_root / "sessions" / "p" / "evil" / "summary.json"
    bad_id.parent.mkdir(parents=True)
    bad_id.write_text(
        json.dumps({"info": {"id": "../evil;rm", "cwd": "/tmp"}, "generated_title": "x"}),
        encoding="utf-8",
    )
    assert grok.parse(FileRef.from_path(bad_id)) is None

    no_cwd = grok_root / "sessions" / "p" / "nocwd" / "summary.json"
    no_cwd.parent.mkdir(parents=True)
    no_cwd.write_text(json.dumps({"info": {"id": "valid-1"}}), encoding="utf-8")
    assert grok.parse(FileRef.from_path(no_cwd)) is None


# ---------------------------------------------------------------- MiniMax Code (mcode)


def test_mcode_filters_visible_root_sessions_and_reads_readonly(mcode_root: Path) -> None:
    import sqlite3

    db = write_mcode_db(
        mcode_root,
        [
            {"session_id": "mvs_public", "title": "修复 mcode 路由", "workspace_dir": "/work/app"},
            {"session_id": "mvs_child", "parent_session_id": "mvs_public"},
            {"session_id": "mvs_hidden", "visibility": "hidden"},
            {"session_id": "mvs_archived", "archived": 1},
            {"session_id": "mvs_cron", "session_kind": "cron"},
            {"session_id": "mvs_peek", "session_kind": "peek"},
            {"session_id": "bad/id", "title": "非法 ID"},
            {"session_id": "mvs_nocwd", "workspace_dir": ""},
        ],
        message_rows=[
            {"session_id": "mvs_public", "data_json": '{"msg_content":"hello world"}'},
        ],
    )
    before = db.read_bytes()

    sessions = mcode.load_sessions(mcode_root)
    assert set(sessions) == {"mvs_public", "mvs_nocwd"}
    refs = list(mcode.discover(mcode_root, sessions))
    entries = [e for ref in refs if (e := mcode.parse(ref, sessions)) is not None]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.source is Source.MCODE
    assert entry.id == "mvs_public"
    assert entry.title == "修复 mcode 路由"
    assert entry.cwd == "/work/app"
    assert entry.size_bytes > 0
    assert entry.path == f"{db}#mvs_public"

    conn = mcode._connect(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM local_runtime_sessions")
    conn.close()
    assert db.read_bytes() == before


def test_mcode_default_root_env_precedence_and_broken_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MINIMAX_DATA_DIR", raising=False)
    monkeypatch.delenv("MAVIS_DATA_DIR", raising=False)
    assert mcode.default_root() == mcode.DEFAULT_ROOT

    mavis_dir = tmp_path / "mavis"
    minimax_dir = tmp_path / "minimax-custom"
    monkeypatch.setenv("MAVIS_DATA_DIR", str(mavis_dir))
    assert mcode.default_root() == mavis_dir
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(minimax_dir))
    assert mcode.default_root() == minimax_dir

    broken = tmp_path / "broken" / "v2" / "sqlite" / "runtime-state.sqlite"
    broken.parent.mkdir(parents=True)
    broken.write_text("not sqlite", encoding="utf-8")
    assert mcode.load_sessions(tmp_path / "broken") == {}


# ---------------------------------------------------------------- Kimi Code


def test_kimi_discover_and_parse_filters_archived_and_child(
    kimi_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s1 = kimi_root / "sessions" / "wd_proj" / "session-1"
    (s1 / "agents" / "main").mkdir(parents=True)
    (s1 / "state.json").write_text(
        json.dumps(
            {
                "title": "重构 Kimi 插件",
                "lastPrompt": "原始问题",
                "cwd": "/work/kimi-proj",
                "createdAt": 1700000000000,
                "updatedAt": 1700000005000,
            }
        ),
        encoding="utf-8",
    )
    (s1 / "agents" / "main" / "wire.jsonl").write_text('{"type":"metadata"}\n', encoding="utf-8")

    # session-meta/state.json 备选位置 + custom.cwd + lastPrompt 回退
    s2 = kimi_root / "sessions" / "wd_proj" / "session_meta_2"
    (s2 / "agents" / "main").mkdir(parents=True)
    (s2 / "session-meta").mkdir(parents=True)
    (s2 / "session-meta" / "state.json").write_text(
        json.dumps({"lastPrompt": "帮我看下构建报错", "custom": {"cwd": "/work/alt"}}),
        encoding="utf-8",
    )
    (s2 / "agents" / "main" / "wire.jsonl").write_text("{}\n", encoding="utf-8")

    # archived 与 child 必须跳过
    for name, payload in (
        ("archived-1", {"title": "旧的", "cwd": "/work/a", "archived": True}),
        ("child-1", {"title": "子会话", "cwd": "/work/a", "custom": {"session_kind": "child"}}),
    ):
        d = kimi_root / "sessions" / "wd_proj" / name
        (d / "agents" / "main").mkdir(parents=True)
        (d / "state.json").write_text(json.dumps(payload), encoding="utf-8")
        (d / "agents" / "main" / "wire.jsonl").write_text("{}\n", encoding="utf-8")

    # 没有 agents/main/wire.jsonl（只有 sub）不收录
    sub_only = kimi_root / "sessions" / "wd_proj" / "sub-only"
    (sub_only / "agents" / "sub").mkdir(parents=True)
    (sub_only / "state.json").write_text(
        json.dumps({"title": "x", "cwd": "/tmp"}), encoding="utf-8"
    )
    (sub_only / "agents" / "sub" / "wire.jsonl").write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("KIMI_CODE_HOME", str(kimi_root))
    assert kimi.default_root() == kimi_root

    refs = list(kimi.discover())
    entries = {e.id: e for ref in refs if (e := kimi.parse(ref)) is not None}
    assert set(entries) == {"session-1", "session_meta_2"}
    assert entries["session-1"].source is Source.KIMI
    assert entries["session-1"].title == "重构 Kimi 插件"
    assert entries["session-1"].cwd == "/work/kimi-proj"
    assert entries["session_meta_2"].title == "帮我看下构建报错"
    assert entries["session_meta_2"].cwd == "/work/alt"


# ---------------------------------------------------------------- Oh My Pi (omp)


def test_omp_reads_title_slot_legacy_header_and_skips_child_artifacts(omp_root: Path) -> None:
    parent = write_jsonl(
        omp_root / "--home-user-omp-repo--" / "2026-10-10_omp-sess-1.jsonl",
        [
            {"type": "title", "v": 1, "title": "当前重命名标题", "pad": ""},
            {
                "type": "session",
                "version": 3,
                "id": "omp-sess-1",
                "cwd": "/home/user/omp-repo",
                "title": "旧标题",
            },
            {
                "type": "message",
                "message": {"role": "user", "content": [{"type": "text", "text": "首条提问"}]},
            },
        ],
    )
    # 同名产物目录下的子代理文件必须被 discover 跳过
    write_jsonl(
        omp_root / "--home-user-omp-repo--" / "2026-10-10_omp-sess-1" / "worker.jsonl",
        [{"type": "session", "version": 3, "id": "child-worker", "cwd": "/home/user/omp-repo"}],
    )

    refs = list(omp.discover(omp_root))
    assert [r.path for r in refs] == [str(parent)]

    entry = omp.parse(refs[0])
    assert entry is not None
    assert entry.source is Source.OMP
    assert entry.id == "omp-sess-1"
    assert entry.name == "当前重命名标题"
    assert entry.raw_name == "当前重命名标题"
    assert entry.title == "首条提问"
    assert entry.cwd == "/home/user/omp-repo"
    assert omp.latest_raw_name(str(parent)) == "当前重命名标题"

    # 无 title 槽时，session.title 充当旧版名字
    legacy = write_jsonl(
        omp_root / "--home-user-omp-repo--" / "2026-10-10_omp-legacy.jsonl",
        [
            {
                "type": "session",
                "version": 3,
                "id": "omp-legacy",
                "cwd": "/home/user/omp-repo",
                "title": "Legacy title",
            }
        ],
    )
    legacy_entry = omp.parse(FileRef.from_path(legacy))
    assert legacy_entry is not None
    assert legacy_entry.name == "Legacy title"
    assert legacy_entry.title == "Legacy title"
    assert omp.latest_raw_name(str(legacy)) == "Legacy title"


def test_omp_flat_session_dir_and_relative_env_refusal(
    tmp_path: Path, omp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(
        omp_root / "proj" / "2026_default-sess.jsonl",
        [{"type": "session", "version": 3, "id": "default-sess", "cwd": "/repo"}],
    )
    # 相对路径绝不回退默认目录
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", ".omp/project-sessions")
    assert list(omp.discover()) == []

    # 绝对路径走平铺布局，跳过嵌套子目录
    flat = tmp_path / "flat-omp"
    top = write_jsonl(
        flat / "custom.jsonl",
        [{"type": "session", "version": 3, "id": "custom-flat", "cwd": "/repo"}],
    )
    write_jsonl(
        flat / "nested" / "hidden.jsonl",
        [{"type": "session", "version": 3, "id": "hidden", "cwd": "/repo"}],
    )
    monkeypatch.setenv("PI_CODING_AGENT_SESSION_DIR", str(flat))
    assert omp.default_root() == flat
    assert [r.path for r in omp.discover()] == [str(top)]


# ---------------------------------------------------------------- GitHub Copilot CLI


def test_copilot_workspace_yaml_and_events_fallback(
    copilot_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid1 = "0cb916db-0000-4000-8000-000000000001"
    s1 = copilot_root / cid1
    s1.mkdir(parents=True)
    (s1 / "workspace.yaml").write_text(
        f"id: {cid1}\n"
        "cwd: '/work/my ''quoted'' repo'\n"
        'name: "Build fix #1"\n'
        "summary: Fixed CI failure # inline comment\n"
        "created_at: 2026-10-10T09:07:56.720Z\n"
        "updated_at: 2026-10-11T09:07:58.221Z\n",
        encoding="utf-8",
    )
    write_jsonl(
        s1 / "events.jsonl",
        [
            {
                "type": "session.start",
                "timestamp": "2026-10-10T09:07:56.748Z",
                "data": {"sessionId": cid1, "context": {"cwd": "/ignored"}},
            },
            {
                "type": "user.message",
                "timestamp": "2026-10-10T09:08:00.043Z",
                "data": {"content": "Fix the build"},
            },
        ],
    )

    # 无 workspace.yaml，且首条 user.message 是子代理（带 parentToolCallId）应跳过
    cid2 = "0cb916db-0000-4000-8000-000000000002"
    s2 = copilot_root / cid2
    write_jsonl(
        s2 / "events.jsonl",
        [
            {
                "type": "session.start",
                "timestamp": "2026-10-10T09:07:56.748Z",
                "data": {
                    "sessionId": cid2,
                    "startTime": "2026-10-10T09:07:56.720Z",
                    "context": {"cwd": "/work/fallback"},
                },
            },
            {
                "type": "user.message",
                "timestamp": "2026-10-10T09:08:00.000Z",
                "data": {"content": "subagent prompt", "parentToolCallId": "call_1"},
            },
            {
                "type": "user.message",
                "timestamp": "2026-10-10T09:08:02.000Z",
                "data": {"content": "真正的主代理提问"},
            },
        ],
    )

    monkeypatch.setenv("COPILOT_HOME", str(copilot_root.parent))
    assert copilot.default_root() == copilot_root

    refs = list(copilot.discover())
    entries = {e.id: e for ref in refs if (e := copilot.parse(ref)) is not None}
    assert set(entries) == {cid1, cid2}

    e1 = entries[cid1]
    assert e1.source is Source.COPILOT
    assert e1.cwd == "/work/my 'quoted' repo"
    assert e1.name == "Build fix #1"
    assert e1.raw_name == "Build fix #1"
    assert e1.title == "Fixed CI failure"
    assert e1.updated_at.day == 11

    e2 = entries[cid2]
    assert e2.cwd == "/work/fallback"
    assert e2.title == "真正的主代理提问"
    assert e2.name is None


# ---------------------------------------------------------------- CodeBuddy CLI


def test_codebuddy_discovers_one_level_and_parses_ai_title_and_teammate(
    codebuddy_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s1 = write_jsonl(
        codebuddy_root / "work-proj" / "0f3c-41aa.jsonl",
        [
            {
                "type": "session-meta",
                "id": "m0",
                "sessionId": "0f3c-41aa",
                "timestamp": 1791900000000,
            },
            {
                "id": "u0",
                "timestamp": 1791900000050,
                "sessionId": "0f3c-41aa",
                "cwd": "/work/proj",
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "<system-reminder>skip</system-reminder>"}
                ],
                "providerData": {"isMeta": True},
            },
            {
                "id": "u1",
                "timestamp": 1791900000100,
                "sessionId": "0f3c-41aa",
                "cwd": "/work/proj",
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "list the txt files"}],
                "providerData": {"agent": "cli"},
            },
            {
                "id": "t1",
                "timestamp": 1791900000700,
                "sessionId": "0f3c-41aa",
                "type": "ai-title",
                "aiTitle": "List text files",
            },
        ],
    )
    # 同名子目录里的 sidecar 文件不能被 discover 扫进
    write_jsonl(
        codebuddy_root / "work-proj" / "0f3c-41aa" / "tool-results" / "out.jsonl",
        [
            {
                "sessionId": "nested",
                "cwd": "/work/proj",
                "type": "message",
                "role": "user",
                "content": "x",
            }
        ],
    )
    # 队友会话：无用户消息，回退首条 assistant 回复
    s2 = write_jsonl(
        codebuddy_root / "work-proj" / "teammate-2.jsonl",
        [
            {
                "id": "a1",
                "timestamp": 1791900000200,
                "sessionId": "teammate-2",
                "cwd": "/work/proj",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Reporting in."}],
            }
        ],
    )
    # 只有 session-meta 没有对话的空会话应跳过
    write_jsonl(
        codebuddy_root / "work-proj" / "empty-meta.jsonl",
        [{"type": "session-meta", "sessionId": "empty-meta", "cwd": "/work/proj"}],
    )

    monkeypatch.setenv("CODEBUDDY_CONFIG_DIR", str(codebuddy_root.parent))
    assert codebuddy.default_root() == codebuddy_root

    refs = list(codebuddy.discover())
    assert {r.path for r in refs} == {
        str(s1),
        str(s2),
        str(codebuddy_root / "work-proj" / "empty-meta.jsonl"),
    }

    entries = {e.id: e for ref in refs if (e := codebuddy.parse(ref)) is not None}
    assert set(entries) == {"0f3c-41aa", "teammate-2"}
    assert entries["0f3c-41aa"].source is Source.CODEBUDDY
    assert entries["0f3c-41aa"].title == "List text files"
    assert entries["0f3c-41aa"].cwd == "/work/proj"
    assert entries["0f3c-41aa"].one_shot is False
    assert entries["teammate-2"].title == "Reporting in."
    assert entries["teammate-2"].one_shot is True


# ---------------------------------------------------------------- 多客户端一次性调用识别


@pytest.mark.parametrize(
    ("entrypoints", "expected_one_shot"),
    [
        (["sdk-cli"], True),
        (["sdk-ts"], True),
        (["sdk-py"], True),
        (["sdk"], True),
        (["cli"], False),
        (["claude-desktop"], False),
        (["sdk-cli", "cli"], False),  # 后续被交互式 --resume 接手，不再是一次性
        ([], False),  # 旧版无 entrypoint 字段，不误判
    ],
)
def test_claude_marks_sdk_entrypoint_sessions_as_one_shot(
    claude_root: Path, entrypoints: list[str], expected_one_shot: bool
) -> None:
    sid = "claude-ep-1111"
    records: list[dict] = []
    if not entrypoints:
        records.append(
            {
                "type": "user",
                "sessionId": sid,
                "cwd": "/work/demo",
                "message": {"role": "user", "content": "普通旧版对话"},
            }
        )
    else:
        for idx, ep in enumerate(entrypoints):
            records.append(
                {
                    "type": "user",
                    "sessionId": sid,
                    "cwd": "/work/demo",
                    "entrypoint": ep,
                    "message": {"role": "user", "content": f"消息 {idx}"},
                }
            )
    path = write_jsonl(claude_root / "-work-demo" / f"{sid}.jsonl", records)
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.one_shot is expected_one_shot


def test_claude_large_file_resumed_interactively_in_tail_clears_one_shot(
    claude_root: Path,
) -> None:
    sid = "claude-resumed-tail"
    pad = "x" * (300 * 1024)
    path = write_jsonl(
        claude_root / "-work-demo" / f"{sid}.jsonl",
        [
            {
                "type": "user",
                "sessionId": sid,
                "cwd": "/work/demo",
                "entrypoint": "sdk-cli",
                "message": {"role": "user", "content": "claude -p 发起"},
            },
            {"type": "assistant", "message": {"role": "assistant", "content": pad}},
            {
                "type": "user",
                "sessionId": sid,
                "cwd": "/work/demo",
                "entrypoint": "cli",
                "message": {"role": "user", "content": "后来交互式 resume 接着聊"},
            },
        ],
    )
    entry = claude.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.one_shot is False


@pytest.mark.parametrize(
    ("kind", "expected_one_shot"),
    [
        ("subagent", True),
        ("headless", True),
        ("non-interactive", True),
        ("main", False),
        (None, False),
    ],
)
def test_gemini_marks_non_interactive_kind_as_one_shot(
    gemini_root: Path, kind: str | None, expected_one_shot: bool
) -> None:
    import hashlib

    cwd = "/work/demo"
    sid = "11111111-2222-3333-4444-555555555555"
    reg = gemini_root.parent / "projects.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"projects": {cwd: "demo"}}), encoding="utf-8")

    meta: dict[str, object] = {
        "sessionId": sid,
        "projectHash": hashlib.sha256(cwd.encode()).hexdigest(),
    }
    if kind is not None:
        meta["kind"] = kind
    path = write_jsonl(
        gemini_root / "demo/chats" / f"session-2026-12-09-{sid[:8]}.jsonl",
        [meta, {"type": "user", "content": "检查构建"}],
    )
    entry = gemini.parse(FileRef.from_path(path), gemini.load_registry(gemini_root))
    assert entry is not None
    assert entry.one_shot is expected_one_shot


@pytest.mark.parametrize(
    ("start_extra", "expected_one_shot"),
    [
        ({"interactive": False}, True),
        ({"mode": "noninteractive"}, True),
        ({"mode": "headless"}, True),
        ({"mode": "interactive"}, False),
        ({}, False),
    ],
)
def test_copilot_marks_non_interactive_session_start_as_one_shot(
    copilot_root: Path, start_extra: dict[str, object], expected_one_shot: bool
) -> None:
    cid = "0cb916db-0000-4000-8000-000000000099"
    events = write_jsonl(
        copilot_root / cid / "events.jsonl",
        [
            {
                "type": "session.start",
                "timestamp": "2026-12-09T01:00:00Z",
                "data": {"sessionId": cid, "context": {"cwd": "/work/demo"}, **start_extra},
            },
            {
                "type": "user.message",
                "timestamp": "2026-12-09T01:00:05Z",
                "data": {"content": "run check"},
            },
        ],
    )
    entry = copilot.parse(FileRef.from_path(events))
    assert entry is not None
    assert entry.one_shot is expected_one_shot


def test_codebuddy_sdk_entrypoint_marked_one_shot(codebuddy_root: Path) -> None:
    path = write_jsonl(
        codebuddy_root / "proj" / "cb-sdk-1.jsonl",
        [
            {
                "type": "message",
                "role": "user",
                "sessionId": "cb-sdk-1",
                "cwd": "/work/proj",
                "entrypoint": "sdk-cli",
                "timestamp": 1791900000100,
                "content": "headless check",
            }
        ],
    )
    entry = codebuddy.parse(FileRef.from_path(path))
    assert entry is not None
    assert entry.one_shot is True


# ---------------------------------------------------------------- Rovo CLI

_ROVO_ID = "66666666-1111-4222-8333-444444444444"


def _write_rovo(root: Path, metadata: bytes, session_id: str = _ROVO_ID) -> Path:
    session = root / session_id
    session.mkdir(parents=True)
    (session / "metadata.json").write_bytes(metadata)
    # 索引只需要元数据；不应读取或解析会话正文。
    (session / "session_context.json").write_bytes(b"\xff\x00")
    return session


def test_rovo_discover_only_complete_uuid_directories(rovo_root: Path) -> None:
    assert not list(rovo.discover(rovo_root))
    session = _write_rovo(rovo_root, b'{"workspace_path":"/work dir","title":"Review changes"}')
    _write_rovo(rovo_root, b"{}", "--bad-id")
    _write_rovo(rovo_root / "nested", b"{}")
    partial = rovo_root / _ROVO_ID.replace("66", "77")
    partial.mkdir()
    (partial / "metadata.json").write_bytes(b'{"workspace_path":"/work"}')

    (ref,) = rovo.discover(rovo_root)
    entry = rovo.parse(ref)
    assert entry is not None
    assert entry.source is Source.ROVO
    assert entry.id == _ROVO_ID
    assert entry.cwd == "/work dir"
    assert entry.title == "Review changes"
    assert entry.name is entry.raw_name is None
    assert entry.updated_at == ref.updated_at
    assert entry.path == str(session / "session_context.json")


def test_rovo_manual_rename_invalidates_cache(rovo_root: Path) -> None:
    session = _write_rovo(rovo_root, b'{"workspace_path":"/work","title":"Generated"}')
    (before,) = rovo.discover(rovo_root)
    metadata = session / "metadata.json"
    title = "# Plan\nnext steps"
    metadata.write_text(
        json.dumps({"workspace_path": "/work", "title": title, "is_manual_title": True})
    )
    os.utime(metadata, ns=(before.mtime_ns, before.mtime_ns + 2_000_000_000))
    (after,) = rovo.discover(rovo_root)
    assert after.fingerprint != before.fingerprint
    entry = rovo.parse(after)
    assert entry is not None
    assert entry.name == entry.title == "Plan next steps"
    assert entry.raw_name == title


@pytest.mark.parametrize("title", [None, [], "", "<system-reminder>ignore</system-reminder>"])
def test_rovo_missing_or_junk_title(rovo_root: Path, title: object) -> None:
    _write_rovo(rovo_root, json.dumps({"workspace_path": "/work", "title": title}).encode())
    (ref,) = rovo.discover(rovo_root)
    entry = rovo.parse(ref)
    assert entry is not None
    assert entry.title == UNTITLED


@pytest.mark.parametrize(
    "metadata",
    [
        b"{",
        b"\xff\x00",
        b"[]",
        b"{}",
        b'{"workspace_path":42}',
        b'{"workspace_path":"relative"}',
        b'{"workspace_path":"/bad\\u0000path"}',
        b'{"workspace_path":"/bad\\npath"}',
    ],
)
def test_rovo_bad_metadata(rovo_root: Path, metadata: bytes) -> None:
    _write_rovo(rovo_root, metadata)
    (ref,) = rovo.discover(rovo_root)
    assert rovo.parse(ref) is None


@pytest.mark.parametrize("filename", ["metadata.json", "session_context.json"])
def test_rovo_skips_symlinked_files(rovo_root: Path, filename: str) -> None:
    session = _write_rovo(rovo_root, b'{"workspace_path":"/work"}')
    target = session / filename
    other = target.rename(rovo_root / filename)
    target.symlink_to(other)
    assert not list(rovo.discover(rovo_root))
