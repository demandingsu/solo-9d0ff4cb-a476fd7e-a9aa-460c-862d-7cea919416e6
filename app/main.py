"""短片节评委改派服务（FastAPI + SQLite）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
然后打开 http://localhost:8000/docs 交互演示。

核心流程见 README 与 app/solver.py。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import config, db
from .db import assignment_to_dict, immediate_tx, load_state
from .schemas import (
    AssignmentCreateIn,
    ClaimIn,
    ClaimOut,
    FilmCreateIn,
    JudgeCreateIn,
    JudgeUpdateIn,
    ReassignIn,
    ReviewIn,
    ReviewLinkIssueIn,
    ReviewLinkOut,
)
from .seed import reset_to_demo
from .solver import (
    PENDING,
    SUBMITTED,
    AssignmentRow,
    solve_reassignment,
    verify_plan,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 容器/本地首次启动自动建表并播种演示数据；已存在库则保持不动
    # （新版本启动时 CREATE TABLE IF NOT EXISTS 会补上领阅链接表）。
    db.init_db()
    yield


app = FastAPI(
    title="短片节评委改派与评语领阅接口",
    description=(
        "8 部片、6 名评委上限的短片节分工服务。\n\n"
        "- 凭指派号 `A-xxxx` 交评语：`POST /api/assignments/{id}/reviews`\n"
        "- 换掉一名评委并求最优新分工：`POST /api/reassignments`\n"
        "- 两片评语收齐后，秘书按片号签发**单次领阅链接**："
        "`POST /api/review-links`（或 `POST /api/films/{film_id}/review-links`）\n"
        "- 片方凭链接令牌 + 客户端生成的领取编号领取："
        "`POST /api/review-links/{token}/claim`，回包只有片名与两份评语原文；"
        "同一编号重试幂等，不同编号争领只有第一个成功。\n\n"
        "改派最小化撤销在任评委的未交任务；已交评语固定保留；"
        "排不齐时原分工原样保留。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# 序列化辅助
# --------------------------------------------------------------------------- #

def _judge_view(conn: sqlite3.Connection, j: dict[str, Any]) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM assignments WHERE judge_id=? "
        "GROUP BY status",
        (j["id"],),
    ).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    active = counts.get(PENDING, 0) + counts.get(SUBMITTED, 0)
    return {
        **j,
        "eligible_film_ids": sorted(
            r["film_id"]
            for r in conn.execute(
                "SELECT film_id FROM judge_films WHERE judge_id=? ORDER BY film_id", (j["id"],)
            )
        ),
        "pending_count": counts.get(PENDING, 0),
        "submitted_count": counts.get(SUBMITTED, 0),
        "revoked_count": counts.get("revoked", 0),
        "active_assignment_count": active,
        "remaining_capacity": int(j["capacity"]) - active,
    }


def _film_view(conn: sqlite3.Connection, f: dict[str, Any]) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT a.id, a.judge_id, a.status, j.name AS judge_name "
        "FROM assignments a JOIN judges j ON j.id = a.judge_id "
        "WHERE a.film_id=? AND a.status IN ('pending','submitted') "
        "ORDER BY a.id",
        (f["id"],),
    ).fetchall()
    return {
        **f,
        "active_assignments": [dict(r) for r in rows],
        "assigned_judge_ids": [r["judge_id"] for r in rows],
    }


def _division_view(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """当前有效分工（pending + submitted），带片名/评委名。"""
    rows = conn.execute(
        """
        SELECT a.*, f.title AS film_title, j.name AS judge_name
        FROM assignments a
        JOIN films f ON f.id = a.film_id
        JOIN judges j ON j.id = a.judge_id
        WHERE a.status IN ('pending','submitted')
        ORDER BY f.seq, a.id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _check_applied_invariants(conn: sqlite3.Connection, exiting_id: str) -> list[str]:
    """改派落库后对最终数据库状态做独立硬约束校验。"""
    state = load_state(conn)
    problems: list[str] = []
    cap = {j["id"]: int(j["capacity"]) for j in state.judges}
    load: dict[str, int] = {}
    by_film: dict[str, list[AssignmentRow]] = {f["id"]: [] for f in state.films}
    for a in state.assignments:
        if a.status not in (PENDING, SUBMITTED):
            continue
        by_film.setdefault(a.film_id, []).append(a)
        load[a.judge_id] = load.get(a.judge_id, 0) + 1
        if a.film_id not in state.eligibility.get(a.judge_id, set()):
            problems.append(f"eligibility violated: {a.judge_id} -> {a.film_id}")

    for f in state.films:
        rows = by_film.get(f["id"], [])
        if len(rows) != 2:
            problems.append(f"film {f['id']} has {len(rows)} active assignments")
        elif len({a.judge_id for a in rows}) != 2:
            problems.append(f"film {f['id']} has duplicate judge")

    for jid, n in load.items():
        if jid != exiting_id and n > cap.get(jid, 0):
            problems.append(f"judge {jid} load {n} exceeds cap {cap.get(jid)}")

    # 退出者身上不得再有未交有效任务（已交评语保留）。
    for a in state.assignments:
        if a.judge_id == exiting_id and a.status == PENDING:
            problems.append(f"exiting judge {exiting_id} still has pending {a.id}")
    return problems


