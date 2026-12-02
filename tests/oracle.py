"""独立暴力穷举 oracle：枚举每部片的最终二人组合，求最小在任撤销数。

与 solver 的最小费用流实现完全独立，用于测试交叉验证。
"""

from __future__ import annotations

from collections import Counter
from itertools import combinations

from app.solver import FestivalState, SUBMITTED, PENDING


def brute_force_optimum(state: FestivalState, exiting_judge_id: str):
    """返回 ``(feasible, min_revoked_incumbent, best_edges)``。

    best_edges 为 ``{(film_id, judge_id)}`` 最终边集合（含已交固定边）。
    """
    film_ids = [f["id"] for f in sorted(state.films, key=lambda f: (f.get("seq", 0), f["id"]))]
    flexible = [
        j["id"]
        for j in sorted(state.judges, key=lambda j: j["id"])
        if j["id"] != exiting_judge_id and j.get("is_active", 1)
    ]
    flexible_set = set(flexible)
    cap = {j["id"]: int(j["capacity"]) for j in state.judges}
    eligibility = state.eligibility

    submitted = [a for a in state.assignments if a.status == SUBMITTED]
    pending = [a for a in state.assignments if a.status == PENDING]

    fixed_by_film: dict[str, list[str]] = {f: [] for f in film_ids}
    submitted_load = Counter()
    for a in submitted:
        fixed_by_film[a.film_id].append(a.judge_id)
        if a.judge_id in flexible_set:
            submitted_load[a.judge_id] += 1

    incumbent_pending_pairs = {
        (a.film_id, a.judge_id)
        for a in pending
        if a.judge_id in flexible_set
    }

    # 每部片的候选二人组合（强制包含已交评委）。
    options_per_film: dict[str, list[frozenset[str]]] = {}
    for f in film_ids:
        mandatory = list(dict.fromkeys(fixed_by_film[f]))
        if len(mandatory) > 2:
            return False, None, None
        mandatory_set = set(mandatory)
        pool = [
            j for j in flexible
            if f in eligibility.get(j, set()) and j not in mandatory_set
        ]
        if len(mandatory) == 2:
            options_per_film[f] = [frozenset(mandatory)]
        elif len(mandatory) == 1:
            m = mandatory[0]
            opts = []
            for j in pool:
                opts.append(frozenset({m, j}))
            options_per_film[f] = opts
        else:
            opts = []
            for pair in combinations(pool, 2):
                opts.append(frozenset(pair))
            options_per_film[f] = opts

    best: dict | None = None
    load = Counter(submitted_load)
    chosen_edges: dict[str, frozenset[str]] = {}

    def dfs(idx: int) -> None:
        nonlocal best
        if best is not None and best["r"] == 0:
            return  # 理论下界，无需继续
        if idx == len(film_ids):
            edge_set: set[tuple[str, str]] = set()
            for f, pair in chosen_edges.items():
                for j in pair:
                    edge_set.add((f, j))
            # 容量校验（load 已在选择时累计）
            for j in flexible:
                if load[j] > cap[j]:
                    return
            kept = sum(1 for p in incumbent_pending_pairs if p in edge_set)
            r = len(incumbent_pending_pairs) - kept
            if best is None or r < best["r"]:
                best = {"r": r, "edges": set(edge_set)}
            return

        f = film_ids[idx]
        for pair in options_per_film[f]:
            # 容量增量：该组合中属于 flexible 且非“已交固定”的边各 +1。
            # 注意 mandatory 中的 flexible 已计入 submitted_load；
            # 组合里其余评委都是本次选择的新/保留边。
            increments = []
            ok = True
            for j in pair:
                if j in flexible_set and j not in set(fixed_by_film[f]):
                    if load[j] + 1 > cap[j]:
                        ok = False
                        break
                    increments.append(j)
            if not ok:
                continue
            for j in increments:
                load[j] += 1
            chosen_edges[f] = pair
            dfs(idx + 1)
            del chosen_edges[f]
            for j in increments:
                load[j] -= 1

    dfs(0)
    if best is None:
        return False, None, None
    return True, best["r"], best["edges"]
