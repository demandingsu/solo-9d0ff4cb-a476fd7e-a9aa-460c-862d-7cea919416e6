#!/usr/bin/env python3
"""在临时 SQLite 上播种演示数据，对比求解器与暴力 oracle，并打印改派方案。

用法：/tmp/venv/bin/python scripts/evaluate_seed.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import init_db, load_state, immediate_tx  # noqa: E402
from app.solver import solve_reassignment, verify_plan  # noqa: E402
from tests.oracle import brute_force_optimum  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "seed.db"
        init_db(db_path, seed=True)
        with immediate_tx(db_path) as conn:
            state = load_state(conn)

        plan = solve_reassignment(state, "J6")
        feasible, oracle_r, oracle_edges = brute_force_optimum(state, "J6")

        print("=== solver ===")
        print("feasible:", plan.feasible, "reason:", plan.reason)
        print("metrics:", plan.metrics)
        print("keeps:")
        for k in plan.keeps:
            print("  ", k.assignment_id, k.film_id, k.judge_id)
        print("revokes:")
        for r in plan.revokes:
            print("  ", r.assignment_id, r.film_id, r.judge_id, r.kind)
        print("creates:")
        for c in plan.creates:
            print("  ", c.film_id, c.judge_id)
        problems = verify_plan(state, plan) if plan.feasible else ["infeasible"]
        print("verify problems:", problems)
        print("=== oracle ===")
        print("oracle feasible:", feasible, "min revoked incumbent:", oracle_r)
        if plan.feasible:
            assert plan.metrics["revoked_incumbent_pending"] == oracle_r, (
                plan.metrics["revoked_incumbent_pending"], oracle_r
            )
            print("MATCH: solver optimum = oracle optimum")
        return 0 if plan.feasible and not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
