# 实测报告与交付说明

日期：2026-12-01
范围：短片节评委改派服务（FastAPI + SQLite + Docker Compose）的实现核对与交评语/改派交错实测。

## 1. 测试环境

| 项 | 实际值 |
| --- | --- |
| OS | Linux 6.8（Debian 12 用户态），uid 1001，无 sudo |
| Python | 3.11.2 |
| SQLite（模块自带） | 3.40.1（支持 `RETURNING`/部分索引/WAL） |
| 运行依赖（`requirements.txt` 钉版） | fastapi 0.115.6、uvicorn[standard] 0.34.0、pydantic 2.10.4 |
| 测试依赖 | pytest 8.3.4、httpx 0.28.1（装在独立虚拟环境 `/tmp/venv`） |
| Docker | **本沙箱无 docker/podman/containerd 二进制与守护进程，且 `unshare -Ur` 被禁止**，无法实际执行 `docker compose up` |

为尽量等价验证容器路径，另建干净虚拟环境 `/tmp/cvenv`，仅 `pip install -r requirements.txt`
（解析结果与钉版完全一致：fastapi 0.115.6 / uvicorn 0.34.0 / pydantic 2.10.4），
并用其中的 `python -m uvicorn app.main:app --host 127.0.0.1 --port <随机>`
（与 Dockerfile `CMD` 相同的命令）跑通全部端到端实测（23/23）。
`docker-compose.yml` 已用 YAML 解析校验（服务、端口 `8000:8000`、命名卷 `festival-data`、
build context `.` 均正确）；Dockerfile 为标准 `python:3.11-slim-bookworm` + 分层 pip 安装 +
`/api/health` HEALTHCHECK。

## 2. 自动化测试：323 个用例全部通过

命令：`/tmp/venv/bin/python -m pytest tests/ -q`

```
323 passed, 3 warnings in ~4.1s
```

| 文件 | 用例数 | 覆盖 |
| --- | ---: | --- |
| `tests/test_solver.py` | 303 | 演示种子最优解与暴力 oracle 一致（R=1）；**300 个随机小实例**求解器 vs 独立暴力穷举的可行性与最小撤销数逐项对拍；退出者不存在、容量不足不可行等边界；结果确定性 |
| `tests/test_api.py` | 17 | 快照/种子数据、交评语成功/重复 409/校验 422/404、dry-run 不落库、J6 正式改派全流程、废号 410、新号 A-0017 交评、重复改派幂等零变更、不可行 409 且原分工保留、8 片/6 评委限额、手工指派四类约束、改上限/片目不得破坏现状、重置与 403、撤号后同片同人新号（A-0001→A-0002）、**两轮改派把 R1 撤销的 (J5,F05)=A-0010 以新号 A-0025 重新领回**、路径别名 |
| `tests/test_interleave.py` | 3 | 顺序交错（先交 A-0006 再改派，最优值与 oracle 一致）；关键任务 A-0010 先交导致排不齐→409 且原号仍可用；**真实 uvicorn 子线程服务器上 6 个交评线程与改派请求的并发竞态** |

稳定性：

- 并发竞态用例单独重复 **30 次全部通过**（不同交错下「先交成保留 / 撞撤号 410」的比例
  从 0:6 到 6:0 不等，结局断言均自洽）；
- 全量套件连续多轮 `322/323 passed`（新增别名用例后为 323），并做过 10 轮压力循环。

求解器与 oracle 在演示种子上的对照输出（`scripts/evaluate_seed.py`）：

```
=== solver ===
feasible: True reason: None
metrics: {'films': 8, 'judges_available': 5, 'slots_filled_by_flow': 14,
 'kept_incumbent_pending': 7, 'revoked_incumbent_pending': 1,
 'revoked_exiting_pending': 6, 'created_new_assignments': 7,
 'fixed_submitted_reviews': 2}
incumbent revoke: A-0010 (F05,J5)
oracle: feasible True min revoked incumbent: 1
MATCH: solver optimum = oracle optimum
verify problems: []
```

## 3. 端到端实测：交评语与改派交错（真实 HTTP 子进程）

命令：`/tmp/venv/bin/python scripts/live_interleave_check.py`
（另用钉版干净环境 `/tmp/cvenv` 复跑一次，结果相同）

