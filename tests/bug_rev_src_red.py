"""议决夹具〔revoke 后源算力未加回〕— 修轨东（回源缺写 / 整笔回滚）。

缺陷「撤销委托漏回源地址算力」（voteseal-bugfix-13）。
正确性口径（甲路径，锁死，禁止与乙影子路径混用）：
  revoke 必须在同一事务内完成「目标减、源加、委托置 revoked、审计留证」；
  任一写边失败 -> 整笔回滚，委托正式仍 active，源/目标算力正式零改。

本轨只核撤销漏回源，不并入取消漏改提案、双边漏加、负余额出金等其它修席议题。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from _sqlite_hook import install as install_hook

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

# 独立测试库，与冒烟/路径夹具隔离
dbmod.DB_PATH = ROOT / "data" / "test_bug_rev_src_red.db"

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _power(client, headers, address):
    rows = client.get("/api/power/delegates", headers=headers).json()
    return next(r["voting_power"] for r in rows if r["address"] == address)


def _delegation(client, headers, code):
    rows = client.get("/api/power/delegations", headers=headers).json()
    return next(r for r in rows if r["code"] == code)


def _make_delegation(client, headers, amount=80, src="0xEEE5", dst="0xAAA1"):
    code = f"DLG-RED-{int(time.time() * 1000) % 10_000_000:07d}"
    r = client.post(
        "/api/power/delegations",
        headers=headers,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200, r.text
    return code


# 失败测甲：委托正式 revoked 而源算力正式未加 —— 撤销漏回源
def test_revoke_must_return_power_to_source(client):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xAAA1", 80
    src_before = _power(client, h, src)
    dst_before = _power(client, h, dst)
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    assert _power(client, h, src) == pytest.approx(src_before - amount)
    assert _power(client, h, dst) == pytest.approx(dst_before + amount)

    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200, r.text

    # 委托正式置 revoked
    assert _delegation(client, h, code)["status"] == "revoked"
    # 目标算力扣回
    assert _power(client, h, dst) == pytest.approx(dst_before)
    # 源算力必须加回 —— 埋雷版本此处不增（算力消失），红
    assert _power(client, h, src) == pytest.approx(src_before), (
        "撤销后源地址算力未加回：委托算力漏回源"
    )
    # 全台总算力守恒（目标减、源加净额为零，禁止算力凭空蒸发）
    rows = client.get("/api/power/delegates", headers=h).json()
    total = sum(r["voting_power"] for r in rows)
    seeded_total = 1200 + 800 + 600 + 400 + 200 + 50
    assert total == pytest.approx(seeded_total)


# 甲路径闸 1：前置不满足（目标算力不足）-> 409 且正式零改
def test_revoke_insufficient_dst_rolls_back_everything(client, monkeypatch):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xAAA1", 60
    src_before = _power(client, h, src)
    dst_before = _power(client, h, dst)
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)

    # 委托后 dst=dst_before+amount；把余额抽成 10（< 回退额 amount），前置闸应 409。
    # 主线程连接豁免钩子，避免与 API 工作线程共享事务快照。
    install_hook(monkeypatch, lambda conn, sql, params=(): None, api_thread_only=True)
    drained = 10.0
    setup = dbmod.connect()
    try:
        setup.execute(
            "UPDATE delegates SET voting_power=? WHERE address=?",
            (drained, dst),
        )
        setup.commit()
    finally:
        setup.close()

    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 409, r.text

    # 委托正式仍 active
    assert _delegation(client, h, code)["status"] == "active"
    # 源正式零改
    assert _power(client, h, src) == pytest.approx(src_before - amount)
    # 目标保持被人为调整后的余额，未被服务再扣（独立连接取证，避免连接级快照缓存）
    probe = dbmod.connect()
    try:
        formal_dst = probe.execute(
            "SELECT voting_power FROM delegates WHERE address=?", (dst,)
        ).fetchone()["voting_power"]
    finally:
        probe.close()
    assert formal_dst == pytest.approx(drained)


# 甲路径闸 2：源加回写边失败 -> 整笔回滚，委托仍 active，双边正式零改
def test_revoke_source_write_failure_rolls_back_whole_tx(client, monkeypatch):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xBBB2", 70
    src_before = _power(client, h, src)
    dst_before = _power(client, h, dst)
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    src_after_delegate = src_before - amount
    dst_after_delegate = dst_before + amount

    poisoned = {"hit": False}
    # 按连接实例跟踪 revoke 事务，避免类级旗标被其它请求污染
    revoke_conns: set[int] = set()

    def hook(conn, sql, params=()):
        text = sql if isinstance(sql, str) else ""
        cid = id(conn)
        # 进入 revoke 的委托单读取点后武装该连接；连接关闭即清理
        if text.startswith("SELECT * FROM delegations WHERE code=?"):
            revoke_conns.add(cid)
        if cid in revoke_conns and "voting_power=voting_power+" in text and params:
            poisoned["hit"] = True
            raise sqlite3.OperationalError("BUGFIX-13 夹具：模拟源算力加回写边失败")

    install_hook(monkeypatch, hook, api_thread_only=True)
    with pytest.raises(sqlite3.OperationalError, match="源算力加回写边失败"):
        client.post(f"/api/power/delegations/{code}/revoke", headers=h)

    assert poisoned["hit"], "夹具未命中源加回写边，用例本身失效"

    # 整笔回滚（API 每请求新开连接，读到的是正式落库态）：
    # 委托正式仍 active；目标减边随事务回滚；源未加回且未被污染
    assert _delegation(client, h, code)["status"] == "active"
    assert _power(client, h, dst) == pytest.approx(dst_after_delegate)
    assert _power(client, h, src) == pytest.approx(src_after_delegate)


# 甲路径闸 3：重复撤销不得二次扣目标 / 二次加源
def test_revoke_is_idempotent_guard(client):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xCCC3", 40
    src_before = _power(client, h, src)
    dst_before = _power(client, h, dst)
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)

    first = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert first.status_code == 200
    second = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert second.status_code == 409

    assert _delegation(client, h, code)["status"] == "revoked"
    assert _power(client, h, src) == pytest.approx(src_before)
    assert _power(client, h, dst) == pytest.approx(dst_before)


# 登录保持：本修不得踢掉既有会话
def test_login_session_survives_revoke_flow(client):
    h = _headers(client)
    me_before = client.get("/api/auth/me", headers=h)
    assert me_before.status_code == 200
    code = _make_delegation(client, h, amount=25)
    client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    me_after = client.get("/api/auth/me", headers=h)
    assert me_after.status_code == 200
    assert me_after.json()["token"] == me_before.json()["token"]
