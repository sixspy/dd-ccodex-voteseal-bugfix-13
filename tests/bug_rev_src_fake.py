"""议决夹具〔revoke 后源算力未加回〕— 修轨南（假绿 / 回源证据跨服务）。

埋雷形态：撤销只单边扣了目标算力，时间线与委托算力页却把它当成「已回退」假绿。
本轨跨三个服务取证，禁止只改页角标动画：
  - 审计服务 GET /api/audit：revoke 留证必须含源地址与回源差额；
  - 历史服务 GET /api/history/timeline：时间线条目必须带同一回源证据；
  - 算力服务 GET /api/power/delegations：revoked 行必须带可核验的回源字段，
    active 行证据为空 —— 无证据不得亮「已回源」绿灯。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_bug_rev_src_fake.db"

from app import app  # noqa: E402


@pytest.fixture()
def client():
    if dbmod.DB_PATH.exists():
        dbmod.DB_PATH.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_delegation(client, h, amount=55, src="0xEEE5", dst="0xAAA1"):
    code = f"DLG-FAKE-{int(time.time() * 1000) % 10_000_000:07d}"
    r = client.post(
        "/api/power/delegations",
        headers=h,
        json={"code": code, "from_address": src, "to_address": dst, "amount": amount},
    )
    assert r.status_code == 200, r.text
    return code


def _revoke_rows(self_rows, code):
    return [r for r in self_rows if r.get("action") == "delegation.revoke" and r.get("target") == code]


# 假灯一：审计服务的 revoke 留证必须写清源地址与回源差额
def test_audit_revoke_carries_source_restore_evidence(client):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xAAA1", 55
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200, r.text

    audits = client.get("/api/audit?limit=500", headers=h).json()
    rows = _revoke_rows(audits, code)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert "回源" in detail, "审计留证缺少回源语义，撤销被假绿"
    assert src in detail, "审计留证未写清源地址"
    assert str(amount) in detail, "审计留证未写清回源差额"


# 假灯二：时间线不得把单边扣目标当成已回退，条目须带同一回源证据
def test_timeline_revoke_entry_carries_restore_evidence(client):
    h = _headers(client)
    src, dst, amount = "0xDDD4", "0xBBB2", 33
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200, r.text

    timeline = client.get("/api/history/timeline?limit=200", headers=h).json()
    rows = _revoke_rows(timeline, code)
    assert len(rows) == 1, "时间线缺少撤销条目"
    detail = rows[0]["detail"]
    assert "回源" in detail and src in detail and str(amount) in detail, (
        "时间线把单边扣目标当成已回退假绿"
    )


# 假灯三：委托算力页数据源 —— revoked 行必须带可核验回源字段，active 行证据为空
def test_delegation_payload_evidence_gate(client):
    h = _headers(client)
    src, dst, amount = "0xCCC3", "0xAAA1", 22
    active_code = _make_delegation(client, h, amount=10, src="0xEEE5", dst="0xBBB2")
    revoked_code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    client.post(f"/api/power/delegations/{revoked_code}/revoke", headers=h)

    rows = client.get("/api/power/delegations", headers=h).json()
    revoked_row = next(r for r in rows if r["code"] == revoked_code)
    active_row = next(r for r in rows if r["code"] == active_code)

    # 无证据不得亮绿灯：active 行回源证据必须为空
    assert active_row.get("restored_to") in (None, "")
    assert not active_row.get("restored_amount")
    # revoked 行必须携带源地址、差额、回源时间三件套，供委托算力页核验
    assert revoked_row.get("restored_to") == src
    assert float(revoked_row.get("restored_amount") or 0) == pytest.approx(amount)
    assert revoked_row.get("restored_at"), "回源时间缺失，页面无法核验"


# 假灯四：revoke 成功响应本身即回源凭证（目标减、源加同事务双写）
def test_revoke_response_is_restore_voucher(client):
    h = _headers(client)
    src, dst, amount = "0xEEE5", "0xDDD4", 44
    code = _make_delegation(client, h, amount=amount, src=src, dst=dst)
    r = client.post(f"/api/power/delegations/{code}/revoke", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "revoked"
    assert body.get("source_restored") is True
    assert body.get("restored_to") == src
    assert float(body.get("restored_amount") or 0) == pytest.approx(amount)
