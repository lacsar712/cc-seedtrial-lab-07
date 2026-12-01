"""乙（假绿/海市蜃楼）：DUS 审查侧把未达标三柱映成「可封/已封」假绿。

事故形态是「三柱分与封存成功错位」：服务端读点只认 status 字符串，
不回校三柱分，于是一条分数未达标（甚至被并发写成 sealed）的记录，
会在 DUS 列表、田间本册、可发证队列里被映成可放行的绿。

假绿分属不同服务（dus_svc / fieldbook_svc / report_svc），
本测试从服务端读点复现，禁止只改审查页封存灯交差。
"""
from __future__ import annotations

from models import DUS_PILLARS, score_ok


def _rice_target(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = [s for s in seasons if s["code"] == "SQ-2025A"][0]
    vars_ = client.get("/api/trials/varieties", headers=auth).json()["items"]
    rice = [v for v in vars_ if v["code"] == "VN-RY-01"][0]
    return season, rice


def _all_pillars_pass(row: dict) -> bool:
    return all(score_ok(p, float(row[p])) for p in DUS_PILLARS)


def test_sealed_row_with_failing_pillar_is_not_served_as_green(client, auth):
    """失败测乙：库内若出现 sealed 但三柱未达标的错位行，读点不得映成可封绿。"""
    import db as dbmod

    season, rice = _rice_target(client, auth)
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.90,
            "uniformity": 0.85,
            "stability": 0.40,  # 稳定性未达标
        },
    )
    dus_id = up.json()["id"]

    # 模拟事故错位：状态位被写成 sealed，但分数仍未达标（分与戳分册）
    with dbmod.connect() as conn:
        conn.execute(
            "UPDATE dus_reviews SET status='sealed', sealed_at=?, sealed_by='intruder' WHERE id=?",
            ("2026-01-01T00:00:00+00:00", dus_id),
        )
        conn.commit()

    # 读点 1：DUS 列表必须如实回校三柱分并显式标红，不得只回 sealed 绿灯
    items = client.get(
        "/api/dus", headers=auth, params={"season_id": season["id"]}
    ).json()["items"]
    row = next(r for r in items if r["id"] == dus_id)
    assert not _all_pillars_pass(row), "夹具前提：该记录三柱未全达标"
    assert row.get("pillars_all_pass") is False, (
        "DUS 审查读点未回校三柱分，页面只能凭 status 映假绿"
    )

    # 读点 2：田间本册不得把未达标的封存行算进 dus_sealed 绿灯
    fb = client.get(f"/api/fieldbook/season/{season['id']}", headers=auth).json()
    fb_row = next(r for r in fb["rows"] if r["variety_id"] == rice["id"])
    assert fb_row["dus"] is not None
    assert fb_row["dus"].get("pillars_all_pass") is False, "田间本册未回校三柱分"
    assert fb_row["dus"].get("seal_effective") is False, "未达标错位封存被当成有效封存"
    assert fb_row["dus"].get("seal_mirage") is True, "未达标 sealed 错位行未显式标假绿"
    assert fb["summary"]["dus_sealed"] == 0, "未达标错位封存行被计入封存绿灯"

    # 读点 3：可发证队列不得纳入未达标的错位封存行
    q = client.get(
        "/api/fieldbook/ready_queue",
        headers=auth,
        params={"season_id": season["id"]},
    ).json()["items"]
    assert all(
        not (item["variety_id"] == rice["id"] and item["dus_id"] == dus_id)
        for item in q
    ), "未达标错位封存行竟进入可发证队列（假绿放行）"


def test_reviewing_failing_row_is_reported_not_sealable(client, auth):
    """失败测乙：reviewing 但三柱未达标的行，读点须显式标红而非默认可封。"""
    season, rice = _rice_target(client, auth)
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.20,
            "uniformity": 0.20,
            "stability": 0.20,
        },
    )
    dus_id = up.json()["id"]
    items = client.get(
        "/api/dus", headers=auth, params={"season_id": season["id"]}
    ).json()["items"]
    row = next(r for r in items if r["id"] == dus_id)
    # 服务端必须给出基于分数的达标判定，供页面据其实亮红，而不是凭 status 字符串
    assert row.get("pillars_all_pass") is False, (
        "未达标审查行缺少服务端三柱达标判定，页面只能凭 status 映假绿"
    )