```
================ 实测汇总 ================
通过 23/23
SCRIPT_EXIT=0
```

四个阶段的实测结果（节选最终一次运行 `/tmp/live-final.log`）：

- **Phase 0 `/docs`**：`GET /docs` → 200 且页面含 Swagger；`/openapi.json` 注册 11 个路径，
  含 `/api/reassignments`、`/api/reassignments/{exiting_judge_id}`、
  `/api/assignments/{assignment_id}/reviews`、`/api/admin/reset`。
- **Phase 1 顺序交错**：重置后先交 `A-0006`（J3/F03）→200；对「交完评语的库状态」用独立
  暴力 oracle 得最小撤销数 1；`dry_run` 返回 `api_R=1 oracle_R=1`；正式改派 →200 applied，
  指标 `slots_filled_by_flow=13, kept=6, revoked_incumbent=1, revoked_exiting=6, created=7`
  （A-0006 转为固定边后需求少 1）；`A-0006` 仍为 submitted 且评语原文在；
  被撤号 `A-0007` 再交 → **410**；新发首号 `A-0017` 交评 → **200**；改派后全局不变量通过。
- **Phase 2 排不齐保留原分工**：重置后先交基线中唯一会被撤的在任任务 `A-0010`（J5/F05）。
  实测发现这会使 J5 上限被已交任务占满、全局覆盖无解（求解器与暴力 oracle 均判不可行）：
  改派返回 **409 `infeasible`**，响应附 `original_division`；全库无 revoked 行、J6 仍 `is_active=1`、
  审计留一条 `infeasible`；原指派号 `A-0007` 照常交评 →200。这正是题目要求的
  「排不齐就保留原分工」在交错场景下的行为。
- **Phase 3 真实并发竞态**：6 个 J6 未交号 `A-0005/0007/0009/0011/0013/0015` 由 6 个线程
  在同一屏障后同时交评，主线程同时 POST 改派。多轮运行中观测到各种胜负组合，例如：
  `6 个并发交评：1 个先交成并保留，5 个撞上撤号返回 410`；
  压力运行中还出现过 `5 保留 / 1 撤`、`0 保留 / 6 撤`、`2 保留 / 4 撤` 乃至
  `6 保留 / 0 撤`（此时 J6 全部评语先交成，方案零新建、零在任撤销，改派仍正确 applied）。
  每个号都校验了 HTTP 结局与数据库状态、撤销清单完全一致；撤号二次提交仍 410；
  种子 `A-0001/A-0003` 两条 J6 评语始终 submitted；竞态后每片 2 名不同评委、片目/上限全部满足。
- **Phase 4 重置**：`POST /api/admin/reset` →200，计数恢复 `films=8 judges=6 assignments=16`。

另在 8000 端口按容器 CMD 做了 curl 冒烟（`FESTIVAL_DB=/tmp/smoke-festival.db`）：

```
GET /api/health -> {"status":"ok", ...}
GET /docs -> 200 text/html; charset=utf-8（页面标题“短片节评委改派接口”）
POST /api/reassignments/J6 -> 200 applied R-001
  metrics: revoked_incumbent_pending=1, revoked_exiting_pending=6, created_new_assignments=7
  first created: {'id': 'A-0017', 'film_id': 'F03', 'judge_id': 'J2'}
POST /api/assignments/A-0007/reviews -> HTTP 410
  {"detail":{"error":"assignment_revoked","assignment_id":"A-0007",
   "revoke_reason":"reassignment:R-001:exiting", ...}}
```

冒烟后已停止该进程并清理临时库；`/workspace/data` 未留下数据库文件。

## 4. 核对改动中发现并修复的问题

1. **校验器误判退出者上限**：初版 `verify_plan` 对退出者已交（可能占满其上限）的固定边
   也做容量校验，导致随机对拍中把合法流方案误判为 `plan_verification_failed`。
   已改为退出者不参与改派后容量约束（其已交评语照算、且禁止给它新建边），与求解器语义一致。
2. **落库后重复用“改前快照方案”校验**：应用撤销后旧号已是 `revoked`，旧校验会误报
   “decision references non-pending assignment”。改为新增 `_check_applied_invariants`
   直接校验落库后的最终数据库状态。
