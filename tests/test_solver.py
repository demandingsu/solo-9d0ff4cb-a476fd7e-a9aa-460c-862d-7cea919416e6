"""求解器正确性：演示种子与暴力 oracle 一致 + 随机小实例交叉验证。"""

from __future__ import annotations

import random
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import init_db, load_state, immediate_tx
from app.solver import (
    AssignmentRow,
    FestivalState,
    solve_reassignment,
    verify_plan,
    PENDING,
    SUBMITTED,
)
from tests.oracle import brute_force_optimum


def _seed_state():
    td = tempfile.TemporaryDirectory()
    db_path = Path(td.name) / "seed.db"
    init_db(db_path, seed=True)
    with immediate_tx(db_path) as conn:
        state = load_state(conn)
    return td, state


def test_demo_seed_optimum_matches_oracle():
    td, state = _seed_state()
    try:
        plan = solve_reassignment(state, "J6")
        assert plan.feasible, plan.reason
        assert verify_plan(state, plan) == []

        feasible, oracle_r, _edges = brute_force_optimum(state, "J6")
        assert feasible is True
        assert plan.metrics["revoked_incumbent_pending"] == oracle_r == 1
        assert plan.metrics["revoked_exiting_pending"] == 6
        assert plan.metrics["kept_incumbent_pending"] == 7
        assert plan.metrics["created_new_assignments"] == 7

        # 唯一被撤的在任任务是 A-0010（J5/F05）。
        inc_revoked = [r.assignment_id for r in plan.revokes if r.kind == "incumbent"]
        assert inc_revoked == ["A-0010"]
        exiting_revoked = sorted(r.assignment_id for r in plan.revokes if r.kind == "exiting")
        assert exiting_revoked == ["A-0005", "A-0007", "A-0009", "A-0011", "A-0013", "A-0015"]

        # 确定性：同一输入两次求解结果一致。
        again = solve_reassignment(state, "J6")
        assert [c.__dict__ for c in again.creates] == [c.__dict__ for c in plan.creates]
        assert [k.assignment_id for k in again.keeps] == [k.assignment_id for k in plan.keeps]
    finally:
        td.cleanup()


def _random_state(rng: random.Random) -> FestivalState:
    n_films = rng.randint(2, 4)
    n_judges = rng.randint(3, 5)
    film_ids = [f"F{i}" for i in range(n_films)]
    judge_ids = [f"J{i}" for i in range(n_judges)]

    films = [{"id": f, "title": f, "seq": i + 1} for i, f in enumerate(film_ids)]
    judges = [
        {"id": j, "name": j, "capacity": rng.randint(1, 4), "is_active": 1}
        for j in judge_ids
    ]
    # 随机可评片目：保证每片至少 2 名评委可评。
    eligibility: dict[str, set[str]] = {j: set() for j in judge_ids}
    for f in film_ids:
        eligible = rng.sample(judge_ids, k=rng.randint(2, n_judges))
        for j in eligible:
            eligibility[j].add(f)

    assignments: list[AssignmentRow] = []
    aid = 0
    for f in film_ids:
        eligible_here = [j for j in judge_ids if f in eligibility[j]]
        if len(eligible_here) < 2:
            continue
        pair = rng.sample(eligible_here, 2)
        for j in pair:
            aid += 1
            status = SUBMITTED if rng.random() < 0.25 else PENDING
            assignments.append(
                AssignmentRow(
                    id=f"A-{aid:04d}", film_id=f, judge_id=j, status=status,
                    review_text="x" if status == SUBMITTED else None,
                    score=rng.randint(60, 100) if status == SUBMITTED else None,
                )
            )
    return FestivalState(films=films, judges=judges, eligibility=eligibility, assignments=assignments)


@pytest.mark.parametrize("seed", range(300))
def test_random_instances_match_oracle(seed):
    rng = random.Random(seed)
    state = _random_state(rng)
    exiting = rng.choice([j["id"] for j in state.judges])

    plan = solve_reassignment(state, exiting)
    oracle_feasible, oracle_r, _edges = brute_force_optimum(state, exiting)

    assert plan.feasible == oracle_feasible, (seed, plan.reason, plan.diagnostics)
    if plan.feasible:
        assert verify_plan(state, plan) == []
        assert plan.metrics["revoked_incumbent_pending"] == oracle_r, seed
        # 目标值不可能为负，且撤销数不超过在任 pending 总数。
        n_inc_pending = sum(
            1 for a in state.assignments
            if a.status == PENDING and a.judge_id != exiting
            and any(j["id"] == a.judge_id and j["is_active"] for j in state.judges)
        )
        assert 0 <= plan.metrics["revoked_incumbent_pending"] <= n_inc_pending


def test_exiting_judge_not_found():
    td, state = _seed_state()
    try:
        plan = solve_reassignment(state, "NOPE")
        assert plan.feasible is False
        assert plan.reason == "exiting_judge_not_found"
    finally:
        td.cleanup()


def test_tight_capacity_is_infeasible():
    """所有在任评委上限合计不足以覆盖需求 -> 不可行。"""
    state = FestivalState(
        films=[{"id": "F1", "title": "一", "seq": 1}, {"id": "F2", "title": "二", "seq": 2}],
        judges=[
            {"id": "X", "name": "退出", "capacity": 5, "is_active": 1},
            {"id": "A", "name": "甲", "capacity": 1, "is_active": 1},
        ],
        eligibility={"X": {"F1", "F2"}, "A": {"F1", "F2"}},
        assignments=[
            AssignmentRow("A-1", "F1", "X", PENDING),
            AssignmentRow("A-2", "F1", "A", PENDING),
            AssignmentRow("A-3", "F2", "X", PENDING),
            AssignmentRow("A-4", "F2", "A", PENDING),
        ],
    )
    plan = solve_reassignment(state, "X")
    assert plan.feasible is False
    assert plan.reason == "no_feasible_arrangement"
