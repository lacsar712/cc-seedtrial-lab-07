#!/usr/bin/env python3
"""并发双请求脚本：两路同抢一条 DUS 的「三柱封存互斥」。

用法：
  python3 -I race_st_f07_pillar.py            # 自建临时库，起 TestClient 双线程压测
  python3 -I race_st_f07_pillar.py --repeat N # 重复 N 轮，每轮重置一条待封审查

退出码 0 表示每轮恰一方成功、另一方争用失败且只落一枚封存戳；
退出码 1 表示复现「无锁双成」或封存戳多写。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

# -I 隔离模式不加载用户站点包，显式补入以便找到 fastapi/pydantic
import site

_user_site = site.getusersitepackages()
if _user_site not in sys.path:
    sys.path.append(_user_site)


def _bootstrap_client(db_path: Path):
    os.environ["SEEDTRIAL_DB"] = str(db_path)
    import db as dbmod

    dbmod.DB_PATH = db_path
    dbmod.init_db(force=True)
    from fastapi.testclient import TestClient

    import app as appmod

    client = TestClient(appmod.app)
    token = client.post(
        "/api/auth/login", json={"username": "dispatcher", "password": "seedtrial"}
    ).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    seasons = client.get("/api/trials/seasons", headers=auth).json()["items"]
    sid = [s for s in seasons if s["code"] == "SQ-2025A"][0]["id"]
    vars_ = client.get("/api/trials/varieties", headers=auth).json()["items"]
    vid = [v for v in vars_ if v["code"] == "VN-RY-01"][0]["id"]
    up = client.post(
        "/api/dus/reviews",
        headers=auth,
        json={
            "season_id": sid,
            "variety_id": vid,
            "specificity": 0.90,
            "uniformity": 0.88,
            "stability": 0.82,
        },
    )
    return client, auth, dbmod, up.json()["id"]


def run_round(round_no: int) -> bool:
    tmp = Path(tempfile.mkdtemp(prefix=f"race_f07_{round_no}_")) / "race.db"
    client, auth, dbmod, dus_id = _bootstrap_client(tmp)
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

    statuses = sorted(code for _tag, code in results)
    with dbmod.connect() as conn:
        seal_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='封存DUS' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
        contention_n = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='审查锁争用' AND target=?",
            (f"dus:{dus_id}",),
        ).fetchone()["c"]
        row = conn.execute(
            "SELECT status FROM dus_reviews WHERE id=?", (dus_id,)
        ).fetchone()

    ok = sorted(statuses) == [200, 409] and seal_n == 1 and row["status"] == "sealed"
    print(
        f"[round {round_no}] statuses={statuses} seal_stamps={seal_n} "
        f"contention_traces={contention_n} final={row['status']} => "
        f"{'PASS' if ok else 'FAIL(无锁双成/戳多写)'}"
    )
    return ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    all_ok = True
    for i in range(1, args.repeat + 1):
        all_ok = run_round(i) and all_ok
    print("=== 总结:", "互斥生效，无双成" if all_ok else "复现事故：三柱封存互斥缺失")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
