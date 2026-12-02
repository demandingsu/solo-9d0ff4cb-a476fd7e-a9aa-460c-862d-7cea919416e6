"""交评语与改派交错的测试：顺序交错 + 真实 HTTP 并发竞态。"""

from __future__ import annotations

import concurrent.futures
import threading

import httpx

from app.db import connect, load_state
from tests.oracle import brute_force_optimum


def test_sequential_interleave_reviews_before_reassign(client, db_path):
    """先把 A-0006（J3/F03 的在任任务）交成评语，再改派：
    已交任务变成固定边保留，求解器按新状态给出与 oracle 一致的最优解。"""
    aid, text = "A-0006", "J3 对山那边的评语，提前交。"
    r = client.post(f"/api/assignments/{aid}/reviews", json={"review": text, "score": 83})
    assert r.status_code == 200, r.text

    # 以“交完评语、尚未改派”的库状态跑独立 oracle，得到此时的最小撤销数
    conn = connect(db_path)
    try:
        state_before = load_state(conn)
    finally:
        conn.close()
    feasible, oracle_r, _ = brute_force_optimum(state_before, "J6")
    assert feasible

    dry = client.post("/api/reassignments", json={"exiting_judge_id": "J6", "dry_run": True}).json()
    assert dry["status"] == "feasible"
    assert dry["plan"]["metrics"]["revoked_incumbent_pending"] == oracle_r

    applied = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["metrics"]["revoked_incumbent_pending"] == oracle_r

    # 先交成的任务必须保留为 submitted，且不在撤销清单里
    revoked_ids = {r["assignment_id"] for r in body["changes"]["revoked"]}
    assert "A-0006" not in revoked_ids
    row = client.get(f"/api/assignments/{aid}").json()
    assert row["status"] == "submitted" and row["review_text"] == text

    # J6 未交的 A-0005 必然被撤，旧号再交 -> 410
    assert client.post("/api/assignments/A-0005/reviews", json={"review": "晚了"}).status_code == 410

    # 全局不变量
    state = client.get("/api/state").json()
    judges = {j["id"]: j for j in state["judges"]}
    for f in state["films"]:
        active = f["active_assignments"]
        assert len(active) == 2 and len({a["judge_id"] for a in active}) == 2
        for a in active:
            assert f["id"] in judges[a["judge_id"]]["eligible_film_ids"]
            assert judges[a["judge_id"]]["active_assignment_count"] <= judges[a["judge_id"]]["capacity"]


def test_early_critical_review_makes_reassign_infeasible_and_keeps_original(client):
    """A-0010 是基线最优解中唯一要撤的在任任务（J5/F05）。
    若它在改派前已交评语，则 J5 的上限被已交任务占满，新分工排不齐：
    接口必须 409 且原分工、原指派号全部保持可用。"""
    r = client.post("/api/assignments/A-0010/reviews", json={"review": "J5 抢先交了 F05", "score": 90})
    assert r.status_code == 200

    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["status"] == "infeasible" and body["reason"] == "no_feasible_arrangement"

    # 没有任何撤销/新建：16 条指派都不是 revoked（A-0010 为 submitted）
    rows = client.get("/api/assignments").json()
    by_id = {a["id"]: a for a in rows}
    assert len(rows) == 16
    assert by_id["A-0010"]["status"] == "submitted"
    assert all(a["status"] != "revoked" for a in rows)
    j6 = next(j for j in client.get("/api/judges").json() if j["id"] == "J6")
    assert j6["is_active"] == 1

    # 审计留痕为 infeasible
    hist = client.get("/api/reassignments").json()
    assert len(hist) == 1 and hist[0]["status"] == "infeasible"

    # 原分工照常凭指派号交评语（A-0007 此前未交）
    ok = client.post("/api/assignments/A-0007/reviews", json={"review": "排不齐时原号仍可用"})
    assert ok.status_code == 200 and ok.json()["status"] == "submitted"


