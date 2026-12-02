# 短片节评委改派服务（FastAPI + SQLite + Docker Compose）

短片节秘书要换掉一名评委，同时保证**每部片始终有两名不同评委**。
本服务提供：

- 凭**指派号**提交评语（`A-xxxx`），评语一旦交成即固定保留、不可覆盖；
- `POST /api/reassignments` 改派接口：在「可评片目 + 评片上限」约束下求最优新分工，
  **最小化撤销在任评委的未交任务数**；排不齐则**原分工一字不动**；
- 改派与交评语可任意交错：SQLite 写事务 + 条件更新保证「先交成的任务须保留」；
- 被撤指派号立即作废（再交返回 `410`）；同一评委日后再领同一部片会拿到**新指派号**；
- 上限硬约束：**最多 8 部片、6 名评委**；
- Docker Compose 一键启动，`http://localhost:8000/docs` 即 Swagger 演示页。

内置演示数据：8 部片 `F01–F08`、6 名评委 `J1–J6`；初始 16 条指派（每片 2 人）。
退出者 `J6 方远` 在每部片上都有一个指派，其中 `A-0001`(F01)、`A-0003`(F02) 的评语已提交。
对 `J6` 发起改派时，精确最优解为：

- 撤销 J6 的 6 条未交任务（`A-0005/0007/0009/0011/0013/0015`，必须）；
- 仅撤销 **1 条**在任评委未交任务 `A-0010`（J5→F05）——经独立暴力枚举验证这是全局最小值；
- 保留 7 条在任指派原号，新发 7 个指派号 `A-0017…A-0023`；
- J6 的两条已交评语原样保留并继续计入 F01/F02 的二人分工。

---