3. **`JSONResponse` 位置参数误用**：dry-run 分支写成 `JSONResponse(200, payload)`，
   Starlette 把 payload 当成 `status_code` 抛 `TypeError`；改为关键字参数。
   该问题由 `test_dry_run_does_not_mutate` 立即捕获。
4. **测试夹具被 lifespan 重新播种**：`empty_client` 用例进入 TestClient 上下文触发 startup，
   空库被演示数据播种，导致限额用例假失败；夹具改为显式建库、不进入上下文
   （真实 uvicorn 夹具与容器启动仍走 lifespan 播种）。
5. **竞态测试对“零新建”的假设**：压力循环中偶发 `created[0]` IndexError——当 6 个退出者
   任务全部先交成时，最优方案确实不需要新号。测试改为有新号验新号、无新号则验保留号；
   修复后竞态用例 30/30 稳定。

此外，实测确认了两个重要的领域语义并固化为回归测试：

- 基线方案的唯一在任撤销 `A-0010`（J5/F05）若在改派前已交评语，改派会因容量耦合变为
  不可行，系统正确保留原分工（`test_early_critical_review_makes_reassign_infeasible_and_keeps_original`）。
- 两轮改派可完整演示新号规则：R1 撤销 `A-0010` 后放开容量，R2 换掉 J3，
  求解器让 J5 以**新号 `A-0025`** 重新领 F05；旧号 `A-0010` 仍 410，新号交评 200
  （`test_two_round_reassignment_brings_back_pair_with_new_number`）。

## 5. 交付物清单（`/workspace`）

```
Dockerfile                     容器镜像（python:3.11-slim，钉版依赖，HEALTHCHECK）
docker-compose.yml             Compose 服务：8000 端口、/data 命名卷、环境开关
requirements.txt               fastapi/uvicorn/pydantic 钉版
pytest.ini                     测试配置
README.md                      实现与使用说明（含 /docs 演示脚本、API、算法、并发）
TEST_REPORT.md                 本报告
.dockerignore / .gitignore
app/
  config.py                    环境配置
  db.py                        schema/WAL/写事务/快照/编号
  seed.py                      8 片 6 评委演示数据
  solver.py                    最小费用最大流精确求解 + 方案校验
  schemas.py                   请求模型
  main.py                      全部接口与事务编排
tests/                         323 个 pytest 用例 + 暴力 oracle + 真实服务器竞态夹具
scripts/
  evaluate_seed.py             种子最优性对照脚本
  live_interleave_check.py      23 项真实 HTTP 端到端交错实测（可重复执行）
```

## 6. 余项与已知限制

1. **未在本沙箱实际执行 `docker compose up`**：环境无 Docker 守护进程且禁止用户命名空间。
   已完成的等价验证：compose YAML 解析通过；按 `requirements.txt` 在干净 venv 安装成功；
   以 Dockerfile 同款 uvicorn CMD 在 8000 端口冒烟通过；端到端脚本在钉版环境 23/23。
   在有 Docker 的机器上执行 `docker compose up --build` 即可按 README 第 1 节演示；
   若镜像构建期拉取 `python:3.11-slim-bookworm` 或 pip 源受网络限制，需配置可用镜像源。
2. 服务按题目规模设计为单进程 + SQLite（WAL）；已用多线程真实 HTTP 竞态验证写串行化与
   状态自洽，但未做跨进程/多 worker 部署压测；compose 默认单副本。若未来多 worker，
   需保证所有写路径仍走同一 SQLite 与 `BEGIN IMMEDIATE`（当前已满足），或迁移到 Postgres。
3. 未做身份认证/授权与操作审计鉴权；`POST /api/admin/reset` 与片/评委管理接口面向秘书内网使用，
   生产部署建议将 `ALLOW_RESET=0` 并在网关加鉴权。
4. 评分为可选 `0–100` 整数、评语为纯文本（最长 4000 字）；题目只要求评语，评分字段为演示便利。
5. 演示数据是刻意构造的“紧容量 + 片目冲突”算例（最优需撤 1 条在任任务），用于展示优化目标；
   管理接口支持任意自定义数据与不可行场景，测试中已覆盖。
