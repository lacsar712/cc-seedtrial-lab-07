# cc-seedtrial-lab · 种业田间试验审定台

**所属领域：其它垂类行业 · 子方向：种业审定与田间试验（非 Web3、非电力出清、非矿样化验、非跨链、非岸桥装卸）**

面向省级种业审定办公室的田间小区试验台：试验季排程 → 小区布设 → 性状记载 → DUS（特异性/一致性/稳定性）审查封存 → 正式审定证书落库。支持影子审定草案与争用锁。

## 一键起

```bash
docker compose up -d --build
# 浏览器 http://localhost:12720
```

开发回路（秒级）：

```bash
cd backend && python -c "from db import init_db; init_db()"
uvicorn app:app --app-dir . --reload --port 12720
pytest -q
```

默认账号：`dispatcher` / `seedtrial`（审定调度）、`observer` / `seedtrial`（只读）。

## 主链路骨架

未过 DUS 封存禁发正式审定证。正确性钉在落库路径：甲=封存校验与正式证同事务直写（失败则正式证表无新增）；乙=独立影子审定草案，升正前正式证零改动，齐套后服务端原子迁移。禁止把取舍写成「整笔拒写/回滚」状态机（平台会收进 H1，H3 空）。

### seedtrial-07 取舍裁定：三柱未达标禁封存（单走甲路径）

- **单一写路径**：三柱达标核验与正式封存戳在同一事务内完成。任一柱未达标即整笔事务失败、回滚且无新封存戳；不开独立影子审查簿旁路，甲/乙两路禁止并用。
- **三柱闸双写核对**：`dus_svc`（封存写口）与 `phenotype_svc`（`seal_readiness` 性状侧读点）共用 `policies` 的同一套 `score_ok/pillars_all_pass` 口径；三柱全过才许封存，单柱达标不亮封。
- **分戳防错位**：所有「认封存」读点（DUS 列表、田间本册、可发证队列、报表、总览、证书 `sealed_dus_for_variety`）都实时回校三柱分，未达标的 `sealed` 错位行标记 `seal_mirage` 且不计绿灯、不作发证依据。
- **三柱封存互斥**：占位键 `dus:seal:{dus_id}`（见 `locks_svc.seal_lock_key`），靠 `row_locks` 主键唯一约束原子抢占；落败方只写「审查锁争用」痕，正式封存位禁写，高压并发仍只落一枚封存戳。

## 模块

- `trial_svc` 试验季与品种入试
- `plot_svc` 小区布设与重复
- `phenotype_svc` 性状记载
- `dus_svc` DUS 审查与封存
- `certificate_svc` 审定证书草案/升正/正式
- `locks_svc` 行级争用
- `audit_svc` 审计
- `stubs_molab` / `stubs_weather` 分子标记实验室与气象站空桩
