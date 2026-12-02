"""HTTP 接口测试：快照、交评语、改派、不可行保留、限额、新号规则。"""

from __future__ import annotations

from app import config, db


# --------------------------------------------------------------------------- #
# 基础快照与演示数据
# --------------------------------------------------------------------------- #

def test_health_and_state_shape(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    state = client.get("/api/state").json()
    assert state["limits"] == {"films": 8, "judges": 6}
    assert len(state["films"]) == 8
    assert len(state["judges"]) == 6
    assert len(state["assignments"]) == 16
    # 每部片初始恰好两名不同评委
    for f in state["films"]:
        ids = f["assigned_judge_ids"]
        assert len(ids) == 2 and len(set(ids)) == 2


def test_seed_contains_exiting_submitted_reviews(client):
    a1 = client.get("/api/assignments/A-0001").json()
    a3 = client.get("/api/assignments/A-0003").json()
    assert a1["status"] == "submitted" and a1["judge_id"] == "J6" and a1["score"] == 88
    assert "潮汐" in a1["review_text"]
    assert a3["status"] == "submitted" and a3["score"] == 91


# --------------------------------------------------------------------------- #
# 交评语
# --------------------------------------------------------------------------- #

def test_submit_review_happy_path_and_duplicate(client):
    r = client.post("/api/assignments/A-0002/reviews", json={"review": "镜头语言出色。", "score": 80})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "submitted" and body["review_text"] == "镜头语言出色。"
    assert body["score"] == 80 and body["submitted_at"]

    # 重复提交：409 且原评语不被覆盖
    r2 = client.post("/api/assignments/A-0002/reviews", json={"review": "想改写", "score": 1})
    assert r2.status_code == 409
    again = client.get("/api/assignments/A-0002").json()
    assert again["review_text"] == "镜头语言出色。" and again["score"] == 80


def test_submit_review_validation_and_404(client):
    assert client.post("/api/assignments/A-0002/reviews", json={"review": "   "}).status_code == 422
    assert client.post("/api/assignments/A-0002/reviews", json={"review": "x", "score": 101}).status_code == 422
    assert client.post("/api/assignments/NOPE/reviews", json={"review": "x"}).status_code == 404


# --------------------------------------------------------------------------- #
# 改派：dry-run 不落库
# --------------------------------------------------------------------------- #

def test_dry_run_does_not_mutate(client):
    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6", "dry_run": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["dry_run"] is True and data["status"] == "feasible"
    plan = data["plan"]
    assert plan["metrics"]["revoked_incumbent_pending"] == 1
    assert data["verification_problems"] == []

    assert client.get("/api/assignments").json().__len__() == 16
    assert client.get("/api/reassignments").json() == []
    j6 = next(j for j in client.get("/api/judges").json() if j["id"] == "J6")
    assert j6["is_active"] == 1


# --------------------------------------------------------------------------- #
# 改派：正式应用 + 全量约束 + 废号/新号
# --------------------------------------------------------------------------- #

def test_reassign_path_alias_and_dry_run_query(client):
    r = client.post("/api/reassignments/J6?dry_run=true")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "feasible"
    # 路径别名正式应用
    r2 = client.post("/api/reassignments/J6")
    assert r2.status_code == 200, r2.text
    assert r2.json()["status"] == "applied"
    # 未知评委 -> 404
    assert client.post("/api/reassignments/NOPE").status_code == 404


def test_apply_reassignment_j6_full_flow(client):
    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "applied"
    rid = data["reassignment_id"]
    assert rid == "R-001"
    m = data["metrics"]
    assert m["revoked_exiting_pending"] == 6
    assert m["revoked_incumbent_pending"] == 1
    assert m["created_new_assignments"] == 7

    # 审计历史
    hist = client.get("/api/reassignments").json()
    assert len(hist) == 1 and hist[0]["status"] == "applied"
    assert hist[0]["revoked_incumbent"] == 1

    # 新分工：每片 2 名不同评委，且满足片目/上限
    state = client.get("/api/state").json()
    judges = {j["id"]: j for j in state["judges"]}
    assert judges["J6"]["is_active"] == 0
    for f in state["films"]:
        active = [a for a in f["active_assignments"]]
        assert len(active) == 2, f["id"]
        jids = [a["judge_id"] for a in active]
        assert len(set(jids)) == 2
        for a in active:
            assert f["id"] in judges[a["judge_id"]]["eligible_film_ids"]
    for j in state["judges"]:
        assert j["active_assignment_count"] <= j["capacity"], j["id"]

    # 退出者两条已交评语原样保留，且仍在对应片的分工中
    for aid, fid in [("A-0001", "F01"), ("A-0003", "F02")]:
        row = client.get(f"/api/assignments/{aid}").json()
        assert row["status"] == "submitted" and row["film_id"] == fid
        film = next(f for f in state["films"] if f["id"] == fid)
        assert aid in [a["id"] for a in film["active_assignments"]]

    # 被撤号全部作废：交评语 -> 410
    for aid in ["A-0005", "A-0007", "A-0009", "A-0011", "A-0013", "A-0015", "A-0010"]:
        row = client.get(f"/api/assignments/{aid}").json()
        assert row["status"] == "revoked", aid
        rr = client.post(f"/api/assignments/{aid}/reviews", json={"review": "撤后再交"})
        assert rr.status_code == 410, (aid, rr.status_code, rr.text)

    # 新指派号从 A-0017 起；凭新号可正常交评语
    new_ids = [c["id"] for c in data["changes"]["created"]]
    assert new_ids == [f"A-{i:04d}" for i in range(17, 24)]
    r = client.post("/api/assignments/A-0017/reviews", json={"review": "新号首条评语", "score": 77})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "submitted"

    # A-0010 是 J5/F05 被撤的在任任务；J5 本人仍在任且负载不超上限
    j5 = judges["J5"]
    assert j5["is_active"] == 1 and j5["active_assignment_count"] == 2 <= j5["capacity"]


def test_reapply_same_exiting_is_idempotent_noop(client):
    assert client.post("/api/reassignments", json={"exiting_judge_id": "J6"}).status_code == 200
    # 第二次对已退出的 J6：当前分工本身就是最优（R=0），不撤任何在任任务
    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "applied"
    assert data["metrics"]["revoked_incumbent_pending"] == 0
    assert data["metrics"]["revoked_exiting_pending"] == 0
    assert data["metrics"]["created_new_assignments"] == 0


# --------------------------------------------------------------------------- #
# 排不齐 -> 保留原分工
# --------------------------------------------------------------------------- #

def test_infeasible_keeps_original(empty_client):
    # 1 部片、2 名评委，退出 X 后只剩 A（上限 1），无法配齐两名不同评委
    empty_client.post("/api/films", json={"id": "F1", "title": "独片"})
    empty_client.post("/api/judges", json={
        "id": "X", "name": "退出者", "capacity": 5, "eligible_film_ids": ["F1"]})
    empty_client.post("/api/judges", json={
        "id": "A", "name": "甲", "capacity": 1, "eligible_film_ids": ["F1"]})
    r1 = empty_client.post("/api/assignments", json={"film_id": "F1", "judge_id": "X"})
    r2 = empty_client.post("/api/assignments", json={"film_id": "F1", "judge_id": "A"})
    assert r1.status_code == 201 and r2.status_code == 201

    r = empty_client.post("/api/reassignments", json={"exiting_judge_id": "X"})
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["status"] == "infeasible"
    assert body["reason"] == "no_feasible_arrangement"
    assert "original_division" in body

    # 原分工原样保留：两条指派仍 pending，X 仍在任
    rows = empty_client.get("/api/assignments").json()
    assert {(x["id"], x["status"]) for x in rows} == {("A-0001", "pending"), ("A-0002", "pending")}
    x = next(j for j in empty_client.get("/api/judges").json() if j["id"] == "X")
    assert x["is_active"] == 1
    hist = empty_client.get("/api/reassignments").json()
    assert len(hist) == 1 and hist[0]["status"] == "infeasible"

    # 原指派号照常可以交评语
    ok = empty_client.post("/api/assignments/A-0001/reviews", json={"review": "仍有效"})
    assert ok.status_code == 200


# --------------------------------------------------------------------------- #
# 限额与管理接口约束
# --------------------------------------------------------------------------- #

def test_limits_enforced_on_seed(client):
    r = client.post("/api/films", json={"title": "第九部"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "film_limit_reached"
    r = client.post("/api/judges", json={"name": "第七人", "capacity": 2, "eligible_film_ids": ["F01"]})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "judge_limit_reached"


def test_limits_enforced_on_empty_db(empty_client):
    for i in range(8):
        r = empty_client.post("/api/films", json={"id": f"F{i}", "title": f"片{i}"})
        assert r.status_code == 201
    assert empty_client.post("/api/films", json={"title": "超额"}).status_code == 409

    for i in range(6):
        r = empty_client.post("/api/judges", json={
            "id": f"J{i}", "name": f"评委{i}", "capacity": 3,
            "eligible_film_ids": [f"F{j}" for j in range(8)]})
        assert r.status_code == 201
    assert empty_client.post("/api/judges", json={"name": "第七", "capacity": 1}).status_code == 409


def test_assignment_creation_constraints(empty_client):
    empty_client.post("/api/films", json={"id": "G1", "title": "G1"})
    empty_client.post("/api/judges", json={"id": "A", "name": "A", "capacity": 1,
                                          "eligible_film_ids": ["G1"]})
    empty_client.post("/api/judges", json={"id": "B", "name": "B", "capacity": 5,
                                          "eligible_film_ids": []})

    # 不可评片目 -> 409
    r = empty_client.post("/api/assignments", json={"film_id": "G1", "judge_id": "B"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "judge_ineligible_for_film"

    # 正常建立
    r = empty_client.post("/api/assignments", json={"film_id": "G1", "judge_id": "A"})
    assert r.status_code == 201 and r.json()["id"] == "A-0001"

    # 上限 1：A 再领任何片都不行（这里 G1 也满员）
    r = empty_client.post("/api/assignments", json={"film_id": "G1", "judge_id": "A"})
    assert r.status_code == 409


def test_update_judge_cannot_break_invariants(client):
    # J1 当前活跃 3 条（R1 之前为 2）；先做一次改派让负载变化
    client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    j1 = next(j for j in client.get("/api/judges").json() if j["id"] == "J1")
    assert j1["active_assignment_count"] == 3

    # 上限降到 2 -> 拒绝
    r = client.put("/api/judges/J1", json={"capacity": 2})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "capacity_below_current_load"

    # 片目删掉在任任务所在片 -> 拒绝
    r = client.put("/api/judges/J1", json={"eligible_film_ids": ["F01"]})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "eligibility_would_break_existing_assignments"

    # 合法上调与调整
    r = client.put("/api/judges/J1", json={"capacity": 6, "name": "周岚（改）"})
    assert r.status_code == 200 and r.json()["capacity"] == 6 and r.json()["name"] == "周岚（改）"


def test_reset_endpoint_restores_seed(client, monkeypatch):
    client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert len(client.get("/api/assignments").json()) > 16

    r = client.post("/api/admin/reset")
    assert r.status_code == 200, r.text
    assert r.json()["counts"] == {"films": 8, "judges": 6, "assignments": 16}
    j6 = next(j for j in client.get("/api/judges").json() if j["id"] == "J6")
    assert j6["is_active"] == 1
    assert client.get("/api/reassignments").json() == []


def test_reset_disabled(client, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_RESET", False)
    assert client.post("/api/admin/reset").status_code == 403


# --------------------------------------------------------------------------- #
# 同一人再领同片必须用新号（白盒构造撤号历史 + 真实创建/交评语链路）
# --------------------------------------------------------------------------- #

def test_same_judge_same_film_gets_new_number_after_revocation(empty_client, db_path):
    empty_client.post("/api/films", json={"id": "G1", "title": "回归片"})
    empty_client.post("/api/judges", json={"id": "A", "name": "阿甲", "capacity": 5,
                                          "eligible_film_ids": ["G1"]})
    r = empty_client.post("/api/assignments", json={"film_id": "G1", "judge_id": "A"})
    old_id = r.json()["id"]
    assert old_id == "A-0001"

    # 白盒模拟该指派曾在改派中被撤销（真实流程中由 /api/reassignments 产生）。
    with db.immediate_tx(db_path) as conn:
        conn.execute(
            "UPDATE assignments SET status='revoked', revoked_at=datetime('now'), "
            "revoke_reason='reassignment:R-000:incumbent' WHERE id=?",
            (old_id,),
        )

    # 旧号作废：交评语 410
    rr = empty_client.post(f"/api/assignments/{old_id}/reviews", json={"review": "迟到的评语"})
    assert rr.status_code == 410

    # 同一评委再领同片 -> 新指派号，旧行保留为 revoked 历史
    r2 = empty_client.post("/api/assignments", json={"film_id": "G1", "judge_id": "A"})
    assert r2.status_code == 201, r2.text
    new_id = r2.json()["id"]
    assert new_id != old_id and new_id == "A-0002"
    assert r2.json()["status"] == "pending"

    # 新号可正常交评语；旧号仍是 revoked
    ok = empty_client.post(f"/api/assignments/{new_id}/reviews", json={"review": "新号评语"})
    assert ok.status_code == 200 and ok.json()["status"] == "submitted"
    old_row = empty_client.get(f"/api/assignments/{old_id}").json()
    assert old_row["status"] == "revoked" and old_row["review_text"] is None


# --------------------------------------------------------------------------- #
# 两轮改派：R1 撤销的 (J5,F05) 在 R2 后由 J5 以新号重新领回（端到端）
# --------------------------------------------------------------------------- #

def test_two_round_reassignment_brings_back_pair_with_new_number(client):
    # 第一轮：换掉 J6，最优解撤销 A-0010=(J5,F05)，新发 A-0017..A-0023。
    r1 = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["metrics"]["revoked_incumbent_pending"] == 1
    assert client.get("/api/assignments/A-0010").json()["status"] == "revoked"

    # 放开在任评委上限（演示“增补容量后再换一人”），为第二轮创造可行空间。
    for jid in ["J1", "J2", "J3", "J4", "J5"]:
        rr = client.put(f"/api/judges/{jid}", json={"capacity": 10})
        assert rr.status_code == 200, rr.text

    # 第二轮：换掉 J3（F03/F08/F05 上的三条 pending 全部作废）。
    r2 = client.post("/api/reassignments", json={"exiting_judge_id": "J3"})
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    # 第二轮不撤任何“其他在任评委”的未交任务
    assert body2["metrics"]["revoked_incumbent_pending"] == 0
    assert body2["metrics"]["revoked_exiting_pending"] == 3

    created_pairs = {(c["film_id"], c["judge_id"]): c["id"] for c in body2["changes"]["created"]}
    # 关键规则：J5 重新领到 F05，但使用的是全新指派号 A-0025，而不是复活 A-0010。
    assert ("F05", "J5") in created_pairs
    new_j5_f05 = created_pairs[("F05", "J5")]
    assert new_j5_f05 != "A-0010" and new_j5_f05 == "A-0025"

    assert client.get("/api/assignments/A-0010").json()["status"] == "revoked"
    dead = client.post("/api/assignments/A-0010/reviews", json={"review": "旧号"})
    assert dead.status_code == 410

    ok = client.post(f"/api/assignments/{new_j5_f05}/reviews", json={"review": "J5 用新号再评 F05"})
    assert ok.status_code == 200 and ok.json()["status"] == "submitted"

    # 最终全局不变量仍然成立
    state = client.get("/api/state").json()
    judges = {j["id"]: j for j in state["judges"]}
    for f in state["films"]:
        active = f["active_assignments"]
        assert len(active) == 2 and len({a["judge_id"] for a in active}) == 2
        for a in active:
            assert f["id"] in judges[a["judge_id"]]["eligible_film_ids"]
            assert judges[a["judge_id"]]["active_assignment_count"] <= judges[a["judge_id"]]["capacity"]