6. 工作区改动未创建 git 提交（按约定仅在用户要求时提交）；当前分支 `main`，工作树新增上述文件。

---

# 增补（2026-12-02，v1.1.0）：单次领阅链接

## 7. 需求与实现

需求：两片评语都收齐后（评委退出前交的也算），秘书按片号签发**单次领阅链接**；
片方凭链接 + 客户端生成的领取编号领取，回包**只给片名和两份评语原文**；
链接只认第一个成功领取的编号；回包丢失凭原编号重试仍得首次内容；
重置演示作废未领旧链接、已领的凭原编号仍可重试；重启后亦然；
领取与重置碰撞时只可能出现「领到重置前评语且能重试」或「领不到」；重置失败链接状态照旧。

实现（纯标准库 `secrets/json/sqlite3` + 既有 FastAPI/Pydantic，无新依赖）：

1. **新表 `review_links`**（`app/db.py` SCHEMA，`CREATE TABLE IF NOT EXISTS`，
   旧库重启自动补表）：`token` 主键（`rl_` + `secrets.token_urlsafe(20)`）、
   `film_id`（刻意软引用、不加外键，以跨重置存活）、
   `status ∈ issued/claimed/revoked`、`claim_id`（首个成功编号）、
   `response_json`（首次回包快照）、时间戳与 `revoke_reason`。
2. **签发** `POST /api/review-links`（body `{"film_id"}`）与嵌套别名
   `POST /api/films/{film_id}/review-links`：在 `BEGIN IMMEDIATE` 事务内校验片存在、
   该片 `status='submitted'` 且评语非空的指派恰有两条（按指派号升序取原文；
   种子中 J6 退出前交的 `A-0001/A-0003` 自然计入），不足 → `409 reviews_not_complete`，
   片不存在 → `404`；201 返回 token、`status`、`claim_path/claim_url` 等秘书视图。
   另加 `GET /api/review-links` 与 `GET /api/review-links/{token}` 秘书查询；
   `/api/state` 快照新增 `review_links`。
3. **领取** `POST /api/review-links/{token}/claim`（body `{"claim_id": "..."}`，
   兼容 `claim_number/claim_no/claimId/receipt_id/...` 别名与 `?claim_id=` 查询参数；
   另注册 `/api/review-links/{token}/claims`、`/api/links/{token}/claim` 兼容路径）。
   全部裁决在一个 `immediate_tx()` 写事务内：
   - 令牌未知 → `404 review_link_not_found`；
   - `revoked` → `410 review_link_revoked`；
   - `claimed` 且 `claim_id` 相同 → 直接重放 `response_json` 快照（幂等）；
   - `claimed` 且编号不同 → `409 review_link_already_claimed`；
   - `issued` → 读片名 + 两份原文，构造**仅含** `{"film_title","review_texts"}` 的回包，
     快照入库并用条件更新 `... SET status='claimed', claim_id=?, response_json=?
     WHERE token=? AND status='issued'` 核对 `rowcount=1` 完成 first-wins 绑定，
     返回 `ClaimOut`（response_model 强制两字段、`review_texts` 恰 2 条）。
4. **重置语义**（`app/seed.py: reset_to_demo`，与重播同一事务）：
   先 `UPDATE review_links SET status='revoked', revoke_reason='demo_reset'
   WHERE status='issued'`——未领链接作废；`claimed` 行与快照不动。
   重置中任何异常 → `immediate_tx` 整体 ROLLBACK，链接状态照旧
   （已用 monkeypatch 在真实事务链路上注入「重置语句执行后抛错」验证）。
5. **竞态线性化**：领取与重置/并发领取都走 `BEGIN IMMEDIATE`，SQLite 写锁串行化：
   领取先提交则快照跨重置保留、可重试；重置先提交则链接已 revoked、领取 410。
   重启持久性由 SQLite 文件 + 命名卷保证，新表随 SCHEMA 幂等创建。
6. 文档与演示：`README.md` 增补功能说明、/docs curl 脚本、API 表、数据模型、
   竞态小节与设计取舍；首页 `/` 演示顺序加入领阅链接步骤；FastAPI title/version→1.1.0。
   `docker-compose.yml`/`Dockerfile`/`requirements.txt` **无需改动**
   （新代码只依赖标准库与既有钉版栈，`COPY app ./app` 自动带上）。

