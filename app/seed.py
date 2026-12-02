"""演示数据集（8 部片、6 名评委的上限内）。

场景
----
- 电影节共 8 部短片 F01..F08，评委 J1..J6。
- J6（方远）是本次要换掉的评委：他在每部片上都有一个指派，
  其中 F01、F02 的评语已经提交（A-0001 / A-0003），照算并保留；
  其余 6 个未交任务在改派时作废。
- 每位在任评委的可评片目与上限经过刻意设计：直接“保住所有在任任务、
  再补 6 个新名额”会因容量与片目冲突而不可行，求解器必须撤销
  尽可能少的在任未交任务来完成全局重排。
"""

from __future__ import annotations

import sqlite3

DEMO_FILMS = [
    ("F01", "潮汐之间", 1),
    ("F02", "末班地铁", 2),
    ("F03", "山那边", 3),
    ("F04", "镜中客", 4),
    ("F05", "夏日回路", 5),
    ("F06", "灯塔守夜人", 6),
    ("F07", "小满", 7),
    ("F08", "纸飞机", 8),
]

# id, 姓名, 评片上限
DEMO_JUDGES = [
    ("J1", "周岚", 3),
    ("J2", "陈默", 3),
    ("J3", "林可", 3),
    ("J4", "赵衡", 3),
    ("J5", "苏晓", 2),
    ("J6", "方远", 8),  # 退出者
]

# 可评片目
DEMO_ELIGIBILITY: dict[str, list[str]] = {
    "J1": ["F01", "F03", "F04", "F06"],
    "J2": ["F02", "F03", "F07", "F08"],
    "J3": ["F03", "F05", "F08"],
    "J4": ["F04", "F05", "F06"],
    "J5": ["F05", "F06", "F07", "F08"],
    "J6": ["F01", "F02", "F03", "F04", "F05", "F06", "F07", "F08"],
}

# 初始分工：(指派号, 片, 评委, 已交评语 or None)
# 顺序即指派号顺序 A-0001..A-0016，每部片恰好两名不同评委。
DEMO_ASSIGNMENTS: list[tuple[str, str, str, dict | None]] = [
    ("A-0001", "F01", "J6", {
        "review_text": "影像克制而有力量，潮汐声与人物呼吸形成很好的节奏；结尾的留白尤其出色。建议入围。",
        "score": 88,
    }),
    ("A-0002", "F01", "J1", None),
    ("A-0003", "F02", "J6", {
        "review_text": "末班地铁的空间调度老练，冷暖光对比准确；中段略有冗余，整体完成度高。",
        "score": 91,
    }),
    ("A-0004", "F02", "J2", None),
    ("A-0005", "F03", "J6", None),
    ("A-0006", "F03", "J3", None),
    ("A-0007", "F04", "J6", None),
    ("A-0008", "F04", "J4", None),
    ("A-0009", "F05", "J6", None),
    ("A-0010", "F05", "J5", None),
    ("A-0011", "F06", "J6", None),
    ("A-0012", "F06", "J1", None),
    ("A-0013", "F07", "J6", None),
    ("A-0014", "F07", "J2", None),
    ("A-0015", "F08", "J6", None),
    ("A-0016", "F08", "J3", None),
]

EXITING_JUDGE_ID = "J6"


def seed_demo(conn: sqlite3.Connection) -> None:
    """在已持有写事务（或 autocommit 连接）上写入演示数据。幂等性由调用方保证。"""
    for fid, title, seq in DEMO_FILMS:
        conn.execute(
            "INSERT INTO films(id, title, seq) VALUES (?, ?, ?)",
            (fid, title, seq),
        )

    for jid, name, capacity in DEMO_JUDGES:
        conn.execute(
            "INSERT INTO judges(id, name, capacity, is_active) VALUES (?, ?, ?, 1)",
            (jid, name, capacity),
        )

    for jid, films in DEMO_ELIGIBILITY.items():
        for fid in films:
            conn.execute(
                "INSERT INTO judge_films(judge_id, film_id) VALUES (?, ?)",
                (jid, fid),
            )

    for aid, fid, jid, review in DEMO_ASSIGNMENTS:
        if review is None:
            conn.execute(
                "INSERT INTO assignments(id, film_id, judge_id, status) VALUES (?, ?, ?, 'pending')",
                (aid, fid, jid),
            )
        else:
            conn.execute(
                "INSERT INTO assignments("
                "id, film_id, judge_id, status, review_text, score, submitted_at"
                ") VALUES (?, ?, ?, 'submitted', ?, ?, datetime('now'))",
                (aid, fid, jid, review["review_text"], review["score"]),
            )

    # 指派号计数器：A-0001..A-0016 已用，下一个新号从 A-0017 开始。
    conn.execute(
        "INSERT INTO counters(name, next) VALUES ('assignment', 16) "
        "ON CONFLICT(name) DO UPDATE SET next = excluded.next"
    )
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('seed_version', 'demo-1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )


def reset_to_demo(conn: sqlite3.Connection) -> None:
    """清空全部业务数据并重新播种（在调用方事务内执行）。

    领阅链接表 ``review_links`` 不在清空范围内，而是按状态区别处理：

    - 尚未领取（``issued``）的旧链接一律作废（``revoked``，原因 demo_reset），
      重置后再拿它领取会得到 410；
    - 已领取（``claimed``）的链接及其首次回包快照原样保留，片方凭原领取编号
      重试仍能拿到重置前首次领取的两份评语（见 main.py 的领取接口）。

    本函数与调用方的写事务同生共死：若其后的步骤或提交失败，整个重置回滚，
    链接状态照旧。
    """
    conn.execute(
        "UPDATE review_links SET status='revoked', revoked_at=datetime('now'), "
        "revoke_reason='demo_reset' WHERE status='issued'"
    )
    conn.execute("DELETE FROM assignments")
    conn.execute("DELETE FROM reassignments")
    conn.execute("DELETE FROM judge_films")
    conn.execute("DELETE FROM films")
    conn.execute("DELETE FROM judges")
    conn.execute("DELETE FROM counters")
    conn.execute("DELETE FROM meta")
    seed_demo(conn)
