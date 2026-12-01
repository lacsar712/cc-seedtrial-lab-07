"""丙（并发争用）：占位键「三柱封存互斥」，两路抢封存不得无锁双成。

落败方只允许留「审查锁争用」痕，正式封存位禁写。
SQLite 默认隔离下，两个并发封存事务若没有行级互斥，
会双双读到 reviewing、双双 UPDATE 成 sealed（双成事故）。
"""
from __future__ import annotations

import threading

import pytest


def _passing_review(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = [s for s in seasons if s["code"] == "SQ-2025A"][0]
    vars_ = client.get("/api/trials/varieties", headers=auth).json()["items"]
    rice = [v for v in vars_ if v["code"] == "VN-RY-01"][0]
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.90,
            "uniformity": 0.88,
            "stability": 0.82,
        },
    )
    assert up.status_code == 200
    return season, rice, up.json()["id"]


def test_concurrent_seal_uses_mutex_only_one_wins(client, auth):
    """争用失败测：两路抢「三柱封存互斥」，无锁时会双成。"""
    import db as dbmod

    _season, _rice, dus_id = _passing_review(client, auth)
    results: list[tuple[str, int]] = []
    barrier = threading.Barrier(2)

    def worker(tag: str):
        barrier.wait()
        r = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
        results.append((tag, r.status_code))

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    statuses = [code for _tag, code in results]
    # 必须恰有一方 2xx 成功，另一方 409 争用失败；两个 200 即无锁双成
    assert len(results) == 2, f"并发请求未全部返回: {results}"
    assert sorted(statuses) == [200, 409], f"封存互斥失效，双成/双败: {statuses}"

    # 正式封存位只有一条 sealed，且只写一次封存戳
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, sealed_at, sealed_by FROM dus_reviews WHERE id=?",
            (dus_id,),
        ).fetchone()
        seal_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='封存DUS' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
        contention = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='审查锁争用' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
    assert row["status"] == "sealed"
    assert seal_audits == 1, f"封存戳被写 {seal_audits} 次，互斥未生效"
    assert contention >= 1, "落败方未留审查锁争用痕"


def test_seal_mutex_key_is_scoped_per_review(client, auth):
    """互斥键必须按 DUS 审查行作用域，不能一把全局锁误伤其它审查。"""
    from locks_svc import seal_lock_key  # 期望提供的占位键构造器

    key = seal_lock_key(7)
    assert key == "dus:seal:7"


def test_p6_pressure_over_110_concurrent_seals_single_stamp(client, auth):
    """P6 压迫：>110 路并发抢同一封存位，仍只一枚封存戳、败方全留争用痕。"""
    import db as dbmod

    _season, _rice, dus_id = _passing_review(client, auth)
    pressure = 120  # 大于 110
    results: list[int] = []
    errors: list[str] = []
    barrier = threading.Barrier(pressure)

    def worker():
        barrier.wait()
        try:
            r = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
            results.append(r.status_code)
        except Exception as exc:  # 基础设施层锁错误也要回收，不能静默丢线程
            errors.append(type(exc).__name__ + ":" + str(exc)[:80])

    threads = [threading.Thread(target=worker) for _ in range(pressure)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) + len(errors) == pressure, f"有请求未回收: {len(results)} + {len(errors)}"
    assert not errors, f"高压下出现基础设施锁异常（应转为业务 409）: {errors[:3]}"
    wins = [c for c in results if 200 <= c < 300]
    losses = [c for c in results if c == 409]
    assert len(wins) == 1, f"高压下封存成功方应恰为 1，实际 {len(wins)}"
    assert len(losses) == pressure - 1, f"落败方应全部 409，实际 {len(losses)}"

    with dbmod.connect() as conn:
        seal_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='封存DUS' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
        contention_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='审查锁争用' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
        status = conn.execute(
            "SELECT status FROM dus_reviews WHERE id=?", (dus_id,)
        ).fetchone()["status"]
        leftover_lock = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?",
            (f"dus:seal:{dus_id}",),
        ).fetchone()["c"]
    assert seal_n == 1, f"高压下封存戳多写: {seal_n}"
    assert contention_n == pressure - 1, "落败方争用痕缺失"
    assert status == "sealed"
    assert leftover_lock == 0, "互斥键残留，后续封存将被误伤"