## 1. 用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录（本文件所在目录）
docker compose up --build
```

首次启动会自动建表并播种演示数据，SQLite 文件保存在命名卷 `festival-judge-data`
的 `/data/festival.db`，容器重启数据不丢。

打开：

- Swagger 交互文档：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 完整状态快照：<http://localhost:8000/api/state>
- 健康检查：<http://localhost:8000/api/health>（容器内置 HEALTHCHECK）

停止：

```bash
docker compose down          # 停止并删除容器（保留数据卷）
docker compose down -v       # 连数据卷一起删除（下次重新播种）
```

> 本仓库交付环境的沙箱内没有 Docker 守护进程且禁止 user namespace，
> 因此未能在该沙箱里实际执行 `docker compose up`；已用「与 Dockerfile 完全相同的
> 依赖钉版 + 相同 uvicorn CMD」在干净虚拟环境中完成等价实测，详见 `TEST_REPORT.md`。
> 在装有 Docker 的机器上上述命令即可直接运行。

## 2. 本地直接运行（无 Docker 时）

要求 Python 3.11+（代码只用标准库 sqlite3 + FastAPI 栈）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 可选：指定数据库位置与开关
export FESTIVAL_DB=./data/festival.db   # 默认即 仓库/data/festival.db
export SEED_DEMO=1                      # 空库首次启动自动播种
export ALLOW_RESET=1                    # 允许 POST /api/admin/reset

uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 3. 在 /docs 的演示脚本（也可照此用 curl）

1. `GET /api/state` —— 查看片目、评委（含 `eligible_film_ids`、`capacity`、负载）、16 条指派与历史。
2. 交一条评语：
   ```bash
   curl -X POST localhost:8000/api/assignments/A-0006/reviews \
     -H 'Content-Type: application/json' \
     -d '{"review":"山那边的影像很有力量","score":85}'
   ```
3. 先试算不落库：
   ```bash
   curl -X POST localhost:8000/api/reassignments \
     -H 'Content-Type: application/json' \
     -d '{"exiting_judge_id":"J6","dry_run":true}'
   ```
4. 正式改派（等价路径别名 `POST /api/reassignments/J6`）：
   ```bash
   curl -X POST localhost:8000/api/reassignments \
     -H 'Content-Type: application/json' \
     -d '{"exiting_judge_id":"J6"}'
   ```
   返回 `200 {"status":"applied", ...}`，含 `metrics`、`changes.kept/revoked/created`
   与改派后的完整 `division`。
5. 验证号生命周期：
   ```bash
   curl -X POST localhost:8000/api/assignments/A-0007/reviews -H 'Content-Type: application/json' \
     -d '{"review":"被撤号还能交吗"}'        # -> 410 assignment_revoked
   curl -X POST localhost:8000/api/assignments/A-0017/reviews -H 'Content-Type: application/json' \
     -d '{"review":"新号首条评语"}'          # -> 200 submitted
   ```
6. 排不齐的情形：把某位在任评委上限调小/片目删窄到无法覆盖，再改派会得到
   `409 {"status":"infeasible", ...}`，且没有任何指派被撤或新建。
7. 恢复演示数据：`POST /api/admin/reset`（compose 与默认本地配置均开启 `ALLOW_RESET`）。

---

## 4. HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 完整快照：限额、片（含当前二人分工）、评委（片目/上限/负载）、全部指派、改派历史 |
| GET | `/api/films` | 片单 |
| GET | `/api/judges` | 评委列表（含可评片目、上限、各状态计数、剩余容量） |
| GET | `/api/assignments` | 指派列表，可按 `film_id / judge_id / status` 过滤 |
| GET | `/api/assignments/{id}` | 单条指派（指派号） |
| POST | `/api/assignments/{id}/reviews` | **凭指派号交评语**；body `{review, score?}`；已交→409，已撤→410，不存在→404 |
| POST | `/api/reassignments` | **改派**；body `{exiting_judge_id, dry_run?}`；成功 200 `applied`，不可行 409 `infeasible` |
| POST | `/api/reassignments/{judge_id}` | 路径别名，可加 `?dry_run=true` |
| GET | `/api/reassignments` | 改派审计记录（含当时方案 JSON） |
| POST | `/api/films` | 新增影片（≥8 部→409） |
| POST | `/api/judges` | 新增评委（≥6 名→409），同时设置 `capacity` 与 `eligible_film_ids` |
| PUT | `/api/judges/{id}` | 改姓名/上限/片目；不得使当前有效分工超限或失格，否则 409 |
| POST | `/api/assignments` | 手工建指派（校验片满 2 人、片目、上限、同片同评委唯一） |
| POST | `/api/admin/reset` | 清空并重新播种演示数据（`ALLOW_RESET=1`） |

错误体统一为 `{"detail": {"error": "<机器可读错误码>", ...}}`（改派不可行除外，
它是带 `status:"infeasible"` 的直接响应体并附 `original_division`）。

## 5. 数据模型（SQLite，见 `app/db.py`）

- `films(id PK, title, seq)` —— 至多 8 行（接口层强制）。
- `judges(id PK, name, capacity CHECK 1..30, is_active)` —— 至多 6 行。
  `capacity` 即**评片上限**：该评委所有 `pending+submitted` 指派数不得超过它。
- `judge_films(judge_id, film_id, PK(judge_id, film_id))` —— **各人的可评片目**。
- `assignments` —— 分工与评语：
  - `id` 即**指派号**（`A-0001` 单调递增）；
  - `status ∈ pending / submitted / revoked`；
  - `review_text / score / submitted_at` 评语；
  - `revoked_at / revoke_reason / reassignment_id` 撤号审计；
  - 部分唯一索引 `ux_assignments_active_pair ON (film_id, judge_id)
    WHERE status IN ('pending','submitted')`：同一对（片,评委）同时至多一条有效指派；
    旧号撤销后该行保留为历史，新指派用新号即可再次建立同一对。
- `reassignments` —— 每次改派的审计（`applied/infeasible`、撤销计数、完整方案 JSON）。
- `counters` —— 指派号/改派号/自动编号的单调计数器。

数据库启用 WAL 与 `busy_timeout=10s`，外键开启。

## 6. 改派算法（`app/solver.py`，纯标准库、精确解）

把一次改派看成一个**带固定边的二分容量覆盖**问题：

1. **固定边**：所有 `submitted` 指派不可动（含退出者已交评语），它们占用对应影片的一个名额
   和在任评委的容量余量。
2. 每部片还需补齐 `need[f] = 2 − 该片已交固定评委数` 个灵活名额；
   每位在任评委的容量余量 `rem[j] = capacity[j] − 其已交评语数`；
   退出者不进入容量网络，但其已交边照常占位。
3. 建**最小费用最大流**：
   `源 → 在任评委`（容量 `rem[j]`）`→ 影片`（每条可评对一条容量 1 的边；
   若该对正是一条在任 `pending` 指派，边带大额负费用表示「保留原号」奖励）
   `→ 汇`（容量 `need[f]`）。
   总流量 = 总需求即可行；最小费用等价于**保留最多在任 pending → 撤销在任未交任务最少**，
   次级小代价保证同最优值下结果确定。SPFA 逐增广，图最多 16 个节点、约 48 条候选边。
4. 流还原决策：被选中的既有 pending 边 → `keeps`（原号保留）；
   退出者全部 pending → `revokes(kind=exiting)`（强制）；
   未被选中的在任 pending → `revokes(kind=incumbent)`（计入优化目标）；
   选中但无既有行的可评对 → `creates`（应用时发新指派号）。
5. `verify_plan()` 对产出方案独立复核全部硬约束；测试中另有
   `tests/oracle.py` 的暴力穷举（枚举每片二人组合 + 容量剪枝）与求解器 300 个随机实例对拍。

**事务与交错正确性**（`app/main.py`）：

- 交评语与改派都在 `BEGIN IMMEDIATE` 写事务中进行，SQLite 写锁串行化；
- 评语提交用条件更新 `... WHERE id=? AND status='pending'` 并核对 `rowcount=1`；
  若改派先提交，评语事务在锁后读到 `revoked` → `410`；
  若评语先提交，改派事务的快照把它视为 `submitted` 固定边，方案自动保留它；
- 改派应用时每条撤销也带 `AND status='pending'` 条件并核对行数，
  落库后再跑一次 `_check_applied_invariants`；任何异常整体回滚，不会出现半套分工。

## 7. 目录与测试

```
app/            FastAPI 应用
  config.py     环境变量配置（FESTIVAL_DB / SEED_DEMO / ALLOW_RESET …）
  db.py         schema、连接、立即写事务、状态快照、编号
  seed.py       8 片 6 评委演示数据
  solver.py     最小费用最大流改派求解器 + 方案校验
  schemas.py    Pydantic 请求模型
  main.py       全部 HTTP 接口与事务编排