## 8. 自动化测试：336 个用例全部通过

命令（为本沙箱新建的用户态依赖环境 `/tmp/pyhome`，钉版依赖与 requirements 一致）：

```bash
HOME=/tmp/pyhome PYTHONPATH=/workspace python -m pytest tests/ -q
# 336 passed, 3 warnings in ~22s
```

- 原有 **323** 个用例（solver 对拍、API、交错竞态）**零回归**；
- 新增 `tests/test_review_links.py` **13** 个用例，单独连跑 3 轮均 `13 passed`：
  签发门槛（F01/F02 仅 1 条→409、F03 0 条、未知片 404、坏片号 422）、
  链接元数据与嵌套路由/列表/单查/快照、领取回包字段恰好两个且顺序正确
  （含 J6 种子评语）、字段/路径别名与 query 编号、缺编号 400、未知令牌 404、
  同编号三次重试逐字一致、异编号 409 且胜者可重试、
  **重置后未领→410/已领→原编号返回重置前快照**（并白盒确认现库 A-0004 评语已清空、
  快照仍在）、**重置中途失败整体回滚链接仍可领**、`ALLOW_RESET=0`→403 链接可用、
  对同一 DB 重跑 `init_db` 模拟重启后行与快照可读、
  以及两个真实 uvicorn 线程服务器竞态用例：
  - `test_two_claim_numbers_compete_for_one_link_live`：屏障后两编号并发争领，
    断言恰一个 200（回包最小且含专用评语）一个 409，胜者重试一致、败者重试仍 409；
  - `test_claim_vs_reset_race_rounds_live`：**30 轮**屏障并发「领取×重置」，
    逐轮断言只可能是两种合法结局之一（200+同快照重试 / 410+重试仍 410），重置均 200。

原端到端脚本复跑：`python scripts/live_interleave_check.py` → **通过 23/23**。

## 9. 指定两项实测（真实 uvicorn 子进程 + 真实 HTTP）

新脚本 `scripts/live_link_check.py`（与 Dockerfile 相同的
`python -m uvicorn app.main:app --host 127.0.0.1 --port <随机>` 子进程，
临时 SQLite 文件；可用 `LINK_RACE_ROUNDS` 调轮数）。

```bash
HOME=/tmp/pyhome python3 scripts/live_link_check.py
# SCRIPT_EXIT=0   通过 94/94
```

关键实测输出（日志 `/tmp/link-live.log`）：

- **Phase 0 /docs**：`GET /docs` → 200 含 Swagger；`/openapi.json` 注册全部 6 个
  link 路径（规范 + 别名）。
- **Phase 1 契约**：未齐两份 → 409 `reviews_not_complete count=1`；签发 201 带
  `rl_` 令牌与 `claim_url`；首次领取 200，回包键恰为 `['film_title','review_texts']`，
  内容为 `["影像克制而有力量……（J6 退出前 A-0001 原文）", "链接实测：F01 第二位评委……"]`；
  同编号重试 `same=True`；复数路径+`claim_number` 别名、`?claim_id=`、
  `/api/links`+`receipt_id` 均 200；缺编号 400；未知令牌 404。
- **Phase 2 两个编号争领（题目指定实测一）**：两线程同一屏障后并发 POST 同链接，
  耗时约 0.10s，首轮观测 `competitor-A-... -> 200，competitor-B-... -> 409`；
  胜者回包仅两字段且含专用标记评语，败者错误码 `review_link_already_claimed`；
  胜者原编号重试内容逐字一致，败者原编号重试仍 409。
  100 轮压力复跑（`/tmp/link-live-100.log`，**134/134**）中争领结果反转：
  `competitor-A -> 409，competitor-B -> 200`，证明先成功的编号是随机调度赢家、
  裁决本身与编号无关。
- **Phase 3 领取碰上重置（题目指定实测二）**：60 轮「屏障后领取线程 × 重置线程」
  真实并发，**两类结局都被实际打到**：
  `领取先提交（领到重置前评语且原编号可重试同一快照）16 轮；
   重置先提交（领取 410 且重试仍 410）44 轮；共 60 轮`，94 项断言全过。
  100 轮压力复跑分布为 **35 / 65**，134/134 全过；每轮都校验了
  「200 则重试 body 与首次完全相等且含本轮专用标记」或「410 则错误码与重试一致」。
