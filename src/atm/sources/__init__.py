"""会话源适配器。

每个源只做两件事：`discover()` 列出文件，`parse()` 把一个文件变成 SessionEntry。
两者都必须能容忍格式变化 —— 这两个 jsonl 的字段是逆向观察出来的，不是公开契约。
"""

from __future__ import annotations

import importlib
from types import ModuleType

from ..harnesses import HARNESSES

__all__ = [spec.source.value for spec in HARNESSES]


def __getattr__(name: str) -> ModuleType:
    if name in __all__:
        mod = importlib.import_module(f".{name}", __name__)
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
