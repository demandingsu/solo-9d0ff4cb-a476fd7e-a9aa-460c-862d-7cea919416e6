"""改派求解器（精确、无第三方依赖）。

问题建模
--------
一次改派要让每部片最终恰好有 *两名不同* 的评委，且：

1. 状态为 ``submitted`` 的指派（评语已交）是**固定边**，永远保留，
   既不能撤号也不能改派；退出者已交的评语因此照算。
2. 状态为 ``pending`` 的在任评委指派可以：
   - 保留原指派号（边被选中），或
   - 被撤销（指派号作废），其名额由一条（可能是新建的）边补上。
3. 退出者本人的 ``pending`` 指派必须全部撤销（不计入优化目标）。
4. 最终每条边必须满足：评委在该片的可评片目内；
   每位在任评委的活跃指派数（含已交固定任务）不超过评片上限；
   每部片恰好两条不同评委的边。

优化目标（字典序）
~~~~~~~~~~~~~~~~~~
1. 最小化“撤销在任评委未交任务”的数量 R
   （= 最大化被保留的在任 ``pending`` 边数）；
2. 同 R 时取确定性的最小字典序方案（边序次级代价）。

实现：把“还需补齐的名额”建成最小费用最大流。
- 源点 -> 在任评委：容量 = 上限 - 该评委已交评语数；
- 评委 -> 影片：每条可评对一条容量 1 的边；
  若该对正好是一条在任 pending 指派，费用带大额负奖励（保留即 +1）；
- 影片 -> 汇点：容量 = 该片尚需补齐的名额 = 2 - 已交固定评委数。
总流量等于总需求时即可行；费用最小对应保留数最大。
图极小（<= 6 评委、<= 8 片、<= 48 条候选边），用 SPFA 逐增广即可。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

FILM_LIMIT = 8
JUDGE_LIMIT = 6

PENDING = "pending"
SUBMITTED = "submitted"
REVOKED = "revoked"

# 次级边代价的基数：必须远大于所有次级代价之和，保证“保留数”绝对优先。
_REWARD_BIG = 10_000_000


@dataclass(frozen=True)
class AssignmentRow:
    id: str
    film_id: str
    judge_id: str
    status: str
    review_text: str | None = None
    score: int | None = None
    submitted_at: str | None = None


@dataclass
class FestivalState:
    """从 SQLite 读出的完整分工快照。"""

    films: list[dict[str, Any]]          # [{"id", "title", "seq"}]
    judges: list[dict[str, Any]]         # [{"id","name","capacity","is_active"}]
    eligibility: dict[str, set[str]]     # judge_id -> {film_id, ...}
    assignments: list[AssignmentRow]


@dataclass
class KeepDecision:
    assignment_id: str
    film_id: str
    judge_id: str


@dataclass
class RevokeDecision:
    assignment_id: str
    film_id: str
    judge_id: str
    kind: str  # "exiting" | "incumbent" | "inactive"


@dataclass
class CreateDecision:
    film_id: str
    judge_id: str


@dataclass
class Plan:
    feasible: bool
    exiting_judge_id: str
    keeps: list[KeepDecision] = field(default_factory=list)
    revokes: list[RevokeDecision] = field(default_factory=list)
    creates: list[CreateDecision] = field(default_factory=list)
    metrics: dict[str, int] = field(default_factory=dict)
    reason: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "feasible": self.feasible,
            "exiting_judge_id": self.exiting_judge_id,
            "reason": self.reason,
            "keeps": [k.__dict__ for k in self.keeps],
            "revokes": [r.__dict__ for r in self.revokes],
            "creates": [c.__dict__ for c in self.creates],
            "metrics": self.metrics,
            "diagnostics": self.diagnostics,
        }


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost", "meta")

    def __init__(self, to: int, rev: int, cap: int, cost: int, meta: Any = None):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost
        self.meta = meta


class _MinCostFlow:
    """带负费用边的最小费用最大流（SPFA 最短路 + 逐增广）。"""

    def __init__(self, n: int):
        self.g: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, fr: int, to: int, cap: int, cost: int, meta: Any = None) -> _Edge:
        forward = _Edge(to, len(self.g[to]), cap, cost, meta)
        backward = _Edge(fr, len(self.g[fr]), 0, -cost, None)
        self.g[fr].append(forward)
        self.g[to].append(backward)
        return forward

    def flow(self, s: int, t: int, required: int) -> tuple[int, int, bool]:
        n = len(self.g)
        flow_total = 0
        cost_total = 0
        inf = 10**30
        while flow_total < required:
            dist = [inf] * n
            prev_v = [-1] * n
            prev_e = [-1] * n
            in_queue = [False] * n
            dist[s] = 0
            queue = deque([s])
            in_queue[s] = True
            while queue:
                v = queue.popleft()
                in_queue[v] = False
                for i, e in enumerate(self.g[v]):
                    if e.cap <= 0:
                        continue
                    nd = dist[v] + e.cost
                    if nd < dist[e.to]:
                        dist[e.to] = nd
                        prev_v[e.to] = v
                        prev_e[e.to] = i
                        if not in_queue[e.to]:
                            queue.append(e.to)
                            in_queue[e.to] = True
            if dist[t] == inf:
                return flow_total, cost_total, False
            add = required - flow_total
            v = t
            while v != s:
                add = min(add, self.g[prev_v[v]][prev_e[v]].cap)
                v = prev_v[v]
            v = t
            while v != s:
                e = self.g[prev_v[v]][prev_e[v]]
                e.cap -= add
                self.g[v][e.rev].cap += add
                cost_total += add * e.cost
                v = prev_v[v]
            flow_total += add
        return flow_total, cost_total, True


def _ordered_films(state: FestivalState) -> list[str]:
    return [f["id"] for f in sorted(state.films, key=lambda f: (f.get("seq", 0), f["id"]))]


def _ordered_judges(state: FestivalState, exclude: set[str]) -> list[dict[str, Any]]:
    return [
        j
        for j in sorted(state.judges, key=lambda j: j["id"])
        if j["id"] not in exclude and j.get("is_active", 1)
    ]


def solve_reassignment(state: FestivalState, exiting_judge_id: str) -> Plan:
    """计算替换 ``exiting_judge_id`` 的最优新分工。

    不可行时返回 ``Plan(feasible=False)``，调用方必须保持原分工不变。
    """
    film_ids = _ordered_films(state)
    film_set = set(film_ids)
    judge_by_id = {j["id"]: j for j in state.judges}

    if exiting_judge_id not in judge_by_id:
        return Plan(False, exiting_judge_id, reason="exiting_judge_not_found")

    # 可承接新名额的评委：除退出者外、且仍在任（is_active=1）。
    flexible_judges = _ordered_judges(state, exclude={exiting_judge_id})
    flexible_ids = [j["id"] for j in flexible_judges]
    flexible_set = set(flexible_ids)

    active_rows = [a for a in state.assignments if a.status in (PENDING, SUBMITTED)]
    submitted_rows = [a for a in active_rows if a.status == SUBMITTED]
    pending_rows = [a for a in active_rows if a.status == PENDING]

    # ---- 固定边（已交评语）的校验与需求计算 -----------------------------
    fixed_pairs: set[tuple[str, str]] = set()
    submitted_judges_by_film: dict[str, list[str]] = {f: [] for f in film_ids}
    for a in submitted_rows:
        if a.film_id not in film_set:
            return Plan(False, exiting_judge_id, reason="submitted_assignment_unknown_film",
                        diagnostics={"assignment_id": a.id})
        key = (a.film_id, a.judge_id)
        if key in fixed_pairs:
            return Plan(False, exiting_judge_id,
                        reason="duplicate_submitted_pair",
                        diagnostics={"film_id": a.film_id, "judge_id": a.judge_id})
        fixed_pairs.add(key)
        submitted_judges_by_film[a.film_id].append(a.judge_id)

    need: dict[str, int] = {}
    for f in film_ids:
        distinct_fixed = set(submitted_judges_by_film[f])
        if len(distinct_fixed) > 2:
            return Plan(False, exiting_judge_id,
                        reason="film_has_more_than_two_submitted_reviews",
                        diagnostics={"film_id": f, "submitted_judges": sorted(distinct_fixed)})
        need[f] = 2 - len(distinct_fixed)
    total_demand = sum(need.values())

    # ---- 容量余量：上限 - 已交（固定）任务数 -----------------------------
    remaining_cap: dict[str, int] = {}
    for j in flexible_judges:
        used = sum(1 for a in submitted_rows if a.judge_id == j["id"])
        rem = int(j["capacity"]) - used
        if rem < 0:
            return Plan(False, exiting_judge_id,
                        reason="judge_capacity_below_submitted_load",
                        diagnostics={"judge_id": j["id"], "capacity": j["capacity"], "submitted": used})
        remaining_cap[j["id"]] = rem

    # ---- 现有 pending 行分类 --------------------------------------------
    reward_pair: dict[tuple[str, str], AssignmentRow] = {}
    revokes: list[RevokeDecision] = []
    for a in pending_rows:
        if a.judge_id == exiting_judge_id:
            # 退出者的未交任务必须作废（不计入优化目标）。
            revokes.append(RevokeDecision(a.id, a.film_id, a.judge_id, "exiting"))
        elif a.judge_id in flexible_set:
            reward_pair[(a.film_id, a.judge_id)] = a
        else:
            # 已不在任的评委却挂着 pending（正常流程不会出现）：一并作废。
            revokes.append(RevokeDecision(a.id, a.film_id, a.judge_id, "inactive"))

    # ---- 建最小费用流网络 -------------------------------------------------
    n_judge = len(flexible_ids)
    n_film = len(film_ids)
    s = 0
    judge_node = {jid: 1 + i for i, jid in enumerate(flexible_ids)}
    film_node = {fid: 1 + n_judge + i for i, fid in enumerate(film_ids)}
    t = 1 + n_judge + n_film
    mcf = _MinCostFlow(t + 1)

    for jid in flexible_ids:
        mcf.add_edge(s, judge_node[jid], remaining_cap[jid], 0, meta=("cap", jid))

    film_to_sink_edges: dict[str, _Edge] = {}
    for f in film_ids:
        film_to_sink_edges[f] = mcf.add_edge(
            film_node[f], t, need[f], 0, meta=("film_need", f)
        )

    pair_edges: list[tuple[tuple[str, str], _Edge]] = []
    rank = 0
    for jid in flexible_ids:
        eligible = state.eligibility.get(jid, set())
        for fid in film_ids:
            if fid not in eligible:
                continue
            if (fid, jid) in fixed_pairs:
                # 该评委对此片已有已交评语，不能再派一条（会出现同评委两片？同片重复）。
                continue
            existing = reward_pair.get((fid, jid))
            reward = 1 if existing is not None else 0
            cost = rank - _REWARD_BIG * reward
            edge = mcf.add_edge(
                judge_node[jid], film_node[fid], 1, cost,
                meta=("pair", fid, jid, existing.id if existing else None),
            )
            pair_edges.append(((fid, jid), edge))
            rank += 1

    routed, _cost, ok = mcf.flow(s, t, total_demand)
    if not ok or routed < total_demand:
        unmet = {
            f: need[f] - (need[f] - film_to_sink_edges[f].cap)
            for f in film_ids
        }
        unmet = {f: v for f, v in unmet.items() if v > 0}
        return Plan(
            feasible=False,
            exiting_judge_id=exiting_judge_id,
            revokes=revokes,
            reason="no_feasible_arrangement",
            diagnostics={
                "total_slots_needed": total_demand,
                "slots_routed": routed,
                "unmet_film_slots": unmet,
                "remaining_capacity": remaining_cap,
                "exiting_pending_to_revoke": sum(1 for r in revokes if r.kind == "exiting"),
            },
        )

    # ---- 从流中还原决策 ---------------------------------------------------
    selected_pairs: set[tuple[str, str]] = set()
    for (fid, jid), edge in pair_edges:
        flow_on_edge = 1 - edge.cap  # 候选边容量恒为 1
        if flow_on_edge == 1:
            selected_pairs.add((fid, jid))

    keeps: list[KeepDecision] = []
    for (fid, jid), row in reward_pair.items():
        if (fid, jid) in selected_pairs:
            keeps.append(KeepDecision(row.id, fid, jid))
        else:
            revokes.append(RevokeDecision(row.id, fid, jid, "incumbent"))

    creates: list[CreateDecision] = []
    for fid, jid in sorted(selected_pairs):
        if (fid, jid) not in reward_pair:
            creates.append(CreateDecision(fid, jid))

    metrics = {
        "films": len(film_ids),
        "judges_available": n_judge,
        "slots_filled_by_flow": total_demand,
        "kept_incumbent_pending": len(keeps),
        "revoked_incumbent_pending": sum(1 for r in revokes if r.kind == "incumbent"),
        "revoked_exiting_pending": sum(1 for r in revokes if r.kind == "exiting"),
        "revoked_inactive_pending": sum(1 for r in revokes if r.kind == "inactive"),
        "created_new_assignments": len(creates),
        "fixed_submitted_reviews": len(submitted_rows),
    }

    plan = Plan(
        feasible=True,
        exiting_judge_id=exiting_judge_id,
        keeps=sorted(keeps, key=lambda k: k.assignment_id),
        revokes=sorted(revokes, key=lambda r: (r.kind, r.assignment_id)),
        creates=sorted(creates, key=lambda c: (c.film_id, c.judge_id)),
        metrics=metrics,
    )

    problems = verify_plan(state, plan)
    if problems:
        # 理论上不可达；若触发说明求解/建模有 bug，安全起见按不可行处理。
        return Plan(False, exiting_judge_id, reason="plan_verification_failed",
                    diagnostics={"problems": problems, "plan": plan.to_dict()})
    return plan


def verify_plan(state: FestivalState, plan: Plan) -> list[str]:
    """独立校验产出方案满足全部硬约束（供求解器与测试共用）。"""
    problems: list[str] = []
    if not plan.feasible:
        return problems

    film_ids = _ordered_films(state)
    judge_cap = {j["id"]: int(j["capacity"]) for j in state.judges}
    eligibility = state.eligibility

    submitted = [a for a in state.assignments if a.status == SUBMITTED]
    pending_by_id = {a.id: a for a in state.assignments if a.status == PENDING}

    revoked_ids = {r.assignment_id for r in plan.revokes}
    kept_ids = {k.assignment_id for k in plan.keeps}

    # 撤销与保留不能交集，且都必须指向当前 pending 行。
    if revoked_ids & kept_ids:
        problems.append("same assignment both kept and revoked")
    for aid in revoked_ids | kept_ids:
        if aid not in pending_by_id:
            problems.append(f"decision references non-pending assignment {aid}")

    # 退出者的 pending 必须全部撤销。
    for a in state.assignments:
        if a.status == PENDING and a.judge_id == plan.exiting_judge_id:
            if a.id not in revoked_ids:
                problems.append(f"exiting pending {a.id} not revoked")

    # 组装最终边：已交固定边 + 保留边 + 新建边。
    final_edges: list[tuple[str, str, str]] = []  # film, judge, assignment-id-or-NEW
    for a in submitted:
        final_edges.append((a.film_id, a.judge_id, a.id))
    for k in plan.keeps:
        final_edges.append((k.film_id, k.judge_id, k.assignment_id))
    for c in plan.creates:
        final_edges.append((c.film_id, c.judge_id, None))

    by_film: dict[str, list[tuple[str, str]]] = {f: [] for f in film_ids}
    load: dict[str, int] = {jid: 0 for jid in judge_cap}
    for fid, jid, aid in final_edges:
        if fid not in by_film:
            problems.append(f"edge on unknown film {fid}")
            continue
        if jid not in judge_cap:
            problems.append(f"edge with unknown judge {jid}")
            continue
        if jid == plan.exiting_judge_id and aid is None:
            problems.append(f"new edge assigned to exiting judge {jid}")
        if fid not in eligibility.get(jid, set()):
            problems.append(f"judge {jid} ineligible for film {fid}")
        by_film[fid].append((jid, aid or "NEW"))
        load[jid] += 1

    for f in film_ids:
        pairs = by_film[f]
        judges = [j for j, _ in pairs]
        if len(pairs) != 2:
            problems.append(f"film {f} has {len(pairs)} final assignments (need 2)")
        if len(set(judges)) != len(judges):
            problems.append(f"film {f} has duplicate judge {judges}")

    for jid, n in load.items():
        # 退出者已交的固定评语照算、但其上限不再约束本次改派
        # （其最终边只能是 submitted，上面已禁止给它新建边）。
        if jid == plan.exiting_judge_id:
            continue
        if n > judge_cap[jid]:
            problems.append(f"judge {jid} load {n} exceeds cap {judge_cap[jid]}")

    # 被撤号不得仍出现在最终边中（保留/已交除外）。
    for r in plan.revokes:
        for fid, jid, aid in final_edges:
            if aid == r.assignment_id:
                problems.append(f"revoked assignment {r.assignment_id} still active")
    return problems