- **Phase 4 确定性顺序补证**：先领后重置 → 重置 200 后原编号重试仍返回重置前
  专用评语快照，而现库 `A-0002` 已回到 `pending/review_text=None`；
  先重置后领未领链接 → 410 `review_link_revoked/revoke_reason=demo_reset`。
- **Phase 5 重启**：杀掉 uvicorn 子进程并用**同一数据库文件、同一端口**重启，
  已领链接原编号重试 → 200 且与首次一致；重置作废链接重启后仍 410；
  重启后为 F03 新交两条评语并签发/领取新链接 → 200《山那边》两份评语
  （验证 `CREATE TABLE IF NOT EXISTS` 对既有库的兼容）。
- **Phase 6 重置失败路径**：另起 `ALLOW_RESET=0` 子进程，`POST /api/admin/reset`
  → 403 `reset_disabled`；随后签发并领取链接 → 200，链接状态 `claimed` 不受影响
  （事务内失败回滚由 pytest 的 monkeypatch 用例覆盖）。
- **8000 端口 Docker-CMD 等价冒烟**（`FESTIVAL_DB=/tmp/smoke8000/festival.db`，
  `uvicorn app.main:app --host 0.0.0.0 --port 8000`，与 Dockerfile CMD 同形）：
  `/docs` 200、OpenAPI 含 link 路径；完整 curl 风格流程
  交 A-0002→签发→领取→同编号重试 identical=True→异编号 409→重置→胜者重试
  snapshot preserved=True→F02 未齐签发 409→交齐签发→重置→未领链接 410，全部符合预期。

## 10. Docker Compose 核对与未完成项

- 本沙箱仍**没有 docker/podman 二进制、没有 `/var/run/docker.sock`、
  `unshare -Ur` 返回 Operation not permitted**（用户命名空间被禁，无法 rootless 容器），
  因此无法在此实际执行 `docker compose up --build`；这是环境限制而非交付缺口。
  已完成的等价核对：`docker-compose.yml` 经 PyYAML 解析通过
  （服务 `festival-api`、`8000:8000`、命名卷 `festival-judge-data:/data`、
  `FESTIVAL_DB=/data/festival.db`、`ALLOW_RESET=1` 均正确）；
  `Dockerfile` 仍为 `python:3.11-slim-bookworm` + 钉版依赖 + HEALTHCHECK +
  与实测相同的 uvicorn CMD；依赖清单未变，新代码无第三方新增。
  在有 Docker 的机器上 `docker compose up --build` 后打开 `http://localhost:8000/docs`，
  可见新的 `review-links` 标签组与本报告第 3 节的演示步骤。
- 依赖环境说明：本会话沙箱系统 Python 3.11.2 无 pip/venv/ensurepip，
  已用 `get-pip.py` 引导到 `HOME=/tmp/pyhome` 用户站点并安装
  fastapi 0.115.6 / uvicorn[standard] 0.34.0 / pydantic 2.10.4 /
  pytest 8.3.4 / httpx 0.28.1（与 requirements 钉版一致），全部测试与实测均在此环境完成。
- 未做/限制：
  1. 未在真实 Docker 守护进程中跑 Compose（如上）；
  2. 领阅链接为「持链即领」的不透明凭证，题目未要求过期时间、吊销列表或鉴权，
     故未加 TTL/管理吊销接口；生产部署建议加网关鉴权与链接过期策略；
  3. 为对接不确定性，领取接口额外接受若干路径/字段别名，规范契约以 README 第 4 节为准；
  4. 未创建 git 提交（按约定仅在用户要求时提交）；工作区沿用会话开始时的索引状态
     （基线文件在索引中为 staged deletion、工作树为完整文件），所有改动都在工作树中；
  5. 竞态轮次中两类结局的比例受调度影响（60 轮为 16:44，100 轮为 35:65，
     争领赢家编号也会互换），但「每轮结局必属两种合法情形」由 94/134 项断言与
     pytest 30 轮用例反复保证。
