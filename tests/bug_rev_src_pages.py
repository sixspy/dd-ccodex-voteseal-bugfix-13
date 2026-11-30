"""五页核对（voteseal-bugfix-13 撤销漏回源）：委托算力页、投票快照页、
时间线页、总览页、议事会页。驱动真实 FastAPI 路由，验证回源证据在各页
数据源的一致性，禁止只改页角标动画。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug_rev_src_pages.db"

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def h(client):
    r = client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_five_pages_after_revoke_consistency(client, h):
    src, dst, amount = "0xEEE5", "0xAAA1", 77
    code = f"DLG-PAGE-{int(time.time() * 1000) % 10_000_000:07d}"
    src_before = next(
        d["voting_power"] for d in client.get("/api/power/delegates", headers=h).json()
        if d["address"] == src
    )
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200
    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200

    # 页一·委托算力页：revoked 行带可核验回源三件套，且源算力确已加回
    delegates = client.get("/api/power/delegates", headers=h).json()
    delegations = client.get("/api/power/delegations", headers=h).json()
    drow = next(d for d in delegations if d["code"] == code)
    src_now = next(d["voting_power"] for d in delegates if d["address"] == src)
    assert drow["status"] == "revoked"
    assert drow["restored_to"] == src
    assert float(drow["restored_amount"]) == pytest.approx(amount)
    assert drow["restored_at"]
    assert src_now == pytest.approx(src_before)

    # 页二·投票快照页：撤销后新建快照，源地址行实时反映加回后的算力
    snap_code = f"SNAP-PAGE-{int(time.time() * 1000) % 10_000_000:07d}"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": snap_code, "council_id": 1, "block_label": "b-page"},
    )
    assert r.status_code == 200
    snap = r.json()
    src_snap_row = next(x for x in snap["rows"] if x["address"] == src)
    assert src_snap_row["power"] == pytest.approx(src_before)

    # 页三·时间线页：撤销条目带同一回源证据（源地址 + 差额 + 回源语义）
    timeline = client.get("/api/history/timeline?limit=200", headers=h).json()
    tl = next(
        x for x in timeline
        if x["action"] == "delegation.revoke" and x["target"] == code
    )
    assert src in tl["detail"] and str(amount) in tl["detail"] and "回源" in tl["detail"]

    # 页四·总览页：服务在线、活跃委托人数不因撤销改变（撤销不改 delegate 状态）
    dash = client.get("/api/dashboard", headers=h).json()
    assert dash["active_delegates"] == 5
    assert dash["open_locks"] == 0  # 争用锁事务结束即释放，无残锁

    # 页五·议事会页：议事会数据正常可读，本修未污染相邻域
    councils = client.get("/api/councils", headers=h).json()
    assert len(councils) >= 1
    assert all(c["code"] for c in councils)


def test_migration_backfills_evidence_columns(client, h):
    """旧库迁移：历史 revoked 委托（DLG-HIST）回源证据为空，页面不得假亮已回源。"""
    rows = client.get("/api/power/delegations", headers=h).json()
    hist = next(r for r in rows if r["code"] == "DLG-HIST")
    assert hist["status"] == "revoked"
    assert hist.get("restored_to") in (None, "")
    assert not hist.get("restored_amount")
    assert not hist.get("restored_at")