def test_concurrent_race_reviews_vs_reassignment(live_server):
    """6 个退出者未交号同时交评语，主线程同时发起改派：
    每个号的结局必须自洽——先交成则保留且不被撤，被撤则 410。"""
    base = live_server
    reset = httpx.post(base + "/api/admin/reset", timeout=10)
    assert reset.status_code == 200, reset.text

    targets = ["A-0005", "A-0007", "A-0009", "A-0011", "A-0013", "A-0015"]
    barrier = threading.Barrier(len(targets) + 1)
    results: dict[str, int | str] = {}
    results_lock = threading.Lock()

    def submit(aid: str):
        barrier.wait()  # 与主线程同时放行
        try:
            r = httpx.post(
                f"{base}/api/assignments/{aid}/reviews",
                json={"review": f"race-review-{aid}", "score": 72},
                timeout=30,
            )
            code = r.status_code
        except Exception as exc:  # noqa: BLE001
            code = f"ERR:{exc}"
        with results_lock:
            results[aid] = code

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futures = [pool.submit(submit, aid) for aid in targets]
        barrier.wait()  # 第 7 个到场，释放所有交评语线程
        reassign = httpx.post(
            base + "/api/reassignments",
            json={"exiting_judge_id": "J6"},
            timeout=30,
        )
        for fut in futures:
            fut.result(timeout=40)

    assert reassign.status_code == 200, reassign.text
    body = reassign.json()
    assert body["status"] == "applied"
    revoked_ids = {r["assignment_id"] for r in body["changes"]["revoked"]}

    state = httpx.get(base + "/api/state", timeout=10).json()
    rows = {a["id"]: a for a in state["assignments"]}

    submitted_count = 0
    revoked_count = 0
    for aid in targets:
        code = results[aid]
        row = rows[aid]
        if code == 200:
            submitted_count += 1
            # 先交成：任务保留为 submitted，改派不得撤它
            assert row["status"] == "submitted", (aid, code, row["status"])
            assert row["review_text"] == f"race-review-{aid}"
            assert aid not in revoked_ids
        elif code == 410:
            revoked_count += 1
            assert row["status"] == "revoked", (aid, code, row["status"])
            assert aid in revoked_ids
            # 撤后再交一次仍然 410
            again = httpx.post(f"{base}/api/assignments/{aid}/reviews",
                               json={"review": "again"}, timeout=10)
            assert again.status_code == 410
        else:  # pragma: no cover - 竞态下不应出现
            raise AssertionError(f"{aid} unexpected result {code}")

    assert submitted_count + revoked_count == len(targets)
    # 种子自带的两条 J6 评语始终在
    assert rows["A-0001"]["status"] == "submitted"
    assert rows["A-0003"]["status"] == "submitted"

    # 最终分工全局不变量
    judges = {j["id"]: j for j in state["judges"]}
    for f in state["films"]:
        active = f["active_assignments"]
        assert len(active) == 2
        assert len({a["judge_id"] for a in active}) == 2
        for a in active:
            assert f["id"] in judges[a["judge_id"]]["eligible_film_ids"]
            assert judges[a["judge_id"]]["active_assignment_count"] <= judges[a["judge_id"]]["capacity"]

    # 改派后仍可凭指派号交评语：有新号就验新号；若竞态中退出者任务全部先交成，
    # 方案可能零新建（原搭档指派全部保留），则改验一条保留的 pending 号。
    created = body["changes"]["created"]
    if created:
        review_id = created[0]["id"]
        review_note = "竞态后新号评语"
    else:
        review_id = next(a["id"] for a in state["assignments"] if a["status"] == "pending")
        review_note = "竞态后保留号评语"
    r = httpx.post(f"{base}/api/assignments/{review_id}/reviews",
                   json={"review": review_note}, timeout=10)
    assert r.status_code == 200 and r.json()["status"] == "submitted"

    print(f"\n[race] 6 个并发交评：{submitted_count} 个先交成并保留，{revoked_count} 个撞上撤号返回 410；"
          f"改派新建 {len(created)} 条，随后用 {review_id} 交评成功")
