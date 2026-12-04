# 三杯盲品出杯单（FastAPI + SQLite）

咖啡吧台三角杯测的出杯单系统：两批豆、六名评员、六种摆法各发一组；按杯码登记实际用豆、
凭当前三个杯码交杯、发现配错按杯码报错——未交杯只补错杯，已交杯撤回整组重冲。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

本地（无 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

启动时自动种子：豆批A/豆批B、评员1..6、六种摆法（单杯豆批 × 杯位 1/2/3）各发一组，
三杯计划用豆按摆法生成，初始实际用豆按计划登记。`POST /admin/reset` 可随时重置。

## 领域模型

| 表 | 说明 |
| --- | --- |
| `bean_batches` | 两批豆 |
| `tasters` | 六名评员（可继续录入） |
| `arrangements` | 六种摆法 = 单杯豆批(2) × 杯位(3)，每组三杯中只有一杯用不同的豆批 |
| `groups` | 一组三杯，`open`(已发未交) / `submitted`(已交杯) / `withdrawn`(已撤回) |
| `cups` | 杯码唯一；`planned_batch`（出杯单）与 `actual_batch`（按杯码登记的实际用豆）；`valid`/`voided` |
| `repour_sheets` / `repour_items` | 补冲单与明细（作废旧码 → 新码、豆批、杯位） |
| `error_reports` | 报错记录，`cup_id` 唯一，支撑"同一错杯重报返回原补冲单" |

杯码按自增序号生成（`C0001`…），作废不回收。

## 规则实现

- **交杯** `POST /submissions`：三个杯码必须互不相同、都存在、都未作废、属于同一组、
  恰好等于该组当前三个有效杯码（与出杯单相符），且每杯已登记实际用豆。
  撤下/作废的杯码一律 409，不能再交杯。
- **报错** `POST /cups/{code}/report`：
  - 未交杯 → `single` 补冲单：只给错杯换码、按原位补冲（新杯需重新登记实际用豆），其余照旧；
  - 已交杯 → `full` 补冲单：整组撤回，三杯全部换码重冲；新组沿用**原摆法**、暂不指派评员，
    留给没领过杯的评员（`POST /groups/{id}/claim`，领过杯的评员 409）；
  - 同一错杯重报（含整组撤回时被连带作废的杯）→ 返回原补冲单；
  - 补冲单列出作废的旧码，每杯补冲标出新码、豆批、杯位。
- **顺序**：报错与交杯在同一进程内互斥锁中完成（`STATE_LOCK`），锁内完成即"办成"，
  状态变更与时间戳同事务提交，保证按办成的先后处理。

### 设计决定（需求未明处）

1. 交杯校验"与出杯单相符"指**杯码与当前出杯单一致**，不拦截"实际≠计划"的错杯——
   否则"已交杯后发现配错"永远无法发生，撤回整组的分支不可达。错杯由报错流程处理。
2. 报错前要求该杯已登记实际用豆且实际≠计划，否则 409（防止误报）。
3. 已交杯的组仍允许重新登记实际用豆（复核发现登记有误的场景）。
4. 补冲新杯的实际用豆初始为空，须按杯码登记后该组才能交杯。

## API 一览（详见 /docs）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/bean-batches` `/tasters` | 录入豆批 / 评员 |
| GET | `/arrangements` `/groups` `/groups/{id}` | 摆法、各组状态、出杯单明细 |
| POST | `/cups/{code}/pour` | 按杯码登记实际用豆 |
| POST | `/submissions` | 凭当前三个杯码交杯 |
| POST | `/cups/{code}/report` | 按杯码报错配错 → 补冲单 |
| GET | `/repour-sheets` `/repour-sheets/{id}` | 补冲单查询 |
| POST | `/groups/{id}/claim` | 没领过杯的评员领取补冲新组 |
| POST | `/admin/reset` | 清空并重新种子（演示用） |

## /docs 演示步骤

1. `GET /groups` 看六组出杯单（每组三个杯码）。
2. **交杯前补一杯**：`POST /cups/C0001/pour` 登记成另一批豆 → `POST /cups/C0001/report`
   得 `single` 补冲单（旧码 C0001 作废，新码同杯位同豆批）→ 再报一次返回同一补冲单 →
   用含 C0001 的杯码 `POST /submissions` 被 409 → 给新码登记用豆后凭当前三个杯码交杯成功。
3. **交杯后整组撤回**：对另一组错冲一杯并先 `POST /submissions` → `POST /cups/{code}/report`
   得 `full` 补冲单（三个旧码作废、三杯新码+豆批+杯位、`new_group_id`）→
   旧码再交杯 409 → `POST /groups/{new_group_id}/claim` 已领过杯的评员 409，
   新录评员领取成功。

一键实测脚本（需服务已启动）：`BASE=http://localhost:8000 ./scripts/demo.sh`

## 实测结果

环境：Python 3.11 + uvicorn（本机无 Docker 守护进程，Compose 配置未实际构建，见"未完成项"）。

- **单元/集成测试**：`pytest tests/ -q` → **12 passed**。覆盖：种子（六种摆法、每组仅一杯不同）、
  交杯前单杯补冲、重报幂等、补冲后交杯、交杯后整组撤回、作废码拒交、领取规则、
  交杯校验、非配错/未登记拒报、报错与交杯两种先后次序、作废杯拒登记。
- **实测脚本** `scripts/demo.sh` 全部通过，关键输出：
  - 交杯前报错 → `{"kind": "single", "voided_codes": ["C0001"], "items": [{"old_code": "C0001", "new_code": "C0019", "position": 1, "batch": "豆批A"}]}`；
  - 重报同一杯 → 返回同一补冲单 `id: 1`；
  - 含作废码交杯 → `409 杯码已作废/撤下，不能再交杯: ['C0001']`；
  - 交杯后报错 → `{"kind": "full", "voided_codes": ["C0004","C0005","C0006"], "new_group_id": 7}`，三杯各标新码/豆批/杯位；
  - 新组由新评员"评员7"领取成功，已领过杯的评员 409。
- **并发次序**：同一组同时发交杯与报错，重复 3 次，结果分别为
  `submit=submitted, report=full, 组=withdrawn`（交杯先办成）与
  `submit=409 作废, report=single, 组=open`（报错先办成）——两种次序均一致、无中间态。

## 未完成项 / 限制

1. **Docker 镜像未实际构建**：本环境无 Docker/Podman 守护进程，`Dockerfile` 与
   `docker-compose.yml` 仅经静态核对（依赖与本地实测环境同版本）；请在有 Docker 的
   机器上 `docker compose up --build` 验证。
2. 串行化用进程内互斥锁，多副本/多 worker 部署时需改用数据库行锁或唯一约束兜底。
3. 无鉴权与操作审计（谁报的错、谁交的杯未记录）。
4. 补冲新组只能由"从未领过杯"的评员领取；若六名评员都已领过，需先录入新评员。
5. SQLite 单文件，未做迁移工具（改模型需删库或借助 `/admin/reset`）。
