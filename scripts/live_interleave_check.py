#!/usr/bin/env python3
"""端到端实测脚本：以子进程启动真实 uvicorn（与 Dockerfile CMD 相同），
对 HTTP 接口跑“交评语 × 改派交错”的完整场景，并做独立最优性校验。

运行：
    /tmp/venv/bin/python scripts/live_interleave_check.py
（在装有 fastapi/uvicorn/httpx 的环境中亦可：python scripts/live_interleave_check.py）

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.db import connect, load_state  # noqa: E402
from tests.oracle import brute_force_optimum  # noqa: E402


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


def assert_global_invariants(rep: Report, state: dict, tag: str) -> None:
    judges = {j["id"]: j for j in state["judges"]}
    ok = True
    details = []
    for f in state["films"]:
        active = f["active_assignments"]
        if len(active) != 2:
            ok = False
            details.append(f"{f['id']} active={len(active)}")
        jids = [a["judge_id"] for a in active]
        if len(set(jids)) != 2:
            ok = False
            details.append(f"{f['id']} duplicate judges")
        for a in active:
            if f["id"] not in judges[a["judge_id"]]["eligible_film_ids"]:
                ok = False
                details.append(f"ineligible {a['judge_id']}->{f['id']}")
            if judges[a["judge_id"]]["active_assignment_count"] > judges[a["judge_id"]]["capacity"]:
                ok = False
                details.append(f"cap exceeded {a['judge_id']}")
    rep.check(f"{tag} 全局不变量（每片 2 名不同评委/片目/上限）", ok, "; ".join(details))


def main() -> int:
    rep = Report()
    workdir = Path(tempfile.mkdtemp(prefix="festival-live-"))
    db_path = workdir / "festival.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    env = {
        **os.environ,
        "FESTIVAL_DB": str(db_path),
        "SEED_DEMO": "1",
        "ALLOW_RESET": "1",
        "FESTIVAL_HOST": "127.0.0.1",
        "FESTIVAL_PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    }
    print(f"启动子进程 uvicorn（cwd={PROJECT_ROOT}, db={db_path}, port={port}）")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        if not wait_health(base):
            out = server.stdout.read(2000) if server.stdout else ""
            print("服务器未就绪。进程输出:\n", out)
            return 2
        rep.check("uvicorn 子进程 /api/health 200", True, base)

        # ---- Phase 0: /docs 与 OpenAPI ------------------------------------
        rep.section("Phase 0  /docs 演示入口")
        docs = httpx.get(base + "/docs", timeout=10)
        rep.check("GET /docs 返回 Swagger UI", docs.status_code == 200 and "swagger" in docs.text.lower(),
                  f"status={docs.status_code}")
        spec = httpx.get(base + "/openapi.json", timeout=10).json()
        paths = set(spec["paths"].keys())
        required = {
            "/api/state", "/api/reassignments",
            "/api/assignments/{assignment_id}/reviews", "/api/admin/reset",
        }
        rep.check("OpenAPI 包含改派/评语/快照/重置接口", required <= paths,
                  f"paths={len(paths)}")

        # ---- Phase 1: 顺序交错（先交 A-0006，再改派）+ 独立 oracle 校验 ---
        rep.section("Phase 1  顺序交错：先交评语 A-0006，再改派 J6")
        httpx.post(base + "/api/admin/reset", timeout=10)
        r = httpx.post(base + "/api/assignments/A-0006/reviews",
                        json={"review": "Live 实测：J3 提前交 F03 评语", "score": 84}, timeout=10)
        rep.check("提前交 A-0006 -> 200", r.status_code == 200, f"status={r.status_code}")

        # 用独立暴力 oracle 校验“交完 A-0006 后”的最优撤销数
        conn = connect(db_path)
        try:
            state_pre = load_state(conn)
        finally:
            conn.close()
        oracle_feasible, oracle_r, _ = brute_force_optimum(state_pre, "J6")

        dry = httpx.post(base + "/api/reassignments",
                         json={"exiting_judge_id": "J6", "dry_run": True}, timeout=15).json()
        rep.check("dry-run feasible", dry["status"] == "feasible",
                  f"oracle_feasible={oracle_feasible}, oracle_min_R={oracle_r}")
        rep.check("dry-run 最小撤销数与暴力 oracle 一致",
                  dry["plan"]["metrics"]["revoked_incumbent_pending"] == oracle_r,
                  f"api_R={dry['plan']['metrics']['revoked_incumbent_pending']} oracle_R={oracle_r}")

        appr = httpx.post(base + "/api/reassignments",
                          json={"exiting_judge_id": "J6"}, timeout=15)
        rep.check("正式改派 -> 200 applied", appr.status_code == 200, f"status={appr.status_code}")
        body = appr.json()
        m = body["metrics"]
        print("    改派指标:", json.dumps(m, ensure_ascii=False))
        rep.check("应用方案与 dry-run 一致（R 相同）",
                  m["revoked_incumbent_pending"] == dry["plan"]["metrics"]["revoked_incumbent_pending"])
        rep.check("退出者 6 条未交全部撤销", m["revoked_exiting_pending"] == 6)

        a0006 = httpx.get(base + "/api/assignments/A-0006", timeout=10).json()
        rep.check("先交成的 A-0006 保留为 submitted",
                  a0006["status"] == "submitted" and "Live 实测" in a0006["review_text"])

        r_dead = httpx.post(base + "/api/assignments/A-0007/reviews",
                             json={"review": "撤后再交"}, timeout=10)
        rep.check("被撤号 A-0007 交评语 -> 410", r_dead.status_code == 410,
                  f"status={r_dead.status_code}")

        new_id = body["changes"]["created"][0]["id"]
        r_new = httpx.post(base + f"/api/assignments/{new_id}/reviews",
                           json={"review": "新指派号首条评语（Live）", "score": 79}, timeout=10)
        rep.check(f"新号 {new_id} 交评语 -> 200", r_new.status_code == 200,
                  f"status={r_new.status_code}")

        state = httpx.get(base + "/api/state", timeout=10).json()
        assert_global_invariants(rep, state, "Phase1 改派后")

        # ---- Phase 2: 关键任务先交 -> 排不齐 -> 原分工保留 ------------------
        rep.section("Phase 2  关键在任任务 A-0010 先交，改派排不齐 -> 保留原分工")
        httpx.post(base + "/api/admin/reset", timeout=10)
        r = httpx.post(base + "/api/assignments/A-0010/reviews",
                       json={"review": "J5 抢先交 F05（导致容量紧张）", "score": 90}, timeout=10)
        rep.check("A-0010 先交 -> 200", r.status_code == 200)
        inf = httpx.post(base + "/api/reassignments",
                         json={"exiting_judge_id": "J6"}, timeout=15)
        rep.check("改派 -> 409 infeasible", inf.status_code == 409, f"status={inf.status_code}")
        ib = inf.json()
        rep.check("响应标明 infeasible 且带原分工",
                  ib.get("status") == "infeasible" and "original_division" in ib)
        state2 = httpx.get(base + "/api/state", timeout=10).json()
        revoked_now = [a["id"] for a in state2["assignments"] if a["status"] == "revoked"]
        j6 = next(j for j in state2["judges"] if j["id"] == "J6")
        rep.check("未撤销任何指派、J6 仍在任", revoked_now == [] and j6["is_active"] == 1,
                  f"revoked={revoked_now}")
        r_orig = httpx.post(base + "/api/assignments/A-0007/reviews",
                            json={"review": "排不齐时原指派号照常可用"}, timeout=10)
        rep.check("原号 A-0007 仍可交评语 -> 200", r_orig.status_code == 200,
                  f"status={r_orig.status_code}")

        # ---- Phase 3: 真实并发竞态 ----------------------------------------
        rep.section("Phase 3  6 个退出者未交号并发交评 vs 同时改派")
        httpx.post(base + "/api/admin/reset", timeout=10)
        targets = ["A-0005", "A-0007", "A-0009", "A-0011", "A-0013", "A-0015"]
        barrier = threading.Barrier(len(targets) + 1)
        results: dict[str, int] = {}
        lock = threading.Lock()

        def submit(aid: str) -> None:
            barrier.wait()
            try:
                code = httpx.post(
                    base + f"/api/assignments/{aid}/reviews",
                    json={"review": f"live-race-{aid}", "score": 70}, timeout=30,
                ).status_code
            except Exception as exc:  # noqa: BLE001
                code = -1
                print(f"    worker {aid} error: {exc}")
            with lock:
                results[aid] = code

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futs = [pool.submit(submit, aid) for aid in targets]
            barrier.wait()
            race_reassign = httpx.post(base + "/api/reassignments",
                                       json={"exiting_judge_id": "J6"}, timeout=30)
            for f in futs:
                f.result(timeout=40)

        rep.check("竞态改派仍成功 applied", race_reassign.status_code == 200,
                  f"status={race_reassign.status_code}")
        rb = race_reassign.json()
        revoked_set = {x["assignment_id"] for x in rb["changes"]["revoked"]}
        state3 = httpx.get(base + "/api/state", timeout=10).json()
        rows = {a["id"]: a for a in state3["assignments"]}
        kept = dead = weird = 0
        for aid in targets:
            code = results[aid]
            row = rows[aid]
            if code == 200 and row["status"] == "submitted" and aid not in revoked_set:
                kept += 1
            elif code == 410 and row["status"] == "revoked" and aid in revoked_set:
                dead += 1
            else:
                weird += 1
                rep.check(f"竞态结局自洽 {aid}", False, f"http={code} db={row['status']}")
        rep.check(f"6 个交错任务结局全部自洽（先交成保留 {kept}，撞撤号 410 {dead}）",
                   weird == 0, f"kept={kept} revoked={dead}")
        rep.check("种子两条 J6 已交评语始终保留",
                  rows["A-0001"]["status"] == "submitted" and rows["A-0003"]["status"] == "submitted")
        assert_global_invariants(rep, state3, "Phase3 竞态后")

        # ---- Phase 4: 重置接口 --------------------------------------------
        rep.section("Phase 4  重置演示数据")
        rr = httpx.post(base + "/api/admin/reset", timeout=10)
        rep.check("POST /api/admin/reset -> 200 且回到 16 条",
                  rr.status_code == 200 and rr.json()["counts"]["assignments"] == 16,
                  rr.text[:120])

    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)

    print("\n================ 实测汇总 ================")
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
