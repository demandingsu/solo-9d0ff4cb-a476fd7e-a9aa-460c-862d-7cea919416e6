#!/usr/bin/env python3
"""领阅链接端到端实测：以子进程启动真实 uvicorn（与 Dockerfile CMD 相同），
验证单次领阅链接的完整契约，重点实测题目要求的两件事：

1. 两个客户端编号同时争领同一条链接 —— 恰有一个编号首次领取成功（200，
   回包只有片名+两份评语原文），另一个得到 409；胜者凭原编号重试内容不变，
   败者重试仍 409。
2. 领取与演示重置真实并发碰撞（多轮屏障竞态）—— 每一轮结局必须是题目允许的
   两种之一：
   - 领取事务先提交：200 拿到重置前的两份评语，重置成功后凭原编号重试仍得到
     同一快照（已领链接跨重置保留）；
   - 重置事务先提交：领取得到 410 review_link_revoked，原编号重试仍 410。

另外覆盖：/docs 与 OpenAPI 新路径、签发门槛、回包最小字段、幂等重试、
重置确定性顺序（先领后重置 / 先重置后领）、**重启进程后**已领链接仍可凭原
编号重试、未领旧链接重置后仍 410、ALLOW_RESET=0 时重置被拒且链接状态照旧。

运行：
    HOME=/tmp/pyhome python3 scripts/live_link_check.py
（在装有 fastapi/uvicorn/httpx 的环境中亦可：python scripts/live_link_check.py）

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import concurrent.futures
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RACE_ROUNDS = int(os.environ.get("LINK_RACE_ROUNDS", "60"))


class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")

    def all_passed(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(base: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(base + "/api/health", timeout=2)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            time.sleep(0.2)
    return False


def start_server(db_path: Path, port: int, allow_reset: str = "1") -> subprocess.Popen:
    env = {
        **os.environ,
        "FESTIVAL_DB": str(db_path),
        "SEED_DEMO": "1",
        "ALLOW_RESET": allow_reset,
        "FESTIVAL_HOST": "127.0.0.1",
        "FESTIVAL_PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    }
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def stop_server(server: subprocess.Popen) -> None:
    server.terminate()
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=5)


def complete_film_one(base: str, assignment_id: str, text: str) -> None:
    r = httpx.post(base + f"/api/assignments/{assignment_id}/reviews",
                   json={"review": text}, timeout=10)
    assert r.status_code == 200, f"提交评语 {assignment_id} 失败: {r.status_code} {r.text}"


def issue_link(base: str, film_id: str = "F01") -> dict:
    r = httpx.post(base + "/api/review-links", json={"film_id": film_id}, timeout=10)
    assert r.status_code == 201, f"签发链接失败: {r.status_code} {r.text}"
    return r.json()


def claim(base: str, token: str, claim_id: str, path_suffix: str = "claim") -> httpx.Response:
    return httpx.post(base + f"/api/review-links/{token}/{path_suffix}",
                      json={"claim_id": claim_id}, timeout=30)


def main() -> int:
    rep = Report()
    workdir = Path(tempfile.mkdtemp(prefix="festival-links-"))
    db_path = workdir / "festival.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    print(f"启动子进程 uvicorn（cwd={PROJECT_ROOT}, db={db_path}, port={port}）")
    server = start_server(db_path, port)
    try:
        if not wait_health(base):
            out = server.stdout.read(4000) if server.stdout else ""
            print("服务器未就绪。进程输出:\n", out)
            return 2
        rep.check("uvicorn 子进程 /api/health 200", True, base)

        # ---- Phase 0: /docs 与 OpenAPI ------------------------------------
        rep.section("Phase 0  /docs 演示入口与新接口注册")
        docs = httpx.get(base + "/docs", timeout=10)
        rep.check("GET /docs 返回 Swagger UI",
                  docs.status_code == 200 and "swagger" in docs.text.lower(),
                  f"status={docs.status_code}")
        spec = httpx.get(base + "/openapi.json", timeout=10).json()
        paths = set(spec["paths"].keys())
        required = {
            "/api/review-links",
            "/api/review-links/{token}/claim",
            "/api/films/{film_id}/review-links",
            "/api/review-links/{token}",
        }
        rep.check("OpenAPI 注册签发/领取/查询路径", required <= paths,
                  f"新增路径={sorted(p for p in paths if 'link' in p)}")

        # ---- Phase 1: 签发门槛 + 领取契约 + 幂等 + 别名 ---------------------
        rep.section("Phase 1  签发门槛、领取回包契约与幂等重试")
        httpx.post(base + "/api/admin/reset", timeout=10)

        r = httpx.post(base + "/api/review-links", json={"film_id": "F01"}, timeout=10)
        rep.check("F01 仅一条评语（J6 退出前的 A-0001）时签发 -> 409 reviews_not_complete",
                  r.status_code == 409 and r.json()["detail"]["error"] == "reviews_not_complete",
                  f"status={r.status_code} count={r.json().get('detail', {}).get('submitted_review_count')}")
        r = httpx.post(base + "/api/review-links", json={"film_id": "F99"}, timeout=10)
        rep.check("不存在片号签发 -> 404", r.status_code == 404, f"status={r.status_code}")

        marker_f01 = "链接实测：F01 第二位评委的评语（专用标记 LINK-E2E-F01）。"
        complete_film_one(base, "A-0002", marker_f01)
        link = issue_link(base, "F01")
        token = link["token"]
        rep.check("签发返回随机令牌与领取路径",
                  token.startswith("rl_") and link["status"] == "issued"
                  and link["claim_path"] == f"/api/review-links/{token}/claim"
                  and link["claim_url"].endswith(link["claim_path"]),
                  f"token={token[:14]}...")

        cid = "film-party-claim-" + uuid.uuid4().hex[:8]
        r = claim(base, token, cid)
        rep.check("首次领取 -> 200", r.status_code == 200, f"status={r.status_code} body={r.text[:200]}")
        body = r.json()
        rep.check("回包只含 film_title 与 review_texts 两个字段",
                  set(body.keys()) == {"film_title", "review_texts"}, f"keys={sorted(body.keys())}")
        rep.check("回包片名正确（潮汐之间）且含退出者 J6 退出前评语 + 新交评语原文",
                  body.get("film_title") == "潮汐之间"
                  and len(body.get("review_texts", [])) == 2
                  and any("影像克制而有力量" in t for t in body["review_texts"])
                  and marker_f01 in body["review_texts"],
                  f"title={body.get('film_title')}")
        rep.check("回包不含评分/评委/指派号/令牌等额外信息",
                  not any(k in body for k in ("score", "judge", "assignment", "token", "claim_id")),
                  "minimized payload")

        r2 = claim(base, token, cid)
        rep.check("回包丢失后凭原编号重试 -> 200 且内容与首次完全一致",
                  r2.status_code == 200 and r2.json() == body,
                  f"same={r2.json() == body}")

        meta = httpx.get(base + f"/api/review-links/{token}", timeout=10).json()
        rep.check("链接状态变为 claimed 并绑定首个编号",
                  meta["status"] == "claimed" and meta["claim_id"] == cid,
                  f"status={meta['status']} claim_id={meta['claim_id']}")

        # 别名路径 + 别名字段
        complete_film_one(base, "A-0004", "链接实测：F02 第二条评语（LINK-E2E-F02）。")
        link2 = issue_link(base, "F02")
        r = httpx.post(base + f"/api/review-links/{link2['token']}/claims",
                       json={"claim_number": "alias-claim-001"}, timeout=10)
        rep.check("复数路径 + claim_number 别名领取 -> 200 且为《末班地铁》两份评语",
                  r.status_code == 200 and r.json()["film_title"] == "末班地铁"
                  and any("LINK-E2E-F02" in t for t in r.json()["review_texts"]),
                  f"status={r.status_code}")
        r = httpx.post(base + f"/api/review-links/{token}/claim", json={}, timeout=10)
        rep.check("缺少领取编号 -> 400 claim_id_required",
                  r.status_code == 400 and r.json()["detail"]["error"] == "claim_id_required",
                  f"status={r.status_code}")
        r = httpx.post(base + "/api/review-links/rl_unknown/claim",
                       json={"claim_id": "x"}, timeout=10)
        rep.check("未知令牌领取 -> 404", r.status_code == 404, f"status={r.status_code}")

        # ---- Phase 2: 两个编号争领同一条链接（真实并发） -------------------
        rep.section("Phase 2  实测：两个客户端编号同时争领一条链接")
        httpx.post(base + "/api/admin/reset", timeout=10)
        race_marker = "争领实测标记 RACE-TWO-ID-" + uuid.uuid4().hex[:8]
        complete_film_one(base, "A-0002", race_marker)
        race_link = issue_link(base, "F01")
        race_token = race_link["token"]
        race_path = f"/api/review-links/{race_token}/claim"
        id_a = "competitor-A-" + uuid.uuid4().hex[:6]
        id_b = "competitor-B-" + uuid.uuid4().hex[:6]

        barrier = threading.Barrier(2)
        outcomes: dict[str, tuple[int, dict | str]] = {}
        lock = threading.Lock()

        def contender(cid: str) -> None:
            barrier.wait()
            try:
                resp = httpx.post(base + race_path, json={"claim_id": cid}, timeout=30)
                payload = resp.json()
                code = resp.status_code
            except Exception as exc:  # noqa: BLE001
                code, payload = -1, f"ERR:{exc}"
            with lock:
                outcomes[cid] = (code, payload)

        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(contender, id_a)
            fb = pool.submit(contender, id_b)
            fa.result(timeout=40)
            fb.result(timeout=40)
        elapsed = time.time() - t0
        print(f"    并发争领耗时 {elapsed:.3f}s；结果："
              f"{id_a} -> {outcomes[id_a][0]}，{id_b} -> {outcomes[id_b][0]}")

        codes = sorted(c for c, _ in outcomes.values())
        rep.check("两个编号争领：恰一个 200、一个 409", codes == [200, 409],
                  f"codes={codes}")
        winner = next(cid for cid, (code, _) in outcomes.items() if code == 200)
        loser = next(cid for cid, (code, _) in outcomes.items() if code == 409)
        win_body = outcomes[winner][1]
        lose_body = outcomes[loser][1]
        rep.check("胜出回包只有片名+两份评语且含本次专用评语",
                  isinstance(win_body, dict)
                  and set(win_body.keys()) == {"film_title", "review_texts"}
                  and win_body["film_title"] == "潮汐之间"
                  and race_marker in win_body["review_texts"],
                  f"winner={winner}")
        rep.check("落败编号得到 409 review_link_already_claimed",
                  isinstance(lose_body, dict)
                  and lose_body.get("detail", {}).get("error") == "review_link_already_claimed",
                  f"loser={loser}")

        rw = claim(base, race_token, winner)
        rep.check("胜者用原编号重试 -> 200 且与首次领取内容逐字一致",
                  rw.status_code == 200 and rw.json() == win_body, "")
        rl = claim(base, race_token, loser)
        rep.check("败者用原编号重试 -> 仍 409（链接只认第一个成功编号）",
                  rl.status_code == 409 and rl.json()["detail"]["error"] == "review_link_already_claimed",
                  f"status={rl.status_code}")

        # ---- Phase 3: 领取 × 重置 真实并发碰撞（多轮） --------------------
        rep.section(f"Phase 3  实测：领取碰上重置（{RACE_ROUNDS} 轮屏障竞态）")
        branch_claim_won = 0
        branch_reset_won = 0
        for i in range(RACE_ROUNDS):
            httpx.post(base + "/api/admin/reset", timeout=10)
            marker = f"碰撞轮次 {i} 专用评语 RESET-RACE-{uuid.uuid4().hex[:8]}"
            complete_film_one(base, "A-0002", marker)
            link_i = issue_link(base, "F01")
            tok_i = link_i["token"]
            path_i = f"/api/review-links/{tok_i}/claim"
            cid_i = f"race-claim-{i}-{uuid.uuid4().hex[:8]}"

            b = threading.Barrier(2)
            race: dict[str, object] = {}
            lk = threading.Lock()

            def do_claim() -> None:
                b.wait()
                try:
                    resp = httpx.post(base + path_i, json={"claim_id": cid_i}, timeout=30)
                    race["claim_code"] = resp.status_code
                    race["claim_body"] = resp.json()
                except Exception as exc:  # noqa: BLE001
                    race["claim_code"] = -1
                    race["claim_body"] = f"ERR:{exc}"

            def do_reset() -> None:
                b.wait()
                try:
                    resp = httpx.post(base + "/api/admin/reset", timeout=30)
                    race["reset_code"] = resp.status_code
                except Exception as exc:  # noqa: BLE001
                    race["reset_code"] = f"ERR:{exc}"

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fc = pool.submit(do_claim)
                fr = pool.submit(do_reset)
                fc.result(timeout=60)
                fr.result(timeout=60)

            assert race.get("reset_code") == 200, f"round {i} reset failed: {race}"
            code = race["claim_code"]
            cbody = race["claim_body"]
            if code == 200:
                branch_claim_won += 1
                ok_shape = (isinstance(cbody, dict)
                            and set(cbody.keys()) == {"film_title", "review_texts"}
                            and marker in cbody["review_texts"])
                again = claim(base, tok_i, cid_i)
                ok_retry = again.status_code == 200 and again.json() == cbody
                rep.check(f"轮 {i:02d} 领取先于重置：领到重置前评语且原编号可重试同一快照",
                          ok_shape and ok_retry,
                          f"retry_same={ok_retry}")
            elif code == 410:
                branch_reset_won += 1
                ok_code = (isinstance(cbody, dict)
                           and cbody.get("detail", {}).get("error") == "review_link_revoked")
                again = claim(base, tok_i, cid_i)
                ok_retry = (again.status_code == 410
                            and again.json()["detail"]["error"] == "review_link_revoked")
                rep.check(f"轮 {i:02d} 重置先于领取：领取 410 且原编号重试仍 410",
                          ok_code and ok_retry, "")
            else:
                rep.check(f"轮 {i:02d} 结局合法", False, f"unexpected claim code={code} body={cbody}")

        print(f"    竞态汇总：领取先提交（领到重置前评语+可重试）{branch_claim_won} 轮；"
              f"重置先提交（领不到 410）{branch_reset_won} 轮；共 {RACE_ROUNDS} 轮")
        rep.check("竞态两类允许结局均真实出现（证明交错被实际打到）",
                  branch_claim_won > 0 and branch_reset_won > 0,
                  f"claim_won={branch_claim_won} reset_won={branch_reset_won}")

        # ---- Phase 4: 重置语义确定性顺序 + 快照跨重置 ----------------------
        rep.section("Phase 4  重置语义：未领作废 / 已领凭原编号重试")
        httpx.post(base + "/api/admin/reset", timeout=10)

        # 4a. 先领后重置（确定性）：快照必须是重置前内容
        marker_pre = "确定性先领后重置-MARKER-" + uuid.uuid4().hex[:8]
        complete_film_one(base, "A-0002", marker_pre)
        l_pre = issue_link(base, "F01")
        cid_pre = "pre-reset-claim-" + uuid.uuid4().hex[:6]
        pre_body = claim(base, l_pre["token"], cid_pre).json()
        rep.check("先领取：200 且含重置前专用评语",
                  marker_pre in pre_body["review_texts"], "")
        rr = httpx.post(base + "/api/admin/reset", timeout=10)
        rep.check("重置成功 -> 200 且恢复 16 条指派",
                  rr.status_code == 200 and rr.json()["counts"]["assignments"] == 16,
                  rr.text[:120])
        retry_pre = claim(base, l_pre["token"], cid_pre)
        rep.check("重置后凭原编号重试已领链接 -> 200 且仍为重置前首次内容",
                  retry_pre.status_code == 200 and retry_pre.json() == pre_body
                  and marker_pre in retry_pre.json()["review_texts"], "")
        a0002 = httpx.get(base + "/api/assignments/A-0002", timeout=10).json()
        rep.check("重置后现库 A-0002 回到 pending 且无评语（重试内容确为快照）",
                  a0002["status"] == "pending" and a0002["review_text"] is None,
                  f"status={a0002['status']}")

        # 4b. 先重置后领（确定性）：未领旧链接作废
        marker_un = "未领链接重置前评语"
        complete_film_one(base, "A-0002", marker_un)
        l_un = issue_link(base, "F01")
        httpx.post(base + "/api/admin/reset", timeout=10)
        r_un = claim(base, l_un["token"], "late-claim-" + uuid.uuid4().hex[:6])
        rep.check("未领旧链接在重置后领取 -> 410 review_link_revoked",
                  r_un.status_code == 410
                  and r_un.json()["detail"]["error"] == "review_link_revoked"
                  and r_un.json()["detail"]["revoke_reason"] == "demo_reset",
                  f"status={r_un.status_code}")
        r_un2 = claim(base, l_un["token"], "late-claim-" + uuid.uuid4().hex[:6])
        rep.check("作废链接换编号/原编号重试均仍 410", r_un2.status_code == 410, "")

        # 记录一个已领链接与一个作废链接，供 Phase 5 重启后核对
        restart_claim_token = l_pre["token"]
        restart_claim_cid = cid_pre
        restart_claim_body = pre_body
        restart_revoked_token = l_un["token"]

        # ---- Phase 5: 重启进程（同一 SQLite 文件/卷语义） -------------------
        rep.section("Phase 5  重启 uvicorn 进程后链接状态与快照保持")
        stop_server(server)
        server = start_server(db_path, port)
        if not wait_health(base):
            out = server.stdout.read(4000) if server.stdout else ""
            print("重启后服务器未就绪。进程输出:\n", out)
            return 2
        rep.check("重启后 /api/health 200（同一数据库文件）", True, base)

        r = claim(base, restart_claim_token, restart_claim_cid)
        rep.check("重启后已领链接凭原编号重试 -> 200 且内容与首次一致",
                  r.status_code == 200 and r.json() == restart_claim_body,
                  f"status={r.status_code} same={r.json() == restart_claim_body if r.status_code == 200 else '-'}")
        r = claim(base, restart_revoked_token, "any-id-after-restart")
        rep.check("重启后重置作废的未领链接仍为 410",
                  r.status_code == 410 and r.json()["detail"]["error"] == "review_link_revoked",
                  f"status={r.status_code}")
        # 重启后新流程可用：重新交齐 F03（A-0005/A-0006 都还是种子 pending）
        complete_film_one(base, "A-0005", "重启后 F03-J6 评语")
        complete_film_one(base, "A-0006", "重启后 F03-J3 评语")
        l_new = issue_link(base, "F03")
        r = claim(base, l_new["token"], "post-restart-claim-1")
        rep.check("重启后新签发链接可正常领取（新表 schema 兼容旧库）",
                  r.status_code == 200 and r.json()["film_title"] == "山那边"
                  and len(r.json()["review_texts"]) == 2, f"status={r.status_code}")

    finally:
        stop_server(server)

    # ---- Phase 6: ALLOW_RESET=0 时重置被拒，链接状态照旧 ---------------
    rep.section("Phase 6  重置开关关闭（重置失败路径）：链接状态照旧可领")
    db2 = workdir / "festival-reset-off.db"
    port2 = free_port()
    base2 = f"http://127.0.0.1:{port2}"
    server2 = start_server(db2, port2, allow_reset="0")
    try:
        if not wait_health(base2):
            out = server2.stdout.read(4000) if server2.stdout else ""
            print("第二服务器未就绪。进程输出:\n", out)
            return 2
        rr = httpx.post(base2 + "/api/admin/reset", timeout=10)
        rep.check("ALLOW_RESET=0 时重置 -> 403 reset_disabled",
                  rr.status_code == 403 and rr.json()["detail"]["error"] == "reset_disabled",
                  f"status={rr.status_code}")
        complete_film_one(base2, "A-0002", "重置关闭环境下的 F01 评语")
        l = issue_link(base2, "F01")
        r = claim(base2, l["token"], "reset-off-claim-1")
        rep.check("重置被拒后链接仍为 issued 且可正常领取 -> 200",
                  r.status_code == 200 and r.json()["film_title"] == "潮汐之间",
                  f"status={r.status_code}")
        meta = httpx.get(base2 + f"/api/review-links/{l['token']}", timeout=10).json()
        rep.check("链接状态确为 claimed（重置失败未影响任何链接状态）",
                  meta["status"] == "claimed" and meta["claim_id"] == "reset-off-claim-1", "")
    finally:
        stop_server(server2)

    print("\n================ 领阅链接实测汇总 ================")
    passed = sum(1 for _, ok, _ in rep.checks if ok)
    total = len(rep.checks)
    print(f"通过 {passed}/{total}")
    for name, ok, detail in rep.checks:
        if not ok:
            print(f"  FAILED: {name} — {detail}")
    print(f"临时数据库目录: {workdir}")
    return 0 if rep.all_passed() else 1


if __name__ == "__main__":
    raise SystemExit(main())
