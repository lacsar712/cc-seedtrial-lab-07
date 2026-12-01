"""甲（落库分岔）：三柱有一柱未达标时，formal 封存/正式证整笔失败、无新戳。

主链路 seedtrial-07「三柱未达标禁封存」。
本测试不依赖 UI 灯色，直接盯正式封存位：未达标柱存在时，
- DUS 不得被置为 sealed；
- 正式审定证册不得增行（formal_before == formal_after，且无新封存戳）。
"""
from __future__ import annotations


def _rice_target(client, auth):
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    season = [s for s in seasons if s["code"] == "SQ-2025A"][0]
    vars_ = client.get("/api/trials/varieties", headers=auth).json()["items"]
    rice = [v for v in vars_ if v["code"] == "VN-RY-01"][0]
    return season, rice


def _formal_count(client, auth, season_id, variety_id):
    items = client.get(
        "/api/certificates", headers=auth, params={"season_id": season_id}
    ).json()["items"]
    return sum(
        1 for x in items if x["variety_id"] == variety_id and x["cert_kind"] == "formal"
    )


def test_failing_pillar_cannot_be_sealed(client, auth):
    """失败测甲：未达标柱仍允许 formal 封存（事故复现）。"""
    season, rice = _rice_target(client, auth)
    # 特异性、一致性达标，稳定性 0.40 < 0.70 未达标
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.90,
            "uniformity": 0.85,
            "stability": 0.40,
        },
    )
    assert up.status_code == 200
    dus_id = up.json()["id"]

    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    # 未达标必须拒封存；任何 2xx 都意味着封存闸被绕过
    assert seal.status_code == 409, f"未达标三柱竟封存成功: {seal.status_code} {seal.text}"

    # 库内不得出现新封存戳
    rows = client.get(
        "/api/dus", headers=auth, params={"season_id": season["id"]}
    ).json()["items"]
    row = next(r for r in rows if r["id"] == dus_id)
    assert row["status"] != "sealed", "未达标 DUS 落库为 sealed，封存戳错位"
    assert not row.get("sealed_at"), "未达标却写入 sealed_at 封存戳"


def test_failing_pillar_blocks_formal_cert_write(client, auth):
    """失败测甲配套：未达标时正式审定证册零增，且无任何影子/正式旁路放行。"""
    season, rice = _rice_target(client, auth)
    before = _formal_count(client, auth, season["id"], rice["id"])

    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.50,  # 特异性 0.50 < 0.75 未达标
            "uniformity": 0.90,
            "stability": 0.80,
        },
    )
    dus_id = up.json()["id"]
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 409

    formal = client.post(
        "/api/certificates/post_formal",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "conclusion": "未达标强行发证",
        },
    )
    assert formal.status_code == 409, "未封存/未达标竟回写正式审定证"
    after = _formal_count(client, auth, season["id"], rice["id"])
    assert after == before, "正式证册在未达标时增行，账实分叉"


def test_single_pillar_pass_does_not_light_seal(client, auth):
    """补叙庚：禁止单柱达标就亮封；三柱全过才许封存。"""
    season, rice = _rice_target(client, auth)
    # 仅特异性达标，其余两柱未达标
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.95,
            "uniformity": 0.10,
            "stability": 0.10,
        },
    )
    dus_id = up.json()["id"]
    seal = client.post(f"/api/dus/{dus_id}/seal", headers=auth)
    assert seal.status_code == 409, "单柱达标不应允许封存"


def test_phenotype_side_gate_mirrors_dus_pillars(client, auth):
    """联改验证：性状记载服务的三柱闸与 DUS 审查服务同口径，未达标禁封、全过可封。"""
    season, rice = _rice_target(client, auth)
    # 未达标：性状侧就绪读点必须 sealable=False
    client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": season["id"],
            "variety_id": rice["id"],
            "specificity": 0.90,
            "uniformity": 0.85,
            "stability": 0.40,
        },
    )
    red = client.get(
        f"/api/phenotypes/seal_readiness/{season['id']}/{rice['id']}", headers=auth
    ).json()
    assert red["sealable"] is False and red["pillars_all_pass"] is False

    # 改成三柱全过：性状侧闸同步放行
    client.post(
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
    green = client.get(
        f"/api/phenotypes/seal_readiness/{season['id']}/{rice['id']}", headers=auth
    ).json()
    assert green["sealable"] is True and green["pillars_all_pass"] is True