tests/          pytest（323 个用例）
  oracle.py     暴力最优解 oracle
  test_solver.py    种子最优性 + 300 随机对拍 + 边界
  test_api.py       接口/限额/评语/改派/两轮新号规则
  test_interleave.py 顺序交错 + 真实 uvicorn 并发竞态
scripts/
  evaluate_seed.py          种子方案 vs oracle 打印
  live_interleave_check.py  子进程启动 uvicorn 的 23 项端到端实测
Dockerfile  docker-compose.yml  requirements.txt  pytest.ini
```

运行测试：

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -q
python scripts/live_interleave_check.py     # 真实 HTTP 端到端交错实测
python scripts/evaluate_seed.py              # 种子方案与暴力 oracle 对照
```

## 8. 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `FESTIVAL_DB` | 仓库 `data/festival.db`；Compose 内 `/data/festival.db` | SQLite 路径 |
| `SEED_DEMO` | `1` | 空库启动时播种演示数据 |
| `ALLOW_RESET` | `1` | 是否开放 `POST /api/admin/reset`（生产部署建议设 `0`） |
| `FESTIVAL_HOST` / `FESTIVAL_PORT` | `0.0.0.0` / `8000` | 仅辅助脚本/文档，uvicorn 命令行参数优先 |

## 9. 设计取舍与边界

- 改派是**全局重优化**：为腾出容量，求解器可能撤销并重组与退出者无直接关系的在任任务，
  但目标函数把这类撤销压到最少；所有已交任务在任何方案中都不可动。
- 一次改派后退出者 `is_active=0`，其历史已交评语保留；对已退出者重复调用是幂等的空优化。
- 服务为单进程 FastAPI（同步端点跑在线程池）+ SQLite 单文件，面向电影节秘书这一小规模
  内部场景（≤8 片、≤6 评委、≤16+ 指派）；并发正确性由 SQLite 写事务保证，无需外部队列。
- 未包含登录鉴权（题目未要求）；`/api/admin/*` 与重置接口在生产环境应加网关/鉴权或关闭重置。
