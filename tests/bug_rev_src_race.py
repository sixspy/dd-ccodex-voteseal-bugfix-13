"""议决夹具〔revoke 后源算力未加回〕— 修轨西（撤销回源互斥 / 争用单写）。

缺陷锁「撤销回源互斥」：同一 active 委托双会话并发撤销，必须争用单写——
胜者唯一 200 且同事务完成目标减、源加；败方 409 且零正式写
（委托态、双边算力、审计、锁表均不得留下败方痕迹）。

压测名：duel_rev_skip_src。两会话分别持 admin / delegate 身份
（同身份会命中 try_acquire 的同持锁人重入，不构成互斥压测）。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from _sqlite_hook import install as install_hook

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug_rev_src_race.db"

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _power(client, headers, address):
    rows = client.get("/api/power/delegates", headers=headers).json()
    return next(r["voting_power"] for r in rows if r["address"] == address)


def _make_delegation(client, headers, amount=90, src="0xEEE5", dst="0xAAA1"):
    code = f"DLG-RACE-{int(time.time() * 1000) % 10_000_000:07d}"
    r = client.post(
        "/api/power/delegations",
        headers=headers,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200, r.text
    return code


def _install_select_barrier(monkeypatch, sql_prefix, parties=2, timeout=2.0):
    """在两条会话都进入 revoke 的委托读取点后同时放行，制造真实并发窗口。

    修复后败方在拿锁处即 409、走不到该读取点，屏障超时由胜者独自通过，
    不会死锁。
    """
    barrier = threading.Barrier(parties)

    def hook(conn, sql, params=()):
        if isinstance(sql, str) and sql.lstrip().startswith(sql_prefix):
            try:
                barrier.wait(timeout=timeout)
            except threading.BrokenBarrierError:
                pass

    install_hook(monkeypatch, hook)
    return barrier


# 争用失败测：双会话抢「撤销回源互斥」，无锁版本双成（双扣目标、双置 revoked）
def test_duel_rev_skip_src_single_winner(client, monkeypatch):
    admin_h = _headers(client, "admin", "admin123")
    delegate_h = _headers(client, "delegate", "delegate123")
    src, dst, amount = "0xEEE5", "0xAAA1", 90
    src_before = _power(client, admin_h, src)
    dst_before = _power(client, admin_h, dst)
    code = _make_delegation(client, admin_h, amount=amount, src=src, dst=dst)

    _install_select_barrier(monkeypatch, "SELECT * FROM delegations WHERE code=?")

    outcomes: list[dict] = []
    threads = [
        threading.Thread(
            target=lambda h, name: outcomes.append(
                {"name": name, "status": client.post(
                    f"/api/power/delegations/{code}/revoke", headers=h
                ).status_code}
            ),
            args=(h, name),
        )
        for h, name in ((admin_h, "admin"), (delegate_h, "delegate"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    statuses = sorted(o["status"] for o in outcomes)
    # 争用单写：恰好一个 200，败方 409；无锁埋雷版会出现两个 200
    assert statuses == [200, 409], f"撤销回源互斥失效，实际结局={statuses}"


# 败方零正式：唯一胜者落一次正式写，双边算力只动一次，审计只留一条，锁不留残
def test_duel_loser_leaves_zero_official_writes(client, monkeypatch):
    admin_h = _headers(client, "admin", "admin123")
    delegate_h = _headers(client, "delegate", "delegate123")
    src, dst, amount = "0xDDD4", "0xBBB2", 50
    src_before = _power(client, admin_h, src)
    dst_before = _power(client, admin_h, dst)
    code = _make_delegation(client, admin_h, amount=amount, src=src, dst=dst)

    _install_select_barrier(monkeypatch, "SELECT * FROM delegations WHERE code=?")

    results: list[int] = []

    def fire(h):
        results.append(
            client.post(f"/api/power/delegations/{code}/revoke", headers=h).status_code
        )

    t1 = threading.Thread(target=fire, args=(admin_h,))
    t2 = threading.Thread(target=fire, args=(delegate_h,))
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)

    assert sorted(results) == [200, 409]

    # 委托正式仅一次撤销
    delegations = client.get("/api/power/delegations", headers=admin_h).json()
    row = next(r for r in delegations if r["code"] == code)
    assert row["status"] == "revoked"

    # 双边算力只动一次：源恰好加回一笔，目标恰好扣回一笔，无负余额
    assert _power(client, admin_h, src) == pytest.approx(src_before)
    assert _power(client, admin_h, dst) == pytest.approx(dst_before)
    assert _power(client, admin_h, dst) >= 0

    # 审计只留一条 revoke 留证（败方零正式）
    audits = client.get("/api/audit?limit=500", headers=admin_h).json()
    revoke_audits = [
        a for a in audits
        if a["action"] == "delegation.revoke" and a["target"] == code
    ]
    assert len(revoke_audits) == 1

    # 锁表不留残：胜者事务结束即释放，后续请求走「已撤销」409 而非「争用中」
    locks = client.get("/api/locks", headers=admin_h).json()
    assert not [l for l in locks if l["resource_key"] == f"delegation-revoke:{code}"]
    again = client.post(f"/api/power/delegations/{code}/revoke", headers=admin_h)
    assert again.status_code == 409
    assert "争用" not in again.text
