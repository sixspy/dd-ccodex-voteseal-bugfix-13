"""议决夹具共用：sqlite3.Connection 为 C 不可变类型，不能直接 monkeypatch；
改在可替换的 sqlite3.connect 工厂上注入子类，以拦截 execute 写边/读点。

仅测试使用，不进 backend 正式服务。

线程模型：TestClient 的请求在独立工作线程跑；测试主线程自建的取证/setup
连接可经 exempt_connections 豁免，避免被钩子误伤或共享事务快照。
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any, Callable


class HookedConnection(sqlite3.Connection):
    execute_hook: Callable[..., Any] | None = None
    exempt_connections: set[int] = set()

    def execute(self, sql, params=()):  # type: ignore[override]
        hook = type(self).execute_hook
        if hook is not None and id(self) not in type(self).exempt_connections:
            hook(self, sql, params)
        return super().execute(sql, params)


def install(monkeypatch, hook: Callable[..., Any], api_thread_only: bool = False) -> None:
    real_connect = sqlite3.connect
    test_thread = threading.get_ident()

    def factory(*args, **kwargs):
        kwargs.setdefault("factory", HookedConnection)
        conn = real_connect(*args, **kwargs)
        if api_thread_only and threading.get_ident() == test_thread:
            HookedConnection.exempt_connections.add(id(conn))
        return conn

    monkeypatch.setattr(sqlite3, "connect", factory)
    monkeypatch.setattr(HookedConnection, "execute_hook", staticmethod(hook))
    monkeypatch.setattr(HookedConnection, "exempt_connections", set())


def reset() -> None:
    HookedConnection.execute_hook = None
    HookedConnection.exempt_connections = set()
