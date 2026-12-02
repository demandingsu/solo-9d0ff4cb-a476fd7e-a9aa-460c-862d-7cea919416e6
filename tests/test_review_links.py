"""单次领阅链接测试：签发门槛、领取回包最小化、首编号胜出、幂等重试、
重置语义（未领作废/已领快照保留）、重置失败回滚、真实 HTTP 并发争领与
领取×重置竞态。"""

from __future__ import annotations

import concurrent.futures
import threading
import uuid

import httpx
import pytest

from app import config, db
import app.main as main_mod


F01_SEED_REVIEW = "影像克制而有力量，潮汐声与人物呼吸形成很好的节奏；结尾的留白尤其出色。建议入围。"
F02_SEED_REVIEW = "末班地铁的空间调度老练，冷暖光对比准确；中段略有冗余，整体完成度高。"


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def submit(client, assignment_id: str, review: str, score: int | None = None):
    payload: dict = {"review": review}
    if score is not None:
        payload["score"] = score
    r = client.post(f"/api/assignments/{assignment_id}/reviews", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def complete_f01(client, marker: str = "F01 第二位评委（J1）的评语。") -> str:
    """F01：A-0001 是退出者 J6 退出前已交的种子评语，补 A-0002 即收齐两份。"""
    submit(client, "A-0002", marker, score=86)
    return marker


def complete_f02(client, marker: str = "F02 第二位评委（J2）的评语。") -> str:
    submit(client, "A-0004", marker, score=83)
    return marker


def issue_link(client, film_id: str = "F01") -> dict:
    r = client.post("/api/review-links", json={"film_id": film_id})
    assert r.status_code == 201, r.text
    return r.json()


def claim(client, token: str, claim_id: str | None = None, **extra) -> httpx.Response:
    body: dict = {}
    if claim_id is not None:
        body["claim_id"] = claim_id
    body.update(extra)
    return client.post(f"/api/review-links/{token}/claim", json=body)


# --------------------------------------------------------------------------- #
# 签发门槛
# --------------------------------------------------------------------------- #

def test_issue_blocked_until_both_reviews_collected(client):
    # 种子里 F01/F02 各只有退出者 J6 一条已交评语。
    r = client.post("/api/review-links", json={"film_id": "F01"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "reviews_not_complete"
    assert detail["film_id"] == "F01" and detail["submitted_review_count"] == 1

    r = client.post("/api/review-links", json={"film_id": "F02"})
    assert r.status_code == 409 and r.json()["detail"]["submitted_review_count"] == 1

    # F03 一条都没交
    r = client.post("/api/review-links", json={"film_id": "F03"})
    assert r.status_code == 409 and r.json()["detail"]["submitted_review_count"] == 0

    # 不存在的片号
    r = client.post("/api/review-links", json={"film_id": "F99"})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "film_not_found"

    # 片号格式校验
    r = client.post("/api/review-links", json={"film_id": "坏 id"})
    assert r.status_code == 422


def test_issue_records_link_metadata_and_nested_route(client):
    marker = complete_f01(client)
    link = issue_link(client, "F01")
    assert link["token"].startswith("rl_") and len(link["token"]) > 20
    assert link["film_id"] == "F01" and link["status"] == "issued"
    assert link["claim_id"] is None and link["claimed_at"] is None
    assert link["claim_path"] == f"/api/review-links/{link['token']}/claim"
    assert link["claim_url"] == f"http://testserver{link['claim_path']}"

    # 嵌套路径别名签发 F02（先补第二条评语；J6 退出前的 A-0003 自动计入）
    complete_f02(client)
    r = client.post("/api/films/F02/review-links")
    assert r.status_code == 201, r.text
    link2 = r.json()
    assert link2["film_id"] == "F02" and link2["status"] == "issued"

    # 列表 / 单查 / 404
    listing = client.get("/api/review-links").json()
    assert {x["token"] for x in listing} == {link["token"], link2["token"]}
    got = client.get(f"/api/review-links/{link['token']}").json()
    assert got["token"] == link["token"]
    assert client.get("/api/review-links/rl_does_not_exist").status_code == 404

    # 完整快照含链接列表
    state = client.get("/api/state").json()
    assert len(state["review_links"]) == 2


# --------------------------------------------------------------------------- #
# 领取：回包最小化 + 内容正确
# --------------------------------------------------------------------------- #

def test_claim_returns_only_title_and_two_review_texts(client):
    marker = complete_f01(client, "F01 收齐后的第二条评语原文-MARKER-77")
    link = issue_link(client, "F01")

    r = claim(client, link["token"], "claim-party-0001")
    assert r.status_code == 200, r.text
    body = r.json()
    # 回包只给片名和两份评语原文
    assert set(body.keys()) == {"film_title", "review_texts"}
    assert body["film_title"] == "潮汐之间"
    assert body["review_texts"] == [F01_SEED_REVIEW, marker]
    assert all(isinstance(t, str) and t for t in body["review_texts"])

    # 链接状态绑定到首个编号
    meta = client.get(f"/api/review-links/{link['token']}").json()
    assert meta["status"] == "claimed" and meta["claim_id"] == "claim-party-0001"
    assert meta["claimed_at"]


def test_claim_accepts_field_aliases_and_query_claim_id(client):
    # 别名 claim_number + 复数路径
    complete_f02(client, "F02 别名测试评语")
    link = issue_link(client, "F02")
    r = client.post(
        f"/api/review-links/{link['token']}/claims",
        json={"claim_number": "CN-aliased-1"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["film_title"] == "末班地铁"
    assert r.json()["review_texts"] == [F02_SEED_REVIEW, "F02 别名测试评语"]

    # 查询参数 claim_id，无 body
    submit(client, "A-0005", "F03 的 J6 评语（退出者未改派前也能交）")
    submit(client, "A-0006", "F03 的 J3 评语")
    link3 = issue_link(client, "F03")
    r = client.post(f"/api/review-links/{link3['token']}/claim?claim_id=QID-9")
    assert r.status_code == 200, r.text
    assert r.json()["film_title"] == "山那边"
    assert len(r.json()["review_texts"]) == 2

    # /api/links 路径别名 + receipt_id 字段别名
    submit(client, "A-0007", "F04 的 J6 评语")
    submit(client, "A-0008", "F04 的 J4 评语")
    r = client.post("/api/review-links", json={"film_id": "F04"})
    link4 = r.json()
    r = client.post(f"/api/links/{link4['token']}/claim", json={"receipt_id": "RCPT-1"})
    assert r.status_code == 200, r.text
    assert set(r.json().keys()) == {"film_title", "review_texts"}


def test_claim_unknown_token_and_missing_claim_id(client):
    r = claim(client, "rl_nope", "c1")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "review_link_not_found"

    complete_f01(client)
    link = issue_link(client, "F01")
    r = client.post(f"/api/review-links/{link['token']}/claim", json={})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "claim_id_required"

    r = client.post(f"/api/review-links/{link['token']}/claim", json={"claim_id": "   "})
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# 首编号胜出 + 幂等重试
# --------------------------------------------------------------------------- #

def test_same_claim_id_retry_returns_first_content(client):
    marker = complete_f01(client, "幂等重试专用评语-IDEM")
    link = issue_link(client, "F01")
    first = claim(client, link["token"], "idempotent-claim-1").json()
    assert first["review_texts"][1] == marker

    for _ in range(3):
        again = claim(client, link["token"], "idempotent-claim-1")
        assert again.status_code == 200
        assert again.json() == first


def test_second_claim_id_is_rejected_but_winner_can_retry(client):
    complete_f01(client)
    link = issue_link(client, "F01")

    r1 = claim(client, link["token"], "winner-id")
    assert r1.status_code == 200
    first_body = r1.json()

    r2 = claim(client, link["token"], "loser-id")
    assert r2.status_code == 409
    assert r2.json()["detail"]["error"] == "review_link_already_claimed"

    # 落败编号重试仍是 409
    r2b = claim(client, link["token"], "loser-id")
    assert r2b.status_code == 409

    # 胜出编号凭原编号重试仍拿到首次内容
    r1b = claim(client, link["token"], "winner-id")
    assert r1b.status_code == 200 and r1b.json() == first_body

    meta = client.get(f"/api/review-links/{link['token']}").json()
    assert meta["status"] == "claimed" and meta["claim_id"] == "winner-id"


# --------------------------------------------------------------------------- #
# 重置语义
# --------------------------------------------------------------------------- #

def test_reset_revokes_unclaimed_links_but_keeps_claimed_snapshot(client):
    # 未领链接 L_unclaimed（F01）
    m1 = complete_f01(client, "重置前 F01 评语-UNCLAIMED-MARKER")
    link_unclaimed = issue_link(client, "F01")

    # 已领链接 L_claimed（F02），首次内容带重置后会被抹掉的专属文本
    m2 = complete_f02(client, "重置前 F02 评语-CLAIMED-SNAPSHOT-MARKER")
    link_claimed = issue_link(client, "F02")
    first = claim(client, link_claimed["token"], "survive-reset-claim-1")
    assert first.status_code == 200
    first_body = first.json()
    assert m2 in first_body["review_texts"]
    assert set(first_body.keys()) == {"film_title", "review_texts"}

    # 执行演示重置
    rr = client.post("/api/admin/reset")
    assert rr.status_code == 200, rr.text
    assert rr.json()["counts"] == {"films": 8, "judges": 6, "assignments": 16}

    # 未领旧链接：已作废 -> 410，重试同样 410
    r = claim(client, link_unclaimed["token"], "late-claim-id")
    assert r.status_code == 410
    assert r.json()["detail"]["error"] == "review_link_revoked"
    assert r.json()["detail"]["revoke_reason"] == "demo_reset"
    r2 = claim(client, link_unclaimed["token"], "late-claim-id")
    assert r2.status_code == 410

    meta_u = client.get(f"/api/review-links/{link_unclaimed['token']}").json()
    assert meta_u["status"] == "revoked" and meta_u["revoke_reason"] == "demo_reset"

    # 已领链接：凭原编号重试仍拿到重置前首次内容（快照），且仍只有两个字段
    retry = claim(client, link_claimed["token"], "survive-reset-claim-1")
    assert retry.status_code == 200, retry.text
    assert retry.json() == first_body
    assert "CLAIMED-SNAPSHOT-MARKER" in retry.json()["review_texts"][1]

    # 重置后业务数据回到种子：A-0004 的评语已被清空，证明重试内容来自快照而非现库；
    # 种子中退出者 J6 的两条评语原样恢复。
    a0004 = client.get("/api/assignments/A-0004").json()
    assert a0004["status"] == "pending" and a0004["review_text"] is None
    assert client.get("/api/assignments/A-0001").json()["review_text"] == F01_SEED_REVIEW
    assert client.get("/api/assignments/A-0003").json()["review_text"] == F02_SEED_REVIEW

    # 重置后可以为重新收齐的片签发新链接
    complete_f01(client, "重置后重新交的 F01 评语")
    new_link = issue_link(client, "F01")
    assert new_link["token"] != link_unclaimed["token"]
    assert claim(client, new_link["token"], "post-reset-claim").status_code == 200


def test_reset_failure_rolls_back_link_state(client, monkeypatch):
    complete_f01(client)
    link = issue_link(client, "F01")

    real_reset = main_mod.reset_to_demo

    def failing_reset(conn):
        real_reset(conn)  # 先执行全部重置语句
        raise RuntimeError("simulated reset failure after statements")

    monkeypatch.setattr(main_mod, "reset_to_demo", failing_reset)

    # TestClient 默认把服务端异常重新抛出；事务必须已整体回滚。
    with pytest.raises(RuntimeError, match="simulated reset failure"):
        client.post("/api/admin/reset")

    # 链接状态照旧：仍 issued，且可以正常领取
    meta = client.get(f"/api/review-links/{link['token']}").json()
    assert meta["status"] == "issued"
    r = claim(client, link["token"], "after-failed-reset")
    assert r.status_code == 200, r.text


def test_reset_disabled_leaves_links_usable(client, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_RESET", False)
    complete_f01(client)
    link = issue_link(client, "F01")
    assert client.post("/api/admin/reset").status_code == 403
    assert claim(client, link["token"], "reset-disabled-claim").status_code == 200


def test_link_rows_persist_when_db_reinitialized(client, db_path):
    """白盒模拟进程重启：对同一 SQLite 文件重跑建表（IF NOT EXISTS）后，
    已领链接行与快照仍在。真实 uvicorn 重启由 scripts/live_link_check.py 验证。"""
    complete_f01(client, "重启持久化评语-PERSIST")
    link = issue_link(client, "F01")
    first = claim(client, link["token"], "persist-claim-1")
    assert first.status_code == 200

    # 模拟重启：新连接执行 schema（幂等）+ 启动期 init_db（库非空不再播种）
    db.init_db(db_path, seed=False)
    conn = db.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status, claim_id, response_json FROM review_links WHERE token=?",
            (link["token"],),
        ).fetchone()
        assert row["status"] == "claimed"
        assert row["claim_id"] == "persist-claim-1"
        import json
        payload = json.loads(row["response_json"])
        assert set(payload.keys()) == {"film_title", "review_texts"}
        assert "重启持久化评语-PERSIST" in payload["review_texts"]
    finally:
        conn.close()

    # 重启后的服务（同一 app，每请求新连接）仍可幂等重试
    again = claim(client, link["token"], "persist-claim-1")
    assert again.status_code == 200 and again.json() == first.json()


# --------------------------------------------------------------------------- #
# 真实 uvicorn + 多线程并发
# --------------------------------------------------------------------------- #

def _httpx_post(base: str, path: str, json_body: dict, timeout: float = 30.0):
    try:
        r = httpx.post(base + path, json=json_body, timeout=timeout)
        return r.status_code, r.json() if r.status_code != 500 else r.text
    except Exception as exc:  # noqa: BLE001
        return -1, f"ERR:{exc}"


def test_two_claim_numbers_compete_for_one_link_live(live_server):
    base = live_server
    assert httpx.post(base + "/api/admin/reset", timeout=10).status_code == 200
    r = httpx.post(base + "/api/assignments/A-0002/reviews",
                  json={"review": "争领实测：F01 第二条评语-RACE-CLAIM", "score": 88}, timeout=10)
    assert r.status_code == 200, r.text
    li = httpx.post(base + "/api/review-links", json={"film_id": "F01"}, timeout=10)
    assert li.status_code == 201, li.text
    token = li.json()["token"]
    path = f"/api/review-links/{token}/claim"

    barrier = threading.Barrier(2)
    outcomes: dict[str, tuple[int, object]] = {}
    lock = threading.Lock()

    def claimer(cid: str):
        barrier.wait()
        code, body = _httpx_post(base, path, {"claim_id": cid})
        with lock:
            outcomes[cid] = (code, body)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(claimer, "competitor-A")
        f2 = pool.submit(claimer, "competitor-B")
        f1.result(timeout=40)
        f2.result(timeout=40)

    codes = sorted(code for code, _ in outcomes.values())
    assert codes == [200, 409], outcomes
    winner_id = next(cid for cid, (code, _) in outcomes.items() if code == 200)
    loser_id = next(cid for cid, (code, _) in outcomes.items() if code == 409)

    winner_body = outcomes[winner_id][1]
    assert isinstance(winner_body, dict)
    assert set(winner_body.keys()) == {"film_title", "review_texts"}
    assert winner_body["film_title"] == "潮汐之间"
    assert any("RACE-CLAIM" in t for t in winner_body["review_texts"])

    loser_body = outcomes[loser_id][1]
    assert isinstance(loser_body, dict)
    assert loser_body["detail"]["error"] == "review_link_already_claimed"

    # 胜者原编号重试拿到同一内容；败者原编号重试仍 409
    w = httpx.post(base + path, json={"claim_id": winner_id}, timeout=10)
    assert w.status_code == 200 and w.json() == winner_body
    l = httpx.post(base + path, json={"claim_id": loser_id}, timeout=10)
    assert l.status_code == 409

    print(f"\n[race-claim] 争领编号 {winner_id} 首次领取成功，{loser_id} 被拒；"
          f"胜者重试内容一致，败者重试仍 409")


def test_claim_vs_reset_race_rounds_live(live_server):
    """多轮「领取 × 重置」真实并发：每一轮结局必须是题目允许的两种之一：
    领取 200（拿到重置前评语，且同编号可重试同一快照），或领取 410（链接被重置作废）。
    重置本身必须 200。"""
    base = live_server
    rounds = 30
    branch_claim_won = 0
    branch_reset_won = 0

    for i in range(rounds):
        assert httpx.post(base + "/api/admin/reset", timeout=10).status_code == 200
        marker = f"领取碰撞重置第{i}轮专属评语-{uuid.uuid4().hex[:8]}"
        rr = httpx.post(base + "/api/assignments/A-0002/reviews",
                        json={"review": marker}, timeout=10)
        assert rr.status_code == 200, rr.text
        li = httpx.post(base + "/api/review-links", json={"film_id": "F01"}, timeout=10)
        assert li.status_code == 201, li.text
        token = li.json()["token"]
        path = f"/api/review-links/{token}/claim"
        cid = f"race-reset-claim-{i}-{uuid.uuid4().hex[:8]}"

        barrier = threading.Barrier(2)
        race: dict[str, object] = {}
        lock = threading.Lock()

        def do_claim():
            barrier.wait()
            code, body = _httpx_post(base, path, {"claim_id": cid})
            with lock:
                race["claim_code"] = code
                race["claim_body"] = body

        def do_reset():
            barrier.wait()
            try:
                r = httpx.post(base + "/api/admin/reset", timeout=30)
                code = r.status_code
            except Exception as exc:  # noqa: BLE001
                code = f"ERR:{exc}"
            with lock:
                race["reset_code"] = code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fc = pool.submit(do_claim)
            fr = pool.submit(do_reset)
            fc.result(timeout=60)
            fr.result(timeout=60)

        assert race["reset_code"] == 200, race
        code = race["claim_code"]
        body = race["claim_body"]

        if code == 200:
            branch_claim_won += 1
            assert isinstance(body, dict)
            assert set(body.keys()) == {"film_title", "review_texts"}
            assert marker in body["review_texts"], (i, body)
            # 重置已成功：原编号重试仍须拿到首次（重置前）内容
            again = httpx.post(base + path, json={"claim_id": cid}, timeout=10)
            assert again.status_code == 200, again.text
            assert again.json() == body
        elif code == 410:
            branch_reset_won += 1
            assert isinstance(body, dict)
            assert body["detail"]["error"] == "review_link_revoked"
            again = httpx.post(base + path, json={"claim_id": cid}, timeout=10)
            assert again.status_code == 410
            assert again.json()["detail"]["error"] == "review_link_revoked"
        else:  # pragma: no cover - 竞态下不应出现
            raise AssertionError(f"round {i} unexpected claim outcome {code}: {body}")

    print(f"\n[race-reset] {rounds} 轮领取×重置：领取先提交（领到重置前评语且可重试）"
          f"{branch_claim_won} 轮；重置先提交（领取 410）{branch_reset_won} 轮；全部结局自洽")
    assert branch_claim_won + branch_reset_won == rounds
