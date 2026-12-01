"""性状记载。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit
from models import DUS_PILLARS, phenotype_plausible
from policies import pillars_all_pass, require_dus_pass_scores

router = APIRouter(tags=["phenotype"])


def assert_variety_dus_pillars(conn, season_id: int, variety_id: int) -> dict:
    """性状记载侧三柱闸（与 DUS 审查服务同口径）。

    从 dus_reviews 实时回校三柱分；无审查或任一柱未达标即拒，
    供「性状齐套 → 封存」链路在性状侧也堵住未达标放行，
    禁止只改审查灯而性状侧仍可旁路。
    """
    row = conn.execute(
        """SELECT specificity, uniformity, stability, status
           FROM dus_reviews WHERE season_id=? AND variety_id=?""",
        (season_id, variety_id),
    ).fetchone()
    if not row:
        raise HTTPException(409, "尚无 DUS 审查分，三柱闸不放行")
    flags = require_dus_pass_scores(
        float(row["specificity"]), float(row["uniformity"]), float(row["stability"])
    )
    if not pillars_all_pass(flags):
        bad = [p for p in DUS_PILLARS if not flags[p]]
        raise HTTPException(409, "DUS 三柱未全达标，性状侧禁放行封存: " + ",".join(bad))
    return flags


class PhenotypeIn(BaseModel):
    plot_id: int
    trait_code: str
    value_num: float
    note: str = ""


class PhenotypeBatchIn(BaseModel):
    plot_id: int
    readings: list[dict] = Field(min_length=1)


@router.get("/api/traits")
def list_traits(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute("SELECT * FROM trait_defs ORDER BY id").fetchall()
    return {"items": [dict(r) for r in rows]}


@router.get("/api/phenotypes")
def list_phenotypes(authorization: AuthHeader, season_id: int | None = None, plot_id: int | None = None):
    require_user(authorization)
    with connect() as conn:
        if plot_id:
            rows = conn.execute(
                """SELECT pr.*, fp.plot_code FROM phenotype_records pr
                   JOIN field_plots fp ON fp.id=pr.plot_id
                   WHERE pr.plot_id=? ORDER BY pr.id DESC""",
                (plot_id,),
            ).fetchall()
        elif season_id:
            rows = conn.execute(
                """SELECT pr.*, fp.plot_code FROM phenotype_records pr
                   JOIN field_plots fp ON fp.id=pr.plot_id
                   WHERE fp.season_id=? ORDER BY pr.id DESC LIMIT 400""",
                (season_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT pr.*, fp.plot_code FROM phenotype_records pr
                   JOIN field_plots fp ON fp.id=pr.plot_id
                   ORDER BY pr.id DESC LIMIT 200"""
            ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/phenotypes")
def record_phenotype(body: PhenotypeIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    if not phenotype_plausible(body.trait_code, body.value_num):
        raise HTTPException(400, "性状数值超出合理区间")
    with connect() as conn:
        plot = conn.execute("SELECT * FROM field_plots WHERE id=?", (body.plot_id,)).fetchone()
        if not plot:
            raise HTTPException(404, "小区不存在")
        trait = conn.execute("SELECT id FROM trait_defs WHERE code=?", (body.trait_code,)).fetchone()
        if not trait:
            raise HTTPException(404, "性状未定义")
        season = conn.execute("SELECT status FROM trial_seasons WHERE id=?", (plot["season_id"],)).fetchone()
        if season and season["status"] != "open":
            raise HTTPException(409, "试验季已关闭，禁止记载")
        cur = conn.execute(
            """INSERT INTO phenotype_records(plot_id,trait_code,value_num,observer,observed_at,note)
               VALUES (?,?,?,?,?,?)""",
            (body.plot_id, body.trait_code, body.value_num, user, now_iso(), body.note),
        )
        write_audit(conn, user, "性状记载", body.trait_code, {"plot_id": body.plot_id, "v": body.value_num})
        conn.commit()
    return {"id": cur.lastrowid}


@router.post("/api/phenotypes/batch")
def batch_phenotype(body: PhenotypeBatchIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    ids = []
    with connect() as conn:
        plot = conn.execute("SELECT * FROM field_plots WHERE id=?", (body.plot_id,)).fetchone()
        if not plot:
            raise HTTPException(404, "小区不存在")
        for rd in body.readings:
            tc = rd.get("trait_code")
            vn = float(rd.get("value_num"))
            if not phenotype_plausible(tc, vn):
                raise HTTPException(400, f"性状 {tc} 数值不合理")
            cur = conn.execute(
                """INSERT INTO phenotype_records(plot_id,trait_code,value_num,observer,observed_at,note)
                   VALUES (?,?,?,?,?,?)""",
                (body.plot_id, tc, vn, user, now_iso(), rd.get("note") or ""),
            )
            ids.append(cur.lastrowid)
        write_audit(conn, user, "批量性状记载", f"plot:{body.plot_id}", {"n": len(ids)})
        conn.commit()
    return {"ids": ids}


@router.get("/api/phenotypes/aggregate/{season_id}/{variety_id}")
def aggregate_variety(season_id: int, variety_id: int, authorization: AuthHeader):
    """按品种聚合各性状均值，供 DUS 参考；并回带三柱达标闸，避免性状侧映假绿。"""
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT pr.trait_code, AVG(pr.value_num) avg_v, COUNT(*) n,
                      MIN(pr.value_num) min_v, MAX(pr.value_num) max_v
               FROM phenotype_records pr
               JOIN field_plots fp ON fp.id=pr.plot_id
               JOIN trial_entries te ON te.id=fp.entry_id
               WHERE fp.season_id=? AND te.variety_id=?
               GROUP BY pr.trait_code""",
            (season_id, variety_id),
        ).fetchall()
        dus = conn.execute(
            """SELECT specificity, uniformity, stability, status
               FROM dus_reviews WHERE season_id=? AND variety_id=?""",
            (season_id, variety_id),
        ).fetchone()
    pillar_gate = None
    if dus:
        flags = require_dus_pass_scores(
            float(dus["specificity"]), float(dus["uniformity"]), float(dus["stability"])
        )
        pillar_gate = {
            "pass_flags": flags,
            "pillars_all_pass": pillars_all_pass(flags),
            "dus_status": dus["status"],
        }
    return {"items": [dict(r) for r in rows], "pillar_gate": pillar_gate}


@router.get("/api/phenotypes/seal_readiness/{season_id}/{variety_id}")
def seal_readiness(season_id: int, variety_id: int, authorization: AuthHeader):
    """性状侧封存就绪闸：三柱未全过即不可封，供性状记载页与封存链路同口径核对。"""
    require_user(authorization)
    with connect() as conn:
        try:
            flags = assert_variety_dus_pillars(conn, season_id, variety_id)
        except HTTPException as exc:
            return {
                "season_id": season_id,
                "variety_id": variety_id,
                "sealable": False,
                "reason": exc.detail,
                "pillars_all_pass": False,
            }
    return {
        "season_id": season_id,
        "variety_id": variety_id,
        "sealable": pillars_all_pass(flags),
        "pillars_all_pass": pillars_all_pass(flags),
        "pass_flags": flags,
    }