def _reassignment_views(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM reassignments ORDER BY created_at, id").fetchall():
        item = dict(r)
        if item.get("plan_json"):
            try:
                item["plan"] = json.loads(item["plan_json"])
            except json.JSONDecodeError:
                item["plan"] = None
        out.append(item)
    return out


def _claim_path(token: str) -> str:
    return f"/api/review-links/{token}/claim"


def _review_link_view(r: sqlite3.Row, base_url: str | None = None) -> dict[str, Any]:
    """秘书侧链接视图：只含链接元数据，不含评语快照内容。"""
    claim_path = _claim_path(r["token"])
    view: dict[str, Any] = {
        "token": r["token"],
        "film_id": r["film_id"],
        "status": r["status"],
        "claim_id": r["claim_id"],
        "created_at": r["created_at"],
        "claimed_at": r["claimed_at"],
        "revoked_at": r["revoked_at"],
        "revoke_reason": r["revoke_reason"],
        "claim_path": claim_path,
    }
    view["claim_url"] = (base_url or "").rstrip("/") + claim_path if base_url else claim_path
    return view


def _review_link_views(conn: sqlite3.Connection, base_url: str | None = None) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM review_links ORDER BY rowid").fetchall()
    return [_review_link_view(r, base_url) for r in rows]


def _collect_film_reviews(conn: sqlite3.Connection, film_id: str) -> list[str]:
    """取一部片已收齐的两份评语原文（按指派号升序，保证顺序确定）。

    已交评语的指派不可撤销；每片始终只有两个有效名额，因此收齐时恰为两条。
    退出评委（如 J6）退出前提交的评语与其他评语一视同仁。
    """
    rows = conn.execute(
        "SELECT review_text FROM assignments "
        "WHERE film_id=? AND status='submitted' AND review_text IS NOT NULL "
        "ORDER BY id",
        (film_id,),
    ).fetchall()
    return [r["review_text"] for r in rows]


def snapshot(conn: sqlite3.Connection, base_url: str | None = None) -> dict[str, Any]:
    state = load_state(conn)
    return {
        "limits": {"films": config.FILM_LIMIT, "judges": config.JUDGE_LIMIT},
        "films": [_film_view(conn, f) for f in state.films],
        "judges": [_judge_view(conn, j) for j in state.judges],
        "assignments": [
            assignment_to_dict(r)
            for r in conn.execute("SELECT * FROM assignments ORDER BY created_at, id")
        ],
        "division": _division_view(conn),
        "reassignments": _reassignment_views(conn),
        "review_links": _review_link_views(conn, base_url),
    }


def http_error(status: int, error: str, **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"error": error}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


# --------------------------------------------------------------------------- #
# 基础 / 快照
# --------------------------------------------------------------------------- #

@app.get("/api/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "festival-judge-reassignment", "db": config.DB_PATH}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> str:
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>短片节评委改派</title><style>
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:860px;margin:48px auto;padding:0 20px;color:#1f2937;line-height:1.7}
h1{font-size:28px} code{background:#f3f4f6;padding:2px 6px;border-radius:4px}
a.btn{display:inline-block;margin:8px 8px 8px 0;padding:10px 18px;border-radius:8px;text-decoration:none;color:#fff;background:#2563eb}
a.sec{background:#0f766e} ul li{margin:6px 0}
</style></head><body>
<h1>短片节评委改派与评语领阅服务</h1>
<p>8 部片、6 名评委；SQLite 保存初始分工、可评片目与评片上限，并提供单次领阅链接。</p>
<p>
<a class="btn" href="/docs">Swagger /docs 交互演示</a>
<a class="btn sec" href="/redoc">ReDoc 文档</a>
<a class="btn" href="/api/state" style="background:#6b7280">GET /api/state 完整快照</a>
</p>
<h2>推荐演示顺序（在 /docs 中直接 Try it out）</h2>
<ol>
<li><code>GET /api/state</code>：查看 8 片、6 评委、初始 16 条指派（A-0001/A-0003 已是退出者 J6 提交的评语）。</li>
<li><code>POST /api/assignments/A-0006/reviews</code>：凭指派号交一条评语（可与改派交错）。</li>
<li><code>POST /api/reassignments</code>，body <code>{"exiting_judge_id":"J6"}</code>：返回最优新分工；
本数据下仅撤销 1 条在任未交任务（A-0010）+ J6 的 6 条未交任务，新发 7 个指派号。</li>
<li>对被撤号（如 <code>A-0007</code>）再交评语 → 410 指派号已作废；对新号（如 <code>A-0017</code>）交评语 → 200。</li>
<li>构造排不齐的场景（收紧上限/片目）后再次改派 → 409 <code>infeasible</code>，原分工不变。</li>
<li><b>领阅链接</b>：先把某片第二条评语交齐（如 <code>POST /api/assignments/A-0002/reviews</code>，
F01 的 A-0001 是退出者 J6 退出前交的，照样计入），再
<code>POST /api/review-links</code> body <code>{"film_id":"F01"}</code> 签发链接；
然后 <code>POST /api/review-links/{token}/claim</code> body
<code>{"claim_id":"片方生成的编号-001"}</code> 领取，回包只有片名与两份评语原文。
同编号重试返回相同内容；换一个编号争领 → 409。</li>
<li><code>POST /api/admin/reset</code>（compose 已开启 ALLOW_RESET）恢复演示数据：
未领链接作废（再领 → 410），已领链接仍可凭原编号重试。</li>
</ol>
<p>详见仓库 <code>README.md</code> 与 <code>TEST_REPORT.md</code>（含领阅链接并发/重置实测）。</p>
</body></html>"""


@app.get("/api/state", tags=["query"], summary="完整快照：片目、评委（片目/上限/负载）、全部指派、改派历史、领阅链接")
def get_state(request: Request, conn: sqlite3.Connection = Depends(db.get_conn)) -> dict[str, Any]:
    return snapshot(conn, base_url=str(request.base_url))


@app.get("/api/films", tags=["query"])
def list_films(conn: sqlite3.Connection = Depends(db.get_conn)) -> list[dict[str, Any]]:
    state = load_state(conn)
    return [_film_view(conn, f) for f in state.films]


@app.get("/api/judges", tags=["query"])
def list_judges(conn: sqlite3.Connection = Depends(db.get_conn)) -> list[dict[str, Any]]:
    state = load_state(conn)
    return [_judge_view(conn, j) for j in state.judges]


@app.get("/api/assignments", tags=["query"], summary="列出指派；可按 film_id/judge_id/status 过滤")
def list_assignments(
    film_id: str | None = Query(None),
    judge_id: str | None = Query(None),
    status: str | None = Query(None, pattern="^(pending|submitted|revoked)$"),
    conn: sqlite3.Connection = Depends(db.get_conn),
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM assignments WHERE 1=1"
    params: list[Any] = []
    if film_id:
        sql += " AND film_id=?"
        params.append(film_id)
    if judge_id:
        sql += " AND judge_id=?"
        params.append(judge_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    sql += " ORDER BY created_at, id"
    return [assignment_to_dict(r) for r in conn.execute(sql, params)]


@app.get("/api/assignments/{assignment_id}", tags=["query"])
def get_assignment(assignment_id: str, conn: sqlite3.Connection = Depends(db.get_conn)) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM assignments WHERE id=?", (assignment_id,)).fetchone()
    if row is None:
        raise http_error(404, "assignment_not_found", assignment_id=assignment_id)
    return assignment_to_dict(row)


@app.get("/api/reassignments", tags=["reassignment"])
def list_reassignments(conn: sqlite3.Connection = Depends(db.get_conn)) -> list[dict[str, Any]]:
    return _reassignment_views(conn)


# --------------------------------------------------------------------------- #
# 管理端：片 / 评委 / 手动指派（受 8 片、6 评委上限约束）
# --------------------------------------------------------------------------- #

@app.post("/api/films", status_code=201, tags=["admin"], summary="新增影片（最多 8 部）")
def create_film(body: FilmCreateIn) -> dict[str, Any]:
    with immediate_tx() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM films").fetchone()["c"]
        if count >= config.FILM_LIMIT:
            raise http_error(409, "film_limit_reached", limit=config.FILM_LIMIT)
        fid = body.id
        if fid is None:
            fid = db.next_id(conn, "film", "F", width=4)
        if conn.execute("SELECT 1 FROM films WHERE id=?", (fid,)).fetchone():
            raise http_error(409, "film_id_exists", film_id=fid)
        seq = conn.execute("SELECT COALESCE(MAX(seq),0)+1 AS s FROM films").fetchone()["s"]
        conn.execute("INSERT INTO films(id, title, seq) VALUES (?, ?, ?)", (fid, body.title, seq))
        row = conn.execute("SELECT id, title, seq FROM films WHERE id=?", (fid,)).fetchone()
        return _film_view(conn, dict(row))


@app.post("/api/judges", status_code=201, tags=["admin"], summary="新增评委（最多 6 名）并设置可评片目/上限")
def create_judge(body: JudgeCreateIn) -> dict[str, Any]:
    with immediate_tx() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM judges").fetchone()["c"]
        if count >= config.JUDGE_LIMIT:
            raise http_error(409, "judge_limit_reached", limit=config.JUDGE_LIMIT)
        jid = body.id or db.next_id(conn, "judge", "J", width=4)
        if conn.execute("SELECT 1 FROM judges WHERE id=?", (jid,)).fetchone():
            raise http_error(409, "judge_id_exists", judge_id=jid)
        _validate_film_ids(conn, body.eligible_film_ids)
        conn.execute(
            "INSERT INTO judges(id, name, capacity, is_active) VALUES (?, ?, ?, 1)",
            (jid, body.name, body.capacity),
        )
        _replace_eligibility(conn, jid, body.eligible_film_ids)
        row = conn.execute("SELECT id, name, capacity, is_active FROM judges WHERE id=?", (jid,)).fetchone()
        return _judge_view(conn, dict(row))


def _validate_film_ids(conn: sqlite3.Connection, film_ids: list[str]) -> None:
    unknown = [
        fid for fid in dict.fromkeys(film_ids)
        if not conn.execute("SELECT 1 FROM films WHERE id=?", (fid,)).fetchone()
    ]
    if unknown:
        raise http_error(400, "unknown_film_ids", unknown_film_ids=unknown)


def _replace_eligibility(conn: sqlite3.Connection, judge_id: str, film_ids: list[str]) -> None:
    conn.execute("DELETE FROM judge_films WHERE judge_id=?", (judge_id,))
    for fid in dict.fromkeys(film_ids):
        conn.execute(
            "INSERT OR IGNORE INTO judge_films(judge_id, film_id) VALUES (?, ?)",
            (judge_id, fid),
        )


@app.put("/api/judges/{judge_id}", tags=["admin"], summary="修改评委姓名/上限/可评片目（不得破坏现有有效分工）")
def update_judge(judge_id: str, body: JudgeUpdateIn) -> dict[str, Any]:
    with immediate_tx() as conn:
        row = conn.execute("SELECT * FROM judges WHERE id=?", (judge_id,)).fetchone()
        if row is None:
            raise http_error(404, "judge_not_found", judge_id=judge_id)
        name = body.name if body.name is not None else row["name"]
        capacity = body.capacity if body.capacity is not None else row["capacity"]

        active_rows = conn.execute(
            "SELECT film_id FROM assignments WHERE judge_id=? AND status IN ('pending','submitted')",
            (judge_id,),
        ).fetchall()
        active_films = {r["film_id"] for r in active_rows}
        if capacity < len(active_rows):
            raise http_error(
                409, "capacity_below_current_load",
                judge_id=judge_id, capacity=capacity, active_assignment_count=len(active_rows),
            )

        if body.eligible_film_ids is not None:
            _validate_film_ids(conn, body.eligible_film_ids)
            new_set = set(body.eligible_film_ids)
            uncovered = sorted(active_films - new_set)
            if uncovered:
                raise http_error(
                    409, "eligibility_would_break_existing_assignments",
                    judge_id=judge_id, uncovered_film_ids=uncovered,
                )
            _replace_eligibility(conn, judge_id, body.eligible_film_ids)

        conn.execute("UPDATE judges SET name=?, capacity=? WHERE id=?", (name, capacity, judge_id))
        row = conn.execute("SELECT id, name, capacity, is_active FROM judges WHERE id=?", (judge_id,)).fetchone()
        return _judge_view(conn, dict(row))


@app.post("/api/assignments", status_code=201, tags=["admin"],
          summary="手工建立一条指派（同样受片满 2 人、可评片目、上限与唯一对约束）")
def create_assignment(body: AssignmentCreateIn) -> dict[str, Any]:
    with immediate_tx() as conn:
        film = conn.execute("SELECT * FROM films WHERE id=?", (body.film_id,)).fetchone()
        if film is None:
            raise http_error(404, "film_not_found", film_id=body.film_id)
        judge = conn.execute("SELECT * FROM judges WHERE id=?", (body.judge_id,)).fetchone()
        if judge is None:
            raise http_error(404, "judge_not_found", judge_id=body.judge_id)
        if not judge["is_active"]:
            raise http_error(409, "judge_inactive", judge_id=body.judge_id)
        if not conn.execute(
            "SELECT 1 FROM judge_films WHERE judge_id=? AND film_id=?",
            (body.judge_id, body.film_id),
        ).fetchone():
            raise http_error(409, "judge_ineligible_for_film",
                              judge_id=body.judge_id, film_id=body.film_id)

        film_active = conn.execute(
            "SELECT COUNT(*) AS c FROM assignments WHERE film_id=? AND status IN ('pending','submitted')",
            (body.film_id,),
        ).fetchone()["c"]
        if film_active >= 2:
            raise http_error(409, "film_already_has_two_judges", film_id=body.film_id)

        judge_active = conn.execute(
            "SELECT COUNT(*) AS c FROM assignments WHERE judge_id=? AND status IN ('pending','submitted')",
            (body.judge_id,),
        ).fetchone()["c"]
        if judge_active >= judge["capacity"]:
            raise http_error(409, "judge_capacity_exceeded",
                             judge_id=body.judge_id, capacity=judge["capacity"])

        aid = db.next_id(conn, "assignment", "A", width=4)
        try:
            conn.execute(
                "INSERT INTO assignments(id, film_id, judge_id, status) VALUES (?, ?, ?, 'pending')",
                (aid, body.film_id, body.judge_id),
            )
        except sqlite3.IntegrityError:
            raise http_error(409, "active_pair_already_exists",
                             film_id=body.film_id, judge_id=body.judge_id)
        row = conn.execute("SELECT * FROM assignments WHERE id=?", (aid,)).fetchone()
        return assignment_to_dict(row)


# --------------------------------------------------------------------------- #
# 交评语：凭指派号
# --------------------------------------------------------------------------- #

@app.post("/api/assignments/{assignment_id}/reviews", tags=["reviews"],
          summary="凭指派号提交评语；已交不可覆盖，已撤号返回 410")
def submit_review(assignment_id: str, body: ReviewIn) -> dict[str, Any]:
    with immediate_tx() as conn:
        row = conn.execute("SELECT * FROM assignments WHERE id=?", (assignment_id,)).fetchone()
        if row is None:
            raise http_error(404, "assignment_not_found", assignment_id=assignment_id)
        if row["status"] == SUBMITTED:
            raise http_error(
                409, "review_already_submitted",
                assignment_id=assignment_id,
                submitted_at=row["submitted_at"],
                message="该指派号的评语已提交并保留，不能重复提交或覆盖。",
            )
        if row["status"] == "revoked":
            raise http_error(
                410, "assignment_revoked",
                assignment_id=assignment_id,
                revoked_at=row["revoked_at"],
                revoke_reason=row["revoke_reason"],
                message="该指派号已在改派中作废；同一评委若再领该片会使用新指派号。",
            )

        cur = conn.execute(
            "UPDATE assignments SET status='submitted', review_text=?, score=?, "
            "submitted_at=datetime('now') WHERE id=? AND status='pending'",
            (body.review, body.score, assignment_id),
        )
        if cur.rowcount != 1:
            # 并发改派抢先把它撤了：重新读取以给出准确状态。
            latest = conn.execute("SELECT status FROM assignments WHERE id=?", (assignment_id,)).fetchone()
            if latest["status"] == "revoked":
                raise http_error(410, "assignment_revoked_during_reassignment",
                                 assignment_id=assignment_id)
            raise http_error(409, "assignment_not_submittable",
                             assignment_id=assignment_id, status=latest["status"])

        row = conn.execute("SELECT * FROM assignments WHERE id=?", (assignment_id,)).fetchone()
        return assignment_to_dict(row)


# --------------------------------------------------------------------------- #
# 改派：核心接口
# --------------------------------------------------------------------------- #

def _plan_public(plan) -> dict[str, Any]:
    return {
        "feasible": plan.feasible,
        "exiting_judge_id": plan.exiting_judge_id,
        "reason": plan.reason,
        "metrics": plan.metrics,
        "keeps": [k.__dict__ for k in plan.keeps],
        "revokes": [r.__dict__ for r in plan.revokes],
        "creates": [c.__dict__ for c in plan.creates],
        "diagnostics": plan.diagnostics,
    }


def _run_reassignment(exiting_judge_id: str, dry_run: bool) -> JSONResponse:
    # dry_run：只读快照 + 求解，不产生任何写入。
    if dry_run:
        conn = db.connect()
        try:
            state = load_state(conn)
            if not any(j["id"] == exiting_judge_id for j in state.judges):
                raise http_error(404, "judge_not_found", judge_id=exiting_judge_id)
            plan = solve_reassignment(state, exiting_judge_id)
            problems = verify_plan(state, plan) if plan.feasible else []
            return JSONResponse(
                status_code=200,
                content={
                    "dry_run": True,
                    "status": "feasible" if plan.feasible else "infeasible",
                    "plan": _plan_public(plan),
                    "verification_problems": problems,
                },
            )
        finally:
            conn.close()

    with immediate_tx() as conn:
        state = load_state(conn)
        if not any(j["id"] == exiting_judge_id for j in state.judges):
            raise http_error(404, "judge_not_found", judge_id=exiting_judge_id)

        plan = solve_reassignment(state, exiting_judge_id)
        rid = db.next_id(conn, "reassignment", "R", width=3)
        plan_json = json.dumps(_plan_public(plan), ensure_ascii=False)

        if not plan.feasible:
            # 排不齐：只留审计记录，不撤任何号、不动分工、不改评委状态。
            conn.execute(
                "INSERT INTO reassignments(id, exiting_judge_id, status, reason, "
                "revoked_exiting, revoked_incumbent, created_new, plan_json) "
                "VALUES (?, ?, 'infeasible', ?, 0, 0, 0, ?)",
                (rid, exiting_judge_id, plan.reason, plan_json),
            )
            original = _division_view(conn)
            return JSONResponse(
                status_code=409,
                content={
                    "status": "infeasible",
                    "reassignment_id": rid,
                    "exiting_judge_id": exiting_judge_id,
                    "reason": plan.reason,
                    "diagnostics": plan.diagnostics,
                    "message": "找不到同时满足可评片目与评片上限的新分工，已保留原分工（未撤销/新建任何指派）。",
                    "original_division": original,
                },
            )

        # ---- 可行：原子应用计划 ------------------------------------------
        for d in plan.revokes:
            reason = f"reassignment:{rid}:{d.kind}"
            cur = conn.execute(
                "UPDATE assignments SET status='revoked', revoked_at=datetime('now'), "
                "revoke_reason=?, reassignment_id=? WHERE id=? AND status='pending'",
                (reason, rid, d.assignment_id),
            )
            if cur.rowcount != 1:
                # 写锁内理论上不会发生；发生则整体回滚，保证不出现半套改派。
                raise http_error(
                    409, "assignment_state_changed_during_reassignment",
                    assignment_id=d.assignment_id,
                )

        created: list[dict[str, Any]] = []
        for c in plan.creates:
            aid = db.next_id(conn, "assignment", "A", width=4)
            conn.execute(
                "INSERT INTO assignments(id, film_id, judge_id, status, reassignment_id) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (aid, c.film_id, c.judge_id, rid),
            )
            created.append({"id": aid, "film_id": c.film_id, "judge_id": c.judge_id})

        # 退出者标记为非在任；其已交评语行原样保留。
        conn.execute("UPDATE judges SET is_active=0 WHERE id=?", (exiting_judge_id,))

        conn.execute(
            "INSERT INTO reassignments(id, exiting_judge_id, status, reason, "
            "revoked_exiting, revoked_incumbent, created_new, plan_json) "
            "VALUES (?, ?, 'applied', NULL, ?, ?, ?, ?)",
            (
                rid, exiting_judge_id,
                plan.metrics["revoked_exiting_pending"],
                plan.metrics["revoked_incumbent_pending"],
                len(created), plan_json,
            ),
        )

        # 提交前对落库后的最终状态再做一次独立校验。
        problems = _check_applied_invariants(conn, exiting_judge_id)
        if problems:
            raise http_error(500, "post_apply_invariant_failed", problems=problems)

        division = _division_view(conn)
        return JSONResponse(
            status_code=200,
            content={
                "status": "applied",
                "reassignment_id": rid,
                "exiting_judge_id": exiting_judge_id,
                "message": (
                    f"已替换 {exiting_judge_id}：撤销其 {plan.metrics['revoked_exiting_pending']} "
                    f"条未交任务，仅撤销 {plan.metrics['revoked_incumbent_pending']} 条在任评委未交任务，"
                    f"新发 {len(created)} 个指派号；所有已交评语保留。"
                ),
                "metrics": plan.metrics,
                "changes": {
                    "kept": [k.__dict__ for k in plan.keeps],
                    "revoked": [r.__dict__ for r in plan.revokes],
                    "created": created,
                },
                "division": division,
            },
        )


@app.post("/api/reassignments", tags=["reassignment"],
          summary="换掉一名评委（body: exiting_judge_id；可选 dry_run 只算不改）")
def reassign(body: ReassignIn) -> JSONResponse:
    return _run_reassignment(body.exiting_judge_id, body.dry_run)


@app.post("/api/reassignments/{exiting_judge_id}", tags=["reassignment"],
          summary="路径形式别名：POST /api/reassignments/J6（可加 ?dry_run=true）")
def reassign_by_path(exiting_judge_id: str, dry_run: bool = Query(False)) -> JSONResponse:
    return _run_reassignment(exiting_judge_id, dry_run)


# --------------------------------------------------------------------------- #
# 单次领阅链接：秘书签发；片方凭链接 + 客户端领取编号领取
# --------------------------------------------------------------------------- #

def _issue_review_link(film_id: str, request: Request) -> ReviewLinkOut:
    """签发核心：校验该片两份评语均已收齐，生成随机不可猜令牌并落库。"""
    with immediate_tx() as conn:
        film = conn.execute("SELECT id, title FROM films WHERE id=?", (film_id,)).fetchone()
        if film is None:
            raise http_error(404, "film_not_found", film_id=film_id)

        texts = _collect_film_reviews(conn, film_id)
        if len(texts) < 2:
            # 退出评委退出前交的评语（如种子里 J6 的 A-0001/A-0003）同样计入。
            raise http_error(
                409, "reviews_not_complete", film_id=film_id,
                submitted_review_count=len(texts),
                message="该片两份评语尚未全部收齐；两份都交成后才能签发领阅链接。",
            )

        # 令牌只出现在链接路径中；secrets 提供密码学强度的不可猜随机性。
        token = "rl_" + secrets.token_urlsafe(20)
        conn.execute(
            "INSERT INTO review_links(token, film_id, status) VALUES (?, ?, 'issued')",
            (token, film_id),
        )
        row = conn.execute("SELECT * FROM review_links WHERE token=?", (token,)).fetchone()
        return ReviewLinkOut(**_review_link_view(row, str(request.base_url)))


@app.post("/api/review-links", status_code=201, response_model=ReviewLinkOut,
          tags=["review-links"],
          summary="秘书按片号签发单次领阅链接（body: {\"film_id\": \"F01\"}；须两份评语收齐）")
def issue_review_link(body: ReviewLinkIssueIn, request: Request) -> ReviewLinkOut:
    return _issue_review_link(body.film_id, request)


@app.post("/api/films/{film_id}/review-links", status_code=201, response_model=ReviewLinkOut,
          tags=["review-links"],
          summary="签发领阅链接的嵌套路径形式：POST /api/films/F01/review-links")
def issue_film_review_link(film_id: str, request: Request) -> ReviewLinkOut:
    return _issue_review_link(film_id, request)


@app.get("/api/review-links", response_model=list[ReviewLinkOut], tags=["review-links"],
         summary="列出全部领阅链接及其状态（秘书视图，不含评语内容）")
def list_review_links(
    request: Request, conn: sqlite3.Connection = Depends(db.get_conn)
) -> list[ReviewLinkOut]:
    return [ReviewLinkOut(**v) for v in _review_link_views(conn, str(request.base_url))]


@app.get("/api/review-links/{token}", response_model=ReviewLinkOut, tags=["review-links"],
         summary="查询单条领阅链接状态（issued/claimed/revoked）")
def get_review_link(
    token: str, request: Request, conn: sqlite3.Connection = Depends(db.get_conn)
) -> ReviewLinkOut:
    row = conn.execute("SELECT * FROM review_links WHERE token=?", (token,)).fetchone()
    if row is None:
        raise http_error(404, "review_link_not_found", token=token)
    return ReviewLinkOut(**_review_link_view(row, str(request.base_url)))


def _resolve_claim_id(body: ClaimIn | None, query_params: Any) -> str:
    """领取编号优先取 JSON body 的 claim_id（及常见别名），其次查询参数。"""
    if body is not None:
        cid = body.resolved_claim_id()
        if cid:
            return cid
    for key in ("claim_id", "claim_number", "claim_no", "receipt_id", "code"):
        value = query_params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise http_error(
        400, "claim_id_required",
        message="领取必须携带客户端生成的领取编号（JSON body 的 claim_id，或 ?claim_id=...）。",
    )


def _claim_review_link(token: str, body: ClaimIn | None, request: Request) -> ClaimOut:
    """领取核心（全部在 BEGIN IMMEDIATE 写事务内完成，与重置/并发领取串行化）。

    状态机：

    - 令牌不存在 → 404；
    - 链接已被重置作废（status=revoked）→ 410，任何编号都领不到；
    - 链接已 claimed 且编号相同 → 幂等重放首次回包快照（回包丢失重试）；
    - 链接已 claimed 但编号不同 → 409（链接只认第一个成功领取的编号）；
    - 链接 issued → 读取片名与两份评语原文，快照落库并把链接绑定到本编号，
      返回且仅返回 ``{film_title, review_texts}``。

    与重置的交错由 SQLite 写锁线性化：本事务先提交则领取成功且快照跨重置保留；
    重置先提交则链接已 revoked，本请求得到 410。
    """
    claim_id = _resolve_claim_id(body, request.query_params)

    with immediate_tx() as conn:
        link = conn.execute("SELECT * FROM review_links WHERE token=?", (token,)).fetchone()
        if link is None:
            raise http_error(404, "review_link_not_found", token=token)

        if link["status"] == "revoked":
            raise http_error(
                410, "review_link_revoked", token=token,
                revoke_reason=link["revoke_reason"], revoked_at=link["revoked_at"],
                message="该领阅链接已作废（演示重置会作废所有尚未领取的旧链接）。",
            )

        if link["status"] == "claimed":
            if link["claim_id"] == claim_id:
                # 原编号重试：直接返回首次领取时保存的快照，内容永不漂移。
                return ClaimOut(**json.loads(link["response_json"]))
            raise http_error(
                409, "review_link_already_claimed", token=token,
                message="该链接已被第一个成功领取的编号认领；其他领取编号不能再领。",
            )

        # status == 'issued'：本次是第一个成功领取。
        film = conn.execute("SELECT title FROM films WHERE id=?", (link["film_id"],)).fetchone()
        texts = _collect_film_reviews(conn, link["film_id"])
        if film is None or len(texts) != 2:
            # 正常流程不会到达：签发时已校验，且写锁内重置无法穿插。防御性兜底。
            raise http_error(
                409, "reviews_not_complete", film_id=link["film_id"],
                submitted_review_count=len(texts),
            )

        payload = {"film_title": film["title"], "review_texts": texts}
        payload_json = json.dumps(payload, ensure_ascii=False)

        # 条件更新把 issued → claimed 与编号绑定做成原子的 first-wins 裁决；
        # BEGIN IMMEDIATE 已串行化所有写事务，rowcount 校验是双保险。
        cur = conn.execute(
            "UPDATE review_links SET status='claimed', claim_id=?, response_json=?, "
            "claimed_at=datetime('now') WHERE token=? AND status='issued'",
            (claim_id, payload_json, token),
        )
        if cur.rowcount != 1:
            latest = conn.execute("SELECT * FROM review_links WHERE token=?", (token,)).fetchone()
            if latest["status"] == "claimed":
                if latest["claim_id"] == claim_id:
                    return ClaimOut(**json.loads(latest["response_json"]))
                raise http_error(409, "review_link_already_claimed", token=token)
            if latest["status"] == "revoked":
                raise http_error(410, "review_link_revoked", token=token)
            raise http_error(
                409, "review_link_state_changed", token=token, status=latest["status"]
            )

        return ClaimOut(**payload)


@app.post("/api/review-links/{token}/claim", response_model=ClaimOut, tags=["review-links"],
          summary="片方领取：凭链接令牌 + 客户端领取编号 claim_id；同编号重试返回首次内容")
def claim_review_link(
    token: str, request: Request, body: ClaimIn | None = None
) -> ClaimOut:
    return _claim_review_link(token, body, request)


# 兼容常见路径命名的别名，行为与规范路径完全一致。
@app.post("/api/review-links/{token}/claims", response_model=ClaimOut, tags=["review-links"],
          summary="领取（复数路径别名）")
def claim_review_link_plural(
    token: str, request: Request, body: ClaimIn | None = None
) -> ClaimOut:
    return _claim_review_link(token, body, request)


@app.post("/api/links/{token}/claim", response_model=ClaimOut, tags=["review-links"],
          summary="领取（/api/links 路径别名）")
def claim_link_alias(
    token: str, request: Request, body: ClaimIn | None = None
) -> ClaimOut:
    return _claim_review_link(token, body, request)


# --------------------------------------------------------------------------- #
# 演示维护
# --------------------------------------------------------------------------- #

@app.post("/api/admin/reset", tags=["admin"],
          summary="清空并恢复内置演示数据（需 ALLOW_RESET=1）")
def admin_reset() -> dict[str, Any]:
    if not config.ALLOW_RESET:
        raise http_error(403, "reset_disabled")
    with immediate_tx() as conn:
        reset_to_demo(conn)
        snap = snapshot(conn)
    return {
        "ok": True,
        "message": "演示数据已重置：8 部片、6 名评委、初始 16 条指派（含 J6 两条已交评语）。",
        "counts": {
            "films": len(snap["films"]),
            "judges": len(snap["judges"]),
            "assignments": len(snap["assignments"]),
        },
    }
