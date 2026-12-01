"""DUS 审查与封存。"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit, write_history
from models import DUS_PILLARS, score_ok
from i18n_labels import decorate_dus_item
from locks_svc import acquire_seal_mutex, release_seal_mutex
from policies import assert_pillars_from_row, pillars_all_pass, require_dus_pass_scores
from season_rules import assert_ready_for_dus_seal

router = APIRouter(tags=["dus"])


class DusIn(BaseModel):
    season_id: int
    variety_id: int
    specificity: float = Field(ge=0, le=1)
    uniformity: float = Field(ge=0, le=1)
    stability: float = Field(ge=0, le=1)
    notes: str = ""


def _with_pillar_flag(row: dict) -> dict:
    """读点如实回校三柱分，避免只凭 status 字符串映假绿。"""
    out = decorate_dus_item(row)
    flags = require_dus_pass_scores(
        float(row["specificity"]), float(row["uniformity"]), float(row["stability"])
    )
    out["pass_flags"] = flags
    out["pillars_all_pass"] = pillars_all_pass(flags)
    return out


@router.get("/api/dus")
def list_dus(authorization: AuthHeader, season_id: int | None = None):
    require_user(authorization)
    with connect() as conn:
        if season_id:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   WHERE d.season_id=? ORDER BY d.id DESC""",
                (season_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT d.*, v.code AS variety_code, v.name AS variety_name, ts.code AS season_code
                   FROM dus_reviews d
                   JOIN varieties v ON v.id=d.variety_id
                   JOIN trial_seasons ts ON ts.id=d.season_id
                   ORDER BY d.id DESC LIMIT 200"""
            ).fetchall()
    return {"items": [_with_pillar_flag(dict(r)) for r in rows]}


@router.post("/api/dus/reviews")
def upsert_review(body: DusIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    detail = {
        "pillars": {
            "specificity": body.specificity,
            "uniformity": body.uniformity,
            "stability": body.stability,
        },
        "pass_flags": {p: score_ok(p, getattr(body, p)) for p in DUS_PILLARS},
        "notes": body.notes,
    }
    # 三柱闸：全过方可进入审查中（待封）；任一柱未达标即 rejected，封存位永不放行
    status = "reviewing" if pillars_all_pass(detail["pass_flags"]) else "rejected"
    with connect() as conn:
        exists = conn.execute(
            "SELECT id, status FROM dus_reviews WHERE season_id=? AND variety_id=?",
            (body.season_id, body.variety_id),
        ).fetchone()
        if exists and exists["status"] == "sealed":
            raise HTTPException(409, "DUS 已封存，禁止改口")
        payload = json.dumps(detail, ensure_ascii=False)
        if exists:
            conn.execute(
                """UPDATE dus_reviews SET specificity=?, uniformity=?, stability=?, status=?,
                   detail_json=?, sealed_at=NULL, sealed_by=NULL WHERE id=?""",
                (body.specificity, body.uniformity, body.stability, status, payload, exists["id"]),
            )
            rid = exists["id"]
        else:
            cur = conn.execute(
                """INSERT INTO dus_reviews(season_id,variety_id,specificity,uniformity,stability,
                   status,detail_json,created_at) VALUES (?,?,?,?,?,?,?,?)""",
                (
                    body.season_id,
                    body.variety_id,
                    body.specificity,
                    body.uniformity,
                    body.stability,
                    status,
                    payload,
                    now_iso(),
                ),
            )
            rid = cur.lastrowid
        write_audit(conn, user, "DUS审查", f"dus:{rid}", detail["pass_flags"])
        conn.commit()
    return {"id": rid, "status": status, "detail": detail}


@router.post("/api/dus/{dus_id}/seal")
def seal_dus(dus_id: int, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        try:
            # 1) 三柱封存互斥：原子占位，落败方只留争用痕且封存位禁写
            acquire_seal_mutex(conn, dus_id, user)

            # 2) 重取行（不信任请求入参/缓存状态），二次核验
            row = conn.execute(
                "SELECT * FROM dus_reviews WHERE id=?", (dus_id,)
            ).fetchone()
            if not row:
                raise HTTPException(404, "DUS 审查不存在")
            if row["status"] == "sealed":
                # 竞态落败：他路已抢先封存。败方只留审查锁争用痕，正式封存位禁写
                write_audit(conn, user, "审查锁争用", f"dus:{dus_id}", {"reason": "already_sealed"})
                release_seal_mutex(conn, dus_id)
                conn.commit()
                raise HTTPException(409, "DUS 已封存")
            if row["status"] == "rejected":
                raise HTTPException(409, "未通过审查不可封存")

            # 3) 三柱闸（落库分岔点）：实时回校分数，未全过则整笔事务失败、无新戳
            assert_pillars_from_row(row)

            # 4) 田间数据齐套闸
            n = conn.execute(
                """SELECT COUNT(*) c FROM phenotype_records pr
                   JOIN field_plots fp ON fp.id=pr.plot_id
                   JOIN trial_entries te ON te.id=fp.entry_id
                   WHERE fp.season_id=? AND te.variety_id=?""",
                (row["season_id"], row["variety_id"]),
            ).fetchone()["c"]
            kinds = conn.execute(
                """SELECT COUNT(DISTINCT pr.trait_code) c FROM phenotype_records pr
                   JOIN field_plots fp ON fp.id=pr.plot_id
                   JOIN trial_entries te ON te.id=fp.entry_id
                   WHERE fp.season_id=? AND te.variety_id=?""",
                (row["season_id"], row["variety_id"]),
            ).fetchone()["c"]
            reps = conn.execute(
                """SELECT COUNT(DISTINCT fp.replicate_no) c FROM field_plots fp
                   JOIN trial_entries te ON te.id=fp.entry_id
                   WHERE fp.season_id=? AND te.variety_id=?""",
                (row["season_id"], row["variety_id"]),
            ).fetchone()["c"]
            assert_ready_for_dus_seal(n, kinds, reps)

            # 5) 条件更新：仅当仍非 sealed 时落戳，杜绝并发双写
            cur = conn.execute(
                """UPDATE dus_reviews SET status='sealed', sealed_at=?, sealed_by=?
                   WHERE id=? AND status!='sealed'""",
                (now_iso(), user, dus_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(409, "三柱封存互斥：封存位已被占用")

            write_history(conn, "dus_reviews", dus_id, "status", row["status"], "sealed", user)
            write_audit(conn, user, "封存DUS", f"dus:{dus_id}", {})
            # 封存戳与互斥释放同事务提交：要么整笔生效，要么整笔回滚无新戳
            release_seal_mutex(conn, dus_id)
            conn.commit()
        except Exception:
            # 回滚同时撤销互斥占位与任何半成品写入，正式封存位保持零改
            conn.rollback()
            raise
    return {"id": dus_id, "status": "sealed"}
